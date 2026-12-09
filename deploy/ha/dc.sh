#!/usr/bin/env bash
# Docker Compose wrapper. Settings live in /opt/<app>-pilot, OUTSIDE the git
# checkout, so `git pull` can never overwrite them and no secret is ever in the
# repository (runbook phase 2, step 4; phase 5, step 3).
#
#   bash deploy/ha/dc.sh be ps
#   bash deploy/ha/dc.sh fe up -d --build
#
# --project-directory is what makes compose read .env from the settings folder
# while the compose file itself comes from the checkout.
set -euo pipefail

ROLE="${1:-}"; shift || true
case "$ROLE" in
  be) FILE="docker-compose.ha.backend.yml" ;;
  fe) FILE="docker-compose.ha.frontend.yml" ;;
  *)  echo "usage: $0 be|fe <compose args...>" >&2; exit 2 ;;
esac

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SETTINGS="${CAM_SETTINGS:-/opt/cam-pilot}"

[ -d "$SETTINGS" ] || { echo "no settings folder at $SETTINGS" >&2; exit 1; }

# The compose files build from ${CAM_SRC}. Without it, "build: ." would resolve
# against --project-directory - the settings folder, which has no Dockerfile.
export CAM_SRC="$REPO"

exec docker compose \
  --project-name "cam-${ROLE}" \
  --project-directory "$SETTINGS" \
  -f "${REPO}/${FILE}" \
  "$@"
