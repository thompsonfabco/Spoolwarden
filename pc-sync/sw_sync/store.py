"""The PC sync's own files: config, encrypted token, log, lock and state paths.

The token is encrypted with Windows DPAPI (CurrentUser scope, entropy b"filament-kit-sync", kept from before the rename),
so only this Windows user on this PC can read it. Off Windows (Linux, tests, CI) it is a 0600 plain
file in a 0700 folder ($XDG_DATA_HOME or ~/.local/share on Linux), so only this user (and root) can read it. The token
is never logged or printed by this module.

The data folder keeps its name from before the rename, OLD_DATA_NAME, as the source of truth until the old names are
retired: it is read first and always written. The folder under the new name, DATA_NAME, is a mirror of it (data_dirs,
mirror), read only when the old one is missing, so an older release put back over this one finds its own folder
current, and this one, installed again, reads the old folder first.
"""
import base64
import contextlib
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Mapping

from . import statexml

ENTROPY = b"filament-kit-sync"
LOG_MAX = 1024 * 1024
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
VALID_ROLES = ("auto", "primary", "secondary")
OLD_DATA_NAME = "filament-kit-sync"  # the data folder's name before the rename: read first and always written
DATA_NAME = "spoolwarden-sync"  # the data folder under the new name: a mirror of the old one
ROLLED_BACK = ".rolled-back"  # in the new-named folder: a build from after the rename stood aside for an older release
_STALE_RESTORE_S = 24 * 3600  # a copy-back folder older than this was left by a killed run (data_dirs)
# files never mirrored: the run lock belongs to the folder it is held in; ROLLED_BACK exists only in the new-named
# folder, and refreshing the copy must not delete it (only an install or install-timer clears it)
_MIRROR_SKIP = ("sync.lock", ROLLED_BACK)
_WIN_LONG_PATH_THRESHOLD = 240  # apply \\?\ prefix before Windows MAX_PATH (260)
_LP_PREFIX = "\\\\?\\"  # Windows extended-length prefix of a drive path
_LP_UNC_PREFIX = "\\\\?\\UNC\\"  # the same for a UNC (\\server\share) path


def win_long_path(path: Path | str, tree: bool = False) -> Path:
    """Return a Windows extended-length Path (\\\\?\\ or \\\\?\\UNC\\) on win32 when length >= 240.

    `tree`: prefix at any length, for a folder that is walked, copied, removed or given a temp file: its entries can
    be over the limit while the folder itself is not. No-op off win32 or when the path already has the prefix.
    For I/O only: messages and state files keep the plain path (plain_path, plain_text).
    """
    p = path if isinstance(path, Path) else Path(path)
    if os.name != "nt":  # not sys.platform: tests that imitate Windows must keep real POSIX paths
        return p
    raw = str(p)
    if raw.startswith(_LP_PREFIX):
        return p
    resolved = os.path.abspath(os.path.normpath(raw))
    if not tree and len(resolved) < _WIN_LONG_PATH_THRESHOLD:
        return p
    if resolved.startswith("\\\\"):
        return Path(_LP_UNC_PREFIX + resolved[2:])
    return Path(_LP_PREFIX + resolved)


def plain_text(value: object) -> str:
    """str(value) without the extended-length prefix, also where an OSError shows it with doubled backslashes."""
    s = str(value)
    for prefix, plain in ((_LP_UNC_PREFIX, "\\\\"), (_LP_PREFIX, "")):
        s = s.replace(prefix.replace("\\", "\\\\"), plain.replace("\\", "\\\\")).replace(prefix, plain)
    return s


def plain_path(path: Path | str) -> Path:
    """The path without the extended-length prefix."""
    return Path(plain_text(path))


def resolved_plain(path: Path) -> Path:
    """Path.resolve() that also follows links past the limit; the result is plain, for comparing."""
    return plain_path(win_long_path(path).resolve())


class AlreadyRunning(Exception):
    pass


