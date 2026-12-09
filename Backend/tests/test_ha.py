"""High-availability behaviour: health paths, draining, and scan leadership.

These guard the two failures that look like success. A leader lock that does not
hold still produces scans — twice, with two alert emails. A readiness check that
answers 503 for a shared dependency still looks like a working health check,
right up to the moment it takes every node in the fleet out at once.
"""
import importlib
from datetime import datetime, timedelta, timezone

import pytest

import config
import leader
import scheduler
import state
from conftest import make_app


@pytest.fixture
def app_module():
    return importlib.import_module("app")


# --- the paths the load balancer is configured against ----------------------

def test_alb_health_paths_are_public(anon_client):
    """The ALB probes without a session; a 401 here reads as a dead node."""
    assert anon_client.get("/health/live").status_code == 200
    assert anon_client.get("/health/ready").status_code in (200, 503)


def test_alb_and_api_health_agree(anon_client):
    """Two definitions of "up" is a second thing to get wrong."""
    assert (anon_client.get("/health/live").get_json()
            == anon_client.get("/api/health").get_json())
    assert (anon_client.get("/health/ready").status_code
            == anon_client.get("/api/ready").status_code)


def test_backend_is_api_only(anon_client):
    """R3: anything but 404 on / means the backend serves more than its API."""
    assert anon_client.get("/").status_code == 404


# --- graceful stop -----------------------------------------------------------

def test_draining_fails_readiness_but_not_liveness(anon_client, app_module):
    """On SIGTERM the node must leave the rotation while still serving.

    Liveness staying 200 is the point: the process IS alive, it is only
    refusing new work, and a liveness failure would have the orchestrator kill
    it mid-drain."""
    app_module._draining.set()
    try:
        ready = anon_client.get("/health/ready")
        assert ready.status_code == 503
        assert ready.get_json()["checks"]["draining"] is True
        assert anon_client.get("/health/live").status_code == 200
    finally:
        app_module._draining.clear()


# --- readiness and the shared database --------------------------------------

def _break_db(monkeypatch, app_module):
    from db import db

    def boom(*_a, **_k):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(db.session, "execute", boom)
    app_module._db_failing_since = None


def test_db_failure_sheds_the_node_when_there_is_no_grace(
        monkeypatch, app_module):
    monkeypatch.setattr(config, "READY_DB_GRACE_SECONDS", 0)
    app = make_app()
    client = app.test_client()
    with app.app_context():
        _break_db(monkeypatch, app_module)
        resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.get_json()["checks"]["db"].startswith("error:")


def test_db_failure_inside_the_grace_window_keeps_the_node_in_service(
        monkeypatch, app_module):
    """Every node of every app probes the SAME managed instance.

    Failing readiness the instant it blinks takes the whole fleet out of the
    load balancer at once and leaves it nowhere to send traffic — worse than no
    check, because pool_pre_ping recovers the dropped sessions anyway."""
    monkeypatch.setattr(config, "READY_DB_GRACE_SECONDS", 300)
    app = make_app()
    client = app.test_client()
    with app.app_context():
        _break_db(monkeypatch, app_module)
        resp = client.get("/health/ready")
    assert resp.status_code == 200
    checks = resp.get_json()["checks"]
    # In service, but never reported as a healthy database.
    assert checks["db"].startswith("error:")
    assert checks["db_within_grace"] is True


# --- scan leadership ---------------------------------------------------------

def test_leadership_is_granted_when_the_lock_is_off(monkeypatch):
    """The single-node deployment must behave exactly as it does today."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", False)
    with leader.scan_leadership() as is_leader:
        assert is_leader is True


def test_only_one_node_holds_the_postgres_lock(monkeypatch):
    """The whole point: a second scanner means a second alert email."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)
    monkeypatch.setattr(config, "SCAN_LEADER_BACKEND", "postgres")
    app = make_app()
    with app.app_context():
        with leader.scan_leadership() as first:
            assert first is True
            with leader.scan_leadership() as second:
                assert second is False


def test_the_lock_is_released_for_the_next_cycle(monkeypatch):
    """A node that dies holding the lock must not keep it forever."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)
    monkeypatch.setattr(config, "SCAN_LEADER_BACKEND", "postgres")
    app = make_app()
    with app.app_context():
        with leader.scan_leadership() as first:
            assert first is True
        with leader.scan_leadership() as again:
            assert again is True


def test_a_lock_that_cannot_be_evaluated_still_scans(monkeypatch):
    """A monitor that stops scanning is worse than one that scans twice."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)
    monkeypatch.setattr(config, "SCAN_LEADER_BACKEND", "postgres")

    class Boom:
        def connect(self):
            raise RuntimeError("no database")

    import db as db_module
    monkeypatch.setattr(type(db_module.db), "engine",
                        property(lambda self: Boom()))
    with leader.scan_leadership() as is_leader:
        assert is_leader is True


