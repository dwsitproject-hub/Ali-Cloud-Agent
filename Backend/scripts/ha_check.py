"""HA self-check, run inside the app image on the node you are checking.

    docker compose -f docker-compose.ha.backend.yml exec app \
        python Backend/scripts/ha_check.py

Checks what a node can know about itself. It is not a substitute for the
two-node tests (save on one node and read on the other, stop a container
mid-use, confirm each job ran once) — it is the thing you run first so those
tests are not spent discovering a typo in an env file.

Exit code 0 when nothing FAILED. WARN never fails the run: a warning is usually
"this is fine on one node and will not be on two".
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import socket
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_results: list[tuple[str, str, str]] = []

# The VPC, inside which a Docker bridge network hides real routes (R8).
_VPC = ipaddress.ip_network("172.16.0.0/12")


def ok(name, detail=""):
    _results.append(("PASS", name, detail))


def warn(name, detail=""):
    _results.append(("WARN", name, detail))


def fail(name, detail=""):
    _results.append(("FAIL", name, detail))


def check_secret(config):
    if config.MOCK_MODE:
        warn("secret key", "MOCK_MODE is on; not checked")
    elif config.SECRET_KEY and config.SECRET_KEY != config._INSECURE_SECRET_KEY:
        ok("secret key", "set and not the shipped default")
    else:
        fail("secret key", "the shipped default — sessions are forgeable")
    # "Signed out when the other zone answers / different JWT_SECRET on the
    # backends" is in the guideline's own troubleshooting table, and "verify it
    # by hand" is not a check. A node cannot read its peer's key, but it can
    # print a fingerprint: run this on both and compare the two lines. The
    # fingerprint is a salted digest truncated to 12 hex characters — it
    # identifies the key without being usable to recover it.
    digest = hashlib.sha256(
        b"cam-ha-check-v1|" + (config.SECRET_KEY or "").encode()).hexdigest()[:12]
    ok("secret key fingerprint",
       f"{digest} — must be the SAME on both backend nodes, or a user served "
       "by the other zone is signed out")


def check_leader(config, app):
    if not config.SCAN_LEADER_LOCK:
        warn("scan leader lock",
             "off — correct for ONE node; with two, every container scans and "
             "every one of them emails about the same breach")
        return
    if config.SCAN_LEADER_BACKEND == "redis" and not config.REDIS_URL:
        fail("scan leader lock", "backend=redis but REDIS_URL is empty")
        return
    import leader
    try:
        # Inside an app context: the Postgres backend reaches for db.engine, and
        # a leadership call that falls over yields True exactly as a successful
        # one does — so without last_outcome this check reports PASS on a lock
        # that was never taken.
        with app.app_context():
            with leader.scan_leadership():
                pass
    except Exception as exc:
        fail("scan leader lock", f"{type(exc).__name__}: {exc}")
        return

    outcome = leader.last_outcome()
    if outcome == "held":
        ok("scan leader lock",
           f"{config.SCAN_LEADER_BACKEND}: taken and released by {leader.NODE_ID}")
    elif outcome == "not-held":
        ok("scan leader lock",
           f"{config.SCAN_LEADER_BACKEND}: held by another node — which is "
           "itself proof it works")
    else:
        fail("scan leader lock",
             f"{config.SCAN_LEADER_BACKEND}: could not be evaluated "
             f"({outcome}), so every node would scan unguarded")


def check_db(config, app):
    from sqlalchemy import text

    from db import db
    with app.app_context():
        try:
            db.session.execute(text("SELECT 1"))
            ok("database", "reachable")
        except Exception as exc:
            fail("database", f"{type(exc).__name__}: {exc}")
            return
        try:
            current = db.session.execute(
                text("SELECT version_num FROM alembic_version")).scalar()
            ok("migrations", f"at {current}")
        except Exception:
            fail("migrations", "no alembic_version row — migrations not applied")
        try:
            maxc = db.session.execute(text("SHOW max_connections")).scalar()
        except Exception:
            maxc = None
    if config.PG_POOL_MAX > 0:
        detail = f"PG_POOL_MAX={config.PG_POOL_MAX} per container"
        if maxc:
            detail += (f"; instance max_connections={maxc} — budget for every "
                       "container on BOTH nodes, plus anything else using it")
        ok("connection budget", detail)
    else:
        warn("connection budget",
             "PG_POOL_MAX unset (SQLAlchemy default: 5 + 10 overflow per "
             f"container); instance max_connections={maxc or 'unknown'}")

    host = urlsplit(config.DATABASE_URL.replace("postgresql+psycopg2://",
                                                "postgresql://")).hostname or ""
    if _is_ip(host):
        warn("database by name", f"DATABASE_URL points at a literal IP ({host})")
    else:
        ok("database by name", host or "(unset)")
    if "sslmode" in config.DATABASE_URL:
        ok("database TLS", "sslmode is set in DATABASE_URL")
    else:
        warn("database TLS", "no sslmode in DATABASE_URL")


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def check_docker_subnet():
    """This container's own address, against the VPC range (R8).

    A default Docker bridge lands in 172.17-172.31, inside 172.16.0.0/12, and
    the host then loses the routes to ApsaraDB, the Synology and the office —
    silently, which is what makes it worth a check rather than a comment.
    """
    try:
        addr = socket.gethostbyname(socket.gethostname())
    except Exception as exc:
        warn("docker subnet", f"could not read this container's address: {exc}")
        return
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        warn("docker subnet", f"unexpected address {addr!r}")
        return
    if ip in _VPC:
        fail("docker subnet",
             f"this container is {addr}, inside the VPC's {_VPC} — pin the "
             "compose network to the /24 Infra assigned (CAM_SUBNET)")
    else:
        ok("docker subnet", f"{addr}, outside {_VPC}")


def check_bind(config):
    """The published address must be this server's own, never 0.0.0.0.

    The guideline's troubleshooting table has "frontend container exits with
    code 255 / bound to another server's IP (a copied setting)" — settings get
    copied between nodes, and a bind address is the one value that must not be.
    """
    bind = os.getenv("CAM_BIND_IP", "")
    if not bind:
        warn("bind address",
             "CAM_BIND_IP unset — the port is published on 0.0.0.0, so on a "
             "shared server this app answers on every address the host has")
        return
    if _is_ip(bind):
        ok("bind address", bind)
    else:
        fail("bind address", f"{bind!r} is not an IP address")


def check_health(app):
    client = app.test_client()
    for path in ("/health/live", "/api/health"):
        r = client.get(path)
        (ok if r.status_code == 200 else fail)(
            f"health {path}", f"HTTP {r.status_code}")
    for path in ("/health/ready", "/api/ready"):
        r = client.get(path)
        if r.status_code in (200, 503):
            ok(f"health {path}", f"HTTP {r.status_code} (503 is a valid answer)")
        else:
            fail(f"health {path}", f"HTTP {r.status_code}")
    # R3: the backend must serve nothing but /api and the health paths.
    r = client.get("/")
    if r.status_code == 404:
        ok("api-only backend", "/ is 404")
    else:
        fail("api-only backend", f"/ answered HTTP {r.status_code}, expected 404")


def check_drain(config):
    graceful = int(os.getenv("GUNICORN_GRACEFUL_TIMEOUT", "30"))
    # Docker's default stop grace is 10 s, and it is the timeout that actually
    # ends the process: a 10 s drain inside a 10 s grace is SIGKILLed exactly as
    # it finishes. The compose files set 30 s; this reports what this container
    # was actually given, which is the only number that matters on the node.
    grace = os.getenv("STOP_GRACE_PERIOD", "")
    if grace:
        ok("stop grace period", f"{grace} (drain {config.DRAIN_SECONDS}s)")
    else:
        warn("stop grace period",
             "STOP_GRACE_PERIOD not set in this container's environment; if the "
             "compose file does not set stop_grace_period either, docker "
             "SIGKILLs at 10 s and the drain never completes")
    if config.DRAIN_SECONDS <= 0:
        warn("graceful stop",
             "DRAIN_SECONDS=0 — SIGTERM exits at once, so a rolling release "
             "drops the requests already in flight")
    elif config.DRAIN_SECONDS >= graceful:
        fail("graceful stop",
             f"DRAIN_SECONDS={config.DRAIN_SECONDS} >= graceful timeout "
             f"{graceful}: the master SIGKILLs the worker mid-drain")
    else:
        ok("graceful stop",
           f"{config.DRAIN_SECONDS}s drain, {graceful}s graceful timeout")


def check_proxy(config):
    if config.TRUST_PROXY_HOPS == 0:
        warn("trust proxy",
             "TRUST_PROXY_HOPS=0 — correct when nothing fronts this node; "
             "behind WAF -> ALB -> FE nginx it means request.scheme reads "
             "'http' under TLS, which disables the HTTPS referer check")
    else:
        ok("trust proxy", f"{config.TRUST_PROXY_HOPS} hop(s)")


def check_redis(config):
    import cache
    st = cache.status()
    if not st["configured"]:
        ok("redis", "not configured — this app needs none (R6: cache only)")
    elif st["connected"]:
        ok("redis", "connected")
    elif config.SCAN_LEADER_BACKEND == "redis" and config.SCAN_LEADER_LOCK:
        fail("redis", "unreachable and the scan lock depends on it")
    else:
        warn("redis", "configured but unreachable; the app degrades to no cache")


def check_diagnostics():
    """Whether this node can collect on-breach evidence when it holds the lock.

    Judged by diagnostics.key_status() - the same call /health/ready reports -
    and NOT by "is /run/secrets non-empty", which passed on a node where the key
    was copied in but diagnostics was never switched on. Off is a WARN (a
    choice); switched on but unable to work is a FAIL.
    """
    import diagnostics
    state, detail = diagnostics.key_status()
    if state == "ok":
        ok("diagnostics key", detail)
    elif state == "off":
        warn("diagnostics key", detail)
    else:
        fail("diagnostics key", f"{state}: {detail}")


def main() -> int:
    import config
    from app import create_app

    app = create_app()

    check_secret(config)
    check_leader(config, app)
    check_db(config, app)
    check_docker_subnet()
    check_bind(config)
    check_health(app)
    check_drain(config)
    check_proxy(config)
    check_redis(config)
    check_diagnostics()

    width = max(len(name) for _, name, _ in _results)
    failed = 0
    for level, name, detail in _results:
        if level == "FAIL":
            failed += 1
        print(f"{level:4}  {name:<{width}}  {detail}")
    counts = {lvl: sum(1 for x in _results if x[0] == lvl)
              for lvl in ("PASS", "WARN", "FAIL")}
    print(f"\n{counts['PASS']} passed, {counts['WARN']} warnings, "
          f"{counts['FAIL']} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
