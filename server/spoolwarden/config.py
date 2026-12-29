"""Server configuration: paths, defaults, load/save of config.xml (and config.json, kept in both forms for one release)."""
from __future__ import annotations

import contextlib
import contextvars
import copy
import functools
import hashlib
import json
import os
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__, release
from .envnames import env_for_old, new_name


@dataclass(frozen=True)
class Paths:
    etc: Path
    state: Path
    backups: Path
    opt: Path
    web: Path            # the web unit's own state (its OAuth store, kit token, Web Push keys), user filament-kit-web


_OLD_VARS = _ETC, _STATE, _BACKUPS, _OPT, _WEB = ("FK_ETC", "FK_STATE", "FK_BACKUPS", "FK_OPT", "FK_WEB_STATE")  # the folders
_PATH_VARS = tuple(name for old in _OLD_VARS for name in (new_name(old), old))     # every variable `paths` reads


def paths() -> Paths:
    """The folders the environment names now. Built once for each set of values: a request asks many times."""
    return _paths_of(tuple(map(os.environ.get, _PATH_VARS)))


@functools.lru_cache(maxsize=16)
def _paths_of(values: tuple[str | None, ...]) -> Paths:
    env = {name: value for name, value in zip(_PATH_VARS, values) if value is not None}
    return Paths(
        etc=Path(env_for_old(_ETC, "/etc/filament-kit", env)),
        state=Path(env_for_old(_STATE, "/var/lib/filament-kit", env)),
        backups=Path(env_for_old(_BACKUPS, "/var/backups/filament-kit", env)),
        opt=opt_dir(env),
        web=_web_state(env),
    )


def opt_dir(environ: Mapping[str, str] | None = None) -> Path:
    """The program folder: `paths().opt`, for a caller that needs nothing else."""
    return Path(env_for_old(_OPT, "/opt/filament-kit", environ))


def _web_state(environ: Mapping[str, str]) -> Path:
    """FK_WEB_STATE; else beside an FK_STATE given (tests, a dev copy: `<state>-web`); else the installed place.
    Each is read under its SPOOLWARDEN_ name first."""
    web = env_for_old(_WEB, environ=environ) or environ.get(_WEB)     # an empty new name falls through
    if web:
        return Path(web)
    state = env_for_old(_STATE, environ=environ) or environ.get(_STATE)
    if state:
        st = Path(state)
        return st.with_name(st.name + "-web")
    return Path("/var/lib/filament-kit-web")


WEB_USER = "filament-kit-web"   # the web unit's user: its own group, never in the filament-kit group
KIT_USER = "filament-kit"


def uid_of(user: str) -> int | None:
    try:
        import pwd
        return pwd.getpwnam(user).pw_uid
    except (ImportError, KeyError):
        return None


def grant_web_read(path) -> None:
    """Let the web unit's user read `path` (a root-owned settings file it needs: config.json, web_passphrase,
    anthropic_key) with a POSIX ACL; a no-op unless root, with that user, on a file system with ACLs."""
    from . import acl
    if not acl.supported() or getattr(os, "geteuid", lambda: -1)() != 0:
        return
    uid = uid_of(WEB_USER)
    if uid is not None:
        try:
            acl.grant(path, {uid: acl.R})
        except OSError as e:
            import logging
            logging.getLogger(__name__).warning(
                "cannot let %s read %s (%s); the web unit will fail to read it: check that the file system "
                "supports ACLs, then run: sudo spoolwarden modules apply", WEB_USER, path, e)


# The one install line (README). It also repairs an install: get.sh fetches the release, unlike an ./install.sh it deleted.
GET_COMMAND = "curl -fsSLO https://github.com/thompsonfabco/Spoolwarden/releases/latest/download/get.sh && sudo bash get.sh"
# A build from unstable has no release to fetch, and get.sh would put an older one over it: its own folder installs it.
FOLDER_COMMAND = "sudo ./install.sh"
FROM_FOLDER = f"run the installer again from the folder it was unpacked in: {FOLDER_COMMAND}"  # the repair sentence
# what to run to install this version again
INSTALL_AGAIN = f"{FOLDER_COMMAND}, in the folder it was unpacked in" if release.unpublished(__version__) else GET_COMMAND

