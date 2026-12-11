"""Central configuration for Cloud Agent Monitoring.

Reads settings from environment (.env) and exposes the metric/service-check
builders the agents use to expand the DB-backed instance inventory:
  * build_metrics(instances)        - CloudMonitor metrics (CPU/mem/disk)
  * build_service_checks(instances) - per-instance TCP/HTTP probes

INSTANCE_GROUPS below is now only seed data for `flask seed`; the live inventory
lives in PostgreSQL and is edited via the register page.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent

# .env lives at the repo root (one level above Backend/). load_dotenv does not
# override variables already set in the environment.
load_dotenv(BASE_DIR.parent / ".env")


def _clean(raw: str) -> str:
    """Strip an inline `# comment` and surrounding whitespace from an env value.

    Docker Compose's ``env_file`` does NOT strip trailing comments, so a line like
    ``SMTP_SECURE=true   # use SSL`` arrives as the literal string
    ``"true   # use SSL"``. Without this, such a value silently parses as False —
    which is exactly how alert emails broke (STARTTLS attempted on an SSL-only
    port 465, raising SMTPNotSupportedError).
    """
    return raw.split("#", 1)[0].strip()


def _b(name: str, default: bool) -> bool:
    return _clean(os.getenv(name, str(default))).lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    """Integer env var, tolerant of inline comments and blanks."""
    try:
        return int(_clean(os.getenv(name, str(default))) or default)
    except ValueError:
        return default


def _host(name: str) -> str:
    """A monitored server's probe host (private IP/DNS) from the environment.

    Lets the FE/BE/DB hosts for each environment be set declaratively in the
    BE server's .env, so `flask seed` populates the inventory with real probe
    targets. Blank (unset) keeps the old behaviour: service probes are skipped
    for that box until a host is set (here or via the register page)."""
    return os.getenv(name, "").strip()


# --- Credentials / endpoints -------------------------------------------------
ACCESS_KEY_ID = os.getenv("ALIBABA_ACCESS_KEY_ID", "").strip()
ACCESS_KEY_SECRET = os.getenv("ALIBABA_ACCESS_KEY_SECRET", "").strip()
CLOUDMONITOR_REGION = os.getenv("CLOUDMONITOR_REGION", "cn-hangzhou").strip()
DIRECTMAIL_REGION = os.getenv("DIRECTMAIL_REGION", "cn-hangzhou").strip()

# --- Alert email transport ---------------------------------------------------
# Agent 2 sends via SMTP when SMTP_HOST is set, otherwise via Alibaba DirectMail.
DM_ACCOUNT_NAME = os.getenv("DM_ACCOUNT_NAME", "").strip()
DM_FROM_ALIAS = os.getenv("DM_FROM_ALIAS", "Cloud Monitor").strip()
ALERT_RECIPIENTS = [
    a.strip() for a in os.getenv("ALERT_RECIPIENTS", "").split(",") if a.strip()
]

# SMTP (used when SMTP_HOST is set). SMTP_SECURE=true -> implicit SSL (e.g. 465);
# false -> STARTTLS (e.g. 587). SMTP_REJECT_UNAUTHORIZED=false skips TLS cert
# verification (for self-signed internal mail servers).
SMTP_HOST = _clean(os.getenv("SMTP_HOST", ""))
SMTP_PORT = _int("SMTP_PORT", 587)
# Port 465 is implicit TLS by convention, so default SMTP_SECURE from the port.
SMTP_SECURE = _b("SMTP_SECURE", SMTP_PORT == 465)
SMTP_USER = _clean(os.getenv("SMTP_USER", ""))
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")   # verbatim — may contain '#' or spaces
SMTP_FROM = (_clean(os.getenv("SMTP_FROM", "")) or SMTP_USER)
SMTP_REJECT_UNAUTHORIZED = _b("SMTP_REJECT_UNAUTHORIZED", True)
# Opt-in escape hatch: allow AUTH over an unencrypted connection when the server
# offers no STARTTLS. Off by default — credentials must not travel in cleartext.
SMTP_ALLOW_INSECURE = _b("SMTP_ALLOW_INSECURE", False)


def smtp_use_ssl() -> bool:
    """Whether to use implicit SSL (SMTP_SSL) rather than STARTTLS.

    Port 465 is implicit-TLS-only and does NOT offer STARTTLS, so treat it as
    authoritative even if SMTP_SECURE was mis-set — attempting STARTTLS there
    raises SMTPNotSupportedError and no mail is ever delivered.
    """
    return SMTP_SECURE or SMTP_PORT == 465


def smtp_configured() -> bool:
    return bool(SMTP_HOST and SMTP_USER)

# --- Behaviour ---------------------------------------------------------------
MOCK_MODE = _b("MOCK_MODE", True)
SCAN_INTERVAL_MINUTES = int(os.getenv("SCAN_INTERVAL_MINUTES", "5"))
AUTO_ALERT_ON_BREACH = _b("AUTO_ALERT_ON_BREACH", True)
HEALTHCHECK_ENABLED = _b("HEALTHCHECK_ENABLED", True)
HEALTHCHECK_TIMEOUT = float(os.getenv("HEALTHCHECK_TIMEOUT", "5"))
FLASK_HOST = os.getenv("FLASK_HOST", "127.0.0.1")
FLASK_PORT = int(os.getenv("FLASK_PORT", "5000"))
# Max metric queries / service probes to run concurrently per scan cycle. The
# work is network-bound, so parallelising keeps a cycle fast even with many
# instances or slow/dead hosts (which otherwise each wait out the timeout).
SCAN_CONCURRENCY = int(os.getenv("SCAN_CONCURRENCY", "8"))

# When DescribeMetricLast comes back empty, re-ask over this explicit window
# (DescribeMetricList) before concluding there is no data. Agent-reported
# memory/disk points land irregularly, and an empty result used to be read as
# "healthy" because a None value is never compared against its threshold.
METRIC_LOOKBACK_MINUTES = _int("METRIC_LOOKBACK_MINUTES", 15)

# --- Instance specification (cloudspec.py) -----------------------------------
# vCPU/RAM/disk come from the owning product's describe API (ECS DescribeInstances
# + DescribeDisks, RDS DescribeDBInstanceAttribute), which needs ecs:Describe* /
# rds:DescribeDBInstanceAttribute on the RAM user. Hardware does not change every
# five minutes, so specs are cached on the instance row and refreshed this often.
SPECS_REFRESH_HOURS = _int("SPECS_REFRESH_HOURS", 6)

# --- monitoring gaps ---------------------------------------------------------
# The monitor cannot record its own outage. When the host it runs on hangs, the
# scheduler stops with it: no scan rows are written, so the history shows a hole
# and the dashboard reads as though nothing happened. That is exactly what
# occurred on 2026-11-25 - Backend Production breached memory at 92.18% while the
# monitor hosted on it was hung, and only the peer monitor on another host had
# the record.
#
# A gap is therefore reported on the first scan AFTER one: this is the only
# moment the process can know it was away. A gap longer than
# SCAN_GAP_INTERVALS cycles is a real absence rather than a slow cycle.
ALERT_ON_SCAN_GAP = _b("ALERT_ON_SCAN_GAP", True)

# --- container health as an alert condition ----------------------------------
# docker's own verdict on a service, promoted to something that can email. It was
# shown on the dashboard and excluded from the decision, so `pct-api` answered
# nothing on Backend Production for 2h20m while an "All systems healthy" message
# went out over the top of it.
#
# Only states that mean BROKEN. A `stopped` container is usually correct - a
# finished migration job (`ecr-migrate-prod`, exit 0, two days old) should be
# stopped, and alerting on it would train people to ignore the mail. `created`
# is deploy debris. Both stay on the dashboard, neither emails.
ALERT_ON_CONTAINER_HEALTH = _b("ALERT_ON_CONTAINER_HEALTH", True)
CONTAINER_ALERT_STATES = tuple(
    x for x in (y.strip().lower() for y in
                _clean(os.getenv("CONTAINER_ALERT_STATES", "unhealthy,restarting")).split(","))
    if x
)
SCAN_GAP_INTERVALS = _int("SCAN_GAP_INTERVALS", 3)

# --- Docker workloads (containers.py) ----------------------------------------
# Collected over the SAME least-privilege SSH path as diagnostics (one extra
# allow-listed focus), so it needs the DIAG_SSH_* identity configured. Only these
# roles are asked - a managed RDS instance has no shell, and a router or a Windows
# box has no docker.
CONTAINERS_ENABLED = _b("CONTAINERS_ENABLED", True)
CONTAINER_ROLES = tuple(
    r.strip().lower() for r in
    _clean(os.getenv("CONTAINER_ROLES", "frontend,backend,db,web")).split(",")
    if r.strip()
)

# Treat a metric that STOPS reporting as a problem worth alerting on, rather than
# silently healthy. Only applies to metrics that had a value in the previous scan,
# so a box with no CloudMonitor agent (permanently blank memory/disk) stays quiet;
# and ALERT_CONFIRM_SCANS still applies, so a single missed datapoint is ignored.
ALERT_ON_NO_DATA = _b("ALERT_ON_NO_DATA", True)

# --- Alerting cadence (flap / flood control) ---------------------------------
# Auto-alerts fire on TRANSITIONS, not every cycle: a mail goes out when a NEW
# problem appears, when everything RECOVERS, or as a periodic reminder every
# ALERT_RENOTIFY_MINUTES while the same problem persists. This stops a stuck
# metric from emailing every SCAN_INTERVAL_MINUTES.
ALERT_RENOTIFY_MINUTES = _int("ALERT_RENOTIFY_MINUTES", 60)
ALERT_ON_RECOVERY = _b("ALERT_ON_RECOVERY", True)
# Flap guard: a problem must appear in this many CONSECUTIVE scans before anyone is
# emailed, and must be clear for as many before "recovered" is sent. Without it a
# metric oscillating across its threshold emits a new+recovered pair every cycle.
# Minimum time a breach must hold = ALERT_CONFIRM_SCANS x SCAN_INTERVAL_MINUTES.
ALERT_CONFIRM_SCANS = _int("ALERT_CONFIRM_SCANS", 2)

# --- On-breach SSH diagnostics (see Backend/diagnostics.py) -------------------
# When a metric breaches, SSH to the affected host and run ONE read-only script
# to identify which service/process/query is responsible; the output is embedded
# in the alert email. Requires a dedicated unprivileged SSH user + key on each
# monitored host. See Docs/DIAGNOSTICS-SETUP.md.
DIAG_ENABLED = _b("DIAG_ENABLED", False)
DIAG_SSH_USER = _clean(os.getenv("DIAG_SSH_USER", ""))
DIAG_SSH_KEY = _clean(os.getenv("DIAG_SSH_KEY", ""))       # path inside the container
# Left blank by default so it can be distinguished from "explicitly set to 22":
# unset means "follow the role's probe port" (see diag_ssh_port_for_role).
DIAG_SSH_PORT_RAW = _clean(os.getenv("DIAG_SSH_PORT", ""))
DIAG_REMOTE_SCRIPT = _clean(os.getenv("DIAG_REMOTE_SCRIPT", "/usr/local/bin/cam-diag"))
# Seconds per host. The remote script inspects several containers (and each
# PostgreSQL instance's live queries), so a "focus=all" run on a busy box needs
# more than a few seconds — too low and evidence is silently dropped from alerts.
DIAG_TIMEOUT = _int("DIAG_TIMEOUT", 45)
DIAG_MAX_HOSTS = _int("DIAG_MAX_HOSTS", 3)   # cap per alert, keeps the cycle short
DIAG_MAX_CHARS = _int("DIAG_MAX_CHARS", 6000)

# --- Managed-database evidence (rdsdiag.py) ----------------------------------
# A managed ApsaraDB instance has no shell, so the SSH collector above cannot
# reach it and a database breach would alert with generic guidance only. When the
# breaching instance IS the database this monitor connects to, collect evidence
# over SQL instead: active queries, who is connected, and the costliest
# statements. Read-only and capped by a server-side statement_timeout.
RDSDIAG_ENABLED = _b("RDSDIAG_ENABLED", True)
RDSDIAG_TIMEOUT = _int("RDSDIAG_TIMEOUT", 5)


def rdsdiag_dsns() -> dict:
    """``{instance_id: libpq DSN}`` for managed instances this monitor does not
    own, as JSON in RDSDIAG_DSNS.

    JSON rather than the `id:value` form the PROBE_* overrides use: a DSN carries
    ":" "@" and possibly "," in the password, any of which would break a
    delimiter-split. Malformed input disables the feature rather than crashing a
    scan - evidence is a nice-to-have, alerting is not.
    """
    import json
    # NOT _clean(): that strips from the first "#", and a password containing one
    # would silently truncate the JSON into something unparseable - which reads as
    # "no credentials" rather than as a configuration error.  No inline comments
    # on this line.
    raw = os.getenv("RDSDIAG_DSNS", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
    except Exception:
        return {}
# Reject unknown SSH host keys instead of auto-accepting them (stricter; needs
# the host keys pre-seeded in the container's known_hosts).
DIAG_STRICT_HOST_KEY = _b("DIAG_STRICT_HOST_KEY", False)

# --- History retention -------------------------------------------------------
# Scan history is written every cycle and would otherwise grow without bound.
# Runs (and their child metric/service/alert rows) older than this are pruned
# after each cycle. 0 disables pruning (keep everything).
HISTORY_RETENTION_DAYS = int(os.getenv("HISTORY_RETENTION_DAYS", "30"))
# Per-container usage samples, kept so a mem_limit can be sized from a real
# distribution rather than one reading. ~35k rows/day at 122 containers on a
# 5-minute interval, so ~2.1M rows at 60 days - a few hundred MB of small rows.
#
# Longer than HISTORY_RETENTION_DAYS (30) on purpose. A limit is sized once and
# lived with for months, so the window wants to contain the rare events that
# decide it: a month-end close, a quarterly report run, a reindex. A fortnight
# of quiet weeks sizes a service for its quiet weeks. Set to 0 to stop
# collecting.
CONTAINER_HISTORY_DAYS = int(os.getenv("CONTAINER_HISTORY_DAYS", "60"))

# --- Database (PostgreSQL) ---------------------------------------------------
# Default points at the local docker-compose Postgres (see docker-compose.yml).
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg2://cloudagent:cloudagent@localhost:5440/cloudagent",
).strip()

# --- Auth ---------------------------------------------------------------------
# Flask session-signing key (OUR app's own secret; not from the Hub).
SECRET_KEY = os.getenv("SECRET_KEY", "dev-insecure-change-me").strip()

# DWS Hub SSO via OpenID Connect. The Hub is an OAuth2/OIDC provider and this app
# is a PUBLIC client (Authorization Code + PKCE, no client secret). The discovery
# URL exposes the authorize/token/jwks endpoints; see auth/sso.py.
OIDC_DISCOVERY_URL = os.getenv("OIDC_DISCOVERY_URL", "").strip()  # .../.well-known/openid-configuration
OIDC_CLIENT_ID = os.getenv("OIDC_CLIENT_ID", "").strip()
# Our callback; must be in the Hub's registered redirect_uri allowlist.
OIDC_REDIRECT_URI = os.getenv("OIDC_REDIRECT_URI", "").strip()
OIDC_SCOPES = os.getenv("OIDC_SCOPES", "openid email profile").strip()

# Dev login bypass (no Hub needed). Defaults ON whenever MOCK_MODE is on.
DEV_LOGIN_ENABLED = _b("DEV_LOGIN_ENABLED", MOCK_MODE)
DEV_LOGIN_EMAIL = os.getenv("DEV_LOGIN_EMAIL", "dev@localhost").strip()

# Username + password sign-in beside the Hub (auth/local.py). Off by default:
# accounts are created on the server with `flask local-user set-password`, so
# turning it on with no accounts shows a form nobody can use, nothing more.
LOCAL_LOGIN_ENABLED = _b("LOCAL_LOGIN_ENABLED", False)
LOCAL_LOGIN_MAX_FAILURES = _int("LOCAL_LOGIN_MAX_FAILURES", 5)
LOCAL_LOGIN_LOCK_MINUTES = _int("LOCAL_LOGIN_LOCK_MINUTES", 15)
LOCAL_PASSWORD_MIN_LENGTH = _int("LOCAL_PASSWORD_MIN_LENGTH", 12)


def oidc_configured() -> bool:
    return bool(OIDC_DISCOVERY_URL and OIDC_CLIENT_ID and OIDC_REDIRECT_URI)
# Cross-site SSO landing needs SameSite=None; Secure (HTTPS). Relax for local HTTP.
SESSION_COOKIE_SECURE = _b("SESSION_COOKIE_SECURE", not DEV_LOGIN_ENABLED)
SESSION_COOKIE_SAMESITE = os.getenv(
    "SESSION_COOKIE_SAMESITE", "Lax" if DEV_LOGIN_ENABLED else "None").strip()

# --- Standalone frontend (served separately; talks to this API cross-origin) --
# Where the static frontend is served from. Login/SSO/logout redirect here, and
# it is the default CORS origin. Default targets the local dev FE (nginx on 8080).
# A single origin (used for post-login redirects). Defensive: if someone
# comma-joins values (that's CORS_ORIGINS' job, not this), take the first.
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:8080").split(",")[0].strip().rstrip("/")


def probe_http_host() -> str:
    """Hostname to send as the `Host` header when probing the frontend server.

    A shared nginx routes by `server_name`. Probing it by IP sends `Host: <ip>`,
    which matches no vhost, so nginx answers from its DEFAULT server - usually a
    404 that reports as an outage while the real site is fine. This is exactly the
    false "Frontend Staging HTTP DOWN / unexpected status 404" alert.

    Defaults to the hostname of FRONTEND_URL, which IS the vhost this deployment
    serves, so it is correct without configuration. PROBE_FE_HTTP_HOST overrides;
    set it empty to go back to probing by IP.
    """
    override = os.getenv("PROBE_FE_HTTP_HOST")
    if override is not None:
        return _clean(override)
    from urllib.parse import urlsplit
    return (urlsplit(FRONTEND_URL).hostname or "").strip()
# Browser origins allowed to call this API with credentials (comma-separated).
# Defaults to FRONTEND_URL. Never use "*" with credentials.
CORS_ORIGINS = [
    o.strip().rstrip("/")
    for o in os.getenv("CORS_ORIGINS", FRONTEND_URL).split(",") if o.strip()
]


# --- What to monitor ---------------------------------------------------------
# Each instance: id, name, role (drives default service checks), and host (the
# IP/DNS the monitor connects to for service probes - fill these in to enable
# service health checks; leave "" to skip probes for that box).
#
# All instances live in CLOUDMONITOR_REGION (ap-southeast-5 / Jakarta).

# Each environment (Production / Staging) is three servers — Frontend, Backend,
# and DB — matching the real deployment topology. Set each server's probe host
# (private IP/DNS) in the BE server's .env via MONITOR_HOST_<ENV>_<ROLE>; blank
# leaves probes skipped for that box until a host is set.
INSTANCE_GROUPS = [
    {
        "group": "Production",
        "instances": [
            {"id": "i-k1a5irk321vnht0kec3j", "name": "DB Production", "role": "db", "host": _host("MONITOR_HOST_PROD_DB")},
            {"id": "i-k1ad3kyn8xfme3vsx78c", "name": "Frontend Production", "role": "frontend", "host": _host("MONITOR_HOST_PROD_FRONTEND")},
            {"id": "i-k1aenopo7x0qcfemnkye", "name": "Backend Production", "role": "backend", "host": _host("MONITOR_HOST_PROD_BACKEND")},
        ],
    },
    {
        "group": "Staging",
        "instances": [
            {"id": "i-k1ab5rh48e40enbqa7ii", "name": "DB Staging", "role": "db", "host": _host("MONITOR_HOST_STAGING_DB")},
            {"id": "i-k1a5ja5hi7ps6aa7x88r", "name": "Frontend Staging", "role": "frontend", "host": _host("MONITOR_HOST_STAGING_FRONTEND")},
            {"id": "i-k1a4m0oobaw170notm7p", "name": "Backend Staging", "role": "backend", "host": _host("MONITOR_HOST_STAGING_BACKEND")},
            {"id": "pgm-d9jx9o06qae8gf3h", "name": "ApsaraDB Staging", "role": "rds", "host": _host("MONITOR_HOST_STAGING_RDS")},
        ],
    },
    {
        "group": "Others",
        "instances": [
            {"id": "i-k1ab2zd81llhjxrx0k24", "name": "Cisadane Web", "role": "web", "host": ""},
            {"id": "i-k1ah9q8qki7rtnjtc0qo", "name": "Mail Server", "role": "mail", "host": ""},
            {"id": "i-k1aj5f6zvz0ve19tyd0s", "name": "CHR", "role": "router", "host": ""},
        ],
    },
]

# --- Per-instance metrics ----------------------------------------------------
# Each template becomes one DescribeMetricLast call. WHICH set applies depends on
# what the instance actually is: an ECS box and an ApsaraDB RDS instance publish
# to different CloudMonitor namespaces under different metric names, so querying
# an RDS instance as if it were ECS returns no datapoints at all - the dashboard
# shows "-" forever and nothing is ever alerted on.

# ECS. Hypervisor CPU needs no agent; memory/disk require the CloudMonitor agent.
METRIC_TEMPLATES = [
    {
        # Hypervisor-level - works WITHOUT the CloudMonitor agent.
        "suffix": "cpu", "label": "CPU", "namespace": "acs_ecs_dashboard",
        "metric_name": "CPUUtilization", "period": "60", "stat": "Average",
        "threshold": 80.0, "comparison": ">", "unit": "%", "agent_required": False,
    },
    {
        "suffix": "mem", "label": "Memory", "namespace": "acs_ecs_dashboard",
        "metric_name": "memory_usedutilization", "period": "60", "stat": "Average",
        "threshold": 85.0, "comparison": ">", "unit": "%", "agent_required": True,
    },
    {
        "suffix": "disk", "label": "Disk", "namespace": "acs_ecs_dashboard",
        "metric_name": "diskusage_utilization", "period": "60", "stat": "Average",
        "threshold": 90.0, "comparison": ">", "unit": "%", "agent_required": True,
    },
]

# ApsaraDB RDS (instance ids like "pgm-..." / "rm-..."). The managed service
# reports these itself, so no CloudMonitor agent is involved.
#
# Period is deliberately BLANK by default: RDS granularity varies by instance
# (basic monitoring is 300s, enhanced 60s), and asking for a granularity an
# instance does not publish at returns an EMPTY result rather than an error —
# i.e. a silently blank dashboard. Omitting it lets CloudMonitor pick, which
# also yields the freshest datapoint. Pin it via RDS_METRIC_PERIOD if needed.
_RDS_PERIOD = _clean(os.getenv("RDS_METRIC_PERIOD", ""))

METRIC_TEMPLATES_RDS = [
    {
        "suffix": "cpu", "label": "CPU", "namespace": "acs_rds_dashboard",
        "metric_name": "CpuUsage", "period": _RDS_PERIOD, "stat": "Average",
        "threshold": 80.0, "comparison": ">", "unit": "%", "agent_required": False,
    },
    {
        "suffix": "mem", "label": "Memory", "namespace": "acs_rds_dashboard",
        "metric_name": "MemoryUsage", "period": _RDS_PERIOD, "stat": "Average",
        "threshold": 85.0, "comparison": ">", "unit": "%", "agent_required": False,
    },
    {
        "suffix": "disk", "label": "Disk", "namespace": "acs_rds_dashboard",
        "metric_name": "DiskUsage", "period": _RDS_PERIOD, "stat": "Average",
        "threshold": 90.0, "comparison": ">", "unit": "%", "agent_required": False,
    },
]

# Roles that are NOT ECS. Any role not listed here gets the ECS set above.
METRIC_TEMPLATES_BY_ROLE = {"rds": METRIC_TEMPLATES_RDS}

# Alibaba id prefixes that identify a non-ECS product (every ECS id starts with
# "i-"). Used only as a fallback when the registered role does not say.
_RDS_ID_PREFIXES = ("pgm-", "rm-")


def metric_templates_for(inst: dict) -> list:
    """The metric set for one instance: by role, else inferred from its id.

    The role is authoritative - register an instance as "rds" and it is scanned
    as RDS. The id-prefix fallback means an ApsaraDB instance registered under a
    generic role (e.g. "db") still reports, instead of silently producing no data.
    """
    role = (inst.get("role") or "").strip().lower()
    if role in METRIC_TEMPLATES_BY_ROLE:
        return METRIC_TEMPLATES_BY_ROLE[role]
    if (inst.get("id") or "").lower().startswith(_RDS_ID_PREFIXES):
        return METRIC_TEMPLATES_RDS
    return METRIC_TEMPLATES

# --- Service health checks ---------------------------------------------------
# Default service probes per ROLE. The monitor connects to the instance's `host`.
#   type "tcp"  -> connection succeeds on `port`
#   type "http" -> GET scheme://host:port`path` returns a status in `expect`
# These map to the containers/services each box runs (the docker service's
# published port). Refine ports/paths to match your actual setup.
# Ports below are overridable per role via env so a probe can be corrected without
# a code change; the defaults match this estate (Postgres not MySQL, the API on
# APP_HOST_PORT, and no TLS on the frontend yet).
def _id_map(name: str) -> dict:
    """Parse `id:value,id:value` per-instance probe overrides.

    Probe settings are per ROLE, which breaks as soon as one monitor watches two
    environments: the production monitor's `frontend` role puts sshd on 1818 and
    the vhost at cloud-monitoring.kpndomain.com, but Frontend *Staging* uses 22
    and test-cloud-monitoring.kpndomain.com. Without a per-instance escape hatch,
    pointing production at the staging boxes produces guaranteed false outages -
    refused SSH on the wrong port, and a 404 from nginx's default vhost.

    An env map rather than a column: it needs no migration, no UI, and it sits
    next to the other PROBE_* settings it overrides.
    """
    out = {}
    for pair in _clean(os.getenv(name, "")).split(","):
        key, _, value = pair.strip().partition(":")
        key, value = key.strip(), value.strip()
        if key and value:
            out[key] = value
    return out


PROBE_SSH_PORT_OVERRIDES = _id_map("PROBE_SSH_PORT_OVERRIDES")
PROBE_HTTP_HOST_OVERRIDES = _id_map("PROBE_HTTP_HOST_OVERRIDES")


def ssh_port_for_instance(inst: dict) -> int:
    """SSH port for ONE instance: its override, else its role's port, else 22."""
    raw = PROBE_SSH_PORT_OVERRIDES.get((inst.get("id") or "").strip())
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return ssh_port_for_role(inst.get("role", ""))


