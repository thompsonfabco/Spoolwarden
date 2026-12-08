"""fk_spool_check.py: only safe characters reach gcode, cancel goes through Moonraker with checked replies (review
2026-11-08 A2/A3). The macro side is run on real Klipper by tools/e2e/klipper.sh."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fk_spool_check.py"


@pytest.fixture
def sc(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("fk_spool_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "LOG", str(tmp_path / "fk_spool_check.log"))
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    return mod


def _spool(vendor, material, name):
    return {"filament": {"material": material, "name": name, "vendor": {"name": vendor}}}


def _fake_get(sc, monkeypatch, spool):
    def get_json(url):
        if url.endswith("/server/spoolman/spool_id"):
            return {"result": {"spool_id": 7}}
        if url.endswith("/server/config"):
            return {"result": {"config": {"spoolman": {"server": "http://sm:7912"}}}}
        assert url == "http://sm:7912/api/v1/spool/7", url
        return spool
    monkeypatch.setattr(sc, "get_json", get_json)


@pytest.mark.parametrize("raw", ['Silk #2 "x"; M112', "a\nM112", "Jayo's {x} *5", "$(reboot) `id`"])
def test_safe_never_lets_gcode_syntax_through(sc, raw):
    out = sc.safe(raw)
    assert not set(out) & set('"\'#;*{}\n\r$`')
    assert len(sc.safe("x" * 1000)) == 200


def test_cancel_mode_starts_the_detached_cancel_with_a_safe_message(sc, monkeypatch, capsys):
    _fake_get(sc, monkeypatch, _spool('Silk #2 "Co"', "PETG", "Red;\nM112"))
    started, real_start = [], sc.start_cancel
    monkeypatch.setattr(sc, "start_cancel", lambda msg: started.append(msg))
    assert sc.main(["cancel", "PLA", "Jayo_s"]) == 0
    out = capsys.readouterr().out
    assert "Spool mismatch" in out and "Cancelling" in out
    assert started and "M112" in started[0]          # the text may mention it ...
    popen = []
    monkeypatch.setattr(sc.subprocess, "Popen", lambda args, **kw: popen.append(args))
    real_start(started[0])
    assert popen[0][-2] == "--cancel" and not set(popen[0][-1]) & set('"#;\n')   # ... but never as gcode


def test_warn_mode_never_cancels(sc, monkeypatch):
    _fake_get(sc, monkeypatch, _spool("SUNLU", "PETG", "Grey"))
    monkeypatch.setattr(sc, "start_cancel", lambda msg: pytest.fail("warn mode cancelled"))
    assert sc.main(["warn", "PLA", "_"]) == 0


def test_matching_spool_is_ok(sc, monkeypatch, capsys):
    _fake_get(sc, monkeypatch, _spool("SUNLU", "PLA", "PLA+ Grey"))
    monkeypatch.setattr(sc, "start_cancel", lambda msg: pytest.fail("cancelled a match"))
    assert sc.main(["cancel", "PLA", "SUNLU"]) == 0
    assert "Spool check OK" in capsys.readouterr().out


def test_cancel_posts_message_then_cancel_and_checks_the_reply(sc, monkeypatch):
    calls = []

    def post_json(path, body, timeout=120):
        calls.append((path, body))
        return {"result": "ok"}
    monkeypatch.setattr(sc, "post_json", post_json)
    assert sc.cancel('bad "name"; M112\nG28') == 0
    assert [c[0] for c in calls] == ["/printer/gcode/script", "/printer/print/cancel"]
    script = calls[0][1]["script"]
    assert script.startswith('_SW_SPOOL_MISMATCH MSG="') and script.count('"') == 2 and "\n" not in script
    assert ";" not in script


def test_a_failed_cancel_is_retried_and_logged(sc, monkeypatch):
    tries = []

    def post_json(path, body, timeout=120):
        if path == "/printer/print/cancel":
            tries.append(1)
            raise OSError("HTTP 400: no print")
        return {"result": "ok"}
    monkeypatch.setattr(sc, "post_json", post_json)
    assert sc.cancel("x", tries=3) == 1 and len(tries) == 3
    assert "cancel failed (try 3)" in Path(sc.LOG).read_text()


def test_main_cancel_entry(sc, monkeypatch):
    got = []
    monkeypatch.setattr(sc, "cancel", lambda msg: got.append(msg) or 0)
    assert sc.main(["--cancel", "Spool mismatch (type PLA vs PETG)"]) == 0 and got


def test_log_goes_to_printer_data_logs(tmp_path):
    dest = tmp_path / "printer_data" / "config" / "filament-kit" / "scripts"
    dest.mkdir(parents=True)
    (dest / SCRIPT.name).write_bytes(SCRIPT.read_bytes())
    spec = importlib.util.spec_from_file_location("fk_spool_check_installed", dest / SCRIPT.name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert Path(mod.LOG) == tmp_path / "printer_data" / "logs" / "fk_spool_check.log"


def _never_cancels(sc, monkeypatch):
    monkeypatch.setattr(sc, "start_cancel", lambda msg: pytest.fail("cancel mode cancelled without a confirmed mismatch"))
    monkeypatch.setattr(sc, "post_json", lambda *a, **kw: pytest.fail("cancel mode posted to Moonraker"))


def test_cancel_mode_does_not_cancel_when_the_spool_lookup_fails(sc, monkeypatch, capsys):
    _never_cancels(sc, monkeypatch)

    def get_json(url):
        raise OSError("moonraker down")
    monkeypatch.setattr(sc, "get_json", get_json)
    assert sc.main(["cancel", "PLA", "SUNLU"]) == 0
    assert "skipped" in capsys.readouterr().out


@pytest.mark.parametrize("spool_id", [None, 0])
def test_cancel_mode_does_not_cancel_without_an_active_spool(sc, monkeypatch, capsys, spool_id):
    _never_cancels(sc, monkeypatch)
    monkeypatch.setattr(sc, "get_json", lambda url: {"result": {"spool_id": spool_id}})
    assert sc.main(["cancel", "PLA", "SUNLU"]) == 0
    assert "no active spool" in capsys.readouterr().out


def test_cancel_mode_does_not_cancel_when_spoolman_cannot_be_asked(sc, monkeypatch, capsys):
    _never_cancels(sc, monkeypatch)

    def get_json(url):
        if url.endswith("/server/spoolman/spool_id"):
            return {"result": {"spool_id": 7}}
        raise OSError("spoolman down")
    monkeypatch.setattr(sc, "get_json", get_json)
    assert sc.main(["cancel", "PLA", "SUNLU"]) == 0
    assert "lookup for spool 7 failed" in capsys.readouterr().out


@pytest.mark.parametrize("sliced,spool", [
    (("PLA", "SUNLU"), _spool("SUNLU", "", "Grey")),              # the spool has no material: nothing to compare
    (("PLA", "SUNLU"), _spool("", "PLA", "Grey")),                # the spool has no vendor
    (("PLA", "SUNLU"), {"filament": None}),                       # no filament record at all
    (("", "SUNLU"), _spool("SUNLU", "PETG", "Grey")),             # nothing sliced for the type
    (("PLA", "Generic"), _spool("SUNLU", "PLA", "Grey")),         # a Generic profile names no vendor to hold against
    (("PLA", "_"), _spool("SUNLU", "PLA", "Grey")),
])
def test_cancel_mode_does_not_cancel_on_missing_or_generic_data(sc, monkeypatch, sliced, spool):
    _never_cancels(sc, monkeypatch)
    _fake_get(sc, monkeypatch, spool)
    assert sc.main(["cancel", *sliced]) == 0


@pytest.mark.parametrize("sliced,loaded,same", [
    ("PETG", "PETG", True), ("petg", "P.E.T.G", True),
    ("PET", "PETG", True), ("PA", "PAHT", True), ("PETG", "PET", True),    # one type inside the other counts as a match
    ("PLA", "PETG", False), ("ABS", "ASA", False),
])
def test_same_matches_a_type_contained_in_the_other(sc, sliced, loaded, same):
    assert sc.same(sliced, loaded) is same


@pytest.mark.parametrize("sliced,loaded", [
    ("---", "PLA"), ("PLA", "---"), ("---", "---"), ("", "PLA"), ("PLA", ""), ("...", "___"),
])
def test_same_returns_false_for_empty_normalized_strings(sc, sliced, loaded):
    assert sc.same(sliced, loaded) is False


def test_a_type_contained_in_the_loaded_one_does_not_cancel(sc, monkeypatch):
    _never_cancels(sc, monkeypatch)
    _fake_get(sc, monkeypatch, _spool("SUNLU", "PETG", "Grey"))
    assert sc.main(["cancel", "PET", "SUNLU"]) == 0


def test_the_print_is_still_cancelled_when_the_message_cannot_be_posted(sc, monkeypatch):
    calls = []

    def post_json(path, body, timeout=120):
        calls.append(path)
        if path == "/printer/gcode/script":
            raise OSError("gcode queue busy")
        return {"result": "ok"}
    monkeypatch.setattr(sc, "post_json", post_json)
    assert sc.cancel("Spool mismatch") == 0
    assert calls == ["/printer/gcode/script", "/printer/print/cancel"]
    assert "mismatch message not shown" in Path(sc.LOG).read_text()


def _nested(vendor, material, name, temp=None):
    """A Hub spool reply: the filament nested under the spool, the vendor nested under the filament."""
    fil = {"id": 3, "name": name, "material": material, "vendor": {"id": 2, "name": vendor}}
    if temp:
        fil["settings_extruder_temp"] = temp
    return {"id": 7, "filament": fil}


def test_a_mismatch_is_detected_on_a_nested_spool_reply(sc, monkeypatch, capsys):
    _fake_get(sc, monkeypatch, _nested("SUNLU", "PETG", "Grey"))
    started = []
    monkeypatch.setattr(sc, "start_cancel", lambda msg: started.append(msg))
    assert sc.main(["cancel", "PLA", "Polymaker"]) == 0
    out = capsys.readouterr().out
    assert "type PLA vs PETG" in out and "vendor Polymaker vs SUNLU" in out and "OK" not in out
    assert len(started) == 1


@pytest.mark.parametrize("spool", [
    {"id": 7},                                      # no filament at all
    {"id": 7, "filament": None},
    {"id": 7, "filament": {"name": "Grey"}},        # no material, no vendor
    {"id": 7, "filament": {"material": "PLA", "vendor": None}},   # no vendor
    {"id": 7, "filament": {"material": "", "vendor": {"name": "SUNLU"}}},   # no material
])
def test_missing_data_warns_unknown_and_never_says_ok(sc, monkeypatch, capsys, spool):
    _never_cancels(sc, monkeypatch)
    _fake_get(sc, monkeypatch, spool)
    assert sc.main(["cancel", "PLA", "SUNLU"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("!! ") and "unknown" in out and "OK" not in out


def test_a_known_vendor_is_not_needed_when_none_was_sliced(sc, monkeypatch, capsys):
    _fake_get(sc, monkeypatch, {"id": 7, "filament": {"material": "PLA"}})
    assert sc.main(["warn", "PLA", "_"]) == 0
    assert "Spool check OK" in capsys.readouterr().out


@pytest.mark.parametrize("material,vendor", [(" ", "SUNLU"), ("-", "SUNLU"), ("PLA", " "), ("PLA", "-"), ("", "")])
def test_blank_or_placeholder_data_is_unknown_not_a_mismatch(sc, monkeypatch, capsys, material, vendor):
    _never_cancels(sc, monkeypatch)
    _fake_get(sc, monkeypatch, _nested(vendor, material, "Grey"))
    assert sc.main(["cancel", "PLA", "SUNLU"]) == 0
    out = capsys.readouterr().out
    assert "unknown" in out and "mismatch" not in out and "OK" not in out


@pytest.mark.parametrize("sliced", [("_", "_"), ("PLA", "Generic"), ("", "")])
def test_a_spool_without_a_filament_record_is_never_ok(sc, monkeypatch, capsys, sliced):
    _never_cancels(sc, monkeypatch)
    _fake_get(sc, monkeypatch, {"id": 7})
    assert sc.main(["cancel", *sliced]) == 0
    out = capsys.readouterr().out
    assert "unknown" in out and "OK" not in out


@pytest.mark.parametrize("reply", [None, [], "x", {"filament": "x"}, {"filament": {"material": "PLA", "vendor": "SUNLU"}}])
def test_an_odd_reply_shape_does_not_crash(sc, monkeypatch, capsys, reply):
    _never_cancels(sc, monkeypatch)
    _fake_get(sc, monkeypatch, reply)
    assert sc.main(["cancel", "PLA", "SUNLU"]) == 0
    out = capsys.readouterr().out
    if reply == {"filament": {"material": "PLA", "vendor": "SUNLU"}}:
        assert out.startswith("Spool check OK")
    else:
        assert "unknown" in out and "OK" not in out


def test_a_string_vendor_is_compared_by_name(sc, monkeypatch, capsys):
    _fake_get(sc, monkeypatch, {"filament": {"material": "PLA", "vendor": "SUNLU"}})
    assert sc.main(["warn", "PLA", "SUNLU"]) == 0
    assert "Spool check OK" in capsys.readouterr().out


def test_no_active_spool_and_a_hub_404_both_say_unknown(sc, monkeypatch, capsys):
    monkeypatch.setattr(sc, "get_json", lambda url: {"result": {"spool_id": 0}})
    assert sc.main(["warn", "PLA", "SUNLU"]) == 0
    assert "unknown" in capsys.readouterr().out

    def get_json(url):
        if url.endswith("/server/spoolman/spool_id"):
            return {"result": {"spool_id": 7}}
        if url.endswith("/server/config"):
            return {"result": {"config": {"spoolman": {"server": "http://sm:7912"}}}}
        raise OSError("HTTP Error 404: Not Found")
    monkeypatch.setattr(sc, "get_json", get_json)
    assert sc.main(["warn", "PLA", "SUNLU"]) == 0
    out = capsys.readouterr().out
    assert "unknown" in out and "404" in out and "OK" not in out


@pytest.mark.parametrize("filament", [
    {"material": 12, "vendor": {"name": "SUNLU"}},            # material that is not text
    {"material": ["PLA"], "vendor": {"name": "SUNLU"}},
    {"material": "PLA", "vendor": 7},                         # vendor that is neither a record nor text
    {"material": "PLA", "vendor": {"name": 7}},
])
def test_a_material_or_vendor_of_the_wrong_kind_is_unknown(sc, monkeypatch, capsys, filament):
    _never_cancels(sc, monkeypatch)
    _fake_get(sc, monkeypatch, {"filament": filament})
    assert sc.main(["cancel", "PLA", "SUNLU"]) == 0
    out = capsys.readouterr().out
    assert "unknown" in out and "OK" not in out and "mismatch" not in out
