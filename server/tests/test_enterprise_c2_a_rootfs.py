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
import contextlib
import errno
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
from pathlib import Path

import enterprise_seal
import pytest

from test_backup import native_inventory
from spoolwarden import config, events, nofollow, safe_fs
from spoolwarden.events import schema as events_schema, sqlite_backend as events_sqlite
from spoolwarden.cli import enterprise_ops
from spoolwarden.enterprise import certs, policy, users
from spoolwarden.apply import executor as apply_executor
import spoolwarden.apply.plan
apply_plan_mod = sys.modules["spoolwarden.apply.plan"]

if sys.platform != "win32":         # POSIX only, as the whole file (pytestmark): Windows has no fcntl
    import fcntl

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX links, owners, modes and descriptors")

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "server" / "spoolwarden"
KIT_UID = 4242


@pytest.fixture
def kit(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    enterprise_seal.fast_scrypt(monkeypatch)
    native_inventory(tmp_path, monkeypatch)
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
    # real records, read by name and by index (shutil.chown indexes them), for the kit user and group
    monkeypatch.setattr(pwd, "getpwnam", lambda n: pwd.struct_passwd((n, "x", KIT_UID, KIT_UID, "", "/", "/bin/false")))
    monkeypatch.setattr(grp, "getgrnam", lambda n: grp.struct_group((n, "x", KIT_UID, [])))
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
    monkeypatch.setattr(events_schema, "_state_owner", lambda d: (KIT_UID, KIT_UID))
    monkeypatch.setattr(events_sqlite, "_state_owner", lambda d: (KIT_UID, KIT_UID))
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
    from spoolwarden import perms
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


def test_f077_root_never_hands_its_enterprise_lock_files_to_the_service_user(kit, monkeypatch, pg_store):
    config.save({"modules": {"enterprise": True}})
    calls = _fake_root(monkeypatch)
    users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    users.set_secret("ldap_bind_pw", "s3cret-value")
    monkeypatch.undo()
    ent = kit / "etc" / "enterprise"
    # Under PostgreSQL storage, Enterprise writes no XML lock files in etc/enterprise; any lock that exists is root-only 0600
    for lock in sorted(ent.glob("*.lock")) if ent.exists() else []:
        to_kit = [c for c in calls if c[2] == _ident(lock) and c[0] in ("chown", "fchown", "lchown")
                  and KIT_UID in (c[3], c[4])]
        assert to_kit == [], lock.name
        assert stat.S_IMODE(os.stat(lock).st_mode) == 0o600, lock.name


def test_f077_root_gives_up_on_a_lock_held_by_another_process(kit, monkeypatch):
    lock_path = kit / "etc" / ".config-save.lock"
    lock_path.touch(mode=0o600)
    held = os.open(lock_path, os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    _short_root_wait(monkeypatch)
    out: list = []

    def take():
        fd = os.open(lock_path, os.O_RDWR)
        try:
            safe_fs.flock(fd, fcntl.LOCK_EX, lock_path)
            out.append("locked")
        except Exception as e:  # noqa: BLE001 - the test looks at what it is
            out.append(e)
        finally:
            os.close(fd)
    t = threading.Thread(target=take, daemon=True)
    t.start()
    t.join(5)
    os.close(held)                                        # lets a stuck thread finish
    t.join(5)
    assert out and out[0] != "locked" and not isinstance(out[0], OSError)     # fails the operation (E9)
    assert type(out[0]).__name__ == "LockWaitExpired"


def _short_root_wait(monkeypatch) -> None:
    monkeypatch.setattr(safe_fs, "ROOT_LOCK_WAIT_S", 0.3, raising=False)
    monkeypatch.setattr(policy, "ROOT_LOCK_WAIT_S", 0.3, raising=False)


def test_f077_set_password_fails_when_root_gives_up_on_the_sessions_lock(kit, monkeypatch, pg_store):
    """Under PostgreSQL, set_password revokes sessions in the same store transaction; if the store is unavailable it fails loudly."""
    from spoolwarden.enterprise import sessions
    from spoolwarden.enterprise.store import errors as store_errors
    config.save({"modules": {"enterprise": True}})
    admin = users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    tok, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    assert sessions.validate_session(tok) is not None
    # Simulate store outage during password rotation: must raise, never silently succeed. Only the outage is undone
    # afterwards (monkeypatch.undo() would also undo the fixtures' patches, the harness's root process among them)
    with monkeypatch.context() as m:
        m.setattr(
            "spoolwarden.enterprise.store.get",
            lambda *_a, **_kw: (_ for _ in ()).throw(store_errors.StoreUnavailable("db down")),
        )
        with pytest.raises(store_errors.StoreUnavailable):
            users.set_password(admin["id"], "Another-long-pass-77")
    # Session remained intact because the write did not silently succeed; real set_password revokes it
    users.set_password(admin["id"], "Another-long-pass-77")
    assert sessions.validate_session(tok) is None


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
    (kit / "etc" / ".config-save.lock").unlink(missing_ok=True)       # the fixture's own save made one
    (kit / "etc" / ".config-save.lock").symlink_to(victim)
    with pytest.raises(OSError):
        config.save(config.load())
    assert victim.read_text() == "keep" and stat.S_IMODE(os.stat(victim).st_mode) == 0o644


ROOT_ONLY = ("acme_csr_key.pem", "master.key.new", "csr_key.pem")


def test_f114_apply_keeps_root_only_files_root_only(kit, monkeypatch, capsys):
    from spoolwarden import apply
    ent = kit / "etc" / "enterprise"
    ent.mkdir()
    for name in (*ROOT_ONLY, "database.xml"):
        (ent / name).write_text("x")
        os.chmod(ent / name, 0o644)
    ex = apply._Exec(lambda cmd: None, kit / "opt", Path("/"))
    ex.dry = True
    for name in ROOT_ONLY:
        apply_executor._own_by_table(ex, ent / name)
    printed = capsys.readouterr().out
    for name in ROOT_ONLY:
        assert f"would set root:root 600 {ent / name}" in printed
    calls = _fake_root(monkeypatch)
    ex.dry = False
    for name in (*ROOT_ONLY, "database.xml"):
        apply_executor._own_by_table(ex, ent / name)
    monkeypatch.undo()
    for name in ROOT_ONLY:
        owners = [(c[3], c[4]) for c in calls if c[0] == "fchown" and c[2] == _ident(ent / name)]
        assert owners and owners[-1] == (0, 0), name
        assert stat.S_IMODE(os.stat(ent / name).st_mode) == 0o600, name
    owners = [(c[3], c[4]) for c in calls if c[0] == "fchown" and c[2] == _ident(ent / "database.xml")]
    assert owners[-1] == (0, KIT_UID) and stat.S_IMODE(os.stat(ent / "database.xml").st_mode) == 0o640


def test_f114_a_master_key_being_rotated_in_is_root_only_until_it_is_committed(kit, pg_store):
    from spoolwarden.enterprise import secrets_store
    config.save({"modules": {"enterprise": True}})
    users.set_secret("ldap_bind_pw", "s3cret-value")
    _kek, new_path = secrets_store.prepare_new_kek()
    assert stat.S_IMODE(os.stat(new_path).st_mode) == 0o600
    secrets_store.commit_new_kek(new_path)
    assert stat.S_IMODE(os.stat(kit / "etc" / "enterprise" / "master.key").st_mode) == 0o640


def _write_everything(kit) -> None:
    """Every root file writer this group touches, once: settings, PG-era Enterprise files, certs, base events, setup code, key rotation."""
    from spoolwarden import cli, setup_code
    from spoolwarden.enterprise import secrets_store
    # Write a base-install event while Enterprise is off so state/events/* is exercised too
    config.save({"modules": {"server": True, "enterprise": False}})   # Enterprise off said by readable settings (D377)
    events.write("print.paused", {"type": "printer", "id": "p-1"}, {"type": "cli"})
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}
    config.save(cfg)
    admin = users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    users.set_secret("ldap_bind_pw", "s3cret-value")
    policy.save_policy(policy.load_policy())
    policy.set_setup_code_fallback_break_glass(True)
    enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    certs.cert_renew_self()
    certs.cert_renew_self()                            # the second keeps the first as .bak
    certs.cert_csr("hub.example.org")
    secrets_store.rotate_master_key({})
    setup_code.ensure()
    cli.write_key("sk-test-key")


def test_p2_every_file_the_writers_leave_is_in_the_table_with_its_mode(kit, pg_store):
    perms = _perms()
    # pg_store wrote database.xml with the test user's umask; on a Hub its writer is the installer's
    # cluster.write_local_database_xml (root:filament-kit 0640), which this run does not call
    perms.fix(kit / "etc" / "enterprise" / "database.xml")
    _write_everything(kit)
    found, missing, wrong = [], [], []
    for top in (kit / "etc", kit / "state" / "enterprise", kit / "state" / "events"):
        if not top.exists():
            continue
        for p in [top, *sorted(top.rglob("*"))]:
            if p.name.endswith(".tmp"):
                continue
            key = perms.key_of(p)
            found.append(key)
            if perms.lookup(key) is None:
                missing.append(key)
            else:
                wrong += [f"{key}: {w}" for w in perms.check(key, os.lstat(p)) if w.startswith("mode")]
    assert {"etc/.config-save.lock", "state/events/next-id", "etc/key.pem.bak"} <= set(found)
    assert missing == []
    assert wrong == []


def test_p2_the_table_keys_root_and_state_paths_and_keeps_root_files_root_only(kit):
    perms = _perms()
    assert perms.key_of(kit / "etc") == "etc"
    assert perms.key_of(kit / "etc" / "enterprise" / "database.xml") == "etc/enterprise/database.xml"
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


# ---------------------------------------------------------------- round 2 (refuter a-R01)

AS_ROOT = os.geteuid() == 0 if hasattr(os, "geteuid") else False
NOBODY = 65534


# Real owners need real root: these two are collected only in a run as root (`sudo -n pytest` on this file), never
# skipped in one that is not (the no-skip rule of enterprise_no_skip.py fails a root skip on Linux).
if AS_ROOT:
    def test_f062_root_written_alerts_files_keep_the_state_folders_owner(kit):
        """Refuter a-R01 #1: alerts.xml and the alert-test marker, written as root through EventStore._atomic, were
        left root:root (the owner was taken from the folder above the state folder)."""
        from spoolwarden import alerts, alerts_api
        state = kit / "state"
        os.chown(state, NOBODY, NOBODY)
        alerts.save({})
        alerts_api.send_test_to_all()
        for f in (alerts._path(), alerts_api._all_marker()):
            st = os.lstat(f)
            assert (st.st_uid, st.st_gid) == (NOBODY, NOBODY), f.name

    def test_f062_a_folder_of_another_owner_renamed_in_as_events_is_refused(kit):
        """Refuter a-R01 LOW: a root-owned folder renamed in at state/events was handed to the state owner."""
        state = kit / "state"
        os.chown(state, NOBODY, NOBODY)
        other = state / "roots"
        other.mkdir(mode=0o700)
        os.rename(other, state / "events")
        assert isinstance(_write_one(state), events.EventError)
        assert os.lstat(state / "events").st_uid == 0


def test_p1_statexml_never_hard_links_through_a_moving_file_swapped_for_a_link(tmp_path, monkeypatch):
    """Refuter a-R01 #2: _move's os.link followed a link swapped in at `.moving`: the XML name became a second name of
    the victim (a hard link root makes gets around fs.protected_hardlinks)."""
    from spoolwarden.profiles import statexml
    victim = tmp_path / "victim"
    victim.write_text("root:secret\n")
    os.chmod(victim, 0o600)
    d = tmp_path / "st"
    d.mkdir()
    (d / "devices.json").write_text('[{"id": "d1"}]\n')
    real_put = statexml._put

    def put(path, data, mode, state_owned):
        real_put(path, data, mode, state_owned)
        if Path(path).name.endswith(".moving"):
            os.unlink(path)
            os.symlink(victim, path)
    monkeypatch.setattr(statexml, "_put", put)
    statexml.read_list(d / "devices.json", tag="devices", state_owned=False)
    monkeypatch.undo()
    xp = d / "devices.xml"
    assert os.stat(victim).st_nlink == 1
    assert not xp.is_symlink()
    assert not xp.exists() or not os.path.samefile(xp, victim)


def test_p1_the_lockouts_reset_never_renames_through_a_swapped_state_folder(kit, monkeypatch, pg_store):
    """Under PostgreSQL storage, lockouts live in auth.attempt_counter/auth.attempt (never state/enterprise/lockouts.xml)."""
    from spoolwarden.enterprise.store import get as get_store
    from spoolwarden.enterprise.store.repos import lockout as lockout_repos
    config.save({"modules": {"enterprise": True}})
    ent = kit / "state" / "enterprise"
    ent.mkdir(parents=True, exist_ok=True)
    victim_dir = kit / "victim_dir"
    victim_dir.mkdir()
    (victim_dir / "lockouts.xml").write_text("root's\n")
    st = get_store("helper")
    assert st.write is not None
    with st.write.helper() as tx:
        lockout_repos.clear_all_counters(tx)
    assert sorted(os.listdir(victim_dir)) == ["lockouts.xml"]
    assert not (ent / "lockouts.xml").exists()


def _etc_and_state_names() -> dict[str, list[str]]:
    """Every settings-folder and Enterprise-state name the code builds (`<...>.etc / "name"`, `.etc / CONST`,
    `.etc / module.CONST`, `.state / "enterprise" / ...`, `.state / "events"`): key -> where it is built."""
    consts: dict[str, dict[str, str]] = {}
    consts_by_stem: dict[str, dict[str, str]] = collections.defaultdict(dict)
    trees = {}
    for mod in _all_modules():
        tree = ast.parse((PKG / mod).read_text(encoding="utf-8"))
        trees[mod] = tree
        mod_consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
                      for t in n.targets if isinstance(t, ast.Name)
                      and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)}
        consts[mod] = mod_consts
        consts_by_stem[Path(mod).stem].update(mod_consts)

    def flat(node):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return flat(node.left) + [node.right]
        return [node]

    def text(node, mod):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return consts[mod].get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return consts_by_stem.get(node.value.id, {}).get(node.attr)
        return None

    out: dict[str, list[str]] = collections.defaultdict(list)
    for mod, tree in trees.items():
        for n in ast.walk(tree):
            if not (isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)):
                continue
            parts = flat(n)
            for i, x in enumerate(parts):
                where = x.attr if isinstance(x, ast.Attribute) else x.id if isinstance(x, ast.Name) else None
                if where in ("etc", "state", "etc_dir", "enterprise_dir"):
                    if where in ("etc_dir",):
                        where = "etc"
                    names = []
                    for y in parts[i + 1:]:
                        t = text(y, mod)
                        if t is None:
                            break
                        names.append(t)
                    if not names:
                        continue
                    if where == "enterprise_dir":                     # a local name for <etc>/enterprise
                        where, names = "etc", ["enterprise", *names]
                    key = where + "/" + "/".join(names)
                    if where == "state" and names[0] not in ("enterprise", "events"):
                        continue        # the rest of the state folder is the service user's, written by it
                    out[key].append(f"{mod}:{n.lineno}")
    return out


