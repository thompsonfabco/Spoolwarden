"""Root's file operations on folders a service account can change, as a class (P1: F-062, F-103, F-115), and one
table of owners and modes for every root-written file (P2: F-075, F-077, F-102, F-114), plus the root units'
confinement (F-107).

Root is not needed for most of this: as in the reviewers' proofs, `os.geteuid` is faked to 0 where root's choices are
tested, the service user is uid 4242, and chown/fchown are recorded instead of run (chmod/fchmod are recorded and run).
Each recorded call names the file it would really change (its device and inode), so a call through a link to the
stand-in for a file of root's is caught. The class tests read the source (AST) and the unit files."""
from __future__ import annotations

import ast
import collections
import errno
import fcntl
import os
import shutil
import sqlite3
import stat
import sys
import threading
import types
from pathlib import Path

import pytest

from filament_kit import config, events, nofollow, safe_fs
from filament_kit.enterprise import certs, policy, users

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX links, owners, modes and descriptors")

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "server" / "filament_kit"
KIT_UID = 4242


@pytest.fixture
def kit(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SPOOLMAN_DB", str(tmp_path / "spoolman" / "spoolman.db"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    (tmp_path / "spoolman").mkdir()
    db = sqlite3.connect(tmp_path / "spoolman" / "spoolman.db")
    db.execute("create table spool (id integer)")
    db.commit()
    db.close()
    return tmp_path


def _ident(target, follow: bool = True):
    try:
        st = os.fstat(target) if isinstance(target, int) else (os.stat(target) if follow else os.lstat(target))
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _fake_root(monkeypatch) -> list:
    """Root as `sudo spoolwarden ...` runs it; the calls that change owners or modes, recorded."""
    import grp
    import pwd
    calls: list = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=KIT_UID))
    monkeypatch.setattr(grp, "getgrnam", lambda n: types.SimpleNamespace(gr_gid=KIT_UID))
    real_chmod, real_fchmod = os.chmod, os.fchmod

    def chown(p, u, g, *, dir_fd=None, follow_symlinks=True):
        calls.append(("chown", str(p), _ident(p, follow_symlinks), u, g))

    def lchown(p, u, g):
        calls.append(("lchown", str(p), _ident(p, False), u, g))

    def fchown(fd, u, g):
        calls.append(("fchown", fd, _ident(fd), u, g))

    def chmod(p, m, *, dir_fd=None, follow_symlinks=True):
        calls.append(("chmod", str(p), _ident(p, follow_symlinks), m, None))
        return real_chmod(p, m, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def fchmod(fd, m):
        calls.append(("fchmod", fd, _ident(fd), m, None))
        return real_fchmod(fd, m)

    monkeypatch.setattr(os, "chown", chown)
    monkeypatch.setattr(os, "lchown", lchown)
    monkeypatch.setattr(os, "fchown", fchown)
    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(os, "fchmod", fchmod)
    return calls


# ---------------------------------------------------------------- F-062: the event store, written by root


def _victim_file(tmp_path) -> Path:
    v = tmp_path / "victim_shadow"            # stands for /etc/shadow
    v.write_text("root:x:\n")
    os.chmod(v, 0o600)
    return v


def _swap_events_for_link(evdir: Path, target: Path) -> None:
    os.rename(evdir, evdir.with_name("events.moved"))
    evdir.symlink_to(target, target_is_directory=target.is_dir())


def _race_once(monkeypatch, trigger, swap) -> list:
    """Swap once, the first time `trigger(step, name)` is true: at a path-based stat (the code on 8a420c13c checks
    by path) or at a safe_fs step (the code after the fix works through descriptors)."""
    done: list = []
    real_stat, real_lstat = os.stat, os.lstat
    anchored = safe_fs.supported()              # decided before os.stat is wrapped (it checks os.supports_dir_fd)
    monkeypatch.setattr(safe_fs, "supported", lambda: anchored)

    def fire(step, name):
        if not done and trigger(step, str(name)):
            done.append(step)
            swap()

    def stat_(p, *a, **kw):
        res = real_stat(p, *a, **kw)
        if kw.get("dir_fd") is None:
            fire("stat", p)             # after the call: the state folder's mode is read, then the swap
        return res

    def lstat_(p, *a, **kw):
        fire("lstat", p)                # before the call: a missing next-id is checked, then the swap
        return real_lstat(p, *a, **kw)

    monkeypatch.setattr(os, "stat", stat_)
    monkeypatch.setattr(os, "lstat", lstat_)
    monkeypatch.setattr(safe_fs, "race_hook", lambda step, where: fire(step, where))
    return done


def _write_one(state: Path):
    try:
        return events.EventStore(state / "events").write("print.paused", {"type": "printer", "id": "p-1"},
                                                         {"type": "cli"})
    except (OSError, events.EventError) as e:      # refused is fine; following the link is not
        return e


@pytest.mark.parametrize("when", ["state-mode-read", "folder-open"])
def test_f062_root_never_chmods_through_events_swapped_for_a_link(kit, monkeypatch, when):
    """Reviewer A's proof: events/ becomes a link to a 0600 file of root's while the store reads the state folder's
    mode (8a420c13c: between the lstat check and the chmod by path) or while it opens the folder."""
    state, victim = kit / "state", _victim_file(kit)
    evdir = state / "events"
    evdir.mkdir()
    os.chmod(evdir, 0o755)
    os.chmod(state, 0o777)                     # the service user owns state/ and picks its mode
    if when == "state-mode-read":
        trigger = lambda step, name: step == "stat" and name == str(state)            # noqa: E731
    else:
        trigger = lambda step, name: step == "open_dir" and name == str(evdir)       # noqa: E731
    done = _race_once(monkeypatch, trigger, lambda: _swap_events_for_link(evdir, victim))
    _write_one(state)
    monkeypatch.undo()
    assert done or when == "state-mode-read"   # after the fix the state folder is never stat'ed by path
    assert stat.S_IMODE(os.stat(victim).st_mode) == 0o600
    assert victim.read_text() == "root:x:\n"


def test_f062_as_root_nothing_reaches_the_victim_and_the_store_mode_is_clamped(kit, monkeypatch):
    state, victim = kit / "state", _victim_file(kit)
    evdir = state / "events"
    evdir.mkdir()
    os.chmod(state, 0o777)
    _race_once(monkeypatch, lambda step, name: step == "stat" and name == str(state),
               lambda: _swap_events_for_link(evdir, victim))
    calls = _fake_root(monkeypatch)
    _write_one(state)
    hits = [c for c in calls if c[2] == _ident(victim)]
    monkeypatch.undo()
    assert hits == [] and stat.S_IMODE(os.stat(victim).st_mode) == 0o600
    # with no race: events/ gets the state folder's mode bits, never more than 0750
    shutil.rmtree(state)
    state.mkdir()
    os.chmod(state, 0o777)
    assert not isinstance(_write_one(state), Exception)
    assert stat.S_IMODE(os.stat(state / "events").st_mode) == 0o750


def test_f062_a_write_never_creates_files_in_the_folder_events_was_swapped_for(kit, monkeypatch):
    """Reviewer B's proof: events/ swapped for a link to victim_dir when the store checks next-id, then one write."""
    state = kit / "state"
    victim_dir = kit / "victim_dir"
    victim_dir.mkdir()
    evdir = state / "events"
    evdir.mkdir()
    done = _race_once(monkeypatch, lambda step, name: step in ("lstat", "stat", "open_file", "open_dir")
                      and name.endswith("next-id"), lambda: _swap_events_for_link(evdir, victim_dir))
    got = _write_one(state)
    monkeypatch.undo()
    assert done, "the swap never happened"
    assert sorted(os.listdir(victim_dir)) == []
    if not isinstance(got, Exception):          # after the fix: the write went to the folder it had opened
        assert (state / "events.moved" / "next-id").exists()


def test_f062_root_store_files_get_the_state_owner_through_descriptors(kit, monkeypatch):
    state = kit / "state"
    os.chmod(state, 0o750)
    calls = _fake_root(monkeypatch)
    monkeypatch.setattr(events, "_state_owner", lambda d: (KIT_UID, KIT_UID))
    _write_one(state)
    monkeypatch.undo()
    assert not [c for c in calls if c[0] in ("chown", "lchown", "chmod")]      # nothing by path
    ev_ino = _ident(state / "events")
    assert ("fchown", ev_ino, KIT_UID, KIT_UID) in [(c[0], c[2], c[3], c[4]) for c in calls]


def test_f062_the_alerts_files_written_through_the_store_helper_refuse_a_linked_state_folder(kit, monkeypatch):
    """alerts.xml and the alert-test marker go through EventStore._atomic as root: their folder by descriptor too."""
    victim_dir = kit / "victim_dir"
    victim_dir.mkdir()
    sub = kit / "state" / "sub"
    sub.symlink_to(victim_dir, target_is_directory=True)
    with pytest.raises((OSError, events.EventError)):
        events.EventStore()._atomic(sub / "alerts.xml", b"<alerts/>\n")
    assert os.listdir(victim_dir) == []


# ---------------------------------------------------------------- F-103: the tree walk never opens a swapped-in node


def test_f103_the_walk_never_opens_a_subfolder_swapped_for_a_link_to_a_fifo(tmp_path, monkeypatch):
    top = tmp_path / "web"
    (top / "sub").mkdir(parents=True)
    (top / "sub" / "a.txt").write_text("x")
    fifo = tmp_path / "fifo"                   # stands for a device: opening it is the harm
    os.mkfifo(fifo)
    opened = []
    real_open = os.open

    def spy(path, flags, *a, **kw):
        fd = real_open(path, flags, *a, **kw)
        if stat.S_ISFIFO(os.fstat(fd).st_mode):
            opened.append(path)
        return fd
    monkeypatch.setattr(os, "open", spy)
    dfd = nofollow.open_dir(top)
    try:
        seen = []
        for _fd, name, where in nofollow.walk(dfd, top):
            seen.append(where)
            if name == "sub" and not (top / "sub.moved").exists():
                os.rename(top / "sub", top / "sub.moved")
                (top / "sub").symlink_to(fifo)
    finally:
        os.close(dfd)
    monkeypatch.undo()
    assert opened == []
    assert str(top / "sub" / "a.txt") not in seen


def test_f103_the_walk_still_lists_a_tree_folders_first(tmp_path):
    top = tmp_path / "t"
    (top / "a" / "b").mkdir(parents=True)
    (top / "a" / "f.txt").write_text("x")
    (top / "g.txt").write_text("y")
    (top / "lnk").symlink_to(top / "a", target_is_directory=True)
    dfd = nofollow.open_dir(top)
    try:
        got = [w for _fd, _n, w in nofollow.walk(dfd, top)]
    finally:
        os.close(dfd)
    rel = [str(Path(w).relative_to(top)) for w in got]
    assert set(rel) == {"a", "g.txt", "lnk", "a/b", "a/f.txt"}
    assert rel.index("a") < rel.index("a/f.txt")
    assert not any(r.startswith("lnk/") for r in rel)           # never descends into a link


# ---------------------------------------------------------------- F-115: O_TRUNC only after the checks


def test_f115_open_file_never_truncates_a_hard_link_planted_before_the_open(tmp_path, monkeypatch):
    d = tmp_path / "d"
    d.mkdir()
    victim = tmp_path / "victim"
    victim.write_text("keep me\n")
    (d / "f").write_text("old\n")

    def plant(step, where):
        if step == "open_file":
            os.unlink(d / "f")
            os.link(victim, d / "f")
    monkeypatch.setattr(safe_fs, "race_hook", plant)
    dfd = safe_fs.open_dir(d)
    try:
        with pytest.raises(OSError):
            safe_fs.open_file(dfd, "f", os.O_WRONLY | os.O_TRUNC)
    finally:
        os.close(dfd)
    monkeypatch.undo()
    assert victim.read_text() == "keep me\n"


def test_f115_o_trunc_still_empties_a_plain_file(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "f").write_text("old\n")
    dfd = safe_fs.open_dir(d)
    try:
        os.close(safe_fs.open_file(dfd, "f", os.O_WRONLY | os.O_TRUNC))
    finally:
        os.close(dfd)
    assert (d / "f").read_bytes() == b""


# ---------------------------------------------------------------- P2: one table of owners and modes


def _perms():
    from filament_kit import perms
    return perms


def test_f075_a_certificate_write_keeps_the_settings_folders_setgid_bit(kit):
    etc = kit / "etc"
    os.chmod(etc, 0o2750)
    if not os.stat(etc).st_mode & stat.S_ISGID:
        pytest.fail("this file system does not keep a setgid bit on a folder")
    certs._write_atomic(etc / "key.pem", b"x", 0o640)
    assert os.stat(etc).st_mode & stat.S_ISGID
    assert stat.S_IMODE(os.stat(etc / "key.pem").st_mode) == 0o640


def test_f075_the_next_root_config_save_gives_the_config_the_hubs_group(kit, monkeypatch):
    calls = _fake_root(monkeypatch)
    certs._write_atomic(kit / "etc" / "key.pem", b"x", 0o640)
    config.save(config.load())
    monkeypatch.undo()
    for name in ("config.xml", "config.json"):
        f = kit / "etc" / name
        given = [c for c in calls if c[0] == "fchown" and c[2] == _ident(f)]
        assert given and given[-1][4] == KIT_UID, name                    # root:filament-kit, readable by the Hub
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o640


def test_f077_root_never_hands_its_enterprise_lock_files_to_the_service_user(kit, monkeypatch):
    calls = _fake_root(monkeypatch)
    users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    users.set_secret("ldap_bind_pw", "s3cret-value")
    monkeypatch.undo()
    ent = kit / "etc" / "enterprise"
    locks = sorted(ent.glob("*.lock"))
    assert ent / "users.lock" in locks
    for lock in locks:
        to_kit = [c for c in calls if c[2] == _ident(lock) and c[0] in ("chown", "fchown", "lchown")
                  and KIT_UID in (c[3], c[4])]
        assert to_kit == [], lock.name
        assert stat.S_IMODE(os.stat(lock).st_mode) == 0o600, lock.name


def test_f077_root_gives_up_on_a_lock_held_by_another_process(kit, monkeypatch):
    target = kit / "etc" / "enterprise" / "users.xml"
    with policy._locked_file(target):
        pass
    held = os.open(target.with_suffix(".lock"), os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)                     # a service-user process that kept a handed-over lock
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(policy, "ROOT_LOCK_WAIT_S", 0.3, raising=False)
    out: list = []

    def take():
        try:
            with policy._locked_file(target):
                out.append("locked")
        except OSError as e:
            out.append(e)
    t = threading.Thread(target=take, daemon=True)
    t.start()
    t.join(5)
    os.close(held)                                        # lets a stuck thread finish
    t.join(5)
    assert out and isinstance(out[0], TimeoutError)


def test_f102_the_config_save_lock_is_root_owned_in_the_settings_folder(kit):
    lock = config._save_lock(kit / "etc")
    assert lock.path() == kit / "etc" / ".config-save.lock"
    config.save(config.load())
    assert stat.S_IMODE(os.lstat(kit / "etc" / ".config-save.lock").st_mode) == 0o600
    assert _perms().lookup("etc/.config-save.lock") == _perms().Perm("root", "root", 0o600)


def test_f102_a_link_planted_at_the_save_lock_is_refused(kit):
    victim = kit / "victim"
    victim.write_text("keep")
    os.chmod(victim, 0o644)
    config._SAVE_LOCKS.clear()
    (kit / "etc" / ".config-save.lock").symlink_to(victim)
    with pytest.raises(OSError):
        config.save(config.load())
    assert victim.read_text() == "keep" and stat.S_IMODE(os.stat(victim).st_mode) == 0o644


ROOT_ONLY = ("session_seals.xml", "acme_csr_key.pem", "master.key.new", "csr_key.pem", "users.lock")


def test_f114_apply_keeps_root_only_files_root_only(kit, monkeypatch, capsys):
    from filament_kit import apply
    ent = kit / "etc" / "enterprise"
    ent.mkdir()
    for name in (*ROOT_ONLY, "users.xml"):
        (ent / name).write_text("x")
        os.chmod(ent / name, 0o644)
    ex = apply._Exec(lambda cmd: None, kit / "opt", Path("/"))
    ex.dry = True
    for name in ROOT_ONLY:
        apply._own_by_table(ex, ent / name)
    printed = capsys.readouterr().out
    for name in ROOT_ONLY:
        assert f"would set root:root 600 {ent / name}" in printed
    calls = _fake_root(monkeypatch)
    ex.dry = False
    for name in (*ROOT_ONLY, "users.xml"):
        apply._own_by_table(ex, ent / name)
    monkeypatch.undo()
    for name in ROOT_ONLY:
        owners = [(c[3], c[4]) for c in calls if c[0] == "fchown" and c[2] == _ident(ent / name)]
        assert owners and owners[-1] == (0, 0), name
        assert stat.S_IMODE(os.stat(ent / name).st_mode) == 0o600, name
    owners = [(c[3], c[4]) for c in calls if c[0] == "fchown" and c[2] == _ident(ent / "users.xml")]
    assert owners[-1] == (0, KIT_UID) and stat.S_IMODE(os.stat(ent / "users.xml").st_mode) == 0o640


def test_f114_a_master_key_being_rotated_in_is_root_only_until_it_is_committed(kit):
    from filament_kit.enterprise import secrets_store
    users.set_secret("ldap_bind_pw", "s3cret-value")
    _kek, new_path = secrets_store.prepare_new_kek()
    assert stat.S_IMODE(os.stat(new_path).st_mode) == 0o600
    secrets_store.commit_new_kek(new_path)
    assert stat.S_IMODE(os.stat(kit / "etc" / "enterprise" / "master.key").st_mode) == 0o640


def _write_everything(kit) -> None:
    """Every root writer this group touches, once: the settings, the Enterprise store, the certificate, the event
    store, the setup code, the seals and a master key rotation."""
    from filament_kit import cli, setup_code
    from filament_kit.enterprise import secrets_store, sessions
    cfg = config.load()
    cfg["modules"] = {"spoolman": True, "server": True, "enterprise": True}
    config.save(cfg)
    admin = users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    users.set_secret("ldap_bind_pw", "s3cret-value")
    policy.save_policy(policy.load_policy())
    policy.set_setup_code_fallback_break_glass(True)
    users.record_auth_failure("boss", "192.0.2.7")
    sessions.create_session(admin, kind="browser", auth_method="local")
    sessions.grant_root_seal(admin["id"])
    certs.cert_renew_self()
    certs.cert_renew_self()                            # the second keeps the first as .bak
    certs.cert_csr("hub.example.org")
    secrets_store.rotate_master_key({})
    setup_code.ensure()
    cli.write_key("sk-test-key")
    events.write("print.paused", {"type": "printer", "id": "p-1"}, {"type": "cli"})


def test_p2_every_file_the_writers_leave_is_in_the_table_with_its_mode(kit):
    perms = _perms()
    _write_everything(kit)
    found, missing, wrong = [], [], []
    for top in (kit / "etc", kit / "state" / "enterprise", kit / "state" / "events"):
        for p in [top, *sorted(top.rglob("*"))]:
            if p.name.endswith(".tmp"):
                continue
            key = perms.key_of(p)
            found.append(key)
            if perms.lookup(key) is None:
                missing.append(key)
            else:
                wrong += [f"{key}: {w}" for w in perms.check(key, os.lstat(p)) if w.startswith("mode")]
    assert {"etc/enterprise/session_seals.xml", "etc/enterprise/users.lock", "etc/.config-save.lock",
            "state/enterprise/sessions.xml", "state/events/next-id", "etc/key.pem.bak"} <= set(found)
    assert missing == []
    assert wrong == []


def test_p2_the_table_keys_root_and_state_paths_and_keeps_root_files_root_only(kit):
    perms = _perms()
    assert perms.key_of(kit / "etc") == "etc"
    assert perms.key_of(kit / "etc" / "enterprise" / "users.lock") == "etc/enterprise/users.lock"
    assert perms.key_of(kit / "state" / "events" / "2026-11.xml") == "state/events/2026-11.xml"
    assert perms.key_of(kit / "opt" / "x") is None
    assert perms.get("etc").mode == 0o2750
    for name in ROOT_ONLY:
        assert perms.get(f"etc/enterprise/{name}") == perms.Perm("root", "root", 0o600), name
    for key, perm in perms.TABLE:
        if key.startswith("state/"):
            assert perm.owner == config.KIT_USER, key           # the service user writes its own state
        if key.startswith("etc"):
            assert perm.owner == "root", key                    # never the service user's in /etc


# ---------------------------------------------------------------- F-107: the root units' confinement


def _directives(name: str) -> dict:
    out = {}
    for line in (ROOT / "install" / "systemd" / name).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def test_f107_the_backup_unit_is_read_only_but_for_what_it_writes():
    d = _directives("filament-kit-backup.service")
    assert d["ProtectSystem"] == "strict" and d["ProtectHome"] == "yes"
    paths = d["ReadWritePaths"].split()
    assert paths == ["/var/backups/filament-kit", "-/var/lib/filament-kit", "-/var/lib/spoolman"]
    assert not any(p.lstrip("-").startswith("/var/lib/filament-kit/") for p in paths)   # never below the state folder
    assert d["PrivateTmp"] == "yes" and d["NoNewPrivileges"] == "yes"


def test_f107_the_setup_job_unit_protects_what_an_installer_may_leave_alone():
    d = _directives("filament-kit-setup-job@.service")
    assert d["ProtectSystem"] == "full" and d["ReadWritePaths"].split() == ["/etc", "/usr"]
    assert d["ProtectHome"] == "read-only" and d["NoNewPrivileges"] == "yes"
    for k in ("RestrictSUIDSGID", "ProtectKernelTunables", "ProtectKernelModules", "User"):
        assert k not in d, k
    assert d["ExecStart"].endswith("-m filament_kit.setup_helper job-run %i")


# ---------------------------------------------------------------- P1 class: every path-based file operation in root code


# The modules root runs (the root command line, the root helper, modules apply, the event store and the alerts files
# it writes as root, the Enterprise file helpers): every path-based file operation in them is listed here with the
# reason it is safe. A new one fails the test until it goes through safe_fs/a folder descriptor or is added with its
# reason. Calls with dir_fd= (relative to a descriptor) are not path-based and are not listed.
ROOT_MODULES = ("cli.py", "setup_helper.py", "events.py", "event_sink.py", "enterprise/policy.py",
                "enterprise/secrets_store.py", "pairing.py", "apply.py", "nofollow.py", "bridge/printer_report.py",
                "config.py", "safe_fs.py", "locks.py", "perms.py", "enterprise/certs.py", "enterprise/sessions.py",
                "enterprise/users.py", "setup_code.py", "alerts.py", "alerts_api.py")
OS_OPS = {"chmod", "chown", "lchown", "open", "rename", "replace", "unlink", "remove", "mkdir", "makedirs", "walk",
          "fwalk", "rmdir", "link", "symlink", "truncate", "renames", "removedirs"}
PATH_OPS = {"write_text", "write_bytes", "mkdir", "chmod", "unlink", "touch", "rmdir", "lchmod", "symlink_to",
            "hardlink_to"}
TMP_OPS = {"mkstemp", "mkdtemp", "NamedTemporaryFile", "TemporaryFile", "TemporaryDirectory"}

ETC = "in the settings folder (/etc/filament-kit): root's, 2750, its group may not write: no service user plants a name"
SYS = "a system path only root changes (/etc/systemd, /etc/nginx, /etc/udev, /opt, /run, /var/backups)"
WIN = "the branch where safe_fs is not supported (a Windows dev machine): a Linux root never takes it"
NONROOT = "the branch for a process that is not root; root took the safe_fs branch above"
TRUSTED = "the trusted root itself (the state or settings folder), whose parent only root changes"
OPERATOR = "a path the operator names on the command line (sudo's own user chose it)"
PRIMITIVE = "the anchoring primitive: opens a trusted base without following its last part"
DIR_FD = "a _Dir method: relative to the store folder's descriptor on POSIX (the path form is Windows only)"
WEB = "the module helpers for the web unit's own files (web/event_outbox.py, web/push.py: never root) and Windows"
NOFILE = "reads no file and writes none"
ROOTONLY = "a root-only folder (the backups folder, /run/filament-kit-setup): no service user can plant a name"

ALLOW: dict[tuple[str, str, str], tuple[int, str]] = {
    ("alerts.py", "filesystems", "shutil.disk_usage"): (1, NOFILE),
    ("alerts.py", "save", ".mkdir"): (1, TRUSTED + " (alerts.xml is directly in it); the write is EventStore._atomic"),
    ("alerts_api.py", "send_test_to_all", ".mkdir"): (1, TRUSTED + "; the write is EventStore._atomic"),
    ("apply.py", "_Exec.write", ".mkdir"): (1, SYS),
    ("apply.py", "_Exec.write", ".write_bytes"): (1, SYS),
    ("apply.py", "_Exec.write", "os.chmod"): (2, SYS),
    ("apply.py", "_Exec.write", "os.replace"): (1, SYS),
    ("apply.py", "_firewall_note", "shutil.which"): (1, NOFILE),
    ("apply.py", "_put_back", ".unlink"): (1, SYS + " (nginx TLS files)"),
    ("apply.py", "_put_back", ".write_bytes"): (1, SYS + " (nginx TLS files)"),
    ("apply.py", "_put_back", "os.chmod"): (1, SYS + " (nginx TLS files)"),
    ("apply.py", "_put_back", "os.replace"): (1, SYS + " (nginx TLS files)"),
    ("apply.py", "_remote_install", ".mkdir"): (2, SYS),
    ("apply.py", "_remote_install", ".unlink"): (1, SYS),
    ("apply.py", "_remote_install", ".write_bytes"): (1, SYS),
    ("apply.py", "_remote_install", "os.chmod"): (1, SYS),
    ("apply.py", "_remote_off", ".unlink"): (2, SYS),
    ("apply.py", "_station_voice", "os.unlink"): (1, "its own NamedTemporaryFile (O_EXCL, 0600, a random name)"),
    ("apply.py", "_station_voice", "tempfile.NamedTemporaryFile"): (1, "O_EXCL, 0600, a random name"),
    ("apply.py", "_step", ".unlink"): (2, SYS + " (an old udev rule, the certbot timer drop-in)"),
    ("apply.py", "_web_state", ".mkdir"): (1, TRUSTED),
    ("apply.py", "_write_enterprise_egress", ".unlink"): (1, SYS + " (the kit unit's drop-in)"),
    ("apply.py", "write_hub_dropin", ".rmdir"): (1, SYS),
    ("apply.py", "write_hub_dropin", ".unlink"): (1, SYS),
    ("bridge/printer_report.py", "read_saved", "os.open"): (1, "the kit server's read (setup console), never root"),
    ("bridge/printer_report.py", "save", ".unlink"): (1, NONROOT + " (_drop_old_as_root)"),
    ("cli.py", "_run_removal", "open"): (1, "uninstall's own stdin file in its mkdtemp folder"),
    ("cli.py", "cmd_cert", ".mkdir"): (2, ETC),
    ("cli.py", "cmd_library_add", "open"): (1, OPERATOR + "; read only"),
    ("cli.py", "cmd_local_intake_corrections_package", ".write_bytes"): (1, OPERATOR),
    ("cli.py", "cmd_reader_setup", "os.chown"): (1, OPERATOR + " (rs.out_ok checked it is a new file or theirs)"),
    ("cli.py", "cmd_restore", ".unlink"): (1, ROOTONLY + " (backup.take_upload)"),
    ("cli.py", "cmd_uninstall", ".write_text"): (1, "inside its own mkdtemp folder (0700, root's)"),
    ("cli.py", "cmd_uninstall", "shutil.rmtree"): (1, "its own mkdtemp folder (0700, root's)"),
    ("cli.py", "cmd_uninstall", "tempfile.mkdtemp"): (1, "a new 0700 folder of root's"),
    ("cli.py", "remove_key", ".unlink"): (1, ETC),
    ("cli.py", "write_key", ".mkdir"): (1, ETC),
    ("cli.py", "write_key", ".unlink"): (1, ETC),
    ("cli.py", "write_key", ".write_bytes"): (1, ETC + " (the Windows form)"),
    ("cli.py", "write_key", "os.open"): (1, ETC),
    ("cli.py", "write_key", "os.replace"): (1, ETC),
    ("cli.py", "write_key", "shutil.chown"): (1, ETC),
    ("cli.py", "write_passphrase", ".mkdir"): (1, ETC),
    ("cli.py", "write_passphrase", ".unlink"): (2, ETC),
    ("cli.py", "write_passphrase", "os.chmod"): (1, ETC),
    ("cli.py", "write_passphrase", "os.open"): (1, ETC),
    ("cli.py", "write_passphrase", "os.replace"): (1, ETC),
    ("cli.py", "write_passphrase", "shutil.chown"): (1, ETC),
    ("config.py", "_open_save_lock", ".mkdir"): (1, ETC),
    ("config.py", "_open_save_lock", "open"): (1, WIN),
    ("config.py", "_set_aside", ".unlink"): (1, ETC),
    ("config.py", "_set_aside", "os.replace"): (2, ETC),
    ("config.py", "_write", ".mkdir"): (1, ETC),
    ("config.py", "_write", ".unlink"): (2, ETC),
    ("config.py", "_write", "os.chmod"): (1, ETC + " (a folder the table does not name: a dev machine)"),
    ("config.py", "_write", "os.replace"): (1, ETC),
    ("config.py", "_write", "tempfile.mkstemp"): (1, ETC),
    ("enterprise/certs.py", "cert_ca_bundle", ".unlink"): (2, ETC),
    ("enterprise/certs.py", "cert_upload", ".unlink"): (1, ETC),
    ("enterprise/policy.py", "_chgrp_kit", "os.chown"): (1, WIN),
    ("enterprise/policy.py", "_locked_file", ".mkdir"): (1, WIN),
    ("enterprise/policy.py", "_locked_file", "os.open"): (2, WIN),
    ("enterprise/policy.py", "_read_nofollow", "os.open"): (1, WIN),
    ("enterprise/policy.py", "_tighten_win_acl", "shutil.which"): (1, NOFILE),
    ("enterprise/policy.py", "_write_atomic", ".mkdir"): (1, WIN),
    ("enterprise/policy.py", "_write_atomic", ".unlink"): (1, WIN),
    ("enterprise/policy.py", "_write_atomic", ".write_bytes"): (1, WIN),
    ("enterprise/policy.py", "_write_atomic", "os.chmod"): (1, WIN),
    ("enterprise/policy.py", "_write_atomic", "os.open"): (1, WIN),
    ("enterprise/policy.py", "_write_atomic", "os.replace"): (1, WIN),
    ("enterprise/secrets_store.py", "commit_new_kek", "os.replace"): (1, ETC),
    ("enterprise/sessions.py", "_SealsLock.__enter__", ".mkdir"): (1, ETC),
    ("enterprise/sessions.py", "_SealsLock.__enter__", "os.open"): (1, ETC + " (and the owner is checked)"),
    ("enterprise/users.py", "_load_lockouts", ".replace"): (1, "KNOWN OPEN X-a-01 (group c owns it): a damaged "
                                                             "lockouts.xml is renamed by path in state/enterprise"),
    ("events.py", "EventStore._atomic", ".unlink"): (1, DIR_FD),
    ("events.py", "EventStore._ensure_root", ".chmod"): (1, DIR_FD),
    ("events.py", "EventStore._heal", ".unlink"): (1, DIR_FD),
    ("events.py", "EventStore.prune", ".unlink"): (1, DIR_FD),
    ("events.py", "_Dir.__init__", ".mkdir"): (1, WIN),
    ("events.py", "_Dir.chmod", "os.chmod"): (1, WIN),
    ("events.py", "_Dir.chown", "os.lchown"): (1, WIN),
    ("events.py", "_Dir.unlink", "os.unlink"): (1, WIN),
    ("events.py", "_open", "os.open"): (1, WEB),
    ("events.py", "_replace", "os.replace"): (1, WEB),
    ("events.py", "_sync_dir", "os.open"): (1, WEB),
    ("nofollow.py", "open_dir", "os.open"): (1, PRIMITIVE),
    ("pairing.py", "_locked", ".mkdir"): (1, TRUSTED),
    ("pairing.py", "_refuse_links", "os.open"): (1, NONROOT),
    ("pairing.py", "_write", ".mkdir"): (1, TRUSTED),
    ("pairing.py", "_write_atomic", "os.chmod"): (1, NONROOT),
    ("pairing.py", "_write_atomic", "os.replace"): (1, NONROOT),
    ("pairing.py", "_write_atomic", "os.unlink"): (1, NONROOT),
    ("pairing.py", "_write_atomic", "tempfile.mkstemp"): (1, NONROOT),
    ("pairing.py", "give_to_state_owner", "os.chown"): (1, WIN + " (root without dir_fd); follow_symlinks=False"),
    ("pairing.py", "hub_id", ".mkdir"): (1, TRUSTED),
    ("pairing.py", "make_cert", ".mkdir"): (1, ETC),
    ("pairing.py", "make_state_dir", ".mkdir"): (1, NONROOT),
    ("pairing.py", "open_lock", "os.open"): (2, NONROOT),
    ("safe_fs.py", "_open_base", "os.open"): (1, PRIMITIVE),
    ("safe_fs.py", "open_dir", ".mkdir"): (1, PRIMITIVE + " (the base: a trusted root)"),
    ("setup_code.py", "Lockout._read", "os.open"): (1, ETC),
    ("setup_code.py", "Lockout._update", ".mkdir"): (1, ETC),
    ("setup_code.py", "Lockout._update", "os.open"): (1, ETC),
    ("setup_code.py", "_write", ".mkdir"): (1, ETC),
    ("setup_code.py", "_write", ".unlink"): (1, ETC),
    ("setup_code.py", "_write", ".write_bytes"): (1, ETC + " (the Windows form)"),
    ("setup_code.py", "_write", "os.open"): (1, ETC),
    ("setup_code.py", "_write", "os.replace"): (1, ETC),
    ("setup_code.py", "write", ".unlink"): (2, ETC),
    ("setup_helper.py", "_acme_install", ".unlink"): (2, ETC),
    ("setup_helper.py", "_busy_text", "open"): (1, ROOTONLY + "; read only"),
    ("setup_helper.py", "_consume_pending_port", ".unlink"): (1, ETC),
    ("setup_helper.py", "_consume_pending_port", "os.open"): (1, ETC),
    ("setup_helper.py", "_job_lock", "os.open"): (1, ETC),
    ("setup_helper.py", "_port_change", ".unlink"): (1, ETC),
    ("setup_helper.py", "_report_open", "os.open"): (1, ROOTONLY + " (report.latest); O_NOFOLLOW, regular file checked"),
    ("setup_helper.py", "_write_pending_port", ".mkdir"): (1, ETC),
    ("setup_helper.py", "_write_pending_port", ".unlink"): (1, ETC),
    ("setup_helper.py", "_write_pending_port", "os.open"): (1, ETC),
    ("setup_helper.py", "_write_pending_port", "os.replace"): (1, ETC),
    ("setup_helper.py", "run_job", ".mkdir"): (1, ROOTONLY),
    ("setup_helper.py", "run_job", "os.chmod"): (1, ROOTONLY),
    ("setup_helper.py", "run_job", "os.open"): (1, ROOTONLY),
    ("setup_helper.py", "run_job", "shutil.chown"): (1, ROOTONLY),
}


def _classify(c: ast.Call) -> str | None:
    f = c.func
    if isinstance(f, ast.Name):
        return "open" if f.id == "open" else None
    if not isinstance(f, ast.Attribute):
        return None
    base = f.value.id if isinstance(f.value, ast.Name) else None
    a = f.attr
    if base == "os" and a in OS_OPS:
        if {k.arg for k in c.keywords} & {"dir_fd", "src_dir_fd", "dst_dir_fd"}:
            return None                                       # relative to a descriptor
        return f"os.{a}"
    if base == "shutil":
        return f"shutil.{a}"
    if base == "sqlite3" and a == "connect":
        return "sqlite3.connect"
    if base == "tempfile" and a in TMP_OPS:
        return f"tempfile.{a}"
    if base in ("os", "shutil", "sqlite3", "tempfile", "subprocess", "json", "re", "time"):
        return None
    if a in PATH_OPS:
        return f".{a}"
    if a in ("rename", "replace") and len(c.args) == 1 and not c.keywords:    # Path.rename/replace(target)
        return f".{a}"
    return None


def _sites() -> collections.Counter:
    found: collections.Counter = collections.Counter()
    for mod in ROOT_MODULES:
        def visit(node, qual):
            for ch in ast.iter_child_nodes(node):
                q = qual
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    q = f"{qual}.{ch.name}" if qual else ch.name
                if isinstance(ch, ast.Call):
                    op = _classify(ch)
                    if op:
                        found[(mod, q or "<module>", op)] += 1
                visit(ch, q)
        visit(ast.parse((PKG / mod).read_text(encoding="utf-8")), "")
    return found


def test_p1_every_path_based_file_operation_in_root_code_is_listed_with_its_reason():
    found = _sites()
    new = {k: n for k, n in found.items() if ALLOW.get(k, (0, ""))[0] != n}
    gone = {k: v[0] for k, v in ALLOW.items() if k not in found}
    assert new == {}, ("path-based file operations in root code that are not listed (go through safe_fs or a folder "
                       "descriptor, or list them with the reason they are safe):\n"
                       + "\n".join(f"  {m}:{q} {op} x{n}" for (m, q, op), n in sorted(new.items())))
    assert gone == {}, f"listed but no longer there (take them off ALLOW): {sorted(gone)}"
    assert all(reason.strip() for _n, reason in ALLOW.values())


def test_p1_the_event_store_has_no_path_based_operation_left_on_posix():
    """events.py: every listed site is a _Dir method or a Windows/web-unit helper, none in the store's own code."""
    for (mod, qual, _op), (_n, reason) in ALLOW.items():
        if mod == "events.py":
            assert reason in (DIR_FD, WIN, WEB), qual
