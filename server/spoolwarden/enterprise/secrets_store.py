"""AES-256-GCM envelope encryption for enterprise secrets (`etc/enterprise/master.key`) and PostgreSQL config secrets."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..envnames import env_for_old
from .. import config, pairing, perms as perm_table, safe_fs

log = logging.getLogger("spoolwarden.enterprise.secrets_store")

ENC_PREFIX = "enc:v1:"
ASIDE = f"{ENC_PREFIX}="        # how a value set aside by `key-start-anew` begins; no sealed value starts with "="
_NONCE_LEN = 12
_KEY_LEN = 32

# Config secret names stored in PostgreSQL `policy.config_secret` (rev 5 §3.1).
CONFIG_SECRET_NAMES = frozenset(
    {
        "ldap_bind_pw",
        "saml_sp_key",
        "saml_sp_cert",
        "ca_bundle",
        "siem_webhook_secret",
        "oidc_client_secret",
    }
)

# I13 (F-052): where systemd loads encrypted credentials (systemd 250 and later, with systemd-creds), the master key
# is an encrypted systemd credential that every unit reading or writing secrets loads (apply writes their drop-ins,
# the root command line decrypts it with systemd-creds), and no key file is kept; elsewhere the key file stays. The
# switch (`sudo spoolwarden enterprise key-mode auto|credential|file`, root only) chooses; KEY_MODE_DEFAULT is the one
# place of the default.
KEY_MODES = ("auto", "credential", "file")
KEY_MODE_DEFAULT = "auto"
CREDENTIAL_NAME = "enterprise_master_key"
CREDENTIAL_MIN_SYSTEMD = 250
MODE_ENV = "SPOOLWARDEN_KEY_MODE"      # "credential" in every unit the drop-in gives the credential to
_KEPT = ".unusable"      # ending of a key file that could not be used and was moved aside

_KEY_LOCK = threading.RLock()

# what a missing key that was made before means for the owner; part of each refusal to make another (D778)
_KEY_BACK = (
    "Put it back with: sudo spoolwarden enterprise key-import FILE (the file `enterprise key-export` wrote). "
    "Without that key, what was sealed with it cannot be opened: the sign-in and integration secrets, the certificate "
    "authority account, printer access codes and other stored tokens, and unused pairing codes. If that key is lost "
    "for good: sudo spoolwarden enterprise key-start-anew (each of those then has to be entered again)"
)


# D456.2: the web unit never gets the master key. The sealed stores it reads are sealed with a key derived from the
# master key, and only that key is delivered to it, as a systemd credential in both key modes.
WEB_SEALED_STORES = ("O17", "S08", "S09")  # stores of ops.sealed_secret the web role reads
WEB_CREDENTIAL_NAME = "enterprise_web_key"               # the credential the web unit loads
_WEB_KEY_INFO = b"spoolwarden web secrets v1"            # what the derived key is for


class SecretsError(ValueError):
    """Raised when master key loading, encryption, decryption, or rotation fails."""


class KeyLost(SecretsError):
    """The master key is not here, and it was made before or that cannot be told: no other is made in its place."""


def set_aside(stored: str) -> bool:
    """True for a value `key-start-anew` set aside: it reads as not stored, and is kept for the old key."""
    return isinstance(stored, str) and stored.startswith(ASIDE)


def put_aside(stored: str) -> str:
    return ASIDE + stored[len(ENC_PREFIX):]


def taken_back(stored: str) -> str:
    """The sealed value as it was before it was set aside (any other value as it is)."""
    return ENC_PREFIX + stored[len(ASIDE):] if set_aside(stored) else stored


def _master_key_path() -> Path:
    return config.paths().etc / "enterprise" / "master.key"


def credential_path() -> Path:
    """The encrypted credential (systemd-creds, bound to this host): root only, outside every backup and restore."""
    return Path(env_for_old("FK_CREDSTORE", "/etc/credstore.encrypted")) / "spoolwarden-enterprise-master-key"


def _key_mode_path() -> Path:
    """The switch: written by root only (the command line), read by root (apply, the command line)."""
    return config.paths().etc / "enterprise" / "key_mode"


def _new_master_key_path() -> Path:
    path = _master_key_path()
    return path.with_name(f"{path.name}.new")


def _read_root_file(path: Path, max_bytes: int = 1024 * 1024) -> bytes:
    try:
        return safe_fs.read_bytes(path, max_bytes=max_bytes)
    except FileNotFoundError:
        return b""


def _write_root_file(path: Path, data: bytes, mode: int) -> None:
    safe_fs.makedirs(path.parent)
    pairing._write_atomic(path, data, mode)
    safe_fs.fsync_dir(path.parent)      # the units load these keys after a restart: the name is on disk too
    if perm_table.supported() and safe_fs.supported():
        key = perm_table.key_of(path)
        if perm_table.lookup(key) is not None:
            try:
                perm_table.fix(path, key)
            except OSError:
                pass


def _check_rotatable() -> None:
    if os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip():
        raise SecretsError("Cannot rotate master key while SPOOLWARDEN_SECRETS_KEY is set")
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir and (Path(cred_dir) / "enterprise_master_key").is_file():
        raise SecretsError("Cannot rotate master key while systemd credential enterprise_master_key is active")
    if credential_configured():         # a rotation writes master.key.new: never a key file in credential mode (I13)
        raise SecretsError(
            "Cannot rotate master key while it is a systemd credential "
            "(sudo spoolwarden enterprise key-mode file, rotate, then key-mode auto)"
        )


def web_key_path() -> Path:
    """The web unit's key in file mode: root only; systemd hands it to the unit."""
    return config.paths().etc / "enterprise" / "web.key"


def web_credential_path() -> Path:
    """The web unit's key in credential mode, beside the master key's credential."""
    return credential_path().with_name("spoolwarden-enterprise-web-key")


def derive_web_key(kek: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=_KEY_LEN, salt=None, info=_WEB_KEY_INFO).derive(kek)


