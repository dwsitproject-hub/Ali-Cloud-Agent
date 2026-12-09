"""Optional Redis: a cache, and never a source of truth.

The platform standard asks every application to use Redis. This application has
no server-side session (Flask signs the session into a cookie, so both nodes
already serve the same user), no queue and no rate limiter, so there is nothing
here that Redis must hold. What it is good for is the two things below, and in
both the app has to keep working when Redis is absent, unreachable or empty —
which is also rule R6's own requirement ("survives failover and an empty Redis;
treat Redis as a cache only").

  * ``/api/status`` — the dashboard polls it, and with two backend nodes both
    rebuild the same document from the same rows on every poll. A few seconds of
    shared cache removes that duplicated work. A stale read is bounded by
    STATUS_CACHE_SECONDS and the page refreshes anyway.
  * the scan leader lock, when SCAN_LEADER_BACKEND=redis (see leader.py).

Everything in this module fails soft: a Redis outage degrades the app to exactly
today's behaviour, and is logged once rather than on every call.

It also fails FAST. A Redis whose packets are dropped (a node missing from the
instance whitelist) costs a full connect timeout per attempt, and the first
version retried on every call: with the status cache on, every dashboard poll
that node answered waited ~4 s for a read and a write that could not succeed,
while /health/ready - which never touches Redis - kept the ALB sending it
traffic. After any connect failure, or a command failing for want of a
connection, this module answers "no Redis" without touching the network for
RETRY_AFTER_SECONDS, then tries once more. Redis coming back is noticed on
the first call after that window.
"""
from __future__ import annotations

import json
import logging
import threading
import time

import config

log = logging.getLogger("cache")

# How long to answer "no Redis" after a failure before trying the network again.
# Long enough to keep a dead Redis off the request path, short enough that a
# recovered one is back within a dashboard refresh or two.
RETRY_AFTER_SECONDS = 30.0

_client = None
_client_lock = threading.Lock()
_unavailable_logged = False
_retry_at = 0.0  # time.monotonic() before which no connect is attempted


def _now() -> float:
    return time.monotonic()


def _mark_unavailable(exc: BaseException) -> None:
    """Drop the client and stay off the network for RETRY_AFTER_SECONDS."""
    global _client, _retry_at, _unavailable_logged
    _client = None
    _retry_at = _now() + RETRY_AFTER_SECONDS
    if not _unavailable_logged:
        log.warning("redis unavailable (%s: %s); continuing without it, "
                    "retrying every %ds", type(exc).__name__, exc,
                    int(RETRY_AFTER_SECONDS))
        _unavailable_logged = True


def _is_outage(exc: BaseException) -> bool:
    """A failure that means Redis cannot be reached, as opposed to one about
    this particular key (WRONGTYPE, bad data), which says nothing about the
    next call. redis-py's ConnectionError/TimeoutError are NOT the builtin
    ones, so they are matched by their own classes."""
    if isinstance(exc, OSError):
        return True
    try:
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.exceptions import TimeoutError as RedisTimeoutError
    except ImportError:
        return False
    return isinstance(exc, (RedisConnectionError, RedisTimeoutError))


def enabled() -> bool:
    """Whether a Redis URL has been configured at all."""
    return bool(config.REDIS_URL)


def client():
    """The shared Redis client, or None when unconfigured/unavailable.

    Built lazily and kept. After a failure it returns None without touching the
    network until RETRY_AFTER_SECONDS have passed (see the module docstring):
    retrying a dead Redis on every call put its connect timeout on the critical
    path of every page load.
    """
    global _client, _unavailable_logged, _retry_at
    if not enabled():
        return None
    if _client is not None:
        return _client
    if _now() < _retry_at:
        return None
    with _client_lock:
        if _client is not None:
            return _client
        if _now() < _retry_at:
            return None
        try:
            import redis  # imported lazily: the package is optional
        except ImportError:
            if not _unavailable_logged:
                log.warning("REDIS_URL is set but the redis package is not "
                            "installed; continuing without Redis")
                _unavailable_logged = True
            _retry_at = float("inf")  # it will not appear while we run
            return None
        try:
            kwargs = {
                "decode_responses": True,
                # Never let Redis stall a request or a scan cycle.
                "socket_connect_timeout": 2,
                "socket_timeout": 2,
                "health_check_interval": 30,
            }
            if config.REDIS_PASSWORD:
                kwargs["password"] = config.REDIS_PASSWORD
            candidate = redis.Redis.from_url(config.REDIS_URL, **kwargs)
            candidate.ping()
        except Exception as exc:
            # Published only once it has answered a PING, so no other thread
            # can pick up a client that has never worked.
            _mark_unavailable(exc)
            return None
        _client = candidate
        if _unavailable_logged:
            log.info("redis reachable again (%s)", _redacted(config.REDIS_URL))
            _unavailable_logged = False  # so the NEXT outage is logged too
        else:
            log.info("redis connected (%s)", _redacted(config.REDIS_URL))
        return _client


def _redacted(url: str) -> str:
    """The Redis URL without its password, for logs."""
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    return f"{scheme}://***@{rest.rpartition('@')[2]}"


def get_json(key: str):
    """Decoded JSON at ``key``, or None (missing, bad JSON, or no Redis)."""
    c = client()
    if c is None:
        return None
    try:
        raw = c.get(key)
    except Exception as exc:
        log.debug("redis GET failed for %s", key, exc_info=True)
        if _is_outage(exc):
            _mark_unavailable(exc)
        return None
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def set_json(key: str, value, ttl_seconds: int) -> bool:
    """Store ``value`` as JSON under ``key`` for ``ttl_seconds``.

    Returns whether it was stored. A value that will not serialise is dropped
    rather than raised: this is a cache, and the caller already has the answer.
    """
    c = client()
    if c is None or ttl_seconds <= 0:
        return False
    try:
        c.set(key, json.dumps(value, default=str), ex=ttl_seconds)
        return True
    except Exception as exc:
        log.debug("redis SET failed for %s", key, exc_info=True)
        if _is_outage(exc):
            _mark_unavailable(exc)
        return False


def delete(key: str) -> None:
    c = client()
    if c is None:
        return
    try:
        c.delete(key)
    except Exception as exc:
        log.debug("redis DEL failed for %s", key, exc_info=True)
        if _is_outage(exc):
            _mark_unavailable(exc)


def status() -> dict:
    """What the HA self-check and the dashboard report about Redis."""
    if not enabled():
        return {"configured": False, "connected": False}
    c = client()
    if c is None:
        return {"configured": True, "connected": False}
    try:
        c.ping()
        return {"configured": True, "connected": True}
    except Exception as exc:
        if _is_outage(exc):
            _mark_unavailable(exc)
        return {"configured": True, "connected": False,
                "error": type(exc).__name__}
