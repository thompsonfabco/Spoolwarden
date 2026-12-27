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
import re
import sqlite3
import stat
import sys
import tarfile
import types
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import enterprise_seal
import pytest

from test_backup import native_inventory
from spoolwarden import apply, backup, backup_crypt, cli, config, safe_fs
from spoolwarden import secret_input
from spoolwarden.cli import enterprise_ops
from spoolwarden.enterprise import acme_client, secrets_store, users
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import ops as ops_repos
from spoolwarden.apply import executor as apply_executor, systemd_units as apply_systemd_units

ROOT = Path(__file__).resolve().parents[2]
KEY = "enterprise/master.key"
# Windows (a development machine, never a Hub): safe_fs is not supported there, so backup_io falls back to plain path
# calls by design (backup_io.py), and the file system has no POSIX modes, owners or links like those the checks make
WINDOWS = sys.platform == "win32"
posix_files = pytest.mark.skipif(WINDOWS, reason="Windows: no descriptor-anchored file calls, POSIX links or owners "
                                                 "(backup_io uses plain paths there)")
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
    monkeypatch.setenv("FK_CREDSTORE", str(tmp_path / "credstore"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for var in ("CREDENTIALS_DIRECTORY", "SPOOLWARDEN_SECRETS_KEY", "SPOOLWARDEN_KEY_MODE"):
        monkeypatch.delenv(var, raising=False)
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    enterprise_seal.fast_scrypt(monkeypatch)
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}
    config.save(cfg)
    backup.write_password(PASSWORD)
    (tmp_path / "state" / "devices.json").write_text('[{"id": "d1"}]\n')
    native_inventory(tmp_path, monkeypatch)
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
    ex = apply._Exec(lambda cmd: None, kit / "opt", kit / "root")      # not dry: it writes under kit/root
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")                          # everything else still runs no systemctl
    return ex


def _dropins(kit) -> dict[str, str | None]:
    out = {}
    for unit in apply_systemd_units.ENTERPRISE_KEY_UNITS:
        f = kit / "root" / apply_systemd_units.ENTERPRISE_KEY_DROPIN.format(unit=unit).lstrip("/")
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
    assert apply_executor._enterprise_key_mode(_ex(kit, monkeypatch))
    units = _dropins(kit)
    # every unit that reads or writes enterprise secrets (backup unit dumps PG as sw_backup and needs no master key)
    assert set(units) == {"filament-kit.service", "filament-kit-setup@.service", "filament-kit-setup-job@.service",
                          "filament-kit-build.service"}
    for unit, text in units.items():
        assert text is not None, unit
        assert (f"LoadCredentialEncrypted=enterprise_master_key:{secrets_store.credential_path()}\n" in text
                and f"Environment={secrets_store.MODE_ENV}=credential\n" in text), text
    assert not key_path.exists(), "the key file stays beside the credential"
    cred = secrets_store.credential_path()
    assert WINDOWS or stat.S_IMODE(os.stat(cred).st_mode) == 0o600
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
    apply_executor._enterprise_key_mode(_ex(kit, monkeypatch))
    assert os.path.exists(secrets_store.credential_path())
    secrets_store.set_key_mode_setting("file")
    assert secrets_store.key_mode_setting() == "file"
    assert apply_executor._enterprise_key_mode(_ex(kit, monkeypatch))
    assert set(_dropins(kit).values()) == {None}
    assert not os.path.lexists(secrets_store.credential_path())
    key_path = secrets_store._master_key_path()
    assert WINDOWS or stat.S_IMODE(os.stat(key_path).st_mode) == 0o640
    assert secrets_store.decrypt_secret("oidc_client_secret", stored) == "oidc-secret"


def test_f052_auto_on_a_host_without_systemd_creds_keeps_the_key_file(kit, monkeypatch):
    monkeypatch.setattr(secrets_store, "credentials_supported", lambda: False, raising=False)
    secrets_store.encrypt_secret("probe", "x")
    apply_executor._enterprise_key_mode(_ex(kit, monkeypatch))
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
    apply_executor._enterprise_key_mode(_ex(kit, monkeypatch))
    with pytest.raises(secrets_store.SecretsError):
        secrets_store.rotate_master_key({})
    assert not secrets_store._new_master_key_path().exists() and not secrets_store._master_key_path().exists()


def test_f052_every_unit_that_runs_the_kit_is_classified_for_the_credential():
    """Completeness: each shipped unit either gets the credential drop-in or is named here with why it needs none."""
    no_secrets = {
        "spoolwarden-archive-expire.service": "removes old conversion archives (root): reads no secret",
        "filament-kit-backup.service": "PostgreSQL dump via sw_backup: no master key needed",
        "spoolwarden-datastore-check.service": "the database mode check (root): reads the record and probes "
                                                "read-only; no master key needed",
        "filament-kit-db-maint.service": "PostgreSQL maintenance timer (root): no master key needed",
        "filament-kit-egress.service": "egress rewrite (root, no User=): the CA bundle its OIDC discovery reads is "
                                       "decrypted by root itself with systemd-creds, as the root command line",
        "filament-kit-ldap-sync.service": "LDAP sync pass (root, no User=): the bind password is decrypted by root "
                                          "itself with systemd-creds, as the root command line",
        "filament-kit-library.service": "library update: no enterprise secret",
        "filament-kit-moonraker-inventory.service": "shares the native SQLite database and does not use Enterprise credentials",
        "filament-kit-inventory.service": "the native inventory service uses its own local SQLite database",
        "filament-kit-station-pair.service": "the station's pairing: no enterprise secret",
        "filament-kit-station-ota.service": "the station's update or restart request (root): an update runs an apply, which "
                                            "decrypts the credential with systemd-creds, as the scheduled update",
        "filament-kit-station.service": "the station PC: no enterprise module",
        "filament-kit-update.service": "update (root): an apply it runs decrypts the credential with systemd-creds",
        "filament-kit-web.service": "the web unit: no enterprise secret (it reaches them through the kit API)",
    }
    shipped = {p.name for p in (ROOT / "install" / "systemd").glob("*.service")}
    assert shipped == set(apply_systemd_units.ENTERPRISE_KEY_UNITS) | set(no_secrets), shipped ^ (set(apply_systemd_units.ENTERPRISE_KEY_UNITS)
                                                                                   | set(no_secrets))


# ---------------------------------------------------------------- I14 (F-053, F-097): no key in any backup


def _plain(z: Path, password: str = PASSWORD) -> Path:
    """The zip inside the encrypted backup `z`, written beside the backups folder (not into it); a plain zip as it is."""
    if not backup_crypt.is_encrypted(z):
        return z
    out = z.parent.parent / (z.name + ".plain")
    backup_crypt.decrypt_file(z, out, password)
    return out


def _unzip_names(z: Path, password: str = PASSWORD) -> list[str]:
    with zipfile.ZipFile(_plain(z, password)) as zf:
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
        else:
            backup.remove_password()        # the tar itself never depends on the password (backup.sh encrypts it)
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
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    audits = []
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda kind, data: audits.append((kind, dict(data))))
    monkeypatch.setattr(secret_input, "ask", lambda prompt: "correct horse battery")
    out = tmp_path / "hub.key"
    assert cli._main(["enterprise", "key-export", "--out", str(out)]) == 0
    assert WINDOWS or stat.S_IMODE(os.stat(out).st_mode) == 0o600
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
    monkeypatch.setattr(secret_input, "ask", lambda prompt: "wrong passphrase!!")
    assert cli._main(["enterprise", "key-import", str(out), "--yes"]) == 1
    monkeypatch.setattr(secret_input, "ask", lambda prompt: "correct horse battery")
    assert cli._main(["enterprise", "key-import", str(out), "--yes"]) == 0
    assert secrets_store.decrypt_secret("ldap_bind_pw", stored) == "bind-secret"
    assert WINDOWS or stat.S_IMODE(os.stat(secrets_store._master_key_path()).st_mode) == 0o640
    assert [(k, d["state"]) for k, d in audits] == [("enterprise.policy_changed", "exported"),
                                                    ("enterprise.policy_changed", "import_refused"),
                                                    ("enterprise.policy_changed", "imported")]