DEFAULTS: dict = {
    "server_name": socket.gethostname(),
    "spoolman_url": "http://127.0.0.1:7912",
    "port": 8710,
    "log_level": "info",
    "model": "claude-opus-5-5",
    "reads_per_day": 60,
    "locations": ["Sealed stock", "Rack 1", "Storage box", "Overflow"],
    "placement": {
        "pla_location": "Rack 1",
        "box_prefix": "Storage box ",
        "box_count": 0,
        "overflow": "Overflow",
        "sealed_location": "Sealed stock",
    },
    "printers": [],
    "auto_remap": True,         # re-map a printer's slots by itself (when idle) after its AMS layout changed
    "library": {"url": None, "schedule": "daily"},
    "station": {"url": None, "allow": ["127.0.0.1"], "port": 5003,
                "nfc_device": "auto", "beep": True, "beep_device": "",
                "speech": True, "tts": "auto", "voice": None, "camera": "auto", "panel_flash": True,
                "panel_swap": False,  # the panel's yellow and red are wired to each other's pins
                "page_from": "home",  # who the unit admits for the page: home, subnets or allowed (apply.page_ranges)
                "speaker_volume": 50,   # the C3 panel's speaker, percent
                "panel_link": "usb", "panel_port": 5004},   # how the panel reaches the station, and its Wi-Fi listener
    # merge-ops: web unit, remote access, orders file, tag readers, slot service, slicer/presets/intake extras
    "web": {"port": 8101, "public_url": None, "push": False,   # push: Web Push alerts (needs internet egress)
            "lan": ["192.168.0.0/16", "10.0.0.0/8"]},   # not 172.16/12: Docker's bridges live there (A-M6)
    "remote": {"hostname": None, "acme_window": None, "email": None},
    "orders": {"file": None},
    "security": {"require_code": True,  # off: the Hub page asks no setup code (only while Enterprise is off)
                 "code_tries": 5,    # wrong setup codes one address may try in 10 minutes, 0 = no limit (security_limits.py)
                 "passphrase_required": True,  # allowing a connector asks for the web passphrase
                 "login_tries": 5,             # wrong connector passphrases in 10 minutes, 0 = no limit
                 "connector_days": 60},        # days without use after which a connector is approved again
    "trusted": {"days": 90},         # days after its last use that a trusted computer lasts (security_limits.py)
    "tag_sources": [],          # [{"name": str, "url": str}]: extra readers speaking the lasttag shape
    "slicer_printers": [],
    "presets_orca": False,
    # reader: "auto" (local reader first, the cloud when it is unsure; or the one that is on) | cloud | local |
    # local-then-cloud | cloud-then-local
    "intake": {"tare_hints": {}, "model": None, "reader": "auto"},
    # the local label reader (local_intake module): its address, here or on another machine, and its tier
    "local_intake": {"url": "http://127.0.0.1:7915", "tier": "auto"},
    "web_instructions": None,
    "appearance": {"theme": "console"},     # the theme for devices that have not chosen one (the design, foundations)
    "events": {"keep_days": 400},           # how long the event store keeps its month files
}

KEEP_DAYS_MIN, KEEP_DAYS_MAX = 30, 3650


def keep_days(cfg: dict) -> int:
    """`events.keep_days`: whole days, 30 to 3650; 400 when it is missing or not a number in that range."""
    e = cfg.get("events")
    v = e.get("keep_days") if isinstance(e, dict) else None
    if isinstance(v, bool) or not isinstance(v, int) or not KEEP_DAYS_MIN <= v <= KEEP_DAYS_MAX:
        return DEFAULTS["events"]["keep_days"]
    return v

def _whole_in(v, low: int, high: int, default: int) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and low <= v <= high else default


PANEL_LINKS = ("usb", "wifi")


def panel_link(cfg: dict) -> str:
    """`station.panel_link`: `usb` or `wifi`; `usb` when it is missing or anything else."""
    st = cfg.get("station")
    v = st.get("panel_link") if isinstance(st, dict) else None
    return v if v in PANEL_LINKS else DEFAULTS["station"]["panel_link"]


def panel_port(cfg: dict) -> int:
    """`station.panel_port`: the port the Wi-Fi listener takes, 1 to 65535; 5004 when it is missing or out of range."""
    st = cfg.get("station")
    return _whole_in(st.get("panel_port") if isinstance(st, dict) else None, 1, 65535, DEFAULTS["station"]["panel_port"])


LOOKS = ("console", "workbench", "palette", "panes")    # the four themes, Console first (the design, foundations)


def look(cfg: dict) -> str:
    """The Hub's default theme: `appearance.theme`, Console when it is missing or not one of the four."""
    a = cfg.get("appearance")
    v = a.get("theme") if isinstance(a, dict) else None
    return v if v in LOOKS else "console"


def _merge(base: dict, over: dict) -> dict:
    """Merge `over` onto `base`; dict values are merged one level down."""
    out = copy.deepcopy(base)
    for key, val in over.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key].update(copy.deepcopy(val))
        else:
            out[key] = copy.deepcopy(val)
    return out


