"""System, feature/mode, job, journal, port, report, and trusted-device helper ops."""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time

from spoolwarden import config, datastore_mode, hostlayout, modules, setup_code, trusted
from spoolwarden.backup import policy as backup_policy
from spoolwarden.core.plugins import AccessRule, OpSpec

from .access import TRUST_OFF, _CODE_GRANT_TTL_S, _code_grant_admin_level
from .protocol import Refused, _n_flag, _n_int, _n_list, _n_obj, _n_port, _n_raw, _n_text, _text
from . import _jobs, server
from .server import JOBS, JOURNAL_LINES, JOURNAL_MAX
from .tx import (
    _break_glass_active,
    _emit_settings_changed,
    _helper_write_tx,
    _incomplete,
    _is_enterprise_request,
    _pg_get_toggles,
    _repos,
    _sha256_bytes,
)

log = logging.getLogger(__name__)
JOURNAL_SECONDS = 20        # the longest wait for journalctl; the page waits 30 s for its whole answer (setup_static/setup_core.js)
_PROMPT_KEYS = {v: k for k, v in modules._SETTING_PROMPTS.items()}
_SETUP_NAME = {old: new for new, old in modules.MODE_ALIASES.items()}
_OFFER_GONE = "this new setup code can no longer be used: make a new one"  # one answer for late, altered and overtaken
_HOSTNAME = re.compile(r"(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}"
                       r"[A-Za-z0-9])?)*\.?")


def _no_dns(host: str) -> list[str]:
    """apply.plan's `resolve` here: the helper has no network (PrivateNetwork)."""
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    if not _HOSTNAME.fullmatch(str(host)):
        raise OSError(f"{host!r} is not a host name")
    return [host]


def _plan_error(cfg: dict) -> str | None:
    """cli._plan_error without name lookups (see _no_dns)."""
    from spoolwarden import apply, inventory_api_clients, moved_store
    try:
        modules.check_enterprise_disable(cfg)
        apply.plan(cfg, resolve=_no_dns)
    except modules.ModuleError as e:
        return str(e)
    except (moved_store.Unreachable, inventory_api_clients.ClientsError) as e:
        return (f"The setup could not be read from the database: {e}. After an update, run "
                "`sudo spoolwarden modules apply` first.")
    return None


def _restart_kit() -> None:
    if not _jobs._no_systemd():
        try:
            subprocess.run(["systemctl", "restart", "--no-block", hostlayout.HUB_UNIT], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=30, check=False)
        except (subprocess.TimeoutExpired, OSError) as e:
            _incomplete(f"the change is saved, but the Hub did not restart ({type(e).__name__}); at the Hub: "
                        f"sudo systemctl restart {hostlayout.HUB_UNIT.removesuffix('.service')}")


def _restart_web() -> None:
    """Restart the web unit if it runs, so a setting it reads at start takes effect."""
    if not _jobs._no_systemd():
        try:
            subprocess.run(["systemctl", "try-restart", "--no-block", hostlayout.WEB_UNIT], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=30, check=False)
        except (subprocess.TimeoutExpired, OSError) as e:
            _incomplete(f"the change is saved, but the web service did not restart ({type(e).__name__}); at the Hub: "
                        f"sudo systemctl restart {hostlayout.WEB_UNIT.removesuffix('.service')}")


def _check(req: dict) -> dict:
    """Base install: {}. Enterprise ON: issues a 60 s per-request `auth.code_grant`."""
    if not _is_enterprise_request():
        return {}
    from spoolwarden.enterprise.store import errors as store_errors
    try:
        toggles = _pg_get_toggles()
        admin_level = _code_grant_admin_level(toggles)
        grant_ref = secrets.token_urlsafe(32)
        ref_hash = _sha256_bytes(grant_ref)
        client = req["client"] if isinstance(req.get("client"), str) else "?"
        with _helper_write_tx() as tx:
            expires_at = _repos().sessions.code_grant_issue(
                tx, ref_hash=ref_hash, client=client, admin_level=admin_level, ttl_s=_CODE_GRANT_TTL_S,
            )
        return {
            "grant_ref": grant_ref,
            "admin_level": bool(admin_level),
            "expires_at": float(expires_at.timestamp()),
        }
    except store_errors.StoreUnavailable as exc:
        if _break_glass_active():
            rights = {"db_rights": True} if store_errors.rights_refused(exc) else {}
            from .. import database_ask
            away = {"db_unanswered": True} if database_ask.unanswered(exc) else {}
            return {"db_unavailable": True, **rights, **away}
        raise


