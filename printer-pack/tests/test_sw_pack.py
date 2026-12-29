"""The printer pack installer (printer-pack/sw_pack.py), against a temporary printer_data and a fake Moonraker.

Run with the server's test environment: `server/.venv/Scripts/python -m pytest printer-pack/tests` (it borrows the
server tests' FakeMoonraker).
"""
import ast
import http.client
import os
import re
import shutil
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK))
sys.path.insert(0, str(PACK.parent / "server" / "tests"))

import sw_pack  # noqa: E402
from fakes.fake_moonraker import FakeMoonraker  # noqa: E402

PRINTER_CFG = "[printer]\nkinematics: corexy\n\n#*# <---------------------- SAVE_CONFIG ---------------------->\n#*# x\n"
MOONRAKER_CONF = "[server]\nhost: 0.0.0.0\n\n[spoolman]\nserver: http://old.example.com:7912\n\n[authorization]\n"


@pytest.fixture
def moon():
    f = FakeMoonraker()
    host, port, stop = f.serve()
    f.url = f"http://{host}:{port}"
    yield f
    stop()


@pytest.fixture
def data(tmp_path):
    d = tmp_path / "printer_data"
    (d / "config").mkdir(parents=True)
    (d / "config" / "printer.cfg").write_text(PRINTER_CFG, encoding="utf-8")
    (d / "config" / "moonraker.conf").write_text(MOONRAKER_CONF, encoding="utf-8")
    (d / "moonraker.asvc").write_text("klipper_mcu\nwebcamd\n", encoding="utf-8")
    return d


def pack(data, moon, answers=True, home=None, runs=None):
    said = []
    p = sw_pack.Pack(str(data), moon.url, home=str(home or data.parent), ask=lambda q: answers,
                    out=said.append, run=(lambda cmd, **kw: runs.append(cmd)) if runs is not None else None,
                    klipper_dir=str(data.parent / "klipper"))
    p.said = said
    return p


def shell_command(data):
    d = data.parent / "klipper" / "klippy" / "extras"
    d.mkdir(parents=True)
    (d / "gcode_shell_command.py").write_text("# stub\n")


def test_install_writes_cfg_and_include(data, moon):
    moon.objects = ["print_stats", "toolhead"]
    p = pack(data, moon)
    assert p.install(["spool"]) == 0
    dest = data / "config" / "filament-kit"
    assert (dest / "fk_spool.cfg").exists() and (dest / "fk_active_spool.cfg").exists()
    cfg = (dest / "fk_spool.cfg").read_text()
    assert "@SCAN_OK@" not in cfg and "M118 Spool" in cfg
    text = (data / "config" / "printer.cfg").read_text()
    assert text.index(sw_pack.INCLUDE) < text.index(sw_pack.SAVE_CONFIG)          # before SAVE_CONFIG
    assert list((data / "config").glob("printer.cfg.bak-fk-*"))                  # backup kept
    assert moon.actions == ["restart"]                                           # standby + yes


def test_scan_hooks_from_options(data, moon):
    p = pack(data, moon)
    p.install(["spool"], scan_ok="_SPOOL_SCANNED ID={params.ID}", scan_unknown="_SPOOL_SCAN_UNKNOWN")
    cfg = (data / "config" / "filament-kit" / "fk_spool.cfg").read_text()
    assert "  _SPOOL_SCANNED ID={params.ID}" in cfg and "  _SPOOL_SCAN_UNKNOWN" in cfg


def test_skips_existing_set_active_spool(data, moon):
    moon.objects = ["print_stats", "gcode_macro SET_ACTIVE_SPOOL", "gcode_macro CLEAR_ACTIVE_SPOOL"]
    p = pack(data, moon)
    p.install(["spool"])
    assert not (data / "config" / "filament-kit" / "fk_active_spool.cfg").exists()
    assert any("already present" in s for s in p.said)


def test_no_answer_changes_nothing_of_the_owners(data, moon):
    p = pack(data, moon, answers=False)
    p.install(["spool", "moonraker"], spoolman="http://kit.example.com:7912")
    assert (data / "config" / "printer.cfg").read_text() == PRINTER_CFG
    assert (data / "config" / "moonraker.conf").read_text() == MOONRAKER_CONF
    assert moon.actions == []


def test_refuses_restart_when_printing(data, moon):
    moon.status["print_stats"]["state"] = "printing"
    p = pack(data, moon)
    p.install(["spool"])
    assert moon.actions == []
    assert any("restart it yourself" in s for s in p.said)


def test_refuses_to_overwrite_a_foreign_file(data, moon):
    dest = data / "config" / "filament-kit"
    dest.mkdir()
    (dest / "fk_spool.cfg").write_text("# mine")
    with pytest.raises(sw_pack.PackError, match="not written by the pack"):
        pack(data, moon).install(["spool"])
    assert (dest / "fk_spool.cfg").read_text() == "# mine"


def test_reinstall_is_idempotent(data, moon):
    pack(data, moon).install(["spool"])
    moon.actions.clear()
    p = pack(data, moon)
    p.install(["spool"])
    assert (data / "config" / "printer.cfg").read_text().count(sw_pack.INCLUDE) == 1
    assert moon.actions == []                         # nothing new: no restart offered


def test_scripts_need_shell_command(data, moon):
    p = pack(data, moon)
    p.install(["check", "loadtemp"])
    assert not (data / "config" / "filament-kit" / "fk_spool_check.cfg").exists()
    assert any("gcode_shell_command" in s for s in p.said)
    shell_command(data)
    p.install(["check", "loadtemp"])
    dest = data / "config" / "filament-kit"
    assert str(dest) in (dest / "fk_spool_check.cfg").read_text()
    assert (dest / "scripts" / "fk_load_temp.sh").exists()