class AppDirs:
    def __init__(self, base: Path, mirror: Path | None = None):
        self.base = Path(base)
        self.mirror = Path(mirror) if mirror is not None else None  # the folder under the new name, kept a copy of base
        self.config = self.base / "config.json"
        self.token = self.base / "token.bin"
        self.user_session = self.base / "user_session.bin"
        self.log_file = self.base / "sync.log"
        self.backups = self.base / "backups"
        self.orca_backups = self.base / "backups-orca"   # the Orca Slicer folder, same backup names
        self.installed = self.base / "installed"
        self.partial = self.base / "partial"      # a build whose install stopped part-way
        self.state = self.base / "state.json"
        self.edits = self.base / "edits.json"     # the owner's edits that the installed build lacks (installer.read_record)
        self.lock = self.base / "sync.lock"
        self.pair_aside = self.base / "pair-aside.json"  # the pairing in place while a new one is being proven
        # folders/<variant>-<user id>/: one AppDirs per secondary Bambu Studio folder (installed, backups, its
        # installing.json and state.json; see sync)

    def ensure(self) -> None:
        base_lp = win_long_path(self.base)
        base_lp.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32" and (base_lp.stat().st_mode & 0o777) != 0o700:
            os.chmod(base_lp, 0o700)


def linux_data_dir(env: Mapping[str, str]) -> Path:
    """Where the sync's data folders live on Linux: $XDG_DATA_HOME, else ~/.local/share."""
    data = env.get("XDG_DATA_HOME")
    return Path(data) if data else Path(env.get("HOME") or Path.home()) / ".local" / "share"


def mac_data_dir(env: Mapping[str, str]) -> Path:
    """Where the sync's data folders live on macOS: ~/Library/Application Support."""
    return Path(env.get("HOME") or Path.home()) / "Library" / "Application Support"


def data_dirs(parent: Path) -> AppDirs:
    """The sync's folders in `parent`: the old-named folder as base, the new-named one as its mirror.

    When the old folder is missing but the new one is there (the old one was deleted by hand), the new one is copied
    to the old name first, so the old folder is always the one written. The copy is made under a temporary name and
    renamed into place, so a copy that fails part-way never becomes the old folder (the error is raised).
    Not when the new one holds ROLLED_BACK: then the old folder went with the release this build had been rolled back
    to (its uninstall deleted the data), and the copy goes too instead of bringing the deleted data back."""
    old, new = Path(parent) / OLD_DATA_NAME, Path(parent) / DATA_NAME
    _remove_stale_restores(Path(parent))
    if not win_long_path(old).exists() and win_long_path(new / ROLLED_BACK).exists():
        shutil.rmtree(win_long_path(new, tree=True), ignore_errors=True)
    if not win_long_path(old).exists() and win_long_path(new).is_dir():
        tmp = Path(tempfile.mkdtemp(prefix=f"{OLD_DATA_NAME}.restore-", dir=win_long_path(parent, tree=True)))
        try:
            shutil.copytree(win_long_path(new, tree=True), win_long_path(tmp, tree=True), symlinks=True,
                            ignore=shutil.ignore_patterns(*_MIRROR_SKIP), dirs_exist_ok=True)
            shutil.copystat(win_long_path(new), win_long_path(tmp))
            try:
                os.replace(win_long_path(tmp), win_long_path(old))
            except OSError:
                if not win_long_path(old).is_dir():            # else another run restored it first
                    raise
        finally:
            shutil.rmtree(win_long_path(tmp, tree=True), ignore_errors=True)
    return AppDirs(old, mirror=new)


def _remove_stale_restores(parent: Path) -> None:
    """Remove copy-backs (data_dirs) left by a run that was killed part-way; one that young may still be in use."""
    cutoff = time.time() - _STALE_RESTORE_S
    for p in win_long_path(parent, tree=True).glob(f"{OLD_DATA_NAME}.restore-*"):
        with contextlib.suppress(OSError):
            plp = win_long_path(p, tree=True)
            if plp.is_dir() and plp.stat().st_mtime < cutoff:
                shutil.rmtree(plp, ignore_errors=True)