def test_f053_key_import_in_credential_mode_writes_the_credential_not_a_file(kit, creds, monkeypatch, tmp_path):
    secrets_store.encrypt_secret("probe", "x")
    blob = secrets_store.export_wrapped("correct horse battery")
    kek = secrets_store.unwrap_export(blob, "correct horse battery")
    apply_executor._enterprise_key_mode(_ex(kit, monkeypatch))
    new = os.urandom(32)
    assert secrets_store.install_kek(new) == "credential"
    assert not secrets_store._master_key_path().exists()
    assert secrets_store._load_or_create_kek(create=False) == new != kek


# ---------------------------------------------------------------- F-094: the ACME account key after a rotation


def _acme_key_enc() -> str:
    """The stored ACME account key of the default directory, as the database holds it (`ops.acme_account`)."""
    with get_store("service").write.task("acme") as tx:
        row = ops_repos.acme_account_get(tx, acme_client._DEFAULT_DIRECTORY_URL)
    return row.key_enc if row is not None else ""


def test_f094_a_root_rotation_keeps_the_acme_account_key_readable_by_the_kit(kit):
    """The ACME account key is a database row, not a file: root's rotation re-encrypts it under the new master key in
    the same transaction as every configuration secret, so the kit server reads it on after the rotation."""
    k1 = acme_client.ensure_account_key()
    before = _acme_key_enc()
    assert before.startswith(secrets_store.ENC_PREFIX)
    secrets_store.rotate_all_secrets()
    assert _acme_key_enc() != before
    k2 = acme_client.ensure_account_key()
    assert k1.private_numbers().private_value == k2.private_numbers().private_value


# ---------------------------------------------------------------- F-098: the nightly's hard-link exclusion


@posix_files
def test_f098_a_hard_link_with_a_newline_or_made_during_the_walk_is_not_in_the_nightly(kit, tmp_path, monkeypatch):
    from spoolwarden import nofollow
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
    """`z` with the files `extra` (etc/filament-kit relative names) added, listed in its manifest with their hashes;
    a plain zip, as a crafter writes it."""
    with zipfile.ZipFile(_plain(z)) as zf:
        members = {n: zf.read(n) for n in zf.namelist()}
    root = ET.fromstring(members.pop("manifest.xml"))
    files = root.find("files")
    for rel, data in extra.items():
        ET.SubElement(files, "file", root="etc/filament-kit", path=rel, sha256=hashlib.sha256(data).hexdigest(),
                      size=str(len(data)), mode="0600", owner="root", group="root")
        members[f"files/etc/filament-kit/{rel}"] = data
    if spoolman_size is not None:
        root.find("inventory").set("size", spoolman_size)
    members["manifest.xml"] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    out = z.with_name("crafted-" + z.name.removesuffix(".enc"))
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
    assert backup.read_password() == PASSWORD
    z = _craft(backup.create(), {"backup_password": b"crafters-password\n",
                                 "reader-setup.xml": b"<reader-setup><wifi_password>w</wifi_password></reader-setup>",
                                 KEY: base64.b64encode(os.urandom(32)) + b"\n"})
    assert backup.restore(z, yes=True, run=lambda cmd: 0) == 0
    assert backup.read_password() == PASSWORD, "the restore set the crafter's backup password"
    assert not (kit / "etc" / "reader-setup.xml").exists()
    assert secrets_store._master_key_path().read_bytes() == own_key
    m = backup.verify(z)
    assert sorted(m.left_out) == sorted(f"etc/filament-kit/{r}" for r in ("backup_password", "reader-setup.xml", KEY,
                                                                           "enterprise/database.xml"))


# ---------------------------------------------------------------- F-100: the command line restores what it checked


def test_f100_a_zip_swapped_after_the_check_is_not_what_is_restored(kit, monkeypatch, tmp_path):
    good = backup.create()
    (kit / "state" / "devices.json").write_text('[{"id": "planted"}]\n')
    bad = backup.create(tmp_path / "other")
    (kit / "state" / "devices.json").write_text('[{"id": "now"}]\n')
    real = backup.verify

    def verify_then_swap(path, **kw):
        m = real(path, **kw)
        good.write_bytes(bad.read_bytes())          # the folder's owner swaps the file once it was checked
        return m
    for mod in (backup, backup.restore_flow):
        monkeypatch.setattr(mod, "verify", verify_then_swap)
    assert backup.restore(good, yes=True, run=lambda cmd: 0) == 0
    assert "d1" in (kit / "state" / "devices.json").read_text(), "root restored bytes that were never checked"


# ---------------------------------------------------------------- F-101: Spoolman's database by descriptor


