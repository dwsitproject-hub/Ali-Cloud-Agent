"""diag_key and ha_check's "diagnostics key": judged by what the node can DO.

Found on the HA pilot, 9 Dec 2026: the cam-diag key had been copied onto both
backends, but DIAG_ENABLED / DIAG_SSH_USER / DIAG_SSH_KEY were in neither
.env - the env template did not carry them. Both checks asked only "is there a
file in /run/secrets?", so both would have reported the node fine while it
could never collect evidence or list a container.
"""
from __future__ import annotations

import importlib.util
import os

import pytest

import config
import diagnostics

PRIVATE = (b"-----BEGIN OPENSSH PRIVATE KEY-----\n"
           b"b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ==\n"
           b"-----END OPENSSH PRIVATE KEY-----\n")
PUBLIC = b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample cam-diag\n"


@pytest.fixture
def diag(monkeypatch, tmp_path):
    """Set the three DIAG_* settings; write the key file only if given content."""
    def setup(enabled=False, user="", key=None, content=None):
        path = ""
        if key is not None:
            path = str(tmp_path / key)
            if content is not None:
                (tmp_path / key).write_bytes(content)
        monkeypatch.setattr(config, "DIAG_ENABLED", enabled)
        monkeypatch.setattr(config, "DIAG_SSH_USER", user)
        monkeypatch.setattr(config, "DIAG_SSH_KEY", path)
        return path
    return setup


# --- the judgement ------------------------------------------------------------

def test_nothing_set_is_off(diag):
    diag()
    state, detail = diagnostics.key_status()
    assert state == "off"
    assert "container lists stay empty" in detail


def test_switched_on_without_an_identity_is_incomplete(diag):
    diag(enabled=True)
    state, detail = diagnostics.key_status()
    assert state == "incomplete"
    assert "DIAG_SSH_USER" in detail and "DIAG_SSH_KEY" in detail


def test_a_key_path_with_no_file_is_missing(diag):
    diag(enabled=True, user="cloudmonitor", key="cam-diag")
    assert diagnostics.key_status()[0] == "missing"


def test_the_public_key_pasted_by_mistake_is_named(diag):
    diag(enabled=True, user="cloudmonitor", key="cam-diag", content=PUBLIC)
    state, detail = diagnostics.key_status()
    assert state == "not a private key"
    assert "PUBLIC" in detail


def test_a_working_setup_is_ok(diag):
    path = diag(enabled=True, user="cloudmonitor", key="cam-diag", content=PRIVATE)
    assert diagnostics.key_status() == ("ok", f"user cloudmonitor, key {path}")


def test_key_in_place_but_evidence_switched_off_is_not_ok(diag):
    diag(enabled=False, user="cloudmonitor", key="cam-diag", content=PRIVATE)
    state, detail = diagnostics.key_status()
    assert state == "off"
    assert "container lists work" in detail


# --- readiness reports it -----------------------------------------------------

def _pretend_secrets_folder_holds_a_key(monkeypatch):
    """The pilot after copying the key in: /run/secrets is mounted, non-empty."""
    real_isdir, real_isfile, real_listdir = os.path.isdir, os.path.isfile, os.listdir
    monkeypatch.setattr(os.path, "isdir",
                        lambda p: p == "/run/secrets" or real_isdir(p))
    monkeypatch.setattr(os.path, "isfile",
                        lambda p: p == "/run/secrets/cam-diag" or real_isfile(p))
    monkeypatch.setattr(os, "listdir",
                        lambda p=".": ["cam-diag"] if p == "/run/secrets"
                        else real_listdir(p))


def test_readiness_is_not_fooled_by_a_file_in_the_secrets_folder(
        anon_client, diag, monkeypatch):
    diag()  # no DIAG_* settings at all
    _pretend_secrets_folder_holds_a_key(monkeypatch)
    checks = anon_client.get("/health/ready").get_json()["checks"]
    assert checks["diag_key"] == "off", "a file in /run/secrets is not diagnostics"


def test_readiness_reports_ok_for_a_working_setup(anon_client, diag):
    diag(enabled=True, user="cloudmonitor", key="cam-diag", content=PRIVATE)
    assert anon_client.get("/health/ready").get_json()["checks"]["diag_key"] == "ok"


def test_diag_key_never_takes_a_node_out_of_the_balancer(anon_client, diag):
    """Missing evidence is a degraded alert, not an unservable node."""
    ready = anon_client.get("/health/ready")
    diag(enabled=True, user="cloudmonitor", key="cam-diag")  # broken: missing
    broken = anon_client.get("/health/ready")
    assert broken.get_json()["checks"]["diag_key"] == "missing"
    assert broken.status_code == ready.status_code


# --- ha_check grades it -------------------------------------------------------

def _ha_check():
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(os.path.dirname(here), "scripts", "ha_check.py")
    spec = importlib.util.spec_from_file_location("ha_check_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("setup, grade", [
    (dict(), "WARN"),                                                   # off
    (dict(enabled=True), "FAIL"),                                       # incomplete
    (dict(enabled=True, user="u", key="k"), "FAIL"),                    # missing
    (dict(enabled=True, user="u", key="k", content=PUBLIC), "FAIL"),    # public key
    (dict(enabled=True, user="u", key="k", content=PRIVATE), "PASS"),   # ok
])
def test_ha_check_grades_diagnostics(diag, setup, grade):
    diag(**setup)
    ha_check = _ha_check()
    ha_check.check_diagnostics()
    assert [(g, n) for g, n, _ in ha_check._results] == [(grade, "diagnostics key")]
