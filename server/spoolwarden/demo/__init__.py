"""Demo mode: the whole product on made-up data with pretend printers.

The demo is on while `<state>/demo/demo.xml` exists. Everything the demo makes lives in `<state>/demo/` (the inventory,
the events, the usage log, the storage locations, Recently added: `recorded(name)` is the path of one of them), and
leaving deletes that folder, so the Hub is the empty Hub it was. Nothing the demo does reaches a printer or Spoolman
or the outside: the pieces that would answer `NotInDemo` (message "Not in the demo.") through `stop()`.

Pieces: `inventory` (the demo's Spoolman, which `inventory_client.InventoryClient` calls while the demo is on), `printers` (the
pretend printers and the scripted alert), `routes` (the route list mounts). The sample set is `sample.xml`
(docs/the example-data rules, "Workshop hub": 64 spools of 23 filaments, three printers and one found).
No JSON is stored.
"""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

import contextlib
import contextvars
import os
import secrets
import stat
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from .. import config, safe_fs
from ..station.page import say

FOLDER = "demo"
MARKER = "demo.xml"
VERSION = "1"
NOT_EMPTY = "The demo is for an empty Hub. This Hub has real data."
NOT_IN_DEMO = "Not in the demo."
CANNOT_TELL = "Cannot tell whether this Hub is empty: Spoolman cannot be reached. Start Spoolman, then try again."
NO_CAMERA = "No camera in the demo."
NOT_MOUNTABLE = say("demo_not_mountable")
DISABLED_IN_ENTERPRISE = say("demo_disabled_in_enterprise")
NOT_IN_DEMO_CODE = "in_demo"            # the code of a stop (409); "not_in_demo" is the leave route's: the demo is off
SAMPLE = Path(__file__).with_name("sample.xml")
# Whether the demo may be switched on: `start()` refuses (`NotMountable`) while this is False. Set True only when the seal test's leak lists (`server/tests/test_demo_sealed.py`)
# are all empty: `test_the_demo_is_not_mountable_while_a_leak_list_is_not_empty` fails otherwise.
# True only in the commit that proves the remaining parts of the demo's stops (event stream, pairing, profiles routes, routes
# with real bodies, a Manager started before the demo, root helper/systemd paths, the CLI beyond three stops): Bug-bash 1 owns that proof.
MOUNTABLE = False


class DemoError(Exception):
    """A demo request the Hub refuses: `code` and the sentence (`message`) go into `{"error": code, "message": ...}`."""

    code = "demo"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class NotEmpty(DemoError):
    code = "not_empty"

    def __init__(self):
        super().__init__(NOT_EMPTY)


class CannotTell(DemoError):
    """Spoolman does not answer, so whether the Hub holds spools is not known: the demo does not start."""

    code = "cannot_tell_if_empty"

    def __init__(self):
        super().__init__(CANNOT_TELL)


class NotInDemo(DemoError):
    """What a stop raises: an outside reach the demo does not make."""

    code = NOT_IN_DEMO_CODE

    def __init__(self):
        super().__init__(NOT_IN_DEMO)


class NotMountable(DemoError):
    """`start()` while `MOUNTABLE` is False: this version cannot switch the demo on (the seal is not complete)."""

    code = "not_mountable"

    def __init__(self):
        super().__init__(NOT_MOUNTABLE)


class NotDemo(DemoError):
    """`demo off` / leave while the demo is off."""

    code = "not_in_demo"

    def __init__(self):
        super().__init__("The demo is not on.")


class DisabledInEnterprise(DemoError):
    """`start()` while the Enterprise module is enabled (refused with 409 demo_disabled_in_enterprise)."""

    code = "demo_disabled_in_enterprise"

    def __init__(self):
        super().__init__(DISABLED_IN_ENTERPRISE)


def _enterprise_enabled() -> bool:
    from .. import modules
    return "enterprise" in modules.enabled(config.load())


def folder() -> Path:
    return config.paths().state / FOLDER


def is_on() -> bool:
    """True while the demo's marker file is there. A link is no marker (nothing is followed)."""
    try:
        m = folder() / MARKER
        return safe_fs.is_file(m)                  # lstat: a link is no regular file
    except OSError:
        return False


def recorded(name: str) -> Path:
    """The path of something the Hub records, inside the demo's folder (`events`, `usage`, `locations.xml` ...).
    Callers use it instead of `<state>/<name>` while `is_on()`; the parent folder is made."""
    p = folder() / name
    safe_fs.makedirs(p.parent)      # as root each folder made through its parent's descriptor, never a link (P1)
    return p


