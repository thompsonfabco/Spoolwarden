"""Root file operations on paths the service users own (F-001, F-003, F-017), what a restore must not bring back or
lose (F-040, F-041), and the root units' hardening (F-059 d).

Root is not available here: as in the reviewers' proof, `os.geteuid` is faked to 0, the service user is uid 4242, and
chown/fchown are recorded instead of run (chmod/fchmod are recorded and run). Each recorded call names the file it
would really change (its device and inode), so a call through a link or a hard link to the stand-in for a file of
root's is caught. The rest runs on the real file system as the test user."""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import sys
import types
from pathlib import Path

import pytest

from filament_kit import backup, config
from filament_kit.enterprise import policy, secrets_store, sessions, users

try:
    from filament_kit import safe_fs
except ImportError:         # the tree before the fix
    safe_fs = None

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX links, owners and modes")

ROOT = Path(__file__).resolve().parents[2]
KIT_UID = 4242


@pytest.fixture
def kit(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SPOOLMAN_DB", str(tmp_path / "spoolman" / "spoolman.db"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setattr(backup, "host", lambda: "kitbox")
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    cfg = config.load()
    cfg["modules"] = {"spoolman": True, "server": True, "enterprise": True}
    config.save(cfg)
    (tmp_path / "state" / "devices.json").write_text('[{"id": "d1"}]\n')
    os.chmod(tmp_path / "state" / "devices.json", 0o644)
    (tmp_path / "spoolman").mkdir()
    db = sqlite3.connect(tmp_path / "spoolman" / "spoolman.db")
    db.execute("create table spool (id integer, name text)")
    db.execute("insert into spool values (1, 'E2E PLA')")
    db.commit()
    db.close()
    return tmp_path


@pytest.fixture
def victim(tmp_path):
    """Stands for /etc: a folder and a file of root's, which root must never chown, chmod or write through a link."""
    d = tmp_path / "victim_root_dir"
    d.mkdir()
    os.chmod(d, 0o755)
    f = tmp_path / "victim_root_file"
    f.write_text("root:secret\n")
    os.chmod(f, 0o600)
    return types.SimpleNamespace(dir=d, file=f)


def _ident(target, follow: bool = True):
    try:
        st = os.fstat(target) if isinstance(target, int) else (os.stat(target) if follow else os.lstat(target))
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _fake_root(monkeypatch) -> list:
    """Root as `sudo spoolwarden enterprise ...` runs it; the calls that change owners or modes, recorded."""
    import grp
    import pwd
    calls: list = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=KIT_UID))
    monkeypatch.setattr(grp, "getgrnam", lambda n: types.SimpleNamespace(gr_gid=KIT_UID))
    real_chmod, real_fchmod = os.chmod, os.fchmod

    def chown(p, u, g, *, dir_fd=None, follow_symlinks=True):
        calls.append(("chown", str(p), _ident(p, follow_symlinks), u, g))

    def fchown(fd, u, g):
        calls.append(("fchown", fd, _ident(fd), u, g))

    def chmod(p, m, *, dir_fd=None, follow_symlinks=True):
        calls.append(("chmod", str(p), _ident(p, follow_symlinks), m, None))
        return real_chmod(p, m, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def fchmod(fd, m):
        calls.append(("fchmod", fd, _ident(fd), m, None))
        return real_fchmod(fd, m)

    monkeypatch.setattr(os, "chown", chown)
    monkeypatch.setattr(os, "fchown", fchown)
    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(os, "fchmod", fchmod)
    return calls


def _victim_ids(v) -> set:
    ids = {_ident(v.file), _ident(v.dir)}
    for p in v.dir.rglob("*"):
        ids.add(_ident(p, follow=False))
    return ids - {None}


def _hits(calls, v) -> list:
    ids = _victim_ids(v)
    return [c for c in calls if c[2] in ids]


def _admin() -> dict:
    return users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")


# ---------------------------------------------------------------- F-001: the enterprise store, written by root


def _ent(kit) -> Path:
    return kit / "state" / "enterprise"


def _link_state_dir(kit, v) -> None:
    ent = _ent(kit)
    if ent.exists():
        shutil.rmtree(ent)
    ent.symlink_to(v.dir, target_is_directory=True)


def _take_lock(kit) -> None:
    with policy._locked_file(_ent(kit) / "mfa_state.xml"):
        pass


ROOT_WRITES = {
    "revoke_all_sessions": lambda kit: sessions.revoke_all_sessions(),
    "write_atomic": lambda kit: policy._write_atomic(_ent(kit) / "lockouts.xml", b"<lockouts/>\n", 0o640),
    "locked_file": _take_lock,
}


@pytest.mark.parametrize("op", sorted(ROOT_WRITES))
def test_f001_root_never_chowns_or_chmods_through_a_symlinked_state_dir(kit, victim, monkeypatch, op):
    """The reviewers' proof: the service user made state/enterprise a link to /etc; a routine root command then
    chowned /etc to it. Now the link is refused and nothing of root's is touched."""
    _link_state_dir(kit, victim)
    calls = _fake_root(monkeypatch)
    refused = None
    try:
        ROOT_WRITES[op](kit)
    except OSError as e:
        refused = e
    assert not _hits(calls, victim), f"root changed the link's target: {_hits(calls, victim)}"
    assert list(victim.dir.iterdir()) == [], "root wrote into the link's target"
    assert stat.S_IMODE(os.stat(victim.dir).st_mode) == 0o755
    assert refused is not None and safe_fs is not None and isinstance(refused, safe_fs.Refused)


def test_f001_a_real_state_dir_still_gets_the_service_users_owner_through_descriptors(kit, monkeypatch):
    sessions.create_session(_admin(), kind="browser")
    calls = _fake_root(monkeypatch)
    assert sessions.revoke_all_sessions() == 1
    ent = _ent(kit)
    owned = {c[2] for c in calls if c[0] == "fchown" and c[3:] == (KIT_UID, KIT_UID)}
    for p in (ent, ent / "sessions.lock", ent / "sessions.xml"):
        assert _ident(p) in owned, f"{p.name} was not given to the service user"
    assert not [c for c in calls if c[0] in ("chown", "chmod")], "a path-based chown/chmod is left"


def test_f001_a_hard_linked_lock_file_is_refused(kit, victim, monkeypatch):
    """A second name for a file of root's in state/enterprise: root opened it and chowned it to the service user."""
    _ent(kit).mkdir(parents=True, exist_ok=True)
    os.link(victim.file, _ent(kit) / "sessions.lock")
    calls = _fake_root(monkeypatch)
    refused = None
    try:
        sessions.revoke_all_sessions()
    except OSError as e:
        refused = e
    assert not _hits(calls, victim), f"root changed the hard link's file: {_hits(calls, victim)}"
    assert victim.file.read_text() == "root:secret\n" and stat.S_IMODE(os.stat(victim.file).st_mode) == 0o600
    assert refused is not None


def test_f001_a_symlinked_lock_file_is_refused(kit, victim, monkeypatch):
    _ent(kit).mkdir(parents=True, exist_ok=True)
    (_ent(kit) / "sessions.lock").symlink_to(victim.file)
    calls = _fake_root(monkeypatch)
    with pytest.raises(OSError):
        sessions.revoke_all_sessions()
    assert not _hits(calls, victim)
    assert victim.file.read_text() == "root:secret\n"


def test_f001_a_hard_linked_target_file_is_refused_not_chowned(kit, victim, monkeypatch):
    _ent(kit).mkdir(parents=True, exist_ok=True)
    os.link(victim.file, _ent(kit) / "lockouts.xml")
    calls = _fake_root(monkeypatch)
    with pytest.raises(OSError):
        policy._write_atomic(_ent(kit) / "lockouts.xml", b"<lockouts/>\n", 0o640)
    assert not _hits(calls, victim)
    assert victim.file.read_text() == "root:secret\n"


def test_f001_state_dir_swapped_for_a_link_while_the_lock_is_held(kit, victim, monkeypatch):
    """The swap between two steps: the lock is taken in the real folder, then the service user swaps the folder for
    a link before the write. The write must not go through the link."""
    sessions.create_session(_admin(), kind="browser")
    ent = _ent(kit)
    real_parse = sessions._parse_sessions_xml

    def swap_then_parse(raw):
        if not ent.is_symlink():
            os.rename(ent, ent.with_name("enterprise.moved"))
            ent.symlink_to(victim.dir, target_is_directory=True)
        return real_parse(raw)
    monkeypatch.setattr(sessions, "_parse_sessions_xml", swap_then_parse)
    calls = _fake_root(monkeypatch)
    refused = None
    try:
        sessions.revoke_all_sessions()
    except OSError as e:
        refused = e
    assert not _hits(calls, victim), f"root changed the link's target: {_hits(calls, victim)}"
    assert list(victim.dir.iterdir()) == [] and stat.S_IMODE(os.stat(victim.dir).st_mode) == 0o755
    assert refused is not None


@pytest.mark.skipif(safe_fs is None, reason="safe_fs is the fix")
@pytest.mark.parametrize("swap", ["link", "other_dir"])
def test_f001_a_swap_between_the_check_and_the_open_is_refused(kit, victim, monkeypatch, swap):
    ent = _ent(kit)
    ent.mkdir(parents=True, exist_ok=True)

    def hook(step, where):
        if step == "open_dir" and where == str(ent) and not ent.with_name("enterprise.moved").exists():
            os.rename(ent, ent.with_name("enterprise.moved"))
            if swap == "link":
                ent.symlink_to(victim.dir, target_is_directory=True)
            else:
                ent.mkdir()
    monkeypatch.setattr(safe_fs, "race_hook", hook)
    calls = _fake_root(monkeypatch)
    with pytest.raises(safe_fs.Refused):
        policy._write_atomic(ent / "lockouts.xml", b"<lockouts/>\n", 0o640)
    assert not _hits(calls, victim) and list(victim.dir.iterdir()) == []


@pytest.mark.skipif(safe_fs is None, reason="safe_fs is the fix")
def test_f001_a_state_dir_of_another_user_is_refused(kit, monkeypatch):
    _ent(kit).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(safe_fs, "owners", lambda user=None: frozenset({0}))      # as if the test user were a stranger
    with pytest.raises(safe_fs.Refused, match="another user"):
        sessions.revoke_all_sessions()


# ---------------------------------------------------------------- F-003 / F-017: restore


def _apply_plants(plant):
    """`run` for restore: when the apply starts the services, the restarted service plants something."""
    cmds = []

    def run(cmd):
        cmds.append(cmd)
        if cmd[:3] == [backup.WRAPPER, "modules", "apply"]:
            plant()
        return 0
    run.cmds = cmds
    return run


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_f003_the_second_pass_never_changes_a_mode_through_a_link_planted_at_apply_time(kit, victim, kind):
    z = backup.create()
    devices = kit / "state" / "devices.json"

    def plant():
        devices.unlink()
        if kind == "symlink":
            devices.symlink_to(victim.file)
        else:
            os.link(victim.file, devices)
    assert backup.restore(z, yes=True, run=_apply_plants(plant)) == 0
    assert stat.S_IMODE(os.stat(victim.file).st_mode) == 0o600, "root chmodded the planted link's target"
    assert victim.file.read_text() == "root:secret\n"


def test_f003_the_second_pass_never_chowns_or_chmods_through_a_link_as_root(kit, victim, monkeypatch):
    z = backup.create()
    devices = kit / "state" / "devices.json"
    calls: list = []

    def plant():
        devices.unlink()
        devices.symlink_to(victim.file)
        calls.append(_fake_root(monkeypatch))       # root from here on: the second pass gives owners
    monkeypatch.setattr(backup, "_ids", lambda owner, group: (KIT_UID, KIT_UID))
    assert backup.restore(z, yes=True, run=_apply_plants(plant)) == 0
    recorded = calls[0]
    assert [c for c in recorded if c[0] in ("fchown", "chown") and c[3:] == (KIT_UID, KIT_UID)], "no owner was given"
    assert not _hits(recorded, victim), f"root changed the planted link's target: {_hits(recorded, victim)}"
    assert stat.S_IMODE(os.stat(victim.file).st_mode) == 0o600


def test_f003_modes_from_the_backup_never_carry_setuid_setgid_or_sticky():
    for kind in ("file", "dir"):
        it = backup.Item(root="var/lib/filament-kit", path="x", kind=kind, mode=0o7777, owner="", group="")
        assert backup._policy(it)[2] & 0o7000 == 0
        assert backup._policy(it)[2] <= (0o666 if kind == "file" else 0o777)


def test_f017_a_link_planted_as_the_spoolman_temp_file_is_never_written_through(kit, victim):
    z = backup.create()
    (kit / "spoolman" / ("spoolman.db" + backup.NEW)).symlink_to(victim.file)
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: None)) == 0
    assert victim.file.read_bytes() == b"root:secret\n", "the database bytes went through the planted link"
    db = sqlite3.connect(kit / "spoolman" / "spoolman.db")
    try:
        assert db.execute("select id, name from spool").fetchall() == [(1, "E2E PLA")]
    finally:
        db.close()
    assert not (kit / "spoolman" / "spoolman.db").is_symlink()
    assert not [p for p in (kit / "spoolman").iterdir() if p.name.startswith("spoolman.db" + backup.NEW + ".")]