def test_installed_scripts_use_the_packs_moonraker(data, moon):
    """Not always :7125: a second Moonraker on the printer, or --moonraker, must reach the scripts."""
    shell_command(data)
    pack(data, moon).install(["check", "loadtemp"])
    scripts = data / "config" / "filament-kit" / "scripts"
    for name in ("fk_spool_check.py", "fk_load_temp.py"):
        text = (scripts / name).read_text(encoding="utf-8")
        assert f'MOONRAKER = "{moon.url}"' in text and "7125" not in text


def test_moonraker_edits(data, moon):
    p = pack(data, moon)
    p.install(["moonraker"], spoolman="http://kit.example.com:7912")
    conf = (data / "config" / "moonraker.conf").read_text()
    assert "server: http://kit.example.com:7912" in conf and "old.example.com" not in conf
    assert "[zeroconf]" in conf and "[authorization]" in conf


KIT = "http://kit.example.com:7912"


def install_kit(p, parts):
    """Install `parts` with the Hub at KIT."""
    return p.install(parts, spoolman=KIT)


def test_moonraker_edit_offers_its_own_restart(data, moon):
    p = pack(data, moon)
    p.install(["moonraker"], spoolman=KIT)
    assert moon.actions == ["restart", "server_restart"]       # Klipper first, also with no Klipper config changed
    assert any("Moonraker is restarting" in s for s in p.said) and sw_pack.RESTART_NOTE not in p.said


def test_klipper_restarts_first_and_both_use_one_idle_check(data, moon):
    """Klipper restarting makes the printer's state unreadable, so the second question must not read it again."""
    p = pack(data, moon)
    states = []
    real = p.print_state
    p.print_state = lambda: states.append(1) or real()
    p.install(["spool", "moonraker"], spoolman=KIT)
    assert moon.actions == ["restart", "server_restart"] and len(states) == 1


@pytest.mark.parametrize("parts", [["moonraker"], ["spool", "moonraker"]], ids=["moonraker", "with-macros"])
def test_one_question_names_both_restarts_and_no_restarts_nothing(data, moon, parts):
    asked, said = [], []
    p = sw_pack.Pack(str(data), moon.url, home=str(data.parent), out=said.append,
                     ask=lambda q: asked.append(q) or not q.startswith("Restart"))
    install_kit(p, parts)
    assert moon.actions == [] and sw_pack.RESTART_NOTE in said
    assert [q for q in asked if q.startswith("Restart")] == [
        "Restart Klipper and then Moonraker now to use the new settings? The printer has to home again."]


@pytest.mark.parametrize("state", ["printing", "paused", "busy", "unreadable"])
@pytest.mark.parametrize("parts", [["moonraker"], ["spool", "moonraker"]], ids=["moonraker", "with-macros"])
def test_nothing_restarts_and_the_sentence_is_said_unless_the_printer_is_idle(data, moon, state, parts):
    if state == "busy":
        moon.status["idle_timeout"]["state"] = "Printing"
    elif state == "unreadable":
        del moon.status["idle_timeout"]
    else:
        moon.status["print_stats"]["state"] = state
    p = pack(data, moon)
    install_kit(p, parts)
    assert moon.actions == [] and sw_pack.RESTART_NOTE in p.said


@pytest.mark.parametrize("path", ["/printer/restart", "/server/restart"])
def test_a_failed_restart_says_the_sentence(data, moon, monkeypatch, path):
    _restart_raises(monkeypatch, urllib.error.URLError("connection refused"), path)
    p = pack(data, moon)
    assert install_kit(p, ["moonraker"]) == 0
    assert sw_pack.RESTART_NOTE in p.said
    assert moon.actions == (["server_restart"] if path == "/printer/restart" else ["restart"])


def test_no_moonraker_restart_when_nothing_changed(data, moon):
    pack(data, moon).install(["moonraker"], spoolman=KIT)
    moon.actions.clear()
    pack(data, moon).install(["moonraker"], spoolman=KIT)
    assert moon.actions == []


def test_no_moonraker_restart_when_the_edit_is_declined(data, moon):
    asked = []
    p = sw_pack.Pack(str(data), moon.url, home=str(data.parent), out=lambda s: None,
                    ask=lambda q: asked.append(q) or False)
    p.install(["moonraker"], spoolman=KIT)
    assert moon.actions == [] and not any("Restart" in q for q in asked)
    assert (data / "config" / "moonraker.conf").read_text() == MOONRAKER_CONF


def test_no_moonraker_restart_while_printing(data, moon):
    moon.status["print_stats"]["state"] = "printing"
    p = pack(data, moon)
    p.install(["moonraker"], spoolman=KIT)
    assert moon.actions == []
    assert any("Moonraker must restart" in s and "printing" in s for s in p.said)


@pytest.mark.parametrize("name", ["extruder", "heater_generic chamber"])
def test_a_heater_with_a_target_counts_as_not_idle(data, moon, name):
    moon.status["heaters"] = {"available_heaters": [name]}
    moon.status[name] = {"temperature": 60.0, "target": 60.0}
    p = pack(data, moon)
    p.install(["moonraker"], spoolman="http://hub.test:7912")
    assert moon.actions == [] and sw_pack.RESTART_NOTE in p.said
    assert any("Moonraker must restart" in s and "heating" in s for s in p.said)


def _restart_raises(monkeypatch, error, path="/server/restart"):
    real = sw_pack.urllib.request.urlopen

    def fail_restart(req, *a, **kw):
        if getattr(req, "full_url", "").endswith(path):
            raise error
        return real(req, *a, **kw)
    monkeypatch.setattr(sw_pack.urllib.request, "urlopen", fail_restart)


