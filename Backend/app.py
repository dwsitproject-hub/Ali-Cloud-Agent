"""Cloud Agent Monitoring - Flask app factory (API-only backend).

This is the BACKEND: a JSON API + auth. The UI is a separate static frontend
(``Frontend/``, served by its own nginx) that calls this API cross-origin.

Endpoints (JSON API blueprint ``main``)
  GET  /api/status    latest scan + alert + history (JSON)
  POST /api/scan      run Agent 1 now (optional ?auto_alert=true)
  POST /api/send      run Agent 2 now against the latest scan (the "Send" button)
  GET  /api/csrf      current CSRF token (for the SPA's state-changing calls)
  GET  /api/health    liveness probe (public)
  GET  /api/ready     readiness: DB + scan freshness (public)

``create_app()`` builds the Flask app; ``_bootstrap(app)`` starts the scheduler,
which runs the first scan immediately in a background thread so the server
begins serving right away. Keep the scheduler to a SINGLE process.
"""
from __future__ import annotations

import atexit
import logging
import os
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, Flask, jsonify, redirect, request, url_for
from flask_cors import CORS
from flask_login import LoginManager, current_user
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFProtect, generate_csrf
from werkzeug.middleware.proxy_fix import ProxyFix

import config
import scheduler
import seed
import state
from agents import agent2_alerter
from db import db

# Endpoints reachable without a login session.
_PUBLIC_ENDPOINTS = {
    "static", "main.health", "main.ready",
    # The load balancer's own probe paths (see Docs/HA-READINESS.md). Same
    # handlers as /api/health and /api/ready; the ALB is specified against these.
    "main.health_live", "main.health_ready",
    "auth.login", "auth.info", "auth.dev_login", "auth.logout",
    "auth.oidc_login", "auth.oidc_callback", "auth.password_login",
}

# --- Graceful stop -----------------------------------------------------------
# Set on SIGTERM. While draining, readiness reports 503 so the load balancer
# stops sending new requests to this node, but liveness stays 200 and in-flight
# work is allowed to finish — a scan cycle may be tens of seconds into SSH
# collection and holding the scan lock.
_draining = threading.Event()

# When the database first started failing, for READY_DB_GRACE_SECONDS. Every
# node of every application probes the SAME managed instance, so an unguarded DB
# check turns one ApsaraDB failover into every node going unhealthy at once and
# the load balancer having nowhere left to send traffic.
_db_failing_since: float | None = None
_db_state_lock = threading.Lock()

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

_BASE_DIR = Path(__file__).resolve().parent  # for the Alembic migrations dir

main_bp = Blueprint("main", __name__)


@main_bp.route("/api/csrf")
def csrf():
    """Hand the SPA a CSRF token for its POST/PATCH/DELETE calls.

    Login-required (so it rides the authenticated session); the token is bound
    to that session and echoed back in the ``X-CSRFToken`` header."""
    return jsonify(csrf_token=generate_csrf())


@main_bp.route("/api/health")
def health():
    """Liveness: the process is up and serving. Always 200 (public)."""
    return jsonify(ok=True)


@main_bp.route("/health/live")
def health_live():
    """Liveness on the path the load balancer is configured against (public).

    Deliberately identical to ``/api/health``: the ALB's BE health check and the
    container healthcheck must agree on what "up" means, and a second definition
    is a second thing to get wrong. Still 200 while draining — the process IS
    alive, it is only refusing new traffic."""
    return jsonify(ok=True)


def _diag_key_state() -> str:
    """diagnostics.key_status()'s state, for readiness: reported, never fatal.

    Two backend nodes means two copies of the key, and whichever node holds the
    scan lock is the one that collects evidence - so a node that cannot collect
    produces alerts with an empty evidence section rather than an error anyone
    would notice. This used to report "ok" for any file in /run/secrets, which
    is also true on a node where diagnostics was never switched on.
    """
    try:
        import diagnostics
        return diagnostics.key_status()[0]
    except Exception:
        return "unknown"


