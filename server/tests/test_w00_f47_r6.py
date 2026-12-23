"""F47, sixth round (D633): what keeps a store from being read or written is what root's own look sees, the right owner
is the program's, a command is given by root for a wrong owner alone, a run without root gives none, and no store stops
the listing of the others."""
from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import traceback
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import hostlayout, inventory_meta, safe_fs, status
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import conversion_freeze, damaged_discard as dd
from spoolwarden.import_adapters import core
from spoolwarden.profiles import statexml

pytestmark = pytest.mark.skipif(os.name == "nt", reason="owners, modes and folder descriptors are POSIX")   # every test here
AS_ROOT = os.name != "nt" and os.geteuid() == 0     # a root run: the stores belong to a user of their own
needs_root = pytest.mark.skipif(not AS_ROOT, reason="needs root")               # real users
not_root = pytest.mark.skipif(AS_ROOT, reason="what a process that is not root does")    # its own files

_SERVICE = 65534                        # the account both kinds of store belong to in the root tests
CODES = ("M20", "M14", "M19", "M03", "I02")     # the five stores
FILES = pytest.mark.parametrize("code", CODES)        # one run for each store
PRINTER = "EXAMPLE0001"                 # a made-up printer serial
GOOD = {"unit": "spools", "target": 2, "revision": 1}       # a sound shopping policy
COMMAND = re.compile(r"`(sudo chown [^`]*)`")               # the command of an advice


def _account() -> str:
    """The account that owns the stores in this run."""
    if AS_ROOT:
        return "nobody"
    import pwd
    return pwd.getpwuid(os.geteuid()).pw_name


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    top = tmp_path / "with space"       # every printed path needs its quotes
    top.mkdir()
    top.chmod(0o755)                    # whatever the umask: only root changes what stands below it in a root run
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web"), ("BACKUPS", "backups")):
        (top / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(top / folder))
    (top / "inventory").mkdir()
    monkeypatch.setattr(dd, "KEEP", top / "kept")
    monkeypatch.setattr(conversion_freeze, "_is_active", lambda unit: False)
    monkeypatch.setattr(hostlayout, "HUB_USER", _account())
    monkeypatch.setattr(hostlayout, "INVENTORY_USER", _account())
    return core.Source(top / "etc", top / "state", top / "web", top / "inventory", top / "backups")


