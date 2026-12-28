"""Runtime context, process/service seams, and shared API/storage helpers for CLI commands."""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

import contextlib
import copy
import http.client
import json
import logging
import logging.handlers
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from .. import acl, apply, config, datastore_mode, demo, envnames, hostlayout, inventory_api_clients, modules, moved_store, output, pairing, secret_input, steps
from .. import status as status_rows
from ..core.constants import Timeouts
from ..spoolman import Spoolman
from . import common
from .common import (
    CLI_TOKEN,
    KEY_FILE,
    WEB_PASSPHRASE,
    GroupMissing,
    _SETUP_SENTENCE,
    _SETUP_WORDS,
    _ask,
    _err_line,
    _titles,
)

_invoked: list[str] = []


def services_for(on: frozenset[str]) -> tuple[str, ...]:
    """systemd services that must be active for the modules that are on."""
    out = []
    if "spoolman" in on:
        out.append("spoolman")
    if "server" in on:
        out.append("filament-kit")
    if "station" in on:
        out.append("filament-kit-station")
    return tuple(out)


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _no_systemd() -> bool:
    return envnames.env_for_old("FK_NO_SYSTEMD") == "1"


def _tty() -> bool:
    return apply._tty()


def _sudo_command(fallback: str = "sudo spoolwarden <command>") -> str:
    """The command that was run with ``sudo`` in front, or ``fallback`` when not recorded."""
    return "sudo spoolwarden " + shlex.join(_invoked) if _invoked else fallback


def _reads_files_only(cmd: str) -> bool:
    """The alert list works for an ordinary user while the Hub's data is in files, never once it is in the database."""
    from .. import datastore_mode
    return cmd == "alerts" and datastore_mode.read_mode().mode in (datastore_mode.HOME, datastore_mode.LEGACY_SPLIT)


def _hub_unreadable() -> bool:
    """Is this a Hub whose settings this user may not read (an ordinary user, without sudo)?"""
    if _no_systemd() or not hasattr(os, "geteuid") or os.geteuid() == 0:
        return False
    for name in ("config.xml", "config.json"):
        path = config.paths().etc / name
        try:
            path.stat()
        except PermissionError:
            return True
        except OSError:
            continue
        if not os.access(path, os.R_OK):
            return True
    return False


def _require_root() -> bool:
    """False (with error and Fix line) when not root; checked before anything is saved."""
    if not _no_systemd() and hasattr(os, "geteuid") and os.geteuid() != 0:
        output.need_sudo(_sudo_command("sudo spoolwarden modules <command>"))
        return False
    return True


def _restart_service() -> bool:
    if _no_systemd():
        return True
    try:
        res = subprocess.run(["systemctl", "restart", "filament-kit"], check=False,
                             timeout=hostlayout.UNIT_START_TIMEOUT_S)
    except subprocess.TimeoutExpired:       # the setting is saved and systemd goes on with the restart
        output.error(hostlayout.still_starting(hostlayout.HUB_UNIT))
        return False
    except (OSError, subprocess.SubprocessError) as e:
        output.error(f"could not restart Spoolwarden: {e}")
        return False
    if res.returncode != 0:
        output.error(f"could not restart Spoolwarden (exit {res.returncode}).")
        return False
    return True


def _cli_actor(args=None) -> str:
    """Honor SPOOLWARDEN_ACTOR (or the old FILAMENT_KIT_ACTOR) when a Hub-page job or scheduled timer runs a CLI
    command (D8)."""
    if args is not None and getattr(args, "scheduled", False):
        return "hub"
    actor = envnames.env_for_old("FILAMENT_KIT_ACTOR", "")
    return actor if actor in ("page", "cli", "hub") else "cli"


def _confirm(question: str, doing: str, *, yes: bool, word: str | None = None, ask=None) -> int | None:
    """None to proceed, else exit code (5 after no, 2 with no terminal and no --yes)."""
    return output.confirm(
        question, yes=yes, doing=doing, rerun=_sudo_command("sudo spoolwarden <command>") + " --yes", word=word, ask=ask
    )


