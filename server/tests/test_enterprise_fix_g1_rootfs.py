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

import enterprise_seal
import pytest

from test_backup import native_inventory
from spoolwarden import backup, backup_crypt, config, safe_fs, helper as setup_helper
from spoolwarden.enterprise import policy, secrets_store, sessions, users
from spoolwarden.enterprise.auth import helper_client, pending as auth_pending
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import signin as signin_repos

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX links, owners and modes")

ROOT = Path(__file__).resolve().parents[2]
KIT_UID = 4242
# With the Enterprise module on, a backup needs a backup password and carries the database dump (revision 5 §11.1,
# §11.3; owner decision 16.2 #10): every backup here is encrypted with this one.
PASSWORD = "a-long-backup-password"


@pytest.fixture
def kit(tmp_path, monkeypatch, pg_store):
    db_xml = (Path(os.environ["FK_ETC"]) / "enterprise" / "database.xml").read_bytes()    # pg_db's: the dump uses it
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    (tmp_path / "etc" / "enterprise").mkdir()
    (tmp_path / "etc" / "enterprise" / "database.xml").write_bytes(db_xml)
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}
    config.save(cfg)
    backup.write_password(PASSWORD)
    (tmp_path / "state" / "devices.json").write_text('[{"id": "d1"}]\n')
    os.chmod(tmp_path / "state" / "devices.json", 0o644)
    native_inventory(tmp_path, monkeypatch)
    try:
        yield tmp_path
    finally:
        helper_client.set_transport(None)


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


def _plain(z: Path) -> Path:
    """The zip inside the encrypted backup `z`, written beside the backups folder (not into it)."""
    out = z.parent.parent / (z.name + ".plain")
    backup_crypt.decrypt_file(z, out, PASSWORD)
    return out


# ---------------------------------------------------------------- F-001: the enterprise store, written by root


def _ent(kit) -> Path:
    return kit / "state" / "enterprise"


def _link_state_dir(kit, v) -> None:
    ent = _ent(kit)
    if ent.exists():
        shutil.rmtree(ent)
    ent.symlink_to(v.dir, target_is_directory=True)


def _open_dir_create(kit) -> None:
    fd = safe_fs.open_dir_of(_ent(kit) / "audit-spool", create=True)
    os.close(fd)


