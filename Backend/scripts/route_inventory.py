"""Every route this app serves, with its API Gateway candidacy.

The guideline asks each team for a route list with gateway candidates marked
(References: `route-inventory.js`, `docs/API-ROUTES.md`). D11 still says the
gateway is a placeholder — the two environment endpoints exist but nothing is to
be configured — so this is a list, not a migration.

Generated rather than written by hand, because a hand-written route list is
wrong the week after a route is added, and "the list says no external callers"
is exactly the claim an auditor will lean on.

    python Backend/scripts/route_inventory.py            # table
    python Backend/scripts/route_inventory.py --markdown # Docs/API-ROUTES.md body
    python Backend/scripts/route_inventory.py --check    # non-zero if a route
                                                         # appeared that is not
                                                         # classified below
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Who actually calls each route. Keyed by Flask endpoint.
#
# "gateway candidate" means an EXTERNAL system — SAP, Coupa, a partner, a
# webhook — calls it. Nothing here does: this is an internal dashboard, its only
# clients are its own frontend and the DWS Hub's SSO redirect. Every integration
# this app has is OUTBOUND (CloudMonitor, DirectMail/SMTP, SSH to the monitored
# hosts, ApsaraDB), and an outbound call is not a gateway route.
CALLERS = {
    "main.status": ("dashboard", False),
    "main.scan_now": ("dashboard", False),
    "main.send_now": ("dashboard", False),
    "main.csrf": ("dashboard", False),
    "main.health": ("ALB, docker, uptime checks", False),
    "main.ready": ("ALB, docker, uptime checks", False),
    "main.health_live": ("ALB backend server group", False),
    "main.health_ready": ("ALB backend server group", False),
    "history.metrics_history": ("dashboard", False),
    "containers_api.container_usage": ("dashboard", False),
    "instances.list_instances": ("register page", False),
    "instances.create_instance": ("register page", False),
    "instances.update_instance": ("register page", False),
    "instances.delete_instance": ("register page", False),
    "instances.instances_meta": ("register page", False),
    "auth.login": ("browser", False),
    "auth.logout": ("browser", False),
    "auth.info": ("browser", False),
    "auth.dev_login": ("browser (non-production only)", False),
    "auth.oidc_login": ("browser", False),
    "auth.oidc_callback": ("DWS Hub redirect", False),
    "auth.password_login": ("browser (login page form)", False),
}

PUBLIC = {"main.health", "main.ready", "main.health_live", "main.health_ready",
          "auth.login", "auth.logout", "auth.info", "auth.dev_login",
          "auth.oidc_login", "auth.oidc_callback", "auth.password_login"}


def routes():
    from app import create_app

    app = create_app()
    out = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        methods = sorted(rule.methods - {"HEAD", "OPTIONS"})
        caller, candidate = CALLERS.get(rule.endpoint, (None, None))
        out.append({
            "rule": str(rule),
            "endpoint": rule.endpoint,
            "methods": " ".join(methods),
            "caller": caller,
            "gateway_candidate": candidate,
            "auth": "public" if rule.endpoint in PUBLIC else "login required",
        })
    return sorted(out, key=lambda r: r["rule"])


def main() -> int:
    rows = routes()
    unknown = [r for r in rows if r["caller"] is None]

    if "--check" in sys.argv:
        for r in unknown:
            print(f"UNCLASSIFIED {r['methods']:16} {r['rule']}  ({r['endpoint']})")
        if unknown:
            print(f"\n{len(unknown)} route(s) are not in CALLERS. Classify them "
                  "here and in Docs/API-ROUTES.md before the next release: an "
                  "external caller that nobody listed is the one the gateway "
                  "work would miss.")
            return 1
        print(f"{len(rows)} routes, all classified; "
              f"{sum(1 for r in rows if r['gateway_candidate'])} gateway candidate(s)")
        return 0

    if "--markdown" in sys.argv:
        print("| Route | Methods | Auth | Caller | API Gateway candidate |")
        print("|---|---|---|---|---|")
        for r in rows:
            cand = ("**yes**" if r["gateway_candidate"]
                    else ("no" if r["gateway_candidate"] is False else "UNCLASSIFIED"))
            print(f"| `{r['rule']}` | {r['methods']} | {r['auth']} | "
                  f"{r['caller'] or '—'} | {cand} |")
        return 1 if unknown else 0

    width = max(len(r["rule"]) for r in rows)
    for r in rows:
        cand = ("GATEWAY" if r["gateway_candidate"]
                else ("-" if r["gateway_candidate"] is False else "UNCLASSIFIED"))
        print(f"{r['methods']:16} {r['rule']:<{width}}  {r['auth']:<14} "
              f"{cand:<12} {r['caller'] or ''}")
    print(f"\n{len(rows)} routes, "
          f"{sum(1 for r in rows if r['gateway_candidate'])} gateway candidate(s)")
    return 1 if unknown else 0


if __name__ == "__main__":
    raise SystemExit(main())