def http_host_for_instance(inst: dict, default: str) -> str:
    """`Host` header for ONE instance's HTTP probe, else the role default."""
    return PROBE_HTTP_HOST_OVERRIDES.get((inst.get("id") or "").strip()) or default


def ssh_port_for_role(role: str) -> int:
    """SSH port for one role: PROBE_<ROLE>_SSH_PORT, else PROBE_SSH_PORT, else 22.

    Hardened hosts commonly move sshd off 22 - and not uniformly across an estate,
    so this is per role rather than one global (e.g. FE/BE on 1818 while the DB box
    is still on 22). Symptom of getting it wrong: the probe reports
    ConnectionRefusedError, because the TCP RST proves the host WAS reached; a port
    blocked by a security group times out instead.

    The same value drives the on-breach diagnostics SSH connection, so a corrected
    probe port fixes evidence collection too.
    """
    default = _int("PROBE_SSH_PORT", 22)
    role = (role or "").strip().lower()
    return _int(f"PROBE_{role.upper()}_SSH_PORT", default) if role else default


def diag_ssh_port_for_instance(inst: dict) -> int:
    """Diagnostics SSH port for ONE instance - honours the per-instance override
    so a corrected probe port fixes evidence collection on that host too."""
    if DIAG_SSH_PORT_RAW:
        try:
            return int(DIAG_SSH_PORT_RAW)
        except ValueError:
            pass
    return ssh_port_for_instance(inst)


