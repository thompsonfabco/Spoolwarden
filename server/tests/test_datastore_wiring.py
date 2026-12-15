"""DB-01-T02 T02-5 part 1 (B): the wiring of the database mode record. The shared root function runs first
(A12-8); the transition lock is handed down to named root children (A12-12); the boot check unit and its ordering
(4.1, AT02-15 static part); the remote drop-in (A12-17, AT02-22); an update from one T02 build to the next under the
updater's lock (AT02-18, simulated); the restore and migrate_finish entries write the record first (AT02-19).
The boot cases of AT02-15 and the real update of AT02-18 run in T02-6 (marked there)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from spoolwarden import apply, datastore_mode as dm, hostlayout
from spoolwarden.apply import executor as apply_executor
from spoolwarden.apply.plan import Action

pytestmark = pytest.mark.datastore_record   # these tests point record_path() at their own folder (plan 4.9 opt-out)
POSIX = os.name != "nt"                     # the record writer, the locks and install.sh exist only on the Linux Hub
posix_only = pytest.mark.skipif(not POSIX, reason="the Windows Hub has no record writer and no install.sh")  # marks
ROOT = Path(__file__).resolve().parents[2]  # the repository
UNITS = ROOT / "install" / "systemd"        # the shipped unit files
INSTALL_SH = ROOT / "install" / "install.sh"    # the installer
SERVER = ROOT / "server"                    # the folder that holds the spoolwarden package, for child processes
WRITERS = ("filament-kit.service", "filament-kit-web.service", "filament-kit-inventory.service",
           "filament-kit-moonraker-inventory.service", "filament-kit-station.service", "filament-kit-setup@.service",
           "filament-kit-setup-job@.service", "filament-kit-backup.service", "filament-kit-build.service",
           "filament-kit-db-maint.service", "filament-kit-egress.service", "filament-kit-ldap-sync.service",
           "filament-kit-library.service", "filament-kit-update.service", "filament-kit-station-ota.service",
           "filament-kit-station-pair.service")    # the writer services of plan 4.1


@pytest.fixture
def rec_dir(tmp_path, monkeypatch):
    d = tmp_path / "authority"
    monkeypatch.setattr(dm, "record_path", lambda: d / dm.RECORD_NAME)
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setattr(dm, "seal_roots", lambda: (etc, tmp_path / "inv"))
    monkeypatch.delenv(dm.TRANSITION_FD_ENV, raising=False)
    dm.forget_cache()
    yield d
    dm.forget_cache()


def _enterprise_installed(tmp_path: Path) -> None:
    """database.xml present: a MIGRATING record is this installation's own, not a leftover (is_leftover_record)."""
    (tmp_path / "etc" / "enterprise").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc" / "enterprise" / "database.xml").write_text("<database/>", encoding="utf-8")


def _unit(name: str) -> dict[str, list[str]]:
    """section -> 'Key=value' lines of a unit file."""
    out: dict[str, list[str]] = {}
    section = ""
    for line in (UNITS / name).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        out.setdefault(section, []).append(line)
    return out


def _values(unit: dict[str, list[str]], section: str, key: str) -> list[str]:
    return [v for line in unit.get(section, []) if line.startswith(key + "=")
            for v in line.split("=", 1)[1].split()]


# ---------------------------------------------------------------- the boot check unit (4.1, AT02-15 static part)

def test_the_check_unit_is_a_root_oneshot_after_postgresql_before_the_writers_only():
    u = _unit(hostlayout.DATASTORE_CHECK_UNIT)
    assert "Type=oneshot" in u["Service"] and "RemainAfterExit=yes" in u["Service"]
    assert not _values(u, "Service", "User")                             # root
    assert _values(u, "Service", "ExecStart")[-2:] == ["datastore", "check-start"]
    assert _values(u, "Install", "WantedBy") == ["multi-user.target"]
    assert _values(u, "Unit", "After") == ["postgresql.service"]
    assert not _values(u, "Unit", "Wants") and "network-online.target" not in str(u)   # only in the remote drop-in
    before = _values(u, "Unit", "Before")
    assert not [b for b in before if b.endswith((".socket", ".path", ".timer", ".target"))]   # no cycle
    assert set(before) == {w for w in WRITERS if "@" not in w}           # templates order themselves (After=)


def test_every_writer_wants_the_check_and_none_is_before_it():
    for w in WRITERS:
        u = _unit(w)
        assert hostlayout.DATASTORE_CHECK_UNIT in _values(u, "Unit", "Wants"), w
        assert hostlayout.DATASTORE_CHECK_UNIT in _values(u, "Unit", "After"), w
        assert hostlayout.DATASTORE_CHECK_UNIT not in _values(u, "Unit", "Before"), w