@posix_files
def test_f101_a_linked_or_hard_linked_spoolman_database_is_refused(kit, tmp_path):
    other = tmp_path / "root-only.db"
    db = sqlite3.connect(other)
    db.execute("create table secret (v text)")
    db.execute("insert into secret values ('root-only-row')")
    db.commit()
    db.close()
    target = kit / "native" / "inventory.db"
    target.unlink()
    target.symlink_to(other)
    with pytest.raises(backup.BackupError):
        backup.create()
    target.unlink()
    os.link(other, target)
    with pytest.raises(backup.BackupError):
        backup.create()


@posix_files
def test_f101_a_spoolman_database_swapped_after_the_look_is_refused(kit, tmp_path, monkeypatch):
    other = tmp_path / "root-only.db"
    db = sqlite3.connect(other)
    db.execute("create table secret (v text)")
    db.commit()
    db.close()
    target = kit / "native" / "inventory.db"
    real = backup._spoolman_pin

    def pin_then_swap(path, owner="spoolwarden-inventory"):
        st = real(path, owner)
        target.rename(target.with_name("moved.db"))
        target.symlink_to(other)
        return st
    monkeypatch.setattr(backup.archive, "_spoolman_pin", pin_then_swap)
    with pytest.raises(backup.BackupError):
        backup.create()


# ---------------------------------------------------------------- F-104 / F-112: the page's upload


def _upload(kit, data: bytes) -> Path:
    up = backup.uploaded()
    up.parent.mkdir(parents=True, exist_ok=True)
    up.write_bytes(data)
    return up


@posix_files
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
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "_emit_event", lambda kind, actor, data: events.append((kind, data)))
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


@posix_files
def test_restore_sets_modes_and_owners_through_perms_apply(kit, monkeypatch):
    seen = []
    real = backup._perms_apply

    def record(path_key, fd):
        assert isinstance(fd, int) and os.fstat(fd)
        seen.append(f"{path_key.item.root}/{path_key.item.path}")
        return real(path_key, fd)
    monkeypatch.setattr(backup.policy, "_perms_apply", record)
    assert backup.restore(backup.create(), yes=True, run=lambda cmd: 0) == 0
    assert "var/lib/filament-kit/devices.json" in seen


# ---------------------------------------------------------------- P1 class, by construction (DECISIONS E12)
#
# backup.py reaches the file system only through backup_io (descriptor-anchored, tested directly below), safe_fs and
# nofollow. The test fails on any other way in: a module import or from-import that is not on the short list below, a
# use of a banned name (os, shutil, zipfile, tarfile, sqlite3, tempfile, io, subprocess, the XML parsers, the builtin
# open, getattr, __import__, importlib, eval, ...), a call of a method that touches a file by name (every method
# pathlib.Path has beyond PurePath, computed from pathlib itself, and the archive / XML ones) on anything but the
# wrappers, or a use of a project module's file-taking function.

# module -> why it is safe: none of these opens, changes or lists a file by a name it is given
PURE_IMPORTS = {
    "__future__": "annotations only",
    "hashlib": "hashes bytes", "hmac": "compares digests", "logging": "the module's logger (its handlers are set "
    "elsewhere)", "re": "patterns", "secrets": "random tokens", "socket": "gethostname only", "stat": "mode bits",
    "sys": "argv, exit and stderr of the __main__ entry", "time": "clocks", "dataclasses": "records",
    "typing": "annotations", "json": "parses bytes already read", "grp": "the group database by id",
    "pwd": "the user database by id",
}
PATHLIB_NAMES = {"Path": "names and types; its file methods are refused below by name"}
# relative imports (module-level and in functions): the project's modules backup.py may name
PROJECT_IMPORTS = {"API_VERSION", "__version__", "backup_crypt", "config", "demo", "event_sink", "events", "modules",
                   "nofollow", "output", "release", "safe_fs", "backup_io", "apply", "siem", "conninfo", "sessions",
                   "get_providers", "datastore_mode", "datastore_status", "moved_store", "status"}
_VERIFY_MOD_NAME = "verifier" if (Path(backup.__file__).parent / "verifier.py").is_file() else "verify"
BACKUP_MODULES = {"archive", "policy", "restore_flow", "retention", _VERIFY_MOD_NAME}
WRAPPERS = {"bio", "safe_fs", "nofollow"}
# project modules with file-taking functions: only these attributes
RESTRICTED = {"backup_crypt": {"encrypt_stream", "decrypt_stream", "WrongPasswordOrDamaged", "WRONG_MESSAGE"},
              "apply": {"_unit_files"},
              "siem": {"audit_state", "notice_restore"},
              # the restore's sign-out: a path name (its file test goes through bio) and two database calls
              "conninfo": {"database_xml_path"},
              "sessions": {"clear_seals", "revoke_all_sessions"}}
BANNED_NAMES = {"open", "getattr", "setattr", "delattr", "__import__", "eval", "exec", "compile", "globals", "vars",
                "locals", "breakpoint", "importlib", "os", "shutil", "pathlib", "zipfile", "tarfile",
                "sqlite3", "tempfile", "io", "subprocess", "ET", "SafeET", "xml", "defusedxml", "lxml", "filecmp",
                "glob", "fnmatch", "getpass", "zlib", "gzip", "bz2", "lzma", "fcntl", "mmap", "ctypes", "posix",
                "nt", "_os", "sh", "builtins", "__builtins__"}


