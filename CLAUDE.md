# CLAUDE.md - project guide for Claude Code

## What this is
Cloud Agent Monitoring: a Flask app that watches Alibaba Cloud ECS instances.
Every few minutes it (1) pulls CPU/memory/disk metrics from Alibaba CloudMonitor,
(2) runs TCP/HTTP service health probes, and (3) emails an alert via Alibaba
DirectMail when a metric threshold is breached or a service is down. A web
dashboard shows everything grouped by environment. Access is gated by SSO
(Downstream Hub); the monitored inventory and all history live in PostgreSQL.

## Layout
- `Backend/` - all Python. Flat modules (run with `Backend/` on `sys.path`).
- `Frontend/` - **standalone static frontend** (plain HTML/JS under nginx, NOT
  served by Flask). `public/` has `index.html` (Overview: state hero, triage queue + runbook,
  fleet map, fleet cards), `instance.html?id=` (one instance: history chart,
  containers, runbook, live evidence), `activity.html` (scan log + last alert),
  `instances.html` (inventory), `login.html`, plus the shared `app.css` (theme
  tokens, dark + light) and `app.js` (API client, top bar, `analyse()`), and
  `config.js.template` (runtime `API_BASE`); plus `nginx.conf`,
  `Dockerfile`, `40-config-js.sh`. It calls the backend API cross-origin with
  `credentials:'include'`; the backend is API-only.
- `Docs/` - docs (incl. `SSO-TARGET-APP-INTEGRATION.md`). `Assets/` - images.
- `deploy/` - systemd unit + per-server env templates (`env.app.example`,
  `env.db.example`, `env.fe.example`). Compose (repo root): `docker-compose.yml`
  = single-box (fe+app+db); `docker-compose.db.yml` = Postgres on the DB server;
  `docker-compose.app.yml` = backend API on the BE server (remote DB);
  `docker-compose.fe.yml` = static frontend on the FE server. The prod/staging
  topology is 3 servers (FE/BE/DB): frontend→FE, backend API→BE, Postgres→DB.
  FE/BE/DB are *also* what it monitors. See README "Production topology".
- `.env` lives at the **repo root**; `Backend/config.py` loads it via
  `load_dotenv(BASE_DIR.parent / ".env")`.

## Architecture (two "agents" + scheduler + DB + auth + UI)
- `Backend/app.py` - `create_app()` factory: **API-only** (no templates/pages).
  Registers blueprints (`main`, `instances`, `auth`), inits SQLAlchemy +
  Flask-Migrate, Flask-Login, CSRF, **Flask-CORS** (credentialed, pinned to
  `CORS_ORIGINS`), a `before_request` login guard (lets `OPTIONS` preflights
  through), and `validate_startup()` fail-fast. `_bootstrap(app)` starts the
  scheduler.
- `Backend/agents/agent1_scanner.py` - Agent 1: CloudMonitor `DescribeMetricLast`;
  reads the enabled instance inventory from the DB at scan time. Mock mode synthesises.
- `Backend/healthcheck.py` - service probes (`tcp`/`http`); also builds checks
  from the DB inventory per cycle.
- `Backend/agents/agent2_alerter.py` - Agent 2: builds + sends the HTML alert via
  DirectMail `SingleSendMail`.
- `Backend/scheduler.py` - APScheduler runs one cycle every `SCAN_INTERVAL_MINUTES`;
  the background job runs inside an `app.app_context()`. Auto-alerts on breach/outage.
- `Backend/cloud_client.py` - signed Alibaba RPC client (product-agnostic).
- `Backend/db.py` - shared SQLAlchemy instance. `Backend/models.py` - User,
  InstanceGroup, Instance, ScanRun, MetricResult, ServiceResult, Alert (+
  `enabled_instance_dicts()`).
- `Backend/state.py` - **DB-backed** persistence: `set_last_scan`/`set_last_alert`
  write rows; `snapshot()` reconstructs the legacy dict shapes for `/api/status`.
  `set_last_scan` also snapshots `containers.problems()` onto the run, so docker's
  verdict has the per-scan history `alerting.decide()` needs.
