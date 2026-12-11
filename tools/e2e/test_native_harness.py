"""The native e2e harness without a host: the scenario registry, the listener log of tools/capture_klipper.py and the
terminal driver. The scenarios themselves need a disposable VM (tools/e2e/run.sh)."""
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








def test_every_native_scenario_is_registered_and_implemented():
    reg = _load("tools.e2e.registry")
    scen = _load("tools.e2e.scenarios_native")
    imp = _load("tools.e2e.scenarios_import")
    for key, meth in (("v1", "v1_fresh_guided"), ("v2", "v2_fresh_flags"), ("v3", "v3_modes"), ("v5", "v5_import_content"),
                      ("v6", "v6_native_update"), ("v6b", "v6b_update_fails"), ("v7", "v7_remote_api"), ("v7b", "v7b_foreign_listener"),
                      ("v8", "v8_file_vs_api")):
        assert reg.SCENARIOS[key][1] == meth and reg.NEEDS[key] is None
        assert callable(getattr(scen.NativeScenariosMixin if key in ("v1", "v2", "v3", "v6", "v6b") else imp.ImportScenariosMixin, meth))


def test_the_import_check_report_is_recognised_by_its_counts():
    """The pattern held two backspace characters (a mangled \\b) and never matched, and the source kind it asked for is not
    printed by `restore --import --check`."""
    imp = _load("tools.e2e.scenarios_import")
    shown = imp.ImportScenariosMixin._report_shown
    text = "Would import 3 vendors, 5 filaments and 12 spools.\nFields: 0 added, 0 merged, 0 kept as the Hub types them.\n"
    counts = {"vendors": 3, "filaments": 5, "spools": 12}
    assert shown(text, {"kind": "archive", "counts": counts})
    assert not shown(text, {"kind": "archive", "counts": {**counts, "spools": 13}})       # a wrong count
    assert not shown(text, {"kind": "archive", "counts": {"vendors": 30}})                # a longer number is not that count
    assert not shown("", {"kind": "archive", "counts": counts}) and not shown(text, {"kind": "archive", "counts": {}})
    assert "\x08" not in (E2E / "scenarios_import.py").read_text(encoding="utf-8")


def test_no_install_in_the_harness_names_the_old_inventory_module():
    for f in sorted(E2E.glob("*.py")):
        lines = f.read_text(encoding="utf-8").splitlines()
        text = " ".join(x for x in lines if "PREVIOUS_MODULES =" not in x)     # the older release's own install list is allowed
        old = "spool" + "man"     # the old inventory's module name, written so this file does not carry it
        assert f.name.startswith("test_") or not re.search(rf"""["']{old},|,{old}["',]|units_active\([^)]*{old}""", text), f.name


