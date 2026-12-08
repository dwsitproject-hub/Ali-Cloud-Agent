# HA / API GW / Redis readiness — Cloud Agent Monitoring

Step 1 deliverable for *HA, API GW, Redis & DRC — Application Team Guideline v4*,
**re-checked against the 8 Dec 2026 revision** (which added the Environment
reference and replaced the two recipes with an 11-phase runbook). Scores this app against R1–R10, lists every hostname, port, job,
file path and outside system it uses, lists its API Gateway candidates, and
records where this team disagrees with the guideline.

App name in the guideline's per-app table: **Ali-Cloud-Agent** (verdict
"Moderate", effort S, app-specific work "APScheduler one replica: active Zone A,
standby Zone B"). See [Findings for the HA lead](#5-findings-for-the-ha-lead) —
this team proposes a different answer for that one line.

Branch: `production-refactor`. **Step 2 is implemented** — see
[What was built](#6-what-was-built-step-2). Every change is behind an env
setting whose default is today's behaviour, so the running single-node
production is unchanged until each one is switched on. Steps 3–7 (two-node
test on staging, Zone B pilot, ALB onboarding, cutover, removing the old path)
are not started.

---

## 1. Scorecard R1–R10

| # | Rule | Verdict | Evidence in this repo | Work needed |
|---|------|---------|------------------------|-------------|
| R1 | No app ends TLS; trust proxy headers only from known hops | **Pass, with a gap** | No `ssl_context`, no `ssl_certificate`, no 8443 anywhere. TLS is already terminated upstream. | No `ProxyFix`. After cutover there are three hops in front of the BE (WAF → ALB → FE nginx, plus the internal ALB listener), so `request.scheme` and `request.remote_addr` are wrong. Flask-WTF's HTTPS referer check silently stops applying when the scheme reads `http`. Add `ProxyFix` with the hop count from env. |
| R2 | Same FE image on both FE nodes; no state in the FE | **Fail** | `container_name: cloud-agent-fe` / `cloud-agent-app` / `cloud-agent-db` in all four compose files. The FE itself is stateless — `config.js` and `default.conf` are rendered from `API_BASE` / `BACKEND_ORIGIN` at container start (`Frontend/40-config-js.sh`). | Drop every `container_name` — it makes a second replica on one host impossible. No host-IP port binds exist. |
| R3 | BE exposes only `/api` + health; FE forwards `/api` to both BEs | **Both failed; both fixed** | The BE serves no pages — no template folder, no static folder, every route under `/api/*` or `/auth/*`. But it did **not** pass the guideline's check: the login guard caught the unmatched route and `/` answered **302 to the frontend login**, not 404, which also advertised the frontend URL to anyone probing the port. Found by writing the test, not by reading the code. `_require_login` now lets an unmatched route fall through to Flask's own 404. | `Frontend/default.conf.template` has `proxy_pass ${BACKEND_ORIGIN}` — one origin, no `upstream`, no retry, no keepalive, HTTP/1.0 to the backend. Needs an `upstream` holding the ALB internal listener's two zone addresses, `proxy_next_upstream`, `proxy_http_version 1.1`, and a keepalive idle below the ALB's 75 s. **`BACKEND_API_ONLY` is not needed here** — there is nothing for it to switch off. |
| R4 | No session, cache or file in process memory or local disk | **Pass** | Flask's default session is a signed cookie: no server-side session store, so a request landing on either node works. The OIDC `state` and the PKCE `code_verifier` ride that same cookie, so a login started on one node completes on the other. No `open(..., 'w')`, no `tempfile`, no uploads. `cloudspec` and `containers` cache on the `Instance` row, not in the process. | Deploy discipline only: `SECRET_KEY` must be byte-identical on both BE nodes, and `./secrets` (the diagnostics SSH key) must exist on both. Both go into the pilot pre-flight check. |
| R5 | Every job runs once, not once per node | **Fail — the main work item** | `Backend/scheduler.py` starts an in-process `BackgroundScheduler` with one interval job (`cloudmonitor_scan`). Everything hangs off that one job: `agent1_scanner.run_scan`, `healthcheck.run_health_checks`, `cloudspec.refresh_specs`, `containers.refresh`, `state.prune_history`, `containers.prune_samples`, and the whole alert path. | Two BE nodes = two scans per interval = duplicate `scan_runs` rows, **duplicate alert e-mails**, and two sets of SSH diagnostics against every monitored host every cycle. Fix: a Postgres advisory lock held for the cycle, so exactly one node is the scanner and the other takes over on the next cycle if it dies. |
| R6 | Redis from env; survives failover and an empty Redis | **Not applicable today** | No Redis anywhere; `Backend/requirements.txt` has no client. | See [Findings](#5-findings-for-the-ha-lead) #5. Proposal: optional, env-gated, cache-only — never a hard dependency. |
| R7 | DB by hostname, TLS on, reconnect after failover, migrations once | **Partial** | `pool_pre_ping: True` and `pool_recycle: 280` are already set (`Backend/app.py`), so a dropped ApsaraDB session is recovered. `DATABASE_URL` is a hostname, from env. | Three gaps: (a) the compose `command` runs `flask db upgrade && flask seed` **on every container start**, so two BE containers starting together race on Alembic — migrations must become a one-off step before the containers; (b) pool size is not settable from env, and two nodes double the connection count against the instance's `max_connections`; (c) no `sslmode` / CA guidance in `deploy/env.app.example`. |
| R8 | No fixed IPs; Docker networks outside VPC ranges | **Fail** | No fixed IPs in code — the only `172.28.*` literals are fixtures in `Backend/tests/test_vhost_probe.py`. | **No compose file declares a `networks:` block at all**, so Docker allocates from its default pool `172.17–172.31`, inside the VPC's `172.16.0.0/12`. This is precisely the failure the guideline records (Synology and cross-zone routes silently lost). Needs a pinned `/24` per environment, registered with Infra. |
| R9 | Starts from image + env alone (DR) | **Partial** | One image, migrations idempotent, and `flask seed` is already a bootstrap that only fills an empty inventory — it will not resurrect deleted instances. | Two host-side items are not in the image: `./secrets/` (the diagnostics SSH key) and the `.env` file. Both need a documented DR step. |
| R10 | Staging uses the same images and env names as production | **Pass** | One `Dockerfile`, one image, env per environment (`deploy/env.app.example`, `env.db.example`, `env.fe.example`). `docker-compose.yml` is the single-box dev file only. | Add the new HA keys to all three examples at the same time, so staging and production keep identical key sets. |

### Also required (ALB and rolling updates)

| Item | Status | Work |
|------|--------|------|
| Health checks | **Fail on paths** | The app has `/api/health` (liveness) and `/api/ready` (DB + scan freshness), both public and both already right in substance. The ALB is specified against `HEAD /health` on the FE and `GET /health/ready` on the BE. Add `/health/live` and `/health/ready` as aliases on the BE — keep the `/api/*` paths, the dashboard and the compose healthchecks use them — and a `location = /health` returning 200 on the FE nginx. |
| Graceful stop | **Fail** | Nothing handles SIGTERM; `scheduler.shutdown` is only on `atexit`. Needed: on SIGTERM, start failing `/health/ready` so the ALB drains this node, stop the scheduler, let in-flight requests finish, close the pool, exit inside ~25 s. This matters more here than for most apps — a cycle holds the scan lock and can be tens of seconds into SSH collection. |
| Connection budget | **Fail** | `SQLALCHEMY_ENGINE_OPTIONS` sets no `pool_size` / `max_overflow`. Add `PG_POOL_MAX` from env and check it against the ApsaraDB instance's `max_connections`. |
| Weak secrets | **Pass — already stronger than asked** | `config.validate_startup()` already *refuses to start* when `SECRET_KEY` is the shipped default outside mock mode, and warns on `SESSION_COOKIE_SECURE=false`. |

---

## 2. Inventory

### Hostnames and URLs (all from env)

| Setting | What it names | Changes at cutover |
|---|---|---|
| `FRONTEND_URL` | the dashboard's public origin; login/SSO/logout redirect here | yes |
| `CORS_ORIGINS` | browser origins allowed to call the API with credentials | yes |
| `OIDC_DISCOVERY_URL` | DWS Hub discovery document | no — the Hub stays private, reached by its own domain |
| `OIDC_REDIRECT_URI` | **single** callback URL; must be on the Hub allowlist | yes — Infra and the Hub admin must register the new host **before** cutover |
| `API_BASE` (FE) | where the browser calls the API | yes |
| `BACKEND_ORIGIN` (FE) | where FE nginx proxies `/api` and `/auth` | yes — becomes the ALB internal listener's two zone addresses |
| `DATABASE_URL` | ApsaraDB host | no |
| `SMTP_HOST` / DirectMail region | alert transport | no |
| `PROBE_FE_HTTP_HOST`, `PROBE_HTTP_HOST_OVERRIDES` | the `Host` header the HTTP probe sends | yes — the Zone B frontends need their own entries |
| `PROBE_SSH_PORT_OVERRIDES` | per-instance sshd port | yes — the Zone B boxes may not use the production port |
| `RDSDIAG_DSNS` | managed instances this monitor may diagnose over SQL | no |

### Ports

| Role | Container | Host | Note |
|---|---|---|---|
| Backend API | 5000 | `BE_HOST_PORT` (placeholder 13011) | **one** container per backend server (PM used 13001) |
| Frontend | 80 | `FE_HOST_PORT` (placeholder 8083) | PM used 8082 |
| Postgres | 5432 | 5440 | dev only — production uses ApsaraDB |
| ALB internal listener | — | placeholder 13010 | frontends only (PM used 13000) |

The three port numbers and the three Docker `/24`s below are **placeholders**
until Infra assigns them in the port-and-subnet register. They are deliberately
not PM's, so a copy-paste cannot collide with PM on a shared server.

### The servers this app will run on

From the guideline's Environment reference. **One backend container per backend
server** — PM ran two on one box only because its second server did not exist
yet, and the 8 Dec revision says not to copy that.

| Node | Private IP | Zone | Runs |
|---|---|---|---|
| FE Zone A Test | 172.28.85.50 | A | frontend container |
| **BE Zone A Test** | **172.28.85.51** | **A** | one backend container |
| FE Zone B (ZoneB-ECS-App) | 172.28.96.50 | B | frontend container |
| BE Zone B (ZoneB-ECS-DB) | 172.28.96.51 | B | one backend container |
| ECS-App (production FE) | 172.28.80.50 | A | today's production frontend |
| ECS-DB (production BE) | 172.28.80.51 | A | today's production backend |
| ALB-Local | 172.28.92.68 (A), 172.28.103.207 (B) | — | :80 hostname rule → FEs; internal listener → BEs |

`172.28.85.51` is the **Zone A** test backend. Zone B's backend is
`172.28.96.51`. Worth stating because the two look alike, the brief this work
started from had `.85.51` as Zone B, and the runbook's own troubleshooting
table has "container exits with code 255 / bound to another server's IP".

### Shared services

| Service | Address | This app |
|---|---|---|
| ApsaraDB PostgreSQL, staging | `pgm-d9jx9o06qae8gf3h.pgsql…:5432` | test copy of the monitor's database |
| ApsaraDB PostgreSQL, production | `pgm-d9jn3khh0b3907w4.pgsql…:5432` | its own state, and `rdsdiag`'s evidence source |
| ApsaraDB Redis | `r-d9j39gx2fzd2e2nixs.redis…` | **not used** — see Finding 5 |
| Synology NAS | 172.30.1.94, share `APPs` | **not needed** — no uploads, no shared file store |
| DWS Hub | dwshub.kpndomain.com (private) | SSO, reached directly |
| API Gateway (local / public) | `env-dc96oqum1hkq8ai37nhg-ap-southeast-5[.vpc].alicloudapi.com` | no routes — see §3 |

### Jobs

One APScheduler interval job, `cloudmonitor_scan`, every `SCAN_INTERVAL_MINUTES`
(default 5). No host cron. Everything below runs inside that one job, so **one
lock covers all of it**:

- `agent1_scanner.run_scan` — CloudMonitor metric queries
- `healthcheck.run_health_checks` — TCP/HTTP probes
- `alerting.decide` → `agent2_alerter.send_alert` — the alert e-mail
- `scheduler._alert_scan_gap` — the "the monitor was absent" e-mail
- `diagnostics.collect_for_scan` → SSH (`cam-diag`) or `rdsdiag` over SQL
- `cloudspec.refresh_specs`, `containers.refresh`
- `state.prune_history`, `containers.prune_samples`

### File paths

One: `./secrets:/run/secrets:ro`, the diagnostics SSH private key. No uploads,
no user files, no spool. **This app does not need the Synology mount**, so D2
does not block it.

### Outside systems

| System | Direction | Path |
|---|---|---|
| Alibaba CloudMonitor (`DescribeMetricLast` / `DescribeMetricList`) | outbound | public API, via NAT |
| Alibaba ECS (`DescribeInstances`, `DescribeDisks`), RDS (`DescribeDBInstanceAttribute`) | outbound | public API, via NAT |
| Alibaba DirectMail (`SingleSendMail`) **or** SMTP | outbound | public API / mail host |
| DWS Hub OIDC (discovery, authorize, token, JWKS) | outbound + browser redirect | the Hub's private name, direct — never the gateway |
| Every monitored server | outbound | TCP/HTTP probes, and SSH (`cam-diag`, allow-listed command) for diagnostics and `docker stats` |
| ApsaraDB PostgreSQL | outbound | its own DB, plus any instance listed in `RDSDIAG_DSNS` |

For D7 (outgoing IP for partners): the Alibaba API calls and the alert mail
leave through the NAT gateway, so **a second egress IP appears once Zone B
runs**. Nothing external allow-lists this app today, but DirectMail sender
reputation and any firewall in front of `SMTP_HOST` should be checked.

---

## 3. API Gateway candidates

**None.** The full generated route list is [API-ROUTES.md](API-ROUTES.md); the
two gateway environments are recorded there too. Regenerate it after adding a
route:

```
MOCK_MODE=true PYTHONPATH=Backend python Backend/scripts/route_inventory.py --markdown
```

`--check` exits non-zero when a route exists that nobody has classified, so a
new endpoint cannot join the app without someone saying who calls it. That
matters more than the list itself: "no external callers" is a claim that has to
stay true, and a hand-maintained list stops being true the week after the next
route lands.

D11 still records the gateway as a placeholder, so nothing is to be configured.
Every integration this app has is **outbound** — CloudMonitor, DirectMail/SMTP,
SSH to the monitored hosts, ApsaraDB — and an outbound call is not a gateway
route.


## 4. Proposed Step 2 work

Every item sits behind an env setting whose default is today's behaviour, so the
current single-node production keeps running untouched until cutover.

| # | Change | Files | Setting (default = today) |
|---|---|---|---|
| 1 | Scan leadership: a Postgres advisory lock **plus a due check** (see Finding 11); the non-leader stands down and logs | `Backend/scheduler.py`, new `Backend/leader.py` | `SCAN_LEADER_LOCK=false` |
| 2 | ALB health paths `/health/live` and `/health/ready`, aliasing the existing handlers | `Backend/app.py` | none — pure addition |
| 3 | Graceful stop: SIGTERM → `/health/ready` 503 → stop scheduler → drain → exit | `Backend/app.py`, `Backend/wsgi.py` | `DRAIN_SECONDS=0` |
| 4 | `ProxyFix` with the hop count from env | `Backend/app.py` | `TRUST_PROXY_HOPS=0` |
| 5 | DB pool size from env | `Backend/app.py`, `Backend/config.py` | `PG_POOL_MAX` (default = today's SQLAlchemy default) |
| 6 | Migrations out of the container command, into a one-off release step | compose files, `deploy/` | — |
| 7 | Optional Redis: leader-lock backend and a short-TTL `/api/status` cache, degrading to today's behaviour when unset or down | new `Backend/cache.py`, `Backend/requirements.txt` | `REDIS_URL=""` |
| 8 | FE nginx: `upstream` over both BE addresses, `proxy_next_upstream`, HTTP/1.1 keepalive 10 s, `GET`/`HEAD` `/health` | `Frontend/default.conf.template`, `Frontend/40-config-js.sh` | `BACKEND_SERVERS` falls back to `BACKEND_ORIGIN` |
| 9 | Drop `container_name`; pin each compose network to a registered `/24` | all four compose files | `CAM_SUBNET` |
| 10 | Two-node HA compose pair, plus pre-flight and rolling-release scripts | new `docker-compose.ha.*.yml`, `deploy/zone-b-pilot/` | — |
| 11 | Register the Zone B FE/BE nodes in the monitored inventory, with their probe overrides | `Backend/config.py` seed + register page | — |
| 12 | In-image HA self-check (the equivalent of PM's 13 checks) | `Backend/scripts/ha_check.py` | — |

Items 1–5, 8 and 9 are the R-rule fixes. Item 11 is this app's own twist: going
HA adds four ECS nodes and an ALB that **this app is the one that has to watch**.

---

## 5. Findings for the HA lead

1. **"APScheduler one replica: active Zone A, standby Zone B" is the wrong
   answer for this app.** A standby that is not running does not scan, so a
   Zone A failure is a monitoring hole until a human notices and flips it — the
   exact failure already on record here (2026-11-25: Backend Production breached
   memory at 92.18% while the monitor hosted on it was hung, and only a peer
   monitor had the record). A Postgres advisory lock re-elects a leader every
   cycle, so Zone B picks up within one interval with nobody involved, and the
   app's existing `detect_scan_gap()` still e-mails about whatever hole remains.
   It is also the guideline's own listed standard fix for R5. Requesting that D4
   record "advisory lock" for this app rather than active/standby.

   **Re-raised after the 8 Dec revision**, which leaves the per-app table at
   "APScheduler one replica: active Zone A, standby Zone B" and D4 open. It is
   no longer a design argument: both schemes are built and were run on two
   containers. Per-cycle election took over in **under one interval with nobody
   involved**; the standby scheme cannot, by construction, because a process
   that is not running cannot notice that its peer stopped. Measurements are in
   §6. If D4 stays as written we will implement it and the first Zone A failure
   outside office hours will be unobserved until someone reads the empty chart.

2. **`/health/ready` depending on the shared database turns one ApsaraDB
   failover into a fleet-wide ALB outage.** Every node of every app checks the
   same instance, so they all return 503 at the same moment and the ALB has
   nothing left to send traffic to — a brief failover becomes a total outage,
   where without the check most requests would have survived on `pool_pre_ping`.
   Readiness should mean *this node is worse than its peers*. Proposal: the ALB
   readiness path returns 503 for node-local faults, and for a DB failure only
   once it has persisted beyond a grace window; the DB check keeps a short
   timeout so a slow instance does not read as a dead one.

3. ~~**The topology diagram and the guideline disagree about Zone B.**~~
   **Answered by the 8 Dec revision.** The Environment reference now states
   `172.28.96.0/20` for Zone B in one place, with every address listed, and the
   `172.31.96.x` figures are gone. Worth keeping on the record because
   `172.31.x` sits inside Docker's default bridge pool: a team that had already
   sized a subnet from the old diagram will not re-read it, and the failure is
   silent. One residual ask — the reference lists `172.31.64.0/20` among the
   reserved ranges, so the old diagram's Zone B overlapped a range the same
   document tells us to avoid. A note saying so would stop someone reconciling
   the two by assuming the reference is the typo.

4. **"Outside `172.16.0.0/12` and the office ranges" — half answered.** The
   8 Dec revision publishes the reserved list (`172.16.0.0/12`, `172.30.0.0/16`,
   `10.1.1.0/24`, `192.168.100.0/29`, `172.31.64.0/20`, `10.10.10.0/24`,
   `192.168.1.0/24`, `172.23.0.0/16`), which is what was missing — it is now
   checkable, and `deploy/ha/preflight.sh` checks it. What is still absent is an
   **assignment register**: every team is told to avoid the same eight ranges and
   left to pick its own `/24` from what remains, so the second collision this
   causes will be between two apps on one shared server, which no team can see
   from its own side. Our three `/24`s (`192.168.242–244.0/24`) are placeholders
   for exactly that reason. Request unchanged: Infra assigns, teams do not pick.

5. **Redis buys this app nothing today, and as a hard dependency it is a
   liability.** There is no server-side session (Flask signs the session into a
   cookie, so both nodes already serve the same user), no queue, no rate
   limiter. Postgres is already a hard dependency; Redis would be a second one
   whose own R6 rule says to treat it as a cache. Proposal: implement Redis
   support — env-gated, off by default — as (a) an alternative leader-lock
   backend and (b) a short-TTL cache in front of `/api/status`, which both nodes
   will otherwise rebuild from the same rows on every poll. That satisfies
   "Redis for all applications" without making an outage out of it.

6. **This app's HA change is also a change to what it monitors.** Two FE and two
   BE nodes means four ECS instances to register, each needing its own
   `PROBE_SSH_PORT_OVERRIDES` / `PROBE_HTTP_HOST_OVERRIDES` entry — an HTTP
   probe by IP hits nginx's default vhost and reads as a 404 outage otherwise —
   plus whatever the ALB server-group health is to be watched through. The
   per-app table scores this app "S, baseline only" and misses that its
   inventory *is* part of the deliverable. Asking Infra for the ALB health
   endpoint or API to poll, and the Zone B sshd ports.

7. **Two BE nodes means a second copy of the diagnostics SSH private key**, and
   a second source address to allow-list in `authorized_keys` and in the
   security groups of every monitored host. The R-rules cover inbound exposure
   only; this is outbound privilege spreading to a new server. Request: confirm
   the Zone B BE is in scope for the `cam-diag` allow-list, or the evidence in
   an alert comes back empty whenever Zone B holds the lock.

8. **Every `/api` call now crosses the shared ALB twice** (browser → ALB → FE →
   ALB internal → BE), while D8 ("one ALB or two") is still open and phase 1 is
   already running on ALB-Local. That makes one appliance the single point of
   failure for every app's internal traffic, and puts the measured 10–800 ms
   Zone B variance on the critical path twice. Request: the capacity and
   failure-domain analysis for ALB-Local before more apps onboard.

9. **R3's check is better than it looks, and this app failed it.** The backend
   serves no pages at all, so reading the code says it passes. Running the
   check says otherwise: `/` answered 302 to the frontend login, because the
   login guard caught the unmatched route — a backend that both fails the check
   and advertises the frontend URL to anyone who probes the port. Fixed. What
   this app still does not need is a `BACKEND_API_ONLY` flag: it would be a
   switch that can only ever be `true`.

10. **A migrations race is already latent in the current compose files.** The
    container command runs `flask db upgrade` on every start; today that is safe
    because there is one container. The moment there are two, they race on
    Alembic. Worth fixing even if HA slips.

11. **A mutual-exclusion lock is NOT "run once per interval", and the difference
    is invisible until you measure it.** The first two-container run of the
    advisory lock produced two scans and two alert emails per interval: the
    nodes' timers were three seconds apart, so each took the lock uncontended
    and scanned. A lock only stops two nodes scanning at the *same moment*.
    The leader now also asks whether a scan is *due* — still holding the lock,
    it re-reads the last run's timestamp and stands down if the cycle has
    already been covered. Any team told to "take a lock per job" for R5 will hit
    this; it is worth adding to the guideline's standard fix, because the
    failure produces duplicate alerts rather than an error.

12. **The drain has to hand the signal back to the server, from the main
    thread.** The first implementation restored the previous SIGTERM handler
    from the drain thread, where `signal.signal()` raises — the thread died,
    nothing re-raised SIGTERM, gunicorn was never told to stop, and docker
    SIGKILLed the container (exit 137) after its timeout. A "graceful stop" that
    is never exercised in testing is a rolling release that drops requests. PM's
    `ha-check.js` equivalent should assert the exit code, not just that the
    handler exists.

---

## 6. What was built (Step 2)

All 191 tests pass (`MOCK_MODE=true python -m pytest Backend/tests`), including the
24 new ones in `Backend/tests/test_ha.py`.

| Item | Where | Default |
|---|---|---|
| Scan leadership: advisory lock + due check | `Backend/leader.py`, `scheduler.scan_is_due()`, `scheduler._run_if_leader()` | `SCAN_LEADER_LOCK=false` |
| ALB health paths `/health/live`, `/health/ready` | `Backend/app.py` | always on (addition only) |
| Readiness grace window for a shared DB | `app._readiness()` | `READY_DB_GRACE_SECONDS=0` |
| Graceful stop on SIGTERM | `app._drain_and_exit()` | `DRAIN_SECONDS=0` |
| `ProxyFix` from env | `Backend/app.py` | `TRUST_PROXY_HOPS=0` |
| DB pool size from env | `Backend/app.py` | `PG_POOL_MAX=0` |
| Optional Redis (lock backend + `/api/status` cache) | `Backend/cache.py` | `REDIS_URL=""` |
| Migrations under an advisory lock, as a release step | `Backend/scripts/db_upgrade.py`, `deploy/app-entrypoint.sh` | `RUN_MIGRATIONS=true` |
| Backend is API-only in fact, not just in intent | `app._require_login()` | always on |
| FE nginx: upstream over both BE addresses, retry, HTTP/1.1 keepalive, `/health` | `Frontend/default.conf.template`, `proxy-common.inc`, `40-config-js.sh` | `BACKEND_SERVERS` falls back to `BACKEND_ORIGIN` |
| No `container_name`; pinned Docker subnets | all compose files | `CAM_SUBNET=192.168.242.0/24` |
| Two-node HA compose pair | `docker-compose.ha.backend.yml`, `docker-compose.ha.frontend.yml` | — |
| In-image HA self-check | `Backend/scripts/ha_check.py` | — |

### Measured, not assumed

Two backend containers against one database, a one-minute interval:

- **One scan per interval across the fleet.** Node 1 scanned at 07:48:39 and
  07:49:38; node 2 stood down at 07:47:40, 07:48:40, 07:49:40 and 07:50:40.
  Before the due check was added, both scanned every cycle.
- **Takeover inside one interval, unattended.** Node 1 was stopped at 07:52:36;
  node 2 — which had done nothing but stand down — scanned at 07:53:12.
- **Graceful stop.** `docker stop` → `SIGTERM: readiness now reports 503` →
  5 s drain → gunicorn's own shutdown → **exit 0** (it was 137 before the
  main-thread fix).
- **Docker subnet.** The container reports `192.168.242.3`, outside
  `172.16.0.0/12`.
- **nginx.** `nginx -t` passes with the two-address upstream; the single-origin
  fallback is unchanged.

### Not done, and why

- **Step 3 onward.** The two-node test above was local; the staging run, the
  Zone B pilot, ALB onboarding and cutover are gated on this page's review and
  on the platform items in §5.
- **Nothing is switched on.** Every new setting ships at today's value.
  Production behaviour is unchanged by this release.
- **The Docker `/24` is a placeholder.** `192.168.242.0/24` (BE),
  `192.168.243.0/24` (FE), `192.168.244.0/24` (DB) are clear of every range the
  8 Dec reference lists, and `deploy/ha/preflight.sh` checks that on the server.
  What no team can check from its own side is a collision with **another app**
  on a shared host, because there is no assignment register — Finding 4. The
  host ports (13011 BE, 8083 FE, 13010 internal listener) are placeholders for
  the same reason, and deliberately not PM's.
- **Redis is implemented but unused.** No `REDIS_URL` is set anywhere, and the
  app is tested to behave identically without it.

---

## 7. Re-check against the 8 Dec revision

The revision replaced the two worked recipes with an 11-phase runbook, added the
Environment reference (addresses, reserved ranges, shared services) and an
11-test acceptance list. Nothing in it invalidates §6; it does make several of
our choices checkable, and it corrected two of our assumptions.

### What changed here

| Change | Why the revision prompted it |
|---|---|
| **One** backend container per backend server (`docker-compose.ha.backend.yml` no longer scales to 2) | The revision says PM ran two on one box only because its second server did not exist, and not to copy it. Two containers on one host share its failure. |
| `CAM_BIND_IP` on every published port, checked by `ha_check.py` | "Container exits with code 255 / bound to another server's IP (a copied setting)" is in the runbook's troubleshooting table. On a shared server, `0.0.0.0` also publishes this app on every other app's address. |
| `stop_grace_period` (30 s) on all four compose files, checked against `DRAIN_SECONDS` | Docker's default is 10 s and it is the timeout that actually ends the process — a 10 s drain inside a 10 s grace is SIGKILLed as it finishes. |
| `TRUST_PROXY_HOPS` default 2 on the HA backend | The revision's path is WAF → ALB → FE nginx → BE, so the backend is two trusted hops from the client. |
| `max_fails=2 fail_timeout=10s` in the generated upstream | The numbers the runbook's own phase-6 step proved. |
| Docker subnets pinned on *all* compose files, placeholders marked as such | The reserved-range list is now published, so a collision is a checkable failure rather than folklore. |
| `deploy/ha/preflight.sh` | Phase 2 step 5 is "check before you start"; the runbook describes it in prose. This is that, as something that exits non-zero. |
| `deploy/ha/dc.sh`, `deploy/ha/release.sh` | Settings live in `/opt/<app>-pilot/` outside the checkout, and a release is "detach to a ref, build, migrate once, recreate". Both are easy to do slightly wrong by hand on the wrong server. |
| `Backend/scripts/route_inventory.py`, `Docs/API-ROUTES.md` | The revision asks each team for a route list with gateway candidates marked. |
| Readiness now reports `files` and `diag_key` | So "no shared file store" is an **answer** to T7 rather than a test nobody ran. |

### Corrections to our own notes

- **`172.28.85.51` is BE Zone A Test, not Zone B.** Zone B's backend is
  `172.28.96.51`; the runbook's T1 uses both. Getting it backwards puts
  `CAM_BIND_IP`, the security-group source and the ALB server-group membership
  on the wrong node, and the symptom is the "exits with 255" line above.
- Our port and subnet numbers are **placeholders, deliberately not PM's**
  (13011/8083/13010, `192.168.242–244.0/24`), so a copy-paste cannot collide
  with PM on a shared server. They are not valid until Infra assigns them.

### The runbook's 11 tests, against what exists

| Test | Covered by | Still a node test |
|---|---|---|
| T1 app checks across zones | `Backend/scripts/ha_check.py` on each node; the **secret-key fingerprint** it prints is the cross-node part (both must match) | the save-here/read-there half: `POST /api/instances` on one BE, `GET` on the other |
| T2 one frontend down | ALB health on FE `/health` | yes — ALB behaviour, not ours |
| T3 one backend down | generated upstream: `max_fails=2`, `proxy_next_upstream` (GET retried, POST not re-sent), `/health/ready` | yes |
| T4 every backend down | FE answers 502 and recovers; nothing to configure | yes |
| T5 Zone B outage | **leadership is per cycle**: the surviving node scans within one interval, unattended. Measured, §6 | yes, end to end |
| T6 DB connections dropped | `READY_DB_GRACE_SECONDS` + `pool_pre_ping`; `test_ha.py` covers both sides of the window | yes |
| T7 files across zones | **not applicable** — no uploads, no shared file store. `/health/ready` says so (`files: "none (no shared file store)"`) | no |
| T8 jobs run once | `leader.scan_leadership()` **and** `scheduler.scan_is_due()`. This is the test that failed first time: the lock alone gave two scans and two alert emails per interval | yes — and it is the one to run twice |
| T9 users stay signed in | session is signed into the cookie, so no shared store is needed; `SECRET_KEY` must match, which the fingerprint check proves | yes |
| T10 backends closed to users | `CAM_BIND_IP` keeps the port on the private address; `/` answers 404, so a probe that reaches it learns nothing | yes — security groups |
| T11 production untouched | `preflight.sh` fails on foreign containers, host cron and host nginx; `dc.sh` pins a separate project name | yes |

T7 is the only one that is simply not applicable, and it is answered rather than
skipped. T8 and T5 are the two worth running twice.

### Verified after these changes (8 Dec)

- **191 tests pass** — `MOCK_MODE=true python -m pytest Backend/tests`, including
  the 24 in `Backend/tests/test_ha.py`.
- **`ha_check.py` in the container: 18 passed, 2 warnings, 0 failed.** The two
  warnings are correct on a dev box and must not be there in the pilot — no
  `sslmode` in `DATABASE_URL`, and `/run/secrets` not mounted (on-breach
  evidence would come back empty whenever this node holds the lock).
- **nginx renders and validates in both modes.** HA: the two internal-listener
  addresses with `max_fails=2 fail_timeout=10s`, `keepalive 16 / 10s`, and
  `set_real_ip_from` for both vSwitches. Single-backend fallback: unchanged.
  `nginx -t` passes on each.
- **`route_inventory.py --check`: 21 routes, all classified, 0 gateway
  candidates.**

### Finding 13, found while verifying this revision

**A shell script with Windows line endings does not run in a Linux image, and
the error names a file that is plainly there.** `40-config-js.sh` picked up CRLF
while being edited on Windows during this work; the kernel then reads the
shebang as `/bin/sh\r`, which does not exist, and the container answers
`sh: /docker-entrypoint.d/40-config-js.sh: not found` for a file `ls` shows. The
damage is not the script: without it there is no `upstream.conf`, so nginx
refuses to start on `proxy_pass http://cam_backend` and the **frontend does not
come up at all**.

What makes it worth passing on is where it hides. `core.autocrlf=true` converts
it back to LF on commit, so **the repository stays correct while the image is
broken** — the file reads correctly in a diff, in a review and on the server,
and only a `docker build` from that working tree produces the dead container.
Caught here only because the acceptance work renders the config and runs
`nginx -t`; reading the file could not have found it, and the runbook's
troubleshooting table has no line for it.

Two things follow for the guideline. A `.gitattributes` pinning `eol=lf` belongs
in the template every team starts from, so a checkout is deterministic whatever
a given laptop's `core.autocrlf` is. And it is an argument for the phase-6
render check being a *command* rather than a reading: the file was correct,
committed and reviewed, and still could not execute.