- `Backend/instances_api.py` - instance CRUD API + `/api/instances/meta` (roles+groups).
- `Backend/auth/sso.py` - DWS Hub SSO via **OIDC (Authlib, Auth Code + PKCE,
  public client)**: `/auth/oidc/login` + `/auth/oidc/callback`; plus
  `/auth/dev-login`, `/auth/info` (public), `/auth/login`+`/auth/logout` (redirect
  to `FRONTEND_URL`). `init_oauth(app)` registers the client.
- `Backend/auth/local.py` - **username + password sign-in** beside the Hub
  (`LOCAL_LOGIN_ENABLED`, off by default): `POST /auth/password-login` (JSON
  only - that, not a token, is its CSRF guard, since the token needs the session
  this route creates). scrypt hashes on `users.password_hash`; local accounts are
  `local:<username>` so they never meet a Hub subject. Lockout is counted on the
  row (`failed_logins`/`locked_until`) so both HA nodes share it. Accounts are
  made on the server only: `flask local-user set-password|list|disable|unlock`.
- `Backend/cloudspec.py` - provider-reported **specs** (vCPU/RAM/disk/type/status)
  via ECS `DescribeInstances`+`DescribeDisks` and RDS `DescribeDBInstanceAttribute`;
  cached on the Instance row, refreshed every `SPECS_REFRESH_HOURS`. Gives each
  percentage a denominator - "95% memory" reads differently on 4 GB than 64 GB.
- `Backend/containers.py` - **docker workloads and their resource usage**, over
  the same least-privilege SSH path as diagnostics (`cam-diag containers`, one
  extra allow-listed focus running `docker ps` + `docker stats`). Answers both
  "does docker call it healthy?" and "which service is eating the host?" -
  `healthcheck.py` only sees reachability, and a host percentage is not actionable
  on a box running twenty containers. `top_consumers()` ranks them for the alert
  email; `for_alert()` reads the previous cycle's rows so naming the culprit costs
  no extra SSH in the alert path. Needs the `DIAG_SSH_*` identity; collects
  nothing (and says so) without it.
- `Backend/rdsdiag.py` - the same question for a **managed database**, which has
  no shell. Collects active queries, connections by client, longest transactions
  and (where the extension exists) `pg_stat_statements` over SQL, scoped to the
  breaching metric. Only for the instance the monitor itself connects to - for any
  other managed instance it says so rather than returning silence.
  `diagnostics.collect_for_scan()` routes RDS instances here instead of SSH.
  Finds its own database from `DATABASE_URL`; `RDSDIAG_DSNS` (JSON, by instance
  id) lets one monitor reach a managed instance it does not own - production
  alerts for the whole estate, so it needs evidence from ApsaraDB Staging too.
- `Backend/containers_api.py` - `/api/containers/usage`: per-container memory and
  CPU over a window, from the `container_samples` rows `containers.refresh()`
  writes each cycle, plus a `mem_limit` suggestion (peak x `HEADROOM`, rounded).
  Sizing a cap from the single reading in `Instance.containers_json` is a coin
  flip both ways: too high protects nothing, too low turns a healthy service into
  an OOM-kill loop. Reports p95/p99 beside the peak so a one-off excursion is
  visible as one (`peak_is_an_outlier`), and `enough_samples` so a number standing
  on four readings does not look like a fortnight's evidence.
- `Backend/history_api.py` - `/api/metrics/history`: the metric series behind the
  dashboard charts, read from `metric_results` (kept `HISTORY_RETENTION_DAYS`).
  A card answers "is it bad now"; this answers "was it bad, when, for how long".
  Buckets keep the **worst** value, never the mean - a one-cycle spike to 81.55%
  averaged over an hour reads as ~8% and vanishes, which is the exact event the
  charts exist to find. `>` rules keep the max, `<` rules the min, matching
  `_pick_point()`. Empty buckets are emitted as `null` on a continuous axis, so a
  reporting gap is a hole rather than a line drawn flat across it.
- `Backend/guidance.py` - **root cause + remediation steps**, one copy shared by
  the alert email and the dashboard (served via `/api/status`). Written twice they
  drift, and the copy you read at 2am is the stale one. `variants` give a sharper
  cause where the evidence distinguishes one: a *refused* connection means the
  host was reached and nothing is listening (wrong port), a *timeout* means the
  packets went nowhere (instance down, or a security group dropping them).