def test_the_hub_inventory_is_read_through_the_hub_not_a_raw_port():
    for f in ("scenarios_core.py", "scenarios_enterprise.py", "runner.py", "scenarios_native.py", "scenarios_import.py"):
        assert ":79" "12" not in (E2E / f).read_text(encoding="utf-8"), f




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
        urllib.request.urlopen(urllib.request.Request(base + "/spool/7?x=1", headers={"X-Api-Key": "s3cret"}), timeout=5)
    assert e.value.code == 404
    req = urllib.request.Request(base + "/spool/7/use", data=b'{"use_weight": 3}', method="PUT",
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer tok"})
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(req, timeout=5)
    t.join(15)
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert got == [2] and [(r["method"], r["path"], r["query"]) for r in rows] == [
        ("GET", "/spool/7", "x=1"), ("PUT", "/spool/7/use", "")]
    assert rows[1]["body"] == '{"use_weight": 3}'
    assert "s3cret" not in log.read_text(encoding="utf-8") and "tok" not in json.dumps([r["headers"] for r in rows])


def test_the_capture_tool_needs_a_host_unless_it_logs_the_listener(capsys):
    cap = _capture()
    with pytest.raises(SystemExit):
        cap.main(["--out", "x"])


def test_the_listener_forwards_headers_both_ways(tmp_path):
    cap = _capture()
    import http.server
    import socket
    seen = {}      # what the upstream received

    class Up(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.update(dict(self.headers.items()))
            self.send_response(200)
            self.send_header("X-Total-Count", "7")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, *_a):
            pass
    up = http.server.HTTPServer(("127.0.0.1", 0), Up)
    threading.Thread(target=up.handle_request, daemon=True).start()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    ready = threading.Event()
    t = threading.Thread(target=lambda: cap.serve_listener(tmp_path / "l.jsonl", port, "127.0.0.1",
                                                           f"http://127.0.0.1:{up.server_port}", 2, True, ready))
    t.start()
    assert ready.wait(10)
    r = urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/x", headers={"X-Api-Key": "k", "Accept": "application/json"}), timeout=5)
    assert r.headers["X-Total-Count"] == "7" and r.read() == b"[]"
    t.join(10)
    up.server_close()
    assert seen.get("X-Api-Key") == "k" and seen.get("Accept") == "application/json"


def test_the_old_program_check_ignores_the_kept_data_folder(tmp_path):
    fx = _load("tools.e2e.fixtures")
    program, unit, data = tmp_path / "opt", tmp_path / "unit.service", tmp_path / "data"
    data.mkdir()
    assert fx.old_program_leftovers((program, unit)) == []          # data alone is not a leftover
    program.mkdir()
    unit.write_text("x", encoding="utf-8")
    assert fx.old_program_leftovers((program, unit)) == [str(program), str(unit)]


def test_the_trusted_certificate_leg_takes_a_fresh_snapshot_after_the_writer_leg():
    text = (E2E / "scenarios_import.py").read_text(encoding="utf-8")
    leg = text.split("def v7_remote_api", 1)[1]
    assert leg.index("t.join(5)") < leg.rindex("expected = fixture.snapshot") < leg.index('"v7-trusted"')


def test_a_skipped_leg_is_recorded_as_skipped_not_as_a_pass(tmp_path, capsys):
    fx = _load("tools.e2e.fixtures")
    run = fx.Run(tmp_path)
    run.skip("v1", "a leg", "needs an emulator")
    run.check("v1", "a check", True)
    assert [r.get("skipped", False) for r in run.results] == [True, False]
    assert "SKIP a leg: needs an emulator" in capsys.readouterr().out
    assert "skipped" in (E2E / "runner.py").read_text(encoding="utf-8").split("bad = [", 1)[1].split("except fx.Skip", 1)[0]


def test_the_inventory_helper_uses_the_public_client_only():
    text = (E2E / "fixtures.py").read_text(encoding="utf-8")
    call = text.split("_INVENTORY_CALL =", 1)[1].split('"""        #', 1)[0]
    assert "client._request" not in call and "client.get(path)" in call and "DELETE" not in call


def test_the_fake_moonraker_reports_its_spoolman_setting_and_the_hub_reads_nothing_it_cannot_answer():
    fm = _load("tools.e2e.fake_moonraker")
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    fake = fm.FakeMoonraker("127.0.0.1", port)
    try:
        def get(path):
            return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5).read())["result"]
        assert "spoolman" not in get("/server/config")["config"] and get("/printer/info")["state"] == "ready"
        fake.spoolman_server = "http://192.0.2.9:7912"
        assert get("/server/config")["config"]["spoolman"]["server"] == "http://192.0.2.9:7912"
        with pytest.raises(urllib.error.HTTPError):
            get("/nope")
    finally:
        fake.close()


@pytest.mark.skipif(sys.platform == "win32", reason="the harness runs on Linux")
def test_the_sidecar_copy_is_made_in_wal_mode_with_both_files(tmp_path):
    import sqlite3
    imp = _load("tools.e2e.scenarios_import")
    src = tmp_path / "src.db"
    con = sqlite3.connect(src)
    con.execute("create table spool (x)")
    con.execute("insert into spool values (1)")
    con.commit()
    con.close()
    made = imp.ImportScenariosMixin._wal_copy(None, src, tmp_path / "copy.db")
    assert len(made) == 3 and made[1].stat().st_size > 0 and made[2].exists()
    # the records live in the -wal: the main file alone has none, the three together have them
    assert imp.ImportScenariosMixin._spool_rows_in_main_file_alone(made[0], tmp_path / "alone") == 0
    # the check is not vacuous: the same function counts the row in a plain copy of the source
    assert imp.ImportScenariosMixin._spool_rows_in_main_file_alone(src, tmp_path / "plain") == 1
    assert sqlite3.connect(made[0]).execute("select x from spool").fetchall() == [(1,)]