def mirror(dirs: AppDirs) -> None:
    """Make dirs.mirror a copy of dirs.base: copy what is new or changed, remove what base no longer has.

    Runs under the run lock; when another run holds it, that run mirrors at its end. Never raises: the mirror is a
    second copy, and failing to refresh it must not fail the command that just worked."""
    if dirs.mirror is None or not win_long_path(dirs.base).is_dir():
        return
    try:
        with single_instance(dirs):
            _mirror_tree(dirs.base, dirs.mirror)
    except (AlreadyRunning, OSError) as e:
        with contextlib.suppress(OSError):
            log(dirs, f"mirror to {dirs.mirror} skipped: {e}")


def _mirror_tree(src: Path, dst: Path) -> None:
    """Copy src over dst (files whose size or time differ), then delete what dst has and src does not."""
    src_lp, dst_lp = win_long_path(src), win_long_path(dst)
    dst_lp.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(dst_lp, src_lp.stat().st_mode & 0o777)
    names = {p.name for p in src_lp.iterdir() if p.name not in _MIRROR_SKIP}
    for name in names:
        s, d = src / name, dst / name
        s_lp, d_lp = win_long_path(s), win_long_path(d)
        if s_lp.is_dir() and not s_lp.is_symlink():
            if d_lp.exists() and not d_lp.is_dir():
                d_lp.unlink()
            _mirror_tree(s, d)
            continue
        if d_lp.is_dir() and not d_lp.is_symlink():
            shutil.rmtree(win_long_path(d, tree=True))
        st = s_lp.lstat()
        try:
            dt = d_lp.lstat()
            if dt.st_size == st.st_size and int(dt.st_mtime) == int(st.st_mtime):
                continue
        except FileNotFoundError:
            pass
        shutil.copy2(s_lp, d_lp, follow_symlinks=False)
    for p in win_long_path(dst, tree=True).iterdir():
        if p.name not in names and p.name not in _MIRROR_SKIP:
            p_lp = win_long_path(p, tree=True)
            if p_lp.is_dir() and not p_lp.is_symlink():
                shutil.rmtree(p_lp)
            else:
                p_lp.unlink()


_HELD_WAIT = 2.0  # seconds a file step is tried again on Windows while another program holds the file
_HELD_STEP = 0.05  # seconds between two of those tries


def when_free(step):
    """Run one file step. Windows refuses it while another program has the file open (a copy, antivirus, backup), so
    there a PermissionError is tried again for _HELD_WAIT seconds before it is raised."""
    end = time.monotonic() + _HELD_WAIT
    while True:
        try:
            return step()
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= end:
                raise
            time.sleep(_HELD_STEP)