# ---------------------------------------------------------------- F-040 / F-041: what a restore brings back


def test_f040_a_restore_revokes_every_session_and_pending_mfa_challenge(kit):
    admin = _admin()
    tok, pub = sessions.create_session(admin, kind="browser")
    challenge = sessions.create_mfa_challenge(admin, "local")
    assert sessions.validate_session(tok, touch=False) is not None
    z = backup.create()
    sessions.revoke_session(pub["id"])          # revoked during an incident, after the backup was made
    assert sessions.validate_session(tok, touch=False) is None
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: None)) == 0
    assert sessions.validate_session(tok, touch=False) is None, "the restore brought a revoked session back"
    assert sessions.peek_mfa_challenge(challenge) is None, "the restore brought a pending MFA challenge back"
    assert sessions.list_sessions() == []


def test_f041_a_plain_backup_keeps_this_hubs_master_key(kit):
    assert not backup.password_set()
    users.set_secret("ldap_bind_pw", "Directory-Bind-2026")
    key_path = secrets_store._master_key_path()
    key = key_path.read_bytes()
    z = backup.create()
    import zipfile
    with zipfile.ZipFile(z) as zf:
        assert "files/etc/filament-kit/enterprise/master.key" not in zf.namelist()   # a plain zip leaves it out
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: None)) == 0
    assert key_path.read_bytes() == key, "the restore lost the master key"
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o640
    assert users.get_secret("ldap_bind_pw") == "Directory-Bind-2026"


