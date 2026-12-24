"""Boot ordering, transition locks and datastore record writes during installation, update and restore."""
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

pytestmark = pytest.mark.datastore_record   # these tests point record_path() at their own folder
POSIX = os.name != "nt"                     # the record writer, the locks and install.sh exist only on the Linux Hub
posix_only = pytest.mark.skipif(not POSIX, reason="the Windows Hub has no record writer and no install.sh")  # marks
ROOT = Path(__file__).resolve().parents[2]  # the repository
UNITS = ROOT / "install" / "systemd"        # the shipped unit files
INSTALL_SH = ROOT / "install" / "install.sh"    # the installer
SERVER = ROOT / "server"                    # the folder that holds the spoolwarden package, for child processes
# Services behind timers/paths that do not write to a datastore (not ordered after datastore-check).
NON_WRITER_TIMERS = frozenset({hostlayout.ARCHIVE_EXPIRE_TIMER})
# Services that write to a store, including the templates that run on demand.
WRITERS = (hostlayout.HUB_UNIT, hostlayout.WEB_UNIT, hostlayout.INVENTORY_UNIT,
           hostlayout.MOONRAKER_INVENTORY_UNIT, hostlayout.STATION_UNIT, hostlayout.SETUP_TEMPLATE_UNIT,
           hostlayout.SETUP_JOB_TEMPLATE_UNIT, hostlayout.BACKUP_UNIT, hostlayout.BUILD_UNIT,
           hostlayout.DB_MAINT_UNIT, hostlayout.EGRESS_UNIT, hostlayout.LDAP_SYNC_UNIT,
           hostlayout.LIBRARY_UNIT, hostlayout.UPDATE_UNIT, hostlayout.STATION_OTA_UNIT,
           hostlayout.STATION_PAIR_UNIT)


@pytest.fixture
def rec_dir(tmp_path, monkeypatch):
    d = tmp_path / "authority"
    monkeypatch.setattr(dm, "record_path", lambda: d / dm.RECORD_NAME)
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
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


# ---------------------------------------------------------------- the boot check unit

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
        if f.name in NON_WRITER_TIMERS:
            continue
        target = _values(_unit(f.name), f.suffix.strip(".").capitalize(), "Unit") or [f.stem + ".service"]
        assert target[0] in WRITERS, f.name
    for f in UNITS.glob("*.socket"):
        assert f.stem + "@.service" in WRITERS


@pytest.mark.skipif(not (POSIX and shutil.which("systemd-analyze")), reason="needs systemd-analyze (Linux)")
def test_systemd_analyze_finds_no_ordering_cycle(tmp_path):
    """`systemd-analyze verify` over every shipped unit reports no ordering cycle. Missing
    program paths on a test box are reported too and are not what this checks."""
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


# ---------------------------------------------------------------- the remote drop-in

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


# ---------------------------------------------------------------- modules apply holds the lock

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


# ---------------------------------------------------------------- the updater hands the lock down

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


TWICE_CHILD = r"""
import json, os, subprocess, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from spoolwarden import apply, config, datastore_mode as dm, moved_store
from spoolwarden.cli import context
d = Path(sys.argv[2])
dm.record_path = lambda: d / dm.RECORD_NAME
dm.read_mode = lambda path=None: dm.ModeState(dm.ENTERPRISE_PG)
reads = []    # the settings reads: the first finds the schema behind
def load():
    reads.append(1)
    if len(reads) == 1:
        raise moved_store.Unreachable("older than required")
    return {}
got = []    # per apply: whether it ran under the handed-down lock
def execute(actions, **_kw):    # takes and lets go of the lock as the executor does
    lock = dm.apply_transition_lock(dm.record_path())
    got.append(lock.inherited)
    lock.release()
config.load, apply.execute, apply.plan = load, execute, lambda cfg: []
context._plan_after_migration()
execute([])
other = subprocess.run([sys.executable, "-c", sys.argv[3], sys.argv[1], sys.argv[2]], capture_output=True, text=True,
                       env={k: v for k, v in os.environ.items() if k != dm.TRANSITION_FD_ENV})
print(json.dumps({"got": got, "other": json.loads(other.stdout)}))
"""    # `modules apply` behind a migration as a root child, then a process that was handed nothing


@posix_only
def test_both_applies_behind_a_migration_run_under_the_handed_down_lock(rec_dir):
    import json
    held = dm.take_transition_lock()    # the updater's
    try:
        env, passed = held.child_args()
        out = subprocess.run([sys.executable, "-c", TWICE_CHILD, str(SERVER), str(rec_dir), CHECK_CHILD],
                             capture_output=True, text=True, env=env, pass_fds=passed, timeout=60)
        assert out.returncode == 0, out.stderr
        assert json.loads(out.stdout.splitlines()[-1]) == {"got": [True, True], "other": {"got": False}}
    finally:
        held.release()


def _make_release_tarball(path: Path, version: str = "9.9.9") -> Path:
    """Write a minimal readable release tarball declaring ENTERPRISE_PG support for updates._mode_unfit_text."""
    import io
    import tarfile
    payload = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
               b'<schema version="80" compatible_from="4" datastore_capability="1" datastore_modes="ENTERPRISE_PG"/>')
    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo(name=f"spoolwarden-{version}/schema.xml")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return path


