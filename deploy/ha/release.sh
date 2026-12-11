#!/usr/bin/env bash
# Rolling release for one server (runbook phase 5 step 3, phase 9).
#
#   bash deploy/ha/release.sh be <branch|tag|commit>
#   bash deploy/ha/release.sh fe <branch|tag|commit>
#
# DRAIN THE SERVER IN THE ALB FIRST (weight 0, wait 30 s). This script does not
# touch the load balancer: giving a script the ability to change the ALB is how
# a bad release takes both zones out at once.
#
# In order: refuse to run on unfilled settings or a dirty checkout, check out
# the exact commit, keep the running image as :prev for rollback, build, run
# migrations ONCE before any container (backend only), then recreate the
# container and wait for it to be healthy.
set -euo pipefail

ROLE="${1:-}"; REF="${2:-}"
case "$ROLE" in be|fe) ;; *) echo "usage: $0 be|fe <branch|tag|commit>" >&2; exit 2 ;; esac
[ -n "$REF" ] || { echo "usage: $0 $ROLE <branch|tag|commit>" >&2; exit 2; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SETTINGS="${CAM_SETTINGS:-/opt/cam-pilot}"
DC="bash ${REPO}/deploy/ha/dc.sh ${ROLE}"
cd "$REPO"

echo "== release ${ROLE} ${REF} on $(hostname) ($(hostname -I | awk '{print $1}'))"

# 1. refuse to deploy a half-configured or half-committed server.
# The file is ".env": a glob of *.env does not match a leading dot, so the
# first version of this check read nothing and could never refuse.
# "|| true": under set -e + pipefail a grep that finds NOTHING - the good case -
# fails the assignment, and the script died silently on every filled-in server.
hit=$(grep -nE 'FILL_|CHANGE_ME' "${SETTINGS}/.env" 2>/dev/null | head -1 | cut -d= -f1 || true)
if [ -n "$hit" ]; then
  echo "refusing: a placeholder is still in ${SETTINGS}/.env (${hit})" >&2; exit 1
fi
# IMPORT_INVENTORY: an inventory_copy.py export to load into an EMPTY database
# before the first start - checked here, before anything on the server changes.
if [ -n "${IMPORT_INVENTORY:-}" ]; then
  [ "$ROLE" = "be" ] || { echo "refusing: IMPORT_INVENTORY is for the backend" >&2; exit 1; }
  [ -s "$IMPORT_INVENTORY" ] || { echo "refusing: no inventory file at $IMPORT_INVENTORY" >&2; exit 1; }
fi
if [ -n "$(git status --porcelain)" ]; then
  echo "refusing: the checkout has local changes — commit or stash them" >&2
  git status --short >&2; exit 1
fi

# 2. the exact commit, printed so the write-up can name it.
git fetch --all --tags --prune
git checkout --detach "$REF"
echo "== commit $(git rev-parse --short HEAD) — $(git log -1 --format=%s)"

# 3. keep the running image for rollback.
# Own names, never the single-node cloud-agent-*:latest (see the compose files).
IMAGE=$([ "$ROLE" = "be" ] && echo cam-ha-backend:latest || echo cam-ha-frontend:latest)
if docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker tag "$IMAGE" "${IMAGE%:*}:prev"
  echo "== kept $(docker image inspect --format '{{.Id}}' "$IMAGE" | cut -c8-19) as ${IMAGE%:*}:prev"
fi

# 4. build.
$DC build

# 5. migrations ONCE, before any app container, and never from the frontend.
#    db_upgrade.py takes a blocking advisory lock, so a second server running
#    this at the same moment waits rather than racing Alembic.
if [ "$ROLE" = "be" ]; then
  echo "== migrations"
  $DC run --rm --no-deps -e RUN_MIGRATIONS=false -e RUN_SEED=false \
    --entrypoint python app Backend/scripts/db_upgrade.py
  # 5b. the inventory, between the migrations and the first start: seed (run by
  #     the entrypoint) creates the STOCK instances only when the table is
  #     empty, so loading production's list first is what keeps them out.
  #     inventory_copy.py refuses a non-empty inventory, which stops the
  #     release here, before any container is replaced.
  if [ -n "${IMPORT_INVENTORY:-}" ]; then
    echo "== inventory from ${IMPORT_INVENTORY}"
    $DC run --rm --no-deps -T -e RUN_MIGRATIONS=false -e RUN_SEED=false       --entrypoint python app Backend/scripts/inventory_copy.py import < "$IMPORT_INVENTORY"
  fi
fi

# 6. recreate and wait for healthy.
$DC up -d --force-recreate --no-deps
CID=$($DC ps -q | head -1)
echo "== waiting for healthy (90 s)"
for _ in $(seq 1 90); do
  st=$(docker inspect --format '{{.State.Health.Status}}' "$CID" 2>/dev/null || echo starting)
  [ "$st" = "healthy" ] && { echo "== healthy"; break; }
  [ "$st" = "unhealthy" ] && { echo "== UNHEALTHY"; docker logs --tail 30 "$CID"; exit 1; }
  sleep 1
done
st=$(docker inspect --format '{{.State.Health.Status}}' "$CID" 2>/dev/null || echo unknown)
if [ "$st" != "healthy" ]; then
  echo "== did not become healthy in 90 s (status: $st)"; docker logs --tail 30 "$CID"; exit 1
fi

# 7. say what to check before putting the server back in the rotation.
BIND=$(grep -E '^CAM_BIND_IP=' "${SETTINGS}/.env" 2>/dev/null | cut -d= -f2- || true)
if [ "$ROLE" = "be" ]; then
  PORT=$(grep -E '^BE_HOST_PORT=' "${SETTINGS}/.env" 2>/dev/null | cut -d= -f2- || echo 13301)
  echo "== check:  curl -s http://${BIND:-<this server>}:${PORT}/health/ready"
  echo "==         python Backend/scripts/ha_check.py   (inside the container)"
else
  PORT=$(grep -E '^FE_HOST_PORT=' "${SETTINGS}/.env" 2>/dev/null | cut -d= -f2- || echo 8085)
  echo "== check:  curl -s -o /dev/null -w '%{http_code}\n' http://${BIND:-<this server>}:${PORT}/health"
fi
echo "== then set this server's weight back to 100 in the ALB server group."
