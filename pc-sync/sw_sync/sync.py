"""High-level sync orchestration for sw_sync."""

import os
import re
import shlex
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Callable

from . import installer, orca_opc, statexml, store, studio, sync_diff, sync_io, sync_slicers, zips
from .client import ApiError, CertChanged, Offline, hub_text
from .studio import OrcaFolders, StudioFolders
from .treehash import left_out_for, tree_hash

REQUEST_RETRY = 15 * 60
UPLOAD_BACKOFF = 6 * 3600
# what a further PC with Bambu Studio says when the sync PC has none, so the build holds nothing for it
NO_BAMBU_BUILD = ("the build has no Bambu Studio presets: Slicer Sync found no Bambu Studio on the sync PC. Install "
                  "Bambu Studio on that PC, or open it once if it is installed, and let Slicer Sync run there")
DOWNLOAD_DIR = re.compile(r"\.download\.[a-z0-9_]{8}\.tmp")  # a download folder as tempfile.mkdtemp names it here
HEARTBEAT_EVERY = 3600
LOUD_AFTER = 24 * 3600
BAMBU, ORCA = sync_slicers.BAMBU, sync_slicers.ORCA
LIVE_MAX, SYSTEM_MAX = zips.LIVE_MAX, zips.SYSTEM_MAX
LABELS = sync_slicers.LABELS
ORCA_UNSUPPORTED = sync_slicers.ORCA_UNSUPPORTED
ORCA_NO_TARGET = sync_slicers.ORCA_NO_TARGET

OUTCOMES = (
    "studio_running", "uploaded", "no_build", "up_to_date",
    "rebuild_requested", "waiting", "installed", "refused", "other_pc",
)
# RTA-X0236: why a preset stops being generated, so the user knows deleting it is safe.
STALE_WHY = (" (the Hub no longer builds them: their product line or printer was removed, or the presets now go to "
             "the other slicer only)")  # appended to the stale-preset log lines
# names the Hub does not take (treehash.left_out); they stay on this PC
LEFT_OUT = "left out of the upload, the Hub does not accept these names (the files stay on this PC)"
REPORT_REFUSED = (400, 413, 422)     # the Hub answered but does not take this install report: hold it (D64)
REPORT_BUSY = (408, 429)             # with any 5xx: the Hub cannot take a held report just now; not a refusal
HELD_RETRY_MAX = 24 * 3600           # longest wait before a refused report is sent again (the wait doubles up to it)
REPORT_KEYS = ("report", "report_trees", "report_written", "report_id")     # state: the report not delivered yet
REPORTED_FAILURES = {"no_studio": "error_no_studio", "server": "error_server", "crash": "error_crash"}


def _heartbeat_attempt(previous: dict, outcome: str, now: float) -> dict:
    """Throttle by attempt, but remember an empty build until the Hub receives a replacement."""
    attempt = {"at": now, "outcome": outcome}
    if outcome != "empty_build" and (previous.get("outcome") == "empty_build" or previous.get("empty_build_pending")):
        attempt["empty_build_pending"] = previous.get("empty_build_pending") or "waiting"
        if previous.get("recovery_retry_at"):
            attempt["recovery_retry_at"] = previous["recovery_retry_at"]
    return attempt


def report_failure(dirs: store.AppDirs, c, outcome: str, role: str = "auto") -> None:
    """Tell the server once per failure kind, and again at most hourly; never changes the run."""
    if role == "secondary":
        return
    st = sync_io.load_state(dirs)
    hb = st.get("heartbeat") or {}
    if hb.get("outcome") == outcome and time.time() - float(hb.get("at") or 0) < HEARTBEAT_EVERY:
        return
    st["heartbeat"] = _heartbeat_attempt(hb, outcome, time.time())
    sync_io.save_state(dirs, st)
    try:
        c.heartbeat(outcome)
    except Exception as e:  # noqa: BLE001 - it failed already; this is only the news
        hubs = isinstance(e, (ApiError, Offline, CertChanged))  # their words are clean; another error's may not be
        store.log(dirs, f"heartbeat not sent: {e if hubs else 'PC Sync could not make the request'}")
    else:
        if st["heartbeat"].pop("empty_build_pending", None):
            st["heartbeat"].pop("recovery_retry_at", None)
            sync_io.save_state(dirs, st)


def other_pc_words(why: str) -> str:
    """The words for a Hub that takes its sync from another PC."""
    return f"another PC is the sync PC for this server ({why}); unpair it on the server ('sudo spoolwarden unpair <id>') to sync from this one"


def paused_words(rows: list[dict]) -> str:
    """What the refused install reports `rows` pause, why, and the two ways out (the log, `status`, the window). One
    refused by an older Hub pauses nothing, and is said to wait for the Hub's update."""
    def named(some: list[dict]) -> str:
        stamps = sorted({row["stamp"] for row in some}, key=sync_diff.stamp_key)
        return f"build{'' if len(stamps) == 1 else 's'} {', '.join(stamps)}"

    held = [row for row in rows if not row.get("old_hub")]
    older = [row for row in rows if row.get("old_hub")]
    words = []
    if held:
        apps = " and ".join(app for tree, app in (("base", BAMBU), ("orca", ORCA))
                            if any(tree in row["trees"] for row in held))
        words.append(
            f"uploads of your {apps} presets are paused, because the Hub refused the install report of "
            f"{named(held)} ({held[-1].get('error')}). The Slicer presets "
            "stay installed and newer builds still arrive. To send the report again: spoolwarden-sync retry-report (if the "
            "Hub is older than this Slicer Sync, update it first). To give the report up and upload again: "
            "spoolwarden-sync dismiss-report")
    if older:
        words.append(
            f"the Hub is older than this Slicer Sync and takes the install report of {named(older)} after its update "
            f"({older[-1].get('error')}). It is sent again by itself. To give the report up: "
            "spoolwarden-sync dismiss-report")
    return ". Also, ".join(words)


def _shown(name: str) -> str:
    """`name` with its unprintable characters escaped, for the log, the state file and `status`."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in name)


def _readable(server: dict) -> dict:
    """The Hub's state as a run reads it. A value the run reads by name that has a shape it cannot read counts as
    missing; a key it does not read is left as it is. `owner` and `you` are only compared, so they stay. A build needs
    a stamp that is a clean line, since the stamp is printed and kept. A Hub with no sync PC holds no folder of
    anyone's: its hashes read as missing, so this run uploads and this PC becomes the sync PC."""
    def text(value: object) -> bool:
        return value is None or isinstance(value, str)

    out = dict(server)
    for key in ("live_hash", "system_hash", "orca_live_hash", "orca_system_hash"):
        if key in out and not text(out[key]):
            out[key] = None             # the key stays: a Hub with no `orca_live_hash` does not know Orca Slicer
        if key in out and "owner" in out and out["owner"] is None:
            if key == "orca_system_hash" and out[key]:     # a 0.8.2 Hub says it holds presets only so
                out["orca_system_stored"] = True
            out[key] = None
    if "installed" in out and not isinstance(out["installed"], dict):
        out["installed"] = None
    rows = out.get("installed_trees")
    if isinstance(rows, dict):          # a row of one slicer says nothing about the other's
        out["installed_trees"] = {t: r for t, r in rows.items() if t not in sync_io.TREES or isinstance(r, dict)}
    elif "installed_trees" in out:
        out["installed_trees"] = None   # the key stays: a Hub with no `installed_trees` is an older one
    build = out.get("build")
    if build:
        stamp = build.get("stamp") if isinstance(build, dict) else None
        usable = isinstance(stamp, str) and stamp and stamp == hub_text(stamp)
        out["build"] = {k: v for k, v in build.items()
                        if k not in ("live_hash", "orca_live_hash") or text(v)} if usable else None
    return out


def _owed_seen(rec: dict) -> dict:
    """What a further folder's record shows of its last install and last failure. An older version of the Sync changes
    these when it installs there, or fails on another build."""
    return {k: rec[k] for k in ("installed", "error_stamp") if rec.get(k) is not None}


def _save_secondary(sd: store.AppDirs, rec: dict) -> None:
    """Write a further folder's record. With the builds of its owed names goes what the record showed then: an older
    version keeps the builds as they are, so they count only while that still holds."""
    if rec.get("owed_build"):
        rec["owed_seen"] = _owed_seen(rec)
    else:
        rec.pop("owed_seen", None)
    sync_io.save_state(sd, rec)


def _apply_commands(key: str, name: str) -> list[str]:
    """The command that takes preset `name` in folder `key`, as typed on this PC. On Windows one quoting serves cmd and
    PowerShell unless the name holds a character PowerShell reads inside double quotes; then each gets its own line.
    Command Prompt replaces %VAR% inside quotes too, so such a name gets the PowerShell line only."""
    head = f"spoolwarden-sync apply-updates --folder {key} --name="  # joined to the name, which may start with "-"
    if os.name != "nt":
        return [head + shlex.quote(name)]
    expands = re.search("%[^%]+%", name) is not None  # Command Prompt would replace it
    if not expands and not set(name) & set("$`\u201c\u201d\u201e"):
        return [f'{head}"{name}"']
    single = re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", name)  # PowerShell doubles each kind of single quote
    return [f"(PowerShell) {head}'{single}'"] + ([] if expands else [f'(Command Prompt) {head}"{name}"'])