def _is_web_name(key_name: str) -> bool:
    parts = key_name.split(":", 2)
    return len(parts) == 3 and parts[0] == "sealed" and parts[1] in WEB_SEALED_STORES


def _key_for(kek: bytes, key_name: str) -> bytes:
    """The key that seals `key_name` while `kek` is the master key."""
    return derive_web_key(kek) if _is_web_name(key_name) else kek


def _loaded_web_key() -> bytes | None:
    """The web key this process was given (the web unit only)."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    path = Path(cred_dir) / WEB_CREDENTIAL_NAME if cred_dir else None
    return _parse_kek_bytes(path.read_bytes(), str(path)) if path is not None and path.is_file() else None


def refresh_web_key() -> bool:
    """Root: put the web key that belongs to the master key in use where the web unit's drop-in takes it from (the
    encrypted credential in credential mode, else the root-only file) and remove the other. True when it changed."""
    if not _is_root() or os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip():
        return False
    try:
        web = derive_web_key(_load_or_create_kek(create=False))
    except SecretsError:
        if credential_configured() or _read_root_file(_master_key_path()).strip():
            raise
        return False        # no master key yet: nothing is sealed, so there is nothing to deliver
    encoded = base64.b64encode(web) + b"\n"
    changed = False
    if credential_configured():
        target, other = web_credential_path(), web_key_path()
        if _web_credential_text(target) != encoded:
            _write_root_file(target, _systemd_creds(
                ["encrypt", f"--name={WEB_CREDENTIAL_NAME}", "-", "-"], encoded), 0o600)
            changed = True
    else:
        target, other = web_key_path(), web_credential_path()
        if _read_root_file(target) != encoded:
            _write_root_file(target, encoded, 0o600)
            changed = True
    if os.path.lexists(other):      # also when nothing else changed: a crash can leave it, and it would be preferred
        os.unlink(other)
        changed = True
    return changed


def _web_credential_text(path: Path) -> bytes | None:
    """What the web credential holds; None when there is none or it does not decrypt (it is written again)."""
    if not path.is_file():
        return None
    try:
        return _systemd_creds(["decrypt", f"--name={WEB_CREDENTIAL_NAME}", str(path), "-"])
    except SecretsError:
        log.warning("the web unit's credential %s does not decrypt; writing it again", path)
        return None


def _credential_dir_path() -> Path | None:
    """The credential a unit loaded (LoadCredentialEncrypted=), None when this process has none."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        cred_path = Path(cred_dir) / CREDENTIAL_NAME
        if cred_path.is_file():
            return cred_path
    return None