- `Backend/config.py` - env settings + `METRIC_TEMPLATES`, `SERVICE_CHECKS_BY_ROLE`,
  `INSTANCE_GROUPS` (seed only), `build_metrics()`/`build_service_checks()`.
- `Backend/seed.py` - `flask seed`: groups + dev-user always, instances **only
  when the inventory is empty**. The compose `command` runs it on every start,
  and topping up by id used to resurrect deleted instances on each restart.
  `--force` restores the stock inventory deliberately.
- `Backend/wsgi.py` - gunicorn entry (`--workers 1`; inserts Backend/ on path).
- `Backend/leader.py` - **which node runs the scan this cycle** (R5). Advisory
  lock on Postgres (default) or Redis; `last_outcome()` distinguishes "held"
  from "could not be evaluated", which both yield True.
- `Backend/cache.py` - optional Redis, cache only, fails soft everywhere.
- `Backend/scripts/db_upgrade.py` - `flask db upgrade` under a BLOCKING advisory
  lock, so two containers starting together cannot race Alembic.
- `Backend/scripts/ha_check.py` - the HA self-check, run inside the app image.
- `Backend/scripts/route_inventory.py` - every route with its caller and its API
  Gateway candidacy, GENERATED (`--check` fails on a route nobody classified,
  `--markdown` regenerates `Docs/API-ROUTES.md`). A hand-written route list is
  wrong the week after the next route lands, and "no external callers" is
  exactly the claim an audit leans on.
- `deploy/app-entrypoint.sh` - the image's entrypoint: migrations, seed, then
  gunicorn, all as env switches (`RUN_MIGRATIONS`, `RUN_SEED`, `GUNICORN_*`).
- `deploy/ha/preflight.sh` - read-only, run as root on a server BEFORE deploying:
  right host, settings filled in, port free, Docker subnet clear of the reserved
  ranges, routes not captured by a bridge, DB/Redis/Internet reachable.
  `deploy/ha/dc.sh` wraps `docker compose` with the project name and the settings
  folder; `deploy/ha/release.sh` detaches to a ref, builds, migrates once, recreates.

## HTTP API
**API-only backend** (UI is the separate static frontend). GET `/api/status` |
POST `/api/scan` (`?auto_alert=true`) | POST `/api/send` | GET `/api/csrf` |
GET `/api/health` (liveness, public) | GET `/api/ready` (readiness: DB + scan
freshness, public) | GET `/health/live` + `/health/ready` (the same two on the
paths the ALB is configured against, public) | GET `/api/containers/usage` (`?instance_id=&days=`) |
GET `/api/metrics/history` (`?instance_id=&hours=` or
`&from=&to=&points=`; points carry `s` = scans in that bucket, plus a top-level
`gaps` list of windows where no scan ran) | GET/POST `/api/instances`, GET `/api/instances/meta`,
PATCH/DELETE `/api/instances/<id>` | GET `/auth/oidc/login` +
`/auth/oidc/callback` (OIDC), GET `/auth/info` (public), `/auth/dev-login`,
POST `/auth/password-login` (public; `LOCAL_LOGIN_ENABLED`),
`/auth/login` (→ FE login), `/auth/logout`.
All routes require login except `/api/health`, `/api/ready`, and `/auth/*`.
`/api/*` returns 401 JSON when anonymous. Login/SSO redirect to `FRONTEND_URL`.
`/api/status` also carries `instances: {id: {spec, containers, ...}}` - current
state per instance, kept out of the scan document so specs and container lists
are not duplicated onto every metric row and every history entry.

## Run / dev
- Easiest: `docker compose up --build` = fe (**:8080**) + app API (**:5000**) +
  db (**:5440**). Open **http://localhost:8080**.
- Backend on host instead: `docker compose up -d db`, then with `Backend/`
  importable (`$env:PYTHONPATH="Backend"; $env:FLASK_APP="app"`):
  `python -m flask db upgrade` then `python -m flask seed`, then
  `python Backend/app.py` (API on :5000); `docker compose up -d --build fe` for UI.
- Frontend→backend is cross-origin: backend needs `CORS_ORIGINS`/`FRONTEND_URL`
  set to the FE origin; the FE's `API_BASE` (config.js) points at the backend.
- `MOCK_MODE=true` -> synthetic metrics, no Alibaba calls, no email. Also flips
  `DEV_LOGIN_ENABLED` on by default, so `/auth/dev-login` works without the Hub.
