# API routes — Cloud Agent Monitoring

The route list the HA guideline asks every team for, with API Gateway
candidates marked. Generated — regenerate after adding a route:

```
MOCK_MODE=true PYTHONPATH=Backend python Backend/scripts/route_inventory.py --markdown
```

`--check` exits non-zero when a route exists that nobody has classified, so a
new endpoint cannot quietly join the app without someone saying who calls it.

## API Gateway: no candidates

**No external system calls this application.** It is an internal monitoring
dashboard; its only clients are its own frontend and the DWS Hub's SSO
redirect. Per D11 the gateway is still a placeholder, and the instruction is to
list candidates and configure nothing — for this app the list is empty, which
is the finding, not an omission.

The gateway environments, recorded so this page is the one place to look:

| Environment | Host |
|---|---|
| API Gateway, local (inside the VPC) | `env-dc96oqum1hkq8ai37nhg-ap-southeast-5.vpc.alicloudapi.com` |
| API Gateway, public (from the Internet) | `env-dc96oqum1hkq8ai37nhg-ap-southeast-5.alicloudapi.com` |

**Every integration this app has runs the other way.** CloudMonitor, ECS and
RDS describe calls, DirectMail or SMTP, SSH to the monitored hosts, and
ApsaraDB are all *outbound*, and an outbound call is not a gateway route — the
gateway carries external systems calling *in*. The one thing that would change
this is a request to push alerts into an external system, and that would still
be an outbound integration, not a published route.

Two things follow that are worth saying out loud:

- This app must **not** be put behind the gateway as a matter of routine. The
  allowed path for its users is Cloudflare/office → ALB → frontend → ALB
  internal listener → backend, and the gateway is explicitly only for external
  systems.
- The DWS Hub is reached **directly** by its private name
  (`dwshub.kpndomain.com`), never through the gateway — including the SSO
  callback, which is a browser redirect to this app rather than a call from the
  Hub.

## Routes

| Route | Methods | Auth | Caller | API Gateway candidate |
|---|---|---|---|---|
| `/api/containers/usage` | GET | login required | dashboard | no |
| `/api/csrf` | GET | login required | dashboard | no |
| `/api/health` | GET | public | ALB, docker, uptime checks | no |
| `/api/instances` | GET | login required | register page | no |
| `/api/instances` | POST | login required | register page | no |
| `/api/instances/<inst_id>` | PATCH | login required | register page | no |
| `/api/instances/<inst_id>` | DELETE | login required | register page | no |
| `/api/instances/meta` | GET | login required | register page | no |
| `/api/metrics/history` | GET | login required | dashboard | no |
| `/api/ready` | GET | public | ALB, docker, uptime checks | no |
| `/api/scan` | POST | login required | dashboard | no |
| `/api/send` | POST | login required | dashboard | no |
| `/api/status` | GET | login required | dashboard | no |
| `/auth/dev-login` | GET POST | public | browser (non-production only) | no |
| `/auth/info` | GET | public | browser | no |
| `/auth/login` | GET | public | browser | no |
| `/auth/logout` | GET | public | browser | no |
| `/auth/oidc/callback` | GET | public | DWS Hub redirect | no |
| `/auth/oidc/login` | GET | public | browser | no |
| `/auth/password-login` | POST | public | browser (login page form) | no |
| `/health/live` | GET | public | ALB backend server group | no |
| `/health/ready` | GET | public | ALB backend server group | no |