def _file() -> Path:
    return paths().etc / "config.json"


def _xml_file() -> Path:
    return paths().etc / "config.xml"


def _read_xml(xf: Path) -> dict | None:
    """The settings in config.xml; None when there is none. A file that cannot be read is noted for the Checks row
    (once) and raises, for `load` to fall back on config.json."""
    from .profiles import statexml
    try:
        data = xf.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        reason = f"cannot read: {e.strerror or e}"
    else:
        try:
            out = statexml.loads(data, "config")
            statexml.clear_problem(xf)
            return out
        except statexml.StateXmlError as e:
            reason = str(e)
    if not any(x.startswith(f"{xf} (") for x in statexml.problems()):
        import logging
        logging.getLogger(__name__).warning("%s cannot be read (%s); reading config.json", xf, reason)
    statexml.note_problem(xf, reason)
    raise ValueError(f"{xf} cannot be read ({reason})")


def _newer_json(stored: dict, f: Path) -> dict:
    """config.xml's settings, unless config.json was changed after it was written (an older release after a rollback):
    config.xml records the hash of the config.json it was saved with, as printers.xml does (registry.py `_read`)."""
    sha = stored.pop("json_sha256", None)
    if sha is None:
        return stored                   # saved before the hash was recorded
    try:
        raw = f.read_bytes()
        if hashlib.sha256(raw).hexdigest() == sha:
            return stored
        other = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return stored
    return other if isinstance(other, dict) and other != stored else stored


_LOAD_CACHE_LOCK = threading.Lock()
_LOAD_CACHE: dict[
    tuple[str, tuple[int, int, int] | None, str, tuple[int, int, int] | None],
    dict,
] = {}
_LOAD_CACHE_MAX = 16