def _write_atomic(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write data to a temp file next to path, then replace path with it."""
    parent_lp = win_long_path(path.parent, tree=True)  # the temp name is longer than the folder
    parent_lp.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent_lp)
    tmp_lp = win_long_path(tmp)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if sys.platform != "win32":
            os.chmod(tmp_lp, mode)
        when_free(lambda: os.replace(tmp_lp, win_long_path(path)))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_lp)
        raise


# --- DPAPI (Windows) -------------------------------------------------------------------------

def _blob_api():
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    proto = [ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(DATA_BLOB),
             ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
    crypt32.CryptProtectData.argtypes = proto
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR)] + proto[2:]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return ctypes, DATA_BLOB, crypt32, kernel32


def _dpapi(data: bytes, entropy: bytes, protect: bool) -> bytes:
    ctypes, DATA_BLOB, crypt32, kernel32 = _blob_api()
    in_buf, ent_buf = ctypes.create_string_buffer(data, len(data)), ctypes.create_string_buffer(entropy, len(entropy))
    blob_in = DATA_BLOB(len(data), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    blob_ent = DATA_BLOB(len(entropy), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    if protect:
        ok = crypt32.CryptProtectData(ctypes.byref(blob_in), "spoolwarden-sync", ctypes.byref(blob_ent),
                                      None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, ctypes.byref(blob_ent),
                                        None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _dpapi_protect(data: bytes, entropy: bytes = ENTROPY) -> bytes:
    return _dpapi(data, entropy, True)


def _dpapi_unprotect(data: bytes, entropy: bytes = ENTROPY) -> bytes:
    return _dpapi(data, entropy, False)


# --- token -------------------------------------------------------------------------------------

def save_token(dirs: AppDirs, token: str) -> None:
    raw = token.encode("utf-8")
    _write_atomic(dirs.token, _dpapi_protect(raw) if sys.platform == "win32" else raw)


def load_token(dirs: AppDirs) -> str | None:
    """The stored token, or None when there is none or it cannot be decrypted (re-pair then)."""
    try:
        raw = win_long_path(dirs.token).read_bytes()
    except FileNotFoundError:
        return None
    if sys.platform == "win32":
        try:
            raw = _dpapi_unprotect(raw)
        except OSError:
            return None
    try:
        token = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return token or None


def save_user_session(dirs: AppDirs, session: dict) -> None:
    """Persist user-scoped Enterprise session (token, username, role, permissions) with DPAPI / 0600."""
    payload = {
        "token": str(session.get("token") or ""),
        "username": str(session.get("username") or ""),
        "role": session.get("role"),
        "permissions": list(session.get("permissions") or ()),
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    _write_atomic(dirs.user_session, _dpapi_protect(raw) if sys.platform == "win32" else raw)


def load_user_session(dirs: AppDirs) -> dict | None:
    """Load the stored user-scoped Enterprise session, or None when absent/unreadable."""
    try:
        raw = win_long_path(dirs.user_session).read_bytes()
    except FileNotFoundError:
        return None
    if sys.platform == "win32":
        try:
            raw = _dpapi_unprotect(raw)
        except OSError:
            return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("token"):
        return None
    if not re.fullmatch(r"[!-~]{1,512}", str(data["token"])):  # one that no request can carry is no sign-in
        return None
    return data


def clear_user_session(dirs: AppDirs) -> None:
    """Remove the stored user-scoped Enterprise session."""
    win_long_path(dirs.user_session).unlink(missing_ok=True)


def active_token(dirs: AppDirs) -> str | None:
    """Prefer an Enterprise user session token when present, else fall back to the device pairing token."""
    sess = load_user_session(dirs)
    if sess and isinstance(sess.get("token"), str) and sess["token"]:
        return sess["token"]
    return load_token(dirs)


# --- config ------------------------------------------------------------------------------------

def load_config(dirs: AppDirs) -> dict:
    """config.xml; an older Sync's config.json is read when there is no XML form, and moved to it."""
    xp = statexml.xml_path(dirs.config)
    xp_lp = win_long_path(xp)
    if xp_lp.exists():
        newer = statexml.read(dirs.config)      # a config.json that an older Sync changed after our last write wins once
        try:
            cfg = statexml.loads(xp_lp.read_bytes(), statexml.tag_of(dirs.config))
        except FileNotFoundError:
            return {}               # an older Sync deleted config.json (unpair): read() set the XML aside, no pairing
        except (OSError, statexml.StateXmlError) as e:
            raise ValueError(f"sync config {xp} is not valid XML: {plain_text(e)}") from None
        return cfg if newer is None else newer      # the newer JSON also when the store could not be rewritten
    try:
        text = win_long_path(dirs.config).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        cfg = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"sync config {dirs.config} is not valid JSON: {e}") from None
    if not isinstance(cfg, dict):
        raise ValueError(f"sync config {dirs.config} is not a JSON object")
    statexml.migrate(dirs.config, cfg)
    return cfg


def save_config(dirs: AppDirs, cfg: dict) -> None:
    """Both forms, XML first: an older Sync that is put back after a rollback still finds its pairing."""
    statexml.write_both(dirs.config, cfg)


def role_of(cfg: Mapping) -> str:
    """Configured sync role ('auto', 'primary', or 'secondary'); defaults to 'auto'."""
    role = cfg.get("role")
    if role is None:
        return "auto"
    if role not in VALID_ROLES:
        raise ValueError(f"invalid sync role {role!r}; expected one of {', '.join(VALID_ROLES)}")
    return role


# --- the pairing kept aside while a new one is proven ---------------------------------------------

def _read_or_none(path: Path) -> bytes | None:
    try:
        return win_long_path(path).read_bytes()
    except FileNotFoundError:
        return None