# Every attribute backup.py takes from a module it imports, as it is today: a new one (bio.os, bio.ZipFile,
# config.os, events._open, release.keep, sys.modules, logging.FileHandler, socket.socket, ...) fails until it is
# reasoned and added here; an attribute that is itself a module (M.os, M.shutil, ...) fails whatever this says.
ATTRIBUTES = {
    "admin_ops": {"open_owner_connection"},
    "admission_anchor": {"prepare", "rotate"},
    "apply": {"_unit_files"},
    "backup_crypt": {"WRONG_MESSAGE", "WrongPasswordOrDamaged", "encrypt_stream"},
    # backup_io: the wrapper; each is a descriptor-anchored call, a stream helper or a re-exported class or constant
    "bio": {"hold",     # locks the upload copy in use (backup_io.hold)
            "BadZip", "BytesIO", "DAMAGED", "DIRTYPE", "Element", "REGTYPE", "RESTORE_ERRORS", "SqliteError",
            "StatResult", "SubElement", "TarError", "TarInfo", "ZIP_DEFLATED", "ZIP_STORED", "ZipInfo", "ask_hidden", "chmod_folder", "make_native_folder", "remove_made_folder",
            # a zip restore keeps this Hub's audit spools (read and written back by descriptor) and says when it
            # could not keep an active break-glass
            "read_dir_files", "carry_dir_files", "break_glass_dropped", "audit_restore_guard", "_RestoreSlot",
            # the restore's own apply is let through the hold that guard sets
            "lend_restore_hold",
            # Fixed Hub locks, archive member mapping, restored epoch rotation, and isolated dump sidecar check.
            "inventory_snapshot", "telemetry_snapshot", "inventory_epoch_member", "rotate_restored_inventory",
            "enterprise_archive_status", "disarm_restored_webhooks", "disarm_webhook_copy",
            "production_artifact_snapshot", "verify_isolated_production_blobs",
            "close", "copy_in", "copy_stream", "create_excl", "decrypt_file", "dup_rewound", "encrypt_file",
            "enterprise_dump", "enterprise_dump_holds_inventory", "enterprise_dump_manifest_bytes", "enterprise_dump_manifest_element", "enterprise_seal_dump", "free_bytes",
            "enterprise_restore", "enterprise_restore_next_step", "enterprise_restore_unfinished", "env", "exists", "extract_member", "fchmod", "fchown", "fdopen", "fds_on",
            "folder_owner_mode", "fstat", "id_name", "indent", "is_dir", "is_encrypted", "is_file", "is_root",
            "list_dir_files", "list_regular", "listdir_fd", "lstat", "make_dirs", "member", "names", "open_read",
            "open_read_at", "open_scratch_read", "open_tar", "open_trunc", "open_zip", "parse_statexml", "parse_xml",
            "perms_lookup", "pin_copy", "plain_chmod_chown", "plain_open_file", "plain_put_spoolman_db", "plain_walk",
            "put_spoolman_db", "read_bytes", "read_named_file", "read_nofollow", "refusal_naming_backup", "remove_legacy_enterprise_sessions",
            "replace", "replace_folder", "restore_dir_files", "rmtree", "run", "same_folder", "scratch_dir", "owned_scratch_dir", "remove_dead_scratch", "note_reserved", "remove_dead_dumps",
            "sha256_file", "spooled", "sqlite_ro", "sqlite_scratch", "sync_file", "WrittenFile", "file_replaced_text", "sync_handle", "take_note", "tar_writer", "temp_file",
            "tostring", "unit_enabled", "unlink", "unlink_at", "write_all", "write_atomic", "write_file",
            "xattrs_fd", "zip_writer",
             "CopyFailed", "copy_for_root",
             # a restore when it is really needed: the mount table, the nightly file's first bytes and the copy of
             # damaged present data, each reading and writing by descriptor or a fixed system file
             "as_is_place", "copy_as_is", "finish_as_is", "mounted_folders", "starts_gzip",
             "refuse_linked_data"},
    # SPLIT_MARKER is a file name, used by backup/policy.py to sort the marker file; it opens nothing
    "config": {"FROM_FOLDER", "GET_COMMAND", "PRINT_ADMISSION_ANCHOR", "PRINT_MANAGEMENT_MARKER", "SPLIT_MARKER", "START_COPY", "load",
               "load_bootstrap", "paths",
               # the settings' save lock, held over the swap of their folder; it opens the lock file and nothing else
               "editing"},
    "conninfo": {"database_xml_path"},
    # the store guard reads the mode record and checks for a seal; it opens no store and writes nothing
    "datastore_mode": {"guard_store", "DatastoreRefused", "REASONS",
                       # D517: these read the mode record (and, for database_authoritative, the settings files)
                       # or look for a seal; they open no store and write nothing. So does in_database below.
                       "ENTERPRISE_PG", "database_authoritative", "is_sealed", "read_mode", "windows",
                       "SEAL_SUFFIX",       # a string: tells a seal from the files a sealed folder holds
                       # reads the mode record, looks for database.xml and reads the settings; writes nothing
                       "enterprise_auth_forced"},
    # reads the mode record and the move's run file for the words of a refusal; opens no store and writes nothing
    "datastore_status": {"refusal_fields"},
    "demo": {"NOT_IN_DEMO", "is_on"},
    "event_sink": {"current_actor", "emit_stored"},
    "events": {"EventError", "carry", "last_id"},
    "grp": {"getgrnam"},
    "hashlib": {"sha256"},
    "hmac": {"compare_digest"},
    "json": {"loads"},
    "logging": {"getLogger"},
    "modules": {"MODULES", "enabled", "_not_a_remote_url"},
    "moved_store": {"in_database"},     # answers where a class of records lives; opens no file
    "nofollow": {"lstat_at", "open_node", "skipped"},
    "output": {"CANCELLED"},
    "pwd": {"getpwnam"},
    "re": {"compile", "escape", "fullmatch", "sub"},
    "release": {"ReleaseError", "parse_version", "unpublished"},
    "safe_fs": {"Refused", "open_dir", "open_dir_at", "open_dir_of", "open_node", "owners", "reopen_dir",
                "supported",
                "LockWaitExpired"},     # an exception class: a save lock held too long rolls the swap back
    "secrets": {"token_hex"},
    "sessions": {"clear_seals", "revoke_all_sessions"},
    "siem": {"audit_state", "notice_restore"},
    "socket": {"gethostname"},
    "stat": {"S_IMODE", "S_ISDIR", "S_ISREG"},
    "status": {"as_found"},    # sets one environment variable for the status it runs; no file
    "sys": {"argv", "exit", "stderr"},
    "time": {"localtime", "strftime", "time"},
}
DUNDERS_OK = {"__init__", "__name__"}
POSIX_ONLY_MODULES = {"grp", "pwd"}         # backup.py imports these inside the functions only POSIX reaches


def _real(alias: str):
    """The module `alias` names in backup.py (a module-level import, or one made inside a function there), None for
    a name backup.py does not import (an attack's own alias). Nothing is imported by name, so no ImportError is
    caught here (the no-skip hook fails a test that catches one, E19)."""
    import json
    import socket

    from spoolwarden.backup import __main__ as b_main, archive, policy, restore_flow, retention, verifier as verify_mod
    from spoolwarden.enterprise import sessions, siem
    from spoolwarden.enterprise.store import admin_ops, conninfo
    from spoolwarden.plugins.print_management import admission_anchor
    from spoolwarden import status
    inner = {"admin_ops": admin_ops, "admission_anchor": admission_anchor, "apply": apply, "conninfo": conninfo,
             "json": json, "sessions": sessions, "siem": siem, "socket": socket, "status": status}
    if not WINDOWS:
        import grp
        import pwd
        inner |= {"grp": grp, "pwd": pwd}
    merged = {}
    for m in (backup, archive, policy, restore_flow, retention, verify_mod, b_main):
        merged.update(vars(m))
    mod = {**merged, **inner}.get(alias)
    return mod if isinstance(mod, types.ModuleType) else None