def _stat_sig(p: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(p)
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _invalidate_load_cache() -> None:
    with _LOAD_CACHE_LOCK:
        _LOAD_CACHE.clear()


# ENTERPRISE_PG: what stays in the settings files, because it is read before the database is open or by a process with
# no database role (docs/architecture/datastore-mode.md, "Hub settings"). Every other key is in the database.
BOOTSTRAP_KEYS = ("port", "log_level", "modules", "inventory_backend", "inventory_url", "spoolman_url",
                  "native_moonraker", "station")                      # whole top-level keys
BOOTSTRAP_PARTS = {"web": ("port",)}                                  # sections split: only these names stay
SETTINGS_DOCUMENT = "settings"                                        # its row in ops.hub_document
SPLIT_MARKER = ".settings-in-database"                                # in etc: the files hold the bootstrap keys only
# The last known copy of the database settings a service needs to start: in etc (written by a save) and in each
# service's own state folder (written by its start). Never a secret, never saved from.
START_COPY = "settings-last-known.json"   # its file name in those folders
START_KEYS = ("server_name",)             # top-level database keys a start needs
START_WEB_KEYS = ("public_url", "lan")    # and the names in `web`
START_SETUP_KEYS = ("hosts",)           # the owner's own names for the setup page, in `setup`


def split_bootstrap(cfg: dict) -> tuple[dict, dict]:
    """`cfg` as (what stays in the files, what ENTERPRISE_PG keeps in the database)."""
    boot: dict = {}
    moved: dict = {}
    for key, value in cfg.items():
        if key in BOOTSTRAP_KEYS:
            boot[key] = value
        elif key in BOOTSTRAP_PARTS and isinstance(value, dict):
            for half, stays in ((boot, True), (moved, False)):
                part = {k: v for k, v in value.items() if (k in BOOTSTRAP_PARTS[key]) is stays}
                if part:
                    half[key] = part
        else:
            moved[key] = value
    return boot, moved


def _in_database() -> bool:
    """True in ENTERPRISE_PG, the demo included: the Hub's settings are never the demo's own."""
    from . import datastore_mode
    if datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG:
        return False
    datastore_mode.guard_store("S01", backend="postgresql")
    return True


def _refuse_during_move() -> None:
    """No save while a move to PostgreSQL runs or stands unfinished: after its commit the database holds the settings,
    so what the files took now would be told as saved and never used. The move itself saves no settings."""
    from . import datastore_mode
    state = datastore_mode.read_mode()
    if state.mode == datastore_mode.MIGRATING or (state.mode == datastore_mode.RECOVERY_REQUIRED
                                                  and state.reason == "migration_interrupted"):
        datastore_mode.guard_store("S01", backend="postgresql")    # raises with the mode's reason and way on


def _database_half_closed():
    """The mode state when the database half of split settings must not be opened (MIGRATING, RECOVERY_REQUIRED), else
    None. An installation whose files were never split has no such half."""
    from . import datastore_mode
    state = datastore_mode.read_mode()
    if state.mode not in (datastore_mode.MIGRATING, datastore_mode.RECOVERY_REQUIRED):
        return None
    return state if os.path.lexists(paths().etc / SPLIT_MARKER) else None


def _refuse_missing_settings() -> None:
    from . import datastore_mode
    raise datastore_mode.DatastoreRefused(
        "recovery_required", "the Hub's settings are not in its database", mode=datastore_mode.ENTERPRISE_PG,
        action="The Hub's settings are not in its database. Restore the database from a backup.")


# what was read inside `asked_once`, by name; a failed read is not held
_ASKED: contextvars.ContextVar[dict | None] = contextvars.ContextVar("settings_asked", default=None)


@contextlib.contextmanager
def asked_once() -> Iterator[None]:
    """For one request that only reads: the settings in the database, and what goes through `once`, are asked once.
    A `save` inside drops it all."""
    token = _ASKED.set({})
    try:
        yield
    finally:
        _ASKED.reset(token)


def once(name: str, ask: Callable[[], Any]) -> Any:
    """`ask()`, or inside `asked_once` the copy of what it first answered. A failure is asked again."""
    held = _ASKED.get()
    if held is None:
        return ask()
    if name not in held:
        held[name] = ask()
    return copy.deepcopy(held[name])


def load_raw() -> dict:
    """The saved settings, with no defaults merged in ({} when there are none). HOME and LEGACY_SPLIT: the files.
    ENTERPRISE_PG: the bootstrap keys from the files and every other key from the database; a file's value of such a key
    is not read, and a database that does not answer raises `moved_store.Unreachable` (an OSError). MIGRATING and
    RECOVERY_REQUIRED on split files: the mode's refusal, never defaults for what the database holds."""
    closed = _database_half_closed()
    if closed is not None:
        raise closed.refusal()      # `save` reads through here too, so nothing is written where it would not be read
    files = _load_files()
    if not _in_database():
        return files
    held = _ASKED.get()
    if held is not None and "settings" in held:
        return copy.deepcopy(held["settings"])
    from . import moved_store
    from .enterprise.store.repos import intake_state_c
    with moved_store.reading() as tx:
        stored = intake_state_c.read(tx, SETTINGS_DOCUMENT)
    if stored is None:
        # nothing saved yet is fine only while there is nothing to lose: never split, no database key in the files
        if split_bootstrap(files)[1] or os.path.lexists(paths().etc / SPLIT_MARKER):
            _refuse_missing_settings()
        stored = {}
    boot, moved = split_bootstrap(files)[0], split_bootstrap(stored)[1]
    for key, value in boot.items():
        both = isinstance(value, dict) and isinstance(moved.get(key), dict)
        moved[key] = {**moved[key], **value} if both else value
    if held is not None:
        held["settings"] = copy.deepcopy(moved)
    return moved


def load_files_raw() -> dict:
    """What the settings files hold, no defaults and no database ({} when there is none)."""
    return _load_files()


def files_say_enterprise_off() -> bool:
    """True only when the settings files read and their `modules` dict says that Enterprise is off; missing or unreadable
    ones, and ones without that dict, say nothing. A Hub marked as moved to PostgreSQL is never said to be off."""
    from . import modules
    try:
        _read_xml(_xml_file())    # a damaged config.xml is not answered for by an older config.json
        raw = _load_files()
    except (OSError, ValueError):
        return False
    return (isinstance(raw.get("modules"), dict) and "enterprise" not in modules.enabled(raw)
            and not os.path.lexists(paths().etc / SPLIT_MARKER))


def load_bootstrap() -> dict:
    """The settings for a caller that needs the bootstrap keys only and must not wait for the database. ENTERPRISE_PG:
    those keys alone, with their defaults, so another key is missing rather than a default. Other modes: `load()`."""
    if not _in_database() and _database_half_closed() is None:
        return load()
    return _merge(split_bootstrap(DEFAULTS)[0], split_bootstrap(_load_files())[0])


def _start_part(cfg: dict) -> dict:
    """The settings of `cfg` that the last known copy holds (START_KEYS, START_WEB_KEYS), and nothing else."""
    part = {k: cfg[k] for k in START_KEYS if k in cfg}
    for section, keys in (("web", START_WEB_KEYS), ("setup", START_SETUP_KEYS)):
        held = cfg.get(section)
        if isinstance(held, dict):
            kept = {k: held[k] for k in keys if k in held}
            if kept:
                part[section] = kept
    return part


def _keep_start_copy(folder: Path, cfg: dict) -> None:
    """Write the last known copy in `folder`. A failure is logged: neither a save nor a start fails over the copy."""
    data = json.dumps(_start_part(cfg), indent=2).encode("utf-8")
    try:
        _write(folder / START_COPY, lambda fh: fh.write(data))
    except OSError as e:
        import logging
        logging.getLogger("spoolwarden.config").warning(
            "the last known copy of the start settings was not written: %s", type(e).__name__)


def _last_known(own: Path) -> dict:
    """The newer of the two copies that reads (the save's in etc, this service's in `own`); {} when neither does."""
    found = []
    for f in (paths().etc / START_COPY, own / START_COPY):
        try:
            stored = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                found.append((f.stat().st_mtime_ns, _start_part(stored)))
        except (OSError, ValueError):
            continue
    return max(found, key=lambda x: x[0])[1] if found else {}


def load_last_known(own: Path | None = None) -> dict:
    """DEFAULTS with the last known copy of the start settings, for a check that must answer while the settings cannot be
    read; `own` as in `load_for_start`."""
    return _merge(DEFAULTS, _last_known(paths().state if own is None else own))


START_SHORT = threading.Event()   # set once a start had to do without the settings in the database
SETTINGS_RETRY_S = 15.0           # how often such a service tries to read them again


def when_settings_return(stop) -> threading.Event:
    """For a service that started short (START_SHORT): wait on a thread until the settings read again, then set the
    returned event and call `stop`, which ends the service for systemd to start it with all of its settings."""
    from . import datastore_mode
    back = threading.Event()

    def wait() -> None:
        while True:
            time.sleep(SETTINGS_RETRY_S)
            try:
                load()
            except Exception:  # noqa: BLE001 - whatever the read raises, the thread must go on waiting
                continue
            back.set()
            stop()
            return
    threading.Thread(target=wait, name="settings-return", daemon=True).start()
    return back


def load_for_start(own: Path | None = None) -> dict:
    """`load()` for a service's start; `own` is the folder the service may write (the state folder when not given).
    With the database away it starts on the bootstrap keys and the last known copy of what a start needs, so the
    process comes up and answers with its recovery action (design 10.1) instead of restarting over and over. The
    result is for the start only: `save` never reads the copy."""
    from . import datastore_mode, moved_store
    own = paths().state if own is None else own
    try:
        cfg = load()
    except (moved_store.Unreachable, datastore_mode.DatastoreRefused) as e:
        import logging
        logging.getLogger("spoolwarden.config").warning(
            "starting without the settings in the database: %s", type(e).__name__)
        START_SHORT.set()
        return load_short(own)
    if _in_database():
        _keep_start_copy(own, cfg)
    return cfg


def load_short(own: Path | None = None) -> dict:
    """The settings there are while the database does not give the rest: the bootstrap keys and the last known copy of
    what a start needs. It writes nothing; `own` as in `load_for_start`."""
    from . import datastore_mode
    boot = load_bootstrap()
    if datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG and not _load_files():
        from . import modules
        modules.native_settings(boot)       # lost files name no inventory: not a 0.7.x file that names Spoolman
    return _merge(boot, _last_known(paths().state if own is None else own))


def _load_files() -> dict:
    """What the settings files hold ({} when there is none): config.xml when it reads, else config.json; an error
    (ValueError) only when no form reads."""
    from .profiles import statexml

    xf = _xml_file()
    f = _file()
    xf_prefix = f"{xf} ("
    has_problem = any(x.startswith(xf_prefix) for x in statexml.problems())
    key = None
    if not has_problem:
        try:
            key = (os.fspath(xf), _stat_sig(xf), os.fspath(f), _stat_sig(f))
        except OSError:
            key = None
        if key is not None:
            with _LOAD_CACHE_LOCK:
                cached = _LOAD_CACHE.get(key)
            if cached is not None:
                return copy.deepcopy(cached)

    damaged = None
    try:
        stored = _read_xml(xf)
    except ValueError as e:
        stored, damaged = None, e       # damaged: config.json is read, and an error only when it fails too
    if stored is not None:
        result = _newer_json(stored, f)
    elif not f.exists():
        if damaged:
            raise damaged
        result = {}
    else:
        result = json.loads(f.read_text(encoding="utf-8"))

    if key is not None and damaged is None:
        with _LOAD_CACHE_LOCK:
            if key not in _LOAD_CACHE and len(_LOAD_CACHE) >= _LOAD_CACHE_MAX:
                _LOAD_CACHE.pop(next(iter(_LOAD_CACHE)))
            _LOAD_CACHE[key] = copy.deepcopy(result)
    return result


def load() -> dict:
    defaults = copy.deepcopy(DEFAULTS)
    defaults["server_name"] = socket.gethostname()
    return _merge(defaults, load_raw())


def _give_by_table(f: Path, fd: int) -> bool:
    """The owner (as root), group and mode perms.TABLE has for `f`, on the open temp file `fd` that becomes it; False
    when the table has no entry (a dev machine's own folder)."""
    from . import perms
    key = perms.key_of(f)
    if not perms.supported() or perms.lookup(key) is None:
        return False
    perms.apply(key, fd)
    return True


def _write(f: Path, write) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    # a name of its own (mkstemp, mode 0600 until the chmod below): two savers at once never write into one file
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=f.name + ".", suffix=".tmp")
    tmp = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as fh:
            write(fh)
            fh.flush()
            os.fsync(fh.fileno())
            given = _give_by_table(f, fh.fileno())     # root's save keeps the Hub's group (F-075)
        if not given:
            os.chmod(tmp, 0o640)
        grant_web_read(tmp)
        for attempt in range(6):
            try:
                os.replace(tmp, f)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.02 * (2 ** attempt))
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise
    cutoff = time.time() - 60
    for old in f.parent.glob(f"{f.name}.*.tmp"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


KEEP_UNREADABLE = 5       # copies of a set-aside file kept: `.unreadable` (newest), `.unreadable.1` ... `.unreadable.4`


def _parses_broken(xf: Path) -> bool:
    """True only when config.xml was read and really is broken; a read that fails with an OSError (EACCES, EIO) says
    nothing about the file, so it stays where it is (the statexml helper's rule)."""
    from .profiles import statexml
    try:
        data = xf.read_bytes()
    except OSError:
        return False
    try:
        statexml.loads(data, "config")
    except statexml.StateXmlError:
        return True
    return False


def _set_aside(xf: Path) -> None:
    """Keep config.xml as config.xml.unreadable; an earlier copy is renamed .1, .2, ... (five at most, the oldest
    beyond that is replaced), never deleted unseen by a plain overwrite of the newest."""
    names = [xf.with_name(xf.name + ".unreadable" + (f".{i}" if i else "")) for i in range(KEEP_UNREADABLE)]
    if names[-1].exists():
        names[-1].unlink()
    for i in range(KEEP_UNREADABLE - 1, 0, -1):
        if names[i - 1].exists():
            os.replace(names[i - 1], names[i])
    os.replace(xf, names[0])


_SAVE_LOCKS_GUARD = threading.Lock()
_SAVE_LOCKS: dict[Path, object] = {}


SAVE_LOCK = ".config-save.lock"     # in the settings folder: root's, shared by every saver (F-102)
LISTENER_LOCK = ".listener.lock"    # beside it, opened the same way: held by whoever changes the Klipper listener's printers


def _open_save_lock(path: Path):
    """The settings' save lock: in the settings folder, which only root writes (the root command line, the root
    helper and the job units all reach it; a /tmp name was anyone's to take and private to each unit), opened through
    the folder's descriptor (never a link or a hard link) and root's alone (perms.TABLE)."""
    from . import perms, safe_fs
    path.parent.mkdir(parents=True, exist_ok=True)
    if not safe_fs.supported():
        return open(path, "a+b")
    dfd = safe_fs.open_dir_of(path.parent)
    try:
        fd = safe_fs.open_file(dfd, path.name, os.O_RDWR | os.O_CREAT, 0o600, where=path)
    finally:
        os.close(dfd)
    try:
        if perms.supported() and perms.lookup(perms.key_of(path)) is not None:
            perms.apply(perms.key_of(path), fd)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "r+b")