@posix_only
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_an_update_hands_the_lock_to_install_sh_and_its_apply(rec_dir, tmp_path, monkeypatch):
    """Simulate an update. The updater holds the lock while install.sh runs; install.sh and its `modules apply`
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
    tarball = _make_release_tarball(tmp_path / "tarball")
    monkeypatch.setattr(updates.release, "verify_dir", lambda d, v: tarball)
    monkeypatch.setattr(updates.release, "extract", lambda t, v, w: script.parent)
    monkeypatch.setattr(updates, "store", lambda: tmp_path / "store")
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setattr(updates, "_units", lambda cfg: ([], []))
    assert updates._install({}, "9.9.9", updates.default_run) is True
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] != "fd=" and lines[1] == "open"
    assert json.loads(lines[2]) == {"got": True, "inherited": True}      # `modules apply` inherits it
    assert json.loads(lines[3]) == {"got": False}                         # anyone else is refused meanwhile
    assert dm.TRANSITION_FD_ENV not in os.environ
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


# ---------------------------------------------------------------- install.sh

def _sh() -> str:
    return INSTALL_SH.read_text(encoding="utf-8")


def test_install_sh_writes_the_record_before_any_guarded_write():
    lines = _sh().splitlines()

    def at(text, exact=False):
        (i,) = [n for n, ln in enumerate(lines) if not ln.lstrip().startswith("#")
                and (ln.strip() == text if exact else text in ln)]
        return i
    lock = at("request_phase gate", exact=True)
    record = at('"$VENV/bin/spoolwarden" datastore establish')
    assert at('install -m 755 "$RES/spoolwarden-cli.sh" /usr/local/bin/spoolwarden') < record   # `clear` exists
    assert lock < at("install_program", exact=True) < record < at("library adopt") < at("spoolwarden.firstrun new")
    restores = [n for n, ln in enumerate(lines) if not ln.lstrip().startswith("#")
                and ln.strip() == 'request_phase restore "$RESTORE" ${WITH_HOST_FILES:+--with-host-files}']
    assert len(restores) == 2 and all(record < n for n in restores)
    assert "|| die" in lines[record]


def test_install_sh_shows_a_refusal_with_its_reason():
    """The child's own error (a refusal with its reason) reaches the terminal: nothing captures or hides it, and the
    note after it points at it instead of standing alone."""
    for cmd in ("library adopt", "spoolwarden.firstrun new"):
        (line,) = [ln for ln in _sh().splitlines() if cmd in ln and not ln.lstrip().startswith("#")]
        assert "2>" not in line and "$(" not in line and "the reason is above" in line
        assert "SPOOLWARDEN_TRANSITION_LOCK_FD" not in line


def test_install_sh_hands_the_lock_only_to_the_named_root_children():
    src = _sh()
    before, rest = src.split("\n# BEGIN INSTALLER OWNER\n")
    owner, after = rest.split("\n# END INSTALLER OWNER\n")
    assert "SPOOLWARDEN_TRANSITION_LOCK_FD" not in before + after
    assert "runuser -u" in after and "9>&-" not in before + after
    assert owner.count("pass_fds=(fd,)") == 1
    assert owner.count("if named(fd,") == 3
    assert 'named(fd, ["update-migrate", "run", *migration_flags(fields[1:])])' in owner
    assert 'named(fd, ["modules", "apply", *(["--no-pair"] if setup else [])])' in owner
    assert 'named(fd, ["enterprise", "key-import", fields[1]])' in owner
    assert owner.index("os.close(fd)", owner.index('if terminal[0] == "restore":')) < owner.index('argv = [cli, "restore"')
    assert owner.index("os.environ[declaration] = str(fd)") < owner.index('argv = [cli, "modules", "apply"]')
    assert owner.index("bootstrap(fd, parent, source)") < owner.index("os.execv(\"/bin/bash\"")
    assert 'require(declaration not in os.environ and not aliases()' in owner


def _owner_functions():
    return _sh().split("<<'PY_OWNER' || :\n", 1)[1].split("\nfd = inherited_lock()\n", 1)[0]


@posix_only
@pytest.mark.parametrize("child, left", [("os._exit(0)", False), ("time.sleep(30)", True)])
def test_installer_takes_an_ended_child_for_no_work_left(tmp_path, child, left):
    """Finding 3: a child that ended after the last collecting only waits to be collected."""
    body = _owner_functions() + f"""
parent = os.getpid()
pid = os.fork()
if not pid:
    {child}
    os._exit(0)
time.sleep(0.5)
collect, calls = os.waitpid, []
def late(*args):
    calls.append(args)
    return (0, 0) if len(calls) == 1 else collect(*args)    # as if it had not ended yet
