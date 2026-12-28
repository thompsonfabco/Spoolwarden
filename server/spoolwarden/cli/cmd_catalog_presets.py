"""Catalog (library) and Slicer Presets (profiles) CLI commands."""
from __future__ import annotations

import contextlib
import datetime
import functools
import sys
import time
from pathlib import Path

from .. import config, datastore_mode, datastore_status, inventory, library, modules, output, procguard, secret_input, spools_cli, steps
from ..profiles import builds, lines as lines_mod
from ..profiles.errors import ProfileError
from . import context
from .common import _err_line, _fmt_time, _input_ended, _iso, _plural
from .registry import ArgSpec, CommandSpec

_CATALOG_SOURCE = {"updated": "signed release", "bundled": "bundled with this version"}


def _request_rebuild(reason: str) -> None:
    builds.request_rebuild(reason)


def _failed_row(text: str, fix: str = "") -> int:
    output.out_lines(output.status_row("failed", text, fix))
    return output.FAILED


def _catalog_command(fn):
    """Report the mode's recovery action even when a later store open is refused."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except library.LibraryError as exc:     # a damaged stored library
            return _failed_row(str(exc))
        except datastore_mode.DatastoreRefused as exc:
            if output.json_mode():
                from . import _datastore_error
                return _datastore_error(exc)
            fields = datastore_status.refusal_fields(exc)
            return _failed_row(f"{fields['message']} ({exc.reason})", fields["action"])
    return run


@_catalog_command
def cmd_library_status() -> int:
    """Print Filament Catalog version, source, and last check."""
    st = library.status()
    if output.json_mode():
        from ..setup_console import library_tab

        view = library_tab._view()
        if isinstance(view.get("last_check"), dict):
            view["last_check"]["at"] = _iso((st.get("last_check") or {}).get("at"))
        output.emit(view)
    n = st["local"]
    additions = f"{n} local addition{'' if n == 1 else 's'}"
    if st["source"] == "none":
        output.out("The Filament Catalog is not downloaded yet.")
        output.out("Fix: sudo spoolwarden catalog update")
    else:
        output.out(f"Filament Catalog version {st['version']} ({_CATALOG_SOURCE.get(st['source'], st['source'])}), {additions}.")
    output.out(f"Source: {st['url']}")
    lc = st["last_check"]
    if lc is None:
        output.out("Last check: never.")
    else:
        output.out(f"Last check {_fmt_time(lc['at'])}: " + ("ok." if lc["ok"] else f"failed: {str(lc['error']).rstrip('.')}."))
    if st["skipped"]:
        output.out(st["skipped"])
    return 0


@_catalog_command
def cmd_library_update(scheduled: bool) -> int:
    """Update the Filament Catalog from the signed release."""
    procguard.close_to_account()      # this run holds the GitHub token: its crash report would too
    cfg = config.load()
    try:
        if scheduled:
            if library.schedule(cfg) == "off":
                output.out("Filament Catalog updates are off.")
                return 0
            if not library.due(cfg, time.time()):
                output.out("Not due yet.")
                return 0
        builds._request_path()
        library.guard_release()
        job = steps.Steps(4)
        with output.wait("Updating the Filament Catalog…", programs=True):
            r = library.update(cfg["library"].get("url") or None, scheduled=scheduled, step=job.next)
    except (library.LibraryError, ValueError) as e:
        return _failed_row(str(e))
    if r.note:
        output.note(r.note)
    if r.error:
        if scheduled and r.http_status in library.PRIVATE_STATUSES:
            output.note(f"{r.error.rstrip('.')}. The version in use stays.")
            return 0
        return _failed_row(r.error)
    if r.held_from is not None:
        output.out(
            f"Version {r.version} stays: version {r.held_from} was rolled back and is the newest published. "
            "Scheduled updates wait for a newer one; to install it anyway run: sudo spoolwarden catalog update"
        )
        return 0
    if not r.changed:
        output.out(f"Up to date: {r.version}.")
        return 0
    job.next("Asking for a preset build")
    _request_rebuild(f"library updated to version {r.version}")
    text = library.skipped_text()
    output.out(f"Installed {r.version} ({r.downloaded} entr{'y' if r.downloaded == 1 else 'ies'} downloaded).")
    if text:
        output.out(text)
    return 0


@_catalog_command
def cmd_library_adopt(folder: str) -> int:
    try:
        library.guard_release()
        n = library.load().local_count
        library.adopt(Path(folder))
    except library.LibraryError as e:
        _err_line(str(e))
        return 1
    output.result(f"Took over the catalog in {folder}: {n} local addition{'' if n == 1 else 's'}.")
    return 0


@_catalog_command
def cmd_library_rollback(yes: bool = False) -> int:
    stop = context._confirm(
        "Go back to the previous Filament Catalog? The version before the last update comes back. Your own entries are kept.",
        "going back to the previous Filament Catalog",
        yes=yes,
    )
    if stop is not None:
        return stop
    job = steps.Steps(2)
    job.next("Putting the previous Filament Catalog back")
    try:
        builds._request_path()
        v = library.rollback()
    except library.LibraryError as e:
        _err_line(str(e))
        return 1
    job.next("Asking for a preset build")
    _request_rebuild(f"library rolled back to version {v}")
    left = library.rolled_back_from()
    output.result(f"Back to version {v}.")
    if left is not None:
        output.note(
            f"scheduled updates skip version {left} until a newer one is published; "
            "sudo spoolwarden catalog update installs it anyway."
        )
    return 0


@_catalog_command
def cmd_library_add(source: str) -> int:
    limit = library.LOCAL_LIMIT
    try:
        if source == "-":
            data = sys.stdin.buffer.read(limit + 1) if hasattr(sys.stdin, "buffer") else sys.stdin.read(limit + 1).encode("utf-8")
        else:
            with open(source, "rb") as fh:
                data = fh.read(limit + 1)
    except OSError:
        output.error(f"there is no readable file at {source}.", "give the path of one catalog entry as a JSON file.")
        return output.USAGE
    if len(data) > limit:
        _err_line(f"entry not added: larger than {limit // 1024} KiB.")
        return 1
    try:
        builds._request_path()
        entry, line = library.add_local(data)
    except ValueError as e:
        _err_line(f"entry not added: {e}")
        return 1
    _request_rebuild(f"local library addition {line}")
    output.emit({"ok": True, "vendor": entry["vendor"], "product": entry["product"], "line": line})
    output.result(f"Added {entry['vendor']} {entry['product']}. A preset build follows.")
    return 0


@_catalog_command
def cmd_library_token(remove: bool, yes: bool = False) -> int:
    if not context._no_systemd() and not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden catalog token" + (" --remove" if remove else "")))
    if remove:
        stop = context._confirm(
            "Remove the Catalog token? The Filament Catalog can then download only from public sources.",
            "removing the Catalog token",
            yes=yes,
        )
        if stop is not None:
            return stop
        try:
            removed = library.remove_token()
        except (OSError, library.LibraryError) as e:
            _err_line(f"the token was not removed: {e}")
            return 1
        output.emit({"ok": True, "token": {"set": False}})
        if not removed:
            output.result("There was no Catalog token to remove.")
            return 0
        context._hub_audit("library token removed")
        output.result("Removed the Catalog token.")
        return 0
    if output.json_mode():
        output.error("catalog token asks for the token, and --json does not ask.", "run it without --json.")
        return output.USAGE
    try:
        token = secret_input.ask("Catalog token (typing is not shown): ").strip()
    except EOFError:
        return _input_ended()
    if not token or " " in token or not token.isprintable() or len(token) > 400:
        output.error("a GitHub token is one word of printable characters.")
        return output.USAGE
    from ..setup_page import _present

    library._token_in_database() or library._token_path()
    had = _present(library.TOKEN_FILE)
    try:
        library.write_token(token)
    except (OSError, library.LibraryError, ValueError) as e:
        _err_line(f"the token was not saved: {e}")
        return 1
    context._hub_audit("library token replaced" if had else "library token set")
    output.result("Saved the catalog token.")
    return 0


def _presets_on() -> bool:
    if "presets" in modules.enabled(config.load()):
        return True
    output.error('the "Slicer presets" Feature is off.', "turn it on first:", cmd="sudo spoolwarden features on presets")
    return False


def _when(t) -> str:
    try:
        return datetime.datetime.fromisoformat(str(t)).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(t)


def _stamp_when(stamp: str) -> str:
    try:
        return (
            datetime.datetime.strptime(stamp, "%Y%m%d-%H%M%S")
            .replace(tzinfo=datetime.timezone.utc)
            .astimezone()
            .strftime("%Y-%m-%d %H:%M")
        )
    except ValueError:
        return stamp


def _orca_note() -> None:
    output.out('Adding a Klipper printer does not request Orca presets. In slicer_printers, set the exact Orca '
               'printer name, "slicer": "orca" and nozzle sizes. Then rebuild the presets and sync the PC. '
               'presets_orca alone covers only Bambu printers.')


def cmd_profiles_build(sm_factory) -> int:
    from ..profiles import orca_guidance

    with output.wait("Building the Slicer presets…"):
        r = builds.run_build(sm_factory())
    if r.get("waiting"):
        text = r.get("error") or builds.NO_SYSTEM
        key = builds._current_wait(r).get("wait")
        unpaired = key in ("presets_wait_pc", builds.WAIT_PC_BUILT_KEY)     # no PC left to wait for
        if unpaired:
            text = builds._words(key)
        output.emit({"ok": True, "waiting": True, "text": text})
        output.out_lines(
            output.status_row("note", text.rstrip(".") + ".", "sudo spoolwarden pair --slicer-sync" if unpaired or text == builds.NO_SYSTEM else "")
        )
        return 0
    if not r.get("ok"):
        output.error(
            f"The build failed: {str(r.get('error')).rstrip('.')}. The last good build stays in use.",
            "see what it logged:",
            cmd="sudo journalctl -u filament-kit-build -n 50",
        )
        return 1
    cur = builds.current() or {}
    n = int(cur.get("presets") or 0)
    problems = [str(p) for p in r.get("problems") or []]
    if cur.get("orca_presets") is None:
        output.emit({"ok": True, "presets": n, "problems": problems})
        built = f"{n}"
    else:   # RTA-X0233: a build with the Orca target counts both slicers (the build unit's journal shows this line)
        orca = int(cur["orca_presets"] or 0)
        output.emit({"ok": True, "presets": n, "orca_presets": orca, "problems": problems})
        built = f"{n + orca} ({n} for Bambu Studio, {orca} for Orca Slicer)"
    output.out_lines(output.status_row("done", f"Presets built: {built}. Problems: " + (f"{len(problems)}:" if problems else "none.")))
    for p in problems:
        output.out_lines(output.status_row("needs a look", p))
    if orca_guidance.needed(config.load()):
        _orca_note()
    return 0


def cmd_profiles_status() -> int:
    from ..setup_console import presets_tab

    v = presets_tab._view()
    if not v["on"] and not _presets_on():
        return 1
    if v["on"] and v["lines_error"]:
        output.error(v["lines_error"])
        return 1
    output.emit({k: value for k, value in v.items() if k != "orca_guidance"})
    if not v["on"]:
        return 0
    output.out(f"Lines: {len(v['lines'])}.")
    b = v["build"]
    if b:
        orca = f" ({v['orca_presets']} for Orca Slicer)" if v.get("orca_presets") is not None else ""
        found = b.get("problems") or 0
        output.out(f"Last build {_when(b.get('created'))}. Presets: {v['presets']}{orca}. Problems: {found or 'none'}.")
    else:
        output.out("No build yet.")
    if v.get("orca_guidance"):
        _orca_note()
    la = v["last_attempt"]
    if la and not la.get("ok") and la.get("error") and not builds.is_waiting(la) and la["error"] != builds.WAIT_LIVE:
        output.out(f"The last build attempt failed ({_when(la.get('at'))}): {str(la['error']).rstrip('.')}.")
    stale = builds.stale_wait_text(la)
    if stale:
        output.out(stale + ".")
    elif la and la.get("wait") in (*builds.WAIT_KEYS, "presets_wait_pc", builds.WAIT_PC_BUILT_KEY):
        no_pc = la["wait"] in ("presets_wait_pc", builds.WAIT_PC_BUILT_KEY)
        output.out((builds._words(la["wait"]) if no_pc else la["error"]) + ".")
    elif la and la.get("error") == builds.WAIT_LIVE:
        output.out("Waiting for the PC's next sync: the Slicer Sync runs every 10 minutes while Bambu Studio is closed, and the build follows its upload.")
    if v["waiting_text"]:
        output.out(v["waiting_text"].rstrip(".") + ".")
    inst = v["installed"]
    output.out(f"Installed on the PC: the build of {_stamp_when(inst['stamp'])}, written {_when(inst.get('at'))}." if inst else "Installed on the PC: nothing yet.")
    pc = v["pc"]
    if pc:
        output.out(f"Slicer Sync: last reported {_when(pc['last_upload'])}." if pc.get("last_upload") else "Slicer Sync: set up, nothing reported yet.")
        if isinstance(pc.get("failure"), dict):     # RTA-X0158: the PC's reported failure or the Hub's empty-build flag
            output.out_lines(output.status_row("needs a look", f"Slicer Sync: {pc['failure']['text']}"))
    else:
        output.out_lines(output.status_row("needs a look", "Slicer Sync: not set up.", "sudo spoolwarden pair --slicer-sync"))
    up = v["updates"]
    accepted = f" {_plural(up['accepted'], 'update')} accepted; the Slicer Sync writes them next." if up["accepted"] else ""
    output.out((f"Updates: {up['count']} on {_plural(up['lines'], 'line')}." if up["count"] else "Updates: none.") + " Presets already in your slicers are never replaced unless you accept them." + accepted)
    if up["count"] > up["accepted"]:
        output.out("See them: sudo spoolwarden presets updates")
    if up["yours"]:
        output.out(f"{_plural(up['yours'], 'generated preset')} differ from your own preset of the same name in Bambu Studio's filament folder; yours stay (rename or delete yours to get ours).")
    for name in v["stale"]:
        output.out(f"Delete in Bambu Studio: {name}")
    for name in v["orca_stale"]:
        output.out(f"Delete in Orca Slicer: {name}")
    for prob in v["problems"]:
        output.out_lines(output.status_row("needs a look", prob))
    return 0


def _parents_text(line: dict) -> str:
    sep = output.sym("sep")
    one = lambda app, name, src: f"{app} {name} ({src})" if name else f"{app} none"
    return "parents: " + sep.join((one("Bambu Studio", line["bambu_parent"], line["parent_source"]), one("Orca Slicer", line["orca_parent"], line["orca_parent_source"])))


def cmd_profiles_lines() -> int:
    if not _presets_on():
        return 1
    from .. import profiles_api

    try:
        ls = lines_mod.load()
    except lines_mod.LineStoreError as e:
        output.error(e.message)
        return 1
    counts = profiles_api._preset_counts()
    views = [profiles_api._line_view(line, counts) for _k, line in sorted(ls.items())]
    output.emit({"lines": views})
    if not views:
        output.out("No lines yet. They are made from the inventory filaments at the next build or addition.")
        return 0
    details = [[_parents_text(w), "filament ids: " + (", ".join(f"#{i}" for i in w["spoolman_ids"]) or "none")] for w in views]
    lines = output.table(["ID", "Line", "Material", "Presets"], [[w["line_id"], f"{w['vendor']} {w['product']}".strip(), w["material"], w["presets"]] for w in views], long=1, right=(3,))
    dim = lambda d: [output.paint(ln, "muted", sys.stdout) for ln in output.wrap(d, indent=4, first=2)]
    if len(lines) == len(views) + 1:
        shown = [lines[0]]
        for row, det in zip(lines[1:], details):
            shown += [row] + [ln for d in det for ln in dim(d)]
    else:
        shown, per, i = [], 4, 0
        for n, det in enumerate(details):
            shown += ([""] if n else []) + lines[i : i + per] + [ln for d in det for ln in output.wrap(d, indent=4, first=2)]
            i += per + 1
    output.out_lines(shown)
    return 0


def set_parent_checked(line_id: str, parent: str, orca: bool = False):
    parent = parent.strip()
    if not parent:
        raise ValueError("give the name of an Orca Slicer library preset (without ' @System')" if orca else "give the name of a Bambu Studio system preset")
    inventory.check_line_text("set-parent", "parent", parent)
    if orca:
        parent = lines_mod.check_orca_parent(parent, builds.orca_store())
    else:
        lines_mod.check_parent(parent, builds.system_store())
    builds._request_path()  # Check the rebuild request before changing a saved parent.
    line = lines_mod.set_parent_saved(line_id, parent, target="orca" if orca else "bambu")
    _request_rebuild(f"{'Orca ' if orca else ''}parent of line {line.line_id} set")
    return line


def cmd_profiles_set_parent(line_id: str, parent: str, orca: bool = False) -> int:
    if not _presets_on():
        return 1
    from ..setup_console import presets_tab

    try:
        ls = lines_mod.load()
        material = ls[line_id].material if line_id in ls else ""
        synced = presets_tab._parents(material, "orca" if orca else "bambu")["synced"]
    except lines_mod.LineStoreError as e:
        output.error(e.message)
        return 1
    if line_id in ls and not synced:
        output.error("the Slicer Sync has not reported any parents yet. It reports them when it runs.")
        return 1
    try:
        line = set_parent_checked(line_id, parent, orca)
    except (ValueError, ProfileError) as e:
        output.error(str(e))
        return 1
    except KeyError:
        output.error(f"there is no line {line_id}.", "use an ID from:", cmd="sudo spoolwarden presets lines")
        return output.USAGE
    except lines_mod.LineStoreError as e:
        output.error(e.message)
        return 1
    target = "orca" if orca else "bambu"
    context._hub_audit(f"Slicer preset line {line.line_id}: {target} parent set")
    output.emit({"ok": True, "line": line.line_id, "target": target, "parent": line.orca_parent if orca else line.bambu_parent})
    output.result("Saved. A build was asked for.")
    return 0


def _line_names() -> dict[str, str]:
    try:
        return {k: f"{ln.vendor} {ln.product}".strip() for k, ln in lines_mod.load().items()}
    except lines_mod.LineStoreError:
        return {}


def _update_lines(chosen: list[dict]) -> list[str]:
    names = _line_names()
    out = []
    for u in chosen:
        app = "Orca Slicer" if u["target"] == "orca" else "Bambu Studio"
        keys = ", ".join(u["keys"][:6]) + (", ..." if len(u["keys"]) > 6 else "")
        where = f" (in your file {u['file']})" if u.get("file") else ""
        out.append(f"{names.get(u['line_id'], u['line_id'])}  {app}: {u['name']}{where}: {keys}")
    return out


def cmd_profiles_updates(line_id: str | None, accept: bool = False, yes: bool = False) -> int:
    if line_id is not None and not line_id.strip():
        output.error("--line needs a line ID.", "see the IDs:", cmd="sudo spoolwarden presets lines")
        return 2
    if not _presets_on():
        return 1
    try:
        r = builds.apply_updates(line_id=line_id, all_=line_id is None, dry_run=True)
    except ValueError as e:
        output.error(str(e))
        return 1
    chosen = r["chosen"]
    if r["stamp"] is None or not chosen:
        if line_id and r["stamp"] is not None:
            output.error(f"there are no updates for line {line_id}.", "see them with:", cmd="sudo spoolwarden presets updates")
            return 1
        output.emit({"ok": True, "dry_run": not accept, "stamp": r["stamp"], "chosen": [], "count": 0, "updates": []})
        output.out("No updates to accept." if r["stamp"] is not None else "No build yet, so there are no updates to accept.")
        return 0
    if accept and not yes and not output.terminal():
        return output.no_terminal("accepting the updates", context._sudo_command("sudo spoolwarden presets accept-updates") + " --yes")
    with output.shown() if not accept or not yes else contextlib.nullcontext():
        for text in _update_lines(chosen):
            output.out(text)
    n = len(chosen)
    shown = [{"line_id": u["line_id"], "target": u["target"], "name": u["name"], "file": u.get("file"), "keys": u["keys"]} for u in chosen]
    if not accept:
        output.emit({"ok": True, "dry_run": True, "stamp": r["stamp"], "chosen": shown, "count": n, "updates": chosen})
        output.out(f"{_plural(n, 'update')} would be accepted; nothing was changed.")
        return 0
    stop = context._confirm(
        f"Accept {'this update' if n == 1 else f'these {n} updates'}? The Slicer Sync writes {'it' if n == 1 else 'them'} at its next run, after its backup.",
        "accepting the updates",
        yes=yes,
    )
    if stop is not None:
        return stop
    try:
        builds.apply_updates(line_id=line_id, all_=line_id is None, dry_run=False, only={u["name"] for u in chosen}, expect_stamp=r["stamp"])
    except builds.UpdatesChanged:
        output.error("the updates changed since this list.", "run it again to see them.")
        return 1
    except ValueError as e:
        output.error(str(e))
        return 1
    context._hub_audit(f"{n} Slicer preset updates accepted")
    output.emit({"ok": True, "dry_run": False, "stamp": r["stamp"], "chosen": shown, "count": n, "updates": chosen})
    output.result(f"{_plural(n, 'update')} accepted; the Slicer Sync writes them at its next run, after its backup.")
    return 0


def cmd_profiles_restore_deleted() -> int:
    if not _presets_on():
        return 1
    builds.restore_deleted_next()
    _request_rebuild("restore Slicer presets deleted in Bambu Studio")
    context._hub_audit("Slicer presets deleted in Bambu Studio: restore requested")
    output.emit({"ok": True})
    output.result("The next build brings back the presets deleted in Bambu Studio. A build was asked for.")
    return 0