def _save_lock(etc_dir: Path, name: str = SAVE_LOCK):
    from . import locks
    with _SAVE_LOCKS_GUARD:
        lock = _SAVE_LOCKS.get(etc_dir / name)
        if lock is None:
            lock = locks.ProcessLock(etc_dir / name, opener=_open_save_lock)
            _SAVE_LOCKS[etc_dir / name] = lock
        return lock


def editing(folder: Path | None = None):
    """Held around a read of the settings, a change and its `save`, so that of two changes at once none is lost.
    `folder`: the lock of a settings folder that is about to be put in place (a restore)."""
    return _save_lock(folder or _xml_file().parent)


def listener_change():
    """Held by moonraker_takeover from its read of the registry and the policy to the write of the new one. A lock of its
    own: the listener's restart is inside it, and savers of other settings do not wait for that."""
    return _save_lock(_xml_file().parent, LISTENER_LOCK)


def _lay(now: dict, before: dict, after: dict, ours: bool) -> None:
    """Put on `now` what `after` changes against `before`; with `ours` only where `now` still holds what `before` says."""
    for key in before.keys() | after.keys():
        had, has = key in before, key in after
        if had and has and before[key] == after[key]:
            continue
        old, new = before.get(key), after.get(key)
        if isinstance(new, dict) and isinstance(now.get(key), dict) and (not had or isinstance(old, dict)):
            _lay(now[key], old or {}, new, ours)
        elif ours and (key in now) != had or ours and had and now[key] != old:
            continue
        elif has:
            now[key] = copy.deepcopy(new)
        else:
            now.pop(key, None)