# The root helper and the root command line decide on the demo once, before anything else, and then read and write
# only the real places: the marker lives in the service user's state folder, so a marker that appears in the middle of a
# root decision must not move a trust read (sessions, seals, users, policy, the break-glass switch) to a folder that
# user writes (F-002).
_REAL_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar("demo_real_only", default=False)


@contextlib.contextmanager
def real_paths():
    """Inside this block `where` gives the real place whatever the marker says."""
    tok = _REAL_ONLY.set(True)
    try:
        yield
    finally:
        _REAL_ONLY.reset(tok)


def where(real: Path, name: str) -> Path:
    """`real` normally; the demo's own place for `name` while the demo is on. The one line a recorder needs."""
    return recorded(name) if not _REAL_ONLY.get() and is_on() else real


def _give_to_state_owner(root: Path) -> None:
    """As root (the command line), the demo's folder and files belong to the owner of the state folder, so the Hub's
    service can write them; nothing is followed through a link."""
    if getattr(os, "geteuid", lambda: -1)() != 0:
        return
    st = safe_fs.lstat(root.parent)
    if st is None:
        return
    for p in _tree(root):
        try:                        # through descriptors from the state folder: a name swapped for a link is refused (P1)
            safe_fs.chown(p, st.st_uid, st.st_gid)
        except (safe_fs.Refused, FileNotFoundError):
            pass


def _tree(d: Path):
    """`d`, its folders and regular files (links and anything else left out), listed through safe_fs."""
    yield d
    try:
        names = safe_fs.listdir(d)
    except OSError:
        return
    for n in sorted(names):
        st = safe_fs.lstat(d / n)
        if st is None:
            continue
        if stat.S_ISDIR(st.st_mode):
            yield from _tree(d / n)
        elif stat.S_ISREG(st.st_mode):
            yield d / n


def stop() -> None:
    """The stop: call where the Hub would reach outside (a printer, Spoolman, the Label Reader's cloud, GitHub, a
    push, a backup, a flash, the root helper). Raises `NotInDemo` while the demo is on; nothing otherwise."""
    if is_on():
        raise NotInDemo()


def refusal(e: DemoError) -> dict:
    return {"error": e.code, "message": e.message}


def state() -> dict:
    """What the demo adds to `GET /api/info`, `GET /api/hub` and the page's state."""
    return {"demo": is_on()}


def available(on, *, page_route: bool, inventory=None, registry_load=None) -> bool:
    """The page's `demo_available`: "Try the demo" would work from the setup page now. Its route (`POST
    /setup/api/demo`) is mounted (`page_route`), this version can mount the demo (`MOUNTABLE`), Enterprise is off
    (`DisabledInEnterprise`) and the Hub is empty (`NotEmpty`; one that cannot tell counts as not empty), or the demo
    is on already. The emptiness read (inventory, printers) is made only when the rest holds."""
    if not (page_route and MOUNTABLE) or "enterprise" in on:
        return False
    if is_on():
        return True
    try:
        return real_data(inventory, registry_load) is None
    except CannotTell:
        return False


