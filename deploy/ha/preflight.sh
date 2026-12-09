#!/usr/bin/env bash
# Runbook phase 2, step 5: read-only preflight. Run as root on the server you
# are about to deploy to, BEFORE anything is started.
#
#   bash deploy/ha/preflight.sh be     # on a backend server
#   bash deploy/ha/preflight.sh fe     # on a frontend server
#
# It changes nothing. It fails on the things that cost the PM pilot days:
# a port already taken by a cloned app, a Docker subnet that collides with the
# VPC or an office range, a missing route to the Synology or the RDS, and no
# Internet because the vSwitch has no SNAT entry.
#
# Settings are read from /opt/<app>-pilot/.env (override with CAM_SETTINGS).
set -u

ROLE="${1:-}"
case "$ROLE" in
  be|fe) ;;
  *) echo "usage: $0 be|fe" >&2; exit 2 ;;
esac

SETTINGS="${CAM_SETTINGS:-/opt/cam-pilot}"
PASS=0; FAIL=0; WARN=0

ok()   { printf 'PASS  %-28s %s\n' "$1" "${2:-}"; PASS=$((PASS+1)); }
bad()  { printf 'FAIL  %-28s %s\n' "$1" "${2:-}"; FAIL=$((FAIL+1)); }
warn() { printf 'WARN  %-28s %s\n' "$1" "${2:-}"; WARN=$((WARN+1)); }

# The guideline's own list. A Docker network inside any of these silently hides
# the real route to ApsaraDB, the Synology or the office from the host.
RESERVED_NETS="172.16.0.0/12 172.30.0.0/16 10.1.1.0/24 192.168.100.0/29 \
172.31.64.0/20 10.10.10.0/24 192.168.1.0/24 172.23.0.0/16"

SYNOLOGY="${SYNOLOGY_HOST:-172.30.1.94}"

echo "preflight ($ROLE) on $(hostname) — $(hostname -I)"
echo "settings: ${SETTINGS}"
echo

# --- 0. the right server -----------------------------------------------------
# "A command did nothing, or something unexpected / run on the wrong server
# (prompts look alike)" is in the runbook's troubleshooting table.
if [ -n "${EXPECT_IP:-}" ]; then
  if hostname -I | tr ' ' '\n' | grep -qx "${EXPECT_IP}"; then
    ok "right server" "${EXPECT_IP}"
  else
    bad "right server" "EXPECT_IP=${EXPECT_IP} is not an address of this host"
  fi
else
  warn "right server" "set EXPECT_IP to have this checked"
fi

# --- 1. settings present and filled in ---------------------------------------
if [ -d "${SETTINGS}" ]; then
  ok "settings folder" "${SETTINGS}"
  if [ -f "${SETTINGS}/.env" ]; then
    # NB: the file is ".env", and a glob of *.env does not match a leading
    # dot — this check looked at nothing at all until that was noticed.
    hit=$(grep -nE 'FILL_|CHANGE_ME' "${SETTINGS}/.env" 2>/dev/null | head -1 | cut -d= -f1)
    if [ -n "${hit}" ]; then
      bad "settings filled in" "placeholder still there: ${hit}"
    else
      ok "settings filled in"
    fi
  else
    bad "settings file" "${SETTINGS}/.env is missing"
  fi
else
  bad "settings folder" "${SETTINGS} does not exist (runbook phase 2, step 4)"
fi

# Read a key the way docker compose reads .env: KEY=value, the last assignment
# wins, surrounding quotes are dropped, " #..." after an unquoted value is a
# comment. NEVER source the file: a compose .env is not shell. In the shipped
# template "OIDC_SCOPES=openid email profile" runs a command called `email`,
# and "OIDC_CLIENT_ID=<client_id ...>" is a syntax error that silently
# abandons every line after it - which is how CAM_SUBNET, DATABASE_HOST and
# CAM_BIND_IP all read as unset on a file that had them. A ">" in a value
# would also have made this read-only script write a file, as root.
envget() {
  f="${SETTINGS}/.env"; [ -f "$f" ] || return 0
  v=$(grep -E "^[[:space:]]*$1[[:space:]]*=" "$f" | tail -1 | cut -d= -f2-)
  v="${v#"${v%%[![:space:]]*}"}"                    # leading blanks
  dq='"'; sq="'"
  case "$v" in
    "$dq"*) v="${v#?}"; v="${v%%"$dq"*}" ;;
    "$sq"*) v="${v#?}"; v="${v%%"$sq"*}" ;;
    *)      v="${v%%[[:space:]]#*}"; v="${v%"${v##*[![:space:]]}"}" ;;
  esac
  printf '%s' "$v"
}
# The command line wins over the file, so any of these can be overridden for
# one run (DATABASE_HOST=... bash deploy/ha/preflight.sh be).
for k in BE_HOST_PORT FE_HOST_PORT CAM_SUBNET CAM_FE_SUBNET DATABASE_HOST \
         DATABASE_PORT REDIS_HOST REDIS_PORT OFFICE_PROBE_IP; do
  [ -n "${!k:-}" ] || printf -v "$k" '%s' "$(envget "$k")"