def with_changes(now: dict, before: dict, after: dict) -> dict:
    """`now` with the fields that `after` changed against `before`; every other field as it is in `now`."""
    out = copy.deepcopy(now)
    mods = after.get("modules")
    if isinstance(mods, dict) and isinstance(now.get("modules"), dict):
        # A Feature `before` did not name meant what `modules.enabled` says: writing that out is no change of ours.
        from . import modules
        on = modules.enabled(before)
        before = {**before, "modules": {**{name: name in on for name in mods}, **(before.get("modules") or {})}}
    _lay(out, before, after, False)
    return out


def save_changes(before: dict, after: dict, **kw) -> dict:
    """For a saver that read the settings (`before`) long before it saves (`after`): only what it changed is laid over
    the settings as stored now, so a change saved meanwhile stays. Returns what was saved."""
    with editing():
        cfg = with_changes(load(), before, after)
        save(cfg, **kw)
        return cfg


def put_back(written: dict, previous: dict) -> None:
    """Undo a save (`previous` -> `written`): the fields it changed, and only where they still hold what it wrote."""
    with editing():
        cfg = load_raw()
        _lay(cfg, written, previous, True)
        save(cfg)


def unused_file_keys() -> list[str]:
    """ENTERPRISE_PG: the database keys a settings file holds with another value than the one in effect, so an edit of
    the file that does nothing. [] in the file modes."""
    if not _in_database():
        return []
    held = split_bootstrap(load_files_raw())[1]
    if not held:
        return []
    used = load()
    out: list[str] = []
    for key, value in held.items():
        if isinstance(value, dict) and isinstance(used.get(key), dict):
            out += [f"{key}.{name}" for name, v in value.items() if used[key].get(name) != v]
        elif used.get(key) != value:
            out.append(key)
    return sorted(out)


