"""Local username + password sign-in, offered beside the DWS Hub.

  POST /auth/password-login   {"username": ..., "password": ...} -> session

Off unless ``LOCAL_LOGIN_ENABLED=true``. Accounts are created on the server,
never through the web: ``flask local-user set-password <username>`` prompts for
the password (it never travels on a command line or into shell history).

Why the details are the way they are:

* **Passwords are hashed** with Werkzeug's scrypt and compared by
  ``check_password_hash``. An unknown username is checked against a dummy hash
  so it takes as long as a wrong password, and both answer the same 401 - the
  response does not say which usernames exist.
* **Lockout is on the user row**, so both HA nodes count the same failures. After
  ``LOCAL_LOGIN_MAX_FAILURES`` wrong passwords the account refuses every attempt,
  right or wrong, for ``LOCAL_LOGIN_LOCK_MINUTES``.
* **CSRF**: the global CSRFProtect needs a token from ``/api/csrf``, which needs a
  session - the thing this route creates. So the route is exempt, and instead
  requires a JSON body. A cross-site HTML form cannot send ``application/json``,
  and a cross-site ``fetch`` that does is preflighted, which CORS (pinned to
  ``CORS_ORIGINS``) refuses. That closes login CSRF without a token.
* **Hub users are untouched.** Local accounts are keyed ``local:<username>``; a
  Hub user's row has no password hash and cannot be signed into this way.
"""
from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta, timezone

import click
from flask import abort, jsonify, request, session
from flask_login import login_user
from sqlalchemy import update
from werkzeug.security import check_password_hash, generate_password_hash

import config
from auth.sso import auth_bp
from db import db
from models import User

log = logging.getLogger("auth")

_ID_PREFIX = "local:"
_USERNAME = re.compile(r"^[a-z0-9][a-z0-9._@-]{1,63}$")
_dummy_hash: str | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(ts: datetime | None) -> datetime | None:
    # SQLite hands back naive datetimes even for timezone=True columns.
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts


def normalize_username(raw) -> str | None:
    """Lower-cased, trimmed username, or None if it is not a valid one."""
    if not isinstance(raw, str):
        return None
    name = raw.strip().lower()
    return name if _USERNAME.match(name) else None


def user_id(username: str) -> str:
    return _ID_PREFIX + username


def _dummy() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = generate_password_hash("not-a-real-password")
    return _dummy_hash


def _locked_for(user: User | None, now: datetime) -> int:
    """Whole minutes the account stays locked; 0 when it is not locked."""
    until = _aware(user.locked_until) if user is not None else None
    if until is None or until <= now:
        return 0
    return max(1, math.ceil((until - now).total_seconds() / 60))


def _record_failure(user: User, now: datetime) -> None:
    # Increment in the database, not in Python: two nodes failing the same
    # account at once must both count.
    count = db.session.execute(
        update(User).where(User.id == user.id)
        .values(failed_logins=User.failed_logins + 1)
        .returning(User.failed_logins)).scalar_one()
    if count >= max(1, config.LOCAL_LOGIN_MAX_FAILURES):
        db.session.execute(
            update(User).where(User.id == user.id).values(
                failed_logins=0,
                locked_until=now + timedelta(minutes=config.LOCAL_LOGIN_LOCK_MINUTES)))
        log.warning("local login: %s locked for %d min after %d failures",
                    user.id, config.LOCAL_LOGIN_LOCK_MINUTES, count)
    db.session.commit()