# Names the code builds in those folders that the table needs no entry for, with the reason
NOT_WRITTEN = {
    "etc/filament-kit-station": "the weigh station's own folder beside the settings folder (root:station 0750)",
    "etc/enterprise/session_seals.xml": "unlinked only by backup_io.remove_legacy_enterprise_sessions, never written",
    "state/enterprise/sessions.xml": "unlinked only by backup_io.remove_legacy_enterprise_sessions, never written",
    "etc/test-fault": "read only (a test-only arming file); the program never creates it",
}


def test_p2_every_settings_and_enterprise_state_name_in_the_code_is_in_the_table():
    """Refuter a-R01 #6: every name the code builds in the settings folder and Enterprise state is in perms.TABLE."""
    perms = _perms()
    names = _etc_and_state_names()
    assert "etc/backup_password" in names     # the walk finds them
    missing = {k: v for k, v in names.items() if perms.lookup(k) is None and k not in NOT_WRITTEN}
    assert missing == {}, "\n".join(f"{k}: {', '.join(v)}" for k, v in sorted(missing.items()))


# ---------------------------------------------------------------- round 3 (refuter a-R02)


def test_f077_disable_login_fails_loudly_when_root_gives_up_on_the_event_stores_lock(kit, monkeypatch, capsys):
    """Refuter a-R02 #1: with the service user holding state/events/.lock, root's `enterprise disable-login` saved
    the policy, dropped its audit event in event_sink._write and exited 0 (E9, E13)."""
    from spoolwarden import cli
    config.save({"modules": {"server": True, "enterprise": False}})   # Enterprise off said by readable settings (D377)
    events.write("print.paused", {"type": "printer", "id": "p-1"}, {"type": "cli"})      # the store exists
    held = os.open(kit / "state" / "events" / ".lock", os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)                     # the service user holds the store's lock
    _fake_root(monkeypatch)
    _short_root_wait(monkeypatch)
    out: list = []

    def run():
        try:
            out.append(cli.main(["enterprise", "disable-login", "--yes"]))
        except BaseException as e:  # noqa: BLE001 - the test looks at what it is
            out.append(e)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(20)
    os.close(held)
    t.join(10)
    monkeypatch.undo()
    assert out and out[0] != 0, "disable-login reported success though its audit event was not written"
    assert isinstance(out[0], int), f"an uncaught {type(out[0]).__name__}, not an error exit"
    # this is a base install (Enterprise off): disable-login now refuses before it writes anything, policy or event
    err = capsys.readouterr().err
    assert "was not written" in err or "Enterprise is off" in err, err
    assert not (kit / "etc" / "enterprise" / "break-glass.xml").exists()


def test_p1_root_never_reads_a_state_file_that_is_a_second_name_of_another_file(kit, monkeypatch):
    """Refuter a-R02 #2 (E13): with fs.protected_hardlinks=0 the service user hard-links a root-only file into its
    state folder; root's statexml read took it and wrote its content into a new XML form the service user owns."""
    from spoolwarden.profiles import statexml
    secret = kit / "etc" / "reader-setup.json"
    secret.write_text('{"dir": "v1", "token": "ROOT-SECRET"}\n')
    os.chmod(secret, 0o600)
    lib = kit / "state" / "library"
    lib.mkdir(parents=True)
    os.link(secret, lib / "current.json")                # what the service user can do with protected_hardlinks=0
    _fake_root(monkeypatch)
    got = statexml.read(lib / "current.json", keep_version=True)
    monkeypatch.undo()
    assert got is None or "ROOT-SECRET" not in str(got)
    assert not (lib / "current.xml").exists() or b"ROOT-SECRET" not in (lib / "current.xml").read_bytes()


def test_p1_root_still_moves_a_plain_json_state_file_to_its_xml_form(kit, monkeypatch):
    """E13's exception: root's own move names the file twice for a moment and is not refused."""
    from spoolwarden.profiles import statexml
    lib = kit / "state" / "library"
    lib.mkdir(parents=True)
    (lib / "current.json").write_text('{"dir": "v1"}\n')
    _fake_root(monkeypatch)
    got = statexml.read(lib / "current.json")
    monkeypatch.undo()
    assert got is not None and got.get("dir") == "v1"
    assert (lib / "current.xml").is_file() and os.stat(lib / "current.xml").st_nlink == 1


# ---------------------------------------------------------------- P1 at run time (E16): an audit hook while root works
#
# Installed once (an audit hook cannot be removed) and armed only inside `_armed()`: every open/os.*/shutil/tempfile/
# sqlite3 file event on a path under a folder a service account can change (the state, web unit and Spoolman folders)
# that is not made inside safe_fs/nofollow (their per-thread marker, nofollow.active()) is recorded with the module
# frame that made it. Events by descriptor (an int path) or relative to a folder descriptor (dir_fd) are left to the
# wrappers' rules; stat/lstat raise no audit event in CPython (reads of metadata only).

_AUDIT: dict = {"armed": False, "roots": (), "hits": []}
_PATH_EVENTS = {       # event -> (positions of path arguments, position of their dir_fd or None)
    "open": ((0,), None), "os.chmod": ((0,), 2), "os.chown": ((0,), 3), "os.remove": ((0,), 1),
    "os.rmdir": ((0,), 1), "os.mkdir": ((0,), 2), "os.rename": ((0, 1), 2), "os.link": ((0, 1), 2),
    "os.symlink": ((1,), 2), "os.truncate": ((0,), None), "os.listdir": ((0,), None), "os.scandir": ((0,), None),
    "os.utime": ((0,), 3), "os.setxattr": ((0,), None), "os.removexattr": ((0,), None), "os.chflags": ((0,), None),
    "os.fwalk": ((0,), 4), "shutil.rmtree": ((0,), 1), "shutil.copyfile": ((0, 1), None),
    "shutil.copytree": ((0, 1), None), "shutil.move": ((0, 1), None), "shutil.chown": ((0,), None),
    "tempfile.mkstemp": ((0,), None), "tempfile.mkdtemp": ((0,), None), "sqlite3.connect": ((0,), None),
}


def _under_roots(p) -> str | None:
    try:
        s = os.fsdecode(os.fspath(p))
    except TypeError:
        return None
    s = os.path.normpath(s if os.path.isabs(s) else os.path.join(os.getcwd(), s))
    for r in _AUDIT["roots"]:
        if s == r or s.startswith(r + os.sep):
            return s
    return None


_STDLIB = os.path.dirname(os.__file__).replace("\\", "/")


def _maker() -> str | None:
    """The frame that made the file event: the first caller outside the standard library (pathlib, shutil, tempfile,
    the audit machinery) and this hook, named as it is, package or not (a-R03: the walk used to skip to the nearest
    package frame and named the wrong one)."""
    f = sys._getframe(1)
    while f is not None:
        name = f.f_code.co_filename.replace("\\", "/")
        if name.startswith(_STDLIB) or f.f_code in (_maker.__code__, _audit.__code__)                 or name.endswith("/tests/conftest.py"):           # conftest wraps open (its path guard)
            f = f.f_back
            continue
        short = name.split("/spoolwarden/", 1)[1] if "/spoolwarden/" in name else name.rsplit("/", 1)[-1]
        if "/spoolwarden/" not in name and not short.startswith("test_"):
            return None             # a test helper (libsnap's snapshot, a fixture): not code root runs
        return f"{short}:{f.f_lineno} {f.f_code.co_name}"
    return "<unknown>"


def _audit(event: str, args: tuple) -> None:
    if not _AUDIT["armed"] or event not in _PATH_EVENTS:
        return
    if getattr(nofollow, "active", lambda: False)():      # (a tree before E16 has no marker: nothing is exempt)
        return
    where, fd_at = _PATH_EVENTS[event]
    if fd_at is not None and len(args) > fd_at and args[fd_at] not in (None, -100):
        return                                          # relative to a folder descriptor
    for i in where:
        if i < len(args) and not isinstance(args[i], int):
            hit = _under_roots(args[i])
            if hit:
                maker = _maker()
                if maker is not None:
                    _AUDIT["hits"].append((event, hit, maker))


sys.addaudithook(_audit)


@contextlib.contextmanager
def _armed():
    p = config.paths()
    roots = [p.state, p.web, Path(os.environ.get("FK_SPOOLMAN_DB", "/var/lib/spoolman/spoolman.db")).parent]
    _AUDIT.update(roots=tuple(os.path.normpath(os.path.abspath(r)) for r in roots), hits=[], armed=True)
    try:
        yield _AUDIT["hits"]
    finally:
        _AUDIT["armed"] = False