# set by the setup helper while it saves an Enterprise switch-off: the page gives the SIEM notice afterwards, because
# the helper has no network
MODULE_NOTICE_BY_PAGE: contextvars.ContextVar[bool] = contextvars.ContextVar("module_notice_by_page", default=False)


def _audit_module_off(cfg: dict) -> None:
    """Switching the Enterprise module off while SIEM forwarding is on: the notice goes to the SIEM before the
    configuration is saved (afterwards nothing forwards). Every path that changes the modules saves through here.
    Settings that cannot be read give no notice: the save goes on, and sets the damaged file aside."""
    if MODULE_NOTICE_BY_PAGE.get():
        return
    try:
        before = load()
    except (ValueError, OSError):
        import logging
        logging.getLogger("spoolwarden.config").warning(
            "the settings could not be read before saving; no SIEM notice for a module change")
        return
    if not (before.get("modules") or {}).get("enterprise"):
        return                                     # Enterprise was already off: never open the database store
    try:
        from .enterprise.store import conninfo
        if not conninfo.database_xml_path().is_file():
            return                                 # no database configured: nothing forwards, and nothing is opened
        from .enterprise import policy as ent_policy
        pub = ent_policy.public_policy()
    except Exception:  # noqa: BLE001 - no reachable enterprise policy: nothing can be forwarding
        return
    if "siem_forwarding" not in pub.toggles_on:
        return
    try:
        from .enterprise import siem
        siem.notice_module_change(before, cfg)
    except Exception:  # noqa: BLE001 - a save never fails because the notice could not be given
        import logging
        logging.getLogger("spoolwarden.config").warning("SIEM notice for the module change failed", exc_info=True)


PRINT_ADMISSION_ANCHOR = ".print-management-admission-epoch"  # Local recovery epoch, never imported from a backup.
PRINT_MANAGEMENT_MARKER = ".print-management-enabled"  # Machine-local approval, excluded from backups.