def _tty_confirm(text: str) -> bool:
    """Ask a terminal-only yes/no question using _ask."""
    if not _tty():
        return False
    ans = common._ask(text)
    return bool(ans) and ans.strip().lower() in ("y", "yes")


def _default_client(key: str):
    demo.stop()
    import anthropic
    return anthropic.Anthropic(api_key=key, timeout=Timeouts.HTTP_DEFAULT, max_retries=0)


def _default_manager(serial: str):
    from ..bridge.connection import Manager
    return Manager(only={serial})


def _default_spoolman() -> Spoolman:
    return configured_client(config.load(), default=Spoolman)


def _reads_today() -> int:
    from ..intake import reads_today
    return reads_today(config.paths().state / "reads.json")


class _BusyAnswer(tuple):
    """`_api_answers`' (False, url) of a Hub that said its database is busy: equal to the plain pair."""

    busy = True     # what `status` asks; the other caller takes it for no answer, as before


def _says_busy(answer: urllib.error.HTTPError) -> bool:
    """A 503 that is the Hub's own "busy, try again shortly"."""
    from ..enterprise.store.errors import BUSY_REASONS

    if answer.code != 503:
        return False
    try:
        said = json.loads(answer.read(4096))
        return said["error"] == "ent_db_unavailable" and said["reason"] in BUSY_REASONS
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        return False


def _api_answers(port: int) -> tuple[bool, str]:
    url = f"https://127.0.0.1:{port}/api/info"
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)     # loads no CA store: nothing is checked against one
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # local self-check of our own self-signed cert
    try:
        with urllib.request.urlopen(url, timeout=Timeouts.HTTP_SHORT, context=ctx) as r:
            return r.status == 200, url
    except urllib.error.HTTPError as e:
        with e:
            return _BusyAnswer((False, url)) if _says_busy(e) else (False, url)
    except (OSError, ValueError, http.client.HTTPException):
        return False, url


def _hardware_lines() -> bool:
    return status_rows.print_rows(status_rows.hardware_rows())


def _library_status_lines() -> None:
    status_rows.print_rows(status_rows.library_rows())


def _web_health(port: int) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
            body = r.read().decode(errors="replace").strip()
        return body == "ok", body or "empty answer"
    except (OSError, http.client.HTTPException) as e:
        return False, str(e)


def _server_api():
    """The running kit server's API, when it answers, else None."""
    try:
        port = int(config.load_bootstrap().get("port", 8710))
    except (OSError, ValueError, TypeError):
        return None
    if not _api_answers(port)[0]:
        return None
    from ..web import slots
    return slots.KitApi(f"https://127.0.0.1:{port}", token_file=config.paths().state / CLI_TOKEN, device=slots.CLI_DEVICE)


def _families() -> frozenset:
    on = modules.enabled(config.load())
    base = {f for m, f in (("printers", "bambu"), ("klipper", "klipper")) if m in on}
    return frozenset(base | _extension_families())


def _extension_families() -> set:
    """The families, besides Bambu and Klipper, of the printers the registry holds: an extension's providers live in
    the Hub's process, not the CLI's, but its printers are in the registry for both."""
    from ..bridge import registry
    return {p.family for p in registry.load().values() if p.family and p.family not in ("bambu", "klipper")}