def _orders_file(value: str) -> None:
    problem = modules.orders_file_error(value)
    if problem:
        raise Refused(400, problem)


def _answers(raw) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise Refused(400, "settings must be an object")
    out = {}
    for key, value in raw.items():
        if key not in _PROMPT_KEYS.values() or not isinstance(value, str) or len(value) > 300:
            raise Refused(400, f"unknown or unusable setting {str(key)[:40]!r}")
        err = modules.check_setting(key, value)
        if err:
            raise Refused(400, f"{key}: {err}")
        if key == "orders.file":
            _orders_file(value.strip())
        out[key] = value.strip()
    return out


def _module(req: dict) -> dict:
    from spoolwarden import cli
    name, want = req.get("name"), req.get("on")
    if name not in modules.MODULES or not isinstance(want, bool):
        raise Refused(400, "name must be a Feature and on true or false")
    if name == "server" and not want:
        raise Refused(409, "this page is the Hub's: switch it off at the Hub: sudo spoolwarden features off server")
    answers = _answers(req.get("settings"))
    _jobs._not_applying()
    with config.editing():
        cfg = config.load()
        on = modules.enabled(cfg)
        if (name in on) == want:
            return {"changed": False, "notes": []}
        chosen, notes = modules.toggle(on, name)
        need = [k for k in modules.missing_settings(chosen, cfg) if k not in answers and k != "station.allow"]
        if need:
            raise Refused(400, f"{name} needs {', '.join(need)} first", needs=need)
        err = cli._apply_selection(cfg, chosen, ask=lambda prompt: answers.get(_PROMPT_KEYS.get(prompt, "")))
        if err is None:
            err = _plan_error(cfg)
        if err:
            raise Refused(400, err)
        mark = config.MODULE_NOTICE_BY_PAGE.set(name == "enterprise" and not want)   # the page gives the SIEM notice
        switch_on = name == "enterprise" and want
        if switch_on:
            datastore_mode.mark_switch_on()    # before the save: readers see the switch from then on
        try:
            config.save(cfg, from_helper=True)
        except modules.ModuleError as exc:
            datastore_mode.clear_switch_on()
            raise Refused(409, str(exc)) from None
        finally:
            config.MODULE_NOTICE_BY_PAGE.reset(mark)
    _emit_settings_changed(group="modules", feature=name, on="true" if want else "false",
                           names=",".join(sorted(answers)) if answers else None)
    try:
        _jobs._start_apply(checked=True)
    except Refused:
        if switch_on:
            datastore_mode.clear_switch_on()    # saved but not running: nothing is being switched on
        raise
    notes = notes + backup_policy.enterprise_backup_note(on, chosen)
    return {"changed": True, "notes": notes, "modules": sorted(modules.enabled(cfg))}


def _print_drain_end(req: dict) -> dict:
    """The Hub page's way out of a Print management drain; job intake stays closed."""
    from spoolwarden.plugins.print_management import service

    _jobs._not_applying()
    try:
        ended = service.end_drain(from_helper=True)
    except modules.DrainError as exc:
        raise Refused(409, str(exc), code=f"print_end_drain_{exc.stage}") from None
    except modules.ModuleError as exc:
        raise Refused(409, str(exc)) from None
    if ended:
        _emit_settings_changed(group="modules", feature="print_management", names="draining")
    return {"changed": ended}