@pytest.mark.parametrize("error", [urllib.error.URLError("connection refused"),
                                   urllib.error.HTTPError("u", 500, "broken", None, None), TimeoutError("slow")])
def test_a_failed_moonraker_restart_only_says_so(data, moon, monkeypatch, error):
    """The request never arrived, or was refused: the person has to do it."""
    _restart_raises(monkeypatch, error)
    p = pack(data, moon)
    assert p.install(["moonraker"], spoolman=KIT) == 0
    assert any("restart it yourself" in s for s in p.said)
    assert not any("Moonraker is restarting" in s for s in p.said)


@pytest.mark.parametrize("error", [ConnectionResetError("reset"), ConnectionAbortedError("aborted"),
                                   http.client.RemoteDisconnected("closed")])
@pytest.mark.parametrize("path, what, parts", [("/server/restart", "Moonraker", ["moonraker"]),
                                                ("/printer/restart", "Klipper", ["spool"])])
def test_a_connection_dropped_while_answering_means_it_is_restarting(data, moon, monkeypatch, error, path, what, parts):
    """Sent, and then the server went away, as one about to restart may. Not a failure to tell the person about."""
    _restart_raises(monkeypatch, error, path)
    p = pack(data, moon)
    assert install_kit(p, parts) == 0
    assert any(f"{what} is restarting" in s for s in p.said)
    assert not any("restart it yourself" in s for s in p.said)


def test_a_refused_klipper_restart_says_so_instead_of_a_traceback(data, moon, monkeypatch):
    _restart_raises(monkeypatch, urllib.error.URLError("connection refused"), "/printer/restart")
    p = pack(data, moon)
    assert p.install(["spool"]) == 0
    assert any("could not ask Klipper to restart" in s for s in p.said)


def _asking(data, moon, answers):
    """A pack whose URL question gets `answers` in turn; y/N is always yes."""
    said, asked = [], []
    left = list(answers)

    def prompt(q):
        asked.append(q)
        return left.pop(0) if left else ""
    p = sw_pack.Pack(str(data), moon.url, home=str(data.parent), ask=lambda q: True, out=said.append, prompt=prompt)
    p.said, p.asked = said, asked
    return p


def test_interactive_asks_for_the_inventory_address(data, moon):
    p = _asking(data, moon, [KIT])
    p.install(["moonraker"])
    assert len(p.asked) == 1 and "inventory" in p.asked[0]
    assert f"server: {KIT}" in (data / "config" / "moonraker.conf").read_text()


def test_a_given_url_is_not_asked_for(data, moon):
    p = _asking(data, moon, [])
    p.install(["moonraker"], spoolman=KIT)
    assert p.asked == []


def test_only_the_parts_that_use_it_ask(data, moon):
    p = _asking(data, moon, [KIT])
    p.install(["spool"])
    assert p.asked == []


def test_an_empty_answer_leaves_it_and_says_so(data, moon):
    p = _asking(data, moon, [""])
    p.install(["moonraker"])
    conf = (data / "config" / "moonraker.conf").read_text()
    assert "server: http://old.example.com:7912" in conf
    assert any("[spoolman] is left as it is" in s for s in p.said)


def test_no_url_with_yes_says_so_instead_of_skipping_silently(data, moon):
    """--yes answers no question: the pack must not leave a printer with no usage and no word about it."""
    p = pack(data, moon)
    p.prompt = lambda q: ""
    p.install(["moonraker"])
    assert any("[spoolman] is left as it is" in s for s in p.said)


@pytest.mark.parametrize("bad", ["not a url", "ftp://kit.example.com", "http://kit example.com:7912",
                                 "http://kit.example.com:7912\n[evil]", "kit.example.com:7912"])
def test_a_bad_answer_is_asked_again_then_left(data, moon, bad):
    p = _asking(data, moon, [bad, KIT])
    p.install(["moonraker"])
    assert len(p.asked) == 2 and f"server: {KIT}" in (data / "config" / "moonraker.conf").read_text()
    p = _asking(data, moon, [bad, bad, bad, bad])
    (data / "config" / "moonraker.conf").write_text(MOONRAKER_CONF, encoding="utf-8")
    p.install(["moonraker"])
    assert len(p.asked) == 3 and (data / "config" / "moonraker.conf").read_text().count("old.example.com") == 1


@pytest.mark.parametrize("bad", ["not a url", "http://a b", "http://kit.example.com\n[evil]"])
def test_a_bad_spoolman_option_is_refused(data, moon, bad):
    (data / "config" / "moonraker.conf").write_text(MOONRAKER_CONF, encoding="utf-8")
    with pytest.raises(sw_pack.PackError, match="inventory address"):
        pack(data, moon).install(["moonraker"], spoolman=bad)
    assert (data / "config" / "moonraker.conf").read_text() == MOONRAKER_CONF


def test_set_section_finds_a_header_with_a_comment():
    """It used to add a second [spoolman] section beside `[spoolman] # mine`."""
    text = "[spoolman] # mine\nserver: http://old:1\n\n[history]\n"
    out = sw_pack.set_section(text, "spoolman", {"server": "http://new:2"})
    assert out.count("[spoolman]") == 1 and "server: http://new:2" in out and "http://old:1" not in out
    assert sw_pack.set_section("[spoolman]; x\nserver: a\n", "spoolman", {"server": "b"}).count("[spoolman]") == 1


