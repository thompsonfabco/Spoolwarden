"""The Settings tab's general settings and the remote module's certificate.

    GET  settings/general                the values of the helper's whitelist (GENERAL), and Spoolman's address redacted
    POST settings/general {code, key, value}   one of them; the helper checks it against its table and saves it
    POST settings/general {code, values: {key: value, ...}}   several of one group: every key checked first, then all
                                         saved or none; one restarts / applies answer; a refusal's `errors` names each bad key.
                                         `label_reader.share_corrections` changing starts the job local_intake_share (answer:
                                         `jobs`); turning it on without the reader installed here is a field error; turning
                                         it off with {delete_waiting: true} first deletes the corrections waiting (`deleted`)
    POST settings/spoolman {code, url}  an external Spoolman: only after this server has reached it and it answered as one
    POST settings/port {code, port}      change the Hub's web port: checked here before starting the `port_change` job
    POST remote/firewall {code}          the rules the owner sets up by hand: printed only, and it names their networks
    GET  settings/local-intake           the local label reader's health (local_reader.test): a read, no code
    POST settings/local-intake/test {code, url, tier}   the same check for an address not saved yet: the
                                         Hub contacts a host the user names, so it takes the code; nothing is stored,
                                         no token is sent, no redirect is followed; trusts a changed cert when told
    GET  settings/local-intake/plan      what the last plan job (local_intake_plan) saved: no network here, the server's
                                         unit does not reach GitHub (install / removal: jobs local_intake_install, _remove)
The certificate itself is the job `remote_issue`.
"""
from __future__ import annotations

import anyio

from .. import config, demo, getting_started, helper, hubport, local_intake_install, local_reader, logging_cfg, modules, redact, remote, share_corrections
from ..spoolman import Spoolman, SpoolmanError
from ..inventory_backends import configured_client
from ..inventory_migration import eligible as migration_eligible
from . import voice_tab
from .texts import say


def _history_use() -> dict:
    """The intake history's records and photo bytes now, for the line beside its setting."""
    from .. import intake_history
    from ..profiles import statexml
    try:
        root = intake_history._root()
        if not root.is_dir():
            return {"count": 0, "photo_bytes": 0}
        count = sum(
            1 for d in root.iterdir()
            if d.is_dir() and intake_history.ID.fullmatch(d.name) and statexml.exists(d / "record.json")
        )
        return {"count": count, "photo_bytes": intake_history._size()}
    except Exception:  # noqa: BLE001 - a line beside a setting
        return {"count": 0, "photo_bytes": 0}


def _view() -> dict:
    cfg = config.load()
    on = modules.enabled(cfg)
    known = redact.known_values()
    values = {k: helper.general_value(cfg, k) for k in helper.GENERAL}
    values["appearance.theme"] = config.look(cfg)       # an unknown stored value reads as Console, as the shells do
    values[share_corrections.KEY] = share_corrections.saved(cfg)       # off until it is set
    return {"values": values, "station_on": "station" in on or bool(voice_tab.station_url(cfg)), "remote_on": "remote" in on, "web_on": "web" in on,
            "ai_intake_on": "ai_intake" in on, "local_intake_on": "local_intake" in on,
            "local_intake_installed": local_intake_install.installed(),
            "reader_install_pending": getting_started.reader_install_pending(cfg),
            "port": int(cfg.get("port") or hubport.FALLBACK_PORT),
            "native_inventory": cfg.get("inventory_backend") == "native",
            "inventory_migration_available": migration_eligible(cfg) and not demo.is_on(),
            "spoolman_external": "server" in on and "spoolman" not in on,
            "intake_history": _history_use(),
            "spoolman_url": redact.text(str(cfg.get("spoolman_url") or ""), known)}


def _deleted(n: int | None) -> dict:
    return {"deleted": n} if n is not None else {}