def _mode(req: dict) -> dict:
    mode = modules.canonical_mode(req.get("mode"))
    if mode not in modules.MODES:
        raise Refused(400, "setup must be one of: " + ", ".join(modules.MODE_ALIASES))
    if "server" not in modules.MODES[mode]:
        raise Refused(409, "this page is the Hub's, and that setup has none: at the Hub: "
                           f"sudo spoolwarden features setup {_SETUP_NAME[mode]} --hub ADDRESS")
    answers = _answers(req.get("settings"))
    _jobs._not_applying()
    with config.editing():
        cfg = config.load()
        notes: list[str] = []
        try:
            out = modules.set_mode(cfg, mode, say=notes.append)
            for key, value in answers.items():
                modules.set_setting(out, key, value)
            need = [k for k in modules.missing_settings(modules.enabled(out), out)
                    if k not in answers and k != "station.allow"]
            if need:
                raise Refused(400, f"{mode} needs {', '.join(need)} first", needs=need)
            modules.validate(out)
        except modules.ModuleError as e:
            raise Refused(400, str(e)) from None
        if out == cfg:
            return {"changed": False, "notes": notes}
        err = _plan_error(out)
        if err:
            raise Refused(400, err)
        try:
            config.save(out, from_helper=True)
        except modules.ModuleError as exc:
            raise Refused(409, str(exc)) from None
    _emit_settings_changed(group="modules", names="mode")
    _jobs._start_apply(checked=True)
    return {"changed": True, "notes": notes, "modules": sorted(modules.enabled(out))}


def _apply(req: dict) -> dict:
    _jobs._not_applying()
    word = str(req.get("trail_word") or "").strip()
    if word:        # read by the import of the job started here, which drops it
        from spoolwarden import event_sink
        from spoolwarden.enterprise.store import trail_word

        trail_word.give(word, event_sink.current_actor_or("page").get("name") or "page")
    _jobs._start_apply(checked=True)
    return {}


def journal_units(cfg: dict) -> list[str]:
    from spoolwarden import apply
    on = modules.enabled(cfg)
    units = [f for n, m in modules.MODULES.items() if n in on for u in m.units for f in apply._unit_files(u)]
    return sorted({u for u in units if u.endswith(".service") and "@" not in u})


def _journal(req: dict) -> dict:
    unit, lines = req.get("unit"), req.get("lines", 100)
    job = _jobs.job_of_unit(unit)
    if not job and (not isinstance(unit, str) or unit not in journal_units(config.load())):
        raise Refused(400, "unit must be a service of a Feature that is on")
    if not isinstance(lines, int) or isinstance(lines, bool) or not 1 <= lines <= JOURNAL_LINES:
        raise Refused(400, f"lines must be a whole number from 1 to {JOURNAL_LINES}")
    if job:
        return {"unit": unit, **_job_text(job, unit, lines)}
    from spoolwarden import redact
    text, cut = _journalctl(unit, lines, redact.secrets)
    return {"unit": unit, "text": text, "truncated": cut}


def _job_text(job: str, unit: str, lines: int) -> dict:
    """What there is to read about a job, oldest source first: what systemd and the runner said about its unit (why it did not
    start), the log another job has replaced, and the log that is there now if it is this job's. All of it is redacted, and
    before it is cut: the patterns need the start of what they hide. A journal that cannot be read hides neither log;
    `journal_missing` says that this part is not there."""
    from spoolwarden import redact
    try:
        kept = _jobs.kept_log(job).read_text(encoding="utf-8", errors="replace")
    except OSError:
        kept = ""
    name, now, cut = _jobs.redacted_log()
    cut, journal, journal_cut, missing = cut and name == job, "", False, False
    try:
        journal, journal_cut = _journalctl(unit, JOURNAL_LINES, redact.text)
    except (Refused, OSError, subprocess.SubprocessError) as e:
        log.warning("setup helper: the journal of %s is left out (%s)", unit, type(e).__name__)
        missing = True
    cut = cut or journal_cut
    parts = []
    for text in (journal, kept, now if name == job else ""):
        rows = text.splitlines()
        cut = cut or len(rows) > lines
        if rows:
            parts.append("\n".join(rows[-lines:]) + "\n")
    text = "\n".join(parts)
    shown = _jobs.whole_lines(text)
    return {"text": shown, "truncated": cut or shown != text, "journal_missing": missing}