def test_a_commented_out_zeroconf_is_not_a_zeroconf(data, moon):
    conf = data / "config" / "moonraker.conf"
    conf.write_text("[server]\nhost: 0.0.0.0\n# [zeroconf]\n", encoding="utf-8")
    pack(data, moon).install(["moonraker"], spoolman=KIT)
    assert "\n[zeroconf]\n" in conf.read_text()
    before = conf.read_text()
    moon.actions.clear()
    pack(data, moon).install(["moonraker"], spoolman=KIT)
    assert conf.read_text() == before and moon.actions == []


def test_set_section_adds_missing():
    out = sw_pack.set_section("[server]\nhost: x\n", "spoolman", {"server": "http://a:1"})
    assert out.endswith("[spoolman]\nserver: http://a:1\n")


def test_uninstall_removes_only_manifest(data, moon):
    dest = data / "config" / "filament-kit"
    shell_command(data)
    pack(data, moon).install(["spool", "check"])
    (dest / "mine.cfg").write_text("# the owner's own file in the folder")
    p = pack(data, moon)
    assert p.uninstall() == 0
    assert sorted(os.listdir(dest)) == ["mine.cfg"]
    assert sw_pack.INCLUDE not in (data / "config" / "printer.cfg").read_text()


def _git(d, *a):
    subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True)


def test_adopt_existing_nfc2klipper_no_changes(data, moon, tmp_path, monkeypatch):
    home = tmp_path / "home"
    nfc = home / "nfc2klipper"
    nfc.mkdir(parents=True)
    _git(nfc, "init", "-q")
    _git(nfc, "config", "user.email", "t@example.com")
    _git(nfc, "config", "user.name", "t")
    (nfc / "a.txt").write_text("one\n")
    _git(nfc, "add", ".")
    _git(nfc, "commit", "-qm", "x")
    (nfc / "a.txt").write_text("two\n")                                  # a local change = the kit's patch
    patch = tmp_path / "0001-a.patch"
    patch.write_text(subprocess.run(["git", "-C", str(nfc), "diff"], capture_output=True, text=True).stdout)
    other = tmp_path / "0002-b.patch"
    other.write_text("diff --git a/b.txt b/b.txt\n--- a/b.txt\n+++ b/b.txt\n@@ -1 +1 @@\n-x\n+y\n")
    monkeypatch.setattr(sw_pack.Pack, "patches", lambda self: [str(patch), str(other)])
    runs = []
    p = pack(data, moon, home=home, runs=runs)
    p.install(["nfc"])
    assert runs == []                                                    # adopted: nothing run
    said = "\n".join(p.said)
    assert "adopted" in said and "0001-a.patch: applied" in said and "0002-b.patch: differs" in said
    assert (nfc / "a.txt").read_text() == "two\n"