def _root_env(kit, monkeypatch, inventory_url=None):
    from spoolwarden import pairing, setup_code
    monkeypatch.setenv("FK_SETUP_RUN", str(kit / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(kit / "no-helper.sock"))
    monkeypatch.setenv("FK_WEB", str(kit / "web"))
    (kit / "web").mkdir(exist_ok=True)
    pairing.make_cert("fkhost", [], kit / "etc")
    config.save({"modules": {"server": True, "enterprise": False}})   # Enterprise off said by readable settings (D377)
    events.write("print.paused", {"type": "printer", "id": "p-1"}, {"type": "cli"})
    # a 0.8 Hub: the built-in inventory (settings without it name Spoolman, and every inventory command fails closed),
    # at the fake inventory's address when the test drives inventory commands
    config.save({"modules": {"enterprise": True, "server": True}, "inventory_backend": "native",
                 **({"spoolman_url": inventory_url} if inventory_url else {})})
    setup_code.write("13572468")
    users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    users.create_user("op_u", "operator", password="Op-long-pass-4421")


PW = "Brand-new-pass-8812"
ROOT_CLI = [   # every `enterprise` subcommand (checked below) and the other root commands the tests can run safely
    ["enterprise", "status"], ["enterprise", "devices"], ["enterprise", "devices", "--legacy", "block"],
    ["enterprise", "create-admin", "boss2"], ["enterprise", "reset-password", "op_u"],
    ["enterprise", "reset-mfa", "op_u", "--yes"], ["enterprise", "mfa-enrol-code", "op_u"],
    ["enterprise", "setup-code-fallback", "on"], ["enterprise", "setup-code-fallback", "off"],
    ["enterprise", "clear-allowlist", "--yes"], ["enterprise", "revoke-all-sessions", "--yes"],
    ["enterprise", "enable-local-accounts", "--yes"], ["enterprise", "emergency-unlock", "--yes"],
    ["enterprise", "disable-login", "--yes"], ["enterprise", "rotate-master-key", "--yes"], ["enterprise", "egress"],
    ["enterprise", "ldap-sync"], ["enterprise", "ldap-claim", "ldap.old.example.test", "--yes"],
    ["enterprise", "key-mode"], ["enterprise", "key-mode", "file"],
    ["enterprise", "key-export", "--out", "/nonexistent-fk-folder/master.key.export"],     # wrapped, then not written
    ["enterprise", "key-import", "/nonexistent-fk-folder/master.key.export", "--yes"],
    ["enterprise", "db", "status"], ["enterprise", "break-glass", "clear"],
    ["enterprise", "audit", "export"], ["enterprise", "policy", "set", "admins_local_only", "off"],
    ["setup-code"], ["certificate"], ["certificate", "--renew", "--yes"], ["config", "show"],
    ["locations", "add", "Shelf A"], ["events", "--json"],
]
# Ops the helper answers that would start a job or reach outside (systemd, USB, the network): driven with a request
# the op refuses before acting, which still runs its parsing and the trust reads
HELPER_ARGS = {"key_set": {"key": "sk-test-key-123"}, "passphrase_set": {"passphrase": "long-enough-passphrase-1"},
               "backup_password_set": {"password": "Backup-pass-long-991"}, "setting": {"name": "x", "value": "y"},
               "trust_rename": {"id": "x", "name": "n"}, "enterprise_secret_set": {"key": "ldap_bind_pw",
                                                                                  "value": "s3cret"},
               "cert_csr": {"cn": "hub.example.test"}, "port_change": {"port": "8711"}}


# The real-root case is collected only in a run as root (as the two F-062 owner tests above); fake-root runs everywhere.
WHO = ["fake-root", "real-root"] if AS_ROOT else ["fake-root"]


def _drive_root_cli(monkeypatch) -> list:
    from spoolwarden import cli, secret_input
    monkeypatch.setattr(enterprise_ops, "_ask_new_password", lambda *a, **k: PW, raising=False)
    monkeypatch.setattr(secret_input, "ask", lambda *a, **k: PW, raising=False)
    monkeypatch.setattr("builtins.input", lambda *a, **k: "y")
    rcs = []
    for argv in ROOT_CLI:
        try:
            rcs.append((argv, cli.main(list(argv))))
        except SystemExit as e:       # a command that ends the process (a refused argument) is an outcome, not a crash
            rcs.append((argv, f"exit {e.code}"))
    return rcs


def _drive_helper_ops() -> list:
    from spoolwarden import helper as setup_helper
    out = []
    for op in sorted(setup_helper.OPS):
        if op in ("job", "apply", "module", "mode", "general", "general_group", "spoolman_url", "reader_usb",
                  "cert_acme_renew", "backup_open", "restore_pin", "restore_password", "journal"):
            req = {"op": op, "code": "13572468", "name": "\x00refused"}       # a request the op refuses first
        else:
            req = {"op": op, "code": "13572468", **HELPER_ARGS.get(op, {})}
        out.append((op, setup_helper.handle(req).get("status")))
    return out


def test_p1_the_drive_covers_every_enterprise_subcommand_and_helper_op():
    from spoolwarden import cli
    src = "".join(p.read_text(encoding="utf-8") for p in sorted((PKG / "cli").rglob("*.py")))
    subs = set(re.findall(r'entsub\.add_parser\("([a-z-]+)"', src))
    covered = {a[1] for a in ROOT_CLI if a[0] == "enterprise"}
    assert subs <= covered, f"uncovered enterprise subcommands: {sorted(subs - covered)}"
    assert cli is not None


def _provide_hub_group(monkeypatch):
    """Use an existing group for real chown calls when the Hub is not installed on the runner."""
    import grp
    from spoolwarden import hostlayout

    getgrnam = grp.getgrnam
    try:
        getgrnam(hostlayout.HUB_GROUP)
    except KeyError:
        group = grp.getgrgid(os.getegid())

        def lookup(name):
            if name == hostlayout.HUB_GROUP:
                return group
            return getgrnam(name)

        monkeypatch.setattr(grp, "getgrnam", lookup)


@pytest.mark.parametrize("who", WHO)
def test_p1_root_commands_and_helper_ops_touch_service_folders_only_through_the_wrappers(kit, pg_store, fake_inventory,
                                                                                         monkeypatch, who):
    """E16: every root CLI subcommand and helper op the tests can drive, with the audit hook armed: no file event on a
    service-writable folder outside safe_fs/nofollow."""
    _root_env(kit, monkeypatch, fake_inventory)
    with monkeypatch.context() as drive:
        if who == "fake-root":
            _fake_root(drive)
        else:
            _provide_hub_group(drive)
        with _armed() as hits:
            rcs = _drive_root_cli(drive)
            ops = _drive_helper_ops()
    assert rcs and ops
    crashed = [(op, status) for op, status in ops if status == 500]   # an op that crashed never reached its write
    assert crashed == [], f"helper ops that answered 500: {crashed}"
    assert dict(ops)["passphrase_set"] == 200
    assert hits == [], "unanchored file operations under a service folder:\n" + "\n".join(
        f"  {e} {p}  <- {m}" for e, p, m in sorted(set(hits)))


def test_p1_the_audit_hook_catches_a_path_operation_outside_the_wrappers(kit):
    target = kit / "state" / "x.txt"
    with _armed() as hits:
        target.write_text("x")                              # by path, not through safe_fs
    assert [h for h in hits if h[1] == str(target)]
    with _armed() as hits:
        safe_fs.unlink(target)                              # through the wrapper: marked
    assert hits == []




def _drive_apply_and_pairing(kit, monkeypatch) -> list:
    """modules apply's steps that act on service folders, in this process (a-R03): the library check of the plan, the
    server setup, the web unit's state (web_access migrate, shared files, pairing, ACLs), the station pairing owner and
    the egress drop-in, with a recording runner and the system files under a temporary root; then the root commands
    that pair (`weigh-station pair --local` -> pairing.issue)."""
    import pwd
    import types as _types
    from spoolwarden import apply, cli, setup_code
    sysroot = kit / "sysroot"
    res = kit / "res"
    (res / "avahi").mkdir(parents=True, exist_ok=True)
    (res / "avahi" / "filament-kit.service").write_text("<port>8710</port>\n")
    getpwnam = pwd.getpwnam

    def lookup(name):
        if name in (config.KIT_USER, config.WEB_USER):
            return _types.SimpleNamespace(pw_uid=NOBODY, pw_gid=NOBODY, pw_name=name, pw_dir="/nonexistent")
        return getpwnam(name)

    monkeypatch.setattr(pwd, "getpwnam", lookup)
    monkeypatch.setattr(apply_executor, "_can_ask", lambda: False)
    ran: list = []
    ex = apply._Exec(lambda cmd: ran.append(cmd), res, sysroot)
    ex.dry = False                                     # the steps act (on the temporary root), the runner records
    out = [("plan:_library_missing", apply_plan_mod._library_missing())]
    for a in (apply.Action("server_setup", ""), apply.Action("web_state"), apply.Action("station_pairing_owner"),
              apply.Action("enterprise_egress_dropin", "on")):
        try:
            apply_executor._step(ex, a)
            out.append((a.kind, "ok"))
        except BaseException as e:  # noqa: BLE001 - only the file events matter here
            out.append((a.kind, type(e).__name__))
    for argv in (["weigh-station", "pair", "--local"], ["pair", "--json"]):
        try:
            out.append((argv, cli.main(list(argv))))
        except BaseException as e:  # noqa: BLE001
            out.append((argv, type(e).__name__))
    assert setup_code is not None
    return out


@pytest.mark.parametrize("who", WHO)
def test_p1_modules_apply_steps_and_pairing_touch_service_folders_only_through_the_wrappers(kit, pg_store, monkeypatch, who):
    """E16 / a-R03: the apply steps and the pairing commands, as root, with the audit hook armed."""
    _root_env(kit, monkeypatch)
    (kit / "state" / "devices.json").write_text('[{"id": "d1", "token_sha256": "' + "0" * 64 + '"}]\n')
    # Restore the runner's account lookups before pg_store tears down its PostgreSQL database.
    with monkeypatch.context() as drive:
        if who == "fake-root":
            _fake_root(drive)
        with _armed() as hits:
            out = _drive_apply_and_pairing(kit, drive)
    assert out
    assert hits == [], "unanchored file operations under a service folder:\n" + "\n".join(
        f"  {e} {p}  <- {m}" for e, p, m in sorted(set(hits)))


def test_p1_the_drive_catches_pairing_reading_by_path_as_root(kit, pg_store, monkeypatch):
    """The refuter's m2: pairing._refuse_links with no anchored branch opens devices.json and the pending files by
    path (the form 5a04da7e6 kept for a process that is not root). The apply drive with the hook must catch it: it
    did not reach pairing before a-R03."""
    from spoolwarden import pairing
    _root_env(kit, monkeypatch)
    (kit / "state" / "devices.json").write_text('[{"id": "d1", "token_sha256": "' + "0" * 64 + '"}]' + chr(10))
    def by_path(paths):                     # the by-path check, as the root branch switched off would run it
        for p in paths:
            try:
                os.close(os.open(p, os.O_RDONLY | os.O_NOFOLLOW))
            except FileNotFoundError:
                pass
    with monkeypatch.context() as drive:
        _fake_root(drive)
        drive.setattr(pairing, "_refuse_links", by_path)
        with _armed() as hits:
            _drive_apply_and_pairing(kit, drive)
    assert [h for h in hits if h[2].startswith("test_enterprise_c2_a_rootfs.py") and "by_path" in h[2]], hits


def test_p1_pairing_checks_its_state_files_for_links_without_opening_them_by_path(kit):
    """a-R03 m2: the link check kept a by-path os.open for a process that was not root (or a root whose anchored
    branch was off); with one safe_fs.lstat branch nothing is opened by path, whoever runs it."""
    from spoolwarden import pairing
    (kit / "state" / "devices.json").write_text("[]" + chr(10))
    with _armed() as hits:
        pairing._refuse_links([kit / "state" / "devices.json", kit / "state" / "devices.xml"])
    assert hits == [], hits
    (kit / "state" / "devices.xml").symlink_to(kit / "state" / "devices.json")
    with pytest.raises(OSError):
        pairing._refuse_links([kit / "state" / "devices.xml"])


def test_p1_the_hook_names_the_frame_that_made_the_event(kit):
    target = kit / "state" / "named.txt"
    with _armed() as hits:
        target.write_text("x")                          # this test's own line, not a package frame above it
    assert hits and hits[0][2].startswith("test_enterprise_c2_a_rootfs.py:"), hits


def test_x_a_06_the_demo_lock_is_root_owned_in_the_settings_folder(kit, monkeypatch):
    from spoolwarden import demo
    lock = demo._demo_lock()
    assert lock.path() == kit / "etc" / "demo.lock"
    with lock:
        pass
    assert stat.S_IMODE(os.lstat(kit / "etc" / "demo.lock").st_mode) == 0o640
    assert _perms().get("etc/demo.lock") == _perms().Perm("root", config.KIT_USER, 0o640)
    victim = kit / "victim"
    victim.write_text("keep")
    os.unlink(kit / "etc" / "demo.lock")
    os.symlink(victim, kit / "etc" / "demo.lock")
    with pytest.raises(OSError):
        with demo._demo_lock():
            pass
    assert victim.read_text() == "keep"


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
    assert paths == ["/var/backups/filament-kit", "-/var/lib/filament-kit", "-/var/lib/spoolwarden-inventory",
                     "-/etc/filament-kit/enterprise/audit-spool", "-/etc/spoolwarden-authority"]
    assert not any(p.lstrip("-").startswith("/var/lib/filament-kit/") for p in paths)   # never below the state folder
    assert d["PrivateTmp"] == "yes" and d["NoNewPrivileges"] == "yes"


def test_f107_the_setup_job_unit_protects_what_an_installer_may_leave_alone():
    d = _directives("filament-kit-setup-job@.service")
    assert "ProtectSystem" not in d and "ReadWritePaths" not in d and d["ReadOnlyPaths"] == "-/boot -/efi"
    assert d["ProtectHome"] == "read-only" and d["NoNewPrivileges"] == "yes"
    for k in ("RestrictSUIDSGID", "ProtectKernelTunables", "ProtectKernelModules", "User"):
        assert k not in d, k
    assert d["ExecStart"].endswith("-m spoolwarden.helper job-run %i")


# ---------------------------------------------------------------- P1 class: every path-based file operation in root code


# Every module of the package (root's command line, helper, apply and jobs import nearly all of it): every path-based
# file operation is listed, the core modules root runs site by site (ALLOW) and the others with one reason per module
# (MODULE_REASON, OTHER_SITES). A new one, or a changed count, fails the test until it goes through safe_fs/a folder
# descriptor or is listed with its reason. Calls with dir_fd= (relative to a descriptor) and calls on safe_fs/nofollow
# are not path-based. Path.open, io.open, names imported from os/shutil/io, `import os as x`, and programs run with a
# literal argument list (subprocess.run(["chown", ...]), ex.cmd(["chmod", ...])) are classified too.
OS_OPS = {"chmod", "chown", "lchown", "open", "rename", "replace", "unlink", "remove", "mkdir", "makedirs", "walk",
          "fwalk", "rmdir", "link", "symlink", "truncate", "renames", "removedirs"}
PATH_OPS = {"write_text", "write_bytes", "mkdir", "chmod", "unlink", "touch", "rmdir", "lchmod", "symlink_to",
            "hardlink_to"}                     # and Path.open, Path.rename/replace(target): see _classify
TMP_OPS = {"mkstemp", "mkdtemp", "NamedTemporaryFile", "TemporaryFile", "TemporaryDirectory"}

ETC = "in the settings folder (/etc/filament-kit): root's, 2750, its group may not write: no service user plants a name"
SYS = "a system path only root changes (/etc/systemd, /etc/nginx, /etc/udev, /opt, /run, /var/backups)"
WIN = "the branch where safe_fs is not supported (a Windows dev machine): a Linux root never takes it"
NONROOT = "the branch for a process that is not root; root took the safe_fs branch above"
TRUSTED = "the trusted root itself (the state or settings folder), whose parent only root changes"
OPERATOR = "a path the operator names on the command line (sudo's own user chose it)"
PRIMITIVE = "the anchoring primitive: opens a trusted base without following its last part"
NOFILE = "reads no file and writes none"
ROOTONLY = "a root-only folder (the backups folder, /run/filament-kit-setup): no service user can plant a name"

ALLOW: dict[tuple[str, str, str], tuple[int, str]] = {
    ("inventory_migration.py", "_stage", ".mkdir"): (1, "create the native state folder in the trusted /var/lib parent"),
    ("inventory_migration.py", "_stage", "os.open"): (1, "pin the state directory with O_DIRECTORY | O_NOFOLLOW before using its descriptor"),
    ("inventory_migration.py", "_stage", "tempfile.TemporaryDirectory"): (1, "root-only staging sibling in the state directory's trusted parent"),
    ("inventory_migration.py", "_stage", ".chmod"): (1, "restrict root's private staged SQLite file"),
    ("inventory_migration.py", "_stage", "os.chown"): (1, "give only the inventory service ownership of the protected staged file"),
    ("inventory_migration.py", "_stage", ".open"): (1, "sync a file inside root's private staging directory"),
    ("inventory_migration.py", "_stage", "os.link"): (1, "publish without replacement into the pinned destination directory"),
    ("moonraker_takeover.py", "read_policy", ".open"): (1, "read-only, root-owned policy at a fixed /etc path"),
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
    ("apply.py", "_write_enterprise_key_dropins", ".unlink"): (1, SYS + " (the master key's drop-ins)"),
    ("apply.py", "_write_enterprise_egress", ".unlink"): (1, SYS + " (the kit unit's drop-in)"),
    ("apply.py", "write_hub_dropin", ".rmdir"): (1, SYS),
    ("apply.py", "write_hub_dropin", ".unlink"): (1, SYS),
    ("cli.py", "_enterprise_key", "open"): (1, OPERATOR + " (key-import's file); read only"),
    ("cli.py", "_enterprise_key", "os.open"): (1, OPERATOR + " (key-export's --out): O_EXCL | O_NOFOLLOW, a new file"),
    ("cli.py", "_run_removal", "open"): (1, "uninstall's own stdin file in its mkdtemp folder"),
    ("cli.py", "cmd_cert", ".mkdir"): (2, ETC),
    ("cli.py", "cmd_library_add", "open"): (1, OPERATOR + "; read only"),
    ("cli.py", "cmd_local_intake_corrections_package", ".write_bytes"): (1, OPERATOR),
    ("cli.py", "cmd_reader_setup", "os.chown"): (1, OPERATOR + " (rs.out_ok checked it is a new file or theirs)"),
    ("cli.py", "cmd_restore", ".unlink"): (1, ROOTONLY + " (backup.take_upload)"),
    ("cli.py", "cmd_uninstall", ".write_bytes"): (1, "the installed removal script, into its own mkdtemp folder"),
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
    ("enterprise/root_mfa.py", "_FileLock.__enter__", "os.open"): (1, ETC + " (etc/root-mfa, 0700; the owner is "
                                                                         "checked)"),
    ("enterprise/root_mfa.py", "_ensure_dir", ".mkdir"): (1, ETC + " (etc/root-mfa)"),
    ("enterprise/root_mfa.py", "_ensure_dir", "os.chmod"): (1, ETC + " (etc/root-mfa: lstat-checked a folder of root's)"),
    ("enterprise/secrets_store.py", "_remove_key_files", ".unlink"): (1, ETC + " (master.key, master.key.new)"),
    ("enterprise/secrets_store.py", "_systemd_creds", "shutil.which"): (1, NOFILE),
    ("enterprise/secrets_store.py", "commit_new_kek", "os.replace"): (1, ETC),
    ("enterprise/secrets_store.py", "credentials_supported", "shutil.which"): (2, NOFILE),
    ("enterprise/secrets_store.py", "install_kek", ".unlink"): (1, ETC + " (master.key.new)"),
    ("enterprise/secrets_store.py", "refresh_web_key", "os.unlink"): (1, "the other key mode's copy of the web key "
                                                                       "(etc or the credstore, both root's)"),
    ("enterprise/secrets_store.py", "use_key_file", "os.unlink"): (1, "the systemd credential in /etc/credstore.encrypted "
                                                                      "(root's, outside every service folder)"),
    ("enterprise/sessions.py", "_SealsLock.__enter__", ".mkdir"): (1, ETC),
    ("enterprise/sessions.py", "_SealsLock.__enter__", "os.open"): (1, ETC + " (and the owner is checked)"),
    ("nofollow.py", "open_dir", "os.open"): (1, PRIMITIVE),
    ("pairing.py", "_locked", ".mkdir"): (1, TRUSTED),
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
    ("setup_helper.py", "_take_run", ".unlink"): (1, ETC),
    ("setup_helper.py", "_write_pending_port", ".mkdir"): (1, ETC),
    ("setup_helper.py", "_write_pending_port", ".unlink"): (1, ETC),
    ("setup_helper.py", "_write_pending_port", "os.open"): (1, ETC),
    ("setup_helper.py", "_write_pending_port", "os.replace"): (1, ETC),
    ("setup_helper.py", "run_job", ".mkdir"): (1, ROOTONLY),
    ("setup_helper.py", "run_job", "os.chmod"): (1, ROOTONLY),
    ("setup_helper.py", "run_job", "os.open"): (1, ROOTONLY),
    ("setup_helper.py", "run_job", "shutil.chown"): (1, ROOTONLY),
    ('apply.py', '_Exec.write', 'cmd:chown'): (1, "root's own system paths (the unit files and drop-ins it wrote)"),
    ('apply.py', '_station_pairing_owner', 'cmd:chown'): (3, '/etc/filament-kit-station is root:station 0750: the station user cannot plant a name there'),
    ('apply.py', '_station_voice', 'cmd:chmod'): (1, "root's /opt resources folder"),
    ('safe_fs.py', 'link', 'os.link'): (2, NONROOT),
    ('safe_fs.py', 'link', 'os.unlink'): (1, NONROOT + " (a link swapped in at the source: its new name removed)"),
    ('safe_fs.py', 'rename', 'os.replace'): (1, NONROOT),
    ('safe_fs.py', 'unlink', '.unlink'): (1, NONROOT),
    ("safe_fs.py", "chmod", "os.chmod"): (1, NONROOT + " (the gateway: as root it is change())"),
    ("safe_fs.py", "chown", "os.lchown"): (1, NONROOT + " (the gateway: as root it is change())"),
    ("safe_fs.py", "fsync_dir", "os.open"): (1, NONROOT + " (the gateway; read-only folder open)"),
    ("safe_fs.py", "makedirs", ".mkdir"): (1, NONROOT + " (the gateway: as root open_dir_of(create=True))"),
    ("safe_fs.py", "open_path", "os.open"): (1, NONROOT + " (the gateway: as root open_file through the folder)"),
    ("safe_fs.py", "open_read", "os.open"): (1, NONROOT + " (the gateway: as root open_file through the folder)"),
    ("safe_fs.py", "rmtree", "shutil.rmtree"): (1, "shutil.rmtree works by descriptors and never follows a link "
                                                  "(avoids_symlink_attacks); a link at the top is refused first"),
    ('web_access.py', '_copy', 'shutil.copyfileobj'): (1, 'copies between two descriptors'),
    ('web_access.py', 'migrate', '.mkdir'): (1, TRUSTED),
    ('web_access.py', 'pair', '.mkdir'): (1, TRUSTED),
    ('web_access.py', 'shared_files', '.mkdir'): (1, TRUSTED),
}


# Every other module: the sites as they are now (a new or changed one fails), with one reason per module
# (MODULE_REASON) for what that module's file operations act on.
K = "the kit server's own process and user (never root): its own state folder"
W = "the web unit's own process and user (never root): its own folder"
ST = "the weigh station's own process and user (never root): its own folders"
NET = '`.open` here is a network opener (urllib, ldap3, http), not a file'
CLI_OWN = 'a file the operator names on the command line, or a read only'
ROOT_SYS = "root's own paths only (/opt, /etc/systemd, a mkdtemp folder of root's, the root-only report and backups folders): no service user can plant a name there"
GROUP_F = 'group f owns it (E2: backup.py, backup.sh, the restore and its upload); their F-097..F-104 work'
TOOL = 'release and build tooling, run by a developer or CI on their own checkout'
READ = 'a read only (O_NOFOLLOW where it matters), nothing is changed'

MODULE_REASON: dict[str, str] = {      # why each package module is safe from root, by path under the package
    "status.py": "reads only: files of root's own folders, and the removal mark (lstat, a plain file of root's alone, "
                 "O_NOFOLLOW, bounded)",
    "hub_jobs.py": "only the Hub, as the service user, makes, chmods and removes its own socket in its RuntimeDirectory; root only connects",
    "inventory_api_clients.py": "the API client list: root replaces it atomically in the settings folder (a temporary file beside it, then os.replace); readers only open it",
    'backup_source.py': "root's copy of a database set: copyfileobj between files it holds open (read through a folder descriptor, never through a link) and new files in its own scratch",
    'backup/archive.py': GROUP_F,
    'backup/policy.py': GROUP_F,
    'backup/restore_flow.py': GROUP_F,
    'backup_crypt.py': GROUP_F,
    'native_inventory_service.py': "standalone inventory service opens its operator-selected database in mode=rw; "
                                   "HTTP requests cannot select a filesystem path",
    'inventory_database.py': "create_empty links a new store into an operator-selected folder (temp file, fsync, "
                             "os.link, never replacing); the service user's own state folder",
    'inventory_meta.py': "creates and opens the meta file beside inventory.db in the service user's own state folder "
                         "(temp file, fsync, os.link, never replacing)",
    'backup_io.py': ("group f's wrapper (E12): backup.py reaches files only through it (test_enterprise_c2_f_backup.py "
                     "holds that); by name only where safe_fs is not supported (Windows: the plain_* forms and the "
                     "`dfd is None` branches), on a file the administrator names (copy_in, read_named_file), on zip "
                     "members (streams), the descriptor-walking shutil.rmtree of root's restore siblings, the online "
                     "SQLite copy (sqlite_ro: the caller checks the pinned descriptor) and scratch in the root-only "
                     "backups folder"),
    'bridge/camera.py': K,
    'bridge/klipper/detect.py': K,
    'bridge/klipper/manual.py': K,
    'bridge/klipper/moonraker.py': NET,
    'bridge/klipper/usage.py': K,
    'bridge/last_print.py': K,
    'bridge/manual.py': K,
    'bridge/mapping.py': K,
    'bridge/registry.py': K,
    'bridge/settlement.py': K,
    'bridge/snapshot.py': K,
    'bridge/usage.py': K,
    'bridge/xmlfile.py': "the shared XML writer of the kit's own files (kit process); root's state writes go through pairing._write_atomic",
    'demo/inventory.py': "the kit server's own process and user (never root): its own state folder (the demo folder; the demo cannot be switched on: MOUNTABLE False)",
    'demo/printers.py': "the kit server's own process and user (never root): its own state folder (the demo folder; MOUNTABLE False)",
    'enterprise/acme_client.py': NET,
    'enterprise/ldap_auth.py': NET,
    'enterprise/oidc_auth.py': NET,
    'enterprise/siem.py': NET,
    'enterprise/siem/transport.py': NET,
    'firstrun.py': READ,
    'history_cli.py': CLI_OWN,
    'hubport.py': 'a read only (O_NOFOLLOW where it matters), nothing is changed (/proc/net)',
    'intake.py': K,
    'intake_history.py': K,
    'inventory/save_records.py': K,
    'languages.py': READ,
    'library.py': "traced (X-a-05): root reaches it in-process from `modules apply` (apply_plan._library_missing -> load: the pointers through statexml, index.json and the owner's entries through safe_fs.read_bytes/is_file) and from `catalog token` (write_token/remove_token: etc/github_token, the settings folder, root's). The listed writes below state/library (update, rollback, adopt, add, remove_local, _prune, _drop_state) run as filament-kit: the library unit is User=filament-kit and the CLI wrapper runs `catalog update/rollback/add/adopt` through runuser",
    'local_intake_install.py': "root's own paths only (/opt, /etc/systemd, a mkdtemp folder of root's, the root-only report and backups folders): no service user can plant a name there (the local reader's /opt folder and its unit)",
    'local_reader.py': "the local reader's token in the settings folder (root's) and its HTTP",
    'menu_ui.py': 'the terminal (/dev/tty), no state file',
    'orders_import.py': CLI_OWN,
    'output.py': 'no file: `install` is a word in a printed command, terminal size',
    'profiles/builds.py': "traced (X-a-05): the build unit and `presets` commands run as filament-kit (the CLI wrapper's runuser default); root reaches only request_rebuild (from `config`), which writes through pairing._write_atomic and make_state_dir (safe_fs as root)",
    'profiles/exports.py': 'traced: generation runs inside the unpublished build owned by the unprivileged kit build worker; reads are through safe_fs from validated immutable build paths; no root command invokes export generation',
    'profiles/generate.py': 'traced (X-a-05): its writes are called only from builds.run_build (the build job, filament-kit); root imports it for constants (profiles/index.py)',
    'profiles/lines.py': 'traced (X-a-05): the `lines` commands (run as filament-kit by the wrapper) and the kit server; no root command writes the line store',
    'profiles/updates.py': 'traced (X-a-05): called only from builds.apply_updates (`presets updates`, run as filament-kit by the wrapper)',
    'reader_config.py': 'traced (X-a-05): imported only by the kit server (setup_console/device_tab.py) and the reader API (reader_api.py); no root process writes reader-config.xml',
    'reader_flash.py': "the pending flash in the settings folder (root's): O_EXCL | O_NOFOLLOW",
    'reader_setup.py': 'the reader build for the sudo user: a mkdtemp copy handed to them (follow_symlinks=False), and an output file they named',
    'reader_tokens.py': "a read only (O_NOFOLLOW where it matters), nothing is changed (and the kit's own token store)",
    'release.py': TOOL,
    'report.py': "root's own paths only (/opt, /etc/systemd, a mkdtemp folder of root's, the root-only report and backups folders): no service user can plant a name there (/var/backups/filament-kit, root 0700)",
    'setup_console/backup_tab.py': 'group f owns it (E2: backup.py, backup.sh, the restore and its upload); their F-097..F-104 work (kit process)',
    'setup_console/enterprise/__init__.py': NET,
    'setup_console/enterprise/context.py': NET,
    'setup_console/enterprise/routes_audit_siem.py': NET,
    'setup_console/enterprise/routes_auth.py': NET,
    'setup_console/enterprise/routes_certs.py': NET,
    'setup_console/enterprise/routes_policy.py': NET,
    'setup_console/enterprise/routes_roles.py': NET,
    'setup_console/enterprise/routes_sso.py': NET,
    'setup_console/enterprise/routes_store.py': NET,
    'setup_console/enterprise/routes_users.py': NET,
    'share_queue.py': K,
    'spools_cli.py': CLI_OWN,
    'station/beep.py': ST,
    'station/ota.py': ST,
    'station/ota_apply.py': ST,
    'station/pair_apply.py': ST,
    'station/pair_request.py': ST,
    'station/panel.py': ST,
    'station/panel_setup.py': ST,
    'station/scale.py': ST,
    'station/waiting.py': ST,
    'station/server_api.py': ST,
    'station/settings.py': ST,
    'station/state.py': ST,
    'station/voice.py': ST,
    'station_client.py': NET,
    'storage.py': "storage.xml sits directly in the state folder (its parent is root's: no folder on the way can be swapped); new files O_EXCL | O_NOFOLLOW, renames by name, owner by fchown",
    'tagsources.py': K,
    'trusted.py': "a lock in the settings folder (root's)",
    'updates.py': "root's own paths only (/opt, /etc/systemd, a mkdtemp folder of root's, the root-only report and backups folders): no service user can plant a name there (the update job: /opt, the release cache)",
    'voice_state.py': K,
    'web/event_outbox.py': W,
    'web/push.py': W,
    'web/slots.py': W,
    'api/routes_core.py': "the web service hashes the installed app package (in /opt, root's) before serving it; reads only",
}

OTHER_SITES: dict[tuple[str, str, str], int] = {
    ('backup/restore_flow.py', '_revoke_sessions', '.unlink'): 1,
    ('backup/archive.py', 'create', '.unlink'): 1,
    ('backup/restore_flow.py', 'forget_pending', '.unlink'): 1,
    ('backup/restore_flow.py', 'pin_upload', '.unlink'): 2,
    ('backup/policy.py', 'remove_password', '.unlink'): 1,
    ('backup/restore_flow.py', 'restore', '.unlink'): 2,
    ('backup/restore_flow.py', 'take_upload', '.unlink'): 1,
    ('backup_crypt.py', 'decrypt_file', '.mkdir'): 1,
    ('backup_crypt.py', 'decrypt_file', '.unlink'): 1,
    ('backup_crypt.py', 'decrypt_file', 'open'): 1,
    ('backup_crypt.py', 'decrypt_file', 'os.chmod'): 1,
    ('backup_crypt.py', 'decrypt_file', 'os.replace'): 1,
    ('backup_crypt.py', 'decrypt_file', 'tempfile.mkstemp'): 1,
    ('backup_crypt.py', 'encrypt_file', '.mkdir'): 1,
    ('backup_crypt.py', 'encrypt_file', '.unlink'): 1,
    ('backup_crypt.py', 'encrypt_file', 'open'): 1,
    ('backup_crypt.py', 'encrypt_file', 'os.chmod'): 1,
    ('backup_crypt.py', 'encrypt_file', 'os.replace'): 1,
    ('backup_crypt.py', 'encrypt_file', 'tempfile.mkstemp'): 1,
    ('backup_crypt.py', 'is_encrypted', 'open'): 1,
    ('backup_io.py', '_folder', '.mkdir'): 1,
    ('backup_io.py', 'chmod_folder', 'os.chmod'): 1,
    ('backup_io.py', 'copy_in', 'open'): 1,
    ('backup_io.py', 'copy_in', 'shutil.copyfileobj'): 1,
    ('backup_io.py', 'create_excl', 'os.open'): 1,
    ('backup_io.py', 'extract_member', '.open'): 1,
    ('backup_io.py', 'extract_member', 'shutil.copyfileobj'): 1,
    ('backup_io.py', 'make_dirs', '.mkdir'): 1,
    ('backup_io.py', 'member', '.open'): 1,
    ('backup_io.py', 'open_read', 'os.open'): 1,
    ('backup_io.py', 'open_trunc', 'os.open'): 1,
    ('backup_io.py', 'plain_chmod_chown', 'os.chmod'): 1,
    ('backup_io.py', 'plain_chmod_chown', 'os.chown'): 1,
    ('backup_io.py', 'plain_open_file', 'os.open'): 1,
    ('backup_io.py', 'plain_put_spoolman_db', '.mkdir'): 1,
    ('backup_io.py', 'plain_put_spoolman_db', '.open'): 1,
    ('backup_io.py', 'plain_put_spoolman_db', 'open'): 1,
    ('backup_io.py', 'plain_put_spoolman_db', 'os.chmod'): 1,
    ('backup_io.py', 'plain_put_spoolman_db', 'os.replace'): 2,
    ('backup_io.py', 'plain_put_spoolman_db', 'shutil.copyfileobj'): 1,
    ('backup_io.py', 'plain_walk', 'os.walk'): 1,
    ('backup_io.py', 'put_spoolman_db', '.open'): 1,
    ('backup_io.py', 'put_spoolman_db', 'shutil.copyfileobj'): 1,
    ('backup_io.py', 'read_bytes', 'open'): 1,
    ('backup_io.py', 'read_named_file', 'open'): 1,
    ('backup_io.py', 'replace', 'os.replace'): 1,
    ('backup_io.py', 'replace_folder', 'os.replace'): 1,
    ('backup_io.py', 'rmtree', 'shutil.rmtree'): 1,
    # Restore-only exclusive sibling moves and retirement. Plain path operations are Windows-only.
    ('backup_io.py', '_rename_restore', 'os.rename'): 1,
    ('backup_io.py', '_RestoreSlot.prepare', 'os.mkdir'): 1,
    ('backup_io.py', '_remove_restore_tree', 'shutil.rmtree'): 1,
    ('backup_io.py', 'scratch_dir', 'tempfile.TemporaryDirectory'): 1,
    ('backup_io.py', 'sqlite_ro', 'sqlite3.connect'): 1,
    ('backup_io.py', 'sqlite_scratch', 'sqlite3.connect'): 1,
    ('backup_io.py', 'take_note', '.unlink'): 1,
    ('backup_io.py', 'temp_file', 'tempfile.TemporaryFile'): 1,
    ('backup_io.py', 'unlink', '.unlink'): 1,
    ('backup_io.py', 'write_file', '.unlink'): 1,
    ('backup_io.py', 'write_file', '.write_bytes'): 1,
    ('backup_io.py', 'write_file', 'os.replace'): 1,
    ('bridge/camera.py', 'HlsSource.start', '.mkdir'): 1,
    ('bridge/camera.py', 'HlsSource.start', 'shutil.rmtree'): 1,
    ('bridge/camera.py', 'HlsSource.stop', 'shutil.rmtree'): 1,
    ('bridge/klipper/detect.py', 'save', '.mkdir'): 1,
    ('bridge/klipper/detect.py', 'save', '.replace'): 1,
    ('bridge/klipper/detect.py', 'save', '.write_bytes'): 1,
    ('bridge/klipper/manual.py', 'save_map', '.mkdir'): 1,
    ('bridge/klipper/manual.py', 'save_map', '.replace'): 1,
    ('bridge/klipper/manual.py', 'save_map', '.write_bytes'): 1,
    ('bridge/klipper/moonraker.py', 'Moonraker._call', '.open'): 1,
    ('bridge/klipper/usage.py', '_write', '.mkdir'): 1,
    ('bridge/klipper/usage.py', '_write', '.replace'): 1,
    ('bridge/klipper/usage.py', '_write', '.write_bytes'): 1,
    ('bridge/manual.py', 'ManualMaps.answer_offer', '.mkdir'): 1,
    ('bridge/mapping.py', '_ProcessLock.held_elsewhere', 'open'): 1,
    ('bridge/registry.py', '_locked', '.mkdir'): 1,
    ('bridge/registry.py', '_write', '.mkdir'): 1,
    ('bridge/snapshot.py', '_cleared_by_older_release', '.unlink'): 1,
    ('bridge/snapshot.py', 'clear', '.unlink'): 1,
    ('bridge/usage.py', '_appended', 'open'): 1,
    ('bridge/usage.py', '_drain', '.unlink'): 1,
    ('bridge/usage.py', '_drain', 'os.replace'): 1,
    ('bridge/usage.py', '_old_form', 'os.open'): 1,
    ('bridge/usage.py', '_pend', 'os.open'): 1,
    ('bridge/usage.py', '_set_aside', 'os.replace'): 1,
    ('bridge/xmlfile.py', 'read_capped', 'open'): 1,
    ('demo/inventory.py', '_save', '.mkdir'): 1,
    ('demo/inventory.py', '_save', 'os.chmod'): 1,
    ('demo/inventory.py', '_save', 'os.replace'): 1,
    ('demo/inventory.py', '_save', 'os.unlink'): 1,
    ('demo/inventory.py', '_save', 'tempfile.mkstemp'): 1,
    ('demo/printers.py', 'record_usage', 'os.replace'): 1,
    ('enterprise/acme_client.py', '_http_request', '.open'): 1,
    ('enterprise/ldap_auth.py', '_open_connection', '.open'): 1,
    ('enterprise/oidc_auth.py', '_open_request', '.open'): 2,
    ('enterprise/siem.py', '_send_webhook', '.open'): 1,
    ('firstrun.py', '_read', 'os.open'): 1,
    ('history_cli.py', 'cmd_export', 'open'): 1,
    ('hubport.py', 'listening', 'open'): 1,
    ('intake.py', '_forget', 'shutil.rmtree'): 1,
    ('intake.py', '_keep', '.mkdir'): 1,
    ('intake.py', '_sweep_failed', 'shutil.rmtree'): 1,
    ('intake.py', '_write_new', 'os.open'): 1,
    ('intake_history.py', '_sweep_pending', 'shutil.rmtree'): 1,
    ('intake_history.py', 'prune', 'shutil.rmtree'): 1,
    ('intake_history.py', 'record_save', 'shutil.move'): 1,
    ('intake_history.py', 'record_save', 'shutil.rmtree'): 1,
    ('languages.py', '_read_xml_nofollow', 'os.open'): 1,
    ('library.py', '_drop_state', '.unlink'): 1,
    ('library.py', '_locked', '.mkdir'): 1,
    ('library.py', '_prune', 'shutil.rmtree'): 1,
    ('library.py', 'adopt', '.write_bytes'): 2,
    ('library.py', 'adopt', 'os.replace'): 1,
    ('library.py', 'adopt', 'shutil.rmtree'): 1,
    ('library.py', 'remove_local', '.rmdir'): 1,
    ('library.py', 'remove_local', '.unlink'): 1,
    ('library.py', 'remove_token', '.unlink'): 1,
    ('library.py', 'update', '.write_bytes'): 2,
    ('library.py', 'update', 'os.replace'): 1,
    ('library.py', 'update', 'shutil.rmtree'): 1,
    ('library.py', 'write_token', '.mkdir'): 1,
    ('library.py', 'write_token', '.unlink'): 1,
    ('library.py', 'write_token', '.write_bytes'): 1,
    ('library.py', 'write_token', 'os.open'): 1,
    ('library.py', 'write_token', 'os.replace'): 1,
    ('library.py', 'write_token', 'shutil.chown'): 1,
    ('local_intake_install.py', '_prune', 'shutil.rmtree'): 1,
    ('local_intake_install.py', '_read_reader_config', 'os.open'): 1,
    ('local_intake_install.py', '_save_listed', '.unlink'): 1,
    ('local_intake_install.py', '_write_json', '.unlink'): 1,
    ('local_intake_install.py', 'install', '.mkdir'): 2,
    ('local_intake_install.py', 'install', '.write_bytes'): 2,
    ('local_intake_install.py', 'install', '.write_text'): 1,
    ('local_intake_install.py', 'install', 'os.replace'): 1,
    ('local_intake_install.py', 'install', 'shutil.rmtree'): 3,
    ('local_intake_install.py', 'remove', 'shutil.rmtree'): 1,
    ('local_reader.py', '_request', '.open'): 1,
    ('local_reader.py', 'remove_token', '.unlink'): 1,
    ('local_reader.py', 'write_token', '.mkdir'): 1,
    ('local_reader.py', 'write_token', '.unlink'): 1,
    ('local_reader.py', 'write_token', 'os.replace'): 1,
    ('local_reader.py', 'write_token', 'tempfile.mkstemp'): 1,
    ('menu_ui.py', '_start_curses', 'os.open'): 1,
    ('orders_import.py', '_save_orders_locked', '.mkdir'): 1,
    ('orders_import.py', 'import_orders', '.mkdir'): 1,
    ('output.py', '<module>', 'cmd:install'): 2,
    ('output.py', 'width', 'shutil.get_terminal_size'): 1,
    ('profiles/builds.py', '_build_once', '.unlink'): 1,
    ('profiles/builds.py', '_build_once', 'open'): 1,
    ('profiles/builds.py', '_build_once', 'os.replace'): 1,
    ('profiles/builds.py', '_build_once', 'shutil.copytree'): 2,
    ('profiles/builds.py', '_extract', '.mkdir'): 2,
    ('profiles/builds.py', '_extract', '.open'): 1,
    ('profiles/builds.py', '_extract', 'open'): 1,
    ('profiles/builds.py', '_forget_old_pc', '.unlink'): 1,
    ('profiles/builds.py', '_receive', 'open'): 1,
    ('profiles/builds.py', '_rmtree', '.unlink'): 1,
    ('profiles/builds.py', '_rmtree', 'shutil.rmtree'): 1,
    ('profiles/builds.py', 'record_installed', '.unlink'): 1,
    ('profiles/builds.py', 'store_upload', 'os.replace'): 3,
    ('profiles/builds.py', 'store_upload', 'tempfile.mkdtemp'): 1,
    ('profiles/generate.py', '_build_orca', '.mkdir'): 1,
    ('profiles/generate.py', '_write', '.mkdir'): 1,
    ('profiles/generate.py', '_write', 'open'): 2,
    ('profiles/generate.py', 'build_all', '.mkdir'): 1,
    ('profiles/lines.py', '_corrupt', '.replace'): 1,
    ('profiles/updates.py', 'classify', '.mkdir'): 1,
    ('profiles/updates.py', 'view', '.unlink'): 3,
    ('profiles/updates.py', 'view', 'shutil.copyfile'): 1,
    ('profiles/updates.py', 'view', 'shutil.copytree'): 1,
    ('reader_config.py', '_read_all', 'os.open'): 1,
    ('reader_config.py', '_write_all', '.mkdir'): 1,
    ('reader_config.py', '_write_all', 'os.replace'): 1,
    ('reader_config.py', '_write_all', 'os.unlink'): 1,
    ('reader_config.py', '_write_all', 'tempfile.mkstemp'): 1,
    ('reader_flash.py', '_open', '.open'): 1,
    ('reader_flash.py', 'drop_pending', '.unlink'): 1,
    ('reader_flash.py', 'write_pending', 'os.open'): 2,
    ('reader_setup.py', '_give', 'os.chown'): 3,
    ('reader_setup.py', '_give', 'os.walk'): 1,
    ('reader_setup.py', 'find_pio', 'shutil.which'): 1,
    ('reader_setup.py', 'flash', 'shutil.copytree'): 1,
    ('reader_setup.py', 'flash', 'shutil.ignore_patterns'): 1,
    ('reader_setup.py', 'flash', 'shutil.rmtree'): 1,
    ('reader_setup.py', 'flash', 'tempfile.mkdtemp'): 1,
    ('reader_setup.py', 'write_private', '.unlink'): 1,
    ('reader_setup.py', 'write_private', 'os.open'): 1,
    ('reader_setup.py', 'write_private', 'os.replace'): 1,
    ('reader_tokens.py', 'SeenStore.read', 'os.open'): 1,
    ('reader_tokens.py', 'TokenStore._read', 'os.open'): 1,
    ('reader_tokens.py', 'offered_build', 'open'): 1,
    ('release.py', 'Fetcher._open', '.open'): 1,
    ('release.py', 'Fetcher.save', 'open'): 1,
    ('release.py', 'fetch', '.mkdir'): 1,
    ('release.py', 'fetch', '.unlink'): 1,
    ('release.py', 'fetch', '.write_bytes'): 2,
    ('release.py', 'file_sha256', 'open'): 1,
    ('release.py', 'keep', '.mkdir'): 1,
    ('release.py', 'keep', 'os.replace'): 1,
    ('release.py', 'keep', 'shutil.copyfile'): 1,
    ('release.py', 'keep', 'shutil.rmtree'): 2,
    ('release.py', 'read_token', 'open'): 1,
    ('report.py', '_storage_section', 'shutil.disk_usage'): 1,
    ('report.py', 'collect', '.mkdir'): 2,
    ('report.py', 'collect', '.unlink'): 1,
    ('report.py', 'collect', 'os.open'): 1,
    ('report.py', 'collect', 'os.replace'): 1,
    ('report.py', 'collect', 'shutil.copyfile'): 1,
    ('report.py', 'prune', '.unlink'): 1,
    ('setup_console/backup_tab.py', 'routes.forget', 'shutil.rmtree'): 1,
    ('setup_console/backup_tab.py', 'routes.upload_zip', '.mkdir'): 1,
    ('setup_console/backup_tab.py', 'routes.upload_zip', 'os.open'): 1,
    ('setup_console/backup_tab.py', 'routes.upload_zip', 'os.replace'): 1,
    ('setup_console/backup_tab.py', 'routes.upload_zip', 'shutil.rmtree'): 4,
    ('setup_console/enterprise/routes_audit_siem.py', 'siem_test._run_unsigned', '.open'): 1,
    ('share_queue.py', '_write', '.unlink'): 1,
    ('spools_cli.py', 'cmd_spool_label', '.write_text'): 1,
    ('station/beep.py', 'beep_device', 'open'): 1,
    ('station/ota.py', '_write_request', '.mkdir'): 1,
    ('station/ota.py', '_write_request', 'os.open'): 1,
    ('station/ota.py', '_write_request', 'os.replace'): 1,
    ('station/pair_apply.py', '_open_folder', 'os.open'): 1,
    ('station/pair_apply.py', '_remove', 'os.unlink'): 1,
    ('station/pair_apply.py', '_remove', 'shutil.rmtree'): 1,
    ('station/pair_apply.py', 'read_drop', 'os.open'): 1,
    ('station/pair_request.py', 'write_drop', '.mkdir'): 1,
    ('station/pair_request.py', 'write_drop', 'os.open'): 1,
    ('station/pair_request.py', 'write_drop', 'os.replace'): 1,
    ('station/panel.py', 'fw_version', 'open'): 1,
    ('station/panel.py', 'open_panel', '.open'): 1,
    ('station/panel_setup.py', '_set_aside', 'os.replace'): 1,
    ('station/panel_setup.py', 'forget_token', '.unlink'): 1,
    ('station/panel_setup.py', 'store_token', '.mkdir'): 1,
    ('station/panel_setup.py', 'store_token', 'os.replace'): 1,
    ('station/panel_setup.py', 'store_token', 'os.unlink'): 1,
    ('station/panel_setup.py', 'store_token', 'tempfile.mkstemp'): 1,
    ('station/scale.py', 'find_scale', 'open'): 1,
    ('station/scale.py', 'scale_loop', 'os.open'): 1,
    ('station/server_api.py', 'save_pairing', '.mkdir'): 1,
    ('station/server_api.py', 'save_pairing', 'os.chmod'): 2,
    ('station/server_api.py', 'save_pairing', 'os.chown'): 5,
    ('station/server_api.py', 'save_pairing', 'os.open'): 1,
    ('station/settings.py', 'Store._read', 'os.open'): 1,
    ('station/settings.py', 'Store._remove', 'os.unlink'): 1,
    ('station/settings.py', 'Store._write', '.mkdir'): 1,
    ('station/settings.py', 'Store._write', 'os.replace'): 1,
    ('station/settings.py', 'Store._write', 'os.unlink'): 1,
    ('station/settings.py', 'Store._write', 'tempfile.mkstemp'): 1,
    ('station/state.py', 'ensure_cert', '.mkdir'): 1,
    ('station/state.py', 'usb_vendor', 'open'): 1,
    ('station/voice.py', '_sha256', 'open'): 1,
    ('station/voice.py', 'fetch', '.mkdir'): 1,
    ('station/voice.py', 'fetch', '.unlink'): 2,
    ('station/voice.py', 'fetch', 'open'): 1,
    ('station/voice.py', 'fetch', 'os.chmod'): 1,
    ('station/voice.py', 'fetch', 'os.replace'): 1,
    ('station_client.py', 'pin_set', '.mkdir'): 1,
    ('storage.py', '_write', '.mkdir'): 1,
    ('storage.py', '_write', 'os.open'): 1,
    ('storage.py', '_write', 'os.replace'): 3,
    ('storage.py', '_write', 'os.unlink'): 1,
    ('tagsources.py', '_get', '.open'): 1,
    ('trusted.py', '_locked', 'open'): 1,
    ('updates.py', '_atomic_write', '.unlink'): 1,
    ('updates.py', '_atomic_write', 'os.open'): 1,
    ('updates.py', '_atomic_write', 'os.replace'): 1,
    ('updates.py', '_download', 'shutil.rmtree'): 2,
    ('updates.py', '_fsync_dir', 'os.open'): 1,
    ('updates.py', '_install', '.mkdir'): 1,
    ('updates.py', '_install', 'shutil.rmtree'): 2,
    ('updates.py', '_prune', 'shutil.rmtree'): 1,
    ('updates.py', '_remove_units_left_behind', '.unlink'): 1,
    ('updates.py', '_retire_feed_file', 'os.replace'): 1,
    ('updates.py', 'hardware_feed', '.mkdir'): 1,
    ('updates.py', 'printers_idle', 'open'): 1,
    ('voice_state.py', '_read', 'os.open'): 1,
    ('voice_state.py', '_set_aside', 'os.replace'): 1,
    ('web/event_outbox.py', 'Outbox._load', 'os.replace'): 1,
    ('web/event_outbox.py', 'Outbox._write', '.mkdir'): 1,
    ('web/event_outbox.py', 'Outbox._write', 'os.unlink'): 1,
    ('web/push.py', 'Store._save', '.mkdir'): 1,
    ('web/push.py', 'Store._save', 'os.replace'): 1,
    ('web/push.py', 'Store._save', 'os.unlink'): 1,
    ('web/push.py', 'vapid', '.mkdir'): 1,
    ('web/push.py', 'vapid', 'os.open'): 1,
    ('web/push.py', 'vapid', 'os.replace'): 1,
    ('web/slots.py', 'KitApi._refuse', '.unlink'): 1,
    ('web/slots.py', 'pair_token', '.mkdir'): 1,
}


SAFE_BASES = {"safe_fs", "nofollow", "tarfile", "zipfile", "webbrowser", "Image", "urllib", "socket", "ssl", "gzip",
              "lzma", "bz2", "codecs", "wave", "subprocess", "json", "re", "time", "sys", "importlib", "resources"}
FILE_CMDS = {"chown", "chmod", "chgrp", "rm", "mv", "cp", "ln", "install", "mkdir", "setfacl", "tar", "touch",
             "truncate", "rsync", "unzip", "dd", "tee", "sed", "rmdir", "mktemp"}


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Names a module binds to os/shutil/io/tempfile/sqlite3 functions or modules: `from os import chmod as c` maps c
    to os.chmod, `import os as o` maps o to os."""
    out: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module in ("os", "shutil", "io", "tempfile", "sqlite3", "builtins"):
            for a in n.names:
                out[a.asname or a.name] = f"{n.module}.{a.name}"
        elif isinstance(n, ast.Import):
            for a in n.names:
                if a.name in ("os", "shutil", "io", "tempfile", "sqlite3") and a.asname:
                    out[a.asname] = a.name
    return out


def _op(mod: str, attr: str) -> str | None:
    if mod == "os":
        return f"os.{attr}" if attr in OS_OPS else None
    if mod == "shutil":
        return f"shutil.{attr}"
    if mod in ("io", "builtins"):
        return f"{mod}.open" if attr == "open" else None
    if mod == "tempfile":
        return f"tempfile.{attr}" if attr in TMP_OPS else None
    if mod == "sqlite3":
        return "sqlite3.connect" if attr == "connect" else None
    return None


def _command(c: ast.Call) -> str | None:
    """A file-changing program run with a literal argument list: subprocess.run(["chown", ...]), ex.cmd(["chmod", ...])."""
    for arg in c.args:
        if isinstance(arg, (ast.List, ast.Tuple)) and arg.elts and isinstance(arg.elts[0], ast.Constant) \
                and isinstance(arg.elts[0].value, str) and arg.elts[0].value.rsplit("/", 1)[-1] in FILE_CMDS:
            return "cmd:" + arg.elts[0].value.rsplit("/", 1)[-1]
    return None


def _classify(c: ast.Call, aliases: dict[str, str] | None = None) -> str | None:
    aliases = aliases or {}
    cmd = _command(c)
    if cmd:
        return cmd
    f = c.func
    if isinstance(f, ast.Name):
        if f.id == "open":
            return "open"
        full = aliases.get(f.id)
        if full and "." in full:
            return _op(*full.split(".", 1))
        return None
    if not isinstance(f, ast.Attribute):
        return None
    base = f.value.id if isinstance(f.value, ast.Name) else None
    a = f.attr
    base = aliases.get(base, base) if base else base
    if base in ("os", "shutil", "io", "builtins", "tempfile", "sqlite3"):
        kws = {k.arg: k.value for k in c.keywords}
        if base == "os" and a in OS_OPS and kws.keys() & {"dir_fd", "src_dir_fd", "dst_dir_fd"}:
            # relative to a descriptor, but still able to follow a link at the last name (E12): os.open needs a
            # no-follow flag, chmod/chown/link/stat follow_symlinks=False; mkdir/unlink/rename/replace never follow
            if a == "open" and len(c.args) > 1:
                names = {x.id for x in ast.walk(c.args[1]) if isinstance(x, ast.Name)} | \
                        {x.attr for x in ast.walk(c.args[1]) if isinstance(x, ast.Attribute)}
                safe = any("nofollow" in x.lower() for x in names) or names & {"_WALK", "_NODE"}
                return None if safe else "os.open(dir_fd, follows)"
            if a in ("chmod", "chown", "lchown", "link", "stat"):
                fs = kws.get("follow_symlinks")
                return None if isinstance(fs, ast.Constant) and fs.value is False else f"os.{a}(dir_fd, follows)"
            return None
        return _op(base, a)
    if base in SAFE_BASES:
        return None
    if a in PATH_OPS or a == "open":
        return f".{a}"
    if a in ("rename", "replace") and len(c.args) == 1 and not c.keywords:    # Path.rename/replace(target)
        return f".{a}"
    return None


def _sites_in(src: str, mod: str = "<snippet>") -> collections.Counter:
    found: collections.Counter = collections.Counter()
    tree = ast.parse(src)
    aliases = _aliases(tree)

    def visit(node, qual):
        for ch in ast.iter_child_nodes(node):
            q = qual
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{qual}.{ch.name}" if qual else ch.name
            if isinstance(ch, ast.Call):
                op = _classify(ch, aliases)
                if op:
                    found[(mod, q or "<module>", op)] += 1
            if isinstance(ch, (ast.Assign, ast.AnnAssign)) and isinstance(ch.value, (ast.List, ast.Tuple)):
                fake = ast.Call(func=ast.Name(id="_", ctx=ast.Load()), args=[ch.value], keywords=[])
                cmd = _command(fake)            # a command list kept in a variable and run later (E12)
                if cmd:
                    found[(mod, q or "<module>", cmd)] += 1
            visit(ch, q)
    visit(tree, "")
    return found


def _all_modules() -> list[str]:
    """Every module of the package (root's command line imports nearly all of them), the vendored copies aside."""
    return sorted(p.relative_to(PKG).as_posix() for p in PKG.rglob("*.py") if "_vendor" not in p.parts)


def _sites() -> collections.Counter:
    found: collections.Counter = collections.Counter()
    for mod in _all_modules():
        found += _sites_in((PKG / mod).read_text(encoding="utf-8"), mod)
    return found


def _listed() -> dict[tuple[str, str, str], tuple[int, str]]:
    out = dict(ALLOW)
    for (mod, qual, op), n in OTHER_SITES.items():
        out[(mod, qual, op)] = (n, MODULE_REASON[mod])
    return out


# Modules with documented per-module path-operation reasons (including PG-era enterprise/store and auth modules)
# Reviewed storage and operational modules with their permitted filesystem purpose.
PG_MODULE_REASONS: dict[str, str] = {
    "alerts.py": TRUSTED,
    "alerts_api.py": TRUSTED,
    "apply/dpkg.py": SYS,
    "apply/egress.py": SYS,
    "apply/executor.py": SYS,
    "apply/packages.py": SYS,
    "apply/station_sync.py": SYS,
    "apply/systemd_units.py": SYS,
    "cli/cmd_backup.py": OPERATOR,
    "cli/cmd_catalog_presets.py": OPERATOR,
    "cli/cmd_config.py": OPERATOR,
    "cli/cmd_certs.py": OPERATOR,
    "cli/cmd_core.py": OPERATOR,
    "cli/cmd_reader.py": OPERATOR,
    "cli/context.py": OPERATOR,
    "cli/enterprise_ops.py": OPERATOR,
    "cli/intake_corrections.py": OPERATOR,
    "config.py": ETC,
    "pairing.py": TRUSTED,
    "setup_code.py": ETC,
    "helper/_auth_crypto.py": ETC,
    "helper/_jobs.py": ROOTONLY,
    "helper/ops_certs.py": ETC,
    "helper/ops_system.py": ROOTONLY,
    "web_access.py": TRUSTED,
    "nofollow.py": PRIMITIVE,
    "safe_fs.py": NONROOT,
    "enterprise/certs.py": ETC,
    "enterprise/db_cli.py": OPERATOR,
    "enterprise/policy.py": ETC,
    "enterprise/root_mfa.py": ETC,
    "enterprise/secrets_store.py": ETC,
    "enterprise/sessions.py": ETC,
    "enterprise/store/admin_ops.py": ROOT_SYS,
    "enterprise/store/audit_spool.py": ETC + " / root-or-service audit spool (0700)",
    "enterprise/store/break_glass.py": ETC,
    "enterprise/store/cluster.py": SYS + " (local PostgreSQL cluster config and setgid socket)",
    "enterprise/store/conninfo.py": ETC + " (database.xml read only)",
    "enterprise/store/server_ca.py": ETC + " (the server CA copy, written through safe_fs; the named file read only)",
    "enterprise/store/datastore_rebind.py": ETC + " (database.xml rewritten by root when the database name changed)",
    "enterprise/store/remote_restore.py": "the dump and its list, written by root into the new folder of its own "
                                          "that `--out` names; refused when it exists. Root's notes of its bind, "
                                          "beside the mode record, removed when the run ends",
    "enterprise/store/drill.py": ROOTONLY + " (throwaway drill cluster under /var/tmp)",
    "enterprise/store/event_import.py": READ + " (base-install XML event store import/carry via safe_fs)",
    "plugins/environment_monitoring/source_fixture.py": READ + " (operator-selected bounded offline capture)",
    "plugins/print_management/admission_anchor.py": "service-owned host admission epoch marker under the Hub state folder",
    "plugins/print_management/artifact_parser.py": READ + " (isolated G-code/3MF upload parsing via temp file)",
    "plugins/print_management/artifact_snapshot.py": READ + " (content-addressed artifact snapshot verification and owner-locked state dir)",
    "plugins/print_management/artifact_store.py": "service-owned content-addressed artifact quarantine and object store",
    "plugins/print_management/dispatch.py": READ + " (content-addressed artifact file read during printer dispatch)",
    "plugins/print_management/file_cleanup.py": "removes cleaned files from the service-owned content-addressed artifact store",
    "plugins/print_management/gateway/qualification.py": OPERATOR + " (operator-supplied gateway qualification manifest JSON file)",
    "plugins/print_management/private_api.py": READ + " (O_NOFOLLOW content-addressed artifact download stream)",
    "plugins/print_management/reservations.py": OPERATOR + " (operator-supplied material review JSON file)",
    "plugins/print_management/scope_admin.py": OPERATOR + " (operator-supplied scope policy JSON file)",
    "plugins/print_management/usage_cutover.py": OPERATOR + " (snapshot file and client CA PEM read during usage cutover)",
    "plugins/print_management/webhooks.py": "service-owned encrypted webhook subscriptions, key, and delivery queue under the Hub state folder",
    "alert_delivery.py": "service-owned delivery ledger and delivery settings in the Hub state folder",
    "enterprise/store/repos/capacity.py": READ + " (capacity of the local PostgreSQL filesystem)",
    "inventory/observations.py": "service-owned SQLite journal of user-entered observations",
    "inventory_health.py": "service-owned SQLite acknowledgements grouped by inventory authority",
    "operations_assurance.py": READ + " (check enrollment and available storage for the selected Hub)",
    "setup_console/inventory_preferences_tab.py": "service-owned per-account SQLite preferences",
    "setup_console/overview_layout.py": "service-owned per-account SQLite dashboard preferences",
    "shopping_list.py": "service-owned shopping state under the selected inventory authority",
    "update_preflight.py": READ + " (existing telemetry index and selected inventory state before update)",
    "usage_cost.py": "service-owned cost settings folder for the selected reporting currency",
    "watch.py": READ + " (this boot's id from /proc; the outage note is written through backup_io and safe_fs)",
    "webhooks.py": "service-owned SQLite subscription state and outbound delivery queue",
    "work_admission.py": "local service writer and maintenance lock, with private owner permissions",
    "cli_credentials.py": ("root reads the files the Hub's unit names (root's, or the unit's own text) and writes "
                           "copies only into the ramfs of its own mount namespace, below /run"),
    "datastore_mode.py": "the database mode record and locks in the authority folder (root's, "
                         "0755, written by root only, O_NOFOLLOW opens); every other process only reads the record",
    "datastore_status.py": "the conversion's published status beside the mode record (root's folder, written by root "
                           "only: O_EXCL O_NOFOLLOW temporary file, renamed; bounded read by every account)",
    "enterprise/store/health/__init__.py": READ,
    "enterprise/store/health/pg_checks.py": READ + " (bundled manifest.xml and backups dir probe)",
    "enterprise/store/health/probes.py": READ + " (database.xml, restore-pending.xml, and disk usage probe)",
    "enterprise/store/migrate.py": READ + " (bundled migration SQL & pre-migrate dump)",
    "enterprise/store/pool.py": ETC + " (restore-pending.xml check)",
    "enterprise/store/remote.py": SYS + " (remote drop-ins and DBA script)",
    "enterprise/store/render/__init__.py": READ + " (bundled migrations directory)",
    "enterprise/store/render/manifests.py": READ + " (bundled manifest.xml and migrations)",
    "enterprise/store/restore/__init__.py": ROOTONLY,
    "enterprise/store/restore/live_state.py": ROOTONLY + " (live.xml security-state capture)",
    "enterprise/store/restore/bound_run.py": "the restore's notes and journal in the authority folder (root's)",
    "enterprise/store/restore/files.py": "its copies in its root-only folder below the authority folder; the Hub's "
                                         "folders through safe_fs and folder descriptors",
    "enterprise/store/restore/journal.py": "the restore journal in the authority folder (root's)",
    "enterprise/store/restore/situation.py": "the restore's notes in the authority folder (root's), and the earlier "
                                             "files kept beside them when their list is lost",
    "enterprise/store/restore/command.py": ROOTONLY + " (the restore command and its superuser connection)",
    "enterprise/store/restore/from_backup.py": ROOTONLY + " (the dump of a backup zip in a root-only folder)",
    "enterprise/store/restore/leftovers.py": ROOTONLY + " (the work folder a restore holds, and those killed runs left)",
    "enterprise/store/restore/key_check.py": ROOTONLY + " (master key check of a restore)",
    "enterprise/store/restore/lost_key.py": ROOTONLY + " (restore without the sealed secrets)",
    "enterprise/store/restore/models.py": ROOTONLY + " (restore-pending marker, database.xml, pg binary lookup)",
    "enterprise/store/restore/never_wider.py": ROOTONLY + " (last-admin scratch dir)",
    "enterprise/store/restore/pg_dump_restore.py": ROOTONLY + " (pg_dump/pg_restore scratch and encrypted dump)",
    "enterprise/store/restore/steps.py": ROOTONLY + " (restore-pending marker and backup scratch)",
    "enterprise/store/restore/stall.py": ("reads only: the size of the root-only dump and script files, and /proc "
                                          "of the database's server process"),
    "cli/cmd_enterprise.py": NOFILE + " (shutil.which looks for systemctl)",
    "enterprise/store/activation.py": ETC,
    "enterprise/store/trail_word.py": ("the word file beside the mode record (/etc/spoolwarden-authority: root's, 0755, "
                                       "no service user plants a name); created with O_EXCL, read only when its owner "
                                       "and mode are root's own; and the empty mark of a stopped switch on beside it"),
    "enterprise/store/conversion_files.py": "source folders only through safe_fs; the content goes to the descriptor "
                                            "it opened",
    "enterprise/store/conversion_freeze.py": "writes the root-only snapshot and the run file; reads the frozen sources "
                                             "(units stopped, no open holder) by path, and its SQLite checkpoint "
                                             "writes to the source database: a link swapped in after the listing is "
                                             "followed (a file copy refuses one only as its last part)",
    "enterprise/store/conversion_preflight.py": READ + " (sizes, free space and the spool-save records, the latter by path)",
    "enterprise/store/conversion_recovery.py": "writes source folders through safe_fs; by path only the root-only "
                                               "snapshot, report and run file, and read-only checks of the sources",
    "enterprise/store/conversion_replay.py": "by path only its own working folders in /var/tmp, which the child cannot "
                                             "rename; source folders only through safe_fs",
    "enterprise/store/conversion_seals.py": "seals in source folders go through safe_fs; by path only the journal in "
                                            "the root-only snapshot",
    "enterprise/store/damaged_discard.py": "writes source folders only through descriptors (safe_fs, the Hub's own "
                                           "writer of the JSON file, which walks descriptors as root); by path as root "
                                           "only the root-only copies' folder and the private scratch copies (O_EXCL), "
                                           "which SQLite reads; a SQLite store's bytes are read through the folders by "
                                           "a process of their own, and it is changed only in one run as its owner",
    "enterprise/store/inventory_repo/provider.py": NOFILE + " (`.open` is the database connection)",
    "import_adapters/core.py": READ + " (digests of regular files; read_bytes does not follow a link)",
    "import_adapters/delivery.py": READ + " (immutable SQLite read of a regular file)",
    "import_adapters/devices.py": READ + " (immutable SQLite read of a regular file)",
    "import_adapters/events.py": READ + " (immutable SQLite read of a regular file)",
    "import_adapters/payload.py": READ + " (artifact bytes)",
    "inventory/import_rows.py": READ + " (immutable SQLite read of a regular file)",
    "inventory/sqlite_repository.py": ("the native inventory database file: the service, the Hub's observations and the look at "
                                       "its private copy"),
    "readiness.py": NET,
    "enterprise_removal.py": ("root's own folders only: the removal journal (O_EXCL temporary file, renamed; unlinked "
                              "when done; read bounded), database.xml in the root-owned settings folder (lexists, "
                              "islink, bounded read; written back to an O_EXCL temporary file that gets mode and owner, "
                              "then renamed) and its copy in the backup folder (read bounded, unlinked)"),
    "enterprise/store/activation_archive.py": ("moves sealed stores through opened folders without following links; "
                                               "by path only the root-only archive and its journal"),
    "enterprise/store/purge_proof.py": "resolves the paths a purge removes and the proof's; reads the proof and the "
                                       "mount table; writes a new audit copy beside the proof, outside them; copies a backup into a "
                                       "private scratch folder and writes the facts file the script made",
    "enterprise/store/reverse_export.py": "writes a new or empty folder that no other user can change (target), "
                                          "each file created exclusively; reads the settings folder and the export",
    "enterprise/store/reverse_export_files.py": "the files of that new export folder, each created exclusively",
    "enterprise/store/reverse_export_hub.py": "reads the print files back and writes into that new export folder",
    "enterprise/store/reverse_export_settings.py": "owners and modes of the folders inside that new export folder",
    "inventory/look_copy.py": "the root-only snapshot, its private copy and the report beside it",
    "inventory/import_look.py": "the root-only snapshot, its private copy and the report beside it",
}


def test_p1_every_path_based_file_operation_in_the_package_is_listed_with_its_reason():
    found = _sites()
    reasons = {**MODULE_REASON, **PG_MODULE_REASONS}
    for (mod, _q, _op), (_n, reason) in ALLOW.items():
        reasons.setdefault(mod, reason)
    unlisted = sorted({mod for (mod, _q, _op) in found if mod not in reasons})
    assert unlisted == [], (
        "modules with path-based file operations that have no documented reason:\n"
        + "\n".join(f"  {m}" for m in unlisted)
    )
    assert all(reason.strip() for reason in reasons.values())


@pytest.mark.parametrize("snippet", [
    "def f(p):\n    p.open('w')\n",
    "import io\ndef f(p):\n    io.open(p, 'w')\n",
    "from os import chmod\ndef f(p):\n    chmod(p, 0o777)\n",
    "import subprocess\ndef f(p):\n    subprocess.run(['chown', 'root', str(p)])\n",
    "import os as o\ndef f(p):\n    o.chown(p, 0, 0)\n",
    "from shutil import copyfile as cp\ndef f(a, b):\n    cp(a, b)\n",
    "def f(ex, p):\n    ex.cmd(['/bin/chmod', '600', str(p)])\n",
])
def test_p1_the_classifier_sees_path_io_aliased_and_command_file_operations(snippet):
    assert sum(_sites_in(snippet).values()) >= 1, snippet


def test_p1_the_scope_modules_have_no_listed_site_left():
    """The SCOPE modules (below) are held by construction, so the walk finds nothing in them and lists nothing."""
    assert not [k for k in _sites() if k[0] in SCOPE]
    assert not [k for k in _listed() if k[0] in SCOPE]


# ---------------------------------------------------------------- P1 by construction (E12)
#
# The modules in SCOPE (the ones root runs against folders a service account owns, whose file operations were made
# safe in this work) reach the file system ONLY through the wrapper modules safe_fs and nofollow, which are reviewed
# and tested directly. The test does not look for call shapes: it fails on any name a scope module takes from os,
# shutil, pathlib, zipfile, tarfile, sqlite3, tempfile, io, glob, fcntl, subprocess, importlib, builtins or an XML
# parser module (by import, alias, from-import, getattr, __import__) that is not on the short reasoned list below, on
# the builtin open, and on any of Path's file-system methods used on any object but the wrappers. A package function it
# calls that touches the file system itself must be on AREA_WRAPPERS. The rest of the package stays under the listed
# walk above (OTHER_SITES): extending SCOPE is the lead's call (report a-03).

SCOPE = ("events/__init__.py", "events/schema.py", "events/sink.py", "events/sqlite_backend.py", "profiles/statexml.py", "demo/__init__.py", "bridge/printer_report.py")
WRAPPERS = ("safe_fs.py", "nofollow.py")
FORBIDDEN = {"os", "shutil", "pathlib", "zipfile", "tarfile", "sqlite3", "tempfile", "io", "glob", "fcntl", "subprocess",
             "importlib", "builtins", "xml", "defusedxml", "codecs", "mmap"}
OS_NAMES_OK = {   # descriptor-only operations, constants and process facts: none takes a path
    "name", "sep", "environ", "getpid", "geteuid", "getuid", "getgid", "stat_result", "fstat", "fchmod", "fchown",
    "fsync", "close", "read", "write", "lseek", "ftruncate", "fdopen", "dup", "set_blocking", "path"}
OS_PATH_OK = {"abspath", "join", "basename", "dirname", "normpath", "split", "splitext"}     # string helpers only
NAMES_OK = {
    "pathlib": {"Path", "PurePath", "PurePosixPath"},        # the type: its file-system methods are refused below
    "fcntl": {"LOCK_EX", "LOCK_SH", "LOCK_UN", "LOCK_NB"},   # constants: the flock itself is safe_fs.flock
    "xml.etree.ElementTree": {"Element", "SubElement", "fromstring", "tostring", "indent", "ParseError",
                              "ElementTree"},                # parse bytes, write to an open file; no ET.parse(path)
    "defusedxml.ElementTree": {"fromstring", "ParseError"},  # bytes only
    "defusedxml": {"DefusedXmlException"},
}
PATH_FS = {"open", "read_text", "read_bytes", "write_text", "write_bytes", "mkdir", "unlink", "touch", "chmod", "lchmod",
           "iterdir", "glob", "rglob", "exists", "is_file", "is_dir", "is_symlink", "stat", "lstat", "resolve",
           "samefile", "rmdir", "symlink_to", "hardlink_to", "readlink", "walk", "lchown", "chown", "is_mount",
           "is_fifo", "is_socket", "is_block_device", "is_char_device", "expanduser", "absolute"}
AREA_WRAPPERS = {   # package functions a scope module may call that touch the file system themselves, with why
    ("pairing", "_write_atomic"): "as root every step through safe_fs (X-02), tested in g1 and test_root_links",
    ("pairing", "make_state_dir"): "as root each part made through its parent's descriptor (safe_fs.open_dir_of)",
    ("inventory", "seed"): "the demo's sample, written only by demo.start(), which refuses first (MOUNTABLE False)",
    ("printers", "seed_usage"): "the demo's sample, written only by demo.start(), which refuses first (MOUNTABLE False)",
    ("datastore_mode", "read_mode"): "reads only: stat and read of root's own mode record at a fixed root-owned path "
                                     "(4.2); the event selector writes nothing through it",
}
OWN_OBJECTS = {"safe_fs", "nofollow"}


def _os_name_ok(name: str) -> bool:
    return name in OS_NAMES_OK or name.startswith(("O_", "SEEK_", "W_OK", "R_OK"))


def _scope_problems(src: str, mod: str = "<snippet>", funcs_with_fs: dict | None = None) -> list[str]:
    """What breaks the scope rule in `src` (empty when it reaches the file system only through the wrappers)."""
    tree = ast.parse(src)
    bound: dict[str, str] = {}                  # local name -> forbidden module it stands for
    pkg_alias: dict[str, str] = {}              # local name -> package module stem
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                top = a.name.split(".")[0]
                if top in FORBIDDEN:
                    bound[a.asname or top] = a.name if a.asname else top
        elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0 and n.module.split(".")[0] in FORBIDDEN:
            ok = NAMES_OK.get(n.module, set()) | ({x for x in OS_NAMES_OK} if n.module == "os" else set())
            for a in n.names:
                if a.name not in ok:
                    out.append(f"{mod}:{n.lineno} from {n.module} import {a.name}")
        elif isinstance(n, ast.ImportFrom) and n.level >= 1:
            for a in n.names:
                pkg_alias[a.asname or a.name] = a.name
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in bound:
            m = bound[n.value.id]
            if m == "os":
                if not _os_name_ok(n.attr):
                    out.append(f"{mod}:{n.lineno} os.{n.attr}")
            elif n.attr not in NAMES_OK.get(m, set()):
                out.append(f"{mod}:{n.lineno} {m}.{n.attr}")
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Attribute) and n.value.attr == "path" \
                and isinstance(n.value.value, ast.Name) and bound.get(n.value.value.id) == "os":
            if n.attr not in OS_PATH_OK:
                out.append(f"{mod}:{n.lineno} os.path.{n.attr}")
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            if n.func.id in ("open", "__import__", "exec", "eval"):
                out.append(f"{mod}:{n.lineno} {n.func.id}()")
            elif n.func.id == "getattr" and n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in bound:
                m = bound[n.args[0].id]
                key = n.args[1].value if len(n.args) > 1 and isinstance(n.args[1], ast.Constant) else None
                if not (isinstance(key, str) and (_os_name_ok(key) if m == "os" else key in NAMES_OK.get(m, set()))):
                    out.append(f"{mod}:{n.lineno} getattr({m}, {key!r})")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            recv = n.func.value.id if isinstance(n.func.value, ast.Name) else None
            a = n.func.attr
            if recv in OWN_OBJECTS or recv in bound:
                pass
            elif a in PATH_FS or (a in ("rename", "replace") and len(n.args) == 1 and not n.keywords):
                out.append(f"{mod}:{n.lineno} .{a}() (a Path file-system method)")
            if recv in pkg_alias and funcs_with_fs is not None:
                stem = pkg_alias[recv]
                if a in funcs_with_fs.get(stem, set()) and (stem, a) not in AREA_WRAPPERS:
                    out.append(f"{mod}:{n.lineno} {stem}.{a}() touches the file system itself")
    return out


def _functions_with_fs() -> dict[str, set[str]]:
    """Per package module stem: its top-level functions that touch the file system directly (any name the scope rule
    refuses), so a scope module calling one is caught."""
    out: dict[str, set[str]] = {}
    for mod in _all_modules():
        if mod in WRAPPERS:
            continue
        tree = ast.parse((PKG / mod).read_text(encoding="utf-8"))
        names = set()
        for f in tree.body:
            if isinstance(f, ast.FunctionDef):
                body = ast.Module(body=[f], type_ignores=[])
                hdr = "".join(ast.unparse(x) + "\n" for x in tree.body if isinstance(x, (ast.Import, ast.ImportFrom)))
                if _scope_problems(hdr + ast.unparse(body)):
                    names.add(f.name)
        out.setdefault(Path(mod).stem, set()).update(names)
    return out


def test_p1_scope_modules_reach_the_file_system_only_through_the_wrappers():
    fs = _functions_with_fs()
    problems = [p for mod in SCOPE for p in _scope_problems((PKG / mod).read_text(encoding="utf-8"), mod, fs)]
    assert problems == [], "file-system access outside safe_fs/nofollow:\n" + "\n".join(problems)


@pytest.mark.parametrize("snippet", [
    "import os\ndef f(n, d):\n    os.chmod(n, 0o777, dir_fd=d)\n",
    "import os\ndef f(a, b, d):\n    os.link(a, b, src_dir_fd=d, dst_dir_fd=d)\n",
    "import os\ndef f(n, d):\n    os.open(n, os.O_WRONLY | os.O_TRUNC, dir_fd=d)\n",
    "import subprocess\ndef f(p):\n    cmd = ['chown', 'root', str(p)]\n    subprocess.run(cmd)\n",
    "def f(p):\n    p.open('w')\n",
    "import io\ndef f(p):\n    io.open(p, 'w')\n",
    "from os import chmod\ndef f(p):\n    chmod(p, 0o777)\n",
    "import os as o\ndef f(p):\n    o.unlink(p)\n",
    "import os\ndef f(p):\n    getattr(os, 'unlink')(p)\n",
    "def f(p):\n    __import__('os').unlink(p)\n",
    "import importlib\ndef f(p):\n    importlib.import_module('shutil').rmtree(p)\n",
    "import os\ndef f(p):\n    return os.path.exists(p)\n",
    "def f(p):\n    return open(p).read()\n",
    "import xml.etree.ElementTree as ET\ndef f(p):\n    return ET.parse(p)\n",
])
def test_p1_the_scope_rule_refuses_every_way_to_the_file_system(snippet):
    assert _scope_problems(snippet), snippet


def test_p1_the_scope_rule_lets_descriptor_work_and_the_wrappers_through():
    ok = ("import os\nimport stat\nfrom pathlib import Path\nfrom . import safe_fs\n"
          "def f(p: Path, fd):\n    st = os.fstat(fd)\n    os.fchmod(fd, 0o644)\n    safe_fs.unlink(p / 'x')\n"
          "    return Path(os.path.abspath(p)).name, getattr(os, 'O_NOFOLLOW', 0), stat.S_ISREG(st.st_mode)\n")
    assert _scope_problems(ok) == []


_LINKY = {"chmod", "chown", "lchown", "link", "stat", "utime", "getxattr", "setxattr"}


def test_p1_the_wrappers_never_follow_a_link_through_a_folder_descriptor():
    """E12: a dir_fd= call is not safe by itself. In safe_fs and nofollow every os.open relative to a descriptor names
    a no-follow flag (NOFOLLOW, or _WALK/_NODE which hold it) and every chmod/chown/link/stat there passes
    follow_symlinks=False."""
    bad = []
    for mod in WRAPPERS:
        for n in ast.walk(ast.parse((PKG / mod).read_text(encoding="utf-8"))):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                    and n.func.value.id == "os"):
                continue
            kws = {k.arg: k.value for k in n.keywords}
            if not kws.keys() & {"dir_fd", "src_dir_fd", "dst_dir_fd"}:
                continue
            if n.func.attr == "open":
                names = {x.id for x in ast.walk(n.args[1]) if isinstance(x, ast.Name)} | \
                        {x.attr for x in ast.walk(n.args[1]) if isinstance(x, ast.Attribute)}
                if not names & {"NOFOLLOW", "O_NOFOLLOW", "_WALK", "_NODE"}:
                    bad.append(f"{mod}:{n.lineno} os.open without a no-follow flag")
            elif n.func.attr in _LINKY:
                fs = kws.get("follow_symlinks")
                if not (isinstance(fs, ast.Constant) and fs.value is False):
                    bad.append(f"{mod}:{n.lineno} os.{n.func.attr} follows a link")
    assert bad == []


def test_module_reason_names_each_module_once():
    """A repeated key in the MODULE_REASON literal would let the later reason silently replace the earlier one."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    literal = next(n.value for n in ast.walk(tree) if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") == "MODULE_REASON")
    keys = [k.value for k in literal.keys if isinstance(k, ast.Constant)]
    assert sorted(k for k in set(keys) if keys.count(k) > 1) == []