async def _save_with_delete(page, body, op: dict) -> tuple[dict, int | None]:
    """The helper's answer to the save, and how many waiting corrections were deleted (None: not asked for).
    Turning Share corrections off with `delete_waiting: true` goes in this order: the helper checks the whole save (the
    code, every value, a running job: `dry_run`), then the waiting corrections are deleted, then the save is made. A
    refusal before the deletion leaves them all waiting; a deletion that stops part-way says how many are gone and that
    the setting was not changed; a save refused after the deletion says that they are gone."""
    from ..setup_page import Refused
    vals = body.get("values") if isinstance(body.get("values"), dict) else (
        {body.get("key"): body.get("value")} if "key" in body else {})
    if body.get("delete_waiting") is not True or vals.get(share_corrections.KEY) is not False:
        return await page._helper(op), None
    await page._helper({**op, "dry_run": True})

    def delete() -> int | None:
        cfg = config.load()
        if not share_corrections.saved(cfg):
            return None             # it is off already: nothing is being switched
        try:
            return share_corrections.delete_waiting(cfg)
        except share_corrections.DeleteFailed as e:
            raise Refused(502, f"{e}. The setting was NOT changed: save it again to delete the rest.",
                          field=share_corrections.KEY, deleted=e.done, waiting=e.total - e.done) from None
        except local_reader.LocalReaderError as e:
            raise Refused(502, f"nothing was deleted and nothing was changed: the reader's waiting corrections could "
                               f"not be read ({e})", field=share_corrections.KEY, deleted=0) from None
    deleted = await anyio.to_thread.run_sync(delete)
    try:
        return await page._helper(op), deleted
    except Refused as e:
        if not deleted:
            raise
        raise Refused(e.status, f"{deleted} waiting corrections were deleted, but the setting was NOT changed: "
                                f"{e.message}", deleted=deleted, **e.extra) from None


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    async def read(request, body):
        return await anyio.to_thread.run_sync(_view)

    async def write(request, body):
        if "values" in body:
            r, deleted = await _save_with_delete(page, body, {"op": "general_group", "code": body.get("code", ""),
                                                              "values": body["values"]})
            if "log_level" in r.get("keys", ()):
                logging_cfg.apply_level(body["values"]["log_level"])
            page.audit(request, f"settings {', '.join(r['keys'])} changed")
            return {"ok": True, "keys": r["keys"], "restarts": r["restarts"], "applies": r["applies"],
                    **({"jobs": r["jobs"]} if r.get("jobs") else {}), **_deleted(deleted)}
        key = body.get("key")
        r, deleted = await _save_with_delete(page, body, {"op": "general", "code": body.get("code", ""), "key": key,
                                                          "value": body.get("value")})
        if r.get("key") == "log_level":
            logging_cfg.apply_level(body.get("value"))
        page.audit(request, f"setting {r['key']} changed")
        return {"ok": True, "restarts": r["restarts"], "applies": r["applies"],
                **({"jobs": r["jobs"]} if r.get("jobs") else {}), **_deleted(deleted)}

    async def spoolman(request, body):
        url = body.get("url")
        if not isinstance(url, str) or not url.strip():
            raise Refused(400, "give the address of the Spoolman to use", field="url")
        url = url.strip().rstrip("/")
        err = modules.check_setting("spoolman_url", url)
        if err:
            raise Refused(400, err, field="url")

        def answers() -> str | None:
            try:
                cfg = {**config.load(), "spoolman_url": url}
                configured_client(cfg, timeout=5, default=Spoolman).ping()
                return None
            except (SpoolmanError, OSError, ValueError) as e:
                return str(e)
        why = await anyio.to_thread.run_sync(answers)
        if why:
            raise Refused(400, f"nothing was changed: no Spoolman answered at that address ({why})",
                          field="url")
        await page._helper({"op": "spoolman_url", "code": body.get("code", ""), "url": url})
        page.audit(request, "Spoolman address changed")
        return {"ok": True}

    async def firewall(request, body):
        def text() -> str:
            cfg = config.load()
            if "remote" not in modules.enabled(cfg):
                raise Refused(409, "the \"Remote access\" Feature is off: turn it on in Features")
            try:
                return remote.firewall_text(remote.settings(cfg), config.paths().opt / "resources")
            except modules.ModuleError as e:
                raise Refused(400, str(e)) from None
            except OSError as e:
                raise Refused(503, f"cannot read the remote files ({e.strerror or e})") from None
        return {"text": await anyio.to_thread.run_sync(text)}

    async def port_change(request, body):
        raw_port = body.get("port")
        if isinstance(raw_port, bool) or not isinstance(raw_port, (int, str)):
            raise Refused(400, say("hub_port_give"), field="port")
        text = str(raw_port).strip()

        def validate() -> int:
            cfg = config.load()
            cur = int(cfg.get("port") or hubport.FALLBACK_PORT)
            num, why = hubport.check_port(text, current=cur, allow_443=("remote" not in modules.enabled(cfg)))
            if num is None:
                raise Refused(400, why, field="port")
            return num

        port_num = await anyio.to_thread.run_sync(validate)
        await page._helper({"op": "port_change", "code": body.get("code", ""), "port": port_num})
        page.audit(request, f"Hub port change to {port_num} started")
        return {"ok": True, "port": port_num, "job": "port_change"}

    def not_in_demo() -> None:
        """The demo asks no reader: nothing is probed, no certificate pin is kept."""
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)

    async def reader_health(request, body):
        not_in_demo()

        def check() -> dict:
            cfg = config.load()
            if "local_intake" not in modules.enabled(cfg):
                raise Refused(409, "the \"Label Reader: On this Hub\" Feature is off: turn it on in Features")
            known = redact.known_values()
            h = local_reader.test(cfg)
            if h.get("error"):
                h = {**h, "error": redact.text(str(h["error"]), known)}
            return {**h, "share_corrections": share_corrections.state(cfg, h)}
        return await anyio.to_thread.run_sync(check)

    async def reader_test(request, body):
        not_in_demo()
        url = body.get("url")
        tier = body.get("tier", "auto")
        if not isinstance(url, str) or not isinstance(tier, str):
            raise Refused(400, "give the address and the tier as text", field="url")
        url = url.strip().rstrip("/")
        err = local_reader.check_url(url)
        if err:
            raise Refused(400, err, field="url")
        if tier not in local_reader.TIERS:
            raise Refused(400, "the tier is auto, cpu or gpu", field="tier")
        trust = body.get("trust") is True

        def check() -> dict:
            cfg = config.load()
            if "local_intake" not in modules.enabled(cfg):
                raise Refused(409, "the \"Label Reader: On this Hub\" Feature is off: turn it on in Features")
            raw = cfg.get("local_intake") if isinstance(cfg.get("local_intake"), dict) else {}
            tried = {**cfg, "local_intake": {**raw, "url": url, "tier": tier}}
            h = local_reader.test(tried, trust=trust)
            return {**h, "share_corrections": share_corrections.state(tried, h)}
        return await anyio.to_thread.run_sync(check)

    async def reader_plan(request, body):
        return {"saved": await anyio.to_thread.run_sync(local_intake_install.saved_plan)}

    return [("/settings/general", page.guard(read), "GET"),
            ("/settings/local-intake", page.guard(reader_health), "GET"),
            ("/settings/local-intake/test", page.guard(reader_test, write=True), "POST"),
            ("/settings/local-intake/plan", page.guard(reader_plan), "GET"),
            ("/settings/general", page.guard(write, write="helper"), "POST"),
            ("/settings/port", page.guard(port_change, write="helper"), "POST"),
            ("/settings/spoolman", page.guard(spoolman, write=True), "POST"),
            ("/remote/firewall", page.guard(firewall, write=True), "POST")]