def _open_path_write(kit) -> None:
    fd = safe_fs.open_path(_ent(kit) / "probe.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    os.close(fd)


ROOT_WRITES = {
    "open_dir_create": _open_dir_create,
    "open_path_write": _open_path_write,
    "change_owner": lambda kit: safe_fs.change(_ent(kit), mode=0o750, uid=KIT_UID, gid=KIT_UID),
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
    calls = _fake_root(monkeypatch)
    ent = _ent(kit)
    spool = ent / "audit-spool"

    def give(fd, _where):
        rfd = safe_fs.reopen_dir(fd, _where)
        try:
            os.fchown(rfd, KIT_UID, KIT_UID)
        finally:
            os.close(rfd)

    dfd = safe_fs.open_dir_of(spool, create=True, on_made=give)
    os.close(dfd)
    probe = spool / "probe.json"
    fd = safe_fs.open_path(probe, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    try:
        os.write(fd, b"{}\n")
        os.fchown(fd, KIT_UID, KIT_UID)
    finally:
        os.close(fd)
    owned = {c[2] for c in calls if c[0] == "fchown" and c[3:] == (KIT_UID, KIT_UID)}
    for p in (ent, spool, probe):
        assert _ident(p) in owned, f"{p.name} was not given to the service user"
    assert not [c for c in calls if c[0] in ("chown", "chmod")], "a path-based chown/chmod is left"


def test_f001_a_hard_linked_lock_file_is_refused(kit, victim, monkeypatch):
    """A second name for a file of root's in state/enterprise: root opened it and chowned it to the service user."""
    _ent(kit).mkdir(parents=True, exist_ok=True)
    os.link(victim.file, _ent(kit) / "probe.lock")
    calls = _fake_root(monkeypatch)
    refused = None
    try:
        fd = safe_fs.open_path(_ent(kit) / "probe.lock", os.O_RDWR | os.O_CREAT, 0o640)
        os.close(fd)
    except OSError as e:
        refused = e
    assert not _hits(calls, victim), f"root changed the hard link's file: {_hits(calls, victim)}"
    assert victim.file.read_text() == "root:secret\n" and stat.S_IMODE(os.stat(victim.file).st_mode) == 0o600
    assert refused is not None


def test_f001_a_symlinked_lock_file_is_refused(kit, victim, monkeypatch):
    _ent(kit).mkdir(parents=True, exist_ok=True)
    (_ent(kit) / "probe.lock").symlink_to(victim.file)
    calls = _fake_root(monkeypatch)
    with pytest.raises(OSError):
        fd = safe_fs.open_path(_ent(kit) / "probe.lock", os.O_RDWR | os.O_CREAT, 0o640)
        os.close(fd)
    assert not _hits(calls, victim)
    assert victim.file.read_text() == "root:secret\n"


def test_f001_a_hard_linked_target_file_is_refused_not_chowned(kit, victim, monkeypatch):
    _ent(kit).mkdir(parents=True, exist_ok=True)
    os.link(victim.file, _ent(kit) / "probe.json")
    calls = _fake_root(monkeypatch)
    with pytest.raises(OSError):
        fd = safe_fs.open_path(_ent(kit) / "probe.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        os.close(fd)
    assert not _hits(calls, victim)
    assert victim.file.read_text() == "root:secret\n"


def test_f001_state_dir_swapped_for_a_link_while_the_lock_is_held(kit, victim, monkeypatch):
    """The swap between two steps: the folder is opened, then the service user swaps the folder for
    a link before the write. The write must not go through the link."""
    ent = _ent(kit)
    ent.mkdir(parents=True, exist_ok=True)
    calls = _fake_root(monkeypatch)
    dfd = safe_fs.open_dir_of(ent)
    try:
        os.rename(ent, ent.with_name("enterprise.moved"))
        ent.symlink_to(victim.dir, target_is_directory=True)
        refused = None
        try:
            fd = safe_fs.open_path(ent / "probe.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
            os.close(fd)
        except OSError as e:
            refused = e
    finally:
        os.close(dfd)
    assert not _hits(calls, victim), f"root changed the link's target: {_hits(calls, victim)}"
    assert list(victim.dir.iterdir()) == [] and stat.S_IMODE(os.stat(victim.dir).st_mode) == 0o755
    assert refused is not None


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
        fd = safe_fs.open_path(ent / "probe.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        os.close(fd)
    assert not _hits(calls, victim) and list(victim.dir.iterdir()) == []


def test_f001_a_state_dir_of_another_user_is_refused(kit, monkeypatch):
    _ent(kit).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(safe_fs, "owners", lambda user=None: frozenset({0}))      # as if the test user were a stranger
    monkeypatch.setattr(safe_fs, "_owner_of", lambda root: frozenset(), raising=False)   # and not the state's owner
    with pytest.raises(safe_fs.Refused, match="another user"):
        fd = safe_fs.open_dir_of(_ent(kit))
        os.close(fd)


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
    monkeypatch.setattr(backup.policy, "_ids", lambda owner, group: (KIT_UID, KIT_UID))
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
    (kit / "native" / ("inventory.db" + backup.NEW)).symlink_to(victim.file)
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: None)) == 0
    assert victim.file.read_bytes() == b"root:secret\n", "the database bytes went through the planted link"
    db = sqlite3.connect(kit / "native" / "inventory.db")
    try:
        assert db.execute("select s.id, json_extract(f.payload, '$.name') from spool s join filament f "
                          "on f.id = s.filament_id").fetchall() == [(1, "E2E PLA")]
    finally:
        db.close()
    assert not (kit / "native" / "inventory.db").is_symlink()
    assert not [p for p in (kit / "native").iterdir() if p.name.startswith("inventory.db" + backup.NEW + ".")]


# ---------------------------------------------------------------- F-040 / F-041: what a restore brings back


def test_f040_a_restore_revokes_every_session_and_pending_mfa_challenge(kit):
    admin = _admin()
    tok, pub = enterprise_seal.mint_test_session(admin, kind="browser")
    _, ref_hash = auth_pending.new_ref()        # the reference and its SHA-256, as the engine makes them
    st = get_store("service")
    assert st.write is not None
    with st.write.task("signin") as tx:
        signin_repos.pending_put(
            tx,
            ref_hash=ref_hash,
            user_id=admin["id"],
            client_kind="browser",
            client_type="browser",
            client_ip="127.0.0.1",
            network="lan",
            pkce_challenge="",
            redirect_uri="",
            first_method="local",
            amr=("pwd",),
            phishing_resistant=False,
            satisfied=("local_password",),
            ttl_s=300,
        )
    assert sessions.validate_session(tok, touch=False) is not None
    z = backup.create()
    sessions.revoke_session(pub["id"])          # revoked during an incident, after the backup was made
    assert sessions.validate_session(tok, touch=False) is None
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: None)) == 0
    assert sessions.validate_session(tok, touch=False) is None, "the restore brought a revoked session back"
    st = get_store("service")
    assert st.write is not None
    with st.write.task("signin") as tx:
        assert signin_repos.pending_get(tx, ref_hash) is None, "the restore brought a pending MFA challenge back"
    assert sessions.list_sessions() == []


def test_f041_a_backup_keeps_this_hubs_master_key(kit):
    # no plain backup while Enterprise is on (revision 5 §11.3): the encrypted one leaves the key out all the same (I14)
    assert backup.password_set()
    users.set_secret("ldap_bind_pw", "Directory-Bind-2026")
    key_path = secrets_store._master_key_path()
    key = key_path.read_bytes()
    z = backup.create()
    assert z.name.endswith(".zip.enc")
    import zipfile
    with zipfile.ZipFile(_plain(z)) as zf:
        assert "files/etc/filament-kit/enterprise/master.key" not in zf.namelist()   # no backup holds the key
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
    for k in ("RestrictSUIDSGID", "ProtectKernelTunables", "ProtectKernelModules", "PrivateTmp", "User"):
        assert k not in d, k
    assert "ProtectSystem" not in d and "ReadWritePaths" not in d       # F-107: /etc and /usr stay writable
    assert d["ReadOnlyPaths"] == "-/boot -/efi"                          # F-107: /boot and /efi read-only
    assert d["ExecStart"].endswith("-m spoolwarden.helper job-run %i")


def test_the_setup_job_unit_leaves_etc_writable_for_the_jobs_that_save_settings():
    """ProtectSystem=true|full makes /usr (and /etc) read-only and systemd 255 does not lift it for a ReadWritePaths entry
    equal to that mount: neither line is set, /boot and /efi are read-only by ReadOnlyPaths."""
    d = _directives("filament-kit-setup-job@.service")
    assert "ProtectSystem" not in d and "ReadWritePaths" not in d
    assert d["ReadOnlyPaths"] == "-/boot -/efi"


def test_f059d_the_backup_unit_is_hardened():
    d = _directives("filament-kit-backup.service")
    for k in ("NoNewPrivileges", "PrivateTmp", "ProtectHostname", "ProtectKernelTunables", "ProtectKernelModules",
              "ProtectKernelLogs", "ProtectControlGroups", "RestrictSUIDSGID", "LockPersonality", "RestrictRealtime"):
        assert d.get(k) == "yes", k
    assert d.get("SystemCallArchitectures") == "native"
    assert d["ProtectSystem"] == "strict" and "User" not in d                         # F-107
    assert d["ExecStart"] == "/opt/filament-kit/backup.sh"


# ---------------------------------------------------------------- rework 02: F-040 fallback, X-01 walk, X-02 pairing


def _sub(kit) -> Path:
    d = kit / "state" / "sub"
    d.mkdir()
    (d / "a.json").write_text("{}\n")
    os.chmod(d / "a.json", 0o644)
    os.chmod(d, 0o700)
    return d


def _swap_for_link(d: Path, target: Path) -> None:
    os.rename(d, d.with_name(d.name + ".moved"))
    d.symlink_to(target, target_is_directory=True)


def test_f003_a_folder_item_swapped_for_a_link_at_apply_time_is_not_chmodded(kit, victim):
    d = _sub(kit)
    z = backup.create()
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: _swap_for_link(d, victim.dir))) == 0
    assert stat.S_IMODE(os.stat(victim.dir).st_mode) == 0o755, "root chmodded the victim folder through the link"


