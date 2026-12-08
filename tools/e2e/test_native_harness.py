"""The native e2e harness without a host: the fixture Spoolman's pin and removal, the scenario registry, the listener log of
tools/capture_klipper.py and the terminal driver. The scenarios themselves need a disposable VM (tools/e2e/run.sh)."""
from __future__ import annotations

import importlib
import importlib.util
import json
import re
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]      # the checkout
E2E = ROOT / "tools" / "e2e"                    # the harness folder


def _load(name: str):
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        return importlib.import_module(name)
    except Exception as e:  # noqa: BLE001 - a Linux-only import on this machine
        pytest.skip(f"{name} does not load here ({type(e).__name__}: {e})")


def _capture():
    spec = importlib.util.spec_from_file_location("capture_klipper_under_test", ROOT / "tools" / "capture_klipper.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_fixture_is_the_pinned_release():
    fx = _load("tools.e2e.fixture_spoolman")
    assert fx.FIXTURE_VERSION == "v0.27.0" and re.fullmatch(r"[0-9a-f]{64}", fx.FIXTURE_SHA256)
    assert fx.FIXTURE_ZIP_URL == "https://github.com/Donkie/Spoolman/releases/download/v0.27.0/spoolman.zip"
    old = ROOT / "install" / "spoolman.sh"      # the legacy installer holds the same pin until NI-4 deletes it
    if old.is_file():
        text = old.read_text(encoding="utf-8")
        assert f"SPOOLMAN_SHA256={fx.FIXTURE_SHA256}" in text and "SPOOLMAN_VERSION=v0.27.0" in text


def test_the_fixture_lives_under_its_own_names_on_loopback_only():
    fx = _load("tools.e2e.fixture_spoolman")
    for path in (fx.OPT, fx.DATA, fx.UNIT):
        assert "fk-e2e-spoolman" in str(path)
    assert fx.PORT not in (7912, 7913) and "SPOOLMAN_HOST=127.0.0.1" in fx.UNIT_TEXT and "--host 127.0.0.1" in fx.UNIT_TEXT


def test_run_sh_removes_the_fixture_first_in_its_exit_trap_and_checks_for_it():
    run = (E2E / "run.sh").read_text(encoding="utf-8")
    assert "trap cleanup EXIT" in run
    body = run.split("cleanup() {", 1)[1]
    assert body.index("remove_fixture_spoolman") < body.index("uninstall")
    assert run.count("/opt/fk-e2e-spoolman") >= 3 and "SPOOLWARDEN_E2E_REVERT_CMD" in run


def test_every_native_scenario_is_registered_and_implemented():
    reg = _load("tools.e2e.registry")
    scen = _load("tools.e2e.scenarios_native")
    for key, meth in (("v1", "v1_fresh_guided"), ("v2", "v2_fresh_flags"), ("v3", "v3_modes"), ("v5", "v5_import_content"),
                      ("v6", "v6_native_update"), ("v7", "v7_remote_api"), ("v8", "v8_file_vs_api")):
        assert reg.SCENARIOS[key][1] == meth and reg.NEEDS[key] is None
        assert callable(getattr(scen.NativeScenariosMixin, meth))


def test_no_install_in_the_harness_names_the_spoolman_module():
    for f in sorted(E2E.glob("*.py")):
        text = f.read_text(encoding="utf-8")
        assert f.name == "test_native_harness.py" or not re.search(r"""["']spoolman,|,spoolman["',]|units_active\([^)]*spoolman""", text), f.name


def test_the_hub_inventory_is_read_through_the_hub_not_a_raw_port():
    for f in ("scenarios_core.py", "scenarios_enterprise.py", "runner.py", "scenarios_native.py"):
        assert ":7912" not in (E2E / f).read_text(encoding="utf-8"), f


def test_snapshot_differences_name_the_record_and_field():
    fx = _load("tools.e2e.fixture_spoolman")
    base = {"vendors": {1: {"name": "A"}}, "filaments": {}, "spools": {3: {"used_weight": 1, "archived": False}},
            "fields": {}, "currency": "EUR"}
    assert fx.differences(base, base) == []
    base2 = {**base, "spools": {3: {"used_weight": 6, "archived": False}}}
    assert fx.differences(base, base2) == [("spools", 3, "used_weight")]
    assert fx.differences(base, {**base, "currency": "USD"}) == [("currency", "", "*")]
    assert fx.differences(base, {**base, "spools": {}}) == [("spools", 3, "*")]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo terminal")
def test_the_terminal_driver_answers_prompts_by_pattern(tmp_path):
    scen = _load("tools.e2e.scenarios_native")
    script = tmp_path / "ask.sh"
    script.write_text('read -r -p "Finish setting up in your browser (Guided Setup)? [Y/n] " a; echo "got:$a"\n'
                      'read -r -p "Install mode: 1) server 2) station [1] " m; echo "mode:$m"\n', encoding="utf-8")
    code, text = scen.run_in_pty(["bash", str(script)], timeout=60)
    assert code == 0 and "got:n" in text and "mode:1" in text


def test_the_listener_log_records_listener_requests_and_drops_secrets(tmp_path):
    cap = _capture()
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    log = tmp_path / "listener.jsonl"
    ready, got = threading.Event(), []
    t = threading.Thread(target=lambda: got.append(cap.serve_listener(log, port, "127.0.0.1", None, 3, True, ready)))
    t.start()
    assert ready.wait(10)
    base = f"http://127.0.0.1:{port}"
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(urllib.request.Request(base + "/api/v1/spool/7?x=1", headers={"X-Api-Key": "s3cret"}), timeout=5)
    assert e.value.code == 404
    req = urllib.request.Request(base + "/api/v1/spool/7/use", data=b'{"use_weight": 3}', method="PUT",
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer tok"})
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(req, timeout=5)
    t.join(15)
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert got == [2] and [(r["method"], r["path"], r["query"]) for r in rows] == [
        ("GET", "/api/v1/spool/7", "x=1"), ("PUT", "/api/v1/spool/7/use", "")]
    assert rows[1]["body"] == '{"use_weight": 3}'
    assert "s3cret" not in log.read_text(encoding="utf-8") and "tok" not in json.dumps([r["headers"] for r in rows])


def test_the_capture_tool_needs_a_host_unless_it_logs_the_listener(capsys):
    cap = _capture()
    with pytest.raises(SystemExit):
        cap.main(["--out", "x"])