def _reach(top: Path) -> None:
    """As root: the service user can run this Python and passes through to the folders below `top`."""
    try:
        subprocess.run([sys.executable, "-I", "-c", "import sqlite3"], user=_SERVICE, group=_SERVICE, extra_groups=[],
                       cwd="/", check=True, capture_output=True,
                       env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
    except (OSError, subprocess.SubprocessError):
        pytest.skip("this Python cannot be run by the unprivileged user")
    for folder in (top, *top.parents):
        if folder.stat().st_uid == 0 and not folder.stat().st_mode & 0o001:
            folder.chmod(folder.stat().st_mode | 0o011)


def _five(source) -> dict[str, Path]:
    """The five stores, each with one record to remove; as root they are the service user's. code -> the plan's path."""
    (source.state / "shopping-list.json").write_text(json.dumps({"inv": {"1": GOOD, "2": {"unit": "kg"}}}))
    (source.state / "inventory-recalls.json").write_text(
        json.dumps({"a": {"version": 1, "revision": 1, "rules": []}, "b": {"rules": "none"}}))
    with closing(sqlite3.connect(source.state / "inventory-preferences.sqlite3")) as db, db:
        db.execute("CREATE TABLE preferences (scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))")
        db.execute("INSERT INTO preferences VALUES ('who', 'bad', 'not json')")
    (source.state / "printers" / PRINTER).mkdir(parents=True)
    statexml.write(source.state / "printers" / PRINTER / "slotmap.json", {"slots": "A", "updated": 5.0}, mode=0o600)
    with closing(sqlite3.connect(source.inventory / "inventory-meta.db")) as db, db:
        for statement in inventory_meta._SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO meta VALUES ('format', ?)", (inventory_meta.FORMAT,))
        db.execute("INSERT INTO setting VALUES ('bad', ?)", (b"\x00",))
        db.execute(f"PRAGMA user_version={inventory_meta.USER_VERSION}")
    for folder in (source.state, source.inventory, source.state / "printers", source.state / "printers" / PRINTER):
        folder.chmod(0o700)
    paths = {code: dd._file(source, code) for code in CODES}
    paths["M03"] = source.state / "printers" / PRINTER
    for code in CODES:
        for path in _files(paths, code):
            path.chmod(0o600)
    if AS_ROOT:
        _reach(source.state)
        for folder in (source.state, source.inventory):
            for path in (folder, *folder.rglob("*")):
                os.chown(path, _SERVICE, _SERVICE)
    return paths


def _files(paths: dict[str, Path], code: str) -> list[Path]:
    if code != "M03":
        return [paths[code]]
    return [paths[code] / name for name in dd.MAP_FORMS if (paths[code] / name).is_file()]


def _list(source, paths) -> dict[str, dd.Plan]:
    """code -> its plan; every one of the five stores is listed, whatever one of them is."""
    plans = dd.survey(source)
    found = {code: p for p in plans for code in CODES if p.code == code}
    assert set(found) == set(CODES), [p.shown for p in plans]
    return found


def _sound(plans, *but: str) -> None:
    for code, plan in plans.items():
        if code not in but:
            assert plan.records and not plan.blocked and not plan.fix, (code, plan.blocked, plan.fix)


def _blocked(source, plan: dd.Plan, *said: str) -> None:
    assert not plan.records and plan.blocked and plan.advice.isprintable()
    for text in said:
        assert text in plan.fix, plan.fix
    with pytest.raises(dd.Refused, match="is not changed by this command"):
        dd.discard(plan, source)
    assert not dd.KEEP.exists()


def _run(command: str) -> None:
    """A printed command as printed, without the word this run does not need."""
    subprocess.run(["sh", "-c", command.replace("sudo ", "")], check=True, capture_output=True)


def _snapshot(top: Path, *inside: Path) -> list:
    """Name, owner, mode and size of everything below `top` but the folders `inside`."""
    return sorted((str(p), p.lstat().st_uid, p.lstat().st_mode, p.lstat().st_size) for p in top.rglob("*")
                  if not any(p == i or i in p.parents for i in inside))


# ---- owners and modes

@needs_root
@pytest.mark.parametrize("owner", [0, 1], ids=["root", "other"])
@pytest.mark.parametrize("mode", [0o600, 0o644, 0o444], ids=oct)
@FILES
def test_a_file_of_the_wrong_owner_is_blocked_and_the_command_leads_on(source, tmp_path, code, mode, owner):
    paths = _five(source)
    for path in _files(paths, code):
        os.chown(path, owner, owner)
        path.chmod(mode)
    outside = _snapshot(tmp_path, source.state, source.inventory, source.backups)
    plan = _list(source, paths)[code]
    _sound(_list(source, paths), code)
    _blocked(source, plan, f"belongs to uid {owner}, it should belong to nobody")
    commands = COMMAND.findall(plan.fix)
    if code == "M03":               # the folder above is the Hub's: words only
        assert not commands and "correct that" in plan.fix
        return
    command, = commands
    assert command == f"sudo chown -h nobody: -- {shlex.quote(str(paths[code]))}"
    _run(command)
    assert paths[code].stat().st_uid == _SERVICE
    after = _list(source, paths)[code]
    if mode == 0o444:
        _blocked(source, after, "has mode 0444, its owner needs at least 0600")
        assert not COMMAND.findall(after.fix)
        paths[code].chmod(0o600)
        after = _list(source, paths)[code]
    dd.discard(after, source)
    assert _snapshot(tmp_path, source.state, source.inventory, source.backups, dd.KEEP) == outside


@pytest.mark.parametrize("mode", [0o644, 0o444, 0o400], ids=oct)
@FILES
def test_a_files_mode_is_said_in_words(source, code, mode):
    paths = _five(source)
    for path in _files(paths, code):
        path.chmod(mode)
    plans = _list(source, paths)
    _sound(plans, code)
    if mode == 0o644:
        _sound(plans)
        return
    _blocked(source, plans[code], f"has mode {mode:04o}, its owner needs at least 0600")
    assert "`" not in plans[code].fix and ("correct that" if AS_ROOT else "look again as root") in plans[code].fix
    for path in _files(paths, code):
        path.chmod(0o600)
    dd.discard(_list(source, paths)[code], source)


@pytest.mark.parametrize("mode", [0o700, 0o750, 0o755, 0o500, 0o000], ids=oct)
@pytest.mark.parametrize("part", ["state", "inventory", "map"])
def test_a_folders_mode_is_said_in_words(source, part, mode):
    paths = _five(source)
    folder = {"state": source.state, "inventory": source.inventory, "map": paths["M03"]}[part]
    mine = {"state": ("M20", "M14", "M19", "M03"), "inventory": ("I02",), "map": ("M03",)}[part]
    folder.chmod(mode)
    try:
        plans = _list(source, paths)
        if mode & 0o700 == 0o700:
            _sound(plans)
            return
        for code in ("M20", "M19") if part == "state" else mine:
            assert not plans[code].records and plans[code].blocked and "`" not in plans[code].fix
            assert str(folder) in plans[code].fix or str(folder) in plans[code].blocked[0]
        _sound(plans, *mine)
    finally:
        folder.chmod(0o700)


@needs_root
@pytest.mark.parametrize("mode", [0o700, 0o750, 0o755], ids=oct)
@pytest.mark.parametrize("owner", [0, 1], ids=["root", "other"])
@pytest.mark.parametrize("part", ["state", "inventory"])
def test_a_folder_of_the_wrong_owner_gets_one_command_for_it(source, part, owner, mode):
    paths = _five(source)
    folder, code = (source.state, "M19") if part == "state" else (source.inventory, "I02")
    os.chown(folder, owner, owner)
    folder.chmod(mode)
    plan = _list(source, paths)[code]
    _blocked(source, plan, f"{folder} belongs to uid {owner}, it should belong to nobody")
    command, = COMMAND.findall(plan.fix)
    assert command == f"sudo chown -h nobody: -- {shlex.quote(str(folder))}"
    _run(command)
    assert folder.stat().st_uid == _SERVICE
    folder.chmod(0o700)
    _sound(_list(source, paths))


@needs_root
def test_the_folder_and_the_file_are_in_one_command_the_folder_first(source):
    paths = _five(source)
    for path in (source.inventory, paths["I02"]):
        os.chown(path, 0, 0)
    command, = COMMAND.findall(_list(source, paths)["I02"].fix)
    first, second = (f"sudo chown -h nobody: -- {shlex.quote(str(p))}" for p in (source.inventory, paths["I02"]))
    assert command == f"{first} && {second}"
    _run(command)
    _sound(_list(source, paths))


@needs_root
def test_the_inventory_belongs_to_its_own_account_not_the_hubs(source, monkeypatch):
    paths = _five(source)
    monkeypatch.setattr(hostlayout, "INVENTORY_USER", "daemon")
    plans = _list(source, paths)
    _sound(plans, "I02")
    command, = COMMAND.findall(plans["I02"].fix)
    assert command.count("chown -h daemon: ") == 2


@needs_root
@pytest.mark.parametrize("mode", [0o775, 0o757, 0o1777], ids=oct)
def test_no_command_below_a_folder_others_can_change(source, mode):
    paths = _five(source)
    os.chown(paths["M20"], 0, 0)
    source.state.parent.chmod(mode)
    plan = _list(source, paths)["M20"]
    _blocked(source, plan, "correct that")
    assert "`" not in plan.fix


@needs_root
def test_no_command_below_a_folder_of_the_account(source):
    paths = _five(source)
    os.chown(paths["M20"], 0, 0)
    os.chown(source.state.parent, _SERVICE, _SERVICE)
    assert "`" not in _list(source, paths)["M20"].fix


@needs_root
def test_a_link_put_there_before_the_command_runs_is_not_followed(source, tmp_path):
    paths = _five(source)
    os.chown(paths["M20"], 0, 0)
    command, = COMMAND.findall(_list(source, paths)["M20"].fix)
    victim = tmp_path / "victim"
    victim.write_text("root's")
    paths["M20"].unlink()
    os.symlink(victim, paths["M20"])
    _run(command)
    assert victim.stat().st_uid == 0 and paths["M20"].lstat().st_uid == _SERVICE
    assert "a link stands" in _list(source, paths)["M20"].fix


# ---- what stands in the store's place

@pytest.mark.parametrize("what", ["link", "folder", "second name"])
@FILES
def test_a_link_or_a_folder_in_the_stores_place_is_blocked_in_words(source, tmp_path, code, what):
    paths = _five(source)
    victim = tmp_path / "victim"
    victim.write_text("{}")
    target = _files(paths, code)[0]
    before = dd.survey(source)
    plan = next(p for p in before if p.code == code)
    target.unlink()
    if what == "folder":
        target.mkdir()
    else:
        (os.symlink if what == "link" else os.link)(victim, target)
    with pytest.raises(dd.Refused, match="a link stands|not a plain"):
        dd.discard(plan, source)
    plans = _list(source, paths)
    _sound(plans, code)
    _blocked(source, plans[code], "is not a plain" if what == "folder" else "a link stands")
    assert "`" not in plans[code].fix and victim.read_text() == "{}"


@FILES
def test_a_file_system_mounted_read_only_is_said_in_words(source, monkeypatch, code):
    paths = _five(source)
    real = os.statvfs
    mine = source.inventory if code == "I02" else source.state

    def statvfs(path):
        found = real(path)
        if not Path(path).is_relative_to(mine):
            return found
        values = list(found)
        values[8] |= os.ST_RDONLY
        return os.statvfs_result(values)

    monkeypatch.setattr(os, "statvfs", statvfs)
    plans = _list(source, paths)
    _blocked(source, plans[code], "mounted read-only")
    assert "`" not in plans[code].fix and "chmod" not in plans[code].fix
    if AS_ROOT and code != "I02":
        os.chown(_files(paths, code)[0], 0, 0)
        assert "`" not in _list(source, paths)[code].fix


@pytest.mark.parametrize("mode", [0o700, 0o755], ids=oct)
def test_a_folder_without_a_store_stops_nothing(source, monkeypatch, mode):
    paths = _five(source)
    paths["I02"].unlink()
    source.inventory.chmod(mode)
    if AS_ROOT:
        os.chown(source.inventory, 0, 0)
        monkeypatch.setattr(hostlayout, "HUB_USER", "no-such-account")
    assert {p.code for p in dd.survey(source)} == {"M20", "M14", "M19", "M03"}


def test_a_store_that_goes_during_the_look_is_no_error(source, monkeypatch):
    paths = _five(source)
    real = dd._look

    def gone(live, code, path):
        if code == "M20":
            paths["M20"].unlink(missing_ok=True)
        return real(live, code, path)

    monkeypatch.setattr(dd, "_look", gone)
    assert {p.code for p in dd.survey(source)} == {"M14", "M19", "M03", "I02"}


# ---- who runs it

def _as_user(uid: int, call):
    """`call`'s value in a child of this process that has given up root for `uid`."""
    reader, writer = os.pipe()
    child = os.fork()
    if not child:
        try:
            os.close(reader)
            os.setgroups([])
            os.setgid(uid)
            os.setuid(uid)
            os.write(writer, json.dumps(call()).encode())
        except BaseException:  # noqa: BLE001 - the parent shows it
            os.write(writer, json.dumps(traceback.format_exc()).encode())
        finally:
            os._exit(0)
    os.close(writer)
    with os.fdopen(reader, "rb") as handle:
        out = handle.read()
    os.waitpid(child, 0)
    return json.loads(out)


@needs_root
@pytest.mark.parametrize("uid", [_SERVICE, 1], ids=["the Hub", "another"])
def test_a_run_without_root_gives_no_command(source, monkeypatch, uid):
    paths = _five(source)
    monkeypatch.setattr(dd, "allowed", lambda code, path: None)    # the run's mode record is root's alone here
    for folder in (source.state, source.state / "printers", paths["M03"], source.inventory):
        folder.chmod(0o755)
    for code in CODES:
        for path in _files(paths, code):
            path.chmod(0o644)
    paths["M20"].chmod(0o600)
    os.chown(paths["M20"], 0, 0)

    found = _as_user(uid, lambda: [[p.code, p.fix, len(p.records), p.advice] for p in dd.survey(source)])
    assert isinstance(found, list), found
    plans = {code: (fix, records, advice) for code, fix, records, advice in found}
    assert set(plans) == set(CODES)
    for fix, records, advice in plans.values():     # only a blocked store's advice is ever shown
        assert records or not ("`" in advice or "chmod" in advice or "chown" in advice)
    assert "look again as root" in plans["M20"][0] and not plans["M20"][1]
    for code in ("M14", "M19", "M03", "I02"):       # another user changes nothing anyway: the Hub's records show
        assert not plans[code][0] and plans[code][1] == 1, (code, plans[code])


def _checks(source, monkeypatch) -> list:
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    return list(status.damaged_rows())


def test_the_checks_name_a_store_that_could_not_be_looked_into_and_count_the_rest(source, monkeypatch):
    paths = _five(source)
    paths["M20"].unlink()
    paths["M20"].mkdir()
    rows = _checks(source, monkeypatch)
    text = [f"{row.text} {row.fix or ''}" for row in rows]
    assert "could not be looked for" in text[0] and str(paths["M20"]) in text[0]
    assert any("4 damaged records" in t for t in text)
    assert len({row.key for row in rows}) == len(rows)


# ---- names and texts

@pytest.mark.parametrize("name", [b"\x1b[2J\r\nforged\x07", b"not-\xff-utf8"], ids=["control", "not utf-8"])
def test_a_folders_name_is_escaped_wherever_it_is_shown(source, monkeypatch, name):
    _five(source)
    folder = source.state / "printers" / os.fsdecode(name)
    folder.mkdir(mode=0o700)
    (folder / "slotmap.json").write_text("nonsense")
    if AS_ROOT:
        os.chown(folder, _SERVICE, _SERVICE)
        os.chown(folder / "slotmap.json", 0, 0)
    else:
        (folder / "slotmap.json").chmod(0o400)
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")      # strict, as a terminal
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr("spoolwarden.cli.context._confirm", lambda *a, **kw: 3)
    assert cmd_datastore._handle_discard_damaged(type("Args", (), {"yes": False})()) == 3
    out.flush()
    shown = out.buffer.getvalue().decode()
    rows = _checks(source, monkeypatch)
    everything = shown + "".join(f"{row.text}{row.fix or ''}" for row in rows)
    assert all(c.isprintable() or c == "\n" for c in everything)
    assert "forged\n" not in shown


def test_a_text_of_the_reading_process_is_no_command(source, monkeypatch):
    paths = _five(source)
    sent = json.dumps({"refused": "run `sudo rm -rf /`", "size": 0})
    monkeypatch.setattr(dd, "CHILD", f"import sys\nsys.stdin.buffer.readline(); print({sent!r}, flush=True)")
    monkeypatch.setattr(dd, "_apart", lambda path: True)
    plans = _list(source, paths)
    assert "`" not in plans["M19"].blocked[0] and not plans["M19"].fix and "run this command again" in plans["M19"].advice
    _sound(plans, "M19", "I02")


@pytest.mark.parametrize("step, answer", [("list", '{"plans": [], "size": 1}x'), ("list", '{"refused": "no", "size": 1}x'),
                                          ("copy", '{"refused": "no", "size": 1}x'),
                                          ("done", '{"done": true, "size": 1}x')])
def test_bytes_after_an_answer_that_has_none_are_refused(source, monkeypatch, step, answer):
    paths = _five(source)
    plan = _list(source, paths)["M19"]
    monkeypatch.setattr(dd, "_written", lambda held, path: None)        # the process here holds no lock
    lines = ['{"copy": true, "size": 0}', answer] if step == "done" else [answer]
    script = "import sys\n" + "".join("sys.stdin.buffer.readline(); "
                                      f"sys.stdout.write({line + ('' if line.endswith('x') else chr(10))!r}); "
                                      "sys.stdout.flush()\n" for line in lines)
    script = script.replace("}x'", "}\\nx'")        # the byte belongs after the line
    monkeypatch.setattr(dd, "CHILD", script)
    monkeypatch.setattr(dd, "_apart", lambda path: True)
    if step == "list":
        assert "cannot be used" in _list(source, paths)["M19"].blocked[0]
    else:
        with pytest.raises(dd.Refused, match="cannot be used"):
            dd.discard(plan, source)
