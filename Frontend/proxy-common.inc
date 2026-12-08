# Shared proxy settings for /api and /auth (included by default.conf).
#
# HTTP/1.1 with an emptied Connection header is what lets the upstream keepalive
# in upstream.conf actually be used; the default HTTP/1.0 opens a new connection
# per request.
proxy_http_version 1.1;
proxy_set_header Connection "";

proxy_set_header Host $host;
# Append rather than overwrite: behind WAF -> ALB this node is not the first hop,
# and replacing the chain with $remote_addr throws away the real client. The
# backend's TRUST_PROXY_HOPS must match the number of hops that really prepend
# here, or it reads the wrong address.
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Real-IP $remote_addr;

# Try the other backend node when one refuses, times out or answers 5xx. A POST
# is NOT retried by default (non_idempotent is deliberately not set): replaying
# a save that may already have been applied is worse than failing it.
proxy_next_upstream error timeout http_502 http_503 http_504;
proxy_next_upstream_tries 2;

# A scan triggered from the dashboard can run for a while.
proxy_connect_timeout 5s;
proxy_send_timeout 120s;
proxy_read_timeout 120s;