def _readiness() -> tuple[dict, int]:
    """Shared body of ``/api/ready`` and ``/health/ready``.

    Verifies DB connectivity and reports how stale the last scan is (a proxy for
    scheduler liveness). Scan staleness is reported but never fatal — a fresh
    boot legitimately has no scan yet, and with the leader lock on, a node that
    is not the leader never writes one.

    A database failure sheds this node only once it has lasted longer than
    READY_DB_GRACE_SECONDS. Readiness should mean "this node is worse than its
    peers"; a shared managed instance going away briefly is not that, and
    answering 503 across the whole fleet at once leaves the load balancer with
    no node to pick. pool_pre_ping already recovers the dropped sessions.
    """
    global _db_failing_since
    from sqlalchemy import text

    checks = {}
    ok = True

    try:
        db.session.execute(text("SELECT 1"))
        checks["db"] = "ok"
        with _db_state_lock:
            _db_failing_since = None
    except Exception as exc:  # pragma: no cover - exercised only when DB is down
        checks["db"] = f"error: {type(exc).__name__}"
        now = time.monotonic()
        with _db_state_lock:
            if _db_failing_since is None:
                _db_failing_since = now
            failing_for = now - _db_failing_since
        checks["db_failing_seconds"] = round(failing_for, 1)
        if failing_for >= config.READY_DB_GRACE_SECONDS:
            ok = False
        else:
            # Inside the grace window: still in service, but say so plainly so
            # this is never mistaken for a healthy database.
            checks["db_within_grace"] = True

    age = None
    stale = None
    try:
        snap = state.snapshot()
        last = snap.get("last_scan")
        if last and last.get("scanned_at"):
            scanned = datetime.fromisoformat(last["scanned_at"])
            if scanned.tzinfo is None:
                scanned = scanned.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - scanned).total_seconds()
            # Stale if we've missed ~3 scan intervals.
            stale = age > config.SCAN_INTERVAL_MINUTES * 60 * 3
    except Exception:  # DB error already reflected above
        pass
    checks["last_scan_age_seconds"] = age
    checks["scan_stale"] = stale

    # The fleet's readiness documents report a `files` key beside `db` (PM:
    # {"ok":true,"db":"ok","files":"smb2"}), because a backend whose shared
    # upload mount is missing would write to local disk and must leave the load
    # balancer. This app has no uploads and needs no Synology mount, so the
    # honest answer is "none" rather than a mount invented to match the shape —
    # but the key is here so a reader comparing nodes across apps is not left
    # wondering whether the check is missing or the dependency is.
    #
    # The diagnostics SSH key IS a file dependency, and a missing one is
    # reported, never fatal: without it the on-breach evidence is empty, which
    # is a degraded alert, not an unservable node.
    checks["files"] = "none (no shared file store)"
    checks["diag_key"] = _diag_key_state()

    if _draining.is_set():
        checks["draining"] = True
        ok = False

    return {"ok": ok, "checks": checks}, (200 if ok else 503)


@main_bp.route("/api/ready")
def ready():
    """Readiness: dependencies are healthy (public)."""
    payload, code = _readiness()
    return jsonify(payload), code


@main_bp.route("/health/ready")
def health_ready():
    """Readiness on the path the ALB's backend server group checks (public)."""
    payload, code = _readiness()
    return jsonify(payload), code


_STATUS_CACHE_KEY = "cam:status"


@main_bp.route("/api/status")
def status():
    # The dashboard polls this, and with two backend nodes both rebuild the same
    # document from the same rows on every poll. When Redis is configured, share
    # it for a few seconds. Off by default; identical for every signed-in user,
    # so nothing user-specific is cached. Staleness is bounded by the TTL and
    # the page refreshes on its own anyway.
    if config.STATUS_CACHE_SECONDS > 0:
        import cache
        cached = cache.get_json(_STATUS_CACHE_KEY)
        if cached is not None:
            cached["cached"] = True
            return jsonify(cached)

    snap = _build_status()
    if config.STATUS_CACHE_SECONDS > 0:
        import cache
        cache.set_json(_STATUS_CACHE_KEY, snap, config.STATUS_CACHE_SECONDS)
    return jsonify(snap)


def _build_status() -> dict:
    snap = state.snapshot()
    snap["config"] = {
        "mode": "mock" if (config.MOCK_MODE or not config.credentials_present()) else "live",
        "interval_minutes": config.SCAN_INTERVAL_MINUTES,
        "auto_alert_on_breach": config.AUTO_ALERT_ON_BREACH,
        "recipients": config.ALERT_RECIPIENTS,
    }
    # Root cause + steps for the dashboard's attention band. Served rather than
    # duplicated in JS so the page and the alert email cannot drift apart.
    import guidance
    snap["guidance"] = guidance.for_api()
    return snap


@main_bp.route("/api/scan", methods=["POST"])
def scan_now():
    auto = request.args.get("auto_alert", "false").lower() in ("1", "true", "yes")
    scan = scheduler.run_scan_job(auto_alert=auto)
    return jsonify(scan)


