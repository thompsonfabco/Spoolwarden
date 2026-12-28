"""The Presets tab: `spoolwarden profiles` on the page. Add or accept only: nothing here replaces a preset in a slicer but
an accept the owner asked for, and the PC sync writes that after its backup, exactly as the command.

    GET  presets                               last build, problems, the lines (no device id; no file names)
    GET  presets/parents?material=&target=     the parents the sync reported: bambu (default) or orca
    POST presets/build {code}                  ask for a build
    POST presets/restore_deleted {code}        the next build brings back presets deleted in Bambu Studio
    POST presets/lines/{id}/parent {code, parent, target}
    POST presets/updates {code, line | all, dry_run}   the list; it names files, so it takes the code
    POST presets/updates {code, all, dry_run: false, stamp, names}   accept exactly what that list showed: 409 once a newer
                                               build has come, so nothing unseen ever replaces a preset
"""
from __future__ import annotations

import re

import anyio

import functools

from .. import config, demo, modules, pairing, profiles_api, redact
from ..profiles import builds
from ..profiles import lines as lines_mod
from ..profiles.errors import ProfileError

LINE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def _view() -> dict:
    from ..profiles import orca_guidance

    cfg = config.load()
    if "presets" not in modules.enabled(cfg):
        return {"on": False}
    st = profiles_api._status_view()
    pc = st.get("pc")
    if isinstance(pc, dict):
        device = pc.get("device_id")
        pc = {k: v for k, v in pc.items() if k != "device_id"}
        if device:
            pc["name"] = pairing.device_name(device)     # the name the Devices section shows
    known = redact.known_values()
    try:
        counts = profiles_api._preset_counts()
        rows = [profiles_api._line_view(line, counts) for _k, line in sorted(lines_mod.load().items())]
        lines_error = None
    except lines_mod.LineStoreError as e:
        rows, lines_error = [], e.message
    up = st.get("updates") or {}
    attempt = st.get("last_attempt")
    if isinstance(attempt, dict) and attempt.get("error"):      # holds whatever the exception held, a path usually
        attempt = {**attempt, "error": redact.text(str(attempt["error"]), known)}
    if isinstance(attempt, dict) and attempt.get("error") == builds.NO_SYSTEM and not attempt.get("wait"):    # no PC has sent anything: a wait, not a failure
        attempt = {**attempt, "wait": "presets_wait_pc"}
    from ..profiles.generate import ORCA_NO_BAMBU
    no_bambu = {"orca_no_bambu": ORCA_NO_BAMBU} if ORCA_NO_BAMBU in (st.get("problems") or []) else {}
    return {"on": True, **no_bambu, **({"orca_guidance": True} if orca_guidance.needed(cfg) else {}), "lines": rows, "lines_error": lines_error, "build": st.get("build"),
            "presets": st.get("presets"), "orca_presets": st.get("orca_presets"),
            "last_attempt": attempt, "installed": st.get("installed"), "pc": pc,
            # from the status's own times, which it words in local time; _status_view has made them ISO text
            "waiting_text": builds.pc_waiting_text(builds.status().get("pc")) if st.get("pc") else None,
            "updates": {k: up.get(k, 0) for k in ("count", "lines", "accepted", "yours")},
            "stale": st.get("stale") or [], "orca_stale": st.get("orca_stale") or [],
            "problems": [redact.text(str(p), known) for p in st.get("problems") or []]}


def _unnamed(view: dict) -> dict:
    """`view` with the wait for a silent sync PC leaving its name out, for a request that is not signed in."""
    out = dict(view)
    attempt = out.get("last_attempt")
    if isinstance(attempt, dict) and attempt.get("wait") == builds.WAIT_STALE_KEY:
        out["last_attempt"] = {**{k: v for k, v in attempt.items() if k != "wait_pc"}, "wait": builds.WAIT_STALE_UNNAMED_KEY}
    return out


def _parents(material: str, target: str) -> dict:
    if target != "orca":
        return profiles_api._parents(material)
    known = lines_mod._orca_library(builds.orca_store())
    return {"parents": sorted(known) if known else [], "synced": bool(known)}