def test_the_services_behind_every_timer_and_path_unit_are_writers():
    for f in sorted(UNITS.glob("*.timer")) + sorted(UNITS.glob("*.path")):
        target = _values(_unit(f.name), f.suffix.strip(".").capitalize(), "Unit") or [f.stem + ".service"]
        assert target[0] in WRITERS, f.name
    for f in UNITS.glob("*.socket"):
        assert f.stem + "@.service" in WRITERS


@pytest.mark.skipif(not (POSIX and shutil.which("systemd-analyze")), reason="needs systemd-analyze (Linux)")
def test_systemd_analyze_finds_no_ordering_cycle(tmp_path):
    """AT02-15 (static part): `systemd-analyze verify` over every shipped unit reports no ordering cycle. Missing
    program paths on a test box are reported too and are not what this checks; the boot cases are T02-6's."""
    for f in UNITS.iterdir():
        shutil.copy(f, tmp_path / f.name)
    units = [str(p) for p in sorted(tmp_path.iterdir()) if "@" not in p.name]
    r = subprocess.run(["systemd-analyze", "verify", "--man=no", *units], capture_output=True, text=True,
                       timeout=120)
    out = (r.stdout + r.stderr).lower()
    assert "cycle" not in out, out[-2000:]


def test_the_plan_installs_and_enables_the_check_before_any_writer_starts():
    acts = [(a.kind, a.arg) for a in apply.plan({})]
    kinds = [k for k, _ in acts]
    assert ("install_unit", hostlayout.DATASTORE_CHECK_UNIT) in acts
    assert acts.index(("install_unit", hostlayout.DATASTORE_CHECK_UNIT)) < kinds.index("daemon_reload")
    enable_check = kinds.index("datastore_check_enable")
    assert kinds.index("daemon_reload") < enable_check < kinds.index("enable")


def test_the_check_unit_is_enabled_not_started_by_the_apply(tmp_path):
    seen = []
    ex = apply._Exec(seen.append, tmp_path, tmp_path / "root")
    ex.dry = False
    apply_executor._step(ex, Action("datastore_check_enable", None))
    if POSIX:
        assert seen == [["systemctl", "enable", hostlayout.DATASTORE_CHECK_UNIT]]
    from spoolwarden.apply import systemd_units
    assert hostlayout.DATASTORE_CHECK_UNIT in systemd_units._HINTS["datastore_check_enable"]


# ---------------------------------------------------------------- the remote drop-in (A12-17, AT02-22)

def test_the_check_unit_waits_for_the_network_only_with_a_remote_database(tmp_path):
    from spoolwarden.apply import systemd_units
    from spoolwarden.enterprise.store import remote
    (path, text), = remote.render_check_remote_dropin({"mode": "remote"}).items()
    assert path == Path(systemd_units.DATASTORE_CHECK_REMOTE_DROPIN)
    assert "[Unit]\nWants=network-online.target\nAfter=network-online.target\n" in text and "[Service]" not in text
    ex = apply._Exec(lambda cmd: None, tmp_path, tmp_path / "root")
    ex.dry = False
    drop = tmp_path / "root" / systemd_units.DATASTORE_CHECK_REMOTE_DROPIN.lstrip("/")
    systemd_units._write_enterprise_db_dropins(ex, on=True, local=False, remote_dropins={path: text})
    assert drop.read_text(encoding="utf-8") == text
    systemd_units._write_enterprise_db_dropins(ex, on=True, local=True, major=17)      # remote -> local: removed
    assert not drop.exists()
    systemd_units._write_enterprise_db_dropins(ex, on=True, local=False, remote_dropins={path: text})
    systemd_units._write_enterprise_db_dropins(ex, on=False)                          # Enterprise off: removed
    assert not drop.exists()


def test_the_apply_adds_the_check_drop_in_to_the_remote_ones():
    src = (SERVER / "spoolwarden" / "apply" / "executor.py").read_text(encoding="utf-8")
    i = src.index("remote_dropins = store_remote.render_remote_dropins(eff_cfg)")
    assert "render_check_remote_dropin" in src[i:i + 400]


# ---------------------------------------------------------------- modules apply holds the lock (A12-12)