def diag_ssh_port_for_role(role: str) -> int:
    """SSH port for on-breach diagnostics.

    ``DIAG_SSH_PORT`` wins when explicitly set (diagnostics may legitimately use a
    different port than the probe); otherwise it follows the role's probe port, so
    correcting a non-standard sshd port in one place fixes both the SSH probe and
    evidence collection.
    """
    if DIAG_SSH_PORT_RAW:
        try:
            return int(DIAG_SSH_PORT_RAW)
        except ValueError:
            pass
    return ssh_port_for_role(role)


SERVICE_CHECKS_BY_ROLE = {
    "db": [
        {"name": "PostgreSQL", "type": "tcp", "port": _int("PROBE_DB_PORT", 5433)},
        {"name": "SSH", "type": "tcp", "port": ssh_port_for_role("db")},
    ],
    "frontend": [
        {"name": "HTTP", "type": "http", "scheme": "http",
         "port": _int("PROBE_FE_HTTP_PORT", 80), "path": "/", "expect": [200, 301, 302],
         "host_header": probe_http_host()},
        # No HTTPS check by default — staging is HTTP-only, so a 443 probe would
        # report a false outage. Set PROBE_FE_HTTPS=true once TLS is in place.
        *([{"name": "HTTPS", "type": "http", "scheme": "https", "port": 443,
            "path": "/", "expect": [200, 301, 302]}] if _b("PROBE_FE_HTTPS", False) else []),
        {"name": "SSH", "type": "tcp", "port": ssh_port_for_role("frontend")},
    ],
    "backend": [
        # The monitor cannot usually probe a published port on its OWN host: the
        # packet would have to hairpin back into the same container, which Docker's
        # bridge does not route (especially when published to a specific IP). That
        # yields a false "API down" for the box the monitor runs on, so this probe
        # is opt-out via PROBE_BE_API=false. The app's own health is already covered
        # by /api/ready, and a dead app would produce no scans at all.
        *([{"name": "API", "type": "http", "scheme": "http",
            "port": _int("PROBE_BE_API_PORT", 5050),
            "path": os.getenv("PROBE_BE_API_PATH", "/api/health").strip() or "/api/health",
            "expect": [200, 204]}] if _b("PROBE_BE_API", True) else []),
        {"name": "SSH", "type": "tcp", "port": ssh_port_for_role("backend")},
    ],
    "rds": [
        # Managed instance: no SSH, and the endpoint only answers if the monitor's
        # IP is on the RDS whitelist. Leave the instance host blank to skip this
        # probe and rely on metrics alone.
        {"name": "PostgreSQL", "type": "tcp", "port": _int("PROBE_RDS_PORT", 5432)},
    ],
    "web": [
        {"name": "HTTP", "type": "http", "scheme": "http", "port": 80, "path": "/", "expect": [200, 301, 302]},
        {"name": "HTTPS", "type": "http", "scheme": "https", "port": 443, "path": "/", "expect": [200, 301, 302]},
    ],
    "mail": [
        {"name": "SMTP", "type": "tcp", "port": 25},
        {"name": "Submission", "type": "tcp", "port": 587},
        {"name": "SMTPS", "type": "tcp", "port": 465},
        {"name": "IMAPS", "type": "tcp", "port": 993},
    ],
    "router": [
        {"name": "SSH", "type": "tcp", "port": ssh_port_for_role("router")},
        {"name": "API", "type": "tcp", "port": 8728},
        {"name": "Winbox", "type": "tcp", "port": 8291},
    ],
}