def test_f003_a_file_below_a_folder_swapped_for_a_link_is_not_chmodded(kit, victim):
    d = _sub(kit)
    (victim.dir / "a.json").write_text("root\n")
    os.chmod(victim.dir / "a.json", 0o600)
    z = backup.create()
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: _swap_for_link(d, victim.dir))) == 0
    assert stat.S_IMODE(os.stat(victim.dir / "a.json").st_mode) == 0o600, "root chmodded a file below a linked folder"


def test_f001_root_never_reads_through_a_linked_state_dir(kit, victim, monkeypatch):
    (victim.dir / "probe.json").write_text("{}\n")
    _ent(kit).symlink_to(victim.dir, target_is_directory=True)
    _fake_root(monkeypatch)
    with pytest.raises(OSError):
        safe_fs.read_bytes(_ent(kit) / "probe.json")


def test_f040_the_revoke_fallback_never_removes_a_file_through_a_linked_state_dir(kit, victim, monkeypatch):
    """The state folder swapped for a link after the folder swap (a service-user process still alive): the restore
    must not delete or write anything in the link's target."""
    enterprise_seal.mint_test_session(_admin(), kind="browser")
    # sessions live in PostgreSQL now; the folder is there on a host that had the file store (or for audit-spool),
    # and the restore still unlinks a legacy sessions.xml in it (backup_io.remove_legacy_enterprise_sessions)
    _ent(kit).mkdir(parents=True, exist_ok=True)
    z = backup.create()
    (victim.dir / "sessions.xml").write_text("root's file\n")
    real = backup._carry_event_ids

    def plant(last):
        real(last)
        _swap_for_link(_ent(kit), victim.dir)
    monkeypatch.setattr(backup.restore_flow, "_carry_event_ids", plant)
    backup.restore(z, yes=True, run=_apply_plants(lambda: None))
    assert (victim.dir / "sessions.xml").read_text() == "root's file\n", \
        "root removed a file through the linked state/enterprise"