def _now(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone().isoformat(timespec="seconds")


def real_data(spoolman=None, registry_load=None) -> str | None:
    """Why the Hub is not empty ("spools" or "printers"), None when it has no spool and no printer. A Spoolman that
    cannot be reached is not an empty Hub: `CannotTell`, as is one that answers with an error it is not known to be
    empty ("spools"). A found printer nobody added is not a printer yet."""
    from ..bridge import registry
    from ..inventory_client import InventoryClient, InventoryError
    from ..inventory_port import inventory_provider
    try:
        if any(p.configured for p in (registry_load or registry.load)().values()):
            return "printers"
    except registry.RegistryError:
        return "printers"
    try:
        sm = spoolman if spoolman is not None else configured_client(config.load(), timeout=5, default=InventoryClient)
        if inventory_provider(sm).list_spools(archived=True):
            return "spools"
    except InventoryError as e:
        if e.status is not None:
            return "spools"
        raise CannotTell() from None
    except ValueError:      # the inventory changed during the read: it cannot be told
        raise CannotTell() from None
    return None


def _demo_lock():
    from .. import locks
    return locks.ProcessLock(lambda: config.paths().etc / LOCK_FILE, opener=_open_demo_lock)


LOCK_FILE = "demo.lock"      # in the settings folder: root's (perms.TABLE root:filament-kit 0640), never /tmp (X-a-06)


def _open_demo_lock(path: Path):
    """The demo's lock: in the settings folder, which only root writes, opened through safe_fs (never a link, a FIFO or
    a hard-linked file). Root makes it and gives it its table entry; the kit server, which may not write there, opens
    the one root made read-only (flock works on a read-only descriptor). `modules apply` makes it."""
    import errno
    from .. import config as _config
    try:
        fd = safe_fs.open_path(path, os.O_RDWR | os.O_CREAT, 0o640)
    except PermissionError:
        fd = None
    except OSError as e:
        if e.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        fd = None
    if fd is None:
        fd = safe_fs.open_path(path, os.O_RDONLY)
    else:
        try:
            _config._give_by_table(path, fd)
        except BaseException:
            os.close(fd)
            raise
    return os.fdopen(fd, "rb")


def start(now: datetime | None = None, *, spoolman=None, registry_load=None) -> dict:
    """Switch the demo on: only on an empty Hub (`NotEmpty` otherwise). Refused while Enterprise is enabled
    (`DisabledInEnterprise`). Already on is a plain yes. `NotMountable` while `MOUNTABLE` is False. Makes the demo's
    folder with its inventory (the sample's) and the marker; returns `{demo: True}`."""
    with _demo_lock():
        if _enterprise_enabled():
            raise DisabledInEnterprise()
        if is_on():
            return {"demo": True}
        if not MOUNTABLE:                            # nothing is made or written: the seal is not complete in this version
            raise NotMountable()
        if real_data(spoolman, registry_load) is not None:
            raise NotEmpty()
        from . import inventory
        d = folder()
        safe_fs.makedirs(d)
        inventory.seed(d / inventory.FILE)
        from . import printers
        printers.seed_usage(now)
        printers.rearm_all()
        root = ET.Element("demo", version=VERSION, started=_now(now), inventory_generation=secrets.token_hex(32))
        tmp = d / f"{MARKER}.{secrets.token_hex(6)}.tmp"
        fd = safe_fs.open_path(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            with os.fdopen(fd, "wb") as fh:
                ET.ElementTree(root).write(fh, encoding="utf-8", xml_declaration=True)
                fh.flush()
                os.fsync(fh.fileno())
                if hasattr(os, "fchmod"):             # restore the requested mode after the POSIX umask
                    os.fchmod(fh.fileno(), 0o644)
            _give_to_state_owner(d)
            safe_fs.rename(tmp, d / MARKER)              # the marker comes last: a half-made folder is not a demo
        except BaseException:
            safe_fs.unlink(tmp, missing_ok=True)
            raise
        _give_to_state_owner(d)
        printers.switched()                          # a real printer family started before this closes its connections now
        return {"demo": True}


def leave() -> dict:
    """Leave the demo: delete its folder. `NotDemo` when it is off. The Hub is as it was: empty."""
    with _demo_lock():
        if not is_on():
            raise NotDemo()
        d = folder()
        from .. import events                        # not at the top: events.py imports this module
        try:                                         # the real log goes on above every id the demo gave: no cursor skips
            high = events.EventStore(d / "events").last_id()
            if high:
                events.EventStore(config.paths().state / "events").carry(high)
        except (OSError, events.EventError):
            pass
        safe_fs.unlink(d / MARKER, missing_ok=True)  # off first, so a half-deleted folder is no demo
        safe_fs.rmtree(d)
        from . import printers
        printers.switched()                          # and opens them again for the real registry
        return {"demo": False}


def inventory_generation():
    """A read-only seed for this demo instance; older markers carry its original start timestamp."""
    from ..bridge import xmlfile
    root = xmlfile.fromstring(safe_fs.read_bytes(folder() / MARKER))
    generation = root.get("inventory_generation") or root.get("started")
    if not generation:
        raise ValueError("Demo generation unavailable")
    return generation


def started() -> str | None:
    from ..bridge import xmlfile          # not at the top: events.py imports this module and must not need defusedxml
    try:
        root = xmlfile.fromstring(safe_fs.read_bytes(folder() / MARKER))
        return root.get("started")
    except Exception:  # noqa: BLE001 - no marker, or one that cannot be read: no time to show
        return None