os.waitpid = late
print(reap())
"""
    unused = [str(tmp_path)] * 4      # the owner's own arguments, not read by these two functions
    done = subprocess.run([sys.executable, "-I", "-S", "-c", body, *unused], capture_output=True, text=True,
                          timeout=30)
    assert done.stdout == f"{left}\n", done.stderr


@posix_only
@pytest.mark.parametrize("stage", ["inherited", "standalone_gate", "inherited_gate"])
@pytest.mark.parametrize("case", ["limit", "oversize", "replace", "replace_busy", "twice", "changed", "malformed"])
def test_installer_record_prechecks(tmp_path, stage, case):
    """Observe the actual owner reads, including races after opening the record."""
    import fcntl
    auth = tmp_path / "authority"
    auth.mkdir()
    (tmp_path / "enterprise").mkdir()
    (tmp_path / "enterprise/database.xml").write_text("<database/>")
    record = auth / "datastore-mode.xml"
    good = b"<datastore-mode><mode>HOME</mode></datastore-mode>"
    busy = good.replace(b"HOME", b" MIGRATING ")
    data = {
        "limit": good.ljust(dm.MAX_RECORD_BYTES),
        "oversize": good.ljust(dm.MAX_RECORD_BYTES + 200),
        "replace": busy,
        "malformed": b"<datastore-mode>",
    }.get(case, good)
    record.write_bytes(good if stage == "inherited_gate" else data)
    (auth / "start").write_bytes(data)
    replacements = {"replace": [good], "replace_busy": [busy], "twice": [good, good]}.get(case, [])
    for number, value in enumerate(replacements):
        (auth / str(number)).write_bytes(value)
    body = _owner_functions() + r"""
stage, case = arguments
path = authority + "/datastore-mode.xml"
# For the second inherited decision, change the record only after the first
# decision succeeded. No test double supplies bytes to the owner.
if stage == "inherited_gate":
    inherited = inherited_lock()
    os.replace(authority + "/start", path)
real_open, real_read, real_close = os.open, os.read, os.close
active = set()
counts = []
def observe_open(name, *args, **kwargs):
    fd = real_open(name, *args, **kwargs)
    if name == path:
        assert not active
        active.add(fd)
        counts.append(0)
        replacement = authority + "/" + str(len(counts) - 1)
        if os.path.exists(replacement):
            os.replace(replacement, path)
    return fd
def observe_read(fd, size):
    chunk = real_read(fd, size)
    if fd in active:
        assert size <= 65537 - counts[-1]
        counts[-1] += len(chunk)
        if case == "changed" and chunk and counts[-1] == len(chunk):
            with open(path, "ab") as out:
                out.write(b" ")
    return chunk
def observe_close(fd):
    real_close(fd)
    active.discard(fd)
os.open, os.read, os.close = observe_open, observe_read, observe_close
try:
    if stage == "inherited":
        fd = inherited_lock()
    else:
        fd = gate(inherited if stage == "inherited_gate" else None)
    validate(fd)
    print("accepted", stage)
finally:
    print("reads", *counts, "open", len(active))
"""
    # Supply the real transition descriptor only for inherited decisions.
    env = dict(os.environ)
    env.pop(dm.TRANSITION_FD_ENV, None)
    lock = auth / "transition.lock"
    with lock.open("wb") as owner:
        passed = ()
        if stage != "standalone_gate":
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            env[dm.TRANSITION_FD_ENV] = str(owner.fileno())
            passed = (owner.fileno(),)
        r = subprocess.run([sys.executable, "-I", "-S", "-c", body, "test", "0", auth, tmp_path, stage, case],
                           capture_output=True, text=True, env=env, pass_fds=passed, timeout=10)
    # An in-place append is visible to the next read on this descriptor.
    # A second replacement exhausts the retry before its bytes can be read.
    counts = [min(len(data), dm.MAX_RECORD_BYTES + 1)]
    if case == "changed":
        counts[0] += 1
    if replacements:
        counts.append(len(replacements[0]))
    trace = "reads " + " ".join(map(str, counts)) + " open 0"
    print(stage, case, r.returncode, r.stdout, r.stderr)
    assert r.stdout.splitlines()[-1] == trace
    if case in ("limit", "replace"):
        assert r.returncode == 0 and r.stdout.splitlines()[0] == "accepted " + stage, r
    else:
        reason = {"oversize": "exceeds 64 KiB", "replace_busy": "MIGRATING", "twice": "replaced twice",
                  "changed": "changed while reading", "malformed": "cannot read mode record"}[case]
        assert r.returncode == 1 and reason in r.stderr and "accepted" not in r.stdout, r
    with lock.open("rb") as released:
        fcntl.flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _gate_probe(tmp_path, auth, etc):
    body = _owner_functions() + '\nfd = gate(inherited_lock())\nprint(f"TL_FD={fd}")\nassert declaration not in os.environ\nprint("unset")\n'
    return [sys.executable, "-I", "-S", "-c", body, str(tmp_path / "install.sh"), "0", str(auth), str(etc)]


@posix_only
@pytest.mark.parametrize("phase", ["switch", "apply"])
def test_installer_exited_sender_cannot_dispatch(tmp_path, phase):
    """Both the pidfd and a full request are ready before the first read.

    Also exercise the gap between decoding and dispatch, and the independent
    pre-acknowledgement check, after draining the complete buffered frame.
    """
    hub = tmp_path / "hub"
    hub.write_text("#!/bin/sh\necho started >> starts\n")
    hub.chmod(0o700)
    body = _owner_functions() + r"""
