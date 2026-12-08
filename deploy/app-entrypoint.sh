#!/bin/sh
# Backend container entrypoint.
#
# R9 asks that a node start from image + env alone, and R7 that migrations be a
# one-off step rather than something every container does on every boot. Both
# are env switches here so one image covers every deployment:
#
#   RUN_MIGRATIONS=true|false   apply migrations before serving (default true).
#                               The HA backend compose sets this false: the
#                               release script migrates ONCE, then rolls the
#                               containers. db_upgrade.py also takes an advisory
#                               lock, so leaving it true is safe but wasteful.
#   RUN_SEED=true|false         run `flask seed` (default true). Seeding is a
#                               bootstrap: it creates instances only when the
#                               inventory is empty, so it never resurrects an
#                               instance deleted from the register page.
#   GUNICORN_WORKERS            default 1. See below before raising it.
#   GUNICORN_THREADS            default 4.
#   GUNICORN_GRACEFUL_TIMEOUT   default 30. Must exceed DRAIN_SECONDS, or the
#                               master SIGKILLs the worker mid-drain.
#   APP_BIND                    default 0.0.0.0:5000.
#
# GUNICORN_WORKERS stays 1 unless SCAN_LEADER_LOCK is on. The scheduler is
# in-process, so a second worker is a second scanner: duplicate scan rows,
# duplicate alert emails, and two rounds of SSH diagnostics per cycle. With the
# lock on, extra workers are safe because only one of them can hold it.
set -e

: "${RUN_MIGRATIONS:=true}"
: "${RUN_SEED:=true}"
: "${GUNICORN_WORKERS:=1}"
: "${GUNICORN_THREADS:=4}"
: "${GUNICORN_GRACEFUL_TIMEOUT:=30}"
: "${APP_BIND:=0.0.0.0:5000}"

case "${RUN_MIGRATIONS}" in
  1|true|TRUE|yes|on) python Backend/scripts/db_upgrade.py ;;
  *) echo "entrypoint: RUN_MIGRATIONS=${RUN_MIGRATIONS}, skipping migrations" ;;
esac

case "${RUN_SEED}" in
  1|true|TRUE|yes|on) python -m flask seed ;;
  *) echo "entrypoint: RUN_SEED=${RUN_SEED}, skipping seed" ;;
esac

if [ "${GUNICORN_WORKERS}" != "1" ] && [ "${SCAN_LEADER_LOCK:-false}" != "true" ]; then
  echo "entrypoint: refusing to start ${GUNICORN_WORKERS} workers with" \
       "SCAN_LEADER_LOCK unset — each worker would run its own scheduler," \
       "scanning and alerting once per worker." >&2
  exit 1
fi

exec gunicorn \
  --workers "${GUNICORN_WORKERS}" \
  --threads "${GUNICORN_THREADS}" \
  --graceful-timeout "${GUNICORN_GRACEFUL_TIMEOUT}" \
  --chdir Backend \
  --bind "${APP_BIND}" \
  wsgi:app