# The monitored inventory now lives in PostgreSQL (see models.py / the register
# page). The agents fetch enabled instances at scan time and expand them into
# the flat metric/service-check lists via the builders below. Each `instance` is
# a plain dict: {id, name, role, host, group}. INSTANCE_GROUPS above is retained
# only as seed data for `flask seed`.

def build_metrics(instances: list) -> list:
    """Expand instance dicts into per-metric scan descriptors (one per template)."""
    metrics = []
    for inst in instances:
        for tpl in metric_templates_for(inst):
            metrics.append({
                "key": f"{inst['id']}_{tpl['suffix']}",
                "label": tpl["label"],
                "group": inst.get("group", "Ungrouped"),
                "instance_id": inst["id"],
                "instance_name": inst["name"],
                "namespace": tpl["namespace"],
                "metric_name": tpl["metric_name"],
                "period": tpl["period"],
                "dimensions": f'[{{"instanceId":"{inst["id"]}"}}]',
                "stat": tpl["stat"],
                "threshold": tpl["threshold"],
                "comparison": tpl["comparison"],
                "unit": tpl["unit"],
                "agent_required": tpl["agent_required"],
            })
    return metrics


def build_service_checks(instances: list) -> list:
    """Expand instance dicts into per-service health-probe descriptors by role."""
    checks = []
    for inst in instances:
        host = (inst.get("host") or "").strip()
        for svc in SERVICE_CHECKS_BY_ROLE.get(inst.get("role", ""), []):
            # Role defaults, then this instance's overrides (see _id_map).
            port = svc.get("port")
            if svc["name"] == "SSH":
                port = ssh_port_for_instance(inst)
            # Only checks that declare a "host_header" are vhost-aware (the FE
            # HTTP probe). The instance override applies even when the ROLE
            # default is empty: PROBE_FE_HTTP_HOST= (probe by IP) used to switch
            # the overrides off too, so the HA pilot probed Frontend Staging by
            # IP and reported nginx's default-vhost 404 while production, with
            # the same override, reported it up.
            host_header = None
            if "host_header" in svc:
                host_header = http_host_for_instance(inst, svc["host_header"] or "") or None
            checks.append({
                "key": f"{inst['id']}_{svc['name'].lower().replace(' ', '_')}",
                "group": inst.get("group", "Ungrouped"),
                "instance_id": inst["id"],
                "instance_name": inst["name"],
                "name": svc["name"],
                "type": svc["type"],
                "host": host,
                "port": port,
                "scheme": svc.get("scheme", "http"),
                "path": svc.get("path", "/"),
                "expect": svc.get("expect", [200]),
                # Only set for name-based vhosts; None means "probe by IP".
                "host_header": host_header,
            })
    return checks