def test_f040_a_damaged_store_is_removed_through_the_folder_descriptor(kit):
    _ent(kit).mkdir(parents=True, exist_ok=True)
    (_ent(kit) / "sessions.xml").write_bytes(b"<not xml")
    z = backup.create()
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: None)) == 0
    assert not (_ent(kit) / "sessions.xml").exists()


def test_x01_the_backup_walk_never_reads_through_a_folder_swapped_during_the_walk(kit, victim, monkeypatch):
    import zipfile
    st = kit / "state"
    (st / "a").mkdir()
    (st / "a" / "a.json").write_text("{}\n")
    (st / "b").mkdir()
    (st / "b" / "b.json").write_text("{}\n")
    (victim.dir / "shadow").write_text("root:HASH\n")
    real = backup._excluded

    def hook(name, rel):
        if rel == "a/a.json" and not (st / "b.moved").exists():
            _swap_for_link(st / "b", victim.dir)
        return real(name, rel)
    for mod in (backup.archive, backup.policy, backup.verifier):
        monkeypatch.setattr(mod, "_excluded", hook)
    z = backup.create()
    with zipfile.ZipFile(_plain(z)) as zf:
        names = zf.namelist()
    assert not [n for n in names if n.endswith("/b/shadow")], "root copied a file of root's through the swapped folder"
    assert "files/var/lib/filament-kit/a/a.json" in names