interrupted = 0
request, send = os.pipe()
receive, reply = os.pipe()
frame = arguments[0].encode() + b"\0\0"
worker = os.fork()
if worker == 0:
    os.write(send, frame)
    os._exit(0)
lifetime = os.pidfd_open(worker)
channel = monitor(request, reply, lifetime)
os.waitid(os.P_PID, worker, os.WEXITED | os.WNOWAIT)
events = dict(channel.poll(0))
assert events[request] == events[lifetime] == select.POLLIN
try:
    next_frame()
except WorkerExited:
    pass
else:
    raise AssertionError("accepted a dead worker's buffered frame")
assert os.read(request, len(frame)) == frame
fd = gate(None)
args = ["update-migrate", "run"] if arguments[0] == "switch" else ["modules", "apply"]
for attempt in (lambda: named(fd, args), acknowledge):
    try:
        attempt()
    except WorkerExited:
        continue
    raise AssertionError("action was permitted after the sender exited")
assert not select.select([receive], [], [], 0)[0]
validate(fd)
assert os.waitpid(worker, 0) == (worker, 0)
"""
    subprocess.run([sys.executable, "-I", "-S", "-c", body, "test", "0", tmp_path, tmp_path, phase],
                   cwd=tmp_path, timeout=10, check=True, env=dict(os.environ, SPOOLWARDEN_CLI=str(hub)))
    assert not (tmp_path / "starts").exists()


@posix_only
def test_installer_transport_error_refuses_buffered_frame(tmp_path):
    body = _owner_functions() + r"""
interrupted = 0
request, send = os.pipe()
receive, reply = os.pipe()
lifetime = os.pidfd_open(os.getpid())
channel = monitor(request, reply, lifetime)
frame = b"switch\0\0"
os.write(send, frame)
os.close(receive)
events = dict(channel.poll(0))
assert events[request] == select.POLLIN and events[reply] & select.POLLERR
try:
    next_frame()
except SystemExit as exc:
    assert "transport failed" in str(exc)
else:
    raise AssertionError("accepted a request with no reply transport")
assert os.read(request, len(frame)) == frame
"""
    subprocess.run([sys.executable, "-I", "-S", "-c", body, "test", "0", tmp_path, tmp_path],
                   cwd=tmp_path, timeout=10, check=True)


@posix_only
@pytest.mark.parametrize("case", ["own", "handed_down", "busy", "migrating", "migrating_leftover"])
def test_install_sh_takes_or_inherits_the_lock_without_waiting(tmp_path, case):
    """The installer's gate: its own lock; the updater's handed down; refused at once when another
    holds it; refused when the record says MIGRATING with Enterprise installed; a leftover MIGRATING record (no
    database.xml) is left to `datastore establish`, which refuses it with its `clear` command."""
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
        r = subprocess.run(_gate_probe(tmp_path, auth, etc), capture_output=True, text=True, env=env, timeout=30, **kw)
    finally:
        os.close(fd)
    if case in ("own", "migrating_leftover"):
        assert r.returncode == 0 and re.search(r"TL_FD=\d+", r.stdout) and "unset" in r.stdout
    elif case == "handed_down":
        assert r.returncode == 0 and f"TL_FD={fd}" in r.stdout and "unset" in r.stdout
    elif case == "busy":
        assert r.returncode == 1 and "holds the transition lock" in r.stderr
    else:
        assert r.returncode == 1 and "MIGRATING" in r.stderr


# ---------------------------------------------------------------- the root entries write the record first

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


# ---------------------------------------------------------------- unit installation and timeouts

def test_uninstall_removes_the_check_unit(capsys):
    """M1: the check unit belongs to no module; `modules units` (what uninstall.sh disables and deletes) and the
    script's own fallback list both name it."""
    from spoolwarden.cli import cmd_features
    assert cmd_features.cmd_modules_units() == 0
    assert hostlayout.DATASTORE_CHECK_UNIT in capsys.readouterr().out.split()
    fallback = next(ln for ln in (ROOT / "install" / "uninstall.sh").read_text(encoding="utf-8").splitlines()
                    if hostlayout.INVENTORY_UNIT in ln and "UNITS=" in ln)
    assert hostlayout.DATASTORE_CHECK_UNIT in fallback.split('"')[1].split()


def test_a_busy_transition_lock_says_to_wait_not_to_restart_the_check():
    e = dm.TransitionBusy()
    assert e.reason == "migrating" and e.action == dm.BUSY_ACTION and "restart" not in e.action


def test_the_check_unit_has_a_start_timeout():
    assert _values(_unit(hostlayout.DATASTORE_CHECK_UNIT), "Service", "TimeoutStartSec") == ["300"]