@main_bp.route("/api/send", methods=["POST"])
def send_now():
    """The Send button - fire Agent 2 against the most recent scan."""
    snap = state.snapshot()
    scan = snap.get("last_scan")
    if not scan:
        scan = scheduler.run_scan_job(auto_alert=False)  # nothing scanned yet
    try:
        import diagnostics
        scan["diagnostics"] = diagnostics.collect_for_scan(scan)
    except Exception:
        logging.getLogger("main").exception("diagnostics collection failed")
    alert = agent2_alerter.send_alert(scan)
    alert["trigger"] = "manual"
    state.set_last_alert(alert)
    return jsonify(alert)


def create_app() -> Flask:
    """Build and configure the Flask application."""
    # Fail fast on an unsafe/incomplete production configuration before we bind
    # to the DB or start serving (see config.validate_startup).
    errors, warnings = config.validate_startup()
    for w in warnings:
        logging.getLogger("config").warning("config: %s", w)
    if errors:
        raise RuntimeError(
            "Refusing to start — invalid production configuration:\n  - "
            + "\n  - ".join(errors))

    # No template/static folders: this backend serves JSON only. The UI is the
    # separate static frontend in Frontend/ (its own nginx).
    app = Flask(__name__)

    # Recover from stale/closed pooled connections (managed Postgres drops idle
    # ones); pre_ping validates before use, recycle caps connection age.
    engine_options = {"pool_pre_ping": True, "pool_recycle": 280}
    if config.PG_POOL_MAX > 0:
        # Two backend nodes double the connections this app opens against the
        # instance. Unset leaves SQLAlchemy's own defaults, i.e. today's
        # behaviour; set it and check the sum against max_connections.
        engine_options["pool_size"] = config.PG_POOL_MAX
        engine_options["max_overflow"] = 0

    app.config.update(
        SECRET_KEY=config.SECRET_KEY,
        SQLALCHEMY_DATABASE_URI=config.DATABASE_URL,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS=engine_options,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE=config.SESSION_COOKIE_SAMESITE,
        SESSION_COOKIE_SECURE=config.SESSION_COOKIE_SECURE,
    )

    # Behind WAF -> ALB -> FE nginx (and the ALB's internal FE->BE listener) the
    # client address and scheme arrive in X-Forwarded-*. Trust exactly as many
    # hops as are really in front of this node and no more: too few and
    # request.scheme reads "http" under TLS, which silently stops Flask-WTF
    # applying its HTTPS referer check; too many and a client can forge its own
    # source address by sending the header itself. 0 (today's single-node
    # deployment, where nothing is trusted) leaves Werkzeug untouched.
    if config.TRUST_PROXY_HOPS > 0:
        hops = config.TRUST_PROXY_HOPS
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops,
                                x_host=hops, x_port=hops, x_prefix=0)
        logging.getLogger("config").info(
            "trusting X-Forwarded-* from %s proxy hop(s)", hops)

    # Allow the separate frontend origin to call the API with credentials
    # (session cookie). Never "*" with credentials; pin to CORS_ORIGINS.
    CORS(app, resources={r"/api/*": {"origins": config.CORS_ORIGINS},
                         r"/auth/*": {"origins": config.CORS_ORIGINS}},
         supports_credentials=True,
         allow_headers=["Content-Type", "X-CSRFToken"],
         methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"])

    db.init_app(app)
    # Import models so Flask-Migrate's autogenerate sees every table.
    import models  # noqa: F401
    Migrate(app, db, directory=str(_BASE_DIR / "migrations"))
    seed.register_cli(app)

    # --- Auth: CSRF + login session ---
    csrf = CSRFProtect(app)

    login_manager = LoginManager(app)
    login_manager.login_view = "auth.login"

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(models.User, user_id)

    @login_manager.unauthorized_handler
    def _unauthorized():
        # JSON for API callers (the dashboard polls /api/*); redirect for pages.
        if request.path.startswith("/api/"):
            return jsonify(error="authentication required"), 401
        return redirect(url_for("auth.login"))

    @app.before_request
    def _require_login():
        # Let CORS preflights through untouched (they carry no auth).
        if request.method == "OPTIONS":
            return None
        # No route matched: let Flask answer 404 rather than redirecting an
        # anonymous caller to the login page. R3's check for an API-only backend
        # is "open http://<BE>:<port>/ — anything but 404 fails", and a backend
        # that answers "/" with a 302 to the frontend both fails that check and
        # advertises the frontend URL to anyone who probes the port.
        if request.endpoint is None:
            return None
        if request.endpoint in _PUBLIC_ENDPOINTS:
            return None
        if current_user.is_authenticated:
            return None
        return _unauthorized()

    from auth.sso import auth_bp, init_oauth
    from auth import local as local_auth   # adds /auth/password-login to auth_bp
    local_auth.register_cli(app)
    # Exempt from the token check: the token needs a session, and this route is
    # what creates one. It requires a JSON body instead (see auth/local.py).
    csrf.exempt(local_auth.password_login)
    from instances_api import instances_bp
    from history_api import history_bp
    from containers_api import containers_api_bp
    app.register_blueprint(main_bp)
    app.register_blueprint(instances_bp)
    app.register_blueprint(history_bp)
    app.register_blueprint(containers_api_bp)
    app.register_blueprint(auth_bp)
    # Register the DWS Hub OIDC client (Authorization Code + PKCE public client).
    init_oauth(app)
    return app


_previous_sigterm = None


def _drain_and_exit(signum, _frame) -> None:
    """SIGTERM: leave the load balancer's rotation, THEN let the server stop.

    Order matters. Readiness has to start failing first, because the ALB only
    learns this node is going away by probing it — at the agreed 2 s interval
    and threshold of 2 it stops sending new requests about four seconds later.
    Exiting the instant SIGTERM arrives is what makes a rolling release drop the
    requests that were already in flight.

    The waiting happens on a background thread and this handler returns at once,
    so the WSGI server keeps serving during the drain. When the wait is over the
    server's own SIGTERM handler is put back and the signal re-raised, so
    gunicorn performs its normal graceful shutdown rather than being bypassed.
    Keep DRAIN_SECONDS below gunicorn's --graceful-timeout (default 30 s), or
    the master SIGKILLs the worker before it can finish.

    The scheduler is stopped without waiting for a cycle in flight: that cycle
    holds the scan lock, the lock is released when the process ends either way,
    and the other node then takes the next cycle.
    """
    if _draining.is_set():
        return
    _draining.set()
    # Put the server's own handler back NOW, while we are still on the main
    # thread: signal.signal() raises "signal only works in main thread" from the
    # drain thread, and the first version of this did exactly that — the thread
    # died, nothing re-raised SIGTERM, and docker SIGKILLed the container (137).
    # A second SIGTERM during the drain therefore goes straight to gunicorn,
    # which is the right reading of pressing stop twice.
    try:
        signal.signal(
            signal.SIGTERM,
            _previous_sigterm if callable(_previous_sigterm) else signal.SIG_DFL)
    except ValueError:  # pragma: no cover - not the main thread
        pass
    logging.getLogger("shutdown").info(
        "SIGTERM: readiness now reports 503; draining for %ss",
        config.DRAIN_SECONDS)
    threading.Thread(target=_finish_drain, name="drain", daemon=True).start()


def _finish_drain() -> None:
    log = logging.getLogger("shutdown")
    if config.DRAIN_SECONDS > 0:
        time.sleep(config.DRAIN_SECONDS)
    try:
        scheduler.shutdown()
    except Exception:
        log.exception("scheduler shutdown failed during drain")
    log.info("drain complete; handing back to the server's own shutdown")
    os.kill(os.getpid(), signal.SIGTERM)


def _bootstrap(app: Flask) -> None:
    # Start the scheduler; it runs the first scan immediately in a background
    # thread (so the server starts serving right away instead of blocking on
    # ~27 live API calls). The dashboard shows "loading" until the first scan
    # lands, then auto-refreshes. The scheduler captures ``app`` so its
    # background jobs run inside an application context.
    scheduler.start(app)
    atexit.register(scheduler.shutdown)

    # Graceful stop for rolling releases. Only in the main thread (signal
    # handlers cannot be installed elsewhere) and only when a drain was asked
    # for, so the default stays today's immediate exit.
    if config.DRAIN_SECONDS > 0 and threading.current_thread() is threading.main_thread():
        global _previous_sigterm
        try:
            _previous_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _drain_and_exit)
        except ValueError:  # pragma: no cover - not the main thread after all
            logging.getLogger("shutdown").warning(
                "could not install the SIGTERM drain handler")


if __name__ == "__main__":
    _app = create_app()
    _bootstrap(_app)
    # use_reloader=False so the scheduler isn't started twice
    _app.run(host=config.FLASK_HOST, port=config.FLASK_PORT,
             debug=False, use_reloader=False)
