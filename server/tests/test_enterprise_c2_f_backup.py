"""Cycle 2, group f: the master key as a systemd credential (I13, F-052), never in a backup and moved by key-export /
key-import (I14, F-053, F-097), the key-encrypted files after a rotation (F-094), and root's backup and restore file
operations by descriptor (pattern P1: F-098, F-099, F-100, F-101, F-104, F-112).

systemd-creds is not on the test hosts: it is replaced by a stand-in that "encrypts" by a prefix, and root by
`_is_root` returning True; everything else runs on the real file system as the test user."""
from __future__ import annotations

import ast
import base64
import collections
import hashlib
import io
import os
import sqlite3
import stat
import tarfile
import types
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from filament_kit import apply, backup, backup_crypt, cli, config, safe_fs
from filament_kit.enterprise import secrets_store, users

ROOT = Path(__file__).resolve().parents[2]
KEY = "enterprise/master.key"


@pytest.fixture
def kit(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SPOOLMAN_DB", str(tmp_path / "spoolman" / "spoolman.db"))
    monkeypatch.setenv("FK_CREDSTORE", str(tmp_path / "credstore"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for var in ("CREDENTIALS_DIRECTORY", "SPOOLWARDEN_SECRETS_KEY", "SPOOLWARDEN_KEY_MODE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(backup, "host", lambda: "kitbox")
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    cfg = config.load()
    cfg["modules"] = {"spoolman": True, "server": True, "enterprise": True}
    config.save(cfg)
    (tmp_path / "state" / "devices.json").write_text('[{"id": "d1"}]\n')
    (tmp_path / "spoolman").mkdir()
    db = sqlite3.connect(tmp_path / "spoolman" / "spoolman.db")
    db.execute("create table spool (id integer, name text)")
    db.execute("insert into spool values (1, 'E2E PLA')")
    db.commit()
    db.close()
    return tmp_path


@pytest.fixture
def creds(kit, monkeypatch):
    """systemd-creds as a stand-in (root, a host whose systemd loads encrypted credentials)."""
    calls = []

    def fake(args, data=None):
        calls.append(args[0])
        if args[0] == "encrypt":
            return b"FAKECRED:" + data
        blob = Path(args[2]).read_bytes()
        assert blob.startswith(b"FAKECRED:")
        return blob[len(b"FAKECRED:"):]
    monkeypatch.setattr(secrets_store, "_systemd_creds", fake, raising=False)
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True, raising=False)
    monkeypatch.setattr(secrets_store, "credentials_supported", lambda: True, raising=False)
    return calls


def _ex(kit, monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    return apply._Exec(lambda cmd: None, kit / "opt", kit / "root")


def _dropins(kit) -> dict[str, str | None]:
    out = {}
    for unit in apply.ENTERPRISE_KEY_UNITS:
        f = kit / "root" / apply.ENTERPRISE_KEY_DROPIN.format(unit=unit).lstrip("/")
        out[unit] = f.read_text(encoding="utf-8") if f.exists() else None
    return out


# ---------------------------------------------------------------- I13 (F-052): the key as a systemd credential


def test_f052_on_a_host_with_systemd_creds_every_unit_loads_the_key_as_an_encrypted_credential(kit, creds,
                                                                                             monkeypatch):
    secrets_store.encrypt_secret("probe", "x")                  # a key file from before
    key_path = secrets_store._master_key_path()
    kek = base64.b64decode(key_path.read_bytes())
    stored = secrets_store.encrypt_secret("ldap_bind_pw", "bind-secret")
    assert secrets_store.KEY_MODE_DEFAULT == "auto" and secrets_store.key_mode_setting() == "auto"
    assert apply._enterprise_key_mode(_ex(kit, monkeypatch))
    units = _dropins(kit)
    # every unit that runs code reading or writing secrets or MFA state (DECISIONS E6): the kit, the root setup
    # helper (it decrypts the root-held MFA copy before it seals), the setup jobs and the backup
    assert set(units) == {"filament-kit.service", "filament-kit-setup@.service", "filament-kit-setup-job@.service",
                          "filament-kit-backup.service"}
    for unit, text in units.items():
        assert text is not None, unit
        assert (f"LoadCredentialEncrypted=enterprise_master_key:{secrets_store.credential_path()}\n" in text
                and f"Environment={secrets_store.MODE_ENV}=credential\n" in text), text
    assert not key_path.exists(), "the key file stays beside the credential"
    cred = secrets_store.credential_path()
    assert stat.S_IMODE(os.stat(cred).st_mode) == 0o600
    # the root command line (no unit) decrypts the credential itself; a unit gets it in CREDENTIALS_DIRECTORY
    assert secrets_store.decrypt_secret("ldap_bind_pw", stored) == "bind-secret"
    loaded = kit / "run-creds"
    loaded.mkdir()
    (loaded / "enterprise_master_key").write_bytes(base64.b64encode(kek) + b"\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(loaded))
    monkeypatch.setenv(secrets_store.MODE_ENV, "credential")
    monkeypatch.setattr(secrets_store, "_is_root", lambda: False)
    assert secrets_store.decrypt_secret("ldap_bind_pw", stored) == "bind-secret"
    assert not key_path.exists()


def test_f052_the_plan_puts_the_key_where_the_switch_says_when_the_module_is_on(kit):
    kinds = [a.kind for a in apply.plan(config.load(), resolve=lambda h: [])]
    assert "enterprise_key_mode" in kinds and kinds.index("enterprise_key_mode") < kinds.index("daemon_reload")


def test_f052_the_switch_set_to_file_turns_the_credential_back_into_the_key_file(kit, creds, monkeypatch):
    stored = secrets_store.encrypt_secret("oidc_client_secret", "oidc-secret")
    apply._enterprise_key_mode(_ex(kit, monkeypatch))
    assert os.path.exists(secrets_store.credential_path())
    secrets_store.set_key_mode_setting("file")
    assert secrets_store.key_mode_setting() == "file"
    assert apply._enterprise_key_mode(_ex(kit, monkeypatch))
    assert set(_dropins(kit).values()) == {None}
    assert not os.path.lexists(secrets_store.credential_path())
    key_path = secrets_store._master_key_path()
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o640
    assert secrets_store.decrypt_secret("oidc_client_secret", stored) == "oidc-secret"


def test_f052_auto_on_a_host_without_systemd_creds_keeps_the_key_file(kit, monkeypatch):
    monkeypatch.setattr(secrets_store, "credentials_supported", lambda: False, raising=False)
    secrets_store.encrypt_secret("probe", "x")
    apply._enterprise_key_mode(_ex(kit, monkeypatch))
    assert set(_dropins(kit).values()) == {None}
    assert secrets_store._master_key_path().is_file()
    assert secrets_store.effective_key_mode("credential", supported=False) == "file"


def test_f052_no_process_makes_a_key_file_while_a_credential_is_configured(kit, monkeypatch):
    """The split-key hazard: a writer without the credential made a new master.key (secrets_store.py:105-111)."""
    monkeypatch.setenv("SPOOLWARDEN_KEY_MODE", "credential")           # the unit's drop-in, without the credential
    try:
        secrets_store.encrypt_secret("scim_token", "t")
    except secrets_store.SecretsError:
        pass
    assert not secrets_store._master_key_path().exists(), "a new master.key was made beside the credential"
    monkeypatch.delenv("SPOOLWARDEN_KEY_MODE")
    cred = secrets_store.credential_path()                              # the root command line: the credential exists
    cred.parent.mkdir(parents=True)
    cred.write_bytes(b"FAKECRED:whatever")
    with pytest.raises(secrets_store.SecretsError):
        secrets_store.encrypt_secret("scim_token", "t")                 # not root: never the file in its place
    assert not secrets_store._master_key_path().exists()


def test_f052_rotation_never_writes_a_key_file_in_credential_mode(kit, creds, monkeypatch):
    secrets_store.encrypt_secret("probe", "x")
    apply._enterprise_key_mode(_ex(kit, monkeypatch))
    with pytest.raises(secrets_store.SecretsError):
        secrets_store.rotate_master_key({})
    assert not secrets_store._new_master_key_path().exists() and not secrets_store._master_key_path().exists()


def test_f052_every_unit_that_runs_the_kit_is_classified_for_the_credential():
    """Completeness: each shipped unit either gets the credential drop-in or is named here with why it needs none."""
    no_secrets = {
        "filament-kit-build.service": "profiles build as the kit user: no enterprise secret",
        "filament-kit-library.service": "library update: no enterprise secret",
        "filament-kit-station-pair.service": "the station's pairing: no enterprise secret",
        "filament-kit-station.service": "the station PC: no enterprise module",
        "filament-kit-update.service": "update (root): an apply it runs decrypts the credential with systemd-creds",
        "filament-kit-web.service": "the web unit: no enterprise secret (it reaches them through the kit API)",
        "spoolman.service": "Spoolman",
    }
    shipped = {p.name for p in (ROOT / "install" / "systemd").glob("*.service")}
    assert shipped == set(apply.ENTERPRISE_KEY_UNITS) | set(no_secrets), shipped ^ (set(apply.ENTERPRISE_KEY_UNITS)
                                                                                   | set(no_secrets))


# ---------------------------------------------------------------- I14 (F-053, F-097): no key in any backup


def _unzip_names(z: Path, password: str | None = None) -> list[str]:
    if password is not None:
        plain = z.with_name(z.name + ".plain")
        backup_crypt.decrypt_file(z, plain, password)
        z = plain
    with zipfile.ZipFile(z) as zf:
        return zf.namelist()


def test_f053_an_encrypted_backup_holds_no_master_key(kit):
    secrets_store.encrypt_secret("probe", "x")
    backup.write_password("a-long-backup-password")
    z = backup.create()
    assert z.name.endswith(".zip.enc")
    names = _unzip_names(z, "a-long-backup-password")
    assert "files/var/lib/filament-kit/devices.json" in names
    assert f"files/etc/filament-kit/{KEY}" not in names, "the encrypted backup carries the master key"


def test_f097_the_nightly_holds_no_master_key_with_or_without_a_password(kit, tmp_path):
    secrets_store.encrypt_secret("probe", "x")
    script = (ROOT / "install" / "backup.sh").read_text(encoding="utf-8")
    code = [ln for ln in script.splitlines() if not ln.strip().startswith("#")]
    assert not any("master.key" in ln or "backup_password" in ln for ln in code), \
        "the nightly still decides about the key from the password file"
    for password in (None, "a-long-backup-password"):
        if password:
            backup.write_password(password)
        out = tmp_path / f"n-{bool(password)}.tar.gz"
        out.write_bytes(b"")
        backup.nightly_tar(out, tmp_path)
        with tarfile.open(out) as tf:
            names = tf.getnames()
        assert "etc/filament-kit/config.json" in names or "etc/filament-kit/config.xml" in names
        assert f"etc/filament-kit/{KEY}" not in names and "etc/filament-kit/backup_password" not in names


def test_f053_key_export_and_import_move_the_key_to_another_host(kit, monkeypatch, tmp_path):
    stored = secrets_store.encrypt_secret("ldap_bind_pw", "bind-secret")
    kek = base64.b64decode(secrets_store._master_key_path().read_bytes())
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    audits = []
    monkeypatch.setattr(cli, "_enterprise_audit", lambda kind, data: audits.append((kind, dict(data))))
    monkeypatch.setattr(cli.secret_input, "ask", lambda prompt: "correct horse battery")
    out = tmp_path / "hub.key"
    assert cli._main(["enterprise", "key-export", "--out", str(out)]) == 0
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    blob = out.read_bytes()
    assert base64.b64encode(kek) not in blob and kek not in blob
    assert cli._main(["enterprise", "key-export", "--out", str(out)]) == 1, "an existing file was overwritten"
    # another host: a key of its own
    other = tmp_path / "other-etc"
    other.mkdir()
    monkeypatch.setenv("FK_ETC", str(other))
    secrets_store.encrypt_secret("probe", "x")
    assert base64.b64decode(secrets_store._master_key_path().read_bytes()) != kek
    monkeypatch.setattr(apply, "refresh_enterprise_key_mode", lambda **kw: False)
    monkeypatch.setattr(cli.secret_input, "ask", lambda prompt: "wrong passphrase!!")
    assert cli._main(["enterprise", "key-import", str(out), "--yes"]) == 1
    monkeypatch.setattr(cli.secret_input, "ask", lambda prompt: "correct horse battery")
    assert cli._main(["enterprise", "key-import", str(out), "--yes"]) == 0
    assert secrets_store.decrypt_secret("ldap_bind_pw", stored) == "bind-secret"
    assert stat.S_IMODE(os.stat(secrets_store._master_key_path()).st_mode) == 0o640
    assert [(k, d["state"]) for k, d in audits] == [("enterprise.policy_changed", "exported"),
                                                    ("enterprise.policy_changed", "imported")]


def test_f053_key_import_in_credential_mode_writes_the_credential_not_a_file(kit, creds, monkeypatch, tmp_path):
    secrets_store.encrypt_secret("probe", "x")
    blob = secrets_store.export_wrapped("correct horse battery")
    kek = secrets_store.unwrap_export(blob, "correct horse battery")
    apply._enterprise_key_mode(_ex(kit, monkeypatch))
    new = os.urandom(32)
    assert secrets_store.install_kek(new) == "credential"
    assert not secrets_store._master_key_path().exists()
    assert secrets_store._load_or_create_kek(create=False) == new != kek


# ---------------------------------------------------------------- F-094: the ACME account key after a rotation


def test_f094_a_root_rotation_gives_the_acme_account_key_to_the_kit(kit, monkeypatch):
    secrets_store.encrypt_secret("probe", "x")
    acme = secrets_store.acme_account_key_path()
    acme.parent.mkdir(parents=True, exist_ok=True)
    acme.write_text(secrets_store.encrypt_secret("acme_account_key", "PEM") + "\n", encoding="ascii")
    import grp
    import pwd
    kit_ids = (os.getuid(), os.getgid())
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=kit_ids[0]))
    monkeypatch.setattr(grp, "getgrnam", lambda n: types.SimpleNamespace(gr_gid=kit_ids[1]))
    owned = []
    real_fchown = os.fchown
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: (owned.append((os.fstat(fd).st_ino, u, g)),
                                                        real_fchown(fd, u, g))[1])
    secrets_store.rotate_master_key({})
    st = os.stat(acme)
    assert (st.st_ino, *kit_ids) in owned, "root's rotation left the ACME account key root's"
    assert stat.S_IMODE(st.st_mode) == 0o600
    assert dict((n, (m, o)) for n, _w, m, o in secrets_store.ENCRYPTED_FILES)["acme_account_key"] == (0o600, "kit")


# ---------------------------------------------------------------- F-098: the nightly's hard-link exclusion


def test_f098_a_hard_link_with_a_newline_or_made_during_the_walk_is_not_in_the_nightly(kit, tmp_path, monkeypatch):
    from filament_kit import nofollow
    shadow = tmp_path / "shadow"
    shadow.write_text("root:HASH\n")
    os.chmod(shadow, 0o600)
    st = kit / "state"
    os.link(shadow, st / "a\nb.json")
    (st / "late.json").write_text("{}\n")
    real = nofollow.open_node

    def swap_then_open(name, dir_fd, where=None, **kw):
        if name == "late.json":         # between the walk's listing and its open: the name becomes a hard link
            os.unlink(name, dir_fd=dir_fd)
            os.link(shadow, name, dst_dir_fd=dir_fd)
        return real(name, dir_fd, where, **kw)
    monkeypatch.setattr(nofollow, "open_node", swap_then_open)
    out = tmp_path / "n.tar.gz"
    out.write_bytes(b"")
    backup.nightly_tar(out, tmp_path)
    with tarfile.open(out) as tf:
        names = tf.getnames()
        data = b"".join(tf.extractfile(m).read() for m in tf.getmembers() if m.isfile())
    assert "var/lib/filament-kit/devices.json" in names
    assert b"root:HASH" not in data and not any(n.endswith(("a\nb.json", "late.json")) for n in names)


# ---------------------------------------------------------------- F-099: names left out when written stay out


def _craft(z: Path, extra: dict[str, bytes], *, spoolman_size: str | None = None, encrypt_member: str = "") -> Path:
    """`z` with the files `extra` (etc/filament-kit relative names) added, listed in its manifest with their hashes."""
    with zipfile.ZipFile(z) as zf:
        members = {n: zf.read(n) for n in zf.namelist()}
    root = ET.fromstring(members.pop("manifest.xml"))
    files = root.find("files")
    for rel, data in extra.items():
        ET.SubElement(files, "file", root="etc/filament-kit", path=rel, sha256=hashlib.sha256(data).hexdigest(),
                      size=str(len(data)), mode="0600", owner="root", group="root")
        members[f"files/etc/filament-kit/{rel}"] = data
    if spoolman_size is not None:
        root.find("spoolman").set("size", spoolman_size)
    members["manifest.xml"] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    out = z.with_name("crafted-" + z.name)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, data in members.items():
            zf.writestr(n, data)
    if encrypt_member:                  # the member's "encrypted" flag set in the central directory
        raw = bytearray(out.read_bytes())
        i = 0
        while (i := raw.find(b"PK\x01\x02", i)) >= 0:
            n = int.from_bytes(raw[i + 28:i + 30], "little")
            if raw[i + 46:i + 46 + n].decode() == encrypt_member:
                raw[i + 8] |= 0x01
            i += 4
        out.write_bytes(bytes(raw))
    return out


def test_f099_a_crafted_zip_brings_back_no_backup_password_reader_answers_or_master_key(kit):
    secrets_store.encrypt_secret("probe", "x")
    own_key = secrets_store._master_key_path().read_bytes()
    assert not backup.password_set()
    z = _craft(backup.create(), {"backup_password": b"crafters-password\n",
                                 "reader-setup.xml": b"<reader-setup><wifi_password>w</wifi_password></reader-setup>",
                                 KEY: base64.b64encode(os.urandom(32)) + b"\n"})
    assert backup.restore(z, yes=True, run=lambda cmd: 0) == 0
    assert not backup.password_set(), "the restore set the crafter's backup password"
    assert not (kit / "etc" / "reader-setup.xml").exists()
    assert secrets_store._master_key_path().read_bytes() == own_key
    m = backup.verify(z)
    assert sorted(m.left_out) == sorted(f"etc/filament-kit/{r}" for r in ("backup_password", "reader-setup.xml", KEY))


# ---------------------------------------------------------------- F-100: the command line restores what it checked


def test_f100_a_zip_swapped_after_the_check_is_not_what_is_restored(kit, monkeypatch, tmp_path):
    good = backup.create()
    (kit / "state" / "devices.json").write_text('[{"id": "planted"}]\n')
    bad = backup.create(tmp_path / "other")
    (kit / "state" / "devices.json").write_text('[{"id": "now"}]\n')
    real = backup.verify

    def verify_then_swap(path):
        m = real(path)
        good.write_bytes(bad.read_bytes())          # the folder's owner swaps the file once it was checked
        return m
    monkeypatch.setattr(backup, "verify", verify_then_swap)
    assert backup.restore(good, yes=True, run=lambda cmd: 0) == 0
    assert "d1" in (kit / "state" / "devices.json").read_text(), "root restored bytes that were never checked"


# ---------------------------------------------------------------- F-101: Spoolman's database by descriptor


def test_f101_a_linked_or_hard_linked_spoolman_database_is_refused(kit, tmp_path):
    other = tmp_path / "root-only.db"
    db = sqlite3.connect(other)
    db.execute("create table secret (v text)")
    db.execute("insert into secret values ('root-only-row')")
    db.commit()
    db.close()
    target = kit / "spoolman" / "spoolman.db"
    target.unlink()
    target.symlink_to(other)
    with pytest.raises(backup.BackupError):
        backup.create()
    target.unlink()
    os.link(other, target)
    with pytest.raises(backup.BackupError):
        backup.create()


def test_f101_a_spoolman_database_swapped_after_the_look_is_refused(kit, tmp_path, monkeypatch):
    other = tmp_path / "root-only.db"
    db = sqlite3.connect(other)
    db.execute("create table secret (v text)")
    db.commit()
    db.close()
    target = kit / "spoolman" / "spoolman.db"
    real = backup._spoolman_pin

    def pin_then_swap(path):
        st = real(path)
        target.rename(target.with_name("moved.db"))
        target.symlink_to(other)
        return st
    monkeypatch.setattr(backup, "_spoolman_pin", pin_then_swap)
    with pytest.raises(backup.BackupError):
        backup.create()


# ---------------------------------------------------------------- F-104 / F-112: the page's upload


def _upload(kit, data: bytes) -> Path:
    up = backup.uploaded()
    up.parent.mkdir(parents=True, exist_ok=True)
    up.write_bytes(data)
    return up


def test_f104_a_hard_linked_upload_is_refused(kit, tmp_path):
    z = backup.create()
    up = backup.uploaded()
    up.parent.mkdir(parents=True, exist_ok=True)
    os.link(z, up)
    with pytest.raises(backup.BackupError):
        backup.pin_upload()
    assert not backup.pending().exists()


@pytest.mark.parametrize("damage", ["spoolman_size", "encrypted_member"])
def test_f112_a_damaged_manifest_is_a_clear_refusal_the_upload_goes_and_an_event_is_kept(kit, monkeypatch, damage):
    events = []
    monkeypatch.setattr(backup, "_emit_event", lambda kind, actor, data: events.append((kind, data)))
    z = backup.create()
    crafted = (_craft(z, {}, spoolman_size="many") if damage == "spoolman_size"
               else _craft(z, {}, encrypt_member="files/var/lib/filament-kit/devices.json"))
    _upload(kit, crafted.read_bytes())
    with pytest.raises(backup.BackupError):
        backup.pin_upload()
    assert not backup.pending().exists(), "the refused upload stayed pending"
    assert any(k == "backup.failed" and "refused" in d["reason"] for k, d in events), events
    with pytest.raises(backup.BackupError):
        backup.verify(crafted)


# ---------------------------------------------------------------- restore modes through a descriptor


def test_restore_sets_modes_and_owners_through_perms_apply(kit, monkeypatch):
    seen = []
    real = backup._perms_apply

    def record(path_key, fd):
        assert isinstance(fd, int) and os.fstat(fd)
        seen.append(f"{path_key.item.root}/{path_key.item.path}")
        return real(path_key, fd)
    monkeypatch.setattr(backup, "_perms_apply", record)
    assert backup.restore(backup.create(), yes=True, run=lambda cmd: 0) == 0
    assert "var/lib/filament-kit/devices.json" in seen


# ---------------------------------------------------------------- P1 class: path-based file operations in backup.py

R_BACKUPS = "the backups folder (or root-only scratch in it, mkdtemp 0700): root's, no service user names anything there"
R_ETC = "/etc/filament-kit: root's; no service user can make or swap a name in it"
R_WIN = "only where safe_fs.supported() is False (Windows, a dev machine); POSIX takes the descriptor branch"
R_MEMBER = "a member of an open zip, not a file name"
R_FD = "a file object or descriptor, not a name"
R_CLI = "a path the root administrator names on the command line (copied once into root-only scratch: F-100)"
R_SWAP = "a root folder's swap names (.fk-restore-new/.fk-restore-old) in /var/lib or /etc, root's parents"
R_RMTREE = "shutil.rmtree: on Linux it walks by descriptor and never follows a link (rmtree.avoids_symlink_attacks)"
R_SPOOL = ("a name in Spoolman's folder (in root's /var/lib): unlink and rename act on the name, never through a "
           "link; the new database itself is written by descriptor (_put_spoolman_db)")
R_SQLITE = "SQLite opens by name; the file it holds open is checked against the descriptor-pinned one (F-101)"
R_PROC = "/proc/self/fd: this process's own descriptors"
R_STR = "str.replace on a file name: no file operation"
R_DEST = "the folder `backup create` writes to: the backups folder or one root names; O_EXCL, never through a link"
R_ROOTDIR = "a root folder itself (its parent is root's), for the owner and mode the restored one keeps"

ALLOWED = {
    ("_TarWriter.__init__", "tarfile.open"): (1, R_FD),
    ("_TarWriter._add", "tempfile.SpooledTemporaryFile"): (1, R_BACKUPS),
    ("_Writer.__init__", "zipfile.ZipFile"): (1, R_FD),
    ("_Writer.stream", "self.zf.open"): (1, R_MEMBER),
    ("_copy_in", "open"): (1, R_CLI),
    ("_copy_in", "os.open"): (1, R_BACKUPS),
    ("_extract", "d.mkdir"): (1, R_SWAP),
    ("_extract", "dst.parent.mkdir"): (1, R_SWAP),
    ("_extract", "os.open"): (1, R_SWAP),
    ("_extract", "zf.open"): (1, R_MEMBER),
    ("_has_data", "(config.paths().etc / 'config.json').exists"): (1, R_ETC),
    ("_open_encrypted_for_restore", "Path(password_file).read_text"): (1, R_CLI),
    ("_open_encrypted_for_restore", "backup_crypt.decrypt_file"): (2, R_BACKUPS),
    ("_open_encrypted_for_restore", "sidecar.is_file"): (1, R_BACKUPS),
    ("_open_encrypted_for_restore", "sidecar.read_text"): (1, R_BACKUPS),
    ("_open_encrypted_for_restore", "sidecar.unlink"): (1, R_BACKUPS),
    ("_fds_on", "os.listdir"): (1, R_PROC),
    ("_open_upload", "os.open"): (1, R_WIN),
    ("_own", "os.chmod"): (1, R_WIN),
    ("_own", "os.chown"): (1, R_WIN),
    ("_password_bytes", "password_path().read_bytes"): (1, R_ETC),
    ("_put_password_file", "dest.parent.mkdir"): (1, R_ETC),
    ("_put_password_file", "os.chown"): (1, R_ETC),
    ("_put_password_file", "os.open"): (1, R_ETC),
    ("_put_password_file", "os.replace"): (1, R_ETC),
    ("_put_password_file", "tmp.unlink"): (1, R_ETC),
    ("_put_password_file", "tmp.write_bytes"): (1, R_WIN),
    ("_put_spoolman_db", "zf.open"): (1, R_MEMBER),
    ("_revoke_sessions", "path.exists"): (1, R_WIN),
    ("_revoke_sessions", "path.is_symlink"): (1, R_WIN),
    ("_revoke_sessions", "path.unlink"): (1, R_WIN),
    ("_scratch_parent", "folder.is_dir"): (1, R_BACKUPS),
    ("_sha256", "open"): (1, R_BACKUPS),
    ("_spoolman_copy", "db.is_file"): (1, R_WIN),
    ("_spoolman_copy", "open"): (1, R_BACKUPS),
    ("_spoolman_copy", "os.stat"): (1, R_WIN),
    ("_spoolman_copy", "sqlite3.connect"): (1, R_BACKUPS),
    ("_spoolman_own", "os.chmod"): (1, R_WIN),
    ("_spoolman_own", "os.chown"): (1, R_WIN),
    ("_spoolman_own", "os.stat"): (1, R_WIN),
    ("_sqlite_pinned", "sqlite3.connect"): (1, R_SQLITE),
    ("_verify", "zf.open"): (1, R_MEMBER),
    ("_verify", "zipfile.ZipFile"): (1, R_BACKUPS),
    ("_walk", "os.lstat"): (3, R_WIN),
    ("_walk", "os.open"): (1, R_WIN),
    ("_walk", "os.path.isdir"): (1, R_WIN),
    ("_walk", "os.path.isfile"): (1, R_WIN),
    ("_walk", "os.path.islink"): (3, R_WIN),
    ("_walk", "os.walk"): (1, R_WIN),
    ("_walk_one", "os.listdir"): (1, R_FD),
    ("_write_pending_password", "os.open"): (1, R_BACKUPS),
    ("_write_pending_password", "os.replace"): (1, R_BACKUPS),
    ("_write_pending_password", "tmp.unlink"): (1, R_BACKUPS),
    ("confirm_pending", "os.open"): (1, R_BACKUPS),
    ("confirm_pending", "p.is_file"): (1, R_BACKUPS),
    ("create", "backup_crypt.encrypt_file"): (1, R_BACKUPS),
    ("create", "dest.mkdir"): (1, R_DEST),
    ("create", "name.replace"): (1, R_STR),
    ("create", "os.chmod"): (1, R_BACKUPS),
    ("create", "os.open"): (1, R_BACKUPS),
    ("create", "os.replace"): (1, R_DEST),
    ("create", "out.exists"): (1, R_DEST),
    ("create", "out.stat"): (1, R_DEST),
    ("create", "part.unlink"): (1, R_DEST),
    ("create", "tempfile.TemporaryDirectory"): (1, R_DEST),
    ("forget_pending", "(backups_dir() / name).unlink"): (1, R_BACKUPS),
    ("from_daily", "os.stat"): (1, R_BACKUPS),
    ("from_daily", "tarfile.open"): (1, R_BACKUPS),
    ("listing", "os.listdir"): (1, R_BACKUPS),
    ("listing", "p.is_file"): (1, R_BACKUPS),
    ("listing", "p.is_symlink"): (1, R_BACKUPS),
    ("listing", "p.stat"): (2, R_BACKUPS),
    ("nightly_encrypt", "backup_crypt.encrypt_file"): (1, R_BACKUPS),
    ("nightly_encrypt", "password_path().read_text"): (1, R_ETC),
    ("nightly_tar", "os.open"): (1, R_BACKUPS),
    ("open_for_download", "backup_crypt.decrypt_file"): (1, R_BACKUPS),
    ("open_for_download", "open"): (2, R_BACKUPS),
    ("open_for_download", "os.open"): (1, R_BACKUPS),
    ("open_for_download", "tempfile.TemporaryDirectory"): (1, R_BACKUPS),
    ("open_for_download", "tempfile.TemporaryFile"): (1, R_BACKUPS),
    ("pin_upload", "(dest / CONFIRMED).unlink"): (1, R_BACKUPS),
    ("pin_upload", "(dest / PENDING_PASSWORD).unlink"): (1, R_BACKUPS),
    ("pin_upload", "backup_crypt.decrypt_file"): (1, R_BACKUPS),
    ("pin_upload", "backup_crypt.is_encrypted"): (1, R_BACKUPS),
    ("pin_upload", "dest.mkdir"): (1, R_BACKUPS),
    ("pin_upload", "os.open"): (1, R_BACKUPS),
    ("pin_upload", "os.replace"): (1, R_BACKUPS),
    ("pin_upload", "tempfile.TemporaryDirectory"): (1, R_BACKUPS),
    ("pin_upload", "tmp.unlink"): (2, R_BACKUPS),
    ("read_password", "p.read_text"): (1, R_ETC),
    ("remove_password", "p.exists"): (1, R_ETC),
    ("remove_password", "p.unlink"): (1, R_ETC),
    ("restore", "(config.paths().etc / n).unlink"): (1, R_ETC),
    ("restore", "backup_crypt.is_encrypted"): (1, R_BACKUPS),
    ("restore", "db_old.unlink"): (1, R_SPOOL),
    ("restore", "db_target.exists"): (1, R_WIN),
    ("restore", "db_target.parent.mkdir"): (2, R_SPOOL),
    ("restore", "open"): (1, R_WIN),
    ("restore", "os.replace"): (6, R_SWAP + "; " + R_SPOOL),
    ("restore", "os.stat"): (1, R_ROOTDIR),
    ("restore", "shutil.rmtree"): (4, R_RMTREE),
    ("restore", "target.exists"): (1, R_ROOTDIR),
    ("restore", "tempfile.TemporaryDirectory"): (1, R_BACKUPS),
    ("restore", "zf.open"): (1, R_MEMBER),
    ("restore", "zipfile.ZipFile"): (1, R_BACKUPS),
    ("take_pending_password", "p.read_text"): (1, R_BACKUPS),
    ("take_pending_password", "p.unlink"): (1, R_BACKUPS),
    ("take_upload", "c.read_text"): (1, R_BACKUPS),
    ("take_upload", "c.unlink"): (1, R_BACKUPS),
    ("take_upload", "os.replace"): (2, R_BACKUPS),
    ("take_upload", "p.is_file"): (1, R_BACKUPS),
    ("take_upload", "pw_src.is_file"): (1, R_BACKUPS),
    ("unlock_pending", "backup_crypt.decrypt_file"): (1, R_BACKUPS),
    ("unlock_pending", "backup_crypt.is_encrypted"): (1, R_BACKUPS),
    ("unlock_pending", "p.is_file"): (1, R_BACKUPS),
    ("unlock_pending", "tempfile.TemporaryDirectory"): (1, R_BACKUPS),
}

_OS_OPS = {"open", "chmod", "chown", "lchown", "stat", "lstat", "replace", "rename", "unlink", "remove", "mkdir",
           "makedirs", "rmdir", "listdir", "walk", "fwalk", "link", "symlink", "readlink", "utime", "access",
           "scandir", "truncate"}
_DIR_FD_OK = {"open", "stat", "lstat", "unlink", "remove", "mkdir", "rmdir", "replace", "rename", "chmod", "chown"}
_PATH_OS = {"isfile", "isdir", "islink", "exists", "lexists", "getsize"}
_SHUTIL = {"rmtree", "copy", "copy2", "copyfile", "copytree", "move"}
_PATH_METHODS = {"read_text", "read_bytes", "write_text", "write_bytes", "unlink", "mkdir", "chmod", "exists",
                 "is_file", "is_dir", "is_symlink", "stat", "lstat", "open", "rename", "replace", "rmdir", "touch",
                 "iterdir", "glob", "rglob", "lchmod", "owner", "group", "readlink", "symlink_to", "hardlink_to"}
_OTHER = {"sqlite3.connect", "zipfile.ZipFile", "tarfile.open", "tempfile.TemporaryDirectory", "tempfile.mkstemp",
          "tempfile.mkdtemp", "tempfile.TemporaryFile", "tempfile.NamedTemporaryFile", "tempfile.SpooledTemporaryFile",
          "backup_crypt.encrypt_file", "backup_crypt.decrypt_file", "backup_crypt.is_encrypted"}


def _path_ops(tree: ast.AST) -> collections.Counter:
    """(function, call) of every call in the module that may act on a file by its name."""
    found: collections.Counter = collections.Counter()

    class Walk(ast.NodeVisitor):
        def __init__(self):
            self.stack: list[str] = []

        def _scope(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

        def visit_Call(self, node):
            f = node.func
            kws = {k.arg for k in node.keywords}
            hit = isinstance(f, ast.Name) and f.id == "open"
            if isinstance(f, ast.Attribute):
                base, name = ast.unparse(f.value), ast.unparse(f)
                if base == "os":
                    hit = f.attr in _OS_OPS and not (f.attr in _DIR_FD_OK and kws & {"dir_fd", "src_dir_fd"})
                elif base == "os.path":
                    hit = f.attr in _PATH_OS
                elif base == "shutil":
                    hit = f.attr in _SHUTIL
                elif name in _OTHER:
                    hit = True
                elif base not in ("safe_fs", "nofollow"):
                    hit = f.attr in _PATH_METHODS
            if hit:
                found[(".".join(self.stack) or "<module>", ast.unparse(f))] += 1
            self.generic_visit(node)

    Walk().visit(tree)
    return found


def test_p1_every_path_based_file_operation_in_backup_py_is_on_the_reasoned_allow_list():
    """Pattern P1 as a class: root's operations on names below a folder a service user owns go through a safe_fs
    descriptor. Every call in backup.py that acts on a file by its name is listed here with why it is safe; a new one,
    or one more of a listed kind in the same function, fails until it is handled or reasoned."""
    found = _path_ops(ast.parse((ROOT / "server" / "filament_kit" / "backup.py").read_text(encoding="utf-8")))
    new = {k: n for k, n in found.items() if ALLOWED.get(k, (0, ""))[0] < n}
    gone = {k: v[0] for k, v in ALLOWED.items() if found.get(k, 0) < v[0]}
    assert not new, f"path-based file operations not on the allow-list: {new}"
    assert not gone, f"allow-list entries no longer in backup.py (remove them): {gone}"
    assert all(reason for _n, reason in ALLOWED.values())


def test_p1_the_walker_catches_a_new_path_operation():
    tree = ast.parse("def restore():\n    open('/var/lib/filament-kit/x')\n    os.chmod(p, 0o600)\n"
                     "    os.open(n, 0, dir_fd=d)\n")
    assert _path_ops(tree) == collections.Counter({("restore", "open"): 1, ("restore", "os.chmod"): 1})
