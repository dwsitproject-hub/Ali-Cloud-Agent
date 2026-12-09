"""Copy the monitored inventory from one deployment's database to another's.

    # where the inventory lives today (inside that app's container):
    python inventory_copy.py export > inventory.json
    # into a NEW deployment's database, before its first start:
    python inventory_copy.py import [--dry-run] < inventory.json

Why this exists: a new deployment on an empty database runs `flask seed`, which
loads the STOCK list from config.INSTANCE_GROUPS - including instances retired
since it was written (DB Staging and DB Production went to ApsaraDB), without
anything added on the register page since, and with no probe hosts unless the
MONITOR_HOST_* settings happen to be set. The HA pilot would have started
scanning that, not the estate production watches.

Copies the CONFIGURATION only: groups (name, sort order) and instances (id,
name, role, host, group, enabled). Cached specs and container lists are not
copied - the first scan of a new process refreshes them from the provider and
the hosts. Groups are matched by NAME, never by id, so the target's own ids and
sequences are left alone.

`import` refuses unless the target has NO instances: it is for an empty
database, and merging into a list someone already curates would quietly bring
back whatever they deleted. Run it after migrations and before the first start
(deploy/ha/release.sh does, given IMPORT_INVENTORY), and seed then finds a
non-empty inventory and leaves it alone.

Standalone on purpose: needs only SQLAlchemy and DATABASE_URL, and imports
nothing from the app, so it runs inside an OLDER deployment's container too -
production runs another branch, which does not have this file.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

FORMAT = "cam-inventory/1"
INSTANCE_KEYS = ("id", "name", "role", "host", "group", "enabled")


class InventoryError(Exception):
    pass


def _text(sql):
    from sqlalchemy import text
    return text(sql)


def export_inventory(conn) -> dict:
    groups = [{"name": r.name, "sort_order": r.sort_order} for r in conn.execute(_text(
        "SELECT name, sort_order FROM instance_groups ORDER BY sort_order, name"))]
    instances = [{
        "id": r.id, "name": r.name, "role": r.role, "host": r.host or "",
        "group": r.group_name, "enabled": bool(r.enabled),
    } for r in conn.execute(_text(
        "SELECT i.id, i.name, i.role, i.host, i.enabled, g.name AS group_name "
        "FROM instances i JOIN instance_groups g ON g.id = i.group_id "
        "ORDER BY g.sort_order, g.name, i.name"))]
    return {"format": FORMAT, "groups": groups, "instances": instances}


def validate(doc) -> dict:
    """Reject anything that is not a complete export - a paste cut short included."""
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise InventoryError(f"not a {FORMAT} export")
    groups, instances = doc.get("groups"), doc.get("instances")
    if not isinstance(groups, list) or not isinstance(instances, list):
        raise InventoryError("groups and instances must both be lists")
    names = set()
    for g in groups:
        if not isinstance(g, dict) or not str(g.get("name", "")).strip():
            raise InventoryError(f"group without a name: {g!r}")
        if not isinstance(g.get("sort_order", 0), int):
            raise InventoryError(f"group {g['name']!r}: sort_order is not a number")
        names.add(g["name"])
    if not instances:
        raise InventoryError("no instances - refusing to import an empty inventory")
    seen = set()
    for inst in instances:
        if not isinstance(inst, dict) or set(inst) != set(INSTANCE_KEYS):
            raise InventoryError(f"instance must have exactly {INSTANCE_KEYS}: {inst!r}")
        for k in ("id", "name", "role"):
            if not isinstance(inst[k], str) or not inst[k].strip():
                raise InventoryError(f"instance {inst.get('id')!r}: {k} is empty")
        if not isinstance(inst["host"], str) or not isinstance(inst["enabled"], bool):
            raise InventoryError(f"instance {inst['id']!r}: host/enabled have the wrong type")
        if inst["group"] not in names:
            raise InventoryError(f"instance {inst['id']!r}: group {inst['group']!r} is not in the file")
        if inst["id"] in seen:
            raise InventoryError(f"instance {inst['id']!r} appears twice")
        seen.add(inst["id"])
    return doc


def import_inventory(conn, doc) -> dict:
    """Write a validated export into an EMPTY inventory. The caller commits."""
    validate(doc)
    existing = conn.execute(_text("SELECT count(*) FROM instances")).scalar()
    if existing:
        raise InventoryError(
            f"the target already has {existing} instance(s) - this is for an empty "
            "inventory only; edit an existing one on the register page")
    added_groups = 0
    for g in doc["groups"]:
        added_groups += conn.execute(_text(
            "INSERT INTO instance_groups (name, sort_order) VALUES (:n, :s) "
            "ON CONFLICT (name) DO NOTHING"),
            {"n": g["name"], "s": g.get("sort_order", 0)}).rowcount or 0
    ids = {r.name: r.id for r in conn.execute(_text("SELECT id, name FROM instance_groups"))}
    for inst in doc["instances"]:
        conn.execute(_text(
            "INSERT INTO instances (id, name, role, host, group_id, enabled, created_at) "
            "VALUES (:id, :name, :role, :host, :gid, :enabled, CURRENT_TIMESTAMP)"),
            {**{k: inst[k] for k in ("id", "name", "role", "host", "enabled")},
             "gid": ids[inst["group"]]})
    return {"groups_added": added_groups, "instances_added": len(doc["instances"]),
            "enabled": sum(1 for i in doc["instances"] if i["enabled"])}


def _engine():
    from sqlalchemy import create_engine
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise InventoryError("DATABASE_URL is not set")
    return create_engine(url)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("export", help="print this database's inventory as JSON")
    imp = sub.add_parser("import", help="read an export on stdin into an EMPTY inventory")
    imp.add_argument("--dry-run", action="store_true", help="check and roll back")
    args = ap.parse_args(argv)
    try:
        engine = _engine()
        if args.cmd == "export":
            with engine.connect() as conn:
                doc = export_inventory(conn)
            json.dump(doc, sys.stdout, indent=1)
            sys.stdout.write("\n")
            print(f"exported {len(doc['groups'])} group(s), {len(doc['instances'])} "
                  "instance(s)", file=sys.stderr)
            return 0
        try:
            doc = json.load(sys.stdin)
        except ValueError as exc:
            raise InventoryError(f"stdin is not valid JSON ({exc}) - a paste cut short?")
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                summary = import_inventory(conn, doc)
            except Exception:
                tx.rollback()
                raise
            if args.dry_run:
                tx.rollback()
            else:
                tx.commit()
        verb = "would import" if args.dry_run else "imported"
        print(f"{verb} {summary['instances_added']} instance(s) "
              f"({summary['enabled']} enabled), {summary['groups_added']} new group(s)",
              file=sys.stderr)
        return 0
    except InventoryError as exc:
        print(f"inventory_copy: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
