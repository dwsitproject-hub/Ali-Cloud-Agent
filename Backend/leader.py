"""Which node runs the scan this cycle.

With two backend nodes the scheduler is the one thing that must NOT be doubled.
Both nodes may serve the API — that is the point of running two — but a second
scanner means two ``scan_runs`` rows per cycle, two alert emails for the same
breach, and two rounds of SSH diagnostics against every monitored host.

A lock, not a designated active node
------------------------------------
The obvious answer is "Zone A active, Zone B standby". For a monitor it is the
wrong one: a standby that is not scanning cannot observe the outage that killed
Zone A, so the first thing a zone failure costs you is the record of the zone
failure. This codebase already carries the scar — on 2026-11-25 Backend
Production breached memory at 92.18% while the monitor hosted on it was hung,
and only a peer monitor elsewhere had the record.

So leadership is taken per cycle, by whichever node asks first and can get it:

  * the leader dies -> the lock is gone (the Postgres session ends, or the Redis
    key expires) and the other node simply wins the next cycle, within one
    SCAN_INTERVAL_MINUTES, with nobody involved;
  * whatever hole is left is still reported, because ``detect_scan_gap()``
    compares the previous run's timestamp against now regardless of which node
    wrote it.

Backends
--------
``postgres`` (default) — a session-level advisory lock on a dedicated
connection. Postgres is already a hard dependency: with it down there is nothing
to scan into and nowhere to record a result, so adding the lock there adds no
new way for the monitor to stop working.

``redis`` — ``SET key token NX EX ttl``, released with a compare-and-delete so a
node can never drop a lock that has already passed to someone else. Offered
because the platform standard asks for Redis; it is strictly the weaker choice
here, because it makes Redis a dependency of scanning (R6 says to treat Redis as
a cache only), and because an overrunning cycle can outlive the TTL.

When SCAN_LEADER_LOCK is off (the default, and the single-node deployment) every
call is the leader, which is exactly today's behaviour.
"""
from __future__ import annotations

import logging
import os
import socket
import uuid
from contextlib import contextmanager

import config

log = logging.getLogger("leader")

# Identifies this node in logs and in the Redis lock value. The container id is
# more useful than the hostname when two backend containers share one host.
NODE_ID = f"{socket.gethostname()}/{os.getpid()}"

_REDIS_LOCK_KEY = "cam:scan-leader"

# How the last attempt went: "held", "not-held", "error" (could not be
# evaluated, so the cycle ran unguarded) or "disabled". The yielded boolean
# cannot say this on its own — an error yields True exactly as holding the lock
# does, deliberately, because a monitor that stops scanning is the worse
# failure. The HA self-check needs to tell those two Trues apart.
_last_outcome = "disabled"


def last_outcome() -> str:
    return _last_outcome

# Lua, so the check and the delete are one atomic step: between a plain GET and
# DEL the lock may have expired and been taken by the other node, and deleting
# it then would hand a second node the lock mid-cycle.
_RELEASE_IF_MINE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


def _redis_ttl_seconds() -> int:
    """How long a Redis-held lock survives a node that stops without releasing.

    Generous on purpose: the cost of a TTL that is too long is one delayed scan,
    while a TTL shorter than a cycle lets a second node start scanning while the
    first is still mid-cycle. A cycle doing SSH diagnostics across a large
    inventory can run for minutes.
    """
    return max(int(config.SCAN_INTERVAL_MINUTES) * 60 * 3, 900)


@contextmanager
def scan_leadership():
    """Yield True if this node should run the scan this cycle, else False.

    Never raises: a lock that cannot be evaluated yields True and logs, because
    a monitor that stops scanning is a worse failure than one that scans twice.
    """
    global _last_outcome
    if not config.SCAN_LEADER_LOCK:
        _last_outcome = "disabled"
        yield True
        return

    backend = config.SCAN_LEADER_BACKEND
    if backend == "redis":
        with _redis_leadership() as got:
            yield got
    else:
        with _postgres_leadership() as got:
            yield got


@contextmanager
def _postgres_leadership():
    """A session-level advisory lock held on its own connection for the cycle.

    Its own connection, deliberately: advisory locks live on the Postgres
    session, and the ORM's connection is returned to the pool (and handed to
    another thread) at the end of every request and after every rollback — and
    the scan path rolls back on purpose before its slow SSH work.
    """
    from db import db

    conn = None
    held = False
    try:
        conn = db.engine.connect()
        held = bool(conn.exec_driver_sql(
            "SELECT pg_try_advisory_lock(%s)",
            (config.SCAN_LEADER_LOCK_KEY,)).scalar())
    except Exception:
        _set_outcome("error")
        log.exception("could not take the scan lock; scanning anyway (%s)", NODE_ID)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        yield True
        return

    _set_outcome("held" if held else "not-held")
    if held:
        log.info("scan leader for this cycle: %s", NODE_ID)
    else:
        log.info("another node holds the scan lock; skipping this cycle (%s)",
                 NODE_ID)
    try:
        yield held
    finally:
        try:
            if held:
                conn.exec_driver_sql("SELECT pg_advisory_unlock(%s)",
                                     (config.SCAN_LEADER_LOCK_KEY,))
        except Exception:
            # Closing the connection ends the session and releases it anyway.
            log.debug("advisory unlock failed; the connection close will "
                      "release it", exc_info=True)
        try:
            conn.close()
        except Exception:
            pass


@contextmanager
def _redis_leadership():
    import cache

    c = cache.client()
    if c is None:
        _set_outcome("error")
        log.warning("SCAN_LEADER_BACKEND=redis but Redis is unavailable; "
                    "scanning anyway (%s)", NODE_ID)
        yield True
        return

    token = f"{NODE_ID}/{uuid.uuid4().hex}"
    held = False
    try:
        held = bool(c.set(_REDIS_LOCK_KEY, token, nx=True,
                          ex=_redis_ttl_seconds()))
    except Exception:
        _set_outcome("error")
        log.exception("could not take the scan lock in Redis; scanning anyway "
                      "(%s)", NODE_ID)
        yield True
        return

    _set_outcome("held" if held else "not-held")
    if held:
        log.info("scan leader for this cycle: %s", NODE_ID)
    else:
        log.info("another node holds the scan lock; skipping this cycle (%s)",
                 NODE_ID)
    try:
        yield held
    finally:
        if held:
            try:
                c.eval(_RELEASE_IF_MINE, 1, _REDIS_LOCK_KEY, token)
            except Exception:
                log.debug("redis lock release failed; it expires in %ss",
                          _redis_ttl_seconds(), exc_info=True)


def _set_outcome(value: str) -> None:
    global _last_outcome
    _last_outcome = value


def state() -> dict:
    """What the HA self-check reports about leadership on this node."""
    return {
        "node": NODE_ID,
        "lock_enabled": config.SCAN_LEADER_LOCK,
        "backend": config.SCAN_LEADER_BACKEND,
        "key": config.SCAN_LEADER_LOCK_KEY,
        "last_outcome": _last_outcome,
    }
