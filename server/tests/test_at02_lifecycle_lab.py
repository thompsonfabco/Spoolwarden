"""The lab's own values of the disposable-guest checks (tools/at02/lifecycle_guest.py, tests/at02/lifecycle_cases.py): they
come from the controller, have no default, and a missing, empty, wide or wrong one stops the run. Addresses are examples."""
import importlib.util
import json
import os
import re
import socket
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]      # the checkout
FILES = (REPO / "tools/at02/lifecycle_guest.py", REPO / "server/tests/at02/lifecycle_cases.py")      # both files with lab values
GUEST, CASE = "example-guest-1", "toggle"       # a guest of the example lab and one of its cases
# the example lab: what its controller writes to lab.json, and a permit that fits it
SITE = {"host": "192.0.2.10", "folder": "example-folder", "guest_prefix": "example-guest-", "lan_probe": "192.0.2.20"}      # documentation addresses
PERMIT = {"guest": GUEST, "case": CASE, "host": SITE["host"], "folder": SITE["folder"], "isolated": True, "revision": "a" * 40}      # fits SITE
PROOF = {"guest": GUEST, "method": "bootcmd", "active": True, "lan_denied": True, "verified_before_install": True, "rules_sha256": "b" * 64,
         "guest_probe": {"target": SITE["lan_probe"], "port": 443, "errno": 113, "handle": 4, "before": 0, "after": 1,
                         "ruleset_before": "x", "ruleset_after": "y"}}      # a complete isolation record
# values that must never match: nothing, blanks, the wrong type, a pattern, an address that is none or no LAN address
BAD = [(key, value) for key in SITE for value in (None, "", " ", 7, [])] + [
    (key, value) for key in ("host", "lan_probe") for value in ("0.0.0.0", "127.0.0.1", "8.8.8.8", "192.0.2", "192.0.2.10 ", "a.example")] + [
    ("guest_prefix", value) for value in (".*", "-", "example", "Example-", "[a-z]-", "a|b-")]


def _load(path):
    spec = importlib.util.spec_from_file_location("_lab_" + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def guest(tmp_path, monkeypatch):
    """The guest script with its folder in the test's own, files that look root-owned, and any process or connection refused."""
    if os.name != "posix":
        pytest.skip("the script runs in a Linux guest")
    tool = _load(FILES[0])
    real = Path.lstat

    def owned_by_root(path):
        info = list(real(path))
        info[4] = 0      # the owner
        return os.stat_result(info)

    def refuse(*a, **k):
        raise AssertionError("a process or connection before the checks were done")

    monkeypatch.setattr(tool, "BASE", tmp_path)
    monkeypatch.setattr(tool, "LAB", tmp_path / "lab.json", raising=False)
    monkeypatch.setattr(tool, "__file__", str(tmp_path / "lifecycle_guest.py"))
    monkeypatch.setattr(Path, "lstat", owned_by_root)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(socket, "gethostname", lambda: GUEST + ".example")
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(tool.sys, "argv", ["lifecycle_guest.py", GUEST, CASE])

    def write(name, data):
        path = tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)

    tool.write = write
    for name, data in (("lab.json", SITE), ("permit.json", PERMIT), ("firewall.json", PROOF)):
        write(name, data)
    return tool


def test_the_right_values_pass_every_check(guest, monkeypatch):
    monkeypatch.setattr(guest, "command", lambda *a, **k: (0, "vmware\n"))
    site = guest.lab()
    assert guest.permit(GUEST, CASE, site) == PERMIT
    assert guest.firewall_proof(GUEST, site) == PROOF


def test_no_lab_file_stops_the_script_before_anything_runs(guest):
    guest.LAB.unlink()
    with pytest.raises(RuntimeError, match="missing private lab settings"):
        guest.main()


@pytest.mark.parametrize("key,value", BAD)
def test_a_missing_or_wide_lab_value_stops_the_script(guest, key, value):
    site = {**SITE, key: value}
    if value is None:
        del site[key]
    guest.write("lab.json", site)
    # the same wrong value in the permit or the proof must not make a match
    guest.write("permit.json", {**PERMIT, key: value} if key in PERMIT else PERMIT)
    guest.write("firewall.json", {**PROOF, "guest_probe": {**PROOF["guest_probe"], "target": value}} if key == "lan_probe" else PROOF)
    with pytest.raises(RuntimeError, match=f"lab settings: {key} "):
        guest.main()


def test_lab_settings_that_others_can_read_are_refused(guest):
    guest.LAB.chmod(0o644)
    with pytest.raises(RuntimeError, match="missing private lab settings"):
        guest.main()


@pytest.mark.parametrize("change", [{"host": "192.0.2.11"}, {"host": ""}, {"folder": "another-folder"}, {"folder": ""}, {"guest": "example-guest-2"},
                                    {"case": "fresh"}, {"isolated": 1}, {"revision": "a" * 39}], ids=str)
def test_a_permit_that_differs_from_the_lab_is_refused(guest, change):
    guest.write("permit.json", {**PERMIT, **change})
    with pytest.raises(RuntimeError, match="controller authorization mismatch"):
        guest.main()


@pytest.mark.parametrize("prefix", ["other-guest-", "example-guest-1-", "guest-"])
def test_a_guest_outside_the_name_pattern_is_refused(guest, prefix):
    guest.write("lab.json", {**SITE, "guest_prefix": prefix})
    with pytest.raises(RuntimeError, match="guest or scenario mismatch"):
        guest.main()


def test_another_hypervisor_is_refused(guest, monkeypatch):
    monkeypatch.setattr(guest, "command", lambda *a, **k: (0, "kvm\n"))
    with pytest.raises(RuntimeError, match="wrong hypervisor"):
        guest.main()


@pytest.mark.parametrize("target", ["192.0.2.21", "", None])
def test_a_probe_of_another_address_is_no_proof(guest, target):
    guest.write("firewall.json", {**PROOF, "guest_probe": {**PROOF["guest_probe"], "target": target}})
    with pytest.raises(RuntimeError, match="missing firewall counter increase"):
        guest.firewall_proof(GUEST, guest.lab())


def test_the_case_file_takes_its_values_from_the_environment(monkeypatch):
    cases = _load(FILES[1])
    monkeypatch.setenv("AT02_GUEST_PREFIX", SITE["guest_prefix"])
    monkeypatch.setenv("AT02_LAN_PROBE", SITE["lan_probe"])
    assert cases.lab_values() == (SITE["guest_prefix"], SITE["lan_probe"])


@pytest.mark.parametrize("key,value", [(k, v) for k, v in BAD if k in ("guest_prefix", "lan_probe") and (v is None or isinstance(v, str))])
def test_the_case_file_fails_on_a_missing_or_wide_value(monkeypatch, key, value):
    cases = _load(FILES[1])
    name = {"guest_prefix": "AT02_GUEST_PREFIX", "lan_probe": "AT02_LAN_PROBE"}[key]
    monkeypatch.setenv("AT02_GUEST_PREFIX", SITE["guest_prefix"])
    monkeypatch.setenv("AT02_LAN_PROBE", SITE["lan_probe"])
    monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    with pytest.raises(pytest.fail.Exception, match=name):
        cases.lab_values()


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_neither_file_names_an_address_of_its_own(path):
    found = set(re.findall(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])", path.read_text(encoding="utf-8")))
    assert found <= {"127.0.0.1"}, "an address that is not the loopback one"      # the values stay out of this message