def test_f041_a_backup_with_its_own_master_key_brings_that_one(kit):
    key_path = secrets_store._master_key_path()
    item = backup.Item(root="etc/filament-kit", path=backup.MASTER_KEY, kind="file", mode=0o640, owner="root",
                       group="filament-kit")
    m = backup.Manifest(kit="0", api="0", host="", created="", source="made", modules=[], units={}, items=[item])
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(b"restored-key\n")
    backup._carry_master_key(m, b"this-hubs-key\n")
    assert key_path.read_bytes() == b"restored-key\n"


# ---------------------------------------------------------------- F-059 (d): the root units


def _directives(name: str) -> dict:
    out = {}
    for line in (ROOT / "install" / "systemd" / name).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith(("#", "[")) and "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def test_f059d_the_setup_job_unit_is_hardened_without_breaking_its_root_work():
    d = _directives("filament-kit-setup-job@.service")
    for k in ("NoNewPrivileges", "ProtectHostname", "ProtectControlGroups", "ProtectKernelLogs", "LockPersonality",
              "RestrictRealtime"):
        assert d.get(k) == "yes", k
    # a job installs packages (setuid files), writes /etc, /opt and the state folders, and runs udevadm trigger (/sys)
    for k in ("ProtectSystem", "RestrictSUIDSGID", "ProtectKernelTunables", "ProtectKernelModules", "PrivateTmp",
              "User"):
        assert k not in d, k
    assert d["ExecStart"].endswith("-m filament_kit.setup_helper job-run %i")


def test_f059d_the_backup_unit_is_hardened():
    d = _directives("filament-kit-backup.service")
    for k in ("NoNewPrivileges", "PrivateTmp", "ProtectHostname", "ProtectKernelTunables", "ProtectKernelModules",
              "ProtectKernelLogs", "ProtectControlGroups", "RestrictSUIDSGID", "LockPersonality", "RestrictRealtime"):
        assert d.get(k) == "yes", k
    assert d.get("SystemCallArchitectures") == "native"
    assert "ProtectSystem" not in d and "User" not in d
    assert d["ExecStart"] == "/opt/filament-kit/backup.sh"
