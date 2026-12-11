"""SQLAlchemy models for Cloud Agent Monitoring.

Three concerns live in Postgres now:
  * Inventory   - InstanceGroup + Instance (what to monitor; edited via the
                  register page). Replaces the hardcoded config.INSTANCE_GROUPS.
  * History     - ScanRun + MetricResult + ServiceResult + Alert (replaces the
                  in-memory state.py; survives restarts).
  * Identity    - User (SSO users from the Hub; see auth/sso.py).

`group`/`type` are SQL-reserved-ish, so columns are named `group_name`/`svc_type`
and the serializers (state.py) map them back to the `group`/`type` keys the
dashboard JS expects.
"""
from __future__ import annotations

from datetime import datetime, timezone

from flask_login import UserMixin

from db import db


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def enabled_instance_dicts() -> list:
    """Enabled instances as plain dicts for config.build_metrics/checks.

    Returns ``[{id, name, role, host, group}, ...]`` ordered by group then name.
    Decouples the agents from the ORM (and keeps config.py ORM-free).
    """
    rows = (
        Instance.query.join(InstanceGroup)
        .filter(Instance.enabled.is_(True))
        .order_by(InstanceGroup.sort_order, InstanceGroup.name, Instance.name)
        .all()
    )
    return [
        {"id": r.id, "name": r.name, "role": r.role,
         "host": r.host or "", "group": r.group.name}
        for r in rows
    ]


class User(UserMixin, db.Model):
    __tablename__ = "users"
    # OIDC `sub` claim from the Hub (stable subject id) is the primary key.
    # Wide enough for arbitrary provider subject formats, not just a UUID.
    id = db.Column(db.String(255), primary_key=True)
    email = db.Column(db.String(255), nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False)
    last_login_at = db.Column(db.DateTime(timezone=True))
    # Local sign-in (auth/local.py), beside the Hub. NULL for a Hub user: the
    # Hub owns their credentials, and a row without a hash cannot sign in with
    # a password at all. Local users are keyed "local:<username>", so they can
    # never collide with a Hub subject id.
    password_hash = db.Column(db.String(255))
    # Lockout lives on the row, not in process memory, so both HA nodes count
    # the same failures - a per-node counter would give an attacker one
    # allowance per node behind the load balancer.
    failed_logins = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    locked_until = db.Column(db.DateTime(timezone=True))

    def __repr__(self) -> str:  # pragma: no cover
        return f"<User {self.email}>"


class InstanceGroup(db.Model):
    __tablename__ = "instance_groups"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)

    instances = db.relationship(
        "Instance", back_populates="group",
        cascade="all, delete-orphan", order_by="Instance.name",
    )


class Instance(db.Model):
    __tablename__ = "instances"
    # ECS instance id (e.g. i-k1a5irk321vnht0kec3j) is the natural primary key.
    id = db.Column(db.String(64), primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    role = db.Column(db.String(40), nullable=False)
    # Empty host == "skip service probes" (see healthcheck.py). Allowed blank.
    host = db.Column(db.String(255), nullable=False, default="")
    group_id = db.Column(db.Integer, db.ForeignKey("instance_groups.id"), nullable=False)
    enabled = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False)

    # --- Provider-reported specification (cloudspec.py) ----------------------
    # Refreshed on a slow cadence, not every scan: hardware does not change every
    # five minutes, and these are extra API calls. Nullable throughout, so an
    # instance the provider cannot describe still renders.
    instance_type = db.Column(db.String(60))    # ecs.c9i.large / pg.n4.6c.1m
    vcpu = db.Column(db.Integer)
    memory_mb = db.Column(db.Integer)
    disk_gb = db.Column(db.Integer)             # ECS: sum of attached disks
    platform = db.Column(db.String(120))        # ECS OSName, or RDS engine+version
    provider_status = db.Column(db.String(40))  # ECS/RDS lifecycle: Running, Stopped...
    specs_updated_at = db.Column(db.DateTime(timezone=True))

    # --- Docker workloads on the box (containers.py) -------------------------
    # A list of {name, image, state, status, health, ports}. Distinct from
    # ServiceResult, which is a network probe from the monitor's point of view:
    # this is what the host itself reports is running.
    containers_json = db.Column(db.JSON)
    containers_error = db.Column(db.Text)       # why collection failed, if it did
    containers_updated_at = db.Column(db.DateTime(timezone=True))

    group = db.relationship("InstanceGroup", back_populates="instances")

    def spec_dict(self) -> dict:
        return {
            "instance_type": self.instance_type, "vcpu": self.vcpu,
            "memory_mb": self.memory_mb, "disk_gb": self.disk_gb,
            "platform": self.platform, "provider_status": self.provider_status,
            "updated_at": self.specs_updated_at.isoformat() if self.specs_updated_at else None,
        }