@auth_bp.route("/password-login", methods=["POST"])
def password_login():
    if not config.LOCAL_LOGIN_ENABLED:
        abort(404)
    if not request.is_json:
        return jsonify(error="send the credentials as JSON"), 415
    body = request.get_json(silent=True) or {}
    username = normalize_username(body.get("username"))
    password = body.get("password")
    if not username or not isinstance(password, str) or not password:
        return jsonify(error="username and password are required"), 400

    now = _now()
    user = db.session.get(User, user_id(username))
    minutes = _locked_for(user, now)
    if minutes:
        log.warning("local login: %s refused, locked (from %s)", username, request.remote_addr)
        return jsonify(error=f"Too many failed attempts. Try again in {minutes} min."), 429

    stored = user.password_hash if user is not None else None
    ok = check_password_hash(stored or _dummy(), password) and stored is not None
    if not ok:
        if stored is not None:
            _record_failure(user, now)
        log.warning("local login: failed for %r from %s", username, request.remote_addr)
        return jsonify(error="Invalid username or password."), 401

    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = now
    db.session.commit()
    session.clear()          # nothing from before sign-in survives into the session
    login_user(user)
    log.info("local login: %s from %s", username, request.remote_addr)
    return jsonify(ok=True)


# --- Account management: `flask local-user ...` -------------------------------

def set_password(username: str, password: str, email: str | None = None) -> str:
    """Create the local account or replace its password. Returns 'created'/'updated'."""
    name = normalize_username(username)
    if not name:
        raise ValueError("username: 2-64 characters, a-z 0-9 . _ @ -, starting "
                         "with a letter or digit")
    if len(password) < config.LOCAL_PASSWORD_MIN_LENGTH:
        raise ValueError(f"password: at least {config.LOCAL_PASSWORD_MIN_LENGTH} characters")
    user = db.session.get(User, user_id(name))
    action = "updated"
    if user is None:
        user = User(id=user_id(name), email=email or (name if "@" in name else f"{name}@local"))
        db.session.add(user)
        action = "created"
    elif email:
        user.email = email
    user.password_hash = generate_password_hash(password)
    user.failed_logins = 0
    user.locked_until = None
    db.session.commit()
    return action


def register_cli(app) -> None:
    @app.cli.group("local-user")
    def local_user():  # pragma: no cover - thin CLI wrappers
        """Local sign-in accounts (beside the DWS Hub)."""

    @local_user.command("set-password")
    @click.argument("username")
    @click.option("--email", default=None, help="Shown as the signed-in user.")
    def set_password_cmd(username, email):  # pragma: no cover
        """Create the account, or replace its password. Prompts for it."""
        password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
        try:
            action = set_password(username, password, email)
        except ValueError as exc:
            raise click.ClickException(str(exc))
        click.echo(f"{action}: {normalize_username(username)}")

    @local_user.command("disable")
    @click.argument("username")
    def disable_cmd(username):  # pragma: no cover
        """Remove the password, so the account can no longer sign in."""
        user = db.session.get(User, user_id(normalize_username(username) or ""))
        if user is None:
            raise click.ClickException(f"no local user {username!r}")
        user.password_hash = None
        db.session.commit()
        click.echo(f"disabled: {username}")

    @local_user.command("unlock")
    @click.argument("username")
    def unlock_cmd(username):  # pragma: no cover
        """Clear a lockout after too many failed attempts."""
        user = db.session.get(User, user_id(normalize_username(username) or ""))
        if user is None:
            raise click.ClickException(f"no local user {username!r}")
        user.failed_logins = 0
        user.locked_until = None
        db.session.commit()
        click.echo(f"unlocked: {username}")

    @local_user.command("list")
    def list_cmd():  # pragma: no cover
        """Local accounts, whether each can sign in, and any lockout."""
        rows = (db.session.query(User).filter(User.id.like(_ID_PREFIX + "%"))
                .order_by(User.id).all())
        if not rows:
            click.echo("no local users")
        now = _now()
        for u in rows:
            state = "enabled" if u.password_hash else "disabled"
            mins = _locked_for(u, now)
            if mins:
                state += f", locked {mins} min"
            last = u.last_login_at.isoformat(timespec="minutes") if u.last_login_at else "never"
            click.echo(f"{u.id[len(_ID_PREFIX):]:<24} {u.email:<32} {state:<22} last sign-in {last}")