def test_x01_the_backup_walk_never_reads_a_hard_linked_file(kit, victim):
    import zipfile
    os.link(victim.file, kit / "state" / "shadow.json")
    z = backup.create()
    with zipfile.ZipFile(_plain(z)) as zf:
        assert "files/var/lib/filament-kit/shadow.json" not in zf.namelist(), "root copied a hard link to root's file"
        assert "files/var/lib/filament-kit/devices.json" in zf.namelist()


def test_x02_root_printer_report_never_writes_into_a_linked_printer_folder(kit, victim, monkeypatch):
    from spoolwarden.bridge import printer_report
    pr = kit / "state" / "printers"
    pr.mkdir()
    (pr / "SERIAL123").symlink_to(victim.dir, target_is_directory=True)
    calls = _fake_root(monkeypatch)
    try:
        printer_report.save("SERIAL123", b"<report/>\n", None)
    except OSError:
        pass
    assert list(victim.dir.iterdir()) == [], f"root wrote into the link's target: {list(victim.dir.iterdir())}"
    assert not _hits(calls, victim)


def test_x02_root_pairing_writers_refuse_a_linked_folder_and_a_hard_link(kit, victim, monkeypatch):
    from spoolwarden import pairing
    st = kit / "state"
    (st / "linked").symlink_to(victim.dir, target_is_directory=True)
    os.link(victim.file, st / "hard.lock")
    calls = _fake_root(monkeypatch)
    for attempt in (lambda: pairing._write_atomic(st / "linked" / "x.xml", b"<x/>\n", 0o644, state_owned=True),
                    lambda: pairing.open_lock(st / "linked" / "x.lock").close(),
                    lambda: pairing.open_lock(st / "hard.lock").close(),
                    lambda: pairing.make_state_dir(st / "linked" / "deeper"),
                    lambda: pairing.give_to_state_owner(st / "hard.lock")):
        try:
            attempt()
        except OSError:
            pass
    assert list(victim.dir.iterdir()) == [], f"root wrote into the link's target: {list(victim.dir.iterdir())}"
    assert not _hits(calls, victim), f"root changed a file of root's: {_hits(calls, victim)}"


def test_x02_root_pairing_writers_still_hand_new_files_and_folders_to_the_state_owner(kit, monkeypatch):
    from spoolwarden import pairing
    st = kit / "state"
    calls = _fake_root(monkeypatch)
    pairing.make_state_dir(st / "printers" / "S1")
    pairing._write_atomic(st / "printers" / "S1" / "r.xml", b"<r/>\n", 0o644, state_owned=True)
    pairing.open_lock(st / "printers" / "S1" / "r.lock").close()
    owner = (os.stat(st).st_uid, os.stat(st).st_gid)
    given = {c[2] for c in calls if c[0] == "fchown" and c[3:] == owner}
    for p in (st / "printers", st / "printers" / "S1", st / "printers" / "S1" / "r.xml", st / "printers" / "S1" / "r.lock"):
        assert _ident(p) in given, f"{p.name} was not handed to the state owner"
    assert (st / "printers" / "S1" / "r.xml").read_bytes() == b"<r/>\n"
    assert stat.S_IMODE(os.stat(st / "printers" / "S1" / "r.xml").st_mode) == 0o644


# ---------------------------------------------------------------- follow-ups on the restore and master-key paths


def test_x04_root_report_cleanup_never_removes_files_through_a_folder_swapped_after_the_write(kit, victim, monkeypatch):
    from spoolwarden.bridge import printer_report
    d = kit / "state" / "printers" / "SERIAL123"
    d.mkdir(parents=True)
    for i in range(printer_report.KEEP + 2):       # root's own report-named files in the link's target
        (victim.dir / f"printer-report-unknown-2020010{i}-000000.xml").write_text("root\n")
    real = printer_report._write_atomic

    def write_then_swap(path, data, mode, state_owned=False):
        real(path, data, mode, state_owned)
        _swap_for_link(d, victim.dir)
    monkeypatch.setattr(printer_report, "_write_atomic", write_then_swap)
    _fake_root(monkeypatch)
    try:
        printer_report.save("SERIAL123", b"<report/>\n", None)
    except OSError:
        pass
    assert len(list(victim.dir.iterdir())) == printer_report.KEEP + 2, "root removed files through the linked folder"