# --- one scan per INTERVAL, not one per node --------------------------------

def test_a_scan_is_always_due_on_one_node(monkeypatch):
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", False)
    assert scheduler.scan_is_due() is True


def test_a_scan_is_not_due_when_another_node_just_ran_one(monkeypatch):
    """The lock alone does NOT give one scan per interval.

    It only stops two nodes scanning at the same moment. Two nodes whose timers
    are a few seconds apart each take it uncontended, and the fleet runs two
    scans and sends two alert emails per interval — which is what the first
    two-container run of this actually did."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)
    monkeypatch.setattr(config, "SCAN_INTERVAL_MINUTES", 5)
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(state, "last_scan_at",
                        lambda: now - timedelta(minutes=2))
    assert scheduler.scan_is_due(now) is False


def test_a_scan_is_due_once_the_interval_has_really_passed(monkeypatch):
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)
    monkeypatch.setattr(config, "SCAN_INTERVAL_MINUTES", 5)
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(state, "last_scan_at",
                        lambda: now - timedelta(minutes=4, seconds=55))
    assert scheduler.scan_is_due(now) is True


def test_a_dead_leader_is_taken_over_within_one_interval(monkeypatch):
    """Nobody has scanned for two intervals: the survivor must pick it up."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)
    monkeypatch.setattr(config, "SCAN_INTERVAL_MINUTES", 5)
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(state, "last_scan_at",
                        lambda: now - timedelta(minutes=11))
    assert scheduler.scan_is_due(now) is True


def test_an_empty_history_always_scans(monkeypatch):
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)
    monkeypatch.setattr(state, "last_scan_at", lambda: None)
    assert scheduler.scan_is_due() is True


def test_an_unreadable_history_still_scans(monkeypatch):
    """A monitor that stops scanning is the worse failure."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)

    def boom():
        raise RuntimeError("no database")

    monkeypatch.setattr(state, "last_scan_at", boom)
    assert scheduler.scan_is_due() is True


def test_the_leader_stands_down_when_the_cycle_is_already_covered(monkeypatch):
    ran = []
    monkeypatch.setattr(scheduler, "run_scan_job", lambda *a, **k: ran.append(1))
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", False)  # leadership granted
    monkeypatch.setattr(scheduler, "scan_is_due", lambda *a, **k: False)
    scheduler._run_if_leader()
    assert ran == []


def test_the_scheduled_cycle_is_skipped_when_another_node_leads(monkeypatch):
    ran = []
    monkeypatch.setattr(scheduler, "run_scan_job", lambda *a, **k: ran.append(1))

    class NotLeader:
        def __enter__(self):
            return False

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(leader, "scan_leadership", lambda: NotLeader())
    scheduler._run_if_leader()
    assert ran == []


def test_manual_scan_is_never_gated_by_the_lock(monkeypatch, client):
    """Pressing Scan asks THIS node to scan now.

    Refusing because the other node happens to hold the lock would be a bug
    dressed as a safeguard."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)

    def never_leader():
        raise AssertionError("/api/scan must not consult the leader lock")

    monkeypatch.setattr(leader, "scan_leadership", never_leader)
    assert client.post("/api/scan").status_code == 200


# --- Redis is optional -------------------------------------------------------

def test_the_app_works_with_no_redis(monkeypatch, client):
    """R6 read strictly: unset Redis must be indistinguishable from today."""
    import cache
    monkeypatch.setattr(config, "REDIS_URL", "")
    assert cache.enabled() is False
    assert cache.client() is None
    assert cache.get_json("cam:status") is None
    assert cache.set_json("cam:status", {"a": 1}, 5) is False
    assert client.get("/api/status").status_code == 200


def test_status_is_not_cached_by_default(client):
    assert config.STATUS_CACHE_SECONDS == 0
    assert "cached" not in client.get("/api/status").get_json()


# --- a dead Redis must cost one timeout per window, not one per call ---------
# Measured on BE Zone A, 9 Dec 2026: the Redis instance answered Zone B and
# dropped Zone A's packets (not on its whitelist), so every connect from A waited
# out the full timeout. With the status cache on, each dashboard poll A served
# paid that twice, and /health/ready never noticed.

class _FakeRedis:
    """Stands in for redis.Redis. `state["up"]` decides whether it answers."""

    def __init__(self, state):
        self.state = state

    def _check(self, exc_type):
        if not self.state["up"]:
            raise exc_type("Timeout connecting to server")

    def ping(self):
        from redis import exceptions
        self._check(exceptions.ConnectionError)
        return True

    def get(self, key):
        from redis import exceptions
        self.state["gets"] += 1
        self._check(exceptions.TimeoutError)
        if key == "wrongtype":
            raise exceptions.ResponseError("WRONGTYPE Operation against a key")
        return self.state["store"].get(key)

    def set(self, key, value, ex=None):
        from redis import exceptions
        self._check(exceptions.ConnectionError)
        self.state["store"][key] = value