- Live needs `.env` with `ALIBABA_ACCESS_KEY_ID/SECRET`, regions, DirectMail
  sender, `DATABASE_URL`, `SECRET_KEY`, and the DWS Hub OIDC settings
  (`OIDC_DISCOVERY_URL`, `OIDC_CLIENT_ID`, `OIDC_REDIRECT_URI`).
- Tests: `MOCK_MODE=true python -m pytest Backend/tests` (needs Postgres up).
  Fixtures: `client` (authed via dev-login), `anon_client`.

## Inventory model (now in PostgreSQL)
- Instances/groups live in the DB; edit them via the **register page**
  (frontend `instances.html`) or the CRUD API. The agents read enabled instances
  each scan, so changes apply on the next cycle.
- `config.INSTANCE_GROUPS` is **seed data only** (`flask seed`), not the live source.
  It seeds an EMPTY inventory only: once any instance exists the register page
  owns the list, and a missing id there is a deletion, not a gap to fill.
- `METRIC_TEMPLATES` (ECS: CPU no-agent; Memory/Disk need the CloudMonitor agent)
  and `SERVICE_CHECKS_BY_ROLE` (default TCP/HTTP checks per role) remain code; the
  `build_metrics`/`build_service_checks` helpers expand instance dicts into the
  flat lists the agents consume. `host=""` skips service probes for that box.
- **Not every instance is ECS.** `METRIC_TEMPLATES_RDS` (namespace
  `acs_rds_dashboard`; `CpuUsage`/`MemoryUsage`/`DiskUsage`, no agent) covers
  ApsaraDB. `config.metric_templates_for(inst)` routes by `role` first, then by
  id prefix (`pgm-`/`rm-`) so an RDS instance registered under a generic role
  still reports. Scanning RDS as ECS is a **silent** failure — CloudMonitor
  returns an empty datapoint list, not an error, so the value shows `-` forever
  and no threshold is ever evaluated.

## Conventions / gotchas
- **A managed instance cannot be diagnosed over SSH.** ApsaraDB has no shell, so
  `diagnostics` routes anything matching `METRIC_TEMPLATES_RDS` to `rdsdiag` and
  collects over SQL instead. Before this, an RDS CPU breach alerted with generic
  guidance only - the evidence collector failed silently against an endpoint that
  can never answer.
- **The dashboard leads with a triage band**, not with cards. `attentionItems()`
  in `app.js` flattens everything wrong into one ranked list - provider status
  first (a stopped instance explains its own dead metrics), then breaches with the
  heaviest container named, then down probes, then unhealthy containers - each
  with a one-line next step. Instances with problems sort to the front of their
  group. The band is hidden entirely when nothing is wrong, so its presence is the
  signal.
- **A metric with no value is NOT a healthy metric.** `_breached(None, ...)` is
  `False`, so a blank value is never compared against its threshold. This once hid
  a real incident: Backend Staging ran at 95% memory for an hour with no alert,
  because `DescribeMetricLast` kept returning an empty datapoint list. Defences:
  `agent1_scanner._query_metric_recent()` re-asks over an explicit window
  (`METRIC_LOOKBACK_MINUTES`) when the "last" call is empty, and
  `state.recent_problem_key_sets()` emits a `<key>:nodata` problem key for a
  metric that *stops* reporting (`ALERT_ON_NO_DATA`, on by default; only for
  metrics that had a value in the previous run, so agent-less hosts stay quiet).
  `agent2_alerter._stopped_section()` names them in the email.
- **Probe settings are per ROLE, which one monitor watching two environments
  breaks.** The production monitor's `frontend` role uses sshd 1818 and the
  production vhost; a staging frontend in the same inventory needs 22 and the
  staging vhost. `PROBE_SSH_PORT_OVERRIDES` / `PROBE_HTTP_HOST_OVERRIDES`
  (`instance-id:value,...`) let one instance deviate, via
  `config.ssh_port_for_instance()` / `http_host_for_instance()`; diagnostics
  follows through `diag_ssh_port_for_instance()`. Env maps rather than columns:
  no migration, no UI, and they sit beside the `PROBE_*` settings they override.