class _Hub:
    """In-process adapter for the Hub page's printer routes and status views."""

    def __init__(self, api=None):
        self.api = api
        self._views: dict | None = None
        self._page = None

    def _read(self) -> dict:
        if self._views is None:
            self._views = {}
            if self.api is not None:
                from ..web.slots import SlotError
                try:
                    self._views = {v["id"]: v for v in self.api.get("/api/printers")["printers"]}
                except (AttributeError, SlotError, KeyError, TypeError):
                    self.api = None
        return self._views

    @property
    def up(self) -> bool:
        self._read()
        return self.api is not None

    def view(self, serial: str) -> dict | None:
        return self._read().get(serial)

    def state(self, serial: str) -> str:
        views = self._read()
        return "unknown" if self.api is None else (views[serial]["state"] if serial in views else "offline")

    def sync(self) -> None:
        """The Hub's manager sees a change in the registry at its next round."""

    def slots(self, serial: str) -> list | None:
        if self.api is None:
            return None
        from ..web.slots import SlotError
        try:
            return self.api.get(f"/api/printers/{serial}")["status"]["ams"]
        except (AttributeError, SlotError, KeyError, TypeError):
            return None

    def reused(self, serial: str) -> list:
        """The slots whose spool number another spool had before, as the Hub asks about them."""
        if self.api is None:
            return []
        from ..web.slots import SlotError
        try:
            return self.api.get(f"/api/printers/{serial}")["status"].get("reused") or []
        except (AttributeError, SlotError, KeyError, TypeError):
            return []

    def rows(self) -> list[dict]:
        from ..setup_page import SetupPage
        return SetupPage._printer_rows(SimpleNamespace(families=_families(), printers=self, mapper=None))

    @property
    def page(self):
        if self._page is None:
            from ..setup_page import SetupPage
            page = SetupPage(self, families=_families())
            page.guard = lambda fn, write=False, raw=False: fn
            page.audit = lambda request, what: None
            page._gap = lambda: None
            self._page = page
        return self._page

    def route(self, path: str, method: str = "POST"):
        from ..setup_console import printers_tab
        return next(fn for p, fn, m in printers_tab.routes(self.page) if (p, m) == (path, method))

    def call(self, handler, serial: str | None = None, body: dict | None = None) -> tuple:
        import asyncio
        from ..setup_page import Refused
        request = SimpleNamespace(path_params={"serial": serial} if serial else {}, headers={}, client=None)
        try:
            return asyncio.run(handler(request, body or {})), None
        except Refused as e:
            return None, self.refused(e)

    @staticmethod
    def refused(e) -> int:
        module = re.fullmatch(r"the (\w+) module is off on this server", e.message)
        output.error(e.message, cmd=f"sudo spoolwarden features on {module.group(1)}" if module else None)
        return output.USAGE if e.status in (400, 404) else output.FAILED


def _hub() -> _Hub:
    return _Hub(_server_api())