class Run:
    """Stateful coordinator for a single PC sync execution."""

    def __init__(
        self,
        client,
        folders: StudioFolders | None,
        dirs: store.AppDirs,
        running,
        install,
        now: float,
        echo: Callable[[str], None] | None,
        orca: OrcaFolders | None = None,
        orca_running: Callable[[], bool] | None = None,
        others: list[StudioFolders] | None = None,
        secondaries: bool = True,
        change_reason: str | None = None,
        role: str = "auto",
    ):
        self.c, self.f, self.d = client, folders, dirs
        self.running, self.install_fn, self.now, self.echo = running, install, now, echo
        self.o, self.orca_running = orca, orca_running or (lambda: False)
        self.others = list(others or []) if folders is not None else []
        self.sec = self.others if (secondaries and folders is not None) else []
        self.role = role
        self.st = sync_io.load_state(dirs)
        self.unsaved = False  # the first folder's record could not be written, and the log says so
        self.uploaded = False
        self.orca_failure: str | None = None  # why Orca Slicer's presets did not go up, to name beside Bambu Studio's
        self.change_reason = change_reason
        self.fresh_sent = False
        self.orca_on = False
        self.server: dict = {}              # the Hub's last answer to a state request
        self.build_unread = False           # the log says that the Hub's build cannot be read
        self.old_hub = False                # the Hub keeps no install record per slicer (an older release)
        self._tree_cache: dict[Path, str] = {}
        self._orca_system_fp: str | None = None

    def _tree_hash(self, path: Path) -> str:
        cached = self._tree_cache.get(path)
        if cached is None:
            cached = tree_hash(path, self._generated())
            self._tree_cache[path] = cached
        return cached

    def _generated(self) -> frozenset[str]:
        """The preset names the installed build lists, as the slicers' preset folders hold them (Bambu Studio's
        under base/): of two names the Hub takes for the same, these are sent (treehash)."""
        meta = statexml.read(self.d.installed / "BUILD.json")
        rows = meta.get("presets") if isinstance(meta, dict) else None
        names = [r["name"] for r in rows or [] if isinstance(r, dict) and isinstance(r.get("name"), str)]
        return frozenset(prefix + name for name in names for prefix in ("", "base/"))

    def log(self, msg: str) -> None:
        store.log(self.d, msg)
        if self.echo:
            self.echo(msg)

    def save(self) -> None:
        try:
            sync_io.save_state(self.d, self.st)
        except OSError as e:
            if not self.unsaved:
                self.unsaved = True
                where = f"{self.f.variant} user {self.f.user_id}" if self.f is not None else "Orca Slicer"
                self.log(f"{where}: its record could not be written: {store.plain_text(e)}")
            e.first_folder = True  # logged as the first folder's: no further folder is blamed for it
            raise

    def _first_writable(self, stamp: str, accept: dict | None = None, give_others: bool = True) -> None:
        """The first folder follows the further folders' rule: its record is written before anything is downloaded,
        backed up or installed for it. When it cannot be, the further folders still get build `stamp`, except those
        that need the first one's record: all of them while accepted updates wait to be noted in it, and any with
        names still held there."""
        try:
            self.save()
        except OSError:
            if give_others and not (accept or {}).get("base"):
                try:
                    self.secondaries(stamp, skip=set(self.st.get("owed_secondaries") or {}))
                except OSError:  # logged for its folder; the first folder's failure ends the run
                    pass
            raise

    def finish(self, outcome: str, detail: str, app: str = BAMBU, code: str | None = None) -> str:
        """Record final run outcome, update waiting/heartbeat state, and return `outcome`.
        `code` (a refusal's short tag) is kept in the state so the CLI can tell a refusal that heals itself
        from one that needs someone to act."""
        if outcome == "studio_running":
            detail = self._waiting(app, detail)
        self.log(f"{outcome}: {detail}")
        if self.role != "secondary" and sync_io.held_reports(self.st):
            self.log(paused_words(sync_io.held_reports(self.st)))
        self.st["last"] = {"outcome": outcome, "at": self.now, "detail": detail, **({"code": code} if code else {})}
        self.st.pop("last_error", None)
        self.save()
        if outcome == "studio_running":
            w = self.st["waiting"]
            self._heartbeat(outcome, w["since"], w["app"])
        else:
            if self.st.pop("waiting", None) is not None:
                self.save()
            hb = self.st.get("heartbeat") or {}
            told = hb.get("outcome")
            if outcome == "refused" and code == "empty_build":
                self._heartbeat(code, None, None)
            elif sync_io.held_reports(self.st):         # the Hub refuses an install report: not over yet
                self._heartbeat(REPORTED_FAILURES["server"], None, None)
            elif told == "empty_build" or hb.get("empty_build_pending"):
                installed = hb.get("empty_build_pending") == "installed" and outcome in ("installed", "uploaded", "up_to_date")
                if (outcome == "no_build" or installed) and self.now >= (hb.get("recovery_retry_at") or 0):
                    self._heartbeat(outcome, None, None)
            elif told == "studio_running" or told in REPORTED_FAILURES.values():
                self._heartbeat(outcome, None, None)
        return outcome

    def _waiting(self, app: str, detail: str) -> str:
        w = self.st.get("waiting") if isinstance(self.st.get("waiting"), dict) else {}
        since = w.get("since") if isinstance(w.get("since"), (int, float)) else self.now
        self.st["waiting"] = {"since": since, "skipped_runs": int(w.get("skipped_runs") or 0) + 1, "app": app}
        age = self.now - since
        if age < LOUD_AFTER:
            return detail
        stamp = (self.st.get("installed") or {}).get("stamp") or "never"
        return (
            f"WARNING: waiting {sync_io.format_age(age)} for {app} to close; presets not installed since {stamp} "
            f"(close {app} to let the sync run)"
        )

    def _heartbeat(self, outcome: str, since: float | None, app: str | None) -> None:
        if self.role == "secondary":
            return
        hb = self.st.get("heartbeat") or {}
        if (
            outcome in ("studio_running", "empty_build", REPORTED_FAILURES["server"])
            and hb.get("outcome") == outcome
            and self.now - float(hb.get("at") or 0) < HEARTBEAT_EVERY
        ):
            return
        self.st["heartbeat"] = _heartbeat_attempt(hb, outcome, self.now)
        self.save()
        try:
            self.c.heartbeat(outcome, since, app)
        except ApiError as e:
            # A rejected recovery should not repeat on every poll as the sync outcome changes.
            if outcome != "studio_running" and self.st["heartbeat"].get("empty_build_pending"):
                self.st["heartbeat"]["recovery_retry_at"] = self.now + HEARTBEAT_EVERY
                self.save()
            why = "the server does not take heartbeats (update Spoolwarden on the Hub)" if e.status == 404 else str(e)
            store.log(self.d, f"heartbeat not sent: {why}")
        except (Offline, CertChanged) as e:
            store.log(self.d, f"heartbeat not sent: {e}")
        else:
            if self.st["heartbeat"].pop("empty_build_pending", None):
                self.st["heartbeat"].pop("recovery_retry_at", None)
                self.save()

    def _state(self) -> dict:
        """The Hub's state as this run reads it (`_readable`)."""
        sent = self.c.state()
        server = _readable(sent)
        if sent.get("build") and not server["build"] and not self.build_unread:
            self.build_unread = True
            self.log("the Hub names a build in a form PC Sync cannot read; it is not installed")
        return server

    def _needs_upload(self, kind: str, here: str, server_hash) -> bool:
        if server_hash == here:
            return False
        rec = (self.st.get("uploaded") or {}).get(kind) or {}
        if rec.get("local") == here and rec.get("server") and rec.get("server") == server_hash:
            return False
        return not self._backed_off(kind, here)

    def _backed_off(self, kind: str, here: str | None) -> bool:
        rej = (self.st.get("rejected") or {}).get(kind) or {}
        return bool(rej) and rej.get("hash") in (None, here) and self.now - float(rej.get("at") or 0) < UPLOAD_BACKOFF

    def _failed(self, kind: str, here: str | None, err: str) -> None:
        self.st.setdefault("rejected", {})[kind] = {"kind": kind, "hash": here, "at": self.now, "error": err}
        self.save()

    def _partial(self, tree: str) -> str | None:
        """The build the Hub has no install report of although its presets are (partly) in this slicer: an
        interrupted install, or one whose report the Hub refused. Named in the live upload, so that the Hub does
        not take that build's values for in-app edits."""
        stamps = [sync_io.unknown_stamps(self.st).get(tree), sync_io.partial_stamps(self.st).get(tree)]
        return max((s for s in stamps if s), key=sync_diff.stamp_key, default=None)

    def _accepted(self, kind: str, here: str) -> set[str]:
        """The hashes of `kind` ("live" or "orca_live") that a build may be made from. While a refused report pauses
        that slicer's uploads, the Hub cannot get this PC's presets: the build it has is taken, and the install keeps
        what was changed here."""
        out = sync_diff.accepted_hashes(self.st, here, kind)
        if ("orca" if kind == "orca_live" else "base") in sync_io.paused_trees(self.st):
            held = (self.server.get("build") or {}).get(f"{kind}_hash")
            out |= {held} if held else set()
        return out

    def _send(self, kind: str, data: bytes, here: str) -> None:
        if ("orca" if kind.startswith("orca_") else "base") in sync_io.paused_trees(self.st):
            return                              # D64: the upload stays owed until the report is resolved or dismissed
        label = LABELS[kind]
        try:
            partial = self._partial("orca" if kind.startswith("orca_") else "base")
            if kind == "orca_live" and partial:
                res = self.c.upload(kind, data, partial=partial)
            elif kind != "live":
                res = self.c.upload(kind, data)
            elif self.st.get("fresh_owed"):
                kw = {"partial": partial} if partial else {}
                res = self.c.upload(kind, data, user_id=self.f.user_id, fresh=True, **kw)
                self.fresh_sent = True
                self.st.pop("fresh_owed", None)
                if not (isinstance(res, dict) and res.get("fresh") is True):
                    self.log(
                        "warning: the server did not confirm this Bambu Studio folder's first sync (update "
                        "Spoolwarden on the Hub); it may read this folder's presets as edits of the "
                        "other folder's install"
                    )
            elif partial:
                res = self.c.upload(kind, data, user_id=self.f.user_id, partial=partial)
            else:
                res = self.c.upload(kind, data, user_id=self.f.user_id)
        except ApiError as e:
            if e.status == 404 and kind.startswith("orca_"):
                self._orca_off(f"{ORCA_UNSUPPORTED} (404 for the {label} upload)", unsupported=True)
                return
            if e.status not in (400, 413):
                raise
            err = f"{e.status} {e.code}: {e.message}"
            if kind.startswith("orca_"):
                self.orca_failure = f"the server refused the {label} upload ({err})"
            self.st.setdefault("rejected", {})[kind] = {"kind": kind, "hash": here, "at": self.now, "error": err}
            self.save()
            self.log(f"the server refused the {label} upload ({err}); not sending this version again for {UPLOAD_BACKOFF // 3600} h")
            return

        self.uploaded = True
        if kind in ("live", "orca_live"):
            self.st.pop(f"{kind}_owed", None)
        (self.st.get("rejected") or {}).pop(kind, None)
        # RTA-X0295: the Hub answers an Orca upload with live_hash / system_hash (its route's own
        # key), not orca_live_hash / orca_system_hash; read the prefixed key first, then the route's.
        plain = "live_hash" if kind.endswith("live") else "system_hash"
        returned = (res.get(f"{kind}_hash") or res.get(plain)) if isinstance(res, dict) else None
        returned = returned if isinstance(returned, str) else None
        prev = (self.st.get("uploaded") or {}).get(kind) or {}
        entry = {"local": here, "server": returned}
        if kind == "orca_system" and self._orca_system_fp is not None:
            entry["stat"] = self._orca_system_fp
        self.st.setdefault("uploaded", {})[kind] = entry
        self.save()
        extra = f"{self.f.variant} user {self.f.user_id}" if kind == "live" else ""
        self.log(f"uploaded the {label} ({len(data)} bytes{', ' + extra if extra else ''})")
        if returned and returned != here and not (prev.get("local") == here and prev.get("server") == returned):
            self.log(f"the server's hash of the {label} differs from this PC's")

    def _send_orca(self, kind: str, data: bytes, here: str, unread: OSError | None) -> None:
        """_send for Orca Slicer. With Bambu Studio already failed, a failure here is kept to be named with that
        one, which ends the run. Not a 401 or a changed certificate: those end the run as they do without it, and
        carry Bambu Studio's failure (`beside`) for the command line's words."""
        try:
            self._send(kind, data, here)
        except (ApiError, Offline, CertChanged, OSError) as e:
            if unread is None or (isinstance(e, ApiError) and e.code == "other_pc"):
                raise
            if isinstance(e, CertChanged) or (isinstance(e, ApiError) and e.status == 401):
                e.beside = unread
                raise
            self.orca_failure = f"{LABELS[kind]} not uploaded: {store.plain_text(e)}"
            self.log(self.orca_failure)

    def _raise_unread(self, unread: OSError | None) -> None:
        """End the run with Bambu Studio's failure; `also` carries Orca Slicer's, for the command line's words."""
        if unread is None:
            return
        if self.orca_failure:
            unread.also = self.orca_failure
        raise unread

    def _note_left_out(self, app: str) -> None:
        """Keep the names of `app` that are not uploaded for `status`, and log each one once. The other slicer's
        names are kept as they are, so a folder of one that cannot be read does not touch the other."""
        if app == BAMBU:
            keys = ("live", "system")  # upload kinds of this slicer
            trees = ([(self.f.user_filament, ""), (self.f.system_filament, "")]  # (folder, prefix inside the zip)
                     if self.f is not None else [])
        else:
            keys = ("orca_live", "orca_system")
            trees = ([(self.o.user_filament, ""), (self.o.system_bbl, "BBL/filament/")]
                     if self.orca_on and self.o is not None else [])
        pack = self.st.get("orca_pack") if app == ORCA and trees else None
        if pack and self.o.system_opc is None:
            pack = None
        if pack:    # the system presets come out of BBL.opc (or it cannot be read): the folder is not sent
            trees[1] = (None, "")
        generated = self._generated()
        mine = [f'{LABELS[key]}: "{_shown(rel)}"' + (f' ("{_shown(other)}" was sent in its place)' if other else "")
                for key, (root, prefix) in zip(keys, trees) if root is not None
                for rel, other in left_out_for(root, prefix, generated)]
        if pack:
            mine += [f'{LABELS["orca_system"]}: "{_shown(name)}"' for name in pack["left_out"]]
        before = self.st.get("left_out") or []
        others = [n for n in before if not n.startswith(tuple(f"{LABELS[key]}: " for key in keys))]
        new = [n for n in mine if n not in before]
        if new:
            self.log(f"{LEFT_OUT}: {'; '.join(new)}")
        now = mine + others if app == BAMBU else others + mine
        if now != before:
            self.st["left_out"] = now
            self.save()

    def _pack_orca_system(self, stat: str, stored) -> tuple[bytes, str] | None:
        """(zip, hash) of Orca's system presets, keeping in the state what BBL.opc gave. A pack that cannot be
        read: None, so the Hub keeps the last good upload (`stored`); a Hub that has none yet gets the library's list
        alone."""
        info: dict = {}
        was = self.st.get("orca_pack")
        try:
            packed = zips.orca_system(self.o, SYSTEM_MAX, info=info)
        except orca_opc.OpcError as e:
            why = f"{self.o.system_opc.name} cannot be read: {e}"
            if not was or was.get("stat") != stat:
                self.log(f"Orca Slicer's Bambu presets not uploaded: {why}")
            self.st["orca_pack"] = {"stat": stat, "error": why, "left_out": []}
            self.save()
            if stored or self.o.library_opc is None:
                return None
            return zips.orca_system(self.o, SYSTEM_MAX, bambu=False)
        now = None if info["left_out"] is None else {"stat": stat, "error": None, "left_out": info["left_out"]}
        if now != was:
            self.st.pop("orca_pack", None)
            if now is not None:
                self.st["orca_pack"] = now
            self.save()
        return packed

    def upload_live(self) -> None:
        unread = None  # Bambu Studio's failure, raised once Orca Slicer is done
        if self.f is not None:
            try:
                self._note_left_out(BAMBU)
                here = self._tree_hash(self.f.user_filament)
                data = zips.pack(self.f.user_filament, LIVE_MAX, self._generated())
            except OSError as e:
                if not self.orca_on:  # no other slicer to go on with: the CLI names the file
                    raise
                self.log(f"{BAMBU} live presets not uploaded: {store.plain_text(e)}")
                unread = e
            else:
                self._send("live", data, here)
        if not self.orca_on:
            self._note_left_out(ORCA)  # drops the names of a slicer that is not synced
        elif self.o is not None:
            h = None
            try:
                self._note_left_out(ORCA)
                h = self._tree_hash(self.o.user_filament)
                data = zips.pack(self.o.user_filament, LIVE_MAX, self._generated())
            except (zips.TooLarge, OSError) as e:
                self._failed("orca_live", h, str(e))
                self.orca_failure = f"Orca Slicer live presets not uploaded: {store.plain_text(e)}"
                self.log(f"Orca Slicer live presets not uploaded: {e}; not tried again for {UPLOAD_BACKOFF // 3600} h")
            else:
                self._send_orca("orca_live", data, h, unread)
        self._raise_unread(unread)  # the failure path of the command line, as without Orca Slicer

    def _orca_off(self, note: str, unsupported: bool = False) -> None:
        self.orca_on = False
        prev = self.st.get("orca") or {}
        rec = {"note": note, "at": self.now}
        if unsupported:
            rec["unsupported_at"] = self.now
        elif prev.get("note") == note and prev.get("at"):
            rec["at"] = prev["at"]
        self.st["orca"] = rec
        self.save()
        if prev.get("note") != note:
            self.log(note)

    def _orca_wanted(self, server: dict) -> bool:
        if self.o is None:
            self.st.pop("orca", None)
            return False
        if "orca_live_hash" not in server:
            self._orca_off(ORCA_UNSUPPORTED)
            return False
        if server.get("orca_target") is not True:
            self._orca_off(ORCA_NO_TARGET)
            return False
        prev = self.st.get("orca") or {}
        if prev.get("unsupported_at") and self.now - float(prev["unsupported_at"]) < UPLOAD_BACKOFF:
            return False
        if prev:
            self.st.pop("orca", None)
            self.save()
        return True

    def uploads(self, server: dict) -> str | None:
        """Pack and upload changed live/system preset trees for Bambu Studio and Orca Slicer."""
        self.orca_on = self._orca_wanted(server)
        unread = None  # Bambu Studio's failure, raised once Orca Slicer is done
        here = system = None
        live_zip = sys_zip = None
        if self.f is None:
            self._note_left_out(BAMBU)  # drops the names of a slicer that is gone
        else:
            try:
                self._note_left_out(BAMBU)
                here = self._tree_hash(self.f.user_filament)
                system = self._tree_hash(self.f.system_filament)
                owed = bool(self.st.get("live_owed") or self.st.get("fresh_owed"))
                live_zip = zips.pack(self.f.user_filament, LIVE_MAX, self._generated()) if owed or self._needs_upload("live", here, server.get("live_hash")) else None
                sys_zip = zips.pack(self.f.system_filament, SYSTEM_MAX, self._generated()) if self._needs_upload("system", system, server.get("system_hash")) else None
            except OSError as e:
                if not self.orca_on:  # no other slicer to go on with: the CLI names the file
                    raise
                self.log(f"{BAMBU} not synced this run: {store.plain_text(e)}")
                unread = e
                live_zip = sys_zip = None

        orca: list[tuple[str, bytes, str]] = []
        self._orca_system_fp = None
        if not self.orca_on:
            self._note_left_out(ORCA)  # drops the names of a slicer that is not synced
        else:
            kind, h = "orca_live", None
            try:
                self._note_left_out(ORCA)
                h = olive = self._tree_hash(self.o.user_filament)
                owed = self.st.get("orca_live_owed") and not self._backed_off("orca_live", olive)
                if owed or self._needs_upload("orca_live", olive, server.get("orca_live_hash")):
                    orca.append(("orca_live", zips.pack(self.o.user_filament, LIVE_MAX, self._generated()), olive))
                elif server.get("orca_live_hash") != olive and self._backed_off("orca_live", olive):
                    self.orca_on = False
                    self.log(f"Orca Slicer not synced this run: its live presets were refused or could not be sent less than {UPLOAD_BACKOFF // 3600} h ago")

                kind, h = "orca_system", None
                if self.orca_on and not self._backed_off("orca_system", None):
                    osys_fp = sync_slicers.orca_system_fingerprint(self.o)
                    rec = (self.st.get("uploaded") or {}).get("orca_system") or {}
                    rej = (self.st.get("rejected") or {}).get("orca_system")
                    server_osys = server.get("orca_system_hash")
                    cached_ok = (
                        not rej
                        and rec.get("stat") == osys_fp
                        and isinstance(rec.get("local"), str)
                        and (server_osys == rec["local"] or (rec.get("server") and rec.get("server") == server_osys))
                    )
                    bad = self.st.get("orca_pack") or {}     # an unreadable pack is read again once it changes
                    held = bool(server_osys and bad.get("error") and bad.get("stat") == osys_fp)
                    stored = server_osys or server.get("orca_system_stored")  # also with no sync PC
                    packed = None if cached_ok or held else self._pack_orca_system(osys_fp, stored)
                    if packed is not None:
                        self._note_left_out(ORCA)  # the pack's names are known only now
                        osys_zip, osys = packed
                        if self._needs_upload("orca_system", osys, server_osys):
                            self._orca_system_fp = osys_fp
                            orca.append(("orca_system", osys_zip, osys))
                        elif not rej and (
                            server_osys == osys
                            or (rec.get("local") == osys and rec.get("server") and rec.get("server") == server_osys)
                        ):
                            self.st.setdefault("uploaded", {})["orca_system"] = {"local": osys, "server": server_osys, "stat": osys_fp}
                            self.save()
            except (zips.TooLarge, OSError) as e:
                self._failed(kind, h, str(e))
                self.orca_failure = f"Orca Slicer not synced this run: {store.plain_text(e)}"
                self.log(f"Orca Slicer not synced this run: {e}; not tried again for {UPLOAD_BACKOFF // 3600} h")
                self.orca_on, orca = False, []

        if live_zip is not None:
            self._send("live", live_zip, here)
        if sys_zip is not None:
            self._send("system", sys_zip, system)
        for kind, data, h in orca:
            if self.orca_on:
                self._send_orca(kind, data, h, unread)
                if unread is not None and self.orca_failure:
                    break  # one failed upload is enough to name; the Hub may be out of reach
                if kind == "orca_live" and self._backed_off("orca_live", h):
                    self.orca_on = False
        self._raise_unread(unread)  # nothing is compared or installed with a folder that could not be read
        return here

    def orca_accepted(self) -> set[str] | None:
        if not self.orca_on or self.o is None:
            return None
        return self._accepted("orca_live", self._tree_hash(self.o.user_filament))

    def _asked(self, here: str | None) -> bool:
        """A rebuild was requested for exactly these presets, and no build was installed since."""
        req = self.st.get("requested") or {}
        orca = self._tree_hash(self.o.user_filament) if self.orca_on and self.o is not None else None
        return bool(req) and req.get("live_hash") == here and req.get("orca_live_hash") == orca

    def _hub_lacks_edits(self) -> bool:
        """Every in-app change since the last install is in a slicer whose install report the Hub refused: no
        rebuild can contain it before the Hub takes one."""
        unknown = sync_io.unknown_stamps(self.st)
        return not (("base" not in unknown and sync_diff.changed_since_install(self.d, self.f, None, orca_on=False))
                    or ("orca" not in unknown and sync_diff.changed_since_install(self.d, None, self.o, orca_on=self.orca_on)))

    def _edits_words(self, stamp: str) -> str:
        """The status words once a rebuild is asked for the in-app changes made since build `stamp` went in. A
        paused slicer's changes are not uploaded (D64), so they are not said to be sent."""
        paused = sync_io.paused_trees(self.st)
        if not paused:
            apps = sync_slicers.format_apps(self.f is not None, self.orca_on)
            return f"build {stamp} is installed; your {apps} changes since then were sent and a rebuild asked for"
        changed = {"base": sync_diff.changed_since_install(self.d, self.f, None, orca_on=False),
                   "orca": sync_diff.changed_since_install(self.d, None, self.o, orca_on=self.orca_on)}
        sent, kept = (" and ".join(app for tree, app in (("base", BAMBU), ("orca", ORCA))
                                   if changed[tree] and (tree in paused) == held) for held in (False, True))
        words = [f"your {sent} changes since then were sent and a rebuild asked for"] if sent else []
        if kept:
            words.append(f"your {kept} changes since then stay on this PC while uploads are paused")
        if not sent:
            words.append("a rebuild was asked for")
        return f"build {stamp} is installed; {'; '.join(words)}"

    def _uploaded_words(self, stamp: str) -> str:
        """The status words once presets were uploaded and build `stamp` is in. The server is not said to have a
        paused slicer's presets (D64)."""
        paused = sync_io.paused_trees(self.st)
        synced = (("base", BAMBU, self.f is not None), ("orca", ORCA, self.orca_on))
        sent, kept = (" and ".join(app for tree, app, on in synced if on and (tree in paused) == held)
                      for held in (False, True))
        if not kept:
            return f"build {stamp} is installed; the server has your latest presets"
        return (f"build {stamp} is installed; the server has your latest {sent} presets; "
                f"your {kept} changes since then stay on this PC while uploads are paused")

    def request(self, here: str | None) -> bool:
        """Ask for a rebuild unless one was requested less than REQUEST_RETRY ago for the same presets."""
        req = self.st.get("requested") or {}
        orca = self._tree_hash(self.o.user_filament) if self.orca_on and self.o is not None else None
        if self._asked(here) and self.now - float(req.get("at") or 0) < REQUEST_RETRY:
            return False
        if here is None or orca is not None:
            self.c.rebuild(here, orca)
        else:
            self.c.rebuild(here)
        self.st["requested"] = {"at": self.now}
        if here is not None:
            self.st["requested"]["live_hash"] = here
        if orca is not None:
            self.st["requested"]["orca_live_hash"] = orca
        self.save()
        return True

    def _deliver(self, stamp: str, trees: list[str], written: dict | None, install_id: str | None) -> None:
        """Send one install report; a retry sends the same ID and body."""
        kw = {"install_id": install_id} if install_id else {}
        self.c.installed(stamp, trees, written=written, **kw)
        sync_io.install_known(self.st, stamp, trees)

    def report(self, stamp: str, trees: list[str] | None = None, written: dict | None = None,
               install_id: str | None = None) -> None:
        """Report one installation. It stays first in line until the Hub answers; one the Hub refuses is held until
        the Hub takes it or the user dismisses it, and pauses the uploads of its slicers meanwhile (D64). Newer builds
        and the other slicer go on."""
        trees = list(trees) if trees else (["base"] if self.f is not None else ["orca"])
        written = written if isinstance(written, dict) else None
        self.st.update(zip(REPORT_KEYS, (stamp, trees, written, install_id)))
        self.save()
        try:
            self._deliver(stamp, trees, written, install_id)
        except ApiError as e:
            if e.status in REPORT_REFUSED:
                row = {"stamp": stamp, "trees": trees, "written": written, "install_id": install_id, "error": str(e),
                       "since": self.now, "tried": self.now, "old_hub": self.old_hub}
                sync_io.set_held_reports(self.st, [*sync_io.held_reports(self.st), row])
                self.log(f"the Hub refused the install report of build {stamp} ({e}); it is kept and sent again later")
            elif e.status == 404:
                sync_io.forget_report(self.st, {"stamp": stamp, "trees": trees, "written": written})
                self.log(f"build {stamp} is no longer on the server; its install was not recorded there")
            else:
                raise
        for key in REPORT_KEYS:
            self.st.pop(key, None)
        self.save()

    def _retry_held(self) -> bool:
        """Send the refused install reports that are due again, oldest first; True when the Hub took one. Its presets
        are then newer than the Hub's copy of the folder as far as the Hub knows, so that upload is owed again. The
        wait doubles up to HELD_RETRY_MAX; an updated Hub gets them at once. A Hub that is busy or failing has not
        refused again: the rest of the run goes on."""
        taken = False
        for row in sync_io.held_reports(self.st):
            if row not in sync_io.held_reports(self.st):    # a newer one was taken
                continue
            since = min(float(row.get("since") or self.now), self.now)      # the PC's clock may have been ahead
            tried = float(row.get("tried") or since)
            updated = bool(row.get("old_hub")) and not self.old_hub
            if not updated and 0 <= self.now - tried < min(tried - since, HELD_RETRY_MAX):
                continue
            error = None
            try:
                self._deliver(row["stamp"], row["trees"], row.get("written"), row.get("install_id"))
            except ApiError as e:
                if e.status in REPORT_BUSY or e.status >= 500:
                    self.log(f"the install report of build {row['stamp']} could not be sent ({e}); trying again next run")
                    break
                if e.status not in (*REPORT_REFUSED, 404):
                    raise
                error = e
            left = sync_io.held_reports(self.st)
            if error is None:
                taken = True
                left.remove(row)
                if "base" in row["trees"] and self.f is not None:
                    self.st["live_owed"] = True
                if "orca" in row["trees"] and self.o is not None:
                    self.st["orca_live_owed"] = True
                self.log(f"the Hub took the install report of build {row['stamp']}")
            elif error.status == 404:
                left.remove(row)
                sync_io.forget_report(self.st, row)
                self.log(f"build {row['stamp']} is no longer on the server; its install was not recorded there")
            else:
                left[left.index(row)] = {**row, "error": str(error), "since": since, "tried": self.now, "old_hub": self.old_hub}
                if str(error) != row.get("error"):
                    self.log(f"the Hub refused the install report of build {row['stamp']} again ({error})")
            sync_io.set_held_reports(self.st, left)
            self.save()
        return taken

    def _download(self, stamp: str, work: Path):
        data = self.c.build(stamp)
        build_dir = work / "build"
        try:
            return build_dir, zips.unpack_build(data, build_dir)
        except ValueError as e:
            return None, f"build {stamp}: {store.plain_text(e)}"

    def _install(self, stamp: str, build_dir: Path, resuming: bool, with_orca: bool = True, accept: dict | None = None) -> str:
        with_orca = with_orca and self.o is not None
        kw = {"orca": self.o, "orca_running": self.orca_running} if with_orca else {}
        if accept:
            kw["accept"] = accept
        if self.role == "secondary":
            kw["secondary"] = True
        elif unknown := tuple(sorted(sync_diff.installs_unknown_to_hub(self.st, self.server, self.d))):
            kw["keep"] = unknown
            if with_orca and "orca" in unknown and self.st.get("orca_folder") not in (None, str(self.o.user_filament)):
                sync_io.forget_orca_proof(self.d, self.st)
        try:
            res = self.install_fn(
                build_dir, self.f, self.d, running=self.running,
                stamp_now=sync_io.format_backup_stamp(self.now),
                before_write=lambda backup: sync_io.write_marker(self.d, stamp, backup, with_orca, self.now, accept),
                **kw,
            )
        except installer.Refused as e:
            if e.code == "studio_running":
                if not resuming:
                    sync_io.clear_marker(self.d)
                app = ORCA if e.reason == installer.ORCA_RUNNING else BAMBU
                return self.finish("studio_running", f"{app} started; build {stamp} not installed yet", app)
            sync_io.clear_marker(self.d)
            detail = f"install of build {stamp} refused ({e.code}): {e.reason}"
            if e.code == "empty_build":
                # RTA-X0158: the Hub built no presets for the slicers on this PC; the same build comes back
                # every run until the Hub builds some, so say what to do instead of passing as a success.
                detail += ("; the Hub built no presets for the slicers on this PC. Check the product lines and "
                           "printers on the Hub (sudo spoolwarden presets status)")
                return self.finish("refused", detail, code="empty_build")
            if e.code == "stale_build" and self.role != "secondary" and self.request(self._tree_hash(self.f.user_filament) if self.f is not None else None):
                detail += "; asked for a rebuild"
            return self.finish("refused", detail)

        if self.f is not None:
            self._tree_cache.pop(self.f.user_filament, None)
        if self.o is not None:
            self._tree_cache.pop(self.o.user_filament, None)
        sync_io.clear_marker(self.d)
        trees = (["base"] if self.f is not None else []) + (["orca"] if with_orca and store.win_long_path(build_dir / "orca").is_dir() else [])
        sync_io.clear_partial(self.d, self.st, trees)

        self.st["stale"] = list(res.stale)
        installed_orca = list(getattr(res, "installed_orca", []) or [])
        stale_orca = list(getattr(res, "stale_orca", []) or [])
        if self.o is not None:
            self.st["stale_orca"] = stale_orca
        if "orca" in trees:
            self.st["orca_folder"] = str(self.o.user_filament)      # the folder that the snapshot's Orca part is about
        self.st.pop("requested", None)
        install_id = uuid.uuid4().hex               # this installation, in every delivery of its report
        written = {}
        if "base" in trees:
            written["base"] = list(res.installed)
        if "orca" in trees:
            written["orca"] = installed_orca
        for tree, names in (getattr(res, "holding", None) or {}).items():   # the build's copy, apart from the edits
            written[tree] = sorted({*written.get(tree, []), *names})
        edits = getattr(res, "edits", None) or {}
        kept = list(getattr(res, "kept", []) or []) + list(getattr(res, "kept_orca", []) or [])
        before = self.st.get("installed") if isinstance(self.st.get("installed"), dict) else {}
        same = before if before.get("stamp") == stamp else {}       # the same build went into the other slicer before
        self.st["installed"] = {
            "stamp": stamp, "at": self.now, "trees": [t for t in sync_io.TREES if t in trees or t in (same.get("trees") or [])],
            "orca_synced": bool(with_orca or same.get("orca_synced"))}

        if self.role == "secondary":
            prev_acc = self.st.get("local_accepted") or {}
            same_stamp = isinstance(prev_acc, dict) and prev_acc.get("stamp") == stamp
            merged_acc: dict[str, list[str]] = {}
            for tree in ("base", "orca"):
                names = set(prev_acc.get(tree) or []) if same_stamp else set()
                if accept and tree in trees:
                    names.update(accept.get(tree) or [])
                if names:
                    merged_acc[tree] = sorted(names)
            if merged_acc:
                self.st["local_accepted"] = {"stamp": stamp, **merged_acc}
            else:
                self.st.pop("local_accepted", None)
        else:
            # Save recovery with the local install before the report or live upload can go offline.
            hb = self.st.get("heartbeat") or {}
            if hb.get("outcome") == "empty_build" or hb.get("empty_build_pending"):
                hb["empty_build_pending"] = "installed"
            self.st.update(zip(REPORT_KEYS, (stamp, trees, written, install_id)))
            if self.f is not None:
                self.st["live_owed"] = True
            if installed_orca:
                self.st["orca_live_owed"] = True

        self.st["differing"] = list(getattr(res, "differing", []) or [])
        # before the report is recorded and sent: the Hub stops offering these updates once it has it
        self._owe_secondaries((accept or {}).get("base"), stamp)
        self.save()
        for f in self.sec:
            try:
                self._write_secondary(f)
            except OSError as e:  # the names stay in this state; secondaries() tries again
                self.log(f"{f.variant} user {f.user_id}: its record could not be written yet: {store.plain_text(e)}")
        if res.stale:
            self.log(f"{len(res.stale)} presets are no longer generated{STALE_WHY}; delete them in Bambu Studio: {', '.join(res.stale)}")
        if stale_orca:
            self.log(f"{len(stale_orca)} Orca Slicer presets are no longer generated{STALE_WHY}; delete them in Orca Slicer: {', '.join(stale_orca)}")
        if kept:
            self.log(f"{len(kept)} presets are already in the slicer and were left as they are (their updates, if any, are listed on the Hub: spoolwarden presets status)")
        for tree, app in (("base", BAMBU), ("orca", ORCA)):
            doubt = (edits.get(tree) or {}).get("unproven") or {}
            own = {n for n, keys in (edits.get(tree) or {}).get("edited", {}).items()
                   if set(keys) - set((doubt.get(n) or {}).get("keys", []))} | set((edits.get(tree) or {}).get("deleted", []))
            if own and tree in trees:
                self.log(f"{len(own)} presets you changed or deleted in {app} are not so in build {stamp}, because the "
                         f"Hub had no report of the install before; they stay as you have them: {', '.join(sorted(own))}")
            if doubt and tree in trees:
                self.log(f"{len(doubt)} presets in {app} differ from build {stamp}, and this PC has no record that tells "
                         f"your changes from older generated values; they stay as they are. To take the generated values, "
                         f"accept the updates on the Hub: {', '.join(sorted(doubt))}")
        if self.f is not None:
            self._log_differing(self.f, stamp, self.st["differing"])
        if self.role != "secondary":
            self.report(stamp, trees, written, install_id)
            self.upload_live()
        self.secondaries(stamp, build_dir)
        backup_name = res.backup.name if res.backup is not None else (res.backup_orca.name if res.backup_orca is not None else "none")
        if self.f is None:
            return self.finish("installed", f"installed build {stamp} ({len(installed_orca)} Orca Slicer presets written, {len(kept)} kept, backup {backup_name})")
        orca_msg = f", {len(installed_orca)} Orca Slicer presets" if installed_orca else ""
        return self.finish("installed", f"installed build {stamp} ({len(res.installed)} presets{orca_msg} written, {len(kept)} kept, backup {backup_name})")

    def install(self, stamp: str, accepted: set[str], accept: dict | None = None, orca_extra: set | None = None, updates_only: bool = False) -> str:
        self._first_writable(stamp, accept)
        work = Path(tempfile.mkdtemp(prefix=".download.", suffix=".tmp", dir=store.win_long_path(self.d.base, tree=True)))
        try:
            build_dir, meta = self._download(stamp, work)
            if build_dir is None:
                return self.finish("refused", meta)
            if meta.get("stamp") not in (None, stamp) or (self.f is not None and meta.get("live_hash") not in (None, *accepted)):
                return self.finish("refused", f"build {stamp}: its BUILD.json does not match the server's state")
            orca_ok = self.orca_accepted()
            if orca_ok is not None and orca_extra:
                orca_ok |= orca_extra
            with_orca = orca_ok is not None and meta.get("orca_live_hash") in orca_ok
            if not with_orca and self.o is not None and store.win_long_path(build_dir / "orca").is_dir():
                why = "Orca Slicer is not synced this run" if orca_ok is None else "the build was not made from your current Orca Slicer presets"
                if self.f is None:
                    return self.finish("refused", f"build {stamp}: {why}")
                self.log(f"Orca presets not installed this run ({why}); Bambu Studio presets are")
            if accept and not with_orca:
                accept = {t: v for t, v in accept.items() if t != "orca"} or None
            if updates_only and not accept:
                self.secondaries(stamp, build_dir)
                return self.finish("up_to_date", f"build {stamp} is installed; the accepted Orca Slicer updates wait until its presets can be installed")
            return self._install(stamp, build_dir, resuming=False, with_orca=with_orca, accept=accept)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def resume(self, marker: dict) -> str | None:
        stamp = marker["stamp"]
        self._first_writable(stamp, give_others=False)  # the others get the current build after this one
        work = Path(tempfile.mkdtemp(prefix=".download.", suffix=".tmp", dir=store.win_long_path(self.d.base, tree=True)))
        try:
            try:
                build_dir, meta = self._download(stamp, work)
            except ApiError as e:
                if e.status != 404:
                    raise
                sync_io.clear_marker(self.d)
                self.log(f"build {stamp} of the interrupted install is no longer on the server; not resuming it")
                return None
            if build_dir is None:
                sync_io.clear_marker(self.d)
                self.log(f"interrupted install not resumed: {meta}")
                return None
            if marker.get("trees") == ["orca"]:     # Bambu Studio's folder changed since: only a proof for Orca Slicer
                if store.win_long_path(build_dir / "orca").is_dir():
                    sync_io.keep_partial(self.d, self.st, stamp, build_dir, self.now, ("orca",))
                sync_io.clear_marker(self.d)
                self.log(f"interrupted install of build {stamp} not resumed: the Bambu Studio folder changed")
                return None
            backup_name = str(marker.get("backup") or "\0missing")
            edited = (
                sync_diff.find_edited_presets(build_dir / "base", self.f.user_filament / "base", self.d.backups / backup_name / "base")
                if self.f is not None
                else []
            )
            edited_orca = (
                sync_diff.find_edited_presets(build_dir / "orca", self.o.user_filament, self.d.orca_backups / backup_name)
                if self.o is not None and store.win_long_path(build_dir / "orca").is_dir() and marker.get("orca", True) is not False
                else []
            )
            if edited or edited_orca:
                went = [("base", self.f is not None), ("orca", self.o is not None and marker.get("orca", True) is not False)]
                sync_io.keep_partial(self.d, self.st, stamp, build_dir, self.now,
                                     tuple(t for t, on in went if on and store.win_long_path(build_dir / t).is_dir()))
                sync_io.clear_marker(self.d)
                where = ([f"edited in Bambu Studio since: {', '.join(edited[:20])}"] if edited else []) + (
                    [f"edited in Orca Slicer since: {', '.join(edited_orca[:20])}"] if edited_orca else []
                )
                self.log(f"interrupted install of build {stamp} not resumed: " + "; ".join(where))
                return None
            self.log(f"finishing the interrupted install of build {stamp}")
            acc = marker.get("accept") if isinstance(marker.get("accept"), dict) else None
            return self._install(stamp, build_dir, resuming=True, with_orca=marker.get("orca", True) is not False, accept=acc)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _waiting_outcome(self) -> str:
        return self.finish("waiting", f"waiting for the rebuild asked at {sync_io.format_timestamp(self.st['requested']['at'])}")

    def run(self) -> str:
        """Execute one full sync run (primary or secondary role)."""
        if self.f is not None and self.running():
            return self.finish("studio_running", "Bambu Studio is open; trying again next run")
        if self.f is not None:
            self.check_folder()
        server = self.server = self._state()
        if self.role == "secondary":
            return self._run_secondary(server)
        owner, you = server.get("owner"), server.get("you")
        if owner not in (None, you):
            device = hub_text(owner) if isinstance(owner, str) else "that PC Sync cannot read"
            return self._other_pc(f"the server's sync PC is device {device}")
        if self._orca_wanted(server) and self.orca_running():
            return self.finish("studio_running", "Orca Slicer is open; trying again next run", ORCA)

        self.old_hub = "installed_trees" not in server      # before a resumed install reports
        marker = sync_io.read_valid_marker_or_clear(self.d)
        if marker is not None:
            done = self.resume(marker)
            if done is not None:
                return done
            server = self.server = self._state()

        taken = self._retry_held()
        pending = self.st.get("report")
        if pending:
            self.report(*(self.st.get(key) for key in REPORT_KEYS))
        if taken or pending:
            server = self.server = self._state()

        here = self.uploads(server)
        if self.fresh_sent or (self.uploaded and server.get("owner") is None):     # the Hub forgot the old PC's install
            server = self.server = self._state()

        build = server.get("build")
        if not build:
            sent = self.request(here)
            return self.finish("uploaded" if self.uploaded else "no_build", "no build on the server yet" + ("; asked for one" if sent else ""))

        stamp = build.get("stamp")
        if sync_diff.installed_here(self.st, server, self.d, stamp, "base" if self.f is not None else "orca"):
            done = self._orca_catch_up(stamp, build, here, server) if self.f is not None else None
            if done is not None:
                return done
            changed = sync_diff.changed_since_install(self.d, self.f, self.o, orca_on=self.orca_on)
            asked_at = float((self.st.get("requested") or {}).get("at") or 0)
            if changed and self._asked(here) and self.now - asked_at >= REQUEST_RETRY and self._hub_lacks_edits():
                changed = False                 # asked once; the edits stay here, and nothing waits for them
            if changed:
                if self.request(here):
                    return self.finish("rebuild_requested", self._edits_words(stamp))
                return self._waiting_outcome()
            accept = sync_diff.accepted_updates_for_stamp(server, stamp, has_bambu=self.f is not None, orca_on=self.orca_on)
            accept = sync_diff.without_held(self.st, stamp, accept)
            if sync_diff.without_unproven(self.d, stamp, accept):
                self.log(f"writing {sum(len(v) for v in accept.values())} updates you accepted for build {stamp}")
                accepted_set = (sync_diff.accepted_hashes(self.st, here) | {build.get("live_hash")}) if here is not None else set()
                return self.install(stamp, accepted_set, accept, orca_extra={build.get("orca_live_hash")}, updates_only=True)
            self.secondaries(stamp)
            if self.uploaded:
                return self.finish("uploaded", self._uploaded_words(stamp))
            return self.finish("up_to_date", f"build {stamp} is installed")

        if self.f is None:
            orca_ok = self.orca_accepted()
            if orca_ok is None:
                note = (self.st.get("orca") or {}).get("note") or "Orca Slicer is not synced this run"
                return self.finish("uploaded" if self.uploaded else "up_to_date", note)
            if build.get("orca_live_hash") not in orca_ok:
                if self.request(here):
                    return self.finish("rebuild_requested", f"build {stamp} predates your latest {sync_slicers.format_apps(False, self.orca_on)} presets; asked for a rebuild")
                return self._waiting_outcome()
            return self.install(stamp, set(), sync_diff.accepted_updates_for_stamp(server, stamp, has_bambu=False, orca_on=self.orca_on))

        accepted = self._accepted("live", here)
        if build.get("live_hash") not in accepted:
            if self.request(here):
                return self.finish("rebuild_requested", f"build {stamp} predates your latest {sync_slicers.format_apps(True, self.orca_on)} presets; asked for a rebuild")
            return self._waiting_outcome()
        orca_ok = self.orca_accepted()
        if orca_ok is not None and "orca_live_hash" in build and build["orca_live_hash"] not in orca_ok and self.request(here):
            self.log(f"build {stamp} predates your latest Orca Slicer presets; asked for a rebuild")
        return self.install(stamp, accepted, sync_diff.accepted_updates_for_stamp(server, stamp, has_bambu=True, orca_on=self.orca_on))

    def _run_secondary(self, server: dict) -> str:
        if self._orca_wanted(server) and self.orca_running():
            return self.finish("studio_running", "Orca Slicer is open; trying again next run", ORCA)
        marker = sync_io.read_valid_marker_or_clear(self.d)
        if marker is not None:
            done = self.resume(marker)
            if done is not None:
                return done
            server = self._state()

        self.orca_on = self._orca_wanted(server)
        build = server.get("build")
        if not build:
            return self.finish("no_build", "no build on the server yet")
        stamp = build.get("stamp")
        if server.get("without_studio") and self.f is not None and not self.orca_on:
            return self.finish("no_build", NO_BAMBU_BUILD)
        if (self.st.get("installed") or {}).get("stamp") == stamp:
            if self.f is not None and self.orca_on and not sync_diff.orca_went_in(self.st, self.d, stamp):
                return self._install_secondary(stamp, server)
            accept = sync_diff.accepted_updates_for_stamp(server, stamp, has_bambu=self.f is not None, orca_on=self.orca_on)
            unapplied = sync_diff.unapplied_secondary_accepted(self.st, stamp, accept) if accept else {}
            if unapplied:
                self.log(f"writing {sum(len(v) for v in unapplied.values())} updates you accepted for build {stamp}")
                return self._install_secondary(stamp, server, accept=unapplied)
            self.secondaries(stamp)
            return self.finish("up_to_date", f"build {stamp} is installed")
        if self.f is None and not self.orca_on:
            return self.finish("up_to_date", (self.st.get("orca") or {}).get("note") or "Orca Slicer is not synced this run")
        return self._install_secondary(stamp, server)

    def _install_secondary(self, stamp: str, server: dict, accept: dict | None = None) -> str:
        if accept is None:
            accept = sync_diff.accepted_updates_for_stamp(server, stamp, has_bambu=self.f is not None, orca_on=self.orca_on)
        self._first_writable(stamp, accept)
        work = Path(tempfile.mkdtemp(prefix=".download.", suffix=".tmp", dir=store.win_long_path(self.d.base, tree=True)))
        try:
            build_dir, meta = self._download(stamp, work)
            if build_dir is None:
                return self.finish("refused", meta)
            if meta.get("stamp") not in (None, stamp):
                return self.finish("refused", f"build {stamp}: its BUILD.json does not match the server's state")
            with_orca = self.orca_on and self.o is not None and store.win_long_path(build_dir / "orca").is_dir()
            if not with_orca and self.o is not None and store.win_long_path(build_dir / "orca").is_dir() and self.f is None:
                return self.finish("refused", f"build {stamp}: {(self.st.get('orca') or {}).get('note') or 'Orca Slicer is not synced this run'}")
            return self._install(stamp, build_dir, resuming=False, with_orca=with_orca, accept=accept)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _log_differing(self, f: StudioFolders, stamp: str, names: list[str]) -> None:
        if names:
            self.log(
                f"{len(names)} presets in {f.variant} user {f.user_id} differ from build {stamp} and were kept "
                f"(never replaced; to take the generated ones: sudo spoolwarden presets accept-updates): {', '.join(names)}"
            )

    def _secondary_record(self, f: StudioFolders) -> tuple[store.AppDirs, dict, dict]:
        """(app dirs of the secondary folder `f`, its state with the folder named, the state as it is on disk)."""
        sd = store.AppDirs(self.d.base / "folders" / studio.folder_key(f))
        sd.ensure()
        rec = sync_io.load_state(sd)
        before = dict(rec)
        rec.update(variant=f.variant, user_id=f.user_id, root=str(f.root))
        if rec.get("owed_build"):
            # an older version has installed since, or failed on another build: which build a name is for is unknown
            seen, builds = rec.get("owed_seen") or {}, {}
            if rec.get("installed") == seen.get("installed"):
                builds = {n: b for n, b in rec["owed_build"].items()
                          if rec.get("error_stamp") in (seen.get("error_stamp"), b)}
            if builds:
                rec["owed_build"] = builds
            else:
                rec.pop("owed_build")
                rec.pop("owed_seen", None)
        owed = (self.st.get("owed_secondaries") or {}).get(studio.folder_key(f))
        if owed:
            held = (self.st.get("owed_secondaries_build") or {}).get(studio.folder_key(f), {})
            # noted without a build: stays so, unless the folder's last failure is on the very build the name is held for
            unknown = {n for n in set(rec.get("owed_accept") or []) - set(rec.get("owed_build") or {})
                       if held.get(n) != rec.get("error_stamp")}
            rec["owed_accept"] = sorted(set(rec.get("owed_accept") or []) | set(owed))
            builds = {**(rec.get("owed_build") or {}), **{n: b for n, b in held.items() if n not in unknown}}
            if builds:
                rec["owed_build"] = builds
        return sd, rec, before

    def _owe_secondaries(self, accepted: list | None, stamp: str) -> None:
        """Note the accepted updates for every secondary folder, so that a run that fails later does not lose them.
        They go into this run's own state first: a folder whose state cannot be written must not cost that save."""
        if not (accepted and self.sec):
            return
        owed = dict(self.st.get("owed_secondaries") or {})  # folder key -> names not yet in that folder's state
        builds = dict(self.st.get("owed_secondaries_build") or {})  # folder key -> {name: the build it is owed for}
        for f in self.sec:
            key = studio.folder_key(f)
            owed[key] = sorted(set(owed.get(key) or []) | set(accepted))
            builds[key] = {**(builds.get(key) or {}), **dict.fromkeys(accepted, stamp)}
        self.st["owed_secondaries"] = owed
        self.st["owed_secondaries_build"] = builds

    def _write_secondary(self, f: StudioFolders) -> tuple[store.AppDirs, dict]:
        """The secondary folder's state on disk, with what this run's state holds for it moved there."""
        sd, rec, before = self._secondary_record(f)
        if rec != before:
            _save_secondary(sd, rec)
        if (self.st.get("owed_secondaries") or {}).pop(studio.folder_key(f), None) is not None:
            (self.st.get("owed_secondaries_build") or {}).pop(studio.folder_key(f), None)
            self.save()
        return sd, rec

    def _drop_earlier_owed(self, f: StudioFolders, sd: store.AppDirs, rec: dict, stamp: str) -> None:
        """An update accepted for an earlier build is not written from build `stamp`: nobody accepted that build's value.
        That holds for the names in an interrupted install's marker too. A name without a build (noted by an older
        Sync) stays owed."""
        builds = rec.get("owed_build") or {}
        old = {n for n in rec.get("owed_accept") or [] if builds.get(n, stamp) != stamp}
        marker = sync_io.read_marker(sd)
        marked = set()  # accepted names of an install of another build that was interrupted here
        if marker is not None:
            named = set((marker.get("accept") or {}).get("base") or [])  # accepted names that install was to write
            if marker.get("stamp") != stamp:
                marked = named
            elif named & old:  # an older Sync put them there; taken out before the record forgets them
                sync_io.drop_marker_accept(sd, marker, old)
        lost = sorted((old | marked) - (set(rec.get("owed_accept") or []) - old))
        if old:
            rec["owed_accept"] = [n for n in rec["owed_accept"] if n not in old]
            rec["owed_build"] = {n: b for n, b in builds.items() if n not in old}
            for key in ("owed_accept", "owed_build"):
                if not rec[key]:
                    del rec[key]
            _save_secondary(sd, rec)
        if marked:
            sync_io.drop_marker_accept(sd, marker)
        if not lost:
            return
        one = len(lost) == 1
        lost = [_shown(n) for n in lost]    # names the Hub sent: printed from here on
        commands = [c for n in lost for c in _apply_commands(studio.folder_key(f), n)]
        self.log(
            f"{f.variant} user {f.user_id}: {len(lost)} update{'' if one else 's'} you accepted for an earlier build "
            f"{'was' if one else 'were'} not written there before build {stamp} came, and {'is' if one else 'are'} not "
            f"written from build {stamp}: {', '.join(lost)}. Where {'it is' if one else 'one is'} listed as differing, "
            f"take it with:" + (" " if len(commands) == 1 else "\n  ") + "\n  ".join(commands)
        )

    def secondaries(self, stamp: str, build_dir: Path | None = None, skip: set[str] = frozenset()) -> None:
        if not self.sec:
            return
        work, failed = None, None  # failed: the first folder that could not be written; raised at the end
        try:
            for f in self.sec:
                if studio.folder_key(f) in skip:
                    continue
                where = f"{f.variant} user {f.user_id}"
                try:
                    sd, rec = self._write_secondary(f)
                    self._drop_earlier_owed(f, sd, rec, stamp)
                    marker = sync_io.read_marker(sd)
                    if (rec.get("installed") or {}).get("stamp") == stamp and not rec.get("owed_accept") and not marker:
                        continue
                    if rec.get("error_stamp") == stamp and self.now - float(rec.get("error_at") or 0) < UPLOAD_BACKOFF:
                        continue
                    _save_secondary(sd, rec)  # a state that cannot be written: nothing is installed or backed up
                    if build_dir is None:
                        work = Path(tempfile.mkdtemp(prefix=".download.", suffix=".tmp", dir=store.win_long_path(self.d.base, tree=True)))
                        try:
                            build_dir, meta = self._download(stamp, work)
                        except Exception as e:  # noqa: BLE001
                            build_dir, meta = None, f"build {stamp} could not be downloaded: {store.plain_text(e)}"
                        if build_dir is None:
                            self.log(f"{where}: {meta}; trying again in {UPLOAD_BACKOFF // 3600} h, or at the next build")
                            rec.update(error=str(meta), error_stamp=stamp, error_at=self.now)
                            try:
                                _save_secondary(sd, rec)
                            except OSError as e:  # still no further download in this run
                                failed = failed or e
                                self.log(f"{where}: its record could not be written: {store.plain_text(e)}")
                            break
                    self._secondary(f, sd, rec, stamp, build_dir, marker)
                except OSError as e:  # one folder's record does not hold up the ones after it
                    failed = failed or e
                    if not getattr(e, "first_folder", False):
                        self.log(f"{where}: its record could not be written: {store.plain_text(e)}")
        finally:
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)
        if failed is not None:
            raise failed

    def _secondary(self, f: StudioFolders, sd: store.AppDirs, rec: dict, stamp: str, build_dir: Path, marker: dict | None) -> None:
        where = f"{f.variant} user {f.user_id}"
        names = set(rec.get("owed_accept") or [])
        if marker is not None:
            if marker.get("stamp") == stamp:  # an earlier build's accepted names are not written from this one
                names |= set((marker.get("accept") or {}).get("base") or [])
            self.log(f"finishing the interrupted install in {where} (build {marker.get('stamp')})")
        accept = {"base": sorted(names)} if names else None
        try:
            res = self.install_fn(
                build_dir, f, sd, running=self.running, stamp_now=sync_io.format_backup_stamp(self.now),
                before_write=lambda backup: sync_io.write_marker(sd, stamp, backup, False, self.now, accept),
                accept=accept, secondary=True, trusted_extra=(self.f.system_filament,),
            )
        except Exception as e:  # noqa: BLE001
            err = e.reason if isinstance(e, installer.Refused) else f"{type(e).__name__}: {store.plain_text(e)}"
            if isinstance(e, installer.Refused):
                sync_io.clear_marker(sd)
            if isinstance(e, installer.Refused) and e.code == "studio_running":
                self.log(f"install of build {stamp} into {where} waits: {err}; trying again next run")
                return
            rec.update(error=err, error_stamp=stamp, error_at=self.now, last={"outcome": "failed", "at": self.now, "detail": err})
            _save_secondary(sd, rec)
            self.log(f"install of build {stamp} into {where} failed: {err}; trying again in {UPLOAD_BACKOFF // 3600} h, or at the next build")
            return
        sync_io.clear_marker(sd)
        differing = list(getattr(res, "differing", []) or [])
        rec.update(installed={"stamp": stamp, "at": self.now}, differing=differing, stale=list(res.stale), skipped=list(getattr(res, "skipped", []) or []))
        for key in ("owed_accept", "owed_build", "error", "error_stamp", "error_at"):
            rec.pop(key, None)
        detail = f"installed build {stamp} into {where} ({len(res.installed)} presets written, {len(getattr(res, 'kept', []) or [])} kept, backup {res.backup.name})"
        rec["last"] = {"outcome": "installed", "at": self.now, "detail": detail}
        try:
            sync_io.keep_build_copies(sd, build_dir, differing)
        except OSError as e:  # the install is in: it is recorded, and no copy of an older build is left listed
            rec["differing"] = []
            self.log(f"{where}: the build's copies for apply-updates could not be replaced: {store.plain_text(e)}; "
                     "none is listed until the next build")
        _save_secondary(sd, rec)
        self.log(detail)
        self._log_differing(f, stamp, differing)
        if rec["skipped"]:
            self.log(f"{len(rec['skipped'])} presets deleted in {where} were not added again: {', '.join(rec['skipped'])}")

    @staticmethod
    def _folder_rec(f: StudioFolders) -> dict:
        return {"key": studio.folder_key(f), "variant": f.variant, "user_id": f.user_id, "root": str(f.root)}

    def check_folder(self) -> None:
        cur = studio.folder_key(self.f)
        if "moving" in self.st:  # a change of folder that an earlier run began is finished before anything else
            self._finish_move()
        rec = self.st.get("folder")
        if isinstance(rec, dict) and rec.get("key"):
            if rec["key"] != cur:
                old = next((o for o in self.others if studio.folder_key(o) == rec["key"]), None)
                self._primary_changed(rec["key"], f"{rec.get('variant')} user {rec.get('user_id')}", old)
            return
        old = sync_diff.snapshot_owner(self.d, self.f, self.others)
        if old is self.f:
            self.st["folder"] = self._folder_rec(self.f)
            self.save()
        else:
            self._primary_changed(studio.folder_key(old) if old else None, f"{old.variant} user {old.user_id}" if old else "an unknown folder", old)

    def _finish_move(self) -> None:
        self.save()
        job = sync_io.read_note(self.d, self.st, self.now)
        if job is None:
            self.st.pop("moving")
            self.save()
            self.log("the note of an unfinished change of Bambu Studio folder does not name the new folder; dropped")
            return
        to = job["new"]  # the folder record of the new first folder
        sync_io.recover_incoming(self.d, self.st)
        if not sync_io.move_still_holds(self.st):
            self.st.pop("moving")
            self.save()
            self.log(
                f"the unfinished change of Bambu Studio folder to {to.get('variant')} user {to.get('user_id')} is "
                "dropped: the state names another first folder than it does (an older version ran)"
            )
            return
        gone = sync_io.forget_gone_backups(self.d, self.st)
        if gone:
            self.save()
            self.log(f"gone since the change of Bambu Studio folder began, so not moved: {', '.join(gone)}")
        if not job["old_moved"] and not job["old_key"]:
            left = sync_io._backup_names(self.d.backups)
            if left:
                self.log(f"the note of the change of Bambu Studio folder does not say for certain whose the kept backups "
                         f"are; they stay in {store.plain_path(self.d.backups)}: {', '.join(left)}")
        sync_io.migrate_primary_records(self.d, self.st, None, None, self.f, to, self.now)
        self.log(
            f"Bambu Studio folder changed to {to.get('variant')} user {to.get('user_id')} (begun by an earlier run): this "
            "is that folder's first sync (its presets are uploaded as they are; nothing in it is replaced)"
        )

    def _primary_changed(self, old_key: str | None, old_desc: str, old: StudioFolders | None) -> None:
        self.save()  # before anything is moved; a record that cannot be written is named in the log
        sync_io.migrate_primary_records(self.d, self.st, old_key, old, self.f, self._folder_rec(self.f), self.now)
        why = f" because {self.change_reason}" if self.change_reason else ""
        self.log(
            f"Bambu Studio folder changed from {old_desc} to {self.f.variant} user {self.f.user_id}{why}: this "
            "is that folder's first sync (its presets are uploaded as they are; nothing in it is replaced)"
        )

    def _orca_catch_up(self, stamp: str, build: dict, here: str, server: dict) -> str | None:
        orca_ok = self.orca_accepted()
        if orca_ok is None or "orca_live_hash" not in build or sync_diff.orca_went_in(self.st, self.d, stamp):
            return None
        if build["orca_live_hash"] in orca_ok:
            if sync_diff.changed_since_install(self.d, self.f, self.o, orca_on=self.orca_on, check_orca=False):
                return None
            self.log(f"installing the Orca Slicer presets of build {stamp} (they did not go in with its install)")
            return self.install(
                stamp,
                sync_diff.accepted_hashes(self.st, here) | {build.get("live_hash")},
                sync_diff.accepted_updates_for_stamp(server, stamp, has_bambu=self.f is not None, orca_on=self.orca_on),
            )
        if self.request(here):
            words = ("they stay on this PC while uploads are paused; a rebuild was asked for"
                     if "orca" in sync_io.paused_trees(self.st) else "they were sent and a rebuild asked for")
            return self.finish("rebuild_requested", f"build {stamp} is installed without your Orca Slicer presets; {words}")
        return self._waiting_outcome()

    def _other_pc(self, why: str) -> str:
        return self.finish("other_pc", other_pc_words(why))