@posix_only
def test_modules_apply_holds_the_transition_lock_and_refuses_during_migrating(rec_dir, tmp_path, monkeypatch):
    held = []

    def step(ex, a):
        try:
            dm._take_lock_at(apply_executor._under(ex.root, str(dm.record_path()))).release()
            held.append(False)
        except dm.TransitionBusy:
            held.append(True)
    monkeypatch.setattr(apply_executor, "_step", step)
    root = tmp_path / "sysroot"
    root.mkdir()
    monkeypatch.setattr(apply_executor._Exec, "__init__", _exec_init(False))
    apply_executor.execute([Action("datastore_record", None)], run=lambda c: None, resources=tmp_path, root=root)
    assert held == [True]
    rec = apply_executor._under(root, str(dm.record_path()))
    _enterprise_installed(tmp_path)
    dm.write_record(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.HOME, generation=2), rec)
    with pytest.raises(apply_executor.ApplyError, match="migration"):
        apply_executor.execute([Action("datastore_record", None)], run=lambda c: None, resources=tmp_path, root=root)
    assert held == [True]                                                # nothing ran
    monkeypatch.setattr(apply_executor._Exec, "__init__", _exec_init(True))
    apply_executor.execute([Action("datastore_record", None)], run=lambda c: None, resources=tmp_path, root=root)
    assert held == [True, False]                                         # a dry run takes no lock


def _exec_init(dry: bool):
    real = apply_executor._Exec.__init__

    def init(self, *a, **kw):
        real(self, *a, **kw)
        self.dry = dry
    return init


# ---------------------------------------------------------------- the updater hands the lock down (AT02-18)

CHECK_CHILD = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from spoolwarden import datastore_mode as dm
d = Path(sys.argv[2])
dm.record_path = lambda: d / dm.RECORD_NAME
try:
    lock = dm.take_transition_lock()
    print(json.dumps({"got": True, "inherited": lock.inherited}))
except dm.TransitionBusy:
    print(json.dumps({"got": False}))