class ScanRun(db.Model):
    __tablename__ = "scan_runs"
    id = db.Column(db.Integer, primary_key=True)
    scanned_at = db.Column(db.String(40), nullable=False)  # ISO-8601 UTC string
    mode = db.Column(db.String(10), nullable=False)        # "mock" | "live"
    total = db.Column(db.Integer, default=0, nullable=False)
    breach_count = db.Column(db.Integer, default=0, nullable=False)
    services_total = db.Column(db.Integer, default=0, nullable=False)
    services_down_count = db.Column(db.Integer, default=0, nullable=False)
    # On-breach SSH evidence: {instance_name: {host, focus, output}} — see
    # diagnostics.py. Attached after the run is written, so it may be null.
    diagnostics = db.Column(db.JSON)
    # Containers docker called broken as of this run (see containers.problems()).
    # Recorded per run so alerting.decide() can confirm one across consecutive
    # scans and declare recovery; Instance.containers_json holds only the latest.
    container_problems = db.Column(db.JSON)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False, index=True)

    metric_results = db.relationship(
        "MetricResult", backref="scan_run", cascade="all, delete-orphan")
    service_results = db.relationship(
        "ServiceResult", backref="scan_run", cascade="all, delete-orphan")
    alerts = db.relationship(
        "Alert", backref="scan_run", cascade="all, delete-orphan")


class MetricResult(db.Model):
    __tablename__ = "metric_results"
    id = db.Column(db.Integer, primary_key=True)
    scan_run_id = db.Column(db.Integer, db.ForeignKey("scan_runs.id"), nullable=False, index=True)
    key = db.Column(db.String(120))
    group_name = db.Column(db.String(120))      # -> "group" in JSON
    instance_id = db.Column(db.String(64))
    instance_name = db.Column(db.String(120))
    label = db.Column(db.String(60))
    namespace = db.Column(db.String(120))
    metric_name = db.Column(db.String(120))
    stat = db.Column(db.String(40))
    value = db.Column(db.Float)                  # nullable: None == no data (not 0)
    unit = db.Column(db.String(20))
    threshold = db.Column(db.Float)
    comparison = db.Column(db.String(4))
    agent_required = db.Column(db.Boolean)
    breached = db.Column(db.Boolean)
    source = db.Column(db.String(20))
    error = db.Column(db.Text)


class ServiceResult(db.Model):
    __tablename__ = "service_results"
    id = db.Column(db.Integer, primary_key=True)
    scan_run_id = db.Column(db.Integer, db.ForeignKey("scan_runs.id"), nullable=False, index=True)
    key = db.Column(db.String(120))
    group_name = db.Column(db.String(120))      # -> "group" in JSON
    instance_id = db.Column(db.String(64))
    instance_name = db.Column(db.String(120))
    name = db.Column(db.String(60))
    svc_type = db.Column(db.String(10))          # -> "type" in JSON
    target = db.Column(db.String(255))
    up = db.Column(db.Boolean)                   # nullable: None == unknown/unconfigured
    latency_ms = db.Column(db.Float)
    detail = db.Column(db.Text)
    error = db.Column(db.Text)
    source = db.Column(db.String(20))


class ContainerSample(db.Model):
    """One container's usage at one scan.

    Exists so a `mem_limit` can be set from evidence rather than from a single
    observation. Instance.containers_json holds only the latest sample, and the
    question a limit answers - "what is this service's peak over a fortnight" -
    cannot be asked of it. A cap set below the real working set converts a
    healthy service into an OOM-kill loop, so guessing is not cheap.

    cpu_pct and mem_bytes are nullable on purpose: a stopped container reports
    no usage, which is not the same as zero usage.
    """
    __tablename__ = "container_samples"
    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    instance_id = db.Column(db.String(64), nullable=False)
    name = db.Column(db.String(160), nullable=False)
    image = db.Column(db.String(255))
    health = db.Column(db.String(20))
    cpu_pct = db.Column(db.Float)                 # share of the whole host
    mem_bytes = db.Column(db.BigInteger)          # absolute, never MemPerc
    mem_limit_bytes = db.Column(db.BigInteger)
    sampled_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)

    __table_args__ = (
        db.Index("ix_container_samples_lookup", "instance_id", "name", "sampled_at"),
    )


class Alert(db.Model):
    __tablename__ = "alerts"
    id = db.Column(db.Integer, primary_key=True)
    scan_run_id = db.Column(db.Integer, db.ForeignKey("scan_runs.id"))
    subject = db.Column(db.String(255))
    recipients = db.Column(db.JSON)              # list[str]
    sent = db.Column(db.Boolean, default=False)
    mode = db.Column(db.String(10))
    trigger = db.Column(db.String(10))           # "auto" | "manual"
    reason = db.Column(db.Text)
    sent_at = db.Column(db.String(40))           # ISO-8601 UTC string
    preview_html = db.Column(db.Text)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False, index=True)