def watch_on_close(
    run_fn: Callable[[], object],
    *,
    is_running: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
    interval: float = 2.0,
    settle: float = 1.5,
    max_ticks: int | None = None,
    once: bool = False,
) -> int:
    """Poll `is_running()` and invoke `run_fn()` on each True -> False transition."""
    was_running = False
    ticks = 0
    runs = 0
    while max_ticks is None or ticks < max_ticks:
        ticks += 1
        running_now = bool(is_running())
        if was_running and not running_now:
            if settle > 0:
                sleep(settle)
            run_fn()
            runs += 1
            was_running = False
            if once:
                break
        else:
            was_running = running_now
        if max_ticks is not None and ticks >= max_ticks:
            break
        if interval > 0:
            sleep(interval)
    return runs


def drop_old_downloads(dirs: store.AppDirs) -> None:
    """Remove the download folders that an ended run left in this Sync's folder. Runs hold the Sync's lock, so none
    of them is in use."""
    for p in store.win_long_path(dirs.base, tree=True).glob(".download.*.tmp"):
        if DOWNLOAD_DIR.fullmatch(p.name) and p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)


def run_once(
    client,
    folders: StudioFolders | None,
    dirs: store.AppDirs,
    *,
    running: Callable[[], bool],
    install=installer.install,
    now: float,
    echo: Callable[[str], None] | None = None,
    orca: OrcaFolders | None = None,
    orca_running: Callable[[], bool] | None = None,
    others: list[StudioFolders] | None = None,
    secondaries: bool = True,
    change_reason: str | None = None,
    role: str = "auto",
) -> str:
    """Execute one sync run and return the outcome string."""
    if role not in store.VALID_ROLES:
        raise ValueError(f"invalid sync role {role!r}; expected one of {', '.join(store.VALID_ROLES)}")
    dirs.ensure()
    installer.recover_snapshot(dirs)
    drop_old_downloads(dirs)
    r = Run(
        client, folders, dirs, running, install, now, echo,
        orca, orca_running, others, secondaries, change_reason, role=role,
    )
    try:
        return r.run()
    except ApiError as e:
        if e.status == 409 and e.code == "other_pc":
            return r._other_pc(e.message)
        raise
    finally:
        # `r.st` alone misses a note whose last write failed
        if r.st.get("moving") or sync_io.load_state(dirs).get("moving"):
            r.log("a change of Bambu Studio folder is unfinished: PC Sync must run once more "
                  "(let it finish before you go back to 0.8.2)")