done

# --- 2. docker ---------------------------------------------------------------
if command -v docker >/dev/null 2>&1; then
  if docker compose version >/dev/null 2>&1; then
    ok "docker + compose v2" "$(docker --version | cut -d, -f1)"
  else
    bad "docker compose v2" "not installed"
  fi
else
  bad "docker" "not installed"
fi

# --- 3. nothing of someone else's is running ---------------------------------
# A clone of a production server starts every production container at boot, and
# those run the same jobs against the production database as the real ones.
others=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -v '^cam' | wc -l)
if [ "${others}" -gt 0 ]; then
  warn "other containers" "${others} running and not ours — confirm each is meant to be here"
  docker ps --format '    {{.Names}}  {{.Image}}' 2>/dev/null | grep -v '^    cam' || true
else
  ok "other containers" "none"
fi
if crontab -l 2>/dev/null | grep -qv '^#'; then
  warn "crontab" "entries present — a clone's cron runs jobs twice"
fi
if systemctl is-active --quiet nginx 2>/dev/null; then
  warn "host nginx" "running — a clone's vhosts answer for other apps"
fi

# --- 4. ports free -----------------------------------------------------------
if [ "$ROLE" = "be" ]; then PORT="${BE_HOST_PORT:-13301}"; else PORT="${FE_HOST_PORT:-8085}"; fi
if ss -ltn 2>/dev/null | awk '{print $4}' | grep -qE "[:.]${PORT}\$"; then
  bad "port ${PORT}" "already listening — pick another and record it in the register"
else
  ok "port ${PORT}" "free"
fi
# Stopped containers hold their published ports' claim in compose, so look at
# every container, not just the running ones.
if docker ps -a --format '{{.Ports}}' 2>/dev/null | grep -q ":${PORT}->"; then
  warn "port ${PORT}" "claimed by a stopped container"
fi

# --- 5. docker subnet --------------------------------------------------------
SUBNET="${CAM_SUBNET:-${CAM_FE_SUBNET:-}}"
if [ -z "${SUBNET}" ]; then
  warn "docker subnet" "CAM_SUBNET not set in ${SETTINGS}/.env"
else
  clash=""
  for net in ${RESERVED_NETS}; do
    if python3 - "$SUBNET" "$net" <<'PY' 2>/dev/null
import ipaddress, sys
a = ipaddress.ip_network(sys.argv[1]); b = ipaddress.ip_network(sys.argv[2])
sys.exit(0 if a.overlaps(b) else 1)
PY
    then clash="${clash} ${net}"; fi
  done
  if [ -n "${clash}" ]; then
    bad "docker subnet" "${SUBNET} overlaps${clash}"
  else
    ok "docker subnet" "${SUBNET} clear of the VPC and office ranges"
  fi
  # Also: already in use on THIS server by another app.
  if docker network inspect $(docker network ls -q) 2>/dev/null \
       | grep -q "\"Subnet\": \"${SUBNET}\""; then
    warn "docker subnet" "${SUBNET} is already used by a network on this server"
  fi
fi

# --- 6. routes ---------------------------------------------------------------
# "dev br-..." means a Docker bridge has captured the route; that is the failure
# that hid the Synology and the office from the PM pilot's servers.
check_route() {
  out=$(ip route get "$1" 2>&1) || { bad "route to $2" "${out}"; return; }
  case "${out}" in
    *" dev br-"*|*" dev docker"*)
      bad "route to $2" "goes via a Docker bridge: ${out%% src*}" ;;
    *) ok "route to $2" "${out%% src*}" ;;
  esac
}
if [ "$ROLE" = "be" ]; then
  check_route "${SYNOLOGY}" "Synology (${SYNOLOGY})"
fi
if [ -n "${OFFICE_PROBE_IP:-}" ]; then
  check_route "${OFFICE_PROBE_IP}" "the office"
fi

# --- 7. reachability ---------------------------------------------------------
probe() {  # host port label
  if timeout 5 bash -c ">/dev/tcp/$1/$2" 2>/dev/null; then ok "$3" "$1:$2 reachable"
  else bad "$3" "$1:$2 unreachable"; fi
}
if [ "$ROLE" = "be" ]; then
  if [ -n "${DATABASE_HOST:-}" ]; then
    probe "${DATABASE_HOST}" "${DATABASE_PORT:-5432}" "ApsaraDB"
  else
    warn "ApsaraDB" "set DATABASE_HOST to have this checked"
  fi
  [ -n "${REDIS_HOST:-}" ] && probe "${REDIS_HOST}" "${REDIS_PORT:-6379}" "ApsaraDB Redis"
fi
code=$(curl -sS -m 10 -o /dev/null -w '%{http_code}' https://github.com 2>/dev/null)
if [ "${code}" = "200" ]; then
  ok "internet (github)" "200"
else
  bad "internet (github)" "got '${code:-nothing}' — the vSwitch needs its own SNAT entry"
fi

echo
echo "${PASS} passed, ${WARN} warnings, ${FAIL} failed"
[ "${FAIL}" -eq 0 ]