def test_the_fake_moonraker_takes_a_config_upload_reads_it_back_and_counts_restarts():
    fm = _load("tools.e2e.fake_moonraker")
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    fake = fm.FakeMoonraker("127.0.0.1", port)
    try:
        hub = f"http://192.0.2.5:{_load('tools.e2e.scenarios_import').LISTENER_PORT}"
        text = f"[{fm.SECTION}]\nserver: {hub}\n"
        body = "\r\n".join(["--bnd", 'Content-Disposition: form-data; name="root"', "", "config",
                            "--bnd", 'Content-Disposition: form-data; name="file"; filename="moonraker.conf"',
                            "Content-Type: application/octet-stream", "", text, "--bnd--", ""]).encode()
        base = f"http://127.0.0.1:{port}"
        req = urllib.request.Request(f"{base}/server/files/upload", data=body, method="POST",
                                     headers={"Content-Type": "multipart/form-data; boundary=bnd"})
        assert urllib.request.urlopen(req, timeout=5).status == 200
        assert urllib.request.urlopen(f"{base}/server/files/config/moonraker.conf", timeout=5).read().decode() == text
        cfg = json.loads(urllib.request.urlopen(f"{base}/server/config", timeout=5).read())["result"]["config"]
        assert cfg[fm.SECTION]["server"] == hub and fake.spoolman_server == hub
        urllib.request.urlopen(urllib.request.Request(f"{base}/server/restart", data=b"", method="POST"), timeout=5)
        assert fake.restarts == 1
    finally:
        fake.close()


def _takeover_or_skip():
    sys.path.insert(0, str(ROOT / "server"))
    try:
        return importlib.import_module("spoolwarden.moonraker_takeover")
    except Exception as e:  # noqa: BLE001 - the Hub's code is not importable here
        pytest.skip(f"spoolwarden.moonraker_takeover does not load here ({type(e).__name__}: {e})")


def test_the_fake_moonraker_satisfies_the_hubs_write_printer_and_its_included_file_refusal():
    import ipaddress
    import socket
    import types
    t = _takeover_or_skip()
    fm = _load("tools.e2e.fake_moonraker")
    url = f"http://192.0.2.1:{_load('tools.e2e.scenarios_import').LISTENER_PORT}"
    for included in (False, True):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        fake = fm.FakeMoonraker("127.0.0.1", port)
        try:
            fake.seed_conf(url.replace("192.0.2.1:", "192.0.2.99:"), included=included)
            printer = types.SimpleNamespace(port=port, api_key=None)
            done = t._write_printer(printer, ipaddress.IPv4Address("127.0.0.1"), url)
            uploads = [r for r in fake.requests if r == ("POST", "/server/files/upload")]
            if included:
                assert done is False and not uploads and fake.restarts == 0       # the included file's setting is not edited
            else:
                assert done is True and len(uploads) == 1 and fake.restarts == 1
                assert f"server: {url}" in fake.files["moonraker.conf"]
        finally:
            fake.close()


def test_the_going_back_leg_needs_a_200_and_a_policy_the_old_release_parses():
    import socket
    imp = _load("tools.e2e.scenarios_import")
    mixin = imp.ImportScenariosMixin
    on = json.dumps({"armed": True, "printer_edits": True, "bind": "0.0.0.0", "clients": ["192.0.2.4"]})
    off = json.dumps({"armed": True, "bind": "0.0.0.0", "clients": ["192.0.2.4"]})
    assert mixin._policy_edits(on) is True and mixin._policy_edits(off) is False
    assert mixin._policy_edits("") is None and mixin._policy_edits(None) is None and mixin._policy_edits("{}") is None
    # a listener that refused its policy answers 503 and stays up: that must fail the leg; only a real 200 passes
    import http.server
    answers = {"code": 503}       # what the stand-in listener answers

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(answers["code"])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/x"
    try:
        assert mixin._http_status(url) == 503 and mixin._listener_serves(mixin._http_status(url)) is False
        answers["code"] = 200
        assert mixin._http_status(url) == 200 and mixin._listener_serves(mixin._http_status(url)) is True
    finally:
        srv.shutdown()
        srv.server_close()
    assert mixin._http_status(url) is None and mixin._listener_serves(None) is False
    # the leg asks the reinstalled release's own read_policy and an allowed client's request, not just a port
    leg = (E2E / "scenarios_import.py").read_text(encoding="utf-8").split("def _v6_going_back", 1)[1].split("def _policy_edits", 1)[0]
    assert "t.read_policy(t.POLICY)" in leg and "_listener_serves(status)" in leg and "_port_answers" not in leg
    # V6 runs the leg after its update checks
    text = (E2E / "scenarios_native.py").read_text(encoding="utf-8")
    assert text.index("self._v6_going_back(sc, tree, old, repo)") > text.index("def v6_native_update")