def test_x04_root_report_cleanup_still_keeps_the_last_ones(kit, monkeypatch):
    from spoolwarden.bridge import printer_report
    d = kit / "state" / "printers" / "SERIAL123"
    d.mkdir(parents=True)
    for i in range(printer_report.KEEP + 2):
        (d / f"printer-report-unknown-2020010{i}-000000.xml").write_text("old\n")
    _fake_root(monkeypatch)
    printer_report.save("SERIAL123", b"<report/>\n", None)
    kept = sorted(p.name for p in d.iterdir())
    assert len(kept) == printer_report.KEEP and kept[0] == "printer-report-unknown-20200103-000000.xml"


def test_x05_the_nightly_is_written_by_the_kits_own_walk():
    """The nightly once made a list of hard-linked names with find and gave it to tar later (line-based, and racy:
    F-098); now one descriptor walk writes it (backup.nightly_tar), so backup.sh runs neither find nor tar on the
    service users' folders."""
    text = (ROOT / "install" / "backup.sh").read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if not ln.strip().startswith("#")]
    assert any(ln.startswith('"$PYTHON" -I -m spoolwarden.backup nightly-tar "$tmp" "$DEST"') for ln in lines)
    assert not any(ln.startswith("tar ") or "--exclude" in ln or "-links +1" in ln for ln in lines), lines


@pytest.mark.skipif(not hasattr(os, "link"), reason="hard links")
def test_x05_the_nightly_leaves_hard_links_and_links_out(kit, tmp_path):
    import tarfile
    st = kit / "state"
    (st / "profiles" / "builds").mkdir(parents=True)
    (st / "profiles" / "builds" / "b1.tmp").write_text("half\n")
    (tmp_path / "shadow").write_text("root:HASH\n")
    os.link(tmp_path / "shadow", st / "we[ird]*name.json")
    os.link(tmp_path / "shadow", st / "new\nline.json")
    (st / "link").symlink_to(tmp_path, target_is_directory=True)
    out = tmp_path / "o.tar.gz"
    out.write_bytes(b"")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    backup.nightly_tar(out, scratch)
    with tarfile.open(out) as tf:
        members = {m.name: m for m in tf.getmembers()}
        data = b"".join(tf.extractfile(m).read() for m in members.values() if m.isfile())
    assert "var/lib/filament-kit/devices.json" in members and "inventory/native.db" in members
    assert not any("we[ird]" in n or "line.json" in n or n.endswith("/link") or "b1.tmp" in n for n in members)
    assert b"root:HASH" not in data


# ---------------------------------------------------------------- rework 03: X-01 depth, X-g1-05 find


def test_x01_the_backup_walk_takes_1500_nested_folders(kit):
    import zipfile
    fd = os.open(kit / "state", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(1500):           # made through descriptors: the path is longer than PATH_MAX allows by name
            os.mkdir("d", dir_fd=fd)
            nfd = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nfd
        leaf = os.open("leaf.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd)
        os.write(leaf, b"{}\n")
        os.close(leaf)
    finally:
        os.close(fd)
    z = backup.create()                 # no RecursionError; below the restore's path limit the folders are kept
    with zipfile.ZipFile(_plain(z)) as zf:
        names = zf.namelist()
    prefix = "files/var/lib/filament-kit/"
    assert all(len(n) - len(prefix) <= backup.MAX_REL for n in names if n.startswith(prefix))
    assert prefix + "devices.json" in names
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: None)) == 0