def credential_configured() -> bool:
    """A credential holds the master key on this host: this unit loaded it, its drop-in says it does, or the encrypted
    credential apply made is there (root sees it; the kit's user cannot, but every kit unit has the drop-in). Then no
    process reads or makes a key file (fail closed, I13)."""
    if os.environ.get(MODE_ENV, "").strip() == "credential" or _credential_dir_path() is not None:
        return True
    return os.path.lexists(credential_path())


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _systemd_creds(args: list[str], data: bytes | None = None) -> bytes:
    """Run `systemd-creds <args>` (root), `data` on its input; its output. SecretsError when it fails."""
    exe = shutil.which("systemd-creds")
    if not exe:
        raise SecretsError("systemd-creds is not installed")
    try:
        r = subprocess.run(
            [exe, *args],
            input=data if data is not None else b"",
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SecretsError(f"systemd-creds could not run ({type(exc).__name__})") from exc
    if r.returncode != 0:
        why = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise SecretsError(f"systemd-creds {args[0]} failed ({why[-1][:200] if why else r.returncode})")
    return r.stdout


def credentials_supported() -> bool:
    """This host's systemd loads encrypted credentials: systemd-creds exists and systemd is 250 or later."""
    if os.name == "nt" or not shutil.which("systemd-creds") or not shutil.which("systemctl"):
        return False
    try:
        r = subprocess.run(["systemctl", "--version"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    m = re.match(r"systemd (\d+)", r.stdout or "")
    return bool(m) and int(m.group(1)) >= CREDENTIAL_MIN_SYSTEMD


def key_mode_setting() -> str:
    """The switch as root last set it (KEY_MODE_DEFAULT when it never did, or the file is not one of KEY_MODES)."""
    try:
        text = _read_root_file(_key_mode_path(), max_bytes=64).decode("ascii", "replace").strip().lower()
    except OSError:
        return KEY_MODE_DEFAULT
    return text if text in KEY_MODES else KEY_MODE_DEFAULT


def set_key_mode_setting(mode: str) -> None:
    """Root command line only: the directory is root's, so the kit server cannot write this file."""
    if mode not in KEY_MODES:
        raise SecretsError(f"key mode must be one of {', '.join(KEY_MODES)}")
    _write_root_file(_key_mode_path(), (mode + "\n").encode("ascii"), 0o600)


def effective_key_mode(setting: str | None = None, supported: bool | None = None) -> str:
    """"credential" or "file" for the switch `setting` on this host (credential needs systemd's support)."""
    setting = key_mode_setting() if setting is None else setting
    if setting == "file":
        return "file"
    return "credential" if (credentials_supported() if supported is None else supported) else "file"


def _decrypt_credential() -> bytes:
    if not _is_root():
        raise SecretsError(
            "The enterprise master key is a systemd credential here and this process was not given "
            "it; no key file is read or made in its place"
        )
    return _systemd_creds(["decrypt", f"--name={CREDENTIAL_NAME}", str(credential_path()), "-"])


def _write_credential(kek: bytes) -> None:
    """The key as the encrypted credential (root only, 0600), checked to decrypt to the same key before it is kept."""
    blob = _systemd_creds(["encrypt", f"--name={CREDENTIAL_NAME}", "-", "-"], base64.b64encode(kek) + b"\n")
    _write_root_file(credential_path(), blob, 0o600)
    if _parse_kek_bytes(_decrypt_credential(), str(credential_path())) != kek:
        raise SecretsError("The new systemd credential does not decrypt to the master key")


def _remove_key_files() -> None:
    path = _master_key_path()
    with _KEY_LOCK:
        for p in (path, _new_master_key_path()):
            try:
                p.unlink()
            except FileNotFoundError:
                pass


def key_here() -> bool:
    """Whether this host has a master key: given in the environment or to the unit, the credential, or the key file."""
    return bool(os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip() or _credential_dir_path() is not None
                or os.path.lexists(credential_path()) or _read_root_file(_master_key_path()).strip())


def key_unusable() -> str:
    """Root: why the key that is here cannot be used (a damaged key file; a credential that is empty or does not
    decrypt); "" when it can, when there is none, and for anyone else, who cannot tell."""
    if not _is_root() or not key_here():
        return ""
    try:
        _load_or_create_kek(create=False)
    except SecretsError as exc:
        return str(exc)
    return ""


def _keep(path: Path) -> Path:
    """Move a key file aside under a name of its own, root only: it is never removed."""
    kept, n = path.with_name(f"{path.name}{_KEPT}"), 1
    while os.path.lexists(kept):
        n += 1
        kept = path.with_name(f"{path.name}{_KEPT}.{n}")
    os.replace(path, kept)
    if not os.path.islink(kept):
        os.chmod(kept, 0o600)
    return kept


def keep_unusable_key() -> list[tuple[Path, Path]]:
    """Before the owner's command puts another key in place of one that cannot be used: each such file is moved
    aside; (where it was, where it is now)."""
    moved: list[tuple[Path, Path]] = []
    for path in (credential_path(), _master_key_path()):
        if not os.path.lexists(path):
            continue
        try:
            raw = _decrypt_credential() if path == credential_path() else _read_root_file(path)
            if path == credential_path() or raw.strip():
                _parse_kek_bytes(raw, str(path))
        except SecretsError:
            moved.append((path, _keep(path)))
    return moved


def _credential_hidden() -> bool:
    """Whether this process cannot see if the credential is there: its folder is root's alone."""
    try:
        os.lstat(credential_path())
    except PermissionError:
        return True
    except OSError:
        pass
    return False


def key_state() -> str:
    """For `status` and `key-mode`: "stops" when the Hub will not start again without the key that is missing or
    cannot be used, "missing" when a key was made and is not here, else "" (also when it cannot be told)."""
    from ..apply import systemd_units as units    # lazy: apply imports this module

    given = os.environ.get(MODE_ENV, "").strip() == "credential" or _credential_dir_path() is not None
    try:
        if _is_root():
            if key_unusable():
                return "stops"
            if key_here() or not (_settings_trace(Path("/")) or _sealed_in_database()):
                return ""
            dropins = (Path(units.ENTERPRISE_KEY_DROPIN.format(unit=u)) for u in units.ENTERPRISE_KEY_UNITS)
            return "stops" if given or any(os.path.lexists(d) for d in dropins) else "missing"
        if _loaded_web_key() is not None:       # the web unit: it never has the master key
            return ""
        try:
            _load_or_create_kek(create=False)
        except SecretsError:
            if given:
                return "stops"
            if os.path.lexists(credential_path()):
                return ""
            if _read_root_file(_master_key_path()).strip():
                return "stops"
            if _credential_hidden():        # it cannot be looked at, which is not "missing"
                return ""
            return "missing" if _settings_trace(Path("/")) else ""
    except Exception as exc:  # noqa: BLE001 - a status view: what cannot be read is not reported as lost
        log.debug("the master key's state could not be told (%s)", type(exc).__name__)
    return ""


def key_opens_here() -> Callable[[str, str], bool] | None:
    """Whether a stored value (name, value) opens with the key in use here or with the one an unfinished rotation
    left; None when there is no key to try, or that rotation's key cannot be read."""
    try:
        kek, other = _load_or_create_kek(create=False), _unfinished_key()
    except (SecretsError, OSError):
        return None
    return lambda name, stored: opens_value(kek, name, stored) or (other is not None
                                                                   and opens_value(other, name, stored))


def _settings_trace(root: Path) -> str:
    """What on this host's disk is only there once a master key has been made; "" when nothing is."""
    from ..apply import systemd_units as units    # lazy: apply imports this module

    for path, what in ((_master_key_path(), "its key file is there but empty"),
                       (_new_master_key_path(), "a key rotation is unfinished"),
                       (web_key_path(), "the web unit's key made from it is there"),
                       (web_credential_path(), "the web unit's key made from it is there")):
        if os.path.lexists(path):
            return f"{what}: {path}"
    for path in (credential_path(), _master_key_path()):
        if any(path.parent.glob(f"{path.name}{_KEPT}*")):
            return f"a key that could not be used was moved aside beside {path}"
    for unit in (*units.ENTERPRISE_KEY_UNITS, *units._RETIRED_ENTERPRISE_KEY_UNITS):
        dropin = root / units.ENTERPRISE_KEY_DROPIN.format(unit=unit).lstrip("/")
        if os.path.lexists(dropin):
            return f"a unit is set up to be given it: {dropin}"
    return ""


def _sealed_in_database() -> int:
    """How many values sealed with a master key the Hub's database holds; 0 on a Hub that has no database yet. Raises
    when there is one and it does not answer."""
    from .. import datastore_mode
    from .store import conninfo

    if not os.path.lexists(conninfo.database_xml_path()):
        if datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:
            raise SecretsError("database.xml is missing on a Hub whose data is in PostgreSQL")
        return 0
    if not _is_root():      # only root can write where the key is kept, and only root may ask here
        return 0
    mode = datastore_mode.read_mode()
    if mode.mode in datastore_mode.FILE_MODES or mode.reason == "record_missing":
        # the owner's own server before the Hub uses it (HOME; LEGACY_SPLIT or no record yet, on the apply that turns
        # Enterprise on): the Hub's store refuses an empty database, so it is not asked
        from .store import datastore_probe
        return datastore_probe.count_sealed(conninfo.database_xml_path())
    from . import store
    from .store.repos import secrets as secrets_repo

    with store.get("helper").read.helper() as tx:
        # the catalogue, which every role sees: a database that was set up and never migrated holds nothing
        tx.cur.execute("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
                       "ON n.oid = c.relnamespace WHERE n.nspname = 'policy' AND c.relname = 'config_secret')")
        return len(secrets_repo.list_encrypted(tx)) if tx.cur.fetchone()[0] else 0


def check_may_make_key(*, root: Path = Path("/")) -> None:
    """Before anything makes a master key: nothing when this host has one, or none was ever made. KeyLost when the
    settings or the database show that one was, and when the database that could show it does not answer."""
    if key_here():
        broken = key_unusable()
        if broken:
            raise KeyLost(f"The Hub's master key is there and cannot be used ({broken}). No other key is made. "
                          f"{_KEY_BACK}")
        return
    why = _settings_trace(Path(root))
    if not why:
        try:
            count = _sealed_in_database()
        except Exception as exc:  # noqa: BLE001 - whatever keeps the answer back, it is not known
            raise KeyLost(
                "The Hub's master key is missing, and the database does not answer, so it cannot be told whether one "
                f"was made before ({type(exc).__name__}). No key is made. See to the database (sudo spoolwarden "
                "enterprise db status, or db start), then run the command again. If a key was made before: sudo spoolwarden "
                "enterprise key-import FILE (the file `enterprise key-export` wrote). If it is lost for good, once the "
                "database answers: sudo spoolwarden enterprise key-start-anew (what is sealed with it then has to be "
                "entered again)"
            ) from exc
        why = f"the database holds {count} value(s) sealed with it" if count else ""
    if why:
        raise KeyLost(f"The Hub's master key is missing, and one was made before ({why}). No new key is made. "
                      f"{_KEY_BACK}")


def _given_key() -> bytes | None:
    """The key this process was given (the environment or the unit's credential), None when it was given none."""
    if os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip() or _credential_dir_path() is not None:
        return _load_or_create_kek(create=False)
    return None


def use_credential() -> bool:
    """Root (apply): keep the master key in the encrypted credential and no key file. The key file's key moves into
    it (a new key when there is neither); with both there, they must be the same key (SecretsError otherwise: nothing
    is removed). True when something changed. An unfinished rotation is finished first (or this refuses)."""
    _settle_unfinished_rotation()
    path = _master_key_path()
    with _KEY_LOCK:
        raw = _read_root_file(path)
    file_kek = _parse_kek_bytes(raw, str(path)) if raw.strip() else None
    if os.path.lexists(credential_path()):
        cred_kek = _parse_kek_bytes(_decrypt_credential(), str(credential_path()))
        if file_kek is not None and file_kek != cred_kek:
            raise SecretsError(
                f"{path} and the systemd credential hold different master keys; nothing was changed "
                "(remove the one that does not open the stored secrets)"
            )
        if file_kek is None and not os.path.lexists(_new_master_key_path()):
            return False
    else:
        kek = file_kek
        if kek is None:
            kek = _given_key()      # taken away after this process was given it: written back, never a new one
        if kek is None:
            check_may_make_key()
            kek = secrets.token_bytes(_KEY_LEN)
        _write_credential(kek)
    _remove_key_files()
    return True


def use_key_file() -> bool:
    """Root (apply): back to the key file (root:filament-kit 0640: the kit reads it), the credential's key written to
    it, then the credential removed. True when something changed."""
    if not os.path.lexists(credential_path()):
        return False
    _settle_unfinished_rotation()
    kek = _parse_kek_bytes(_decrypt_credential(), str(credential_path()))
    path = _master_key_path()
    with _KEY_LOCK:
        raw = _read_root_file(path)
        if raw.strip() and _parse_kek_bytes(raw, str(path)) != kek:
            raise SecretsError(f"{path} and the systemd credential hold different master keys; nothing was changed")
        _write_root_file(path, base64.b64encode(kek) + b"\n", 0o640)
    os.unlink(credential_path())
    return True


def ensure_key_file() -> bool:
    """Root (apply, file mode): make the master key now, so the web unit's key can be delivered at the first apply
    and the Hub, which cannot create a file in that folder, can seal. True when it was made."""
    if (os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip() or credential_configured()
            or _read_root_file(_master_key_path()).strip() or os.path.lexists(_new_master_key_path())):
        return False
    _load_or_create_kek()
    return True


def _parse_kek_text(raw_text: str, source: str) -> bytes:
    text = raw_text.strip()
    if not text:
        raise SecretsError(f"Empty master key in {source}")
    if len(text) == _KEY_LEN * 2:
        try:
            key = bytes.fromhex(text)
            if len(key) == _KEY_LEN:
                return key
        except ValueError:
            pass
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            key = decoder(padded.encode("ascii"))
            if len(key) == _KEY_LEN:
                return key
        except (binascii.Error, ValueError, UnicodeEncodeError):
            continue
    raise SecretsError(f"Invalid 32-byte master key in {source}")


def _parse_kek_bytes(raw: bytes, source: str) -> bytes:
    if len(raw) == _KEY_LEN:
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretsError(f"Invalid master key encoding in {source}") from exc
    return _parse_kek_text(text, source)


def _load_or_create_kek(*, create: bool = True) -> bytes:
    env_key = os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip()
    if env_key:
        return _parse_kek_text(env_key, "SPOOLWARDEN_SECRETS_KEY")

    cred_path = _credential_dir_path()
    if cred_path is not None:
        return _parse_kek_bytes(cred_path.read_bytes(), str(cred_path))
    if credential_configured():         # never the key file, never a new one beside the credential (I13)
        return _parse_kek_bytes(_decrypt_credential(), str(credential_path()))

    path = _master_key_path()
    with _KEY_LOCK:
        raw = _read_root_file(path)
        if raw.strip():
            return _parse_kek_bytes(raw, str(path))
        if not create:
            raise SecretsError("Enterprise master key not found")
        check_may_make_key()
        kek = secrets.token_bytes(_KEY_LEN)
        encoded = base64.b64encode(kek) + b"\n"
        _write_root_file(path, encoded, 0o640)
        return kek


def keyed_digester(label: bytes) -> Callable[[bytes], str]:
    """HMAC-SHA256 under the master key of `label` + data. A missing key refuses; it is never made here."""
    key = _load_or_create_kek(create=False)
    return lambda data: hmac.new(key, label + data, hashlib.sha256).hexdigest()


def key_fingerprint() -> str:
    """Names the master key in use here without giving anything of it away (it is 32 random bytes): a backup records
    it, so a restore can tell the right key before it writes. SecretsError when there is no key; none is made."""
    return keyed_digester(b"spoolwarden-master-key-fingerprint")(b"")


def _encrypt_with_kek(kek: bytes, key_name: str, plaintext: str) -> str:
    nonce = secrets.token_bytes(_NONCE_LEN)
    aes = AESGCM(_key_for(kek, key_name))
    ct = aes.encrypt(nonce, str(plaintext).encode("utf-8"), key_name.encode("utf-8"))
    # Standard base64 matches policy.config_secret CHECK (^enc:v1:[A-Za-z0-9+/=]+$).
    token = base64.b64encode(nonce + ct).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def encrypt_secret(key_name: str, plaintext: str, *, kek: bytes | None = None) -> str:
    """Encrypt `plaintext` with AES-256-GCM bound to `key_name` as AAD. While a rotation is unfinished
    (`master.key.new` there) a new value goes under the new key: `finish_key_rotation` then moves every row to it,
    so nothing saved meanwhile is left under a key that goes away."""
    active_kek = kek if kek is not None else (_pending_new_kek() or _load_or_create_kek())
    return _encrypt_with_kek(active_kek, key_name, plaintext)


def _read_new_key(path: Path) -> bytes:
    """`master.key.new`. Only root can read it, so for the Hub an unfinished rotation is an error that names the fix."""
    try:
        return _read_root_file(path)
    except PermissionError as exc:
        raise SecretsError(
            "A master key rotation is unfinished; finish it with: sudo spoolwarden enterprise rotate-master-key"
        ) from exc


def _pending_new_kek() -> bytes | None:
    """The key an unfinished rotation left in `master.key.new`, or None (none there, or the key is held elsewhere)."""
    if os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip() or credential_configured():
        return None
    new_path = _new_master_key_path()
    if not os.path.lexists(new_path):
        return None
    with _KEY_LOCK:
        raw = _read_new_key(new_path)
    return _parse_kek_bytes(raw, str(new_path)) if raw.strip() else None


def decrypt_secret(key_name: str, stored: str) -> str:
    """Decrypt an `enc:v1:` secret, or return legacy plaintext as-is."""
    if not isinstance(stored, str) or not stored.startswith(ENC_PREFIX):
        if isinstance(stored, str) and stored:
            log.warning("Reading unencrypted plaintext secret for %r", key_name)
        return stored
    if set_aside(stored):
        return ""
    payload = stored[len(ENC_PREFIX):]
    padded = payload + ("=" * ((4 - len(payload) % 4) % 4))
    try:
        if "-" in payload or "_" in payload:
            blob = base64.urlsafe_b64decode(padded.encode("ascii"))
        else:
            blob = base64.b64decode(padded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise SecretsError(f"Malformed encrypted secret for {key_name!r}") from exc
    if len(blob) < _NONCE_LEN + 16:
        raise SecretsError(f"Truncated encrypted secret for {key_name!r}")
    nonce, ct = blob[:_NONCE_LEN], blob[_NONCE_LEN:]
    aad = key_name.encode("utf-8")
    web = _loaded_web_key() if _is_web_name(key_name) else None
    if web is not None:     # the web unit: it has this key and no other
        try:
            return AESGCM(web).decrypt(nonce, ct, aad).decode("utf-8")
        except InvalidTag as exc:
            raise SecretsError(f"Failed to decrypt secret {key_name!r}") from exc
    kek = _load_or_create_kek(create=False)
    try:
        pt = AESGCM(_key_for(kek, key_name)).decrypt(nonce, ct, aad)
    except InvalidTag as exc:
        new_path = _new_master_key_path()
        if new_path.is_file():
            fallback_raw = _read_new_key(new_path)
            try:
                if fallback_raw.strip():
                    fallback_kek = _parse_kek_bytes(fallback_raw, str(new_path))
                    pt = AESGCM(_key_for(fallback_kek, key_name)).decrypt(nonce, ct, aad)
                    return pt.decode("utf-8")
            except (InvalidTag, SecretsError):
                pass
        raise SecretsError(f"Failed to decrypt secret {key_name!r}") from exc
    return pt.decode("utf-8")


def get_config_secret(
    name: str,
    *,
    tx: Any = None,
    decrypt: bool = True,
) -> str | None:
    """Read a config secret from PostgreSQL (`policy.config_secret`) via `store.write.task("directory")`
    (Plan Review 2 change 3: `api.config_secret_get` is restricted to task `'directory'`)."""
    if name not in CONFIG_SECRET_NAMES:
        raise SecretsError(f"Unknown config secret name: {name!r}")
    from . import store
    from .store.repos import secrets as secrets_repo

    if tx is not None:
        raw = secrets_repo.get_config_secret(tx, name)
    elif _is_root():
        with store.get("helper").read.helper() as rtx:
            raw = secrets_repo.get_config_secret(rtx, name)
    else:
        st = store.get("service")
        with st.write.task("directory") as wtx:
            raw = secrets_repo.get_config_secret(wtx, name)
    if raw is None:
        return None
    return decrypt_secret(name, raw) if decrypt else raw


def set_config_secret(
    name: str,
    value: str,
    *,
    updated_by: str = "helper",
    tx: Any = None,
) -> None:
    """Encrypt and store a config secret in PostgreSQL (`policy.config_secret`)."""
    if name not in CONFIG_SECRET_NAMES:
        raise SecretsError(f"Unknown config secret name: {name!r}")
    from . import store
    from .store.repos import secrets as secrets_repo

    # the table lock orders this save against a rotation and its finish, so the key it picks is still there after
    if tx is not None:
        secrets_repo.lock_encrypted(tx)
        secrets_repo.set_config_secret(tx, name, encrypt_secret(name, str(value)), updated_by)
        return
    with store.get("helper").write.helper() as wtx:
        secrets_repo.lock_encrypted(wtx)
        secrets_repo.set_config_secret(wtx, name, encrypt_secret(name, str(value)), updated_by)


def delete_config_secret(name: str, *, tx: Any = None) -> bool:
    """Delete a config secret from PostgreSQL (`policy.config_secret`)."""
    if name not in CONFIG_SECRET_NAMES:
        raise SecretsError(f"Unknown config secret name: {name!r}")
    from . import store
    from .store.repos import secrets as secrets_repo

    if tx is not None:
        return secrets_repo.delete_config_secret(tx, name)
    with store.get("helper").write.helper() as wtx:
        return secrets_repo.delete_config_secret(wtx, name)


def prepare_new_kek() -> tuple[bytes, Path]:
    """Generate a new 32-byte KEK and write it atomically to `master.key.new`."""
    _check_rotatable()
    check_may_make_key()        # a rotation never stands in for a lost key
    new_kek = secrets.token_bytes(_KEY_LEN)
    new_path = _new_master_key_path()
    _write_root_file(new_path, base64.b64encode(new_kek) + b"\n", 0o600)
    return new_kek, new_path


def commit_new_kek(new_path: Path) -> None:
    """Atomically promote `new_path` to `master.key`."""
    path = _master_key_path()
    with _KEY_LOCK:
        _parse_kek_bytes(_read_root_file(new_path), str(new_path))
        if perm_table.supported() and safe_fs.supported():
            key = perm_table.key_of(path)
            if perm_table.lookup(key) is not None:
                try:
                    perm_table.fix(new_path, key)
                except OSError:
                    pass
        os.replace(new_path, path)
    try:
        refresh_web_key()
    except (SecretsError, OSError):     # the rotation is complete: only the web unit's copy is behind
        log.warning("the master key is replaced, but the web unit's key was not written; run: "
                    "sudo spoolwarden modules apply", exc_info=True)


def rotate_all_secrets(*, updated_by: str = "cli", tx: Any = None) -> int:
    """Rotate the enterprise master key and re-encrypt all PostgreSQL `policy.config_secret` and `ops.acme_account`
    rows in a single helper transaction.

    Without `tx` the new key replaces the old one after that transaction commits. With the caller's `tx` the new key
    stays in `master.key.new` (which `decrypt_secret` also tries) and the caller, once its transaction has ended, calls
    `finish_key_rotation(committed=...)`: the key file is never replaced before the rows that need it are committed.
    A rotation an earlier crash left half done is finished first."""
    from . import store
    from .store.repos import secrets as secrets_repo

    _check_rotatable()
    finish_key_rotation(committed=False)
    new_kek, new_path = prepare_new_kek()
    sealed: dict[str, str] = {}  # sealed value -> the name it is bound to, read in the rotating transaction

    def _reencrypt(first: str, second: str | None = None) -> str:
        if set_aside(first if second is None else second):
            return first if second is None else second
        if second is not None:
            key_name, stored = first, second
            return _encrypt_with_kek(new_kek, key_name, decrypt_secret(key_name, stored))
        stored = first
        for cand in _names_for(stored, sealed):
            try:
                pt = decrypt_secret(cand, stored)
            except SecretsError:
                continue
            return _encrypt_with_kek(new_kek, cand, pt)
        raise SecretsError("Could not decrypt stored secret during master key rotation")

    try:
        if tx is not None:
            secrets_repo.lock_encrypted(tx)             # first: no secret is saved between the two reads
            sealed.update(secrets_repo.sealed_names(tx))
            return secrets_repo.rotate_all_encrypted(tx, _reencrypt, updated_by)
        with store.get("helper").write.helper() as wtx:
            secrets_repo.lock_encrypted(wtx)
            sealed.update(secrets_repo.sealed_names(wtx))
            count = secrets_repo.rotate_all_encrypted(wtx, _reencrypt, updated_by)
        commit_new_kek(new_path)
    except BaseException:
        try:
            if tx is not None:      # the caller's transaction has not committed, and it holds the tables
                new_path.unlink(missing_ok=True)
            else:                   # it may have committed: the stored secrets decide which key stays
                finish_key_rotation(committed=False)
        except Exception:  # noqa: BLE001 - both key files stay, and the next rotation finishes this one
            log.warning("master key rotation broke off; %s is kept", new_path, exc_info=True)
        raise
    return count


def _names_for(stored: str, sealed: dict[str, str]) -> tuple[str, ...]:
    """The names `stored` can be bound to: its own row's for a sealed secret, else the config secret names."""
    name = sealed.get(stored)
    return (name,) if name else (*sorted(CONFIG_SECRET_NAMES), "acme_account_key")


def _opens_with(kek: bytes, stored: str, sealed: dict[str, str] | None = None) -> bool:
    """True when the `enc:v1:` value `stored` decrypts under `kek` for one of the names it can be stored under."""
    payload = stored[len(ENC_PREFIX):]
    padded = payload + ("=" * ((4 - len(payload) % 4) % 4))
    try:
        if "-" in payload or "_" in payload:
            blob = base64.urlsafe_b64decode(padded.encode("ascii"))
        else:
            blob = base64.b64decode(padded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        return False
    if len(blob) < _NONCE_LEN + 16:
        return False
    for name in _names_for(stored, sealed or {}):
        try:
            AESGCM(_key_for(kek, name)).decrypt(blob[:_NONCE_LEN], blob[_NONCE_LEN:], name.encode("utf-8"))
            return True
        except InvalidTag:
            continue
    return False


def opens_value(kek: bytes, name: str, stored: str) -> bool:
    """True when the value stored for `name`, set aside or not, opens with the master key `kek`."""
    value = taken_back(stored)
    return _opens_with(kek, value, {value: name})


def resealed(kek: bytes, name: str, stored: str, current: bytes | None) -> str | None:
    """What a stored value becomes when `kek` replaces the `current` master key: a set-aside value that `kek` opens is
    taken back, one that only `current` opens (set aside or not) is sealed anew; None when it stays as it is."""
    if opens_value(kek, name, stored):
        return taken_back(stored) if set_aside(stored) else None
    if current is not None and opens_value(current, name, stored):
        return _encrypt_with_kek(kek, name, _decrypt_with(current, name, taken_back(stored)))
    return None


def _unfinished_key() -> bytes | None:
    """The key an unfinished rotation left, None when there is none that can be read as a key."""
    path = _new_master_key_path()
    try:
        return _parse_kek_bytes(_read_root_file(path), str(path))
    except SecretsError:
        return None


def unfinished_key_opens() -> Callable[[str, str], bool] | None:
    """Whether a stored value (name, value) opens with the key an unfinished rotation left; None when it left none."""
    kek = _unfinished_key()
    return None if kek is None else lambda name, stored: opens_value(kek, name, stored)


def write_anew_key(*, keep_unfinished: bool) -> None:
    """`key-start-anew`: the key file of the new master key, the unfinished rotation's when `keep_unfinished`, else a
    new one. The new key file of a rotation is dropped."""
    kek = (_unfinished_key() if keep_unfinished else None) or secrets.token_bytes(_KEY_LEN)
    if _read_root_file(_master_key_path()).strip():
        _keep(_master_key_path())
    _write_root_file(_master_key_path(), base64.b64encode(kek) + b"\n", 0o640)
    _drop_new_kek()


def count_unopened(values: list[str], sealed: dict[str, str]) -> int:
    """How many of the `enc:v1:` `values` do not open with the master key in use here (`sealed` maps a value to its
    row's name). SecretsError when there is no key; none is made."""
    kek = _load_or_create_kek(create=False)
    return sum(not _opens_with(kek, value, sealed) for value in values if not set_aside(value))


def _decrypt_with(kek: bytes, name: str, stored: str) -> str:
    """The text of `stored`, sealed for `name` while `kek` was the master key."""
    nonce, ct = _split_blob(stored)
    return AESGCM(_key_for(kek, name)).decrypt(nonce, ct, name.encode("utf-8")).decode("utf-8")


def _settle_unfinished_rotation() -> None:
    """Before the master key is switched or replaced: an unfinished rotation (`master.key.new` there) is finished
    first, never thrown away while stored secrets depend on it. With the database unreachable that cannot be decided,
    so this refuses (the store's error, or SecretsError) and nothing is changed."""
    if os.path.lexists(_new_master_key_path()):
        finish_key_rotation(committed=False)


def finish_key_rotation(*, committed: bool, current: bytes | None = None) -> bool:
    """End a rotation whose new key waits in `master.key.new`; the stored secrets decide, read and changed in one
    transaction that holds the secret tables' lock (no save or rotation runs meanwhile).

    - Any secret that opens only with the new key (the rotation committed, even if the process died before this, or
      a secret was saved during it): every secret still under the old key is re-encrypted under the new one, that
      transaction commits, then the new key replaces `master.key`. True.
    - Otherwise, with secrets under the old key only (the rotation rolled back): `master.key.new` is removed. With
      nothing encrypted stored, `committed` decides.
    - A secret that opens with neither key: SecretsError, and both key files stay.
    - `master.key` gone and nothing that opens only with the new key: KeyLost, and `master.key.new` stays.
      `current` (key-import) is the old key then."""
    from . import store
    from .store.repos import secrets as secrets_repo

    new_path = _new_master_key_path()
    refresh_web_key()       # a change that broke off after the key file was replaced left the old web key behind
    with _KEY_LOCK:
        new_raw = _read_root_file(new_path)
        cur_raw = _read_root_file(_master_key_path())
    if not new_raw.strip():
        return False
    new_kek = _parse_kek_bytes(new_raw, str(new_path))
    cur_kek = _parse_kek_bytes(cur_raw, str(_master_key_path())) if cur_raw.strip() else current

    sealed: dict[str, str] = {}  # sealed value -> the name it is bound to

    def _key_of(stored: str) -> str:
        if not isinstance(stored, str) or not stored.startswith(ENC_PREFIX) or set_aside(stored):
            return "plain"
        if _opens_with(new_kek, stored, sealed):
            return "new"
        if cur_kek is not None and _opens_with(cur_kek, stored, sealed):
            return "old"
        return "neither"

    with store.get("helper").write.helper() as wtx:
        secrets_repo.lock_encrypted(wtx)
        sealed.update(secrets_repo.sealed_names(wtx))
        kinds = [_key_of(v) for v in secrets_repo.list_encrypted(wtx)]
        lost = kinds.count("neither")
        if cur_kek is None and (lost or not ("new" in kinds or committed)):
            raise KeyLost(f"The Hub's master key is missing and a key rotation is unfinished ({new_path} is kept). "
                          f"{_KEY_BACK}")
        if lost:
            raise SecretsError(
                f"{lost} stored secret(s) open with neither {_master_key_path()} nor {new_path}; nothing was changed "
                f"(keep both files; re-enter those secrets on the Hub page, then run: "
                f"sudo spoolwarden enterprise rotate-master-key)"
            )
        promote = "new" in kinds or (committed and "old" not in kinds)
        if not promote:
            _drop_new_kek()             # under the lock: nothing can be saving under it now
            return False
        if "old" in kinds:

            def _to_new(stored: str) -> str:
                if _key_of(stored) != "old":
                    return stored
                for cand in _names_for(stored, sealed):
                    try:
                        pt = AESGCM(_key_for(cur_kek, cand)).decrypt(*_split_blob(stored), cand.encode("utf-8"))
                    except InvalidTag:
                        continue
                    return _encrypt_with_kek(new_kek, cand, pt.decode("utf-8"))
                raise SecretsError("Could not decrypt stored secret while finishing the master key rotation")

            secrets_repo.rotate_all_encrypted(wtx, _to_new, "root")
    commit_new_kek(new_path)
    return True


def _split_blob(stored: str) -> tuple[bytes, bytes]:
    payload = stored[len(ENC_PREFIX):]
    padded = payload + ("=" * ((4 - len(payload) % 4) % 4))
    if "-" in payload or "_" in payload:
        blob = base64.urlsafe_b64decode(padded.encode("ascii"))
    else:
        blob = base64.b64decode(padded.encode("ascii"), validate=True)
    return blob[:_NONCE_LEN], blob[_NONCE_LEN:]


def _drop_new_kek() -> None:
    with _KEY_LOCK:
        try:
            _new_master_key_path().unlink()
        except FileNotFoundError:
            pass


def rotate_master_key(secrets_dict: dict[str, str]) -> dict[str, str]:
    """Generate a new 32-byte KEK in `master.key` and re-encrypt the supplied secrets mapping."""
    _check_rotatable()
    plaintext_map = {k: decrypt_secret(k, v) for k, v in secrets_dict.items()}
    new_kek, new_path = prepare_new_kek()
    commit_new_kek(new_path)
    return {k: _encrypt_with_kek(new_kek, k, pt) for k, pt in plaintext_map.items()}


# I14 (F-053): the master key is in no backup; `sudo spoolwarden enterprise key-export --out FILE` writes it wrapped
# under a passphrase the administrator chooses (scrypt and AES-256-GCM, the backups' own format, backup_crypt, with a
# higher scrypt cost: the file is small and read rarely) and `key-import FILE` puts it in place on another host.
EXPORT_HEADER = b"spoolwarden-enterprise-master-key 1\n"
EXPORT_N_LOG2 = 17                     # scrypt N = 2^17 (128 MiB); a backup uses 2^15
EXPORT_MIN_PASSPHRASE = 12
EXPORT_MAX_BYTES = 64 * 1024


def export_wrapped(passphrase: str) -> bytes:
    """The master key in use here, wrapped under `passphrase` (never made: SecretsError when there is none)."""
    from .. import backup_crypt
    if not isinstance(passphrase, str) or len(passphrase) < EXPORT_MIN_PASSPHRASE:
        raise SecretsError(f"The passphrase must be at least {EXPORT_MIN_PASSPHRASE} characters")
    kek = _load_or_create_kek(create=False)
    out = io.BytesIO()
    backup_crypt.encrypt_stream(
        io.BytesIO(EXPORT_HEADER + base64.b64encode(kek) + b"\n"),
        out,
        passphrase,
        n_log2=EXPORT_N_LOG2,
    )
    return out.getvalue()


def unwrap_export(blob: bytes, passphrase: str) -> bytes:
    """The master key in a key-export file; SecretsError for a wrong passphrase, a damaged or a foreign file."""
    from .. import backup_crypt
    if len(blob) > EXPORT_MAX_BYTES:
        raise SecretsError("This is not a Spoolwarden master key file")
    plain = io.BytesIO()
    try:
        backup_crypt.decrypt_stream(io.BytesIO(blob), plain, passphrase)
    except backup_crypt.WrongPasswordOrDamaged as exc:
        raise SecretsError("Wrong passphrase, or the key file is damaged; nothing was changed") from exc
    data = plain.getvalue()
    if not data.startswith(EXPORT_HEADER):
        raise SecretsError("This is not a Spoolwarden master key file")
    return _parse_kek_text(data[len(EXPORT_HEADER):].decode("ascii", "replace"), "the key file")


def install_kek(kek: bytes) -> str:
    """Root (key-import): `kek` becomes this host's master key where the key is kept here, the credential in
    credential mode, else the key file (root:filament-kit 0640); which one, "credential" or "file"."""
    _check_rotatable_env()
    if len(kek) != _KEY_LEN:
        raise SecretsError("Invalid 32-byte master key")
    moved = keep_unusable_key() if key_unusable() else []      # a broken key is replaced like a lost one
    try:
        return _put_in_place(kek)
    except Exception:
        for path, kept in moved:
            if not os.path.lexists(path):
                os.replace(kept, path)
        raise


def _put_in_place(kek: bytes) -> str:
    """install_kek's work, once no unusable key file is in the way."""
    if not key_here() and os.path.lexists(_new_master_key_path()):
        # the lost key of an unfinished rotation: `kek` is taken for the old one, and the rotation is ended with it
        if finish_key_rotation(committed=False, current=kek):
            return "file"
    _settle_unfinished_rotation()
    _reseal_for(kek)
    if credential_configured():
        _write_credential(kek)
        _remove_key_files()
        refresh_web_key()
        return "credential"
    path = _master_key_path()
    with _KEY_LOCK:
        _write_root_file(path, base64.b64encode(kek) + b"\n", 0o640)
        try:
            _new_master_key_path().unlink()
        except FileNotFoundError:
            pass
    refresh_web_key()
    return "file"


def _reseal_for(kek: bytes) -> None:
    """Before an imported key replaces the one in use: what it opens here, set aside or entered since, ends up under
    it, in one transaction (key_anew.reseal)."""
    from .store import conninfo

    if not _is_root():
        return
    if not os.path.lexists(conninfo.database_xml_path()):
        return
    from .. import datastore_mode
    from . import key_anew, store
    from .store.repos import secrets as secrets_repo

    current = _load_or_create_kek(create=False) if key_here() else None
    if current is None and datastore_mode.read_mode().mode == datastore_mode.HOME:
        return      # the Hub does not use this database yet, and no key is replaced
    try:
        with store.get("helper").write.helper() as tx:
            secrets_repo.lock_encrypted(tx)
            key_anew.reseal(tx.cur, kek, current)
    except Exception as exc:  # noqa: BLE001 - nothing was changed, and the import is not done
        raise SecretsError(f"the stored secrets could not be read or written ({type(exc).__name__}); "
                           "nothing was changed") from exc


def _check_rotatable_env() -> None:
    if os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip():
        raise SecretsError("Cannot replace the master key while SPOOLWARDEN_SECRETS_KEY is set")