def print_management_activation() -> bytes | None:
    """Only a completed local activation permits entry. A removal in progress is already fenced."""
    try:
        return (paths().etc / PRINT_MANAGEMENT_MARKER).read_bytes()
    except FileNotFoundError:
        return None


def _with_inventory_urls(cfg: dict, before: dict) -> dict:
    """`cfg` with `inventory_url` and `spoolman_url` holding one value (D10: 0.8.x writes both, so a rollback to 0.7.x
    reads its own key). The key that changed against the saved file wins; neither or both: `inventory_url`."""
    if "inventory_url" not in cfg and "spoolman_url" not in cfg:
        return cfg
    new, old = cfg.get("inventory_url"), cfg.get("spoolman_url")
    only_old_changed = old != before.get("spoolman_url") and new == before.get("inventory_url")
    value = old if (only_old_changed or new is None) else new
    return {**cfg, "inventory_url": value, "spoolman_url": value}


def save(cfg: dict, *, reconcile_print_policy: bool = False, from_helper: bool = False) -> None:
    """Both forms (the JSON form stays for one release, for `update --rollback`). ENTERPRISE_PG: the files keep the
    bootstrap keys only and the database the rest."""
    from .profiles import statexml
    xf = _xml_file()
    _refuse_during_move()
    in_database = _in_database()
    if (held := _ASKED.get()) is not None:
        held.clear()
    with _save_lock(xf.parent):
        # The root-owned marker survives damage to both settings files during managed operation.
        managed_marker = xf.parent / PRINT_MANAGEMENT_MARKER
        activation = print_management_activation()
        try:
            before = load_raw()
        except (ValueError, OSError) as e:
            if in_database and isinstance(e, OSError):
                raise               # a database that does not answer is not "no settings"
            if activation is not None and activation != b"release-approved\n":
                from .modules import ModuleError
                raise ModuleError("restore readable settings before changing a potentially managed installation") from None
            before = {}  # Without local activation, repaired settings cannot admit any production work.
        old_modules = before.get("modules") if isinstance(before, dict) else None
        new_modules = cfg.get("modules")
        old_managed = isinstance(old_modules, dict) and old_modules.get("print_management")
        new_managed = isinstance(new_modules, dict) and new_modules.get("print_management")
        next_record = None
        if activation is not None or old_managed or new_managed:
            from .plugins.print_management.service import next_approval
            next_record = next_approval(before, cfg, activation, reconcile=reconcile_print_policy,
                                        from_helper=from_helper)
        cfg = _with_inventory_urls(cfg, before if isinstance(before, dict) else {})
        _audit_module_off(cfg)
        if any(x.startswith(f"{xf} (") for x in statexml.problems()) and xf.exists() and _parses_broken(xf):
            _set_aside(xf)                  # never write over what could not be read (a passing read error keeps the file)
            statexml.clear_problem(xf)
        database = contextlib.nullcontext()
        if in_database:
            from . import moved_store
            from .enterprise.store.repos import intake_state_c
            database = moved_store.write()
        # config.json first, then config.xml with its hash: a stop in between leaves a hash that does not match, and the
        # next read takes the newer JSON
        try:
            with database as tx:        # the database commits after the files are written
                if tx is not None:
                    cfg, moved = split_bootstrap(cfg)
                    intake_state_c.save(tx, SETTINGS_DOCUMENT, moved)
                    _write(xf.parent / SPLIT_MARKER, lambda fh: fh.write(b"split\n"))     # before the files lose a key
                js = json.dumps(cfg, indent=2).encode("utf-8")
                if next_record is None and activation is not None and activation != b"release-approved\n":
                    _write(managed_marker, lambda fh: fh.write(b"release-approved\n"))
                _write(_file(), lambda fh: fh.write(js))
                _write(xf, lambda fh: fh.write(statexml.dumps("config", {**cfg, "json_sha256": hashlib.sha256(js).hexdigest()})))
                if next_record is not None and next_record != activation:
                    # Write approval last. A partial update leaves a mismatched pair fenced.
                    _write(managed_marker, lambda fh: fh.write(next_record))
                elif next_record is None and activation is not None:
                    managed_marker.unlink(missing_ok=True)
            if in_database:         # after the database committed
                _keep_start_copy(xf.parent, _merge(split_bootstrap(DEFAULTS)[1], moved))     # a default is what the start needs too
        finally:
            if held is not None:
                held.clear()        # the read of the old settings above filled it again
            _invalidate_load_cache()
            from .event_kinds import forget_contributed_kinds
            forget_contributed_kinds()      # a module may have been turned on or off, installed or removed