- **An HTTP probe by IP hits nginx's *default* vhost.** A shared nginx routes on
  `server_name`; `Host: <ip>` matches none, so it answers from the default server -
  typically a 404 the probe reports as an outage while the site is healthy (this
  produced a recurring false "Frontend Staging HTTP DOWN / unexpected status 404").
  `config.probe_http_host()` supplies the real hostname (from `FRONTEND_URL`, or
  `PROBE_FE_HTTP_HOST`) as a `Host` header, so the probe tests the vhost we serve
  over the same IP. 404 is still down - the fix targets the right vhost rather than
  widening what counts as healthy.
- **Some metrics return one series per device.** `diskusage_utilization` reports
  every filesystem, so `_pick_point()` takes the *worst* value at the newest
  timestamp (max for `>` rules, min for `<`). Taking whichever sorted last could
  hide a root filesystem at 99% behind a 3% partition.
- **Never hold a DB transaction across slow I/O.** `containers.refresh()` and the
  alert path both do tens of seconds of SSH; a read transaction left open across
  that pins its snapshot and stops VACUUM reclaiming the rows `prune_history()`
  deletes every cycle, so `metric_results`/`service_results` bloat steadily. Both
  now `db.session.rollback()` before the I/O and re-read for the write phase.
  Visible as `idle in transaction` in `rdsdiag`'s ACTIVE QUERIES output - which is
  how this was found.
