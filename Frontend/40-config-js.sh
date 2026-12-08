#!/bin/sh
# Rendered at container start (the official nginx image runs every *.sh in
# /docker-entrypoint.d before starting nginx):
#   * config.js     <- API_BASE          (where the browser calls the API)
#   * default.conf  <- the server block
#   * upstream.conf <- BACKEND_SERVERS   (which backend nodes /api goes to)
#   * realip.conf   <- TRUSTED_PROXY_CIDRS (whose X-Forwarded-For to believe)
#
# Single-origin setups set API_BASE to this same origin (or leave it "" for a
# relative base).
#
# BACKEND_ORIGIN  one backend, as a URL        -> http://app:5000   (today)
# BACKEND_SERVERS one or more host:port, comma or space separated, which under
#                 the ALB is the internal listener's Zone A and Zone B
#                 addresses -> "172.28.92.68:13000,172.28.103.207:13000"
# Setting BACKEND_SERVERS wins; leaving it unset keeps exactly today's
# behaviour, with BACKEND_ORIGIN as the only upstream.
set -e
: "${API_BASE:=http://localhost:5000}"
: "${BACKEND_ORIGIN:=http://127.0.0.1:5000}"
: "${BACKEND_SERVERS:=}"
# Idle upstream connections must be dropped BEFORE the load balancer drops them,
# or nginx sends a request down a connection the ALB has already closed. A POST
# on a closed connection is not retried, so that lands as an occasional failed
# save. The ALB's idle timeout is 75 s; stay well under it.
: "${BACKEND_KEEPALIVE_TIMEOUT:=10s}"
: "${BACKEND_KEEPALIVE:=16}"
: "${TRUSTED_PROXY_CIDRS:=}"
export API_BASE BACKEND_ORIGIN

envsubst '${API_BASE}' \
  < /usr/share/nginx/html/config.js.template \
  > /usr/share/nginx/html/config.js

cp /etc/nginx/conf.d/default.conf.template /etc/nginx/conf.d/default.conf

# --- upstream ---------------------------------------------------------------
if [ -n "${BACKEND_SERVERS}" ]; then
  servers=$(echo "${BACKEND_SERVERS}" | tr ',' ' ')
else
  # Strip the scheme off BACKEND_ORIGIN: an upstream takes host:port, not a URL.
  servers=$(echo "${BACKEND_ORIGIN}" | sed -e 's#^[a-zA-Z][a-zA-Z0-9+.-]*://##' -e 's#/.*$##')
fi

{
  echo "upstream cam_backend {"
  for s in ${servers}; do
    # max_fails=2 fail_timeout=10s, the settings the guideline's runbook
    # (phase 6, step 2) proved: an address that fails twice is skipped for 10 s.
    # A failed GET is retried on the other address; a failed POST is not re-sent.
    echo "    server ${s} max_fails=2 fail_timeout=10s;"
  done
  echo "    keepalive ${BACKEND_KEEPALIVE};"
  echo "    keepalive_timeout ${BACKEND_KEEPALIVE_TIMEOUT};"
  echo "}"
} > /etc/nginx/conf.d/upstream.conf

# --- real client IP ----------------------------------------------------------
# Only believe X-Forwarded-For from hops we name. Unset = believe nobody, which
# is right for a node reached directly.
: > /etc/nginx/conf.d/realip.conf
if [ -n "${TRUSTED_PROXY_CIDRS}" ]; then
  for cidr in $(echo "${TRUSTED_PROXY_CIDRS}" | tr ',' ' '); do
    echo "set_real_ip_from ${cidr};" >> /etc/nginx/conf.d/realip.conf
  done
  {
    echo "real_ip_header X-Forwarded-For;"
    echo "real_ip_recursive on;"
  } >> /etc/nginx/conf.d/realip.conf
fi

if [ -n "${BACKEND_SERVERS}" ]; then
  echo "nginx: HA mode, /api/ spread over: ${servers}"
else
  echo "nginx: single-backend mode, /api/ -> ${servers}"
fi
echo "FE config: API_BASE=${API_BASE} | keepalive=${BACKEND_KEEPALIVE}/${BACKEND_KEEPALIVE_TIMEOUT} | trusted=[${TRUSTED_PROXY_CIDRS}]"