def _fixture_module():
    return _load("tools.e2e.fixture_" + "spool" + "man")      # the fixture's name, written so this file does not carry it


def test_run_sh_needs_unzip_and_venv_and_upgrades_before_its_before_snapshot():
    text = (E2E / "run.sh").read_text(encoding="utf-8")
    head = text.split("set -euo pipefail", 1)[0]
    assert "python3-venv" in head and "unzip" in head
    assert "import ensurepip, venv" in text and "command -v unzip" in text
    assert text.index("apt-get -y -qq upgrade") < text.index('snapshot "$KEEP/before.txt"')


def test_the_scenarios_that_add_a_klipper_printer_install_with_the_klipper_module():
    fx = _load("tools.e2e.fixtures")
    assert fx.NATIVE_KLIPPER_MODULES.split(",") == fx.NATIVE_MODULES.split(",") + ["klipper"]
    assert fx.PREVIOUS_KLIPPER_MODULES.split(",")[-1] == "klipper"
    for f, call in (("scenarios_import.py", 'name="v8-get-previous"'), ("scenarios_native.py", 'name="v6-get-previous"')):
        assert "fx.PREVIOUS_KLIPPER_MODULES" in (E2E / f).read_text(encoding="utf-8").split(call, 1)[0].rsplit("get.sh", 1)[1], f
    text = (E2E / "scenarios_import.py").read_text(encoding="utf-8")
    for name in ("v5-printer-install", "v7-printer-install", "v7b-install"):
        assert f'self._fresh_native(sc, "{name}", fx.NATIVE_KLIPPER_MODULES)' in text, name


def test_the_previous_releases_own_migration_runs_its_program_as_root_not_through_its_wrapper():
    fx = _load("tools.e2e.fixtures")
    assert fx.PREVIOUS_MIGRATE_CMD[0] == str(fx.VENV_PY) and fx.PREVIOUS_MIGRATE_CMD[-2:] == ["inventory-migrate", "--yes"]
    assert "from spoolwarden.cli import main" in fx.PREVIOUS_MIGRATE_CMD[3]
    body = (E2E / "fixtures.py").read_text(encoding="utf-8").split("def make_previous_native", 1)[1].split("\ndef ", 1)[0]
    assert "PREVIOUS_MIGRATE_CMD" in body and "/usr/local/bin" not in body


def test_the_fixture_is_filled_with_a_json_string_currency_and_an_empty_initial_weight(monkeypatch):
    fx = _fixture_module()
    calls = []

    def fake_call(method, path, body=None, base=""):
        calls.append((method, path, body))
        if method == "PATCH":
            return 200, {"initial_weight": None}
        return 200, {"id": len(calls)}
    monkeypatch.setattr(fx, "_call", fake_call)
    fx.fill()
    assert ("POST", "/setting/currency", '"USD"') in calls          # the JSON text of the value, as one string
    patched = [c for c in calls if c[0] == "PATCH"]
    assert [c[2] for c in patched] == [{"initial_weight": None}] and patched[0][1].startswith("/spool/")
    assert calls.index(patched[0]) > calls.index(next(c for c in calls if c[:2] == ("POST", "/spool")))     # after the create


def _field(key, **kw):
    return {"key": key, "name": key, "field_type": "text", "unit": None, "default_value": None, "choices": None, **kw}