def _page_call():
    """In-process caller for the Hub page's device routes without a bearer token."""
    import asyncio
    from ..setup_console import device_tab
    from ..setup_page import Refused
    from ..web.slots import SlotError

    page = _hub().page
    routes = [
        (m, re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", p.lstrip("/")) + "$"), fn)
        for p, fn, m in device_tab.routes(page)
    ]

    def call(method: str, path: str, body: dict | None = None) -> dict:
        for m, rx, fn in routes:
            match = rx.fullmatch(path) if m == method else None
            if match:
                req = SimpleNamespace(path_params=match.groupdict(), headers={}, client=None)
                try:
                    return asyncio.run(fn(req, body or {}))
                except Refused as e:
                    code = e.extra.get("code") or "refused"
                    raise SlotError(e.message, http=e.status, code=code, body={"error": code, "message": e.message}) from e
        raise SlotError(f"unknown route: {method} {path}", http=404, code="not_found")

    return call


def _hub_catalogue() -> dict:
    """The Hub page's string catalogue (shared_static/strings.js), read without the web extra."""
    text = (Path(__file__).resolve().parent.parent / "shared_static" / "strings.js").read_text(encoding="utf-8")
    return json.loads(re.sub(r",\s*}$", "}", text[text.index("{"):text.rindex("}") + 1]))


def _hub_place(cell: str) -> str:
    cat = _hub_catalogue()
    return re.sub(r"\{(\w+)\}", lambda m: cat[m.group(1)], cell)


def _journal_address() -> str | None:
    return "/dev/log" if hasattr(socket, "AF_UNIX") and os.path.exists("/dev/log") else None


def _log_to_journal() -> None:
    app_log = logging.getLogger("spoolwarden")
    if any(getattr(h, "_filament_kit_journal", False) for h in app_log.handlers):
        return
    address = _journal_address()
    if address is None:
        return
    try:
        handler = logging.handlers.SysLogHandler(address=address)
    except OSError:
        return
    handler.ident = "spoolwarden: "
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    handler._filament_kit_journal = True
    app_log.addHandler(handler)
    app_log.setLevel(logging.INFO)


def _hub_audit(what: str) -> None:
    from ..setup_page import SetupPage
    _log_to_journal()
    SetupPage.audit(SetupPage, SimpleNamespace(client=None), what)


def _key_in_database() -> bool:
    """True when the Anthropic key is in the database; else the file's guard, as before."""
    if moved_store.in_database("S08"):
        return True
    datastore_mode.guard_store("S08", config.paths().etc / KEY_FILE)
    return False


def _key_db():
    from ..enterprise.store.repos import intake_state_c   # lazily: the database packages are not always installed
    return intake_state_c


def read_key() -> str:
    """The stored Anthropic key, "" when there is none. In the database, `Unreachable` (an OSError) when it does not
    answer."""
    if _key_in_database():
        with moved_store.reading() as tx:
            return (_key_db().secret(tx, "S08") or "").strip()
    try:
        return (config.paths().etc / KEY_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def key_stored() -> bool:
    """ENTERPRISE_PG: a key is stored. It is not opened. `Unreachable` when the database does not answer."""
    with moved_store.reading() as tx:
        return _key_db().has_secret(tx, "S08")


def check_key(client_factory=None) -> tuple[bool, str]:
    """(ok, text) for the stored Anthropic key; never includes the key."""
    if demo.is_on():
        return False, demo.NOT_IN_DEMO
    try:
        key = read_key()
    except OSError:
        return False, "Anthropic key not read: the database does not answer"
    except ValueError:      # stored, but it does not open (a wrong or missing master key)
        return False, "Anthropic key not read: the stored key cannot be opened"
    if not key:
        return False, f"Anthropic key missing ({config.paths().etc / KEY_FILE})"
    try:
        (client_factory or _default_client)(key).models.list()
        return True, "Anthropic key accepted"
    except Exception as e:  # noqa: BLE001
        msg = str(e).replace(key, "***")
        return False, f"Anthropic key not accepted or API unreachable: {msg}"


def remove_key() -> bool:
    """Remove the stored Anthropic key (root); False when there was none."""
    dest = config.paths().etc / KEY_FILE
    if _key_in_database():
        with moved_store.write() as tx:
            return _key_db().delete_secret(tx, "S08")
    try:
        dest.unlink()
        return True
    except FileNotFoundError:
        return False


def write_key(key: str) -> Path:
    dest = config.paths().etc / KEY_FILE
    if _key_in_database():
        with moved_store.write() as tx:
            _key_db().set_secret(tx, "S08", key.strip())
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    data = (key.strip() + "\n").encode("utf-8")
    try:
        if os.name == "nt":
            tmp.write_bytes(data)
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
            with os.fdopen(fd, "wb") as fh:
                if not config._give_by_table(dest, fh.fileno()):
                    os.fchmod(fh.fileno(), 0o640)
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if os.geteuid() == 0:
                try:
                    shutil.chown(tmp, group="filament-kit")
                except (LookupError, OSError):
                    pass
        config.grant_web_read(tmp)
        datastore_mode.guard_store("S08", dest)
        os.replace(tmp, dest)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise
    return dest


def write_passphrase(text: str) -> Path:
    """Store the web passphrase as a salted scrypt hash, root:filament-kit 640."""
    from ..web import auth
    hashed = auth.hash_passphrase(text)
    dest = config.paths().etc / WEB_PASSPHRASE
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(hashed + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            config._give_by_table(dest, fh.fileno())
        os.chmod(tmp, 0o640)
        try:
            shutil.chown(tmp, user="root", group=hostlayout.HUB_GROUP)
        except (LookupError, OSError) as e:
            tmp.unlink(missing_ok=True)
            raise GroupMissing(f"cannot give {dest} to the {hostlayout.HUB_GROUP} group ({e})") from None
        config.grant_web_read(tmp)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def _remember_network_lkg() -> None:
    if not datastore_mode.enterprise_auth_forced() and "enterprise" not in modules.enabled(config.load()):
        return
    from ..enterprise import policy
    try:
        pol = policy.load_policy(apply_break_glass=False)
    except Exception as e:  # noqa: BLE001
        output.note(
            f"The last known Enterprise network policy was not written ({type(e).__name__}); "
            "the next policy save or modules apply writes it."
        )
        return
    policy.remember_network_policy(pol)


def _plan_after_migration() -> tuple[dict, list]:
    """The saved settings and `apply.plan` of them. In ENTERPRISE_PG both read the database, and a program newer than the
    schema is refused until the update's migration ran: the mode alone says to run it first, whatever the settings in
    the files say. A database that stays away raises."""
    try:
        cfg = config.load()
        return cfg, apply.plan(cfg)
    except moved_store.Unreachable:
        if datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG:
            raise
    print("The database could not be read: it is started and brought up to this version first.")
    with datastore_mode.keeping_handed_lock():    # the whole apply that follows takes the updater's lock again
        apply.execute([apply.Action("datastore_record"), apply.Action("enterprise_db_prep"),
                       apply.Action("enterprise_db", "on")])
    cfg = config.load()
    return cfg, apply.plan(cfg)


@acl.persons_apply()
def _run_apply(*, pairing: bool = True) -> int:
    """Plan, execute and finish for the saved config."""
    from .. import datastore_mode
    mine = datastore_mode.claim_switch_on()    # the page's mark: held by this run and ended however it ends
    rc = 1
    try:
        rc = _apply_saved(pairing=pairing)
    finally:
        if mine:
            datastore_mode.end_switch_on(rc == 0)
    return rc


def _apply_saved(*, pairing: bool) -> int:
    if not _require_root():
        return output.NEEDS_SUDO
    from .. import datastore_mode, enterprise_removal
    unsettled = enterprise_removal.settle()    # first: nothing is planned over an unfinished Enterprise removal
    if unsettled:
        _err_line(unsettled)
        return 1
    from ..apply import packages
    if packages.left_open(packages.mark_path()):    # before anything is read through a package that was cut in two
        try:
            packages.repair()
        except apply.ApplyError as e:
            _err_line(str(e))
            return 1
    from ..enterprise.store import trail_word
    if trail_word.switch_on_asked():    # the word for a switch on that stopped, from the page or the command line
        modules.save_enterprise(True)
    try:
        cfg, actions = _plan_after_migration()
    except (modules.ModuleError, apply.ApplyError) as e:
        _err_line(str(e))
        return 1
    except (moved_store.Unreachable, inventory_api_clients.ClientsError) as e:
        _err_line(f"The setup could not be read from the database: {e}")
        return 1
    on = modules.enabled(cfg)
    if "enterprise" not in on:
        state = datastore_mode.read_mode()
        if modules.enterprise_disable_blocked(state):
            if state.mode == datastore_mode.ENTERPRISE_PG:
                output.note("Warning: Enterprise is off in the saved settings. PostgreSQL remains the active database. "
                            "Use the uninstall flow to turn Enterprise off after the move to PostgreSQL.")
            else:
                output.note("Warning: Enterprise is off in the saved settings. Skipping database shutdown "
                            f"({state.reason}). {state.action}")
            actions = [a for a in actions if not (a.kind == "enterprise_db" and a.arg == "off")]
    print(f"Setup: {_SETUP_WORDS[modules.mode_of(on)]} ({_titles(n for n in modules.MODULES if n in on)}).")
    for a in actions:
        if a.kind == "install_file" and a.arg[0] == apply.DROPIN:
            allow = next(ln for ln in a.arg[1].splitlines() if ln.startswith("IPAddressAllow="))
            print(f"Weigh Station answers at: {allow.split('=', 1)[1]}")
    job = steps.Steps(len(apply.step_names(actions)) + 1)
    try:
        with output.wait("Applying the changes…", programs=True):
            apply.execute(actions, step=job.next)
    except apply.ApplyError as e:
        _err_line(str(e))
        return 1
    job.next("Checking that everything answers")
    try:
        apply.finish(cfg, pairing=pairing)
    except apply.ApplyError as e:
        _err_line(str(e))
        return 1
    _remember_network_lkg()
    try:
        from .. import inventory_migration, update_migration, updates

        # only the update's cutover leaves a pending report (one caller, pinned by a test), so this mark is the update's
        if inventory_migration.write_missing_report():  # a cut between the update's save and its report write (F-07-2):
            updates._write_state(**{updates.MIGRATED: update_migration.FROM_VERSION})  # `finish` did not run either
        # a repair of a switch that was saved but not finished (the line the failed update prints): the updater's record of
        # the failed install is stale now that the version it names runs on the built-in inventory, and `finish` did not run;
        # only the cutover's report marks that (an ordinary updater install onto a native Hub has the same state and no report)
        done = updates._read_state()
        if (done.get("failed") and done.get("failed") == updates.current_version() and cfg.get("inventory_backend") == "native"
                and inventory_migration.report_path().exists()):
            updates._write_state(previous=None, failed=None, **{updates.MIGRATED: update_migration.FROM_VERSION})
    except (OSError, ValueError, ImportError):
        pass
    with contextlib.suppress(OSError, ValueError, ImportError):
        from .. import updates

        # the run that mended a half-written program, or an install by hand (get.sh) of the version whose update failed,
        # ends what that one left recorded: `status` is clean. An updater's own install keeps its record (D-B1)
        if "1" in (envnames.env_for_old("FK_REPAIR"), envnames.env_for_old("FK_HAND_INSTALL")) and updates.cut_short():
            updates._write_state(failed=None, last_ok_at=time.time())
    return 0


def _plan_error(cfg: dict, saved: dict | None = None) -> str | None:
    try:
        modules.check_enterprise_disable(cfg, saved)
        apply.plan(cfg)
    except modules.ModuleError as e:
        return str(e)
    except (moved_store.Unreachable, inventory_api_clients.ClientsError) as e:
        return (f"The setup could not be read from the database: {e}. After an update, run "
                "`sudo spoolwarden modules apply` first.")
    return None


def _key_error(cfg: dict, before: dict) -> str | None:
    """Why switching Enterprise on is refused for want of the master key, asked before the switch is saved."""
    if "enterprise" not in modules.enabled(cfg) - modules.enabled(before):
        return None
    try:
        apply.require_key_before_change()
    except apply.ApplyError as e:
        return str(e)
    return None


def _save_and_apply(cfg: dict, notes=(), *, before: dict) -> int:
    """`before` is `cfg` as it was read: only what differs is saved, over the settings as they are now."""
    err = _key_error(cfg, before)
    if err:
        _err_line(f"{err}\nNothing was changed.")
        return 1
    with config.editing():
        cfg = config.with_changes(config.load(), before, cfg)
        err = _plan_error(cfg)
        if err:
            _err_line(f"{err}\nNothing was changed.")
            return 1
        for note in notes:
            print(note)
        config.save(cfg)
    return _run_apply(pairing=False)


def _apply_selection(cfg: dict, on, *, ask=None) -> str | None:
    """Set the module set of ``cfg`` (in place) to ``on`` with station link rules."""
    old = modules.enabled(cfg)
    new = copy.deepcopy(cfg)
    new["modules"] = modules.module_map(on, cfg)
    if not {"server", "station"} <= set(on):
        modules.drop_local_station_link(new)
    if "station" in on and "station" not in old and "server" in on:
        st = new.setdefault("station", {})
        st["allow"] = ["127.0.0.1"]
        st["url"] = "http://127.0.0.1:5003"
    got = modules.collect_settings(on, new, ask or common._ask)
    if got is None:
        return "a setting was left blank; unchanged"
    for key, value in got.items():
        modules.set_setting(new, key, value)
    try:
        modules.validate(new)
    except modules.ModuleError as e:
        return str(e)
    cfg.clear()
    cfg.update(new)
    return None
