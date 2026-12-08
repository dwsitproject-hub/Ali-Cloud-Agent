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
"""
from __future__ import annotations

import json
import logging
import threading

import config

log = logging.getLogger("cache")

_client = None
_client_lock = threading.Lock()
_unavailable_logged = False


def enabled() -> bool:
    """Whether a Redis URL has been configured at all."""
    return bool(config.REDIS_URL)


def client():
    """The shared Redis client, or None when unconfigured/unavailable.

    Built once, lazily. A failure to build is logged once and then returns None
    forever for this process — retrying a dead Redis on every request would put
    its connect timeout on the critical path of every page load.
    """
    global _client, _unavailable_logged
    if not enabled():
        return None
    if _client is not None:
        return _client
    with _client_lock:
        if _client is not None:
            return _client
        try:
            import redis  # imported lazily: the package is optional
        except ImportError:
            if not _unavailable_logged:
                log.warning("REDIS_URL is set but the redis package is not "
                            "installed; continuing without Redis")
                _unavailable_logged = True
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
            _client = redis.Redis.from_url(config.REDIS_URL, **kwargs)
            _client.ping()
            log.info("redis connected (%s)", _redacted(config.REDIS_URL))
        except Exception as exc:
            _client = None
            if not _unavailable_logged:
                log.warning("redis unavailable (%s: %s); continuing without it",
                            type(exc).__name__, exc)
                _unavailable_logged = True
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
    except Exception:
        log.debug("redis GET failed for %s", key, exc_info=True)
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
    except Exception:
        log.debug("redis SET failed for %s", key, exc_info=True)
        return False


def delete(key: str) -> None:
    c = client()
    if c is None:
        return
    try:
        c.delete(key)
    except Exception:
        log.debug("redis DEL failed for %s", key, exc_info=True)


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
        return {"configured": True, "connected": False,
                "error": type(exc).__name__}