def test_fresh_nfc_install_commands(data, moon, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    runs = []

    def fake_run(cmd, **kw):
        runs.append(cmd)
        if cmd[:2] == ["git", "clone"]:
            d = Path(cmd[-1])
            d.mkdir()
            (d / "nfc2klipper.cfg").write_text(UPSTREAM)
            for s in ("nfc2klipper_backend", "nfc2klipper_api"):
                (d / f"{s}.service").write_text("[Service]\nUser=pi\nExecStart=/home/pi/nfc2klipper/x\n")
    p = sw_pack.Pack(str(data), moon.url, home=str(home), ask=lambda q: True, out=lambda s: None, run=fake_run)
    p.install(["nfc"], nfc_device="tty:USB0:pn532", spoolman="http://kit.example.com:7912")
    assert ["git", "-C", str(home / "nfc2klipper"), "checkout", "-q", p.pin()] in runs
    assert [Path(c[4]).name for c in runs
            if c[:3] == ["git", "-C", str(home / "nfc2klipper")] and c[3] == "apply"] == [
                "0001-ipc-read-to-eof.patch", "0002-backend-unknown-tag-and-read-at.patch",
                "0003-native-nfc-lookup.patch",
            ]
    assert any(c[:3] == ["sudo", "systemctl", "enable"] and c[-1] == "nfc2klipper_backend" for c in runs)
    assert not any(c[-1] == "nfc2klipper_api" for c in runs if c[:2] == ["sudo", "systemctl"])   # web off
    cfg = (home / ".config" / "nfc2klipper" / "nfc2klipper.cfg").read_text()
    assert 'nfc-device = "tty:USB0:pn532"' in cfg and 'spoolman-url = "http://kit.example.com:7912"' in cfg
    assert sw_pack.OWN_PREFIX + "SCAN_OK ID={spool}" in cfg and "disable_web_server = true" in cfg
    assert "nfc2klipper_backend" in (data / "moonraker.asvc").read_text().split()


UPSTREAM = '''[webserver]
disable_web_server = true
web_port = 5001

[nfc]
nfc-device = "tty:AMA0"

[spoolman]
spoolman-url = "http://mainsailos.local:7912"

[moonraker]
moonraker-url = "http://mainsailos.local"
clear-spool = false
always-send = false

[macros]
setting_gcode = """
SET_ACTIVE_SPOOL ID={spool}
SET_ACTIVE_FILAMENT ID={filament}
"""
clearing_gcode = """
CLEAR_ACTIVE_SPOOL
"""
'''


def test_nfc_config_from_upstream():
    out = sw_pack.nfc_config(UPSTREAM, "tty:USB0:pn532", "http://kit.example.com:7912", "http://localhost:7125", True)
    assert 'disable_web_server = false' in out and 'moonraker-url = "http://localhost:7125"' in out
    assert "always-send = true" in out and "SET_ACTIVE_FILAMENT" not in out
    assert 'clearing_gcode = """\n"""' in out


def test_load_temp_rules():
    sys.path.insert(0, str(PACK / "scripts"))
    import fk_load_temp as lt
    assert lt.temp_for({"extra": {"nozzle_range": '"200-220"'}}) == 210
    assert lt.temp_for({"settings_extruder_temp": 245}) == 245
    assert lt.temp_for({"material": "PETG-CF"}) == 235
    assert lt.temp_for({"material": "PA12"}) == 0


def test_load_temp_reads_the_nested_spool_and_posts_unknown_as_zero(monkeypatch):
    sys.path.insert(0, str(PACK / "scripts"))
    import fk_load_temp as lt
    posted = []
    monkeypatch.setattr(lt, "inventory_url", lambda: "http://hub:7912")
    monkeypatch.setattr(lt, "post_gcode", posted.append)
    spools = {5: {"filament": {"material": "PETG", "vendor": {"name": "SUNLU"}, "settings_extruder_temp": 240}},
              6: {"filament": None}, 7: {}, 8: {"filament": {"vendor": {"name": "SUNLU"}}}}
    monkeypatch.setattr(lt, "get_json", lambda url, timeout=0: spools[int(url.rsplit("/", 1)[1])])
    for sid in (5, 6, 7, 8):
        assert lt.main([str(sid)]) == 0
    assert posted == ["_SW_SPOOL_TEMP ID=5 TEMP=240", "_SW_SPOOL_TEMP ID=6 TEMP=0", "_SW_SPOOL_TEMP ID=7 TEMP=0",
                      "_SW_SPOOL_TEMP ID=8 TEMP=0"]


PY39_FILES = ["sw_pack.py", "scripts/fk_spool_check.py", "scripts/fk_load_temp.py", "lasttag/lasttag.py"]  # runs on the printer
NEWER_MODULES = {"tomllib", "wsgiref.types"}                       # stdlib modules that 3.9 lacks
NEWER_NAMES = {"pairwise", "bit_count", "TaskGroup", "ExceptionGroup", "stdlib_module_names", "TypeAlias", "ParamSpec",
               "Self", "StrEnum", "aiter", "anext"}                  # names that 3.9 lacks (builtins, itertools, typing, ...)


def py39_problems(src: str) -> list:
    """What 3.9 rejects that its grammar (ast feature_version) still accepts: `X | Y` in an annotation, a parenthesised
    multi-item `with`, newer stdlib modules and names, `zip(strict=)`."""
    tree = ast.parse(src, feature_version=(3, 9))
    future = any(isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
                 for n in tree.body)
    found = []

    def union(node, where):
        if node is not None and any(isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr) for n in ast.walk(node)):
            found.append(f"{where}: X | Y annotation")

    for n in ast.walk(tree):
        if not future:                          # without the future import an annotation is evaluated when def runs
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                union(n.returns, f"line {n.lineno}")
                for a in n.args.posonlyargs + n.args.args + n.args.kwonlyargs + [n.args.vararg, n.args.kwarg]:
                    union(a.annotation if a else None, f"line {n.lineno}")
            elif isinstance(n, ast.AnnAssign):
                union(n.annotation, f"line {n.lineno}")
        if isinstance(n, (ast.With, ast.AsyncWith)) and len(n.items) > 1:
            line = src.splitlines()[n.lineno - 1]
            if re.match(r"(async\s+)?with\s*\(", line[n.col_offset:]):
                found.append(f"line {n.lineno}: parenthesised with")
        if isinstance(n, ast.Import):
            found += [f"line {n.lineno}: import {a.name}" for a in n.names if a.name in NEWER_MODULES]
        if isinstance(n, ast.ImportFrom) and n.module in NEWER_MODULES:
            found.append(f"line {n.lineno}: from {n.module}")
        if isinstance(n, ast.ImportFrom) and n.module != "__future__":
            found += [f"line {n.lineno}: {a.name}" for a in n.names if a.name in NEWER_NAMES]
        if isinstance(n, ast.Attribute) and n.attr in NEWER_NAMES:
            found.append(f"line {n.lineno}: .{n.attr}")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("aiter", "anext"):
            found.append(f"line {n.lineno}: {n.func.id}()")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "zip" and any(k.arg == "strict" for k in n.keywords):
            found.append(f"line {n.lineno}: zip(strict=)")
    return found