"""    # a root child that takes the transition lock the way `modules apply` does


@posix_only
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_an_update_hands_the_lock_to_install_sh_and_its_apply(rec_dir, tmp_path, monkeypatch):
    """AT02-18, simulated: the updater holds the lock while install.sh runs; install.sh and its `modules apply`
    inherit it (nothing refuses itself); another process is refused meanwhile; no other command gets it."""
    import json
    from spoolwarden import updates
    out = tmp_path / "out"
    script = tmp_path / "release" / "install.sh"
    script.parent.mkdir()
    script.write_text(textwrap.dedent(f"""\
        set -e
        fd="${{{dm.TRANSITION_FD_ENV}:-}}"
        echo "fd=$fd" > {out}
        [ -n "$fd" ] && [ -e /proc/$$/fd/$fd ] && echo open >> {out}
        {sys.executable} -c '{CHECK_CHILD}' {SERVER} {rec_dir} >> {out}
        env -u {dm.TRANSITION_FD_ENV} {sys.executable} -c '{CHECK_CHILD}' {SERVER} {rec_dir} {{fd}}>&- >> {out}
        """), encoding="utf-8")
    monkeypatch.setattr(updates.release, "verify_dir", lambda d, v: tmp_path / "tarball")
    monkeypatch.setattr(updates.release, "extract", lambda t, v, w: script.parent)
    monkeypatch.setattr(updates, "store", lambda: tmp_path / "store")
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    others = []

    def run(cmd):
        if cmd[0] == "bash":
            return updates.default_run(cmd)
        others.append(updates._HAND_DOWN[:])
        return 0
    assert updates._install({}, "9.9.9", run) is True
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] != "fd=" and lines[1] == "open"
    assert json.loads(lines[2]) == {"got": True, "inherited": True}      # `modules apply` inherits it
    assert json.loads(lines[3]) == {"got": False}                         # anyone else is refused meanwhile
    assert updates._HAND_DOWN == [] and all(h == [] for h in others)
    with dm.transition_lock() as again:                                   # released once the update is over
        assert not again.inherited


@posix_only
def test_the_updater_refuses_while_a_migration_has_the_installation(rec_dir, tmp_path, monkeypatch, capsys):
    from spoolwarden import updates
    _enterprise_installed(tmp_path)
    dm.ensure_folder()
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT, generation=3))
    monkeypatch.setattr(updates.release, "verify_dir", lambda d, v: tmp_path / "tarball")
    monkeypatch.setattr(updates, "store", lambda: tmp_path / "store")
    ran = []
    assert updates._install({}, "9.9.9", lambda cmd: ran.append(cmd) or 0) is False
    assert ran == [] and "migration" in capsys.readouterr().err


# ---------------------------------------------------------------- install.sh (A12-8, A12-12, AT02-19)

def _sh() -> str:
    return INSTALL_SH.read_text(encoding="utf-8")


def _function(name: str) -> str:
    src = _sh()
    start = src.index(f"{name}() {{")
    return src[start:src.index("\n}\n", start) + 3]


def test_install_sh_writes_the_record_before_any_guarded_write():
    lines = _sh().splitlines()

    def at(text, exact=False):
        (i,) = [n for n, ln in enumerate(lines) if not ln.lstrip().startswith("#")
                and (ln.strip() == text if exact else text in ln)]
        return i
    lock = at("take_transition_lock                  ")
    record = at('"$VENV/bin/filament-kit" datastore establish')
    assert at('install -m 755 "$RES/spoolwarden-cli.sh" /usr/local/bin/spoolwarden') < record   # S2: `clear` exists
    assert lock < at("install_program", exact=True) < record < at("library adopt") < at("spoolwarden.firstrun new")
    assert record < at("exec /usr/local/bin/spoolwarden restore --yes \"$RESTORE\"")
    assert "|| die" in lines[record]


def test_install_sh_shows_a_refusal_with_its_reason():
    """The child's own error (a refusal with its reason) reaches the terminal: nothing captures or hides it, and the
    note after it points at it instead of standing alone."""
    for cmd in ("library adopt", "spoolwarden.firstrun new"):
        (line,) = [ln for ln in _sh().splitlines() if cmd in ln and not ln.lstrip().startswith("#")]
        assert "{TL_FD}>&-" in line and "2>" not in line and "$(" not in line and "the reason is above" in line


def test_install_sh_hands_the_lock_only_to_the_named_root_children():
    src = _sh()
    named = [ln.strip() for ln in src.splitlines() if "SPOOLWARDEN_TRANSITION_LOCK_FD=$TL_FD" in ln]
    assert any("update-migrate run" in ln for ln in named)
    assert any(ln.endswith("modules apply || exit 1") for ln in named)
    assert "export SPOOLWARDEN_TRANSITION_LOCK_FD=$TL_FD" in named[-1]
    assert src.splitlines()[-1] == "exec /usr/local/bin/spoolwarden modules apply"
    after = src[src.index("take_transition_lock                  "):]
    for ln in after.splitlines():
        if "runuser -u" in ln and not ln.lstrip().startswith("#"):
            assert "{TL_FD}>&-" in ln, ln                                 # service-account children never hold it
    i = src.index("exec /usr/local/bin/spoolwarden restore --yes --password-file")
    assert "exec {TL_FD}>&-" in src[src.rindex("if [ -n \"${RESTORE:-}\" ]", 0, i):i]


@posix_only
@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("flock")), reason="needs bash and flock")
@pytest.mark.parametrize("case", ["own", "handed_down", "busy", "migrating", "migrating_leftover"])
def test_install_sh_takes_or_inherits_the_lock_without_waiting(tmp_path, case):
    """install.sh's take_transition_lock: its own lock; the updater's handed down; refused at once when another
    holds it; refused when the record says MIGRATING with Enterprise installed; a leftover MIGRATING record (no
    database.xml) is left to `datastore establish`, which refuses it with its `clear` command (review 240 S1)."""
    auth = tmp_path / "authority"
    auth.mkdir()
    lock = auth / "transition.lock"
    lock.touch(mode=0o600)
    etc = tmp_path / "etc"
    if case == "migrating":
        (etc / "enterprise").mkdir(parents=True)
        (etc / "enterprise" / "database.xml").write_text("<database/>", encoding="utf-8")
    if case.startswith("migrating"):
        (auth / "datastore-mode.xml").write_text("<datastore-mode><mode>MIGRATING</mode></datastore-mode>",
                                                 encoding="utf-8")
    body = (f"die() {{ echo \"DIE $*\"; exit 1; }}\nAUTHORITY_DIR={auth}\nETC={etc}\nTL_FD=\"\"\n"
            + _function("take_transition_lock") + "take_transition_lock\necho \"TL_FD=$TL_FD\"\n"
            "[ -z \"$SPOOLWARDEN_TRANSITION_LOCK_FD\" ] && echo unset\n")
    fd = os.open(lock, os.O_RDWR)
    try:
        env = {k: v for k, v in os.environ.items() if k != dm.TRANSITION_FD_ENV}
        kw = {}
        if case in ("handed_down", "busy"):
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if case == "handed_down":
            env[dm.TRANSITION_FD_ENV] = str(fd)
            kw["pass_fds"] = (fd,)
        r = subprocess.run(["bash", "-c", body], capture_output=True, text=True, env=env, timeout=30, **kw)
    finally:
        os.close(fd)
    if case in ("own", "migrating_leftover"):
        assert r.returncode == 0 and re.search(r"TL_FD=\d+", r.stdout) and "unset" in r.stdout
    elif case == "handed_down":
        assert r.returncode == 0 and f"TL_FD={fd}" in r.stdout and "unset" in r.stdout
    elif case == "busy":
        assert r.returncode == 1 and "holds the transition lock" in r.stdout
    else:
        assert r.returncode == 1 and "MIGRATING" in r.stdout


# ---------------------------------------------------------------- the root entries write the record first (AT02-19)

@posix_only
def test_update_migrate_run_writes_the_record_first_and_shows_a_refusal(rec_dir, monkeypatch, capsys):
    from spoolwarden import cli, update_migration as um
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    seen = []
    monkeypatch.setattr(um, "run", lambda flags: seen.append(dm.read_mode().mode))
    assert cli.main(["update-migrate", "run"]) == 0
    assert seen == [dm.HOME]                                              # written before the update's steps ran
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.ENTERPRISE_PG, generation=2))
    dm.forget_cache()
    assert cli.main(["update-migrate", "run"]) == 1 and seen == [dm.HOME]
    err = capsys.readouterr().err
    assert "the update was refused" in err and "datastore clear" in err


@posix_only
def test_update_migrate_recover_writes_the_record_but_a_leftover_does_not_stop_it(rec_dir, monkeypatch):
    from spoolwarden import cli, update_migration as um
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    seen = []
    monkeypatch.setattr(um, "recover", lambda: seen.append(dm.read_mode().mode))
    assert cli.main(["update-migrate", "recover"]) == 0 and seen == [dm.HOME]
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.ENTERPRISE_PG, generation=2))
    assert cli.main(["update-migrate", "recover"]) == 0 and seen == [dm.HOME, dm.ENTERPRISE_PG]


@posix_only
def test_datastore_establish_writes_a_missing_record_and_refuses_a_leftover(rec_dir, monkeypatch, capsys):
    from spoolwarden import cli
    from spoolwarden.cli import context
    monkeypatch.setattr(context, "_require_root", lambda: True)
    assert cli.main(["datastore", "establish"]) == 0 and dm.read_mode().mode == dm.HOME
    assert "HOME written" in capsys.readouterr().out
    assert cli.main(["datastore", "establish"]) == 0                      # kept, nothing printed
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.HOME, generation=2))
    assert cli.main(["datastore", "establish"]) == 1
    assert "the install was refused" in capsys.readouterr().err


@posix_only
def test_the_restore_entry_writes_the_record_first(rec_dir, monkeypatch, capsys):
    from spoolwarden import cli
    from spoolwarden.cli import cmd_backup
    seen = []
    monkeypatch.setattr(cmd_backup, "_is_root", lambda: True)
    monkeypatch.setattr(cmd_backup, "cmd_restore", lambda *a, **kw: seen.append(dm.read_mode().mode) or 0)
    monkeypatch.setattr("spoolwarden.cli.context._require_root", lambda: True)
    assert cli.main(["restore", "--yes", str(rec_dir.parent / "b.zip")]) == 0 and seen == [dm.HOME]
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.ENTERPRISE_PG, generation=2))
    dm.forget_cache()
    assert cli.main(["restore", "--yes", str(rec_dir.parent / "b.zip")]) == 1 and seen == [dm.HOME]
    assert "the restore was refused" in capsys.readouterr().err


def test_a_state_refusal_falls_back_to_the_reasons_action():
    assert dm.ModeState(dm.HOME, "record_missing").refusal().action == dm.ACTIONS["record_missing"]


# ---------------------------------------------------------------- review 240 (M1, S3, S4)

def test_uninstall_removes_the_check_unit(capsys):
    """M1: the check unit belongs to no module; `modules units` (what uninstall.sh disables and deletes) and the
    script's own fallback list both name it."""
    from spoolwarden.cli import cmd_features
    assert cmd_features.cmd_modules_units() == 0
    assert hostlayout.DATASTORE_CHECK_UNIT in capsys.readouterr().out.split()
    fallback = next(ln for ln in (ROOT / "install" / "uninstall.sh").read_text(encoding="utf-8").splitlines()
                    if "filament-kit-inventory.service" in ln and "UNITS=" in ln)
    assert hostlayout.DATASTORE_CHECK_UNIT in fallback.split('"')[1].split()


def test_a_busy_transition_lock_says_to_wait_not_to_restart_the_check():
    e = dm.TransitionBusy()
    assert e.reason == "migrating" and e.action == dm.BUSY_ACTION and "restart" not in e.action


def test_the_check_unit_has_a_start_timeout():
    assert _values(_unit(hostlayout.DATASTORE_CHECK_UNIT), "Service", "TimeoutStartSec") == ["90"]
