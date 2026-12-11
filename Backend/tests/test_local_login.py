"""Local username + password sign-in (auth/local.py), beside the DWS Hub."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import config
from conftest import make_app
from db import db
from models import User

USER, PASSWORD = "pilot.tester", "correct horse battery"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LOGIN_ENABLED", True)
    monkeypatch.setattr(config, "LOCAL_LOGIN_MAX_FAILURES", 3)
    monkeypatch.setattr(config, "LOCAL_LOGIN_LOCK_MINUTES", 15)
    flask_app = make_app()
    with flask_app.app_context():
        db.create_all()          # no-op on a migrated Postgres; builds SQLite
        _clean()
        from auth.local import set_password
        set_password(USER, PASSWORD)
    yield flask_app
    with flask_app.app_context():
        _clean()


def _clean():
    User.query.filter(User.id.like("local:%")).delete(synchronize_session=False)
    db.session.commit()


def _login(c, username=USER, password=PASSWORD):
    return c.post("/auth/password-login", json={"username": username, "password": password})


def _row(app):
    with app.app_context():
        return db.session.get(User, "local:" + USER)


def test_signs_in_and_opens_the_api(app):
    c = app.test_client()
    assert c.get("/api/csrf").status_code == 401
    r = _login(c)
    assert r.status_code == 200 and r.get_json() == {"ok": True}
    assert c.get("/api/csrf").status_code == 200
    assert _row(app).last_login_at is not None


def test_username_is_case_and_space_insensitive(app):
    assert _login(app.test_client(), username="  Pilot.Tester ").status_code == 200


def test_wrong_password_and_unknown_user_answer_alike(app):
    c = app.test_client()
    wrong, unknown = _login(c, password="nope"), _login(c, username="nobody")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.get_json() == unknown.get_json()
    assert c.get("/api/csrf").status_code == 401


def test_locks_after_max_failures_even_for_the_right_password(app):
    c = app.test_client()
    for _ in range(3):
        assert _login(c, password="nope").status_code == 401
    r = _login(c)
    assert r.status_code == 429 and "Try again" in r.get_json()["error"]
    assert c.get("/api/csrf").status_code == 401


def test_lock_expires(app):
    c = app.test_client()
    for _ in range(3):
        _login(c, password="nope")
    with app.app_context():
        u = db.session.get(User, "local:" + USER)
        u.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.session.commit()
    assert _login(c).status_code == 200


def test_success_resets_the_failure_count(app):
    c = app.test_client()
    _login(c, password="nope")
    _login(c, password="nope")
    assert _login(c).status_code == 200
    assert _row(app).failed_logins == 0
    # Two more failures after a success must not lock (count started again).
    c2 = app.test_client()
    _login(c2, password="nope")
    _login(c2, password="nope")
    assert _login(c2).status_code == 200


def test_refuses_a_form_post(app):
    # A cross-site HTML form can only send form encodings; JSON is the CSRF guard.
    r = app.test_client().post("/auth/password-login",
                               data={"username": USER, "password": PASSWORD})
    assert r.status_code == 415


def test_missing_fields(app):
    c = app.test_client()
    assert c.post("/auth/password-login", json={"username": USER}).status_code == 400
    assert c.post("/auth/password-login", json={"password": PASSWORD}).status_code == 400
    assert c.post("/auth/password-login", json={"username": USER, "password": 7}).status_code == 400


def test_a_user_without_a_password_cannot_sign_in(app):
    with app.app_context():
        db.session.get(User, "local:" + USER).password_hash = None
        db.session.commit()
    assert _login(app.test_client()).status_code == 401


def test_works_with_csrf_protection_on(app):
    app.config["WTF_CSRF_ENABLED"] = True
    c = app.test_client()
    assert _login(c).status_code == 200
    # ...while every other write still needs the token.
    assert c.post("/api/scan").status_code == 400


def test_off_by_default(app, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LOGIN_ENABLED", False)
    assert _login(app.test_client()).status_code == 404


def test_info_advertises_it(app, monkeypatch):
    c = app.test_client()
    assert c.get("/auth/info").get_json()["password_login_enabled"] is True
    monkeypatch.setattr(config, "LOCAL_LOGIN_ENABLED", False)
    assert c.get("/auth/info").get_json()["password_login_enabled"] is False


def test_set_password_validates(app):
    from auth.local import set_password
    with app.app_context():
        with pytest.raises(ValueError, match="at least"):
            set_password("someone", "short")
        with pytest.raises(ValueError, match="username"):
            set_password("bad name!", PASSWORD)
        assert set_password(USER, "a different long password") == "updated"
        assert set_password("other.user", PASSWORD, email="o@example.com") == "created"
        assert db.session.get(User, "local:other.user").email == "o@example.com"


def test_hash_is_not_the_password(app):
    stored = _row(app).password_hash
    assert stored and PASSWORD not in stored and stored.startswith("scrypt:")


def test_local_login_alone_satisfies_startup(monkeypatch):
    monkeypatch.setattr(config, "MOCK_MODE", False)
    monkeypatch.setattr(config, "DEV_LOGIN_ENABLED", False)
    monkeypatch.setattr(config, "OIDC_CLIENT_ID", "")
    monkeypatch.setattr(config, "LOCAL_LOGIN_ENABLED", True)
    errors, _ = config.validate_startup()
    assert not [e for e in errors if "OIDC" in e]
    monkeypatch.setattr(config, "LOCAL_LOGIN_ENABLED", False)
    errors, _ = config.validate_startup()
    assert [e for e in errors if "OIDC" in e]