def _journalctl(unit: str, lines: int, clean) -> tuple[str, bool]:
    """(the last lines of the unit's journal after `clean`, whether their start was cut off)."""
    from spoolwarden import redact
    if _jobs._no_systemd():
        return "", False
    # some lines more than asked for: a secret in the first of them is known by what stands before it
    try:
        r = subprocess.run(["journalctl", "-u", unit, "-n", str(lines + redact.SPAN), "-o", "short-iso", "--no-pager"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=JOURNAL_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        log.error("setup helper: journalctl for %s gave no answer in %s s", unit, JOURNAL_SECONDS)
        raise Refused(500, f"the system journal gave no answer in {JOURNAL_SECONDS} seconds; at the Hub: sudo journalctl -u {unit}") from None
    if r.returncode != 0:
        log.error("setup helper: journalctl for %s exited %s", unit, r.returncode)
        raise Refused(500, f"could not read the log; at the Hub: sudo journalctl -u {unit}")
    text = clean(r.stdout.decode("utf-8", "replace"))      # before it is cut, for the same reason
    rows = text.split("\n")
    more = len(rows) - text.endswith("\n") - lines                  # how many lines came in addition to those asked for
    out = "\n".join(rows[max(0, min(more, redact.SPAN)):]).encode("utf-8")
    cut = len(out) > JOURNAL_MAX
    if cut:
        out = out[-JOURNAL_MAX:]
        out = out[out.find(b"\n") + 1:]
    return out.decode("utf-8", "replace"), cut


def _report_open(req: dict) -> dict:
    from spoolwarden import report
    fd = None
    try:
        path = report.latest()
        if path is None:
            raise Refused(404, "no Hub report has been collected yet")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("report is not a regular file")
    except OSError:
        if fd is not None:
            os.close(fd)
        raise Refused(500, "could not read the Hub report") from None
    return {"download": path.name, "size": info.st_size, "fd": fd}


HEX64 = re.compile(r"[0-9a-fA-F]{64}")  # a certificate fingerprint (SHA-256)


def _inventory_import_refusals(cfg: dict) -> None:
    """The refusals both import jobs share (409): demo, Enterprise without a backup password, a store with records."""
    from spoolwarden import inventory_migration as mig
    why = mig.import_refusals(cfg)
    if why:
        raise Refused(409, why)


def _inventory_job(name: str, req: dict) -> None:
    """Checks and the pending request of the four inventory jobs (the command reads and deletes the request)."""
    from spoolwarden import inventory_migration as mig
    cfg = config.load()
    if name == "inventory_old_data_remove":
        if req.get("confirm") != "remove":
            raise Refused(400, "confirm the removal: it writes a final archive and then deletes the old data")
        why = mig.old_data_removable()
        if why:
            raise Refused(409, why)
        if not mig.old_data_paths():
            raise Refused(409, "there is no old inventory data to remove")
        return
    if name == "klipper_compat":
        action = req.get("action")
        if action not in ("enable", "disable"):
            raise Refused(400, "action must be enable or disable", field="action")
        if action == "disable":
            mig.write_request(name, action="disable")
            return
        printers = req.get("printers")
        if not isinstance(printers, list) or not printers:
            raise Refused(400, "choose at least one printer", field="printers")
        from spoolwarden import moonraker_takeover as takeover
        from spoolwarden.bridge import registry
        known = {k for k, p in registry.peek().items() if p.family == "klipper"}
        if any(p not in known for p in printers):
            raise Refused(400, "choose registered Klipper printers", field="printers")
        state = getattr(takeover, "state", None)
        if state is not None and state(cfg).port_holder == "other":
            raise Refused(409, "the printers' inventory port is held by another program on this computer; free it first")
        mig.write_request(name, action="enable", write_printer_config=req.get("write_printer_config") is True,
                          printers=printers)
        return
    if req.get("confirm") != "import":
        raise Refused(400, "confirm the import")
    _inventory_import_refusals(cfg)
    mig.sweep_import_scratch()
    if name == "inventory_import_url":
        url = req.get("url")
        if not isinstance(url, str) or not url.strip():
            raise Refused(400, "give the address of the old inventory to import from", field="url")
        trust = req.get("trust_cert")
        if trust and not HEX64.fullmatch(trust):
            raise Refused(400, "the certificate fingerprint is 64 hexadecimal characters", field="trust_cert")
        try:
            mig.split_source(url)       # the address only: the certificate rule (`check_trust`) runs in the job, which has a network
        except ValueError as e:
            raise Refused(400, str(e), field="url") from None
        mig.write_request(name, url=url.strip(), trust_cert=(trust or "").lower(),
                          import_anyway=req.get("import_anyway") is True)
        return
    pending = mig.inventory_file_path()
    if not pending.is_file():
        raise Refused(409, "upload the old inventory file first")
    try:
        mig.check_file(pending)
    except mig.MigrationError as e:
        raise Refused(409, str(e)) from None
    mig.write_request(name)


def _inventory_source_probe(req: dict) -> dict:
    """Check the source's address and the page's code; the address and certificate are read by the page's own server
    (`setup_console.inventory_tab.probe`): this helper has no network (PrivateNetwork, AF_UNIX only)."""
    from spoolwarden import inventory_migration as mig
    try:
        norm = mig.split_source(req.get("url") or "")[4]
    except ValueError as e:
        raise Refused(400, str(e), field="url") from None
    return {"url": norm}


def _inventory_api_clients(req: dict) -> dict:
    """List, add, remove or change the role of a client of the compatible inventory API (the root write is
    `inventory_api_clients.change`; `list` writes nothing and gives the console the addresses behind the setup code). The list is saved before the listener follows: a listener that could not follow is
    answered as `listener_error` (the list is saved), a refused change as 400 with nothing written. This helper may
    write only the settings folder, not the listener's unit, drop-in or policy file, so the listener follows in the
    apply job (`modules apply` installs or switches it off from the saved list)."""
    from spoolwarden import inventory_api_clients as clients, moonraker_takeover
    op = req.get("change")
    if op not in ("list", "add", "remove", "role"):
        raise Refused(400, "the change is list, add, remove or role", field="change")
    if op == "list":
        try:
            listed = clients.load().as_json()      # a list that cannot be read is said, never shown as empty
        except (OSError, clients.ClientsError) as e:
            raise Refused(500, f"{clients.UNREADABLE} ({e}).") from None
        follow = _listener_job_text()
        return {**listed, "listener_error": follow} if follow else listed
    address, name, role = req.get("address") or "", req.get("name") or "", req.get("role") or None
    if not address:
        raise Refused(400, "give the address of the tool", field="address")
    if op == "add" and role is not None:
        raise Refused(400, clients.ADD_TAKES_NO_ROLE, field="role")
    if op == "role" and role not in clients.ROLES:
        raise Refused(400, "the role is read or read-write", field="role")
    if op == "add" and not name.strip():
        raise Refused(400, "give the client a name", field="name")
    out = {}
    try:
        after = clients.change(op, address, name=name, role=role, sync=False)
        out["note"] = clients.pending_note(after)
    except clients.ClientsError as e:
        raise Refused(400, str(e)) from None
    except moonraker_takeover.TakeoverError as e:
        out["listener_error"] = str(e)
        after = clients.read()
    try:
        _jobs._start_apply()
        if not _jobs._no_systemd() and not out.get("listener_error"):
            out["listener_error"] = LISTENER_APPLYING      # it follows when that job has ended, not now
    except Refused as e:        # the list is saved; the listener follows at the next apply
        out["listener_error"] = (f"The list was saved, but the listener could not follow yet ({e.message}). "
                                 "Run at the Hub: sudo spoolwarden modules apply")
    return {**after.as_json(), **{k: v for k, v in out.items() if v}}


LISTENER_APPLYING = ("the apply job that brings it in line is running (it restarts the Hub's services; the Hub page "
                     "shows when it has ended). If it fails, run at the Hub: sudo spoolwarden modules apply")  # pending
LISTENER_APPLY_FAILED = ("the last apply job {how}, so the listener may still follow an earlier list. Run at the Hub: "
                         "sudo spoolwarden modules apply")         # the last apply did not end well


def _listener_job_text() -> str | None:
    """What the last job says about the listener following the saved list: the apply that brings it in line is still
    running, or it ended badly. None when the last job is not an apply or ended well, or nothing can be told."""
    if _jobs._no_systemd():
        return None
    from spoolwarden.setup_console import jobs as job_view
    try:
        last = job_view.view(0, with_text=False)
    except Exception:  # noqa: BLE001  (a job log that cannot be read says nothing about the listener)
        return None
    if last.get("name") != "apply":
        return None
    if last.get("running"):
        return LISTENER_APPLYING
    if last.get("lost"):
        return LISTENER_APPLY_FAILED.format(how="stopped before its end")
    if last.get("exit") not in (None, 0):
        return LISTENER_APPLY_FAILED.format(how=f"ended with an error (exit {last['exit']})")
    return None


def _inventory_file_upload(req: dict) -> dict:
    """Pin the file the console staged (as the Hub user) to inventory_file_path() and check it is an old inventory
    file. Root reads what the Hub user wrote, so: no link in the folder or the file, a plain file owned by the Hub
    user (checked on the open descriptor), at most MAX_IMPORT_FILE_BYTES, copied through a temporary file and renamed."""
    import hashlib
    import stat
    from spoolwarden import backup_io as bio, datastore_mode, inventory_migration as mig, safe_fs
    datastore_mode.guard_store("I12", mig.inventory_file_path())  # before the sweep, the copy and the pin (503 with the reason)
    mig.sweep_import_scratch()      # what a killed earlier check left in the backups folder (only the import's own names)
    src = config.paths().state / "inventory-upload" / "import.bin"  # where the console stages the upload
    try:
        fd = bio.open_read(src)
    except FileNotFoundError:
        raise Refused(409, "no uploaded inventory file is waiting; upload it again") from None
    except safe_fs.Refused:
        raise Refused(409, "the uploaded file or its folder is a link or not a plain file, so it was not used") from None
    except OSError as e:
        raise Refused(409, f"the uploaded file cannot be opened safely ({type(e).__name__})") from None
    dest = mig.inventory_file_path()
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        st = bio.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused(409, "the uploaded file is not a plain file")
        if st.st_uid != config.uid_of(config.KIT_USER):
            raise Refused(409, "the uploaded file is not owned by the Hub service user")
        if st.st_size > mig.MAX_IMPORT_FILE_BYTES:
            raise Refused(409, f"the uploaded file is larger than {mig.MAX_IMPORT_FILE_BYTES // 2**20} MiB")
        h = hashlib.sha256()
        size = 0
        bio.unlink(tmp)
        try:
            with bio.create_excl(tmp) as w:
                while chunk := os.read(fd, 1 << 20):
                    size += len(chunk)
                    if size > mig.MAX_IMPORT_FILE_BYTES:   # it grew while it was copied
                        raise Refused(409, f"the uploaded file is larger than {mig.MAX_IMPORT_FILE_BYTES // 2**20} MiB")
                    h.update(chunk)
                    w.write(chunk)
            bio.replace(tmp, dest)
        finally:
            bio.unlink(tmp)
    finally:
        bio.close(fd)       # the staged copy is not removed here (its folder is the Hub user's, read-only to this helper): the console drops it
    try:
        mig.check_file(dest)
    except mig.MigrationError as e:
        bio.unlink(dest)
        raise Refused(409, str(e)) from None
    return {"sha256": h.hexdigest(), "size": size}


def _start_corrections_send(req: dict) -> None:
    """Start the send of exactly the corrections the page reviewed (`ids` with their `review` code); the job takes them."""
    from spoolwarden import reader_corrections
    ids, review = req.get("ids"), req.get("review")
    if not ids or not review:
        raise Refused(409, reader_corrections.NO_REVIEW, code="no_review")
    try:
        reader_corrections.sharing_on()
    except reader_corrections.CorrectionsError as e:
        raise Refused(e.status, str(e), code=e.code) from None
    reader_corrections.leave_pending(ids, review)
    try:
        _jobs._start_job("corrections_send", checked=True)
    except Exception:
        reader_corrections.drop_pending()
        raise


def _job(req: dict) -> dict:
    name = req.get("name")
    if not isinstance(name, str) or name not in JOBS:
        raise Refused(400, "job must be one of: " + ", ".join(JOBS))
    if name == "reader_setup":
        raise Refused(400, "the Tag Reader is set up from the Flash a device tab (op reader_usb)")
    if name == "port_change":
        raise Refused(400, "change the Hub port using the port_change operation")
    if name == "restore_host_files":
        raise Refused(400, "ask the restore job with with_host_files")
    _jobs._not_applying()
    if name in ("inventory_import_url", "inventory_import_file", "klipper_compat", "inventory_old_data_remove"):
        _inventory_job(name, req)
    if name in ("update", "rollback"):
        from spoolwarden import updates
        why = updates.job_refusal(name)
        if why:
            raise Refused(409, why)
    if name == "restore":
        from spoolwarden import backup
        if req.get("confirm") != "restore":
            raise Refused(400, "type restore to confirm: it replaces what is on this machine")
        try:
            backup.confirm_pending(req.get("sha256"))
        except (backup.BackupError, OSError) as e:
            raise Refused(409, str(e)) from None
    if name == "restore" and req.get("with_host_files") is True:
        name = "restore_host_files"
    if name == "apply":
        _jobs._start_apply(checked=True)
    elif name == "corrections_send":
        _start_corrections_send(req)
    else:
        _jobs._start_job(name, checked=True)
    return {"name": name}


def _pending_port_path() -> Path:
    return config.paths().etc / "pending_port"


def _write_pending_port(port: int) -> Path:
    path = _pending_port_path()
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if path.is_symlink():
        raise Refused(400, "pending port file is a symbolic link")
    tmp = path.parent / f".pending_port.{os.getpid()}.{time.monotonic_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags | getattr(os, "O_BINARY", 0), 0o600)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            remaining = f"{port}\n".encode("ascii")
            while remaining:
                count = os.write(fd, remaining)
                if count <= 0:
                    raise OSError("no progress writing pending port")
                remaining = remaining[count:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _consume_pending_port() -> int:
    path = _pending_port_path()
    if path.is_symlink():
        raise ValueError("pending port is a symbolic link")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        raw = os.read(fd, 32).decode("ascii", errors="strict").strip()
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)
    if not raw.isdigit():
        raise ValueError("pending port is not a number")
    port = int(raw)
    if port != 443 and not (1024 <= port <= 65535):
        raise ValueError(f"pending port out of range: {port}")
    return port


def _port_job_id() -> str:
    """Identify the exact atomically published pending file across the two helper processes."""
    st = _pending_port_path().stat(follow_symlinks=False)
    identity = f"{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}:{st.st_mtime_ns}"
    return hashlib.sha256(identity.encode("ascii")).hexdigest()[:32]


def _port_change(req: dict) -> dict:
    from spoolwarden import hubport
    raw = req.get("port")
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise Refused(400, "give the port number", field="port")
    text = str(raw).strip()
    cfg = config.load()
    cur = hubport.parse_port(cfg.get("port")) or hubport.FALLBACK_PORT
    num, why = hubport.check_port(text, current=cur, allow_443=("remote" not in modules.enabled(cfg)),
                                  state=lambda _p: False)
    if num is None or (num != 443 and not (1024 <= num <= 65535)):
        raise Refused(400, why or "invalid port", field="port")
    _jobs._not_applying()
    path = _write_pending_port(num)
    try:
        job_id = _port_job_id()
        _jobs._start_job("port_change", checked=True)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    _emit_settings_changed(group="general", names="port")
    return {"name": "port_change", "job_id": job_id}


def _trust_status(req: dict) -> dict:
    return trusted.status(req.get("token"))


def _trust_add(req: dict) -> dict:
    if str(req.get("code")).startswith(trusted.PREFIX):
        raise Refused(403, "type the setup code to trust another browser")
    got = trusted.add(_text(req, "name", trusted.MAX_NAME * 4), req["client"] if isinstance(req.get("client"), str) else "?")
    if got is None:
        raise Refused(409, TRUST_OFF)
    return {"id": got[0], "token": got[1]}


def _typed_code_only(req: dict) -> None:
    if str(req.get("code")).startswith(trusted.PREFIX):
        raise Refused(403, "type the setup code to make a new one")


def _setup_code_new(req: dict) -> dict:
    """Offer a new code and change nothing: the old one works until the page sends this one back (`_setup_code_use`)."""
    _typed_code_only(req)
    code, expires, proof = setup_code.offer()
    return {"new": setup_code.shown(code), "expires": expires, "proof": proof}


def _setup_code_use(req: dict) -> dict:
    _typed_code_only(req)
    code = setup_code.normalize(req.get("new"))
    if not setup_code.offered(code, req.get("expires"), req.get("proof")):
        raise Refused(409, _OFFER_GONE)
    setup_code.write(code)
    _emit_settings_changed(group="security", names="setup_code")
    return {}


def _trust_list(req: dict) -> dict:
    return {"enabled": trusted.enabled(), "devices": trusted.listing(), "this": req.get("device")}


def _trust_id(req: dict) -> str:
    did = req.get("id")
    if not isinstance(did, str) or not trusted.ID.fullmatch(did):
        raise Refused(404, "no such trusted computer")
    return did


def _trust_rename(req: dict) -> dict:
    if not trusted.rename(_trust_id(req), _text(req, "name", trusted.MAX_NAME * 4)):
        raise Refused(404, "no such trusted computer")
    return {}


def _trust_revoke(req: dict) -> dict:
    did = _trust_id(req)
    if not trusted.revoke(did):
        raise Refused(404, "no such trusted computer")
    return {"self": did == req.get("device")}


def _trust_revoke_all(req: dict) -> dict:
    return {"count": trusted.revoke_all()}


def _trust_enabled(req: dict) -> dict:
    if not isinstance(req.get("enabled"), bool):
        raise Refused(400, "enabled must be true or false")
    forgotten = trusted.set_enabled(req["enabled"])
    _emit_settings_changed(group="trusted", names="enabled")
    return {"forgotten": forgotten}


_ADMIN_RULE = AccessRule(min_role="administrator", allow_local_setup=True, step_up=False, allow_setup_code=True)
_FEAT_RULE = AccessRule(min_role="system.features", allow_local_setup=True, step_up=False, allow_setup_code=True)
_LOG_RULE = AccessRule(min_role="system.logs", allow_local_setup=True, step_up=False, allow_setup_code=True)
_SET_RULE = AccessRule(min_role="system.settings", allow_local_setup=True, step_up=False, allow_setup_code=True)

OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("check", {}, _ADMIN_RULE, _check),
    OpSpec("module", {"name": _n_text(64), "on": _n_flag, "settings": _n_obj}, _FEAT_RULE, _module, "settings.changed"),
    OpSpec("print_drain_end", {}, _FEAT_RULE, _print_drain_end, "settings.changed"),
    OpSpec("mode", {"mode": _n_text(64), "settings": _n_obj}, _FEAT_RULE, _mode, "settings.changed"),
    OpSpec("apply", {"trail_word": _n_text(16)}, _FEAT_RULE, _apply),
    OpSpec("job", {"name": _n_text(64), "confirm": _n_text(32), "sha256": _n_text(128), "with_host_files": _n_flag,
                   "url": _n_text(2048), "trust_cert": _n_text(64), "import_anyway": _n_flag, "action": _n_text(16),
                   "printers": _n_list(_n_text(64), 128), "write_printer_config": _n_flag,
                   "ids": _n_list(_n_text(64), 500), "review": _n_text(64)}, _FEAT_RULE, _job),
    OpSpec("inventory_file_upload", {}, _ADMIN_RULE, _inventory_file_upload),
    OpSpec("inventory_source_probe", {"url": _n_text(2048)}, _ADMIN_RULE, _inventory_source_probe),
    OpSpec("inventory_api_clients", {"change": _n_text(16), "address": _n_text(64), "name": _n_raw(200), "role": _n_text(16)},
           _ADMIN_RULE, _inventory_api_clients),
    OpSpec("journal", {"unit": _n_text(200), "lines": _n_int}, _LOG_RULE, _journal),
    OpSpec("report_open", {}, _LOG_RULE, _report_open),
    OpSpec("port_change", {"port": _n_port}, _SET_RULE, _port_change, "settings.changed"),
    OpSpec("setup_code_new", {}, _ADMIN_RULE, _setup_code_new),
    OpSpec("setup_code_use", {"new": _n_text(32), "expires": _n_int, "proof": _n_text(64)}, _ADMIN_RULE, _setup_code_use,
           "settings.changed"),
    OpSpec("trust_status", {"token": _n_raw(512)}, AccessRule(), _trust_status),
    OpSpec("trust_add", {"name": _n_raw(400)}, _ADMIN_RULE, _trust_add),
    OpSpec("trust_list", {}, _ADMIN_RULE, _trust_list),
    OpSpec("trust_rename", {"id": _n_text(64), "name": _n_raw(400)}, _ADMIN_RULE, _trust_rename),
    OpSpec("trust_revoke", {"id": _n_text(64)}, _ADMIN_RULE, _trust_revoke),
    OpSpec("trust_revoke_all", {}, _ADMIN_RULE, _trust_revoke_all),
    OpSpec("trust_enabled", {"enabled": _n_flag}, _ADMIN_RULE, _trust_enabled, "settings.changed"),
)