def set_pair_aside(dirs: AppDirs) -> None:
    """Keep the token and config files as they are on disk. The token's bytes go through unchanged, so its protection
    (DPAPI on Windows) is the same when they come back: nothing is decrypted or encrypted again. While an earlier new
    pairing still waits for its proof, what's on disk is that one and the aside already holds the last proven: it stays."""
    if pair_waiting(dirs):
        return
    tok, cfg = _read_or_none(dirs.token), _read_or_none(dirs.config)
    cfg_xml = _read_or_none(statexml.xml_path(dirs.config))
    body = {"token": base64.b64encode(tok).decode("ascii") if tok is not None else None,
            "config": base64.b64encode(cfg).decode("ascii") if cfg is not None else None,
            "config_xml": base64.b64encode(cfg_xml).decode("ascii") if cfg_xml is not None else None}
    statexml.write(dirs.pair_aside, body, old_format={})    # v0.6.2 wrote it as compact json.dumps, no newline


def _read_aside(dirs: AppDirs) -> dict | None:
    return statexml.read(dirs.pair_aside)       # pair-aside.xml, or an older Sync's pair-aside.json


def pair_waiting(dirs: AppDirs) -> bool:
    """A new pairing that couldn't reach the server: it's on disk, and the next run proves it or brings the old one back."""
    body = _read_aside(dirs)
    return bool(body and body.get("waiting") is True)


def mark_pair_waiting(dirs: AppDirs) -> None:
    body = _read_aside(dirs)
    if body is not None:
        statexml.write(dirs.pair_aside, {**body, "waiting": True}, old_format={})


def restore_pair_aside(dirs: AppDirs) -> bool:
    """Put the kept pairing back (no pairing, if there was none) and drop the aside. False when there is no aside."""
    if not statexml.exists(dirs.pair_aside):
        return False
    body = statexml.read(dirs.pair_aside)
    try:
        # config_xml: absent in an older Sync's aside, which knew only config.json (the XML form is then dropped)
        saved = {path: None if body.get(key) is None else base64.b64decode(body[key])
                 for path, key in ((dirs.token, "token"), (dirs.config, "config"),
                                   (statexml.xml_path(dirs.config), "config_xml"))}
    except (ValueError, KeyError, TypeError, AttributeError):
        statexml.unlink(dirs.pair_aside)             # unreadable: what is on disk stays
        return False
    for path, data in saved.items():
        if data is None:
            win_long_path(path).unlink(missing_ok=True)
        else:
            _write_atomic(path, data)
    statexml.unlink(dirs.pair_aside)
    return True


def drop_pair_aside(dirs: AppDirs) -> None:
    statexml.unlink(dirs.pair_aside)


def recover_interrupted_pair(dirs: AppDirs) -> None:
    """A pairing that crashed before it was proven: the one before it comes back. One that is waiting for its proof isn't
    a crash, and stays for the next run to settle. Call while holding the lock."""
    if statexml.exists(dirs.pair_aside) and not pair_waiting(dirs) and restore_pair_aside(dirs):
        log(dirs, "a pairing was interrupted before it was proven: the earlier pairing is back in place")


# --- log ---------------------------------------------------------------------------------------

def log(dirs: AppDirs, msg: str) -> None:
    """Append a timestamped line; rotate to sync.log.1 once the log reaches 1 MiB."""
    dirs.ensure()
    log_lp = win_long_path(dirs.log_file)
    with contextlib.suppress(FileNotFoundError):
        if log_lp.stat().st_size >= LOG_MAX:
            os.replace(log_lp, win_long_path(dirs.log_file.with_name(dirs.log_file.name + ".1")))
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {plain_text(msg)}\n"
    with open(log_lp, "a", encoding="utf-8", newline="\n") as f:
        f.write(line)


# --- single instance ---------------------------------------------------------------------------

@contextlib.contextmanager
def single_instance(dirs: AppDirs):
    """Hold an exclusive lock on dirs.lock for the duration; AlreadyRunning if another run holds it."""
    dirs.ensure()
    f = open(win_long_path(dirs.lock), "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise AlreadyRunning("another spoolwarden-sync run is in progress") from None
            try:
                yield
            finally:
                f.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise AlreadyRunning("another spoolwarden-sync run is in progress") from None
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()