def _fs_methods() -> set[str]:
    import pathlib
    path_only = {n for n in set(dir(pathlib.Path)) - set(dir(pathlib.PurePath)) if not n.startswith("_")}
    return path_only | {"extract", "extractall", "add", "write", "writelines", "parse", "iterparse", "makefile",
                        "chown", "link", "truncate", "unpack_archive", "copytree", "rmtree", "mkdtemp", "mkstemp"}


def _bound_names(tree: ast.AST) -> list[str]:
    """Each name `tree` binds, once for each binding: assignments, definitions, parameters, captures and imports."""
    names: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            names.append(n.id)
        elif isinstance(n, ast.arg):
            names.append(n.arg)
        elif isinstance(n, ast.alias):
            names.append(n.asname or n.name.split(".")[0])
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs,
                            ast.MatchStar)) and n.name:
            names.append(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            names.append(n.rest)
    return names


def _violations(source: str) -> list[str]:
    import inspect
    tree = ast.parse(source)
    fs = _fs_methods()
    bad: list[str] = []
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases |= {a.asname or a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level:
            if node.level == 1 and node.module == "policy":
                aliases |= {a.asname or a.name for a in node.names
                            if a.name not in ("NAME", "DAILY", "HOST_FILES_GLOB", "JOB_UPLOAD")}
            else:
                aliases |= {a.asname or a.name for a in node.names}
    bound = _bound_names(tree)      # every name the file gives a meaning, once for each time
    own_logging = bound.count("logging") != sum(a.name == "logging" and not a.asname       # not the logging module
                                                for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names)
    loggers = set() if own_logging else {t.id for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)  # module loggers
               and ast.unparse(n.value.func) == "logging.getLogger"
               for t in n.targets if isinstance(t, ast.Name) and bound.count(t.id) == 1}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
            m = node.value.id
            if node.attr not in ATTRIBUTES.get(m, set()):
                bad.append(f"{getattr(node, 'lineno', 0)}: {m}.{node.attr} is not on the attribute list")
            mod = _real(m)
            if mod is not None and inspect.ismodule(getattr(mod, node.attr, None)):
                bad.append(f"{getattr(node, 'lineno', 0)}: {m}.{node.attr} is a module")
        if isinstance(node, ast.Attribute) and node.attr.startswith("__") and node.attr not in DUNDERS_OK:
            bad.append(f"{getattr(node, 'lineno', 0)}: .{node.attr}")
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name not in PURE_IMPORTS or a.asname:
                    bad.append(f"{line}: import {a.name}" + (f" as {a.asname}" if a.asname else ""))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 0:
                if mod == "contextlib":
                    allowed = {"closing", "ExitStack"}  # close streams already handed out by backup_io
                else:
                    allowed = PATHLIB_NAMES if mod == "pathlib" else ({"*"} if mod in PURE_IMPORTS else set())
                for a in node.names:
                    if not ("*" in allowed and a.name != "*") and a.name not in allowed:
                        bad.append(f"{line}: from {mod} import {a.name}")
            elif node.level == 1 and mod in BACKUP_MODULES:
                for a in node.names:
                    if a.asname:
                        bad.append(f"{line}: from .{mod} import {a.name} as {a.asname}")
            else:
                for a in node.names:
                    name = a.asname or a.name
                    if node.level == 2 and (mod, a.name, name) in {
                        ("inventory_database", "verify_snapshot", "verify_snapshot"),  # checks an open connection
                        ("inventory_database", "SIDECARS", "SIDECARS"),      # the names SQLite adds beside a database
                        ("inventory_backends", "NATIVE_UNIT", "NATIVE_UNIT"),          # fixed unit name
                        ("rule_journal", "FILE", "RULE_JOURNAL"),                      # fixed state file name
                        ("hub_ready", "COMMAND", "HUB_READY"),                         # an argv the restore's runner runs
                        ("inventory_migration", "convert_archive", "convert_archive"),  # all file work is in that module
                        ("inventory_migration", "parse_report", "parse_report"),  # reads bytes already read
                        ("inventory_migration", "finish_archive_import", "finish_archive_import"),  # settings only
                        ("plugins.print_management", "admission_anchor", "admission_anchor"),  # rotates admission epoch
                        ("enterprise.store", "StoreError", "StoreError"),              # catches store errors on recovery
                        ("enterprise.store", "admin_ops", "admin_ops"),                # opens owner conn for recovery
                    }:
                        continue
                    if a.name not in PROJECT_IMPORTS or (a.asname and not (a.name == "backup_io" and name == "bio")):
                        bad.append(f"{line}: from {'.' * node.level}{mod} import {a.name} as {name}")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            bad.append(f"{line}: name {node.id}")
        elif isinstance(node, ast.Attribute):
            root = node.value
            while isinstance(root, ast.Attribute):
                root = root.value
            base = root.id if isinstance(root, ast.Name) else ""
            if base in RESTRICTED and isinstance(node.value, ast.Name) and node.attr not in RESTRICTED[base]:
                bad.append(f"{line}: {base}.{node.attr}")
            logs = node.attr == "info" and isinstance(node.value, ast.Name) and base in loggers  # not 3.14's Path.info
            if node.attr in fs and base not in WRAPPERS and not logs:
                bad.append(f"{line}: .{node.attr} on {ast.unparse(node.value)}")
            if node.attr in ("__dict__", "__builtins__", "__globals__", "__import__"):
                bad.append(f"{line}: .{node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in (
                "os", "shutil", "subprocess", "importlib", "builtins"):
            bad.append(f"{line}: the string {node.value!r}")
    return bad


BACKUP_DIR = ROOT / "server" / "spoolwarden" / "backup"
BACKUP_SRC = BACKUP_DIR / "archive.py"


@pytest.mark.parametrize("other", [
    "",
    "log = Path('x')",
    "def f(log):\n    pass",
    "f = lambda log: 1",
    "match 1:\n    case log:\n        pass",
    "match {}:\n    case {**log}:\n        pass",
    "from pathlib import Path as log",
    "class logging:\n    pass",
    "def f(logging):\n    pass",
], ids=["a logger", "assigned", "parameter", "lambda", "capture", "rest", "alias", "own logging", "logging shadowed"])
def test_p1_a_loggers_info_is_allowed_only_on_a_name_with_no_other_meaning(monkeypatch, other):
    methods = _fs_methods() | {"info"}      # Path.info is new in 3.14: judged the same way on every interpreter
    monkeypatch.setitem(globals(), "_fs_methods", lambda: methods)
    source = f"import logging\nlog = logging.getLogger('x')\n{other}\nlog.info('a')\n"
    reported = [line for line in _violations(source) if ".info on" in line]
    assert bool(reported) == bool(other), reported


def test_p1_backup_py_reaches_files_only_through_its_wrappers():
    bad = []
    for p in sorted(BACKUP_DIR.glob("*.py")):
        rel = p.relative_to(BACKUP_DIR).as_posix()
        bad.extend(f"{rel}:{msg}" for msg in _violations(p.read_text(encoding="utf-8")))
    assert not bad, "backup reaches the file system around backup_io / safe_fs:\n" + "\n".join(bad)


# The refuter's calls (both review rounds) and more: each one, put in backup.py, must fail the test above.
ATTACKS = [
    # round 1
    "zf.extractall(p)", "zf.extract(n, p)", "zf.write(p)", "tf.add(p)", "tf.extractall(p)", "shutil.chown(p, u)",
    "shutil.copymode(a, b)", "shutil.unpack_archive(a, b)", "os.getxattr(p, 'x')", "os.setxattr(p, 'x', b'')",
    "os.open(p, 0, dir_fd=None)", "os.renames(a, b)", "os.path.getmtime(p)", "os.mkfifo(p)", "os.removedirs(p)",
    # round 2
    "z.extractall(p)", "src_zip.extractall(p)", "arc.extract(n, p)", "t.add(p)", "from os import chmod\n    chmod(p, 0)",
    "import shutil as sh\n    sh.rmtree(p)", "import os as _os\n    _os.getxattr(p, n)", "ET.parse(p)", "SafeET.parse(p)",
    "tree.write(p)", "import filecmp\n    filecmp.cmp(p, q)", "subprocess.run([CHMOD, p])", "getattr(os, NAME)(p, 0)",
    # more
    "open(p, 'w')", "__import__('os').chmod(p, 0)", "importlib.import_module('shutil').rmtree(p)",
    "Path(p).chmod(0o600)", "p.touch()", "p.write_bytes(b'')", "p.hardlink_to(q)", "self.tf.extract(m, p)",
    "from tempfile import mkdtemp\n    mkdtemp(dir=p)", "from . import policy\n    policy._write_atomic(p, b'', 0o644)",
    "backup_crypt.encrypt_file(a, b, pw)", "x = p.resolve().read_text()",
    # round 3 (f-backup-R03): re-exports through a wrapper or another project module, file-taking functions of
    # project modules, runtime lookups, and pure modules that can make a file
    "bio.os.chmod(p, 0)", "bio.os.getxattr(p, n)", "bio.shutil.rmtree(p)", "bio.subprocess.run(a)",
    "bio.sqlite3.connect(p)", "bio.ZipFile(p, MODE_W)", "bio.backup_crypt.encrypt_file(a, b, pw)",
    "bio.tarfile.open(p, MODE_W)", "safe_fs.os.remove(p)", "nofollow.os.unlink(p)",
    "config.os.remove(p)", "config.os.getxattr(p, n)", "output.shutil.copyfile(a, b)", "events.os.utime(p)",
    "events._open(p, 0)", "events._read_bytes(p)", "release.keep(n, a, b)", "release.check_hash(p, q)",
    "config.grant_web_read(p)",
    "sys.modules[OS_NAME].remove(p)", "sys.modules[n].system(a)",
    "[m for m in sys.modules.values() if hasattr(m, RM)][0].remove(p)", "print.__self__.exec(a)",
    "logging.FileHandler(p, MODE_W)", "socket.socket(socket.AF_UNIX).bind(p)",
]


@pytest.mark.parametrize("snippet", ATTACKS)
def test_p1_each_known_way_around_the_wrappers_fails_the_test(snippet):
    tail = f"\n\ndef _attack(p, q, n, a, b, u, pw):\n    {snippet}\n"
    assert any(_violations(p.read_text(encoding="utf-8") + tail) for p in sorted(BACKUP_DIR.glob("*.py"))), snippet


def test_p1_the_attack_list_is_the_size_the_lead_asked_for():
    assert len(ATTACKS) >= 65


def test_p1_no_attribute_on_the_list_is_a_module():
    import inspect
    for alias, attrs in ATTRIBUTES.items():
        if WINDOWS and alias in POSIX_ONLY_MODULES:
            continue
        mod = _real(alias)
        assert mod is not None, alias
        for a in attrs:
            assert hasattr(mod, a), f"{alias}.{a} no longer exists: drop it from ATTRIBUTES"
            assert not inspect.ismodule(getattr(mod, a)), f"{alias}.{a}"


# ---------------------------------------------------------------- P1 at run time: an audit hook (DECISIONS E17)
#
# While the real backup, nightly, verify, restore (command line and the page's job) and upload paths run, every file
# event Python raises (open, os.*, shutil.*, sqlite3.connect, subprocess) is matched to the innermost frame of the kit
# that made it. A file event made by backup.py itself fails, whatever its path. One made by backup_io fails when it
# names, by an absolute path, something below a folder a service user owns (the state, web and Spoolman folders),
# unless backup_io marked it (a descriptor-pinned SQLite open, a file the administrator named). safe_fs, nofollow and
# the other modules are other areas' (group a) and reviewed there.

import sys as _sys  # noqa: E402

_AUDIT = {"on": False, "bad": [], "seen": 0, "roots": ()}
_FILE_EVENTS = {"open", "os.remove", "os.rename", "os.chmod", "os.chown", "os.mkdir", "os.rmdir", "os.listdir",
                "os.scandir", "os.link", "os.symlink", "os.truncate", "os.utime", "os.chflags", "os.setxattr",
                "os.removexattr", "os.getxattr", "os.listxattr", "os.fwalk", "os.walk", "shutil.rmtree",
                "shutil.copyfile", "shutil.copymode", "shutil.copystat", "shutil.move", "shutil.chown",
                "shutil.copytree", "shutil.unpack_archive", "sqlite3.connect", "tempfile.mkstemp",
                "tempfile.mkdtemp", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.startfile"}
_PKG = str(ROOT / "server" / "spoolwarden")


def _owner_file() -> str:
    f = _sys._getframe(2)
    while f is not None:
        fn = f.f_code.co_filename
        if fn.startswith(_PKG):
            return os.path.relpath(fn, _PKG)
        f = f.f_back
    return ""


def _path_args(args) -> list[str]:
    out = []
    for a in args:
        if isinstance(a, os.PathLike):
            a = os.fspath(a)
        if isinstance(a, bytes):
            a = a.decode("utf-8", "replace")
        if isinstance(a, str):
            if a.startswith("file:"):
                a = a[5:].split("?", 1)[0]
            out.append(a)
    return out


def _hook(event, args):
    if not _AUDIT["on"] or event not in _FILE_EVENTS:
        return
    owner = _owner_file()
    if owner.startswith("backup" + os.sep) or owner == "backup.py":
        _AUDIT["bad"].append(f"{owner} itself: {event} {args!r:.120}")
    elif owner == "backup_io.py":
        _AUDIT["seen"] += 1
        from spoolwarden import backup_io
        if backup_io._MARKED[0]:
            return
        for p in _path_args(args):
            if os.path.isabs(p) and any(os.path.abspath(p).startswith(r + os.sep) for r in _AUDIT["roots"]):
                _AUDIT["bad"].append(f"backup_io by name below a service folder: {event} {p}")


_HOOKED = []


@pytest.fixture
def audited(kit):
    if not _HOOKED:
        _sys.addaudithook(_hook)
        _HOOKED.append(True)
    p = config.paths()
    _AUDIT.update(on=True, bad=[], seen=0,
                  roots=tuple(os.path.abspath(r) for r in (p.state, p.web, backup.spoolman_db().parent)))
    try:
        yield _AUDIT
    finally:
        _AUDIT["on"] = False


@posix_files
def test_p1_at_run_time_backup_nightly_verify_restore_and_upload_touch_files_only_through_the_wrappers(
        kit, audited, tmp_path, monkeypatch):
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "_emit_event", lambda *a, **k: None)
    (kit / "state" / "sub").mkdir()
    (kit / "state" / "sub" / "f.json").write_text("{}\n")
    z = backup.create()                                         # backup
    backup.verify(_plain(z))                                    # verify
    out = backup.backups_dir() / "2026-01-01.tar.gz"
    out.write_bytes(b"")
    backup.nightly_tar(out, tmp_path)                           # nightly
    assert backup.listing() and backup.open_for_download(out.name)[0] >= 0      # listing, a nightly as a zip
    assert backup.restore(z, yes=True, run=lambda cmd: 0) == 0  # restore from the command line
    up = backup.uploaded()                                      # the page's upload, pinned, confirmed, restored
    up.parent.mkdir(parents=True, exist_ok=True)
    up.write_bytes(z.read_bytes())
    _m, sha = backup.pin_upload()
    backup.confirm_pending(sha)
    job = backup.take_upload()
    assert backup.restore(job, yes=True, run=lambda cmd: 0) == 0
    assert audited["seen"] > 50, "the hook saw almost nothing: is it installed?"
    assert not audited["bad"], "\n".join(audited["bad"][:40])


def test_p1_the_audit_hook_catches_a_name_based_call(kit, audited):
    from spoolwarden import backup_io
    (kit / "state" / "x").write_text("x")
    code = compile("def by_name(p):\n    return open(p).read()\n", backup_io.__file__, "exec")
    ns: dict = {}
    exec(code, ns)                                              # a function that claims to be backup_io's
    ns["by_name"](str(kit / "state" / "x"))
    assert any("below a service folder" in b for b in audited["bad"]), audited["bad"]
    audited["bad"].clear()


# ---------------------------------------------------------------- the wrapper itself (backup_io), tested directly

@pytest.fixture
def bio():
    from spoolwarden import backup_io
    return backup_io


@posix_files
def test_bio_reads_and_opens_refuse_a_link_and_a_hard_link(kit, tmp_path, bio):
    secret = tmp_path / "root-only"
    secret.write_bytes(b"root:HASH\n")
    st = kit / "state"
    (st / "linked").symlink_to(secret)
    os.link(secret, st / "hard")
    for name in ("linked", "hard"):
        with pytest.raises(OSError):
            bio.read_bytes(st / name)
        with pytest.raises(OSError):
            bio.open_read(st / name)
        with pytest.raises(OSError):
            bio.open_zip(st / name)
        with pytest.raises(OSError):
            with bio.open_tar(st / name):
                pass
        assert bio.take_note(st, name, 100) is None and secret.exists()
    assert bio.read_bytes(st / "devices.json").startswith(b"[")


@posix_files
def test_bio_never_follows_a_folder_swapped_for_a_link_below_the_state_folder(kit, tmp_path, bio):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "f").write_bytes(b"root\n")
    (kit / "state" / "sub").symlink_to(victim, target_is_directory=True)
    with pytest.raises(OSError):
        bio.read_bytes(kit / "state" / "sub" / "f")
    with pytest.raises(OSError):
        bio.write_file(kit / "state" / "sub" / "g", b"x")
    with pytest.raises(OSError):
        bio.create_excl(kit / "state" / "sub" / "h")
    with pytest.raises(OSError):
        bio.unlink(kit / "state" / "sub" / "f")
    assert sorted(p.name for p in victim.iterdir()) == ["f"]


