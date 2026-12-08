"""Scheduling layer.

Runs Agent 1 (CloudMonitor metrics) + service health checks every
SCAN_INTERVAL_MINUTES via APScheduler, stores the result in shared state, and -
when AUTO_ALERT_ON_BREACH is on - auto-triggers Agent 2 (DirectMail) whenever a
metric threshold is breached OR a service is down.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler

import alerting
import config
import healthcheck
import state
from agents import agent1_scanner, agent2_alerter

log = logging.getLogger("scheduler")

_scheduler = None
_app = None  # Flask app captured at start(), for background-thread app contexts
# Specs are force-refreshed once per process (see run_scan_job).
_specs_refreshed_at_boot = False


def run_scan_job(auto_alert=None) -> dict:
    """One full cycle: scan metrics + run health checks, persist, maybe alert.

    Returns the combined scan document (metrics + services).
    """
    global _specs_refreshed_at_boot

    if auto_alert is None:
        auto_alert = config.AUTO_ALERT_ON_BREACH

    # Read the previous scan's timestamp BEFORE writing this one: the difference
    # is how long the monitor was absent, and this is the only moment it can know.
    try:
        previous_at = state.last_scan_at()
    except Exception:
        log.exception("could not read the previous scan time")
        previous_at = None

    scan = agent1_scanner.run_scan()

    if config.HEALTHCHECK_ENABLED:
        health = healthcheck.run_health_checks()
        scan["services"] = health["results"]
        scan["services_down"] = health["down"]
        scan["services_down_count"] = health["down_count"]
        scan["services_total"] = health["total"]
    else:
        scan["services"] = []
        scan["services_down"] = []
        scan["services_down_count"] = 0
        scan["services_total"] = 0

    state.set_last_scan(scan)
    log.info("scan complete: mode=%s breaches=%s/%s services_down=%s/%s no_data=%s",
             scan["mode"], scan["breach_count"], scan["total"],
             scan["services_down_count"], scan["services_total"],
             scan.get("no_data_count", 0))

    # A gap is reported whether or not anything is currently wrong - the point is
    # that for that window there was no observation at all, so "nothing wrong" is
    # not a claim the monitor is entitled to make.
    gap = detect_scan_gap(previous_at, datetime.now(timezone.utc))
    if gap:
        scan["monitoring_gap"] = gap
        log.warning("monitoring gap: no scan for %s min (~%s missed) from %s",
                    gap["minutes"], gap["missed_scans"], gap["from"])

    if auto_alert:
        _maybe_auto_alert(scan)
    if gap and config.ALERT_ON_SCAN_GAP:
        _alert_scan_gap(scan, gap)

    # Instance specs (slow cadence, so this is usually a no-op) and the docker
    # workload list. Both are dashboard context rather than alert inputs, so
    # neither is allowed to break a scan cycle.
    try:
        import cloudspec
        # Force on the FIRST scan of each process. A restart is exactly the moment
        # a human has changed something - this deploy follows a resize - and the
        # usual trigger is a 6-hour clock, so a new denominator can otherwise sit
        # wrong for most of a working day. _contradicted() shortens that only for
        # hosts this monitor also collects containers from; a peer monitor
        # watching another environment has no docker view of them at all, which is
        # how Backend Production kept reading "8 GB RAM" on the staging dashboard
        # hours after being resized to 16 GB.
        cloudspec.refresh_specs(force=not _specs_refreshed_at_boot)
        _specs_refreshed_at_boot = True
    except Exception:
        log.exception("instance spec refresh failed")
    try:
        import containers
        containers.refresh()
    except Exception:
        log.exception("container collection failed")

    # Keep history bounded (runs every cycle; only rows past the retention
    # window are removed, so it is a cheap indexed delete most cycles).
    try:
        pruned = state.prune_history(config.HISTORY_RETENTION_DAYS)
        if pruned:
            log.info("pruned %s scan run(s) older than %s days",
                     pruned, config.HISTORY_RETENTION_DAYS)
    except Exception:  # pruning must never break a scan cycle
        log.exception("history pruning failed")
    try:
        import containers
        dropped = containers.prune_samples(config.CONTAINER_HISTORY_DAYS)
        if dropped:
            log.info("pruned %s container sample(s) older than %s days",
                     dropped, config.CONTAINER_HISTORY_DAYS)
    except Exception:
        log.exception("container sample pruning failed")

    return scan


def detect_scan_gap(previous_at, now):
    """``{from, to, minutes, missed_scans}`` when the monitor was away, else None.

    None on the first scan of a fresh database: there is no previous run to
    compare against, and a first start is not an outage.
    """
    if previous_at is None:
        return None
    minutes = (now - previous_at).total_seconds() / 60.0
    interval = max(float(config.SCAN_INTERVAL_MINUTES), 1.0)
    if minutes <= interval * config.SCAN_GAP_INTERVALS:
        return None
    return {
        "from": previous_at.isoformat(),
        "to": now.isoformat(),
        "minutes": round(minutes, 1),
        # One interval is the expected spacing; the rest are scans that never ran.
        "missed_scans": max(int(minutes // interval) - 1, 1),
    }


def _alert_scan_gap(scan: dict, gap: dict) -> None:
    """Email that the monitor was blind, separately from any breach alert.

    Deliberately NOT routed through alerting.decide(): that is transition-based
    over problem keys, and "there were no observations" is not a problem key. It
    also fires once by construction - the next cycle's previous_at is this scan,
    so the gap is gone.
    """
    try:
        alert = agent2_alerter.send_alert(scan)
        alert["trigger"] = "auto"
        alert["reason"] = "scan-gap"
        state.set_last_alert(alert)
    except Exception:
        log.exception("scan-gap alert failed to send")


def _maybe_auto_alert(scan: dict) -> None:
    """Decide whether this cycle warrants an email, and send if so.

    Transition-based (see alerting.decide): a new problem, a full recovery, or a
    periodic reminder — never one email per cycle for a stuck metric.
    """
    # The current scan is already persisted, so read the recent history straight
    # back out: decide() needs several scans to confirm a breach has persisted
    # rather than merely flapped across the threshold.
    reason = alerting.decide(
        state.recent_problem_key_sets(config.ALERT_CONFIRM_SCANS + 1),
        state.last_auto_alert(),
        datetime.now(timezone.utc),
        config.ALERT_RENOTIFY_MINUTES,
        config.ALERT_ON_RECOVERY,
        config.ALERT_CONFIRM_SCANS,
    )
    if not reason:
        return

    # A "stopped reporting" alert must be able to say WHAT went quiet, otherwise
    # the email arrives with an empty problem list.
    try:
        scan["stopped_reporting"] = state.stopped_reporting()
    except Exception:
        log.exception("could not resolve stopped-reporting metrics")
        scan["stopped_reporting"] = []

    # Which service on the box is actually heavy. Uses the rows collected on the
    # previous cycle, so naming the culprit costs no extra SSH in the alert path.
    try:
        import containers
        scan["top_consumers"] = containers.for_alert(scan)
    except Exception:
        log.exception("top-consumer lookup failed; alerting without it")
        scan["top_consumers"] = {}

    log.warning("auto-alert (%s): %s metric breach, %s service down, %s stopped reporting",
                reason, scan["breach_count"], scan["services_down_count"],
                len(scan["stopped_reporting"]))

    # Same reason as containers.refresh(): evidence collection is slow I/O, and a
    # read transaction held open across it pins the snapshot and blocks VACUUM.
    try:
        from db import db
        db.session.rollback()
    except Exception:
        pass

    # Identify WHICH service/query caused it, so the email carries evidence
    # rather than guesses. Never let a diagnostics failure block the alert.
    try:
        import diagnostics
        scan["diagnostics"] = diagnostics.collect_for_scan(scan)
        # Persist alongside the scan so the dashboard shows the same evidence.
        state.attach_diagnostics(scan["diagnostics"])
    except Exception:
        log.exception("diagnostics collection failed; sending alert without it")

    alert = agent2_alerter.send_alert(scan)
    alert["trigger"] = "auto"
    alert["reason"] = reason if not alert.get("reason") else f"{reason}: {alert['reason']}"
    state.set_last_alert(alert)


def scan_is_due(now=None) -> bool:
    """Whether this cycle still needs a scan, or another node already did it.

    Asked while holding the lock, because the lock alone is not enough. A lock
    stops two nodes scanning at the same moment; it does nothing about two nodes
    whose timers are a few seconds apart, which each take it uncontended and
    produce two scans and two alert emails per interval. (That is not
    hypothetical — it is what the first two-container run of this did.)

    True when the lock is off (one node, today's behaviour), when nothing has
    ever been scanned, or when the last run is old enough that the cycle is
    genuinely uncovered.
    """
    if not config.SCAN_LEADER_LOCK:
        return True
    try:
        previous = state.last_scan_at()
    except Exception:
        # Never let an unanswerable question stop the monitor scanning.
        log.exception("could not read the previous scan time; scanning")
        return True
    if previous is None:
        return True
    now = now or datetime.now(timezone.utc)
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    elapsed = (now - previous).total_seconds()
    due_after = config.SCAN_INTERVAL_MINUTES * 60 * config.SCAN_DUE_FRACTION
    return elapsed >= due_after


def _run_if_leader() -> None:
    """Run one cycle, but only once across the deployment.

    Two gates, and both are needed. The lock makes the check-then-scan atomic,
    so two nodes cannot both conclude a scan is due; the due check is what makes
    it one scan per INTERVAL rather than one scan per node per interval.

    Only the SCHEDULED cycle is gated. ``/api/scan`` stays ungated on purpose:
    a person pressing Scan is asking this node to scan now, and refusing them
    because the other node happens to hold the lock would be a bug, not a
    safeguard.
    """
    import leader

    with leader.scan_leadership() as is_leader:
        if not is_leader:
            return
        if not scan_is_due():
            log.info("another node has already scanned this cycle; standing down")
            return
        run_scan_job()


def _scan_job() -> None:
    """APScheduler entry point. Runs in a background thread with no request
    context, so push the captured Flask app context for DB access."""
    if _app is not None:
        with _app.app_context():
            _run_if_leader()
    else:
        _run_if_leader()


def start(app=None) -> BackgroundScheduler:
    global _scheduler, _app
    _app = app
    if _scheduler is not None:
        return _scheduler

    from datetime import datetime

    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(
        _scan_job,
        trigger="interval",
        minutes=config.SCAN_INTERVAL_MINUTES,
        id="cloudmonitor_scan",
        next_run_time=datetime.now(),  # run the FIRST scan immediately, in the background
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    log.info("scheduler started: scanning every %s min (auto_alert=%s, healthchecks=%s)",
             config.SCAN_INTERVAL_MINUTES, config.AUTO_ALERT_ON_BREACH, config.HEALTHCHECK_ENABLED)
    return _scheduler


def shutdown() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