def credentials_present() -> bool:
    return bool(ACCESS_KEY_ID and ACCESS_KEY_SECRET)


# --- High availability (two nodes, one in each zone) -------------------------
# Every setting here defaults to TODAY's single-node behaviour, so the running
# production deployment is unchanged until each one is switched on deliberately.
# See Docs/HA-READINESS.md for the rule-by-rule reasoning.

# R5. The scan job must run ONCE per cycle across the whole deployment, not once
# per node: two scanners means duplicate scan rows, duplicate alert emails and
# two rounds of SSH diagnostics against every monitored host each cycle.
#
# A lock rather than a designated active node. "Zone A active, Zone B standby"
# was the obvious answer and is the wrong one for a MONITOR: a standby that is
# not scanning cannot see the outage that killed Zone A, which is exactly the
# 2026-11-25 incident this codebase already carries defences for. With a lock
# the leader is re-elected every cycle, so the surviving node takes over within
# one interval and nobody has to notice.
SCAN_LEADER_LOCK = _b("SCAN_LEADER_LOCK", False)
# Postgres advisory locks are keyed by a 64-bit integer, global to the database.
# Change it only if another application shares this database and collides.
SCAN_LEADER_LOCK_KEY = _int("SCAN_LEADER_LOCK_KEY", 7310011)