@posix_files
def test_bio_writes_create_and_rename_within_one_folder(kit, tmp_path, bio):
    d = tmp_path / "folder"
    bio.make_dirs(d, 0o700)
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    bio.write_file(d / "a", b"one", 0o600)
    assert (d / "a").read_bytes() == b"one" and stat.S_IMODE(os.stat(d / "a").st_mode) == 0o600
    with pytest.raises(FileExistsError):
        bio.create_excl(d / "a")
    (d / "target").write_bytes(b"keep")
    (d / "ln").symlink_to(d / "target")
    assert bio.unlink(d / "ln") and (d / "target").read_bytes() == b"keep"
    with pytest.raises(OSError):
        bio.replace(d / "a", tmp_path / "elsewhere")
    bio.replace(d / "a", d / "b")
    assert (d / "b").read_bytes() == b"one" and not bio.exists(d / "a")
    os.link(d / "target", d / "hard")
    with pytest.raises(OSError):
        bio.replace(d / "b", d / "hard")            # never over a hard-linked file
    assert [n for n, _st in bio.list_regular(d)] and "ln" not in [n for n, _st in bio.list_regular(d)]


def test_bio_pin_copy_and_take_note(kit, tmp_path, bio):
    src = tmp_path / "up"
    src.write_bytes(b"zipbytes")
    fd = os.open(src, os.O_RDONLY)
    try:
        sha = bio.pin_copy(fd, tmp_path / "pinned")
    finally:
        os.close(fd)
    assert sha == hashlib.sha256(b"zipbytes").hexdigest() and (tmp_path / "pinned").read_bytes() == b"zipbytes"
    (tmp_path / "note").write_bytes(b"pw")
    assert bio.take_note(tmp_path, "note", 10) == b"pw" and not (tmp_path / "note").exists()


