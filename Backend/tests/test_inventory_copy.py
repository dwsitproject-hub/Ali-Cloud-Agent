"""inventory_copy: production's register-page inventory into a new deployment.

Run on SQLite built from the app's own table definitions, so it needs no
database server and never touches the shared development inventory; the
statements are plain SQL that PostgreSQL accepts as written.
"""
from __future__ import annotations

import copy
import importlib.util
import io
import json
import os

import pytest
from sqlalchemy import create_engine, text

from models import Instance, InstanceGroup


def _load():
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(os.path.dirname(here), "scripts", "inventory_copy.py")
    spec = importlib.util.spec_from_file_location("inventory_copy", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ic = _load()


def _db(tmp_path, name):
    url = f"sqlite:///{tmp_path / name}.db"
    engine = create_engine(url)
    InstanceGroup.metadata.create_all(
        engine, tables=[InstanceGroup.__table__, Instance.__table__])
    return engine, url


@pytest.fixture
def source(tmp_path):
    engine, url = _db(tmp_path, "source")
    with engine.begin() as c:
        c.execute(text("INSERT INTO instance_groups (id, name, sort_order) VALUES "
                       "(7, 'Production', 0), (9, 'Staging', 1)"))
        c.execute(text(
            "INSERT INTO instances (id, name, role, host, group_id, enabled, created_at, "
            "memory_mb) VALUES "
            "('i-be', 'Backend Production', 'backend', '172.28.80.51', 7, 1, CURRENT_TIMESTAMP, 16384),"
            "('pgm-x', 'ApsaraDB Staging', 'rds', '', 9, 1, CURRENT_TIMESTAMP, NULL),"
            "('i-old', 'Parked box', 'frontend', '10.0.0.9', 9, 0, CURRENT_TIMESTAMP, NULL)"))
    return engine, url


@pytest.fixture
def empty_target(tmp_path):
    return _db(tmp_path, "target")


def test_round_trip_copies_the_configuration(source, empty_target):
    with source[0].connect() as c:
        doc = ic.export_inventory(c)
    assert [i["id"] for i in doc["instances"]] == ["i-be", "pgm-x", "i-old"]  # group, then name

    with empty_target[0].begin() as c:
        summary = ic.import_inventory(c, json.loads(json.dumps(doc)))
    assert summary == {"groups_added": 2, "instances_added": 3, "enabled": 2}

    with empty_target[0].connect() as c:
        assert ic.export_inventory(c) == doc
        row = c.execute(text("SELECT memory_mb FROM instances WHERE id='i-be'")).one()
    assert row.memory_mb is None, "cached specs are refreshed by the scan, not copied"


def test_groups_are_matched_by_name_not_id(source, empty_target):
    """The target's own ids stay its own: production's group 7 is not forced in."""
    with empty_target[0].begin() as c:
        c.execute(text("INSERT INTO instance_groups (id, name, sort_order) "
                       "VALUES (1, 'Production', 0)"))  # what seed creates
    with source[0].connect() as c:
        doc = ic.export_inventory(c)
    with empty_target[0].begin() as c:
        assert ic.import_inventory(c, doc)["groups_added"] == 1   # only Staging
    with empty_target[0].connect() as c:
        gid = c.execute(text("SELECT group_id FROM instances WHERE id='i-be'")).scalar()
    assert gid == 1


def test_refuses_a_target_that_already_has_instances(source, empty_target):
    with source[0].connect() as c:
        doc = ic.export_inventory(c)
    with empty_target[0].begin() as c:
        ic.import_inventory(c, doc)
    with empty_target[0].begin() as c, pytest.raises(ic.InventoryError, match="already has 3"):
        ic.import_inventory(c, doc)


@pytest.mark.parametrize("mangle, message", [
    (lambda d: d.update(format="x"), "not a cam-inventory"),
    (lambda d: d.update(instances=[]), "no instances"),
    (lambda d: d["instances"][0].pop("host"), "exactly"),
    (lambda d: d["instances"][0].update(group="Nowhere"), "not in the file"),
    (lambda d: d["instances"].append(dict(d["instances"][0])), "appears twice"),
    (lambda d: d["instances"][0].update(enabled="yes"), "wrong type"),
    (lambda d: d["instances"][0].update(role=" "), "role is empty"),
])
def test_a_bad_file_is_refused_before_anything_is_written(
        source, empty_target, mangle, message):
    with source[0].connect() as c:
        doc = copy.deepcopy(ic.export_inventory(c))
    mangle(doc)
    with pytest.raises(ic.InventoryError, match=message):
        with empty_target[0].begin() as c:
            ic.import_inventory(c, doc)
    with empty_target[0].connect() as c:
        assert c.execute(text("SELECT count(*) FROM instance_groups")).scalar() == 0


def _cli(monkeypatch, capsys, url, argv, stdin=""):
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    rc = ic.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_cli_export_then_import(source, empty_target, monkeypatch, capsys):
    rc, exported, err = _cli(monkeypatch, capsys, source[1], ["export"])
    assert rc == 0 and "3 instance(s)" in err

    rc, _, err = _cli(monkeypatch, capsys, empty_target[1], ["import", "--dry-run"], exported)
    assert rc == 0 and "would import 3" in err
    with empty_target[0].connect() as c:
        assert c.execute(text("SELECT count(*) FROM instances")).scalar() == 0

    rc, _, err = _cli(monkeypatch, capsys, empty_target[1], ["import"], exported)
    assert rc == 0 and "imported 3 instance(s) (2 enabled), 2 new group(s)" in err


def test_cli_names_a_paste_cut_short(source, empty_target, monkeypatch, capsys):
    rc, exported, _ = _cli(monkeypatch, capsys, source[1], ["export"])
    rc, _, err = _cli(monkeypatch, capsys, empty_target[1], ["import"], exported[:-40])
    assert rc == 1 and "cut short" in err