def routes(page) -> list[tuple]:
    from ..setup_page import Refused
    from .. import cli

    def not_in_demo(fn):
        """The presets are the slicers' (a PC fetches them): no write of this tab answers in the demo."""
        @functools.wraps(fn)
        async def stopped(request, body):
            if demo.is_on():
                raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
            return await fn(request, body)
        return stopped

    w = lambda fn, body_limit=None: page.guard(not_in_demo(fn), write=True, body_limit=body_limit)  # noqa: E731

    def need_on() -> None:
        if "presets" not in modules.enabled(config.load()):
            raise Refused(409, "the \"Slicer presets\" Feature is off: turn it on in Features")

    async def read(request, body):
        unlocked = await page._is_unlocked(request)
        view = await anyio.to_thread.run_sync(_view)
        return view if unlocked else _unnamed(view)

    async def lineage(request, body):
        need_on()
        target = body.get("target")
        name = body.get("name")
        if target not in ("bambu_studio", "orca", "prusa", "superslicer") or (
                name is not None and (not isinstance(name, str) or len(name) > 255)):
            raise Refused(400, "Choose a valid slicer preset.")
        return await anyio.to_thread.run_sync(builds.preset_lineage, target, name)

    async def parents(request, body):
        need_on()
        material = request.query_params.get("material", "").strip()[:200]
        target = request.query_params.get("target", "bambu")
        if target not in ("bambu", "orca"):
            raise Refused(400, "target must be bambu or orca")
        return await anyio.to_thread.run_sync(_parents, material, target)

    async def build(request, body):
        need_on()
        await anyio.to_thread.run_sync(builds.request_rebuild, "asked for on the Hub page")
        page.audit(request, "Slicer preset build requested")
        return {"ok": True}

    async def restore_deleted(request, body):
        need_on()

        def run() -> None:
            builds.restore_deleted_next()
            builds.request_rebuild("restore Slicer presets deleted in Bambu Studio")
        await anyio.to_thread.run_sync(run)
        page.audit(request, "Slicer presets deleted in Bambu Studio: restore requested")
        return {"ok": True}

    async def set_parent(request, body):
        need_on()
        lid = request.path_params["id"]
        target = body.get("target", "bambu")
        parent = body.get("parent")
        if not LINE_ID.fullmatch(lid):
            raise Refused(404, "no such line")
        if target not in ("bambu", "orca"):
            raise Refused(400, "target must be bambu or orca")
        if not isinstance(parent, str):
            raise Refused(400, "parent must be text")

        def run():
            try:
                return cli.set_parent_checked(lid, parent, orca=target == "orca")
            except KeyError:
                raise Refused(404, "no such line") from None
            except (ValueError, ProfileError) as e:
                raise Refused(400, str(e)) from None
            except lines_mod.LineStoreError as e:
                raise Refused(503, e.message) from None
        line = await anyio.to_thread.run_sync(run)
        page.audit(request, f"Slicer preset line {lid}: {target} parent set")
        return {"ok": True, "parent": line.orca_parent if target == "orca" else line.bambu_parent}

    async def updates(request, body):
        need_on()
        line, all_ = body.get("line"), body.get("all") is True
        if (line is None) == (not all_):
            raise Refused(400, "give one line, or all")
        if line is not None and (not isinstance(line, str) or not LINE_ID.fullmatch(line)):
            raise Refused(400, "no such line")
        dry = body.get("dry_run") is not False      # accepting takes a plain false
        stamp, names = body.get("stamp"), body.get("names")
        if not dry and not (isinstance(stamp, str) and isinstance(names, list) and names
                            and all(isinstance(n, str) and len(n) <= profiles_api.MAX_ACCEPT_NAME for n in names)):
            raise Refused(400, "accepting requires stamp and names")
        if not dry and len(names) > profiles_api.MAX_ACCEPT:
            raise Refused(400, f"accept at most {profiles_api.MAX_ACCEPT} updates at a time")

        def run() -> dict:
            try:
                if dry:
                    return builds.apply_updates(line_id=line, all_=all_, dry_run=True)
                return builds.apply_updates(line_id=line, all_=all_, dry_run=False, only=set(names), expect_stamp=stamp)
            except builds.UpdatesChanged:
                raise Refused(409, "the updates changed since this list: show them again") from None
            except ValueError as e:
                raise Refused(400, str(e)) from None
        r = await anyio.to_thread.run_sync(run)
        chosen = r.get("chosen") or []
        if not dry:
            page.audit(request, f"{len(chosen)} Slicer preset updates accepted")
        return {"ok": True, "dry_run": dry, "stamp": r.get("stamp"),
                "chosen": [{"line_id": u["line_id"], "target": u["target"], "name": u["name"], "file": u.get("file"),
                            "keys": u["keys"]} for u in chosen]}

    return [("/presets", page.guard(read), "GET"), ("/presets/lineage", w(lineage), "POST"), ("/presets/parents", page.guard(parents), "GET"),
            ("/presets/build", w(build), "POST"), ("/presets/restore_deleted", w(restore_deleted), "POST"),
            ("/presets/lines/{id}/parent", w(set_parent), "POST"), ("/presets/updates", w(updates, profiles_api.ACCEPT_BODY_MAX), "POST")]