# ---------------------------------------------------------------- round 2 (review findings A1, A3, A4)


def test_r01_a1_no_backup_holds_a_key_or_key_mode_file_and_a_restore_keeps_this_hosts_switch(kit, creds, monkeypatch,
                                                                                            tmp_path):
    secrets_store.encrypt_secret("probe", "x")
    secrets_store.set_key_mode_setting("file")
    etc = kit / "etc" / "enterprise"
    for name in ("master.key.123.abcd.tmp", "key_mode.9.ff.tmp", "master.lock", "key_mode.lock"):
        (etc / name).write_bytes(b"x\n")
    z = backup.create()
    names = _unzip_names(z)
    assert not [n for n in names if n.startswith("files/etc/filament-kit/enterprise/") and
                ("master" in n or "key_mode" in n)], names
    out = tmp_path / "n.tar.gz"
    out.write_bytes(b"")
    backup.nightly_tar(out, tmp_path)
    with tarfile.open(out) as tf:
        assert not [n for n in tf.getnames() if "master.key" in n or "key_mode" in n or "master.lock" in n]
    # this host moves to credential mode; then a zip that holds key_mode=file (an older or a crafted one) is restored
    secrets_store.set_key_mode_setting("auto")
    apply_executor._enterprise_key_mode(_ex(kit, monkeypatch))
    assert os.path.exists(secrets_store.credential_path())
    crafted = _craft(backup.create(), {"enterprise/key_mode": b"file\n"})
    assert "etc/filament-kit/enterprise/key_mode" in backup.verify(crafted).left_out

    def run(cmd):
        if cmd[1:3] == ["modules", "apply"]:            # the apply the restore runs: the key where the switch says
            apply_executor._enterprise_key_mode(_ex(kit, monkeypatch))
        return 0
    assert backup.restore(crafted, yes=True, run=run) == 0
    assert secrets_store.key_mode_setting() == "auto"
    assert os.path.exists(secrets_store.credential_path()), "the restore turned the credential back into a key file"
    assert not secrets_store._master_key_path().exists()