- **A card's metric and its container usage are NOT simultaneous.** The metric
  comes from CloudMonitor (an average over the agent's window); container usage
  from a `docker stats` sample taken later in the same cycle over SSH. A spike
  short enough to live in one and not the other produces "CPU 81% but every
  container reads 0%", which looks like a bug. The card now stamps the container
  panel with `containers_updated_at` (`sampledAt()` in `app.js`). Note also
  that a container in a **restart loop** burns host CPU that no container can be
  charged for - the work happens in the daemon, and the container is rarely
  running when `docker stats` samples it. For the same reason a container is only
  named as the cause when it reads at least `NEGLIGIBLE_PCT` (5%, in both
  `containers.py` and `app.js`): a ranking of containers that all read 0.0% still
  has a first row, and it used to be shown as "the heaviest" - on a breach whose
  load was an image build, which no container is charged for either.
- **A deleted instance must stay deleted across restarts.** `flask seed` runs from
  the compose `command` on every container start; while it topped up by id, DB
  Staging and DB Production reappeared after each restart long after being retired
  to ApsaraDB - two timed-out probes and a failed diagnostics SSH every cycle, and
  deleting them again achieved nothing. Seeding is now a bootstrap: instances are
  created only when the table is empty (`seed_data(force=True)` for the old
  behaviour). Groups and the dev user stay idempotent - a missing group breaks the
  register page's form.
- **The cached spec is a denominator, so a stale one misleads.** `cloudspec._stale()`
  is a 6-hour clock and hardware does not change on a schedule: after Backend
  Production was resized 8 GB -> 16 GB the card kept printing "8 GB RAM" while every
  memory percentage beside it was read against the wrong total. `_contradicted()`
  now compares the cached `memory_mb` against `containers.host_mem_bytes()` - docker's
  own view of the machine, free of an API call - and forces a re-describe when they
  disagree by more than 25%. That only helps where this monitor ALSO collects
  containers from the host: a peer monitor watching another environment has no
  docker view of it, and Backend Production kept reading "8 GB RAM" on the staging
  dashboard for hours after the resize for exactly that reason. So the scheduler
  additionally forces a refresh on the FIRST scan of each process - a restart is
  when a human has changed something.
- **The monitor cannot observe its own outage.** When the host it runs on hangs,
  the scheduler stops with it: no scan rows, so the history shows a hole that
  reads as "nothing happened". On 2026-11-25 Backend Production breached memory at
  92.18% while the monitor hosted on it was hung, and only the peer monitor on
  another host had the record. Two defences: `scheduler.detect_scan_gap()` compares
  the previous `ScanRun.created_at` (read BEFORE this scan is written) against now
  and, past `SCAN_GAP_INTERVALS` cycles, reports a gap - emailed via
  `_alert_scan_gap()` on its own, NOT through `alerting.decide()`, because "there
  were no observations" is not a problem key and must be said even when nothing is
  currently wrong. And `/api/metrics/history` carries `s` (scans per bucket) plus a
  `gaps` list, so the chart can distinguish **no scan ran** (hatched; the monitor
  was absent, nothing describes that window for ANY instance) from **the metric
  stopped reporting** (solid amber; one agent went quiet while the monitor
  watched). Conflating them hides the worse one.
- **A shell script with CRLF does not run in a Linux image, and the error names
  a file that is plainly there.** The kernel reads the shebang as `/bin/sh\r`,
  which does not exist, so the container answers
  `sh: /docker-entrypoint.d/40-config-js.sh: not found` for a file `ls` shows.
  Editing the file on Windows is enough to do it. The trap is that
  `core.autocrlf=true` normalises it back to LF on commit, so **git stays
  correct while the image is broken**: `docker build` copies the WORKING TREE,
  and a diff of the committed file shows nothing wrong. The consequence is not a
  broken script but a dead frontend - without the hook there is no
  `upstream.conf`, and nginx refuses to start on `default.conf`'s
  `proxy_pass http://cam_backend`. `.gitattributes` now pins `eol=lf` for
  `*.sh`, `*.inc`, `*.template`, Dockerfiles, yml and py, so the checkout is LF
  whatever a given clone's `core.autocrlf` says. Verify a change to the
  entrypoint by RENDERING it, never by reading it:
  `docker run --rm -e BACKEND_SERVERS=a:1,b:1 --entrypoint sh <fe-image> -c
  '/docker-entrypoint.d/40-config-js.sh && nginx -t'`.
- **`app.css`/`app.js` are cache-busted by a manual `?v=` string** in every page.
  Change either file and bump it in all of `Frontend/public/*.html`, or browsers
  serve the old copy after a deploy - a CSS change that adds a rule then fails
  silently (an unmatched `fill: url(#...)` falls back to black, which is how this
  was noticed).
- **docker's verdict on a container is an alert condition, not just a dashboard
  one.** `pct-api` answered nothing on Backend Production for 2h20m: the process
  was alive and pinned at a core with its event loop blocked, so the published
  port stayed bound and a port probe could not see it. docker knew - 578 failed
  healthchecks - and the triage band showed it, but container health was not a
  problem key, so `alerting.decide()` saw nothing and sent **"All systems
  healthy"** over the top of a dead API. `containers.problems()` now emits a
  `ctr:<instance>:<name>` key for the states that mean BROKEN
  (`CONTAINER_ALERT_STATES`, default `unhealthy,restarting`), recorded per run in
  `ScanRun.container_problems` so it confirms and recovers through the same
  hysteresis as everything else. `stopped` and `created` stay dashboard-only on
  purpose: a finished migration job SHOULD be stopped, and alerting on it trains
  people to ignore the mail. Keyed on the container rather than its state, so an
  `unhealthy`→`restarting` flip is one ongoing problem. One cycle behind by
  construction - `containers.refresh()` runs after the scan is persisted, the same
  lag `for_alert()` already has.
- **A container memory limit must be sized from a distribution, not a reading.**
  `Instance.containers_json` holds only the latest sample, so `container_samples`
  records one row per container per scan (~35k/day at 122 containers and a
  5-minute interval, ~2.1M at the 60-day `CONTAINER_HISTORY_DAYS`, pruned on the
  same cadence by `containers.prune_samples`). Kept longer than
  `HISTORY_RETENTION_DAYS` (30) deliberately: a limit is set once and lived with,
  so the window should contain the rare events that decide it - a month-end close,
  a quarterly run - and a fortnight of quiet weeks sizes a service for its quiet
  weeks. A cap below the real working set converts a healthy
  service into an OOM-kill loop, so the peak is the figure a limit must clear and
  p99 says whether that peak is representative. `mem_bytes` is NULL for a stopped
  container - no usage is not zero usage, and averaging it as 0 would undersize
  the cap. Note that a container limit alone does not bound a **Node** process:
  V8 sizes its heap from HOST memory unless `NODE_OPTIONS=--max-old-space-size`
  is set below the cap, so it grows past the limit and is OOM-killed instead of
  collecting.
- **A mutual-exclusion lock is not "runs once per interval".** Going two-node
  (`SCAN_LEADER_LOCK=true`) needs BOTH gates in `scheduler._run_if_leader()`:
  `leader.scan_leadership()` makes the decision atomic, and
  `scheduler.scan_is_due()` is what makes it one scan per INTERVAL rather than
  one per node per interval. With the lock alone, two containers whose timers
  were three seconds apart each took it uncontended and the pair sent two alert
  emails per cycle — measured, not theorised. `scan_is_due()` re-reads
  `state.last_scan_at()` *while holding the lock* and stands down if the cycle
  is already covered (`SCAN_DUE_FRACTION`, 0.75 of an interval). Leadership is
  per cycle and never pinned to a zone: a standby that is not scanning cannot
  observe the outage that killed the active node, which is the one failure a
  monitor must survive. `/api/scan` is deliberately NOT gated — a person
  pressing Scan is asking THIS node to scan now.
- **The readiness probe must not be a fleet-wide kill switch.** Every node of
  every app probes the same ApsaraDB instance, so a readiness check that 503s
  the instant the DB blinks takes every node out of the load balancer at the
  same moment and leaves it nowhere to send traffic — worse than no check,
  since `pool_pre_ping` recovers the dropped sessions anyway.
  `READY_DB_GRACE_SECONDS` keeps the node in service through a brief failover
  while still reporting `db: error` and `db_within_grace`, so it is never
  mistaken for a healthy database.
- **The SIGTERM drain hands the signal back from the MAIN thread.**
  `app._drain_and_exit()` restores gunicorn's own handler before spawning the
  drain thread, because `signal.signal()` raises "signal only works in main
  thread" anywhere else. The first version did it in the thread: the thread
  died, nothing re-raised SIGTERM, gunicorn was never told to stop, and docker
  SIGKILLed the container (exit 137). Keep `DRAIN_SECONDS` below
  `GUNICORN_GRACEFUL_TIMEOUT` or the master kills the worker mid-drain.
- **The backend answers 404 for an unmatched route, on purpose.**
  `_require_login` returns early when `request.endpoint is None`. Before that,
  `/` redirected an anonymous caller (302) to the frontend login — which fails
  the HA guideline's api-only check *and* advertises the frontend URL to anyone
  probing the port.
- **Docker's default bridge pool overlaps the VPC.** 172.17–172.31 sits inside
  `172.16.0.0/12`, and a default network silently hides the host's routes to
  ApsaraDB, the Synology and the office. Every compose file pins its network
  (`CAM_SUBNET` / `CAM_FE_SUBNET` / `CAM_DB_SUBNET`); the values shipped are
  placeholders until Infra assigns from the register.
- **Redis is a cache here and never a source of truth.** `Backend/cache.py`
  fails soft at every call and logs once; the app starts, scans and serves with
  `REDIS_URL` unset, unreachable or empty, and the tests assert it. There is no
  server-side session to move — Flask signs the session into a cookie, so both
  nodes already serve the same user as long as `SECRET_KEY` matches.
  It must also fail FAST: after a connect failure (or a command failing for
  want of a connection) `cache.client()` answers None without touching the
  network for `RETRY_AFTER_SECONDS` (30). The first version re-dialled on
  every call; BE Zone A was missing from the Redis whitelist, its packets were
  dropped, and with the status cache on every poll it served would have waited
  out two 2 s connect timeouts while `/health/ready` (which never touches
  Redis) kept it in the ALB. Keep PING-before-publish, and keep a key error
  (`WRONGTYPE`) from counting as an outage.
- Keep the scheduler to ONE process per node (single APScheduler) unless
  `SCAN_LEADER_LOCK=true`; `deploy/app-entrypoint.sh` refuses to start more than
  one gunicorn worker without it. State is in Postgres, but each worker would
  still run its own scheduler.
- The scheduler's background scan + the immediate first scan run inside an
  app context (see `scheduler._scan_job`) — required for DB access.
- `/api/scan` returns the live in-memory scan dict; `state.set_last_scan`
  persists it as a side effect; `snapshot()` rebuilds the same shape from DB for
  `/api/status`. Keep these JSON shapes stable — `Backend/tests/test_contract.py`
  guards them.
- SSO: OIDC Authorization Code + PKCE (Authlib). SP-initiated: `/auth/oidc/login`
  → Hub authorize → `/auth/oidc/callback` exchanges the code and verifies the
  id_token via the Hub JWKS. Public client (no secret). Session cookies:
  `SameSite=None; Secure` for split-origin HTTPS, or `Lax`/insecure for
  single-origin HTTP staging. `OIDC_REDIRECT_URI` must be on the Hub allowlist.
- Never commit `.env` (gitignored). Region: ECS metrics `ap-southeast-5`;
  DirectMail `ap-southeast-1` (no Jakarta endpoint).
- Migrations live in `Backend/migrations/` (pinned via `Migrate(directory=...)`).
- Verify: `python -m py_compile` modules + run the pytest suite in mock mode.

## High availability (two nodes, one per zone)
`Docs/HA-READINESS.md` is the R1-R10 scorecard, the inventory, the critique sent
back to the HA lead, what was built, and the re-check against the 8 Dec
revision (incl. the runbook's T1-T11 mapped to what exists). Compose:
`docker-compose.ha.backend.yml` and `docker-compose.ha.frontend.yml` - **one**
container per server, not two: two on one host share that host's failure.
`CAM_BIND_IP` publishes the port on THAT server's own address, never 0.0.0.0 -
a bind address is the one setting that must not be copied between nodes, and on
a shared server 0.0.0.0 answers for every other app's address too.
`stop_grace_period` (30 s) must stay above `DRAIN_SECONDS`, or docker SIGKILLs
mid-drain at its 10 s default. **Every HA
setting defaults to today's single-node behaviour** - `SCAN_LEADER_LOCK=false`,
`TRUST_PROXY_HOPS=0`, `DRAIN_SECONDS=0`, `PG_POOL_MAX=0`,
`READY_DB_GRACE_SECONDS=0`, `REDIS_URL=""` - so the release changes nothing
until a value is set. Verify a node with
`docker compose -f docker-compose.ha.backend.yml exec app python Backend/scripts/ha_check.py`.
The frontend reaches the backends through the ALB's INTERNAL listener
(`BACKEND_SERVERS`, both zone addresses), never a backend IP; its upstream
keepalive (10 s) must stay below the ALB's idle timeout (75 s), or a POST goes
down a connection the ALB already closed and is not retried.
`Docs/API-ROUTES.md` records the API Gateway position: **no route has an
external caller**, so there is nothing to put behind the gateway - every
integration this app has is outbound (CloudMonitor, DirectMail, SSH, ApsaraDB),
and an outbound call is not a gateway route.
The test/pilot nodes are FE Zone A 172.28.85.50, **BE Zone A 172.28.85.51**,
FE Zone B 172.28.96.50, BE Zone B 172.28.96.51. `.85.51` is ZONE A despite
looking like the Zone B pair; binding it as Zone B is how a container ends up
published on an address the host does not have. The two Zone A boxes are
CLONES of the Zone B ones (`ECSAPPZoneA-CloneFrom-ECSAPPZoneB`,
`ECSDBZoneA-CloneFrom-ECSDBZoneB`), so they boot every container and cron job
the originals had - `deploy/ha/preflight.sh` lists them and they belong to
their owners, not to us.
`Docs/DEPLOY-HA-PILOT.md` is the four-server runbook (15 sections, machine
labelled, the guideline's T1-T11 as go-live checks). It is **local only** -
excluded in `.git/info/exclude`, never pushed - so a fresh clone does not have it. Ports read off ALB-Local
on 8 Dec 2026 and chosen free: **FE 8085** (8082 pm, 8083 klip, 8084 jps, 3110
hub, 3150 aastar and 80 host-nginx are taken), **BE 13301** (13001/13002 pm,
13101/13102 jps, 15051 klip), **ALB internal listener 13300** (13000 pm, 13100
jps, 13200 klip). The console shows only what the ALB forwards to, so
`preflight.sh`'s `ss` check is what actually proves a port free.
`TRUST_PROXY_HOPS=3` on that path, not 2: ALB :80, the FE nginx and ALB :13300
all prepend X-Forwarded-For. ALB-Local's :80 idle timeout is 15 s and the
internal listeners' is 75 s, so the FE's 10 s upstream keepalive clears both.

## Ideas / backlog
- Docker container visibility (SSH `docker ps` or Docker API tier).
- Per-instance thresholds; scan-history pruning.
- Per-channel alerts (Slack/webhook); alert de-duplication.
- Single-use SSO token enforcement (jti/replay table) beyond the 60s exp window.