# The lock alone does NOT give one scan per interval, and that is easy to miss:
# it only stops two nodes scanning AT THE SAME MOMENT. Two nodes started a few
# seconds apart each tick on their own schedule, each takes the lock
# uncontended, and the fleet quietly runs two scans and two alert emails per
# interval — which is exactly what a first run of this showed.
#
# So the leader also asks whether a scan is DUE: still holding the lock, it
# re-reads the last run's timestamp and stands down if the cycle has already
# been covered. A fraction rather than the whole interval because APScheduler
# fires a little early or late and a cycle takes time to write its row; 0.75
# leaves room for both without opening a window for a second scan.
SCAN_DUE_FRACTION = float(_clean(os.getenv("SCAN_DUE_FRACTION", "0.75")) or 0.75)

# R6 / optional. Redis is a CACHE here and never a source of truth: the app must
# start, scan and serve with REDIS_URL unset, unreachable or empty. Used for
# (a) the leader lock when SCAN_LEADER_BACKEND=redis, and (b) a short-TTL cache
# in front of /api/status, which both nodes otherwise rebuild from the same rows
# on every dashboard poll.
REDIS_URL = _clean(os.getenv("REDIS_URL", ""))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", "")  # verbatim; may contain '#'
# "postgres" (default) or "redis". Postgres is already a hard dependency — if it
# is down there is nothing to scan into — so it is the safer place to hold the
# lock. Redis is offered because the platform standard asks for it.
SCAN_LEADER_BACKEND = _clean(os.getenv("SCAN_LEADER_BACKEND", "postgres")).lower()
# 0 disables the cache even when REDIS_URL is set.
STATUS_CACHE_SECONDS = _int("STATUS_CACHE_SECONDS", 0)