def test_r01_a3_a_command_line_restore_never_reads_or_removes_a_file_beside_the_zip(kit, tmp_path):
    backup.write_password("a-long-backup-password")
    z = backup.create()
    backup.remove_password()
    folder = tmp_path / "anyones"
    folder.mkdir()
    named = folder / z.name
    named.write_bytes(z.read_bytes())
    planted = folder / (z.name + ".password")
    planted.write_text("a-long-backup-password", encoding="utf-8")
    assert backup.restore(named, yes=True, run=lambda cmd: 0) == 1, "a password planted beside the zip opened it"
    assert planted.exists(), "root removed a file it did not make"


def test_r01_a3_the_jobs_own_password_note_still_opens_the_pinned_upload(kit):
    backup.write_password("a-long-backup-password")
    z = backup.create()
    backup.remove_password()
    job = backup.backups_dir() / ".restore-1700000000.zip"
    job.write_bytes(z.read_bytes())
    note = job.with_name(job.name + ".password")
    note.write_text("a-long-backup-password", encoding="utf-8")
    assert backup.restore(job, yes=True, run=lambda cmd: 0) == 0
    assert not note.exists()


@pytest.mark.parametrize("sub", ["key-mode", "key-import"])
def test_r01_a4_a_key_change_is_audited_even_when_the_restart_fails(kit, monkeypatch, tmp_path, sub):
    secrets_store.encrypt_secret("probe", "x")
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    audits = []
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda kind, data: audits.append((kind, dict(data))))
    monkeypatch.setattr(secret_input, "ask", lambda prompt: "correct horse battery")

    def fail(**kw):
        raise apply.ApplyError("systemctl try-restart failed")
    monkeypatch.setattr(apply, "refresh_enterprise_key_mode", fail)
    if sub == "key-mode":
        argv = ["enterprise", "key-mode", "file"]
        want = ("master_key_mode", "file")
    else:
        f = tmp_path / "k.key"
        f.write_bytes(secrets_store.export_wrapped("correct horse battery"))
        argv = ["enterprise", "key-import", str(f), "--yes"]
        want = ("master_key", "imported")
    assert cli._main(argv) == 1
    assert [(d["setting"], d["state"]) for _k, d in audits] == [want]
    assert "failed" in audits[0][1].get("changes", "")


# ---------------------------------------------------------------- the root helper's MFA key and seed store (group b)


def test_root_mfa_files_are_in_no_backup_and_a_restore_keeps_this_hubs(kit, tmp_path):
    folder = kit / "etc" / "root-mfa"
    folder.mkdir(mode=0o700)
    for name, data in (("mfa.key", b"HUB-KEY\n"), ("store.xml", b"<root-mfa/>\n"), ("store.lock", b""),
                       ("store.xml.123.ab.tmp", b"x")):
        (folder / name).write_bytes(data)
    names = _unzip_names(backup.create())
    assert not [n for n in names if "root-mfa" in n], names
    out = tmp_path / "n.tar.gz"
    out.write_bytes(b"")
    backup.nightly_tar(out, tmp_path)
    with tarfile.open(out) as tf:
        assert not [n for n in tf.getnames() if "root-mfa" in n]
    crafted = _craft(backup.create(), {"root-mfa/mfa.key": b"CRAFTED\n", "root-mfa/store.xml": b"<crafted/>\n"})
    assert {"etc/filament-kit/root-mfa/mfa.key", "etc/filament-kit/root-mfa/store.xml"} <= set(
        backup.verify(crafted).left_out)
    assert backup.restore(crafted, yes=True, run=lambda cmd: 0) == 0
    assert (folder / "mfa.key").read_bytes() == b"HUB-KEY\n", "the restore brought a crafted root MFA key"
    assert (folder / "store.xml").read_bytes() == b"<root-mfa/>\n"
    assert WINDOWS or stat.S_IMODE(os.stat(folder / "mfa.key").st_mode) == 0o600
    assert WINDOWS or stat.S_IMODE(os.stat(folder).st_mode) == 0o700