@pytest.fixture
def fake_redis(monkeypatch):
    """A cache module with no client, no back-off, a clock the test moves, and
    redis.Redis.from_url replaced by a counter."""
    redis = pytest.importorskip("redis")
    import cache
    state = {"up": False, "connects": 0, "gets": 0, "store": {}, "t": 1000.0}

    def from_url(url, **kwargs):
        state["connects"] += 1
        return _FakeRedis(state)

    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(from_url))
    monkeypatch.setattr(config, "REDIS_URL", "redis://redis.invalid:6379/0")
    monkeypatch.setattr(cache, "_client", None)
    monkeypatch.setattr(cache, "_retry_at", 0.0, raising=False)
    monkeypatch.setattr(cache, "_unavailable_logged", False)
    monkeypatch.setattr(cache, "_now", lambda: state["t"], raising=False)
    return cache, state


def test_an_unreachable_redis_is_tried_once_per_window(fake_redis):
    cache, state = fake_redis
    for _ in range(5):
        assert cache.get_json("cam:status") is None
        assert cache.set_json("cam:status", {"a": 1}, 5) is False
    assert state["connects"] == 1, "a dead Redis was dialled on every call"

    state["t"] += cache.RETRY_AFTER_SECONDS - 1
    cache.get_json("cam:status")
    assert state["connects"] == 1

    state["t"] += 2
    cache.get_json("cam:status")
    assert state["connects"] == 2, "never retried after the window"


def test_redis_coming_back_is_noticed_after_the_window(fake_redis):
    cache, state = fake_redis
    assert cache.get_json("k") is None
    state["up"] = True
    assert cache.get_json("k") is None  # still inside the window: no dial
    assert state["connects"] == 1

    state["t"] += cache.RETRY_AFTER_SECONDS + 1
    assert cache.set_json("k", {"a": 1}, 5) is True
    assert cache.get_json("k") == {"a": 1}
    assert state["connects"] == 2
    assert cache._unavailable_logged is False  # the next outage gets logged


def test_an_outage_after_connecting_backs_off_too(fake_redis):
    cache, state = fake_redis
    state["up"] = True
    assert cache.set_json("k", {"a": 1}, 5) is True
    assert state["connects"] == 1

    state["up"] = False  # Redis goes away under a live client
    assert cache.get_json("k") is None
    gets_at_failure = state["gets"]
    for _ in range(5):
        assert cache.get_json("k") is None
    assert state["gets"] == gets_at_failure, "kept sending commands to a dead Redis"
    assert state["connects"] == 1


def test_a_bad_key_is_not_mistaken_for_an_outage(fake_redis):
    cache, state = fake_redis
    state["up"] = True
    assert cache.set_json("good", {"a": 1}, 5) is True
    assert cache.get_json("wrongtype") is None
    assert cache._client is not None, "one bad key took Redis away for everyone"
    assert cache.get_json("good") == {"a": 1}
    assert state["connects"] == 1


def test_status_cache_on_an_unreachable_redis_stays_fast(fake_redis, client,
                                                         monkeypatch):
    """The Zone A case end to end: cache switched on, Redis unreachable."""
    cache, state = fake_redis
    monkeypatch.setattr(config, "STATUS_CACHE_SECONDS", 5)
    for _ in range(3):
        r = client.get("/api/status")
        assert r.status_code == 200
        assert "cached" not in r.get_json()
    assert state["connects"] == 1


# --- configuration guards ----------------------------------------------------

def test_redis_lock_without_a_url_is_a_startup_error(monkeypatch):
    """The one misconfiguration that looks exactly like success."""
    monkeypatch.setattr(config, "SCAN_LEADER_LOCK", True)
    monkeypatch.setattr(config, "SCAN_LEADER_BACKEND", "redis")
    monkeypatch.setattr(config, "REDIS_URL", "")
    errors, _ = config.validate_startup()
    assert any("REDIS_URL" in e for e in errors)


def test_an_unknown_leader_backend_is_a_startup_error(monkeypatch):
    monkeypatch.setattr(config, "SCAN_LEADER_BACKEND", "memcached")
    errors, _ = config.validate_startup()
    assert any("SCAN_LEADER_BACKEND" in e for e in errors)


def test_ha_settings_default_to_todays_behaviour():
    """Every switch ships off, so adding this release changes nothing."""
    assert config.SCAN_LEADER_LOCK is False
    assert config.TRUST_PROXY_HOPS == 0
    assert config.DRAIN_SECONDS == 0
    assert config.PG_POOL_MAX == 0
    assert config.READY_DB_GRACE_SECONDS == 0
    assert config.REDIS_URL == ""