def test_a_caller_waits_longer_than_the_check_unit_may_take(monkeypatch):
    from spoolwarden.enterprise.store import conversion_freeze as freezer

    waits: list[float] = []     # the timeout of each systemctl call
    monkeypatch.setattr(freezer.subprocess, "run", lambda command, **kwargs: waits.append(kwargs["timeout"]))
    freezer._systemctl(["systemctl", "restart", hostlayout.DATASTORE_CHECK_UNIT])
    limit = int(_values(_unit(hostlayout.DATASTORE_CHECK_UNIT), "Service", "TimeoutStartSec")[0])
    assert waits == [freezer.START_TIMEOUT_S] and waits[0] > limit


@posix_only
@pytest.mark.parametrize("scenario", ["overlap", "reentry", "unwind", "copy", "consumed", "changed"])
def test_installer_handoff_is_for_one_invocation(rec_dir, tmp_path, monkeypatch, scenario):
    """Only the original installer command gets the lock, even through a forwarding runner."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from copy import copy

    from spoolwarden import updates

    ready = tmp_path / "ready"
    done = tmp_path / "done"
    report = tmp_path / "report"
    script = tmp_path / "install.sh"
    archive = _make_release_tarball(tmp_path / "archive")
    monkeypatch.setattr(updates.release, "verify_dir", lambda *args: archive)
    monkeypatch.setattr(updates.release, "extract", lambda *args: tmp_path)
    monkeypatch.setattr(updates, "store", lambda: tmp_path / "store")
    monkeypatch.setattr(updates, "_units", lambda cfg: ([], []))
    take = updates._take_transition_lock

    probe = tmp_path / "probe.py"

    def prepare():
        lock = take()
        probe.write_text(textwrap.dedent(f"""
            import os, sys, time
            from pathlib import Path
            try:
                present = os.path.samestat(os.fstat({lock.fd}), os.stat({str(dm.transition_lock_path())!r}))
            except OSError:
                present = False
            with Path({str(report)!r}).open("a") as out:
                print(present, {dm.TRANSITION_FD_ENV!r} in os.environ, file=out)
            if {scenario == 'overlap'!r} and len(sys.argv) == 2:
                Path({str(ready)!r}).touch()
                deadline = time.monotonic() + 10
                while not Path({str(done)!r}).exists():
                    if time.monotonic() >= deadline:
                        raise SystemExit(2)
                    time.sleep(.01)
        """), encoding="utf-8")
        return lock

    monkeypatch.setattr(updates, "_take_transition_lock", prepare)
    script.write_text('exec "$PYTHON_PROBE" -I -B "$INERT_PROBE" named\n', encoding="utf-8")
    monkeypatch.setenv("PYTHON_PROBE", sys.executable)
    monkeypatch.setenv("INERT_PROBE", str(probe))
    ordinary = [sys.executable, "-I", "-B", str(probe)]

    def peer():
        try:
            deadline = time.monotonic() + 5
            while not ready.exists():
                assert time.monotonic() < deadline, "installer did not signal"
                time.sleep(.01)
            return updates.default_run(ordinary)
        finally:
            done.touch()

    retained = []

    def forward(cmd):
        assert cmd == ["bash", str(script)]
        retained.append(cmd)
        if scenario == "unwind":
            raise RuntimeError("interrupted runner")
        if scenario == "reentry":
            assert updates.default_run(list(cmd)) == 0
        if scenario == "copy":
            assert updates.default_run(copy(cmd)) == 0
        if scenario == "consumed":
            assert updates.default_run(cmd) == 0
        if scenario == "changed":
            cmd[:] = ordinary
        return updates.default_run(cmd)

    if scenario == "changed":
        assert not updates._install({}, "9.9.9", forward)
        assert not report.exists()
        return
    if scenario == "unwind":
        with pytest.raises(RuntimeError, match="interrupted runner"):
            updates._install({}, "9.9.9", forward)
        with dm.transition_lock():
            assert updates.default_run(retained[0]) == 0
            assert updates.default_run(ordinary) == 0
        expected = ["False False", "False False"]
    elif scenario == "overlap":
        with ThreadPoolExecutor(max_workers=1) as pool:
            other = pool.submit(peer)
            assert updates._install({}, "9.9.9", forward)
            assert other.result(timeout=5) == 0
        expected = ["True True", "False False"]
    elif scenario == "consumed":
        assert updates._install({}, "9.9.9", forward)
        expected = ["True True", "False False"]
    else:
        assert updates._install({}, "9.9.9", forward)
        expected = ["False False", "True True"]
    assert report.read_text(encoding="utf-8").splitlines() == expected


@posix_only
@pytest.mark.parametrize("case", ["wrong", "unlocked", "shared"])
def test_bad_installer_handoff_is_never_acquired(tmp_path, case):
    import fcntl
    path = tmp_path / "transition.lock"
    path.touch()
    with (tmp_path / "other" if case == "wrong" else path).open("ab") as f:
        if case != "unlocked":
            fcntl.flock(f, fcntl.LOCK_EX if case == "wrong" else fcntl.LOCK_SH)
        r = subprocess.run(_gate_probe(tmp_path, tmp_path, tmp_path), cwd=tmp_path, pass_fds=(f.fileno(),),
                           env=dict(os.environ, SPOOLWARDEN_TRANSITION_LOCK_FD=str(f.fileno())),
                           timeout=10, capture_output=True, text=True)
        assert r.returncode == 1 and "inherited transition lock" in r.stderr
        with path.open("rb") as other:
            fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)


def _trace_gate_replacements(owner, tmp_path):
    """Replace once per real precheck and record each descriptor's lifetime."""
    (tmp_path / "enterprise").mkdir()
    (tmp_path / "enterprise/database.xml").write_text("<database/>")
    busy = dm.render(dm.Record(mode=dm.MIGRATING, earlier_mode=dm.HOME, generation=2))
    home = dm.render(dm.Record(mode=dm.HOME, generation=3))
    (tmp_path / dm.RECORD_NAME).write_bytes(busy)
    for name, data in (("next1", home), ("between", busy), ("next3", home)):
        (tmp_path / name).write_bytes(data)
    point = "\nfd = inherited_lock()\n"
    assert owner.count(point) == 1
    observer = r"""
raw_open, raw_read, raw_close = os.open, os.read, os.close
attempts = []
def report(text):
    with open("handoff", "a") as sink:
        print(text, file=sink)
def on_open(name, *args, **kwargs):
    fd = raw_open(name, *args, **kwargs)
    if name == authority + "/datastore-mode.xml":
        attempts.append([fd, 0])
        if len(attempts) in (1, 3):
            os.replace(f"next{len(attempts)}", name)
    return fd
def on_read(fd, size):
    block = raw_read(fd, size)
    if attempts and attempts[-1][0] == fd:
        attempts[-1][1] += len(block)
    return block
def on_close(fd):
    raw_close(fd)
    if attempts and attempts[-1][0] == fd:
        attempts[-1][0] = None
        report(f"closed {attempts[-1][1]}")
os.open, os.read, os.close = on_open, on_read, on_close
"""
    return owner.replace(point, observer + point), [f"closed {len(data)}" for data in (busy, home)]