def test_the_fields_compare_allows_the_hubs_built_in_fields_but_nothing_else():
    fx = _fixture_module()
    own = {"spool": [_field("e2e_note", default_value='"x"'), _field("nfc_id")], "filament": [], "vendor": []}

    def snap(fields):
        return {"vendors": {}, "filaments": {}, "spools": {}, "fields": fields, "currency": "EUR"}
    builtin = {**own, "spool": own["spool"] + [_field("prev_location")], "filament": [_field("line")]}
    assert fx.differences(snap(own), snap(builtin)) == []                        # built-ins on the Hub side
    assert fx.differences(snap(builtin), snap(builtin)) == []
    extra = {**own, "spool": own["spool"] + [_field("surprise")]}
    assert fx.differences(snap(own), snap(extra)) == [("fields", "", "*")]       # any other extra field
    assert fx.differences(snap(own), snap({**own, "spool": own["spool"][:1]})) == [("fields", "", "*")]      # a missing own field
    other_default = {**own, "spool": [_field("e2e_note", default_value='"y"'), _field("nfc_id")]}
    assert fx.differences(snap(own), snap(other_default)) == [("fields", "", "*")]
    other_choices = {**own, "spool": [_field("e2e_note", default_value='"x"', choices=["a"]), _field("nfc_id")]}
    assert fx.differences(snap(own), snap(other_choices)) == [("fields", "", "*")]
    other_type = {**own, "spool": [_field("e2e_note", default_value='"x"', field_type="integer"), _field("nfc_id")]}
    assert fx.differences(snap(own), snap(other_type)) == [("fields", "", "*")]
    other_name = {**own, "spool": [_field("e2e_note", default_value='"x"', name="other"), _field("nfc_id")]}
    assert fx.differences(snap(own), snap(other_name)) == [("fields", "", "*")]


def test_the_built_in_field_list_equals_the_hubs():
    fx = _fixture_module()
    meta = _load("spoolwarden.inventory_meta")
    assert fx.HUB_BUILTIN_FIELDS == {(ent, key) for ent, key, _type in meta.KIT_FIELDS}


def test_the_guided_answers_take_the_offered_port_when_the_run_holds_443():
    scen = _load("tools.e2e.scenarios_native")
    prompt = "Port for the Hub [8710]: "
    first = next(reply for pattern, reply in scen.GUIDED_ANSWERS if re.search(pattern, prompt, re.S))
    assert first == ""          # an empty answer takes the offered port
    for text, want in (("Display name shown in the phone app (any text) [pp-host]: ", ""),
                       ("Use the default storage locations? [Y/n]: ", ""),
                       ("Press Enter when the app is installed and you're ready to pair (or s to skip) ", "s")):
        assert next(reply for pattern, reply in scen.GUIDED_ANSWERS if re.search(pattern, text, re.S)) == want, text


def test_the_forced_install_failure_goes_in_before_the_final_exec(tmp_path):
    scen = _load("tools.e2e.scenarios_native")
    (tmp_path / "install").mkdir()
    script = tmp_path / "install" / "install.sh"
    script.write_text("echo one\nexec /usr/local/bin/spoolwarden modules apply\n", encoding="utf-8", newline="\n")
    scen.break_install(tmp_path)
    lines = script.read_text(encoding="utf-8").splitlines()
    assert lines.index("exit 1") < lines.index("exec /usr/local/bin/spoolwarden modules apply") and lines[0] == "echo one"


def test_the_previous_release_made_native_is_waited_for_before_the_next_request():
    text = (E2E / "scenarios_enterprise.py").read_text(encoding="utf-8")
    body = text.split("def _previous_native", 1)[1].split("\n    def ", 1)[0]
    assert body.index("make_previous_native") < body.index("self._wait_kit()")


def test_the_cross_tag_update_makes_its_retained_backup_first():
    text = (E2E / "scenarios_enterprise.py").read_text(encoding="utf-8")
    assert text.index('self._retained_backup(sc, "backup-before-cross-tag-update")') < text.index('name="cross-tag-update"')


def test_the_guided_install_leg_passes_neither_modules_nor_set():
    scen = _load("tools.e2e.scenarios_native")
    args = scen.guided_args("http://127.0.0.1:1", "0.8.0")
    assert "--modules" not in args and "--set" not in args and "--mode" not in args      # the installer must ask
    leg = (E2E / "scenarios_native.py").read_text(encoding="utf-8").split("def v1_fresh_guided", 1)[1].split("def v2_", 1)[0]
    assert "guided_args(" in leg and "--modules" not in leg


def test_the_fixture_currency_differs_from_the_native_default():
    fx = _fixture_module()
    meta = _load("spoolwarden.inventory_meta")
    assert fx.DATASET["currency"] != meta.DEFAULT_CURRENCY


def test_the_going_back_check_asks_the_previous_listener_for_its_readiness_path_not_the_old_info():
    text = (E2E / "scenarios_import.py").read_text(encoding="utf-8")
    leg = text.split("def _v6_going_back", 1)[1].split("def _policy_edits", 1)[0]
    assert "t.READY" in leg and "{ready}" in leg and "/v1/info" not in leg      # 0.7.7's listener routes only readiness and tags