# R1. Hops in front of this app that may set X-Forwarded-*. After cutover that is
# WAF -> ALB -> FE nginx (3), plus the ALB's internal listener on the FE->BE leg.
# 0 keeps Werkzeug's own behaviour (trust nothing), which is correct today.
# Getting this wrong in either direction matters: too low and request.scheme
# reads "http" behind TLS, which silently disables Flask-WTF's HTTPS referer
# check; too high and a client can forge its own source address.
TRUST_PROXY_HOPS = _int("TRUST_PROXY_HOPS", 0)

# Graceful stop. On SIGTERM the node first reports NOT ready so the load balancer
# drains it, then finishes in-flight work. 0 = exit immediately (today).
# The ALB's connection draining is 30 s, so ~25 s leaves room to exit first.
DRAIN_SECONDS = _int("DRAIN_SECONDS", 0)

# Two BE nodes double the connections this app opens against ApsaraDB. Unset
# leaves SQLAlchemy's own default (pool_size 5, max_overflow 10) exactly as it
# is today; set it from env and check it against the instance's max_connections.
PG_POOL_MAX = _int("PG_POOL_MAX", 0)

# How long the database may be unreachable before /health/ready reports 503.
#
# A readiness probe should mean "this node is worse than its peers". Every node
# of every app checks the SAME managed instance, so a plain DB check turns one
# ApsaraDB failover into every node in the fleet going unhealthy at the same
# moment, leaving the load balancer with nowhere to send traffic — worse than no
# check at all, because pool_pre_ping would have carried most requests through.
# A grace window keeps the node in service for a brief failover and only sheds
# it once the fault is really this node's.
READY_DB_GRACE_SECONDS = _int("READY_DB_GRACE_SECONDS", 0)