@pytest.mark.parametrize("rel", PY39_FILES)
def test_runs_on_py39(rel):
    """The printer may have Python 3.9 (Debian 11): no newer syntax anywhere in what runs there."""
    assert py39_problems((PACK / rel).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("src", [
    "def f(x: int | None): pass",
    "def f() -> int | None: pass",
    "x: int | None = None",
    "with (open('a') as a, open('b') as b):\n    pass",
    "import tomllib",
    "from itertools import pairwise",
    "list(zip([1], [2], strict=True))",
    "(5).bit_count()",
])
def test_py39_guard_can_fail(src):
    """ast.parse(feature_version=(3, 9)) accepts all of these; they break on 3.9 at import or run time."""
    ast.parse(src, feature_version=(3, 9))
    assert py39_problems(src)


def test_py39_guard_allows_the_future_import():
    assert py39_problems("from __future__ import annotations\ndef f(x: int | None): pass") == []


@pytest.mark.parametrize("rel", PY39_FILES)
@pytest.mark.skipif(not shutil.which("python3.9"), reason="no Python 3.9 interpreter here")
def test_compiles_on_a_real_py39(rel):
    done = subprocess.run([shutil.which("python3.9"), "-c", "import sys; compile(open(sys.argv[1], encoding='utf-8').read(), sys.argv[1], 'exec')",
                           str(PACK / rel)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_restart_offered_when_printer_cfg_was_replaced(data, moon):
    """The include line was lost (printer.cfg restored from a backup): adding it again needs a restart."""
    pack(data, moon).install(["spool"])
    (data / "config" / "printer.cfg").write_text(PRINTER_CFG, encoding="utf-8")
    moon.actions.clear()
    pack(data, moon).install(["spool"])
    assert sw_pack.INCLUDE in (data / "config" / "printer.cfg").read_text()
    assert moon.actions == ["restart"]


# ---- final review I5: never overwrite what the pack did not write ------------------------------------------------

def test_existing_units_are_adopted_not_replaced(data, moon, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "nfc2klipper" / "venv" / "bin").mkdir(parents=True)        # an nfc2klipper without .git
    units = tmp_path / "units"
    units.mkdir()
    (units / "lasttag.service").write_text("[Service]\nExecStart=/the/owners/lasttag\n")
    runs = []
    p = sw_pack.Pack(str(data), moon.url, home=str(home), ask=lambda q: True, out=lambda s: None,
                    run=lambda cmd, **kw: runs.append(cmd), units_dir=str(units))
    said = []
    p.out = said.append
    p.install(["lasttag"], allow=["192.0.2.10"])
    assert (units / "lasttag.service").read_text() == "[Service]\nExecStart=/the/owners/lasttag\n"
    assert not any("install" in c for c in runs if c[:1] == ["sudo"]), runs
    assert "lasttag" not in p.manifest()["services"]
    assert any("already installed" in s for s in said)
    p.uninstall()
    assert (units / "lasttag.service").exists()                       # uninstall leaves the owner's unit


def test_existing_nfc2klipper_config_is_never_overwritten(data, moon, tmp_path):
    home = tmp_path / "home"
    cfg = home / ".config" / "nfc2klipper"
    cfg.mkdir(parents=True)
    (cfg / "nfc2klipper.cfg").write_text("# the owner's config\n")
    runs = []

    def fake_run(cmd, **kw):
        runs.append(cmd)
        if cmd[:2] == ["git", "clone"]:
            d = Path(cmd[-1])
            d.mkdir()
            (d / "nfc2klipper.cfg").write_text(UPSTREAM)
            (d / "nfc2klipper_backend.service").write_text("[Service]\nUser=pi\n")
    p = sw_pack.Pack(str(data), moon.url, home=str(home), ask=lambda q: True, out=lambda s: None, run=fake_run,
                    units_dir=str(tmp_path / "units"))
    p.install(["nfc"])
    assert (cfg / "nfc2klipper.cfg").read_text() == "# the owner's config\n"
    assert (cfg / "nfc2klipper.cfg.sw-new").exists()


def test_nfc_folder_without_git_is_refused(data, moon, tmp_path):
    home = tmp_path / "home"
    (home / "nfc2klipper").mkdir(parents=True)
    runs = []
    p = sw_pack.Pack(str(data), moon.url, home=str(home), ask=lambda q: True, out=lambda s: None,
                    run=lambda cmd, **kw: runs.append(cmd), units_dir=str(tmp_path / "units"))
    p.install(["nfc"])
    assert runs == []                                                  # nothing cloned over the owner's folder


def _fake_nfc_run(home):
    def run(cmd, **kw):
        if cmd[:2] == ["git", "clone"]:
            d = Path(cmd[-1])
            d.mkdir(parents=True)
            (d / ".git").mkdir()
            (d / "nfc2klipper.cfg").write_text(UPSTREAM, encoding="utf-8")
            (d / "requirements.txt").write_text("", encoding="utf-8")
    return run


def test_a_reader_the_pack_installs_brings_the_spool_macros_its_gcode_calls(data, moon, tmp_path, monkeypatch):
    """nfc2klipper's setting_gcode calls the scan-ok macro (its earlier name, an alias of _SW_SCAN_OK), and only fk_spool.cfg defines it."""
    home = tmp_path / "home"
    home.mkdir()
    said = []
    p = sw_pack.Pack(str(data), moon.url, home=str(home), ask=lambda q: True, out=said.append, run=_fake_nfc_run(home),
                    units_dir=str(tmp_path / "units"), prompt=lambda q: KIT)
    monkeypatch.setattr(p, "install_services", lambda *a: None)
    monkeypatch.setattr(p, "patches", lambda: [])
    monkeypatch.setattr(p, "nfc_status", lambda: (False, []))
    p.install(["nfc"])
    assert (data / "config" / "filament-kit" / "fk_spool.cfg").exists()
    assert any("uses the spool part's macros" in s for s in said)
    assert '"' + KIT + '"' in (home / ".config" / "nfc2klipper" / "nfc2klipper.cfg").read_text()


def test_an_adopted_reader_brings_nothing(data, moon, tmp_path, monkeypatch):
    p = sw_pack.Pack(str(data), moon.url, home=str(tmp_path), ask=lambda q: True, out=lambda s: None,
                    prompt=lambda q: pytest.fail("asked for a URL it can't use"))
    monkeypatch.setattr(p, "nfc_status", lambda: (True, ["adopted"]))
    p.install(["nfc"])
    assert not (data / "config" / "filament-kit" / "fk_spool.cfg").exists()


def _reader_pack(data, moon, tmp_path, monkeypatch, answer=KIT):
    home = tmp_path / "home"
    home.mkdir()
    said, asked = [], []

    def prompt(q):
        asked.append(q)
        return answer
    p = sw_pack.Pack(str(data), moon.url, home=str(home), ask=lambda q: True, out=said.append, run=_fake_nfc_run(home),
                    units_dir=str(tmp_path / "units"), prompt=prompt)
    monkeypatch.setattr(p, "install_services", lambda *a: None)
    monkeypatch.setattr(p, "patches", lambda: [])
    p.said, p.asked, p.reader_cfg = said, asked, home / ".config" / "nfc2klipper" / "nfc2klipper.cfg"
    return p


def _left_at(p, state):
    """A checkout the pack's last run left in `state`."""
    d = Path(p.nfc_dir())
    d.mkdir(parents=True)
    (d / "nfc2klipper.cfg").write_text(UPSTREAM, encoding="utf-8")
    (d / "requirements.txt").write_text("", encoding="utf-8")
    m = p.manifest()
    m["nfc"] = {"dir": str(d), "state": state}
    p.save_manifest(m)


def test_a_reader_with_no_url_says_its_config_keeps_the_example(data, moon, tmp_path, monkeypatch):
    p = _reader_pack(data, moon, tmp_path, monkeypatch, answer="")
    monkeypatch.setattr(p, "nfc_status", lambda: (False, []))
    p.install(["nfc"])
    line = [s for s in p.said if "no inventory address" in s]
    assert len(line) == 1 and str(p.reader_cfg) in line[0] and "spoolman-url" in line[0]


def test_a_reader_with_a_url_says_nothing_about_it(data, moon, tmp_path, monkeypatch):
    p = _reader_pack(data, moon, tmp_path, monkeypatch)
    monkeypatch.setattr(p, "nfc_status", lambda: (False, []))
    p.install(["nfc"])
    assert not any("no inventory address" in s for s in p.said)


def test_finishing_a_started_install_asks_for_the_url(data, moon, tmp_path, monkeypatch):
    """It writes the reader's config, so it needs the answer as much as a first install does."""
    p = _reader_pack(data, moon, tmp_path, monkeypatch)
    _left_at(p, "started")
    monkeypatch.setattr(p, "nfc_status", lambda: (True, []))
    p.install(["nfc"])
    assert len(p.asked) == 1 and '"' + KIT + '"' in p.reader_cfg.read_text()


def test_a_reader_the_pack_finished_is_not_asked_about(data, moon, tmp_path, monkeypatch):
    p = _reader_pack(data, moon, tmp_path, monkeypatch)
    _left_at(p, "done")
    monkeypatch.setattr(p, "nfc_status", lambda: (True, []))
    p.install(["nfc"])
    assert p.asked == []


def test_a_folder_the_pack_will_not_touch_is_not_asked_about(data, moon, tmp_path, monkeypatch):
    p = _reader_pack(data, moon, tmp_path, monkeypatch)
    Path(p.nfc_dir()).mkdir(parents=True)
    p.install(["nfc"])
    assert p.asked == []


def test_a_reader_from_an_earlier_pack_gets_the_macros_its_gcode_calls(data, moon, tmp_path, monkeypatch):
    p = _reader_pack(data, moon, tmp_path, monkeypatch)
    _left_at(p, "done")
    monkeypatch.setattr(p, "nfc_status", lambda: (True, []))
    p.install(["nfc"])
    assert (data / "config" / "filament-kit" / "fk_spool.cfg").exists()


def test_a_foreign_macro_file_still_records_the_reader(data, moon, tmp_path, monkeypatch):
    """The reader is in by then: the next run mustn't think otherwise because the spool part refused."""
    p = _reader_pack(data, moon, tmp_path, monkeypatch)
    monkeypatch.setattr(p, "nfc_status", lambda: (False, []))
    (data / "config" / "filament-kit").mkdir(parents=True, exist_ok=True)
    (data / "config" / "filament-kit" / "fk_spool.cfg").write_text("# the owner's own\n")
    with pytest.raises(sw_pack.PackError):
        p.install(["nfc"])
    assert p.manifest()["nfc"]["state"] == "done"


def test_the_checks_come_before_the_question(data, moon):
    (data / "config" / "printer.cfg").unlink()
    p = _asking(data, moon, [KIT])
    with pytest.raises(sw_pack.PackError):
        p.install(["moonraker"])
    assert p.asked == []


@pytest.mark.parametrize("name", ["kit.local", "kit.example.com"])
def test_lasttag_allow_refuses_a_name(data, moon, name):
    """lasttag compares the caller's address with the list as text: a name would lock the kit out, with no word."""
    p = pack(data, moon)
    with pytest.raises(sw_pack.PackError, match="IP address"):
        p.install(["lasttag"], allow=[name])
    assert not (data / "config" / "filament-kit" / "lasttag" / "allow").exists()


def test_the_readers_gcode_records_the_spool_against_the_active_tool():
    """Only SET_ACTIVE_SPOOL would be undone by the next _SW_TOOL_CHANGED, which reads the tool table."""
    out = sw_pack.nfc_config(UPSTREAM, "tty:USB0:pn532", "", "http://localhost:7125", False)
    assert f"{sw_pack.OWN_PREFIX}TAG_SPOOL ID={{spool}}" in out and f"{sw_pack.OWN_PREFIX}SCAN_OK ID={{spool}}" in out
    assert "\nSET_ACTIVE_SPOOL" not in out


def test_the_tag_macro_is_in_the_spool_part(data, moon):
    pack(data, moon).install(["spool"])
    cfg = (data / "config" / "filament-kit" / "fk_spool.cfg").read_text()
    assert "[gcode_macro _SW_TAG_SPOOL]" in cfg


LOOKUP_LINE = sw_pack.OWN_PREFIX + "ON_SPOOL_SET"   # the line the pack asks the owner to add (an alias every pack has)


def _own_macro(moon, gcode):
    moon.objects = [*moon.objects, "gcode_macro SET_ACTIVE_SPOOL", "configfile"]
    moon.status["configfile"] = {"settings": {"gcode_macro set_active_spool": {"gcode": gcode}}}


def test_load_temp_says_when_the_printers_own_macro_will_not_trigger_it(data, moon):
    shell_command(data)
    _own_macro(moon, "SAVE_VARIABLE VARIABLE=spool VALUE={params.ID}")
    p = pack(data, moon)
    p.install(["spool", "loadtemp"])
    line = [s for s in p.said if LOOKUP_LINE in s]
    assert len(line) == 1 and "SET_ACTIVE_SPOOL" in line[0]
    assert "gcode_macro" not in (data / "config" / "printer.cfg").read_text()      # its macro is the owner's


@pytest.mark.parametrize("hook", ["_SW_ON_SPOOL_SET", "_FK_ON_SPOOL_SET"])
def test_load_temp_says_nothing_when_the_owner_added_the_hook(data, moon, hook):
    """The hook an owner added under an earlier pack's name still counts."""
    shell_command(data)
    _own_macro(moon, hook + " ID={params.ID}")
    p = pack(data, moon)
    p.install(["spool", "loadtemp"])
    assert not any(LOOKUP_LINE in s for s in p.said)


def test_load_temp_says_nothing_with_the_packs_own_macro(data, moon):
    shell_command(data)
    moon.objects = ["print_stats", "toolhead"]
    p = pack(data, moon)
    p.install(["spool", "loadtemp"])
    assert not any(LOOKUP_LINE in s for s in p.said)


def test_load_temp_alone_says_it_needs_the_spool_part(data, moon):
    shell_command(data)
    p = pack(data, moon)
    p.install(["loadtemp"])
    assert any("spool part" in s for s in p.said)


def test_a_failed_step_ends_with_one_line_and_says_to_run_install_again(tmp_path, monkeypatch, capsys):
    def boom(self, *a, **kw):
        raise subprocess.CalledProcessError(128, ["git", "clone", "-q", "https://example.invalid/x.git", "/tmp/x"])
    monkeypatch.setattr(sw_pack.Pack, "install", boom)
    assert sw_pack.main(["install", "--data", str(tmp_path), "--parts", "nfc", "--yes"]) == 1
    err = capsys.readouterr().err
    assert "error: git clone -q https://example.invalid/x.git failed (exit 128); run install again to finish" in err
    assert "Traceback" not in err


def test_set_key_handles_header_comments():
    cfg = "[moonraker] # trailing comment\nalways-send = false\n"
    assert sw_pack._set_key(cfg, "moonraker", "always-send", "true") == "[moonraker] # trailing comment\nalways-send = true\n"


def test_set_key_preserves_crlf():
    cfg = "[moonraker]\r\nalways-send = false\r\n"
    assert sw_pack._set_key(cfg, "moonraker", "always-send", "true") == "[moonraker]\r\nalways-send = true\r\n"
    inserted = sw_pack._set_key(cfg, "moonraker", "new-key", "1")
    assert inserted == "[moonraker]\r\nnew-key = 1\r\nalways-send = false\r\n"


def test_set_key_ignores_fake_headers_and_keys_inside_triple_quotes():
    cfg = (
        '[nfc]\n'
        'setting_gcode = """\n'
        '[moonraker]\n'
        'always-send = false\n'
        '"""\n'
        '[moonraker]\n'
        'always-send = false\n'
    )
    out = sw_pack._set_key(cfg, "moonraker", "always-send", "true")
    assert '"""\n[moonraker]\nalways-send = false\n"""' in out
    assert out.endswith("[moonraker]\nalways-send = true\n")


def test_set_key_appends_missing_section():
    cfg = "[nfc]\nnfc-device = \"tty:USB0:pn532\"\n"
    out = sw_pack._set_key(cfg, "moonraker", "always-send", "true")
    assert out == cfg + "[moonraker]\nalways-send = true\n"


@pytest.mark.parametrize("flag", ["--inventory", "--spoolman"])
def test_inventory_flag_and_its_earlier_name_give_the_same_url(tmp_path, monkeypatch, flag):
    got = []
    monkeypatch.setattr(sw_pack.Pack, "install", lambda self, parts, ok, unknown, dev, url, *a, **kw: got.append(url) or 0)
    monkeypatch.setattr(sw_pack.os, "geteuid", lambda: 1000, raising=False)
    assert sw_pack.main(["install", "--data", str(tmp_path), "--parts", "nfc", "--yes",
                         flag, "http://hub.example:7912"]) == 0
    assert got == ["http://hub.example:7912"]


def test_load_temp_macro_says_unknown_when_no_temperature_is_known():
    """Render _SW_SPOOL_TEMP's gcode with Klipper's Jinja delimiters, for TEMP=0 and TEMP>0."""
    import jinja2     # a printer-pack test requirement (tests/requirements.txt), so this never skips
    text = next((PACK / "cfg").glob("*load_temp.cfg")).read_text()
    section = text.split("[gcode_macro _SW_SPOOL_TEMP]")[1].split("\n\n\n")[0]
    body = "\n".join(line[2:] for line in section.split("gcode:\n", 1)[1].splitlines())
    ctx = {"printer": {"gcode_macro _SW_LOAD_LOOKUP": {"pending": 5}}}
    for temp, expect in (("0", "Spool 5: load temperature unknown"), ("230", "Spool 5: loads at 230")):
        out = jinja2.Environment("{%", "%}", "{", "}").from_string(body).render(params={"ID": "5", "TEMP": temp}, **ctx)
        assert 'RESPOND MSG="{}'.format(expect) in out
        assert ("unknown" in out) is (temp == "0")


def test_load_temp_cfg_has_the_unknown_branch():
    assert "load temperature unknown" in next((PACK / "cfg").glob("*load_temp.cfg")).read_text()