@posix_only
@pytest.mark.parametrize("case", [
    "upgrade", "migration", "restore", "gate_current", "trap", "trap_success", "missing_restore", "standalone", "restore_password", "late_restore",
    "lost", "bad_phase", "replaced", "failed_bootstrap", "missing_worker", "finish_warning",
    "run_failure", "apply_failure", "interrupt_worker", "interrupt_named", "cancel_fast_exit",
    "cancel_bootstrap", "cancel_gate", "cancel_run", "cancel_apply", "cancel_terminal",
])
def test_installer_helper_boundaries(tmp_path, case):
    """Run only the lock scopes and migration handoff with disposable command observers."""
    import fcntl
    src = _sh()
    subprocess.run(["bash", "-n", str(INSTALL_SH)], check=True)
    (tmp_path / "apply.py").write_text("""
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from spoolwarden import datastore_mode as dm
from spoolwarden.apply import executor
from spoolwarden.apply.plan import Action
root = Path.cwd()
dm.record_path = lambda: root / dm.RECORD_NAME
dm.seal_roots = lambda: (root / "etc", root / "inv")
fd = int(os.environ[dm.TRANSITION_FD_ENV])
actual = executor._execute
def protected(*args):
    result = actual(*args)
    assert not os.get_inheritable(fd)
    assert any("FLOCK" in x and "WRITE" in x for x in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines())
    with open("observations", "a") as log:
        print("protected return", file=log)
    return result
executor._execute = protected
def forbidden(cmd):
    raise AssertionError(cmd)
executor.execute([Action("datastore_record")], run=forbidden, resources=root)
assert not Path(f"/proc/self/fd/{fd}").exists()
""")
    observer = tmp_path / "observe"
    observer.write_text("""#!/bin/bash
set -eu
n=0
for entry in /proc/$$/fd/*; do
    if [[ $entry -ef $PWD/transition.lock ]]; then n=$((n+1)); fi
done
printf '%s %s\\n' "$*" "$n" >> observations
if (( n )); then
    [[ /proc/$$/fd/${SPOOLWARDEN_TRANSITION_LOCK_FD:-0} -ef $PWD/transition.lock ]]
else
    [[ ! -v SPOOLWARDEN_TRANSITION_LOCK_FD ]]
fi
if [[ $1 == restore || ( $1 == modules && $MIGRATION_CASE == no ) ]]; then
    [[ $$ == "$(<owner-pid)" ]]
fi
if [[ $1 == restore && $CASE == late_restore ]]; then
    flock -n transition.lock true
fi
if [[ $1 == early ]]; then
    read -r line
    [[ $line == "original input" ]]
    echo "early output"
    if [[ $CASE != run_failure && $CASE != apply_failure ]]; then echo "diagnostic" >&2; fi
fi
if [[ $* == 'update-migrate run' ]]; then
    if [[ $CASE == run_failure ]]; then exit 32; fi
    if [[ $CASE == interrupt_named ]]; then
        exec {barrier}<>pause
        trap 'echo "$BASHPID" > retired; exit 37' TERM
        kill -TERM "$(<owner-pid)"
        read -r -t 5 -u "$barrier" line || exit 91
    fi
fi
if [[ $* == 'modules apply' && $CASE == apply_failure ]]; then exit 33; fi
if [[ $* == 'update-migrate finish' && $CASE == finish_warning ]]; then exit 37; fi
if [[ $* == 'modules apply' && ${CHECK_APPLY:-} == yes ]]; then
    exec "$PYTHON" -I -B apply.py "$SERVER"
fi
""")
    observer.chmod(0o700)
    # Keep the actual owner, role transition, gate, migration and terminal
    # dispatch. Replace the install operations with isolated observers.
    prefix = src[:src.index("prepare_install() {")].replace("/etc/spoolwarden-authority", "$PWD")
    prefix = prefix.replace("ETC=/etc/filament-kit", "ETC=$PWD")
    owner = src[src.index("# BEGIN INSTALLER OWNER"):src.index("# Earlier versions bundled")]
    owner = owner.replace('cli = "/usr/local/bin/spoolwarden"', 'cli = "./observe"')
    if case == "missing_restore":
        owner = owner.replace('cli = "./observe"', 'cli = "./missing-restore"')
        point = '    os.execv(cli, argv)'
        assert owner.count(point) == 1
        owner = owner.replace(point, '    assert not aliases() and declaration not in os.environ\n' + point)
    if case == "gate_current":
        owner, closed = _trace_gate_replacements(owner, tmp_path)
    if case == "failed_bootstrap":
        owner = owner.replace("        bootstrap(fd, parent, source)", "        os._exit(42)")
    if case == "missing_worker":
        point = '    os.execv("/bin/bash", '
        assert owner.count(point) == 1
        assert owner.index('require(os.read(receive, 1) == b"+")') < owner.index(point)
        owner = owner.replace(point, r'''    def missing_worker(argv):
        executable = "./missing-bash"
        try:
            os.execv(executable, argv)
        except FileNotFoundError as exc:
            # Some execv implementations omit the filename from OSError.
            if exc.errno == errno.ENOENT and exc.filename in (None, executable):
                os.write(2, f"post-ack FileNotFoundError {executable}\n".encode())
            raise
    missing_worker(''', 1)
    # Place a real signal at the indicated point, before the original guard.
    injection = {
        "cancel_bootstrap": '    acknowledge()\n    phase = "prepare"',
        "cancel_gate": "        acknowledge()\n\n\ndef forward",
        "cancel_run": "    before_action()\n    child = subprocess.Popen",
        "cancel_apply": "    before_action()\n    child = subprocess.Popen",
        "cancel_terminal": '        acknowledge(b"-" if result[1] == ["failed"] else b"+")',
    }
    if case in injection:
        point = injection[case]
        assert owner.count(point) == 1
        indent = point[:len(point) - len(point.lstrip())]
        condition = 'if args == ["modules", "apply"]: ' if case == "cancel_apply" else ""
        owner = owner.replace(point, indent + condition + "os.kill(parent, signal.SIGTERM)\n" + point)
    if case == "cancel_fast_exit":
        point = "        while child.poll() is None:"
        assert owner.count(point) == 1
        owner = owner.replace(point, "        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)\n"
                                     "        os.kill(parent, signal.SIGTERM)\n" + point)
    if case.startswith("interrupt_"):
        os.mkfifo(tmp_path / "pause")
    restore = src[src.index("# ---------- restore:"):src.index("# ---------- 4. install mode")]
    tail = src[src.index("# ---------- 5. the modules"):]
    cleanup = next(line.strip() for line in src.splitlines() if "trap 'rm -rf" in line)
    trap = cleanup.replace('rm -rf "$probe"', 'check_clean; ./observe trap')
    stop = trap + ("\npreparation_done\nexit 0\n" if case == "trap_success" else "\nexit 37\n")
    body = prefix + """
check_clean() {
    [[ ! -v SPOOLWARDEN_TRANSITION_LOCK_FD ]] || exit 93
    for entry in /proc/"$BASHPID"/fd/*; do
        [[ ! $entry -ef $PWD/transition.lock ]] || exit 94
    done
}
pf_check() { ./observe check; }
prepare_install() {
    check_clean
    for field in "${INSTALL_FIELDS[@]}"; do printf -v "$field" '%s' ""; done
    OLD_NAME=0 GUIDED=0 MIGRATE=0 SELF_DIR=$PWD HUB_CLI=./observe
    MIGRATE_FLAGS=()
    if [[ $MIGRATION_CASE == yes ]]; then MIGRATE=3; fi
    case $CASE in
        restore|late_restore|missing_restore|gate_current) RESTORE="$PWD/backup a.zip" ;;
        restore_password) RESTORE="$PWD/backup a.zip" PASSWORD_FILE="$PWD/password file" ;;
        replaced) printf 'exit 99\\n' > replacement && mv replacement "$0" ;;
    esac
    ./observe early
    if [[ $CASE == gate_current ]]; then
        echo early >> handoff
        mv between datastore-mode.xml
    fi
    if [[ $CASE == interrupt_worker ]]; then
        exec {barrier}<>pause
        trap 'echo "$BASHPID" > retired; exit 37' TERM
        kill -TERM "$(<owner-pid)"
        read -r -t 5 -u "$barrier" line || exit 91
    fi
""" + (stop if case in ("trap", "trap_success") else "") + """
}
echo "$BASHPID" > owner-pid
""" + owner + """
if [[ $CASE == gate_current ]]; then
    echo acknowledged >> handoff
    ( [[ $BASHPID != $$ ]] && check_clean && echo child-clean >> handoff ) || exit 95
    if flock -n -E 96 transition.lock true; then exit 97; else [[ $? == 96 ]]; fi
    echo contended >> handoff
fi
./observe late
./observe service
if [[ $CASE == lost ]]; then exit 0; fi
if [[ $CASE == bad_phase ]]; then request_phase apply; fi
""" + restore + tail
    launch = tmp_path / "installer with spaces.sh"
    # Write the PID only in the original shell, before the owner starts.
    launch.write_text(body.replace('echo "$BASHPID" > owner-pid\n# BEGIN INSTALLER OWNER',
                                   '# BEGIN INSTALLER OWNER\necho "$BASHPID" > owner-pid'))
    standalone = case in ("standalone", "late_restore", "replaced", "missing_restore")
    migration = case in ("migration", "finish_warning", "run_failure", "apply_failure",
                         "cancel_run", "cancel_apply", "interrupt_named", "cancel_fast_exit")
    env = dict(os.environ, CASE=case, MIGRATION_CASE="yes" if migration else "no",
               PYTHON=sys.executable, SERVER=str(SERVER),
               SPOOLWARDEN_CLI="./observe", CHECK_APPLY="no" if standalone else "yes")
    env.pop(dm.TRANSITION_FD_ENV, None)
    with (tmp_path / "transition.lock").open("wb") as f, os.fdopen(os.dup(f.fileno()), "wb") as alias:
        if not standalone:
            fcntl.flock(f, fcntl.LOCK_EX)
            env[dm.TRANSITION_FD_ENV] = str(f.fileno())
        r = subprocess.run(["bash", launch.name], cwd=tmp_path, timeout=20,
                           pass_fds=() if standalone else (f.fileno(), alias.fileno()),
                           env=env, input="original input\n", text=True, capture_output=True)
        if case in ("run_failure", "apply_failure"):
            assert r.returncode == 1 and r.stderr == "" and "rollback state" not in r.stdout, r
        elif case not in ("failed_bootstrap", "missing_worker", "cancel_bootstrap"):
            assert "early output" in r.stdout and "diagnostic" in r.stderr, r
        if case == "missing_restore":
            assert r.returncode == 127 and "./missing-restore" in r.stderr and "[Errno 2]" in r.stderr, r
        elif case in ("lost", "bad_phase", "failed_bootstrap", "missing_worker"):
            assert r.returncode != 0
        elif case.startswith("cancel_") or case == "interrupt_named":
            assert r.returncode == 143 and "coordination failed" not in r.stderr, r
        elif case in ("run_failure", "apply_failure"):
            assert r.returncode == 1
        else:
            assert r.returncode == (37 if case in ("trap", "interrupt_worker") else 0), r
        if not standalone:
            with (tmp_path / "transition.lock").open("rb") as other, pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with (tmp_path / "transition.lock").open("rb") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if case in ("failed_bootstrap", "missing_worker", "cancel_bootstrap"):
        assert not (tmp_path / "observations").exists()
        if case == "missing_worker":
            assert r.stderr.splitlines().count("post-ack FileNotFoundError ./missing-bash") == 1, r
        return
    if case.startswith("interrupt_"):
        retired = int((tmp_path / "retired").read_text())
        assert not Path(f"/proc/{retired}").exists()
    expected = ["early 0", "late 0", "service 0"]
    if case in ("cancel_gate", "interrupt_worker"):
        expected = ["early 0"]
    elif case in ("cancel_run", "run_failure", "cancel_apply", "apply_failure", "interrupt_named", "cancel_fast_exit"):
        expected.append("check 0")
        if case != "cancel_run":
            expected.append("update-migrate run 1")
        if case == "apply_failure":
            expected.append("modules apply 1")
    elif case in ("trap", "trap_success"):
        expected = ["early 0", "trap 0"]
    elif case == "missing_restore":
        assert "No such file or directory" in r.stderr
    elif case in ("restore", "late_restore", "gate_current"):
        if case == "gate_current":
            trace = (tmp_path / "handoff").read_text().splitlines()
            print(trace)
            assert trace == [*closed, "early", *closed, "acknowledged", "child-clean", "contended"]
        expected += [f"restore --yes {tmp_path}/backup a.zip 0"]
    elif case == "restore_password":
        expected += [f"restore --yes --password-file {tmp_path}/password file {tmp_path}/backup a.zip 0"]
    elif case in ("migration", "finish_warning"):
        assert ("rollback state could not be cleared" in r.stdout) == (case == "finish_warning")
        expected += ["check 0", "update-migrate run 1", "modules apply 1", "protected return", "update-migrate finish 0"]
    elif case not in ("lost", "bad_phase", "cancel_terminal"):
        expected += ["modules apply 1"] + ([] if standalone else ["protected return"])
    assert (tmp_path / "observations").read_text().splitlines() == expected