_INSECURE_SECRET_KEY = "dev-insecure-change-me"


def validate_startup() -> tuple[list, list]:
    """Fail-fast configuration check. Returns ``(errors, warnings)``.

    Production requirements are only enforced when MOCK_MODE is off, so local
    dev/tests (which run in mock mode) are never blocked. ``errors`` are fatal
    (the app refuses to boot); ``warnings`` are logged but non-fatal.

    This closes the "silent fallback to mock" footgun: without these checks a
    live deployment with a missing/typo'd AccessKey would quietly synthesise
    fake metrics and send nothing, while appearing healthy.
    """
    errors: list = []
    warnings: list = []

    # SECRET_KEY must never be the shipped default, in any mode that isn't a
    # throwaway mock run (a weak signing key is a full session-forgery bypass).
    if not MOCK_MODE and (not SECRET_KEY or SECRET_KEY == _INSECURE_SECRET_KEY):
        errors.append(
            "SECRET_KEY must be set to a strong random value in production "
            '(python -c "import secrets; print(secrets.token_urlsafe(48))")')

    # HA settings are checked in every mode: a leader lock that silently does not
    # hold is the one failure here that looks exactly like success — both nodes
    # scan, and you find out from the duplicate alert emails.
    if SCAN_LEADER_BACKEND not in ("postgres", "redis"):
        errors.append(
            f"SCAN_LEADER_BACKEND={SCAN_LEADER_BACKEND!r} is not understood "
            "(use 'postgres' or 'redis')")
    if SCAN_LEADER_LOCK and SCAN_LEADER_BACKEND == "redis" and not REDIS_URL:
        errors.append(
            "SCAN_LEADER_BACKEND=redis needs REDIS_URL — without it the lock "
            "cannot be held and EVERY node would scan and alert")
    if STATUS_CACHE_SECONDS and not REDIS_URL:
        warnings.append(
            "STATUS_CACHE_SECONDS is set but REDIS_URL is empty — /api/status "
            "is not cached (each node rebuilds it per poll)")
    if TRUST_PROXY_HOPS < 0:
        errors.append("TRUST_PROXY_HOPS cannot be negative")

    if MOCK_MODE:
        return errors, warnings

    if not credentials_present():
        errors.append(
            "ALIBABA_ACCESS_KEY_ID / ALIBABA_ACCESS_KEY_SECRET are required when "
            "MOCK_MODE=false (otherwise the app cannot reach CloudMonitor/DirectMail)")
    if not DM_ACCOUNT_NAME and not smtp_configured():
        errors.append(
            "An alert email transport is required when MOCK_MODE=false: set the "
            "SMTP_* vars (SMTP_HOST/SMTP_USER/…) or DM_ACCOUNT_NAME (DirectMail sender)")
    if not oidc_configured() and not DEV_LOGIN_ENABLED and not LOCAL_LOGIN_ENABLED:
        errors.append(
            "OIDC_DISCOVERY_URL / OIDC_CLIENT_ID / OIDC_REDIRECT_URI (DWS Hub SSO) "
            "are required when DEV_LOGIN_ENABLED and LOCAL_LOGIN_ENABLED are both "
            "false — no one could sign in otherwise")

    if DEV_LOGIN_ENABLED:
        warnings.append(
            "DEV_LOGIN_ENABLED=true in a live (non-mock) deployment — the "
            "no-password dev-login bypass is active; set it false in production")
    if not SESSION_COOKIE_SECURE:
        warnings.append(
            "SESSION_COOKIE_SECURE=false in a live deployment — session cookies "
            "will be transmitted over plain HTTP")
    if not ALERT_RECIPIENTS:
        warnings.append(
            "ALERT_RECIPIENTS is empty — breach/outage alerts will be composed "
            "but delivered to no one")

    return errors, warnings