def test_x05_the_nightly_goes_on_without_the_web_folder(kit, tmp_path):
    import shutil
    import tarfile
    shutil.rmtree(kit / "state-web", ignore_errors=True)
    out = tmp_path / "o.tar.gz"
    out.write_bytes(b"")
    backup.nightly_tar(out, tmp_path)
    with tarfile.open(out) as tf:
        names = tf.getnames()
    assert "var/lib/filament-kit/devices.json" in names and "inventory/native.db" in names


# ---------------------------------------------------------------- rework 04: X-01 path limit and descriptor limit


def _nest(top: Path, names: list[str], leaf: str | None = None) -> None:
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for n in names:                 # through descriptors: deeper than a path name may be
            os.mkdir(n, dir_fd=fd)
            nfd = os.open(n, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nfd
        if leaf:
            f = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd)
            os.write(f, b"{}\n")
            os.close(f)
    finally:
        os.close(fd)


def test_x01_a_path_the_restore_would_refuse_is_left_out_of_the_backup_and_logged(kit, caplog):
    import logging
    import zipfile
    names = [c * 250 for c in "abcdefghijklmnopqrst"]          # 20 nested folders of 250 characters
    _nest(kit / "state", names, "leaf.json")
    with caplog.at_level(logging.WARNING):
        z = backup.create()
    with zipfile.ZipFile(_plain(z)) as zf:
        longest = max(len(n) - len("files/var/lib/filament-kit/") for n in zf.namelist()
                      if n.startswith("files/var/lib/filament-kit/"))
    assert backup.restore(z, yes=True, run=_apply_plants(lambda: None)) == 0, "a Hub-made backup could not be restored"
    assert (kit / "state" / "devices.json").exists()
    first_bad = "/".join(names[:5])                             # 5 * 251 - 1 = 1254 > MAX_REL
    assert longest <= backup.MAX_REL < len(first_bad) and len("/".join(names[:4])) <= backup.MAX_REL
    assert any(first_bad in r.getMessage() and "restore refuses" in r.getMessage() for r in caplog.records), \
        "no warning names the skipped path"


def test_x01_hitting_the_open_folder_limit_logs_where_the_walk_stopped(kit, caplog):
    import logging
    import io
    import resource
    _nest(kit / "state", ["d"] * 120, "leaf.json")
    p = kit / "state"
    for _ in range(120):                                        # a sibling at every level keeps each parent open
        (p / "e").mkdir()
        p = p / "d"
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    in_use = len(os.listdir("/proc/self/fd"))
    resource.setrlimit(resource.RLIMIT_NOFILE, (in_use + 40, hard))
    try:
        with caplog.at_level(logging.WARNING):
            backup._walk(backup._Writer(io.BytesIO()))
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    stopped = [r.getMessage() for r in caplog.records if "var/lib/filament-kit/d/d" in r.getMessage()
               and ("not listed" in r.getMessage() or "not walked" in r.getMessage())]
    assert stopped, "the walk stopped at the open-folder limit without a warning naming the folder"



def test_x01_retirement_bounds_descriptors_and_leaves_link_targets(tmp_path, monkeypatch):
    from spoolwarden import backup_io as bio

    retired = tmp_path / "retiring"
    retired.mkdir()
    _nest(retired, ["d"] * 128, "leaf")
    _nest(retired, ["sibling", "d"], "leaf")
    victim = tmp_path / "outside"
    victim.mkdir()
    (victim / "keep").write_bytes(b"keep")
    (retired / "d" / "link").symlink_to(victim, target_is_directory=True)
    opened = safe_fs.open_dir_at
    descriptors = set()
    ascents = []

    def observe(parent, name, seen, where):
        fd = opened(parent, name, seen, where)
        descriptors.add(fd)
        if name == "..":
            ascents.append(name)
        return fd

    monkeypatch.setattr(safe_fs, "open_dir_at", observe)
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        bio._remove_restore_tree(parent, retired.name, lambda: None)
    finally:
        os.close(parent)
    assert len(ascents) == 130
    assert len(descriptors) <= 3
    assert not retired.exists()
    assert (victim / "keep").read_bytes() == b"keep"
