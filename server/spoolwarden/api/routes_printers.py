"""Printer registry, discovery, test, edit, and command routes."""
from __future__ import annotations

import logging
import re
import threading
import time

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import datastore_mode, demo, hostaddr, moonraker_takeover, setup_page
from ..bridge import auto_slot, family, hardware, registry
from ..bridge.connection import ACTIONS, NoReply, PrinterOffline, UnknownPrinter
from ..bridge.klipper import discovery
from ..bridge.models import camera_kind, model_name
from .context import get_ctx
from .middleware import _UNSET, BadRequest, _err, _json, _module_off, _opt
from .router import route

log = logging.getLogger("spoolwarden.api")

FIRST_STATE_WAIT = 8.0

PATCH_KEYS = frozenset({"name", "address", "port", "access_code", "api_key", "unpin"})
NEEDS_CODE_TO_UNPIN = (
    "trusting a new certificate needs the printer's Access Code in the same request "
    "(access_code): the stored one is never sent to a certificate the kit hasn't seen"
)
NEEDS_CODE_TO_MOVE = (
    "this printer has no certificate pinned yet: give its Access Code (access_code) with the new "
    "address, so the stored one is never sent to whatever answers there"
)
NEEDS_KEY_TO_MOVE = (
    'this printer has a Moonraker API key stored: give it (api_key, or "" to clear it) with the '
    "new address or port, so the stored key is never sent to whatever answers there"
)
NOT_SEEN = "That printer hasn't been seen on the network yet"
HOST = re.compile(r"[A-Za-z0-9.:\[\]-]{1,253}")

_test_lock = threading.Lock()
_last_test = [-setup_page.CHECK_GAP]


class _ModuleOffError(Exception):
    def __init__(self, fam: str):
        super().__init__(fam)
        self.family = fam


class _Conflict(Exception):
    pass


def _klipper_model_name(p: registry.Printer, kf) -> str:
    try:
        m = kf.model(p.serial)[0] if kf is not None else None
    except Exception as exc:  # noqa: BLE001
        refused = datastore_mode.refusal_from(exc)
        if refused is not None:
            raise refused from None
        m = None
    return m.name if m is not None and m.key != "generic" else (p.model or "").strip()


def _printer_view(p: registry.Printer, printers, *, st=_UNSET) -> dict:
    """The public shape of a printer. Built field by field so the Access Code can never leak."""
    state = "not_configured"
    if p.configured:
        state = printers.state(p.serial)
        if state == "not_configured":
            state = "offline"
    try:
        summary = printers.summary(p.serial)
    except Exception as exc:  # noqa: BLE001
        refused = datastore_mode.refusal_from(exc)
        if refused is not None:
            raise refused from None
        log.exception("printer %s: cannot summarize its report", p.serial)
        summary = None
    if st is _UNSET:
        try:
            st = printers.status(p.serial) if hasattr(printers, "status") else None
        except Exception as exc:  # noqa: BLE001
            refused = datastore_mode.refusal_from(exc)
            if refused is not None:
                raise refused from None
            log.exception("printer %s: cannot read its status", p.serial)
            st = None
    fam = getattr(p, "family", "bambu")
    builtin = fam in ("bambu", "klipper")
    auto_possible = (
        bool(st["auto_possible"]) if isinstance(st, dict) and "auto_possible" in st else auto_slot.is_auto_possible(st)
    ) if builtin else False
    auto = (st["auto"] if isinstance(st, dict) and "auto" in st else auto_slot.default_store().active_view(p.serial)) if builtin else None
    view = {
        "id": p.serial,
        "name": registry.display_name(p),
        "model": p.model,
        "serial": p.serial,
        "ip": p.ip,
        "configured": p.configured,
        "state": state,
        "camera": {"kind": camera_kind(p.model) if fam == "bambu" else None},
        "model_name": model_name(p.model) if fam == "bambu" else p.model,
        "summary": summary,
        "family": fam,
        "pinned": bool(p.cert_fp),
        "auto_possible": auto_possible,
        "auto": auto,
    }
    if fam == "klipper":
        kf = getattr(printers, "klipper", None)
        view["host"] = p.host
        view["verified"] = bool(kf.verified(p.serial)) if kf is not None else None
        view["camera"] = {"kind": kf.camera_kind(p.serial) if kf is not None else None}
        view["model_name"] = _klipper_model_name(p, kf)
    elif fam != "bambu":
        provider = (printers.provider_for(fam) if isinstance(printers, family.Printers)
                    and not demo.is_on() else None)
        camera_reader = getattr(provider, "camera_kind", None)
        verifier = getattr(provider, "verified", None)
        view["host"] = p.host
        view["camera"] = {"kind": "mjpeg" if callable(camera_reader) and camera_reader(p.serial) == "mjpeg"
                          and callable(getattr(provider, "camera_source", None)) else None}
        view["verified"] = bool(verifier(p.serial)) if callable(verifier) else None
        view["model_name"] = p.model or fam
        view["auto_possible"] = False
        view["auto"] = None
    return view


def _hardware_view() -> dict:
    from ..bridge.klipper import hardware as klipper_hardware

    out: dict[str, list] = {"errors": [], "warnings": []}
    for module in (hardware, klipper_hardware):
        try:
            hw = module.load()
        except Exception as e:  # noqa: BLE001
            log.exception("hardware data cannot be loaded")
            out["errors"].append(f"{type(e).__name__}: {e}")
            continue
        out["errors"] += hw.errors
        out["warnings"] += hw.warnings
    return out


def _known(serial: str) -> registry.Printer:
    p = registry.load().get(serial)
    if p is None:
        raise HTTPException(404, "no such printer")
    return p


def _family_off(printers, fam: str) -> bool:
    if isinstance(printers, family.Printers):
        return printers.provider_for(fam) is None
    return fam == "klipper" and getattr(printers, "klipper", None) is None


def _editable(printers, serial: str) -> registry.Printer:
    if not registry.SERIAL.fullmatch(serial):
        raise HTTPException(404, "no such printer")
    p = _known(serial)
    if _family_off(printers, p.family):
        raise _ModuleOffError(p.family)
    return p


def _validate_patch_address(p: registry.Printer, body: dict, klipper: bool, port: int | None) -> tuple:
    if "address" in body:
        host, problem, note = hostaddr.inspect(body["address"])
        if problem:
            raise BadRequest(problem, "address")
    else:
        host, note = p.host, None
    if klipper:
        port = port if port is not None else p.port
        other = registry.klipper_at(registry.load(), host, port)
        if other is not None and other.serial != p.serial:
            raise _Conflict(f"{registry.display_name(other)} is already at {host}:{port}")
        if p.api_key and "api_key" not in body:
            raise BadRequest(NEEDS_KEY_TO_MOVE, "api_key")
    elif p.access_code and not p.cert_fp and "access_code" not in body:
        raise BadRequest(NEEDS_CODE_TO_MOVE, "access_code")
    return host, port, note


def _patch_checked(p: registry.Printer, body: dict) -> dict:
    from ..setup_console.printers_tab import API_KEY, BAD_API_KEY

    klipper = p.family == "klipper"
    if p.family not in ("bambu", "klipper") and set(body) - {"name"}:
        raise BadRequest("this printer family requires its own connection settings")
    want: dict = {}
    if "name" in body:
        name = body["name"]
        if not isinstance(name, str) or len(name) > 64 or not name.isprintable() or not name.strip():
            raise BadRequest("give the printer a name (printable text, at most 64 characters)", "name")
        want["name"] = name.strip()
    if "access_code" in body:
        if klipper:
            raise BadRequest("a Klipper printer has no Access Code (a Moonraker API key instead, when it wants one)", "access_code")
        code = body["access_code"].strip() if isinstance(body["access_code"], str) else ""
        if not registry.ACCESS_CODE.fullmatch(code):
            raise BadRequest(registry.BAD_ACCESS_CODE, "access_code")
        want["access_code"] = code
    if "unpin" in body:
        if klipper:
            raise BadRequest("unpin is for a Bambu printer", "unpin")
        if body["unpin"] is not True:
            raise BadRequest("unpin must be true", "unpin")
        if "access_code" not in body:
            raise BadRequest(NEEDS_CODE_TO_UNPIN, "access_code")
        want["unpin"] = True
    if "api_key" in body:
        if not klipper:
            raise BadRequest("api_key is for a Klipper printer", "api_key")
        key = body["api_key"].strip() if isinstance(body["api_key"], str) else None
        if key is None or (key and not API_KEY.fullmatch(key)):
            raise BadRequest(BAD_API_KEY, "api_key")
        want["api_key"] = key
    port = None
    if "port" in body:
        if not klipper:
            raise BadRequest("port is for a Klipper printer", "port")
        port = body["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise BadRequest("the port must be a number from 1 to 65535", "port")
    if "address" in body or port is not None:
        want["address"] = _validate_patch_address(p, body, klipper, port)
    return want


async def printer_list(request: Request):
    printers = get_ctx(request).printers
    def build():
        result = {"printers": [_printer_view(p, printers) for p in registry.load().values()]}
        if request.query_params.get("families") == "1" and isinstance(printers, family.Printers):
            result["extension_families"] = printers.extension_catalogue()
        return result
    return JSONResponse(await run_in_threadpool(build))


def _proof(request: Request) -> dict | None:
    """What the root helper's access check takes from this caller for the Klipper listener: an Enterprise user session.
    A paired device (the base Hub) has none, so the listener is left as it is and the answer hands over to the console."""
    token = getattr(request.state, "token", "") or ""
    if not str(getattr(request.state, "device", "")).startswith("user:"):       # a service account's token is not a helper session
        return None
    return {"enterprise_session": token, "client": getattr(request.client, "host", "") or ""} if token else None


def _listener_notes() -> tuple[str, str | None]:
    """(what the Klipper listener did about the change, the console screen to hand over to when the Hub could not change
    it), taken on the thread that made the change."""
    return " ".join(moonraker_takeover.take_notes()), moonraker_takeover.take_handoff()


def _listener_part(listener: str, handoff: str | None) -> dict:
    """The answer's listener fields: the sentences, and `console_path` (the console screen's hash, as the inventory answers
    give it) to open when the Hub could not change the listener."""
    return {**({"listener": listener} if listener else {}), **({"console_path": handoff} if handoff else {})}


async def _klipper_add(printers, body: dict, proof: dict | None = None):
    from ..setup_console.printers_tab import API_KEY, BAD_API_KEY

    host, name, port = body.get("host"), _opt(body, "name", str), _opt(body, "port", int, 7125)
    raw_key = body.get("api_key")
    if raw_key is not None and not isinstance(raw_key, str):
        raise BadRequest(BAD_API_KEY, "api_key")
    key = raw_key.strip() if isinstance(raw_key, str) else ""
    if key and not API_KEY.fullmatch(key):
        raise BadRequest(BAD_API_KEY, "api_key")
    if not isinstance(host, str) or not HOST.fullmatch(host.strip()):
        raise BadRequest("host is required: the Moonraker host name or address (letters, digits, . - :)", "host")
    if isinstance(port, bool) or not 1 <= port <= 65535:
        raise BadRequest("port must be between 1 and 65535", "port")

    def run() -> tuple[dict, str, str | None]:
        try:
            with moonraker_takeover.registering(proof):
                p = discovery.add((name or "").strip() or host.strip(), host.strip(), port)
        except registry.DuplicatePrinter as e:
            raise BadRequest(str(e), "host") from None
        if key:
            registry.set_api_key(p.serial, key)
            p = registry.load().get(p.serial, p)
        printers.sync()
        printers.wait_settled(p.serial, FIRST_STATE_WAIT)
        return (_printer_view(p, printers), *_listener_notes())

    view, listener, handoff = await run_in_threadpool(run)
    return JSONResponse({"printer": view, **_listener_part(listener, handoff)})


async def _bambu_add_by_address(printers, body: dict):
    if _family_off(printers, "bambu"):
        return _module_off("printers")

    def run_by_address() -> dict:
        try:
            res = setup_page.bambu_add_by_address({**body, "require_certificate": True}, allow_replace=False)
        except setup_page.Refused as e:
            if e.status == 409:
                raise
            raise BadRequest(e.message, e.extra.get("field")) from None
        serial = res["serial"]
        printers.sync()
        printers.wait_settled(serial, FIRST_STATE_WAIT)
        return _printer_view(registry.load()[serial], printers)

    try:
        return JSONResponse({"printer": await run_in_threadpool(run_by_address)})
    except setup_page.AlreadySetUpError:
        return _err(409, "exists", "this printer is already set up")
    except setup_page.Refused as e:
        return _err(e.status, "printer_rename_blocked", e.message, field=e.extra.get("field"))


async def printer_add(request: Request):
    ctx = get_ctx(request)
    printers = ctx.printers
    body = await _json(request)
    fam = body.get("family", "bambu")
    if fam in ("bambu", "klipper"):
        demo.stop()
    if fam == "klipper":
        if _family_off(printers, fam):
            return _module_off(fam)
        return await _klipper_add(printers, body, _proof(request))
    if fam != "bambu":
        from ..bridge import onboarding

        if not isinstance(fam, str) or not isinstance(printers, family.Printers) or fam not in printers.extension_names():
            raise BadRequest("unknown or disabled printer family", "family")
        if set(body) - {"family", "candidate", "name"}:
            raise BadRequest("extension onboarding accepts only family, candidate and name")
        def run_extension():
            try:
                p = onboarding.onboard(printers, fam, body.get("candidate"), body.get("name"))
            except ValueError:
                raise BadRequest("invalid printer candidate or provider response") from None
            printers.sync()
            return _printer_view(p, printers)
        try:
            return JSONResponse({"printer": await run_in_threadpool(run_extension)})
        except registry.AlreadyConfigured:
            return _err(409, "exists", "this printer is already set up")
    if _family_off(printers, fam):
        return _module_off("printers")
    if "address" in body or "ip" in body:
        return await _bambu_add_by_address(printers, body)
    serial, code = body.get("serial"), body.get("access_code")
    if not isinstance(serial, str) or not serial.strip():
        raise BadRequest("serial is required", "serial")
    if not isinstance(code, str) or not code.strip():
        raise BadRequest("access_code is required", "access_code")
    name = _opt(body, "name", str)
    serial, code = serial.strip(), code.strip()
    problem = registry.check_fields(serial, code)
    if problem:
        raise BadRequest(problem, "serial" if problem == registry.BAD_SERIAL else "access_code")

    def run() -> dict | None:
        old = registry.load().get(serial)
        if old is None or not old.ip:
            raise HTTPException(404, NOT_SEEN)
        replace = old is not None and old.configured and printers.state(serial) != "connected"
        try:
            p = registry.set_code(serial, code, name, replace=replace, inventory_client=ctx.sm)
        except registry.AlreadyConfigured:
            return None
        printers.sync()
        printers.wait_settled(serial, FIRST_STATE_WAIT)
        return _printer_view(p, printers)

    try:
        view = await run_in_threadpool(run)
    except registry.RenameBlocked as e:
        return _err(409, "printer_rename_blocked", str(e), field="name")
    return _err(409, "exists", "this printer is already set up") if view is None else JSONResponse({"printer": view})


async def printer_get(request: Request):
    printers = get_ctx(request).printers
    serial = request.path_params["id"]

    def build() -> dict:
        p = _known(serial)
        st = printers.status(serial) if hasattr(printers, "status") else None
        pv = _printer_view(p, printers, st=st)
        return {"printer": pv, "status": st, "hardware": _hardware_view(), "auto": pv["auto"]}

    return JSONResponse(await run_in_threadpool(build))


async def printer_command(request: Request):
    printers = get_ctx(request).printers
    serial = request.path_params["id"]
    body = await _json(request)
    action = body.get("action")
    if action not in ACTIONS:
        raise BadRequest("action must be one of: " + ", ".join(ACTIONS))
    device = request.state.device

    def run() -> dict:
        result = "ok"
        try:
            if isinstance(printers, family.Printers) and printers.family_of(serial) not in ("bambu", "klipper"):
                if action == "stop" and body.get("confirm") is not True:
                    raise BadRequest("stopping a print needs confirm: true", "confirm")
            return printers.command(serial, action)
        except Exception as e:
            result = type(e).__name__
            raise
        finally:
            log.info("printer command device_id=%s serial=%s action=%s result=%s", device, serial, action, result)

    try:
        reply = await run_in_threadpool(run)
    except PrinterOffline:
        return _err(409, "printer_offline", "the printer is offline; check that it is on and on the network")
    except NoReply:
        return _err(504, "no_reply", "the printer did not answer in time")
    except UnknownPrinter:
        return _err(404, "not_found", "no such printer")
    except family.ModuleOff as e:
        return _module_off(e.family)
    except family.NotSupported:
        return _err(409, "not_supported", "this printer does not support that control")
    except Exception as e:
        from ..plugins.print_management import control_gate

        if isinstance(e, control_gate.ControlBlocked):
            return _err(409, e.code, str(e))
        raise
    if isinstance(printers, family.Printers) and printers.family_of(serial) not in ("bambu", "klipper") and reply.get("ok") is False:
        return _err(409, "refused", "the printer refused the control")
    return JSONResponse({"ok": True, "reply": reply})


async def printer_scan(request: Request):
    printers = get_ctx(request).printers
    body = await _json(request)
    fam = _opt(body, "family", str, "klipper")
    if fam != "klipper":
        from ..bridge import onboarding

        if set(body) != {"family"}:
            raise BadRequest("extension discovery accepts only family")
        if not isinstance(printers, family.Printers) or fam not in printers.extension_names():
            return _module_off(fam)
        try:
            found = await run_in_threadpool(onboarding.discover, printers, fam)
        except ValueError:
            raise BadRequest("invalid provider discovery response") from None
        return JSONResponse({"found": found})
    subnet = _opt(body, "subnet", str)
    kf = getattr(printers, "klipper", None)
    if kf is None:
        return _module_off("klipper")
    try:
        found = await run_in_threadpool(kf.scan, subnet)
    except ValueError as e:
        raise BadRequest(str(e)) from None
    return JSONResponse({"found": found})


async def printer_test(request: Request):
    from ..bridge.klipper import moonraker
    from ..setup_console.printers_tab import API_KEY, BAD_API_KEY, checked_address, port_of

    printers = get_ctx(request).printers
    body = await _json(request)
    demo.stop()
    fam = body.get("family")
    if fam == "bambu":
        raise BadRequest("A Bambu Lab printer is tested when it is added.", "family")
    if fam != "klipper":
        raise BadRequest("family must be klipper", "family")
    if _family_off(printers, "klipper"):
        return _module_off("klipper")
    raw_key = body.get("api_key")
    if raw_key is not None and not isinstance(raw_key, str):
        raise BadRequest(BAD_API_KEY, "api_key")
    key = raw_key.strip() if isinstance(raw_key, str) else ""
    if key and not API_KEY.fullmatch(key):
        raise BadRequest(BAD_API_KEY, "api_key")
    try:
        port = port_of(body)
        host, _, _ = await run_in_threadpool(checked_address, body, "host")
    except setup_page.Refused as e:
        raise BadRequest(e.message, e.extra.get("field")) from None

    with _test_lock:
        now = time.monotonic()
        if now - _last_test[0] < setup_page.CHECK_GAP:
            return _err(429, "rate_limited", f"wait {setup_page.CHECK_GAP:.0f} s between checks")
        _last_test[0] = now

    def run() -> bool:
        try:
            info = moonraker.Moonraker(host, port, key).info()
        except moonraker.Unauthorized:
            raise BadRequest("Moonraker wants a valid API key", "api_key") from None
        except moonraker.MoonrakerError:
            return False
        return isinstance(info, dict) and isinstance(info.get("state"), str)

    return JSONResponse({"reachable": await run_in_threadpool(run)})


async def printer_patch(request: Request):
    ctx = get_ctx(request)
    printers = ctx.printers
    serial = request.path_params["id"]
    body = await _json(request)
    unknown = sorted(set(body) - PATCH_KEYS)
    if unknown:
        raise BadRequest("unknown key: " + ", ".join(unknown) + " (allowed: " + ", ".join(sorted(PATCH_KEYS)) + ")")
    if not body:
        raise BadRequest("nothing to change: give one or more of " + ", ".join(sorted(PATCH_KEYS)))
    device = request.state.device
    proof = _proof(request)

    def run() -> dict:
        want = _patch_checked(_editable(printers, serial), body)
        changed = []
        if "name" in want:
            registry.rename(serial, want["name"], inventory_client=ctx.sm)
            changed.append("name")
        if "address" in want:
            host, port, _ = want["address"]
            with moonraker_takeover.registering(proof):     # the old address goes out of the listener, the new one comes in
                registry.set_address(serial, host, port)
            changed += (["address"] if "address" in body else []) + (["port"] if "port" in body else [])
        if "access_code" in want:
            registry.set_code(serial, want["access_code"], replace=True)
            changed.append("access_code")
        if "api_key" in want:
            registry.set_api_key(serial, want["api_key"])
            changed.append("api_key")
        if "unpin" in want:
            registry.clear_pin(serial)
            changed.append("unpin")
        printers.sync()
        if set(changed) - {"name"}:
            printers.wait_settled(serial, FIRST_STATE_WAIT)
        out = {"printer": _printer_view(_known(serial), printers), "changed": changed}
        note = want["address"][2] if "address" in want else None
        if note:
            out["note"] = note
        out.update(_listener_part(*_listener_notes()))
        return out

    try:
        out = await run_in_threadpool(run)
    except _ModuleOffError as e:
        return _module_off("klipper" if e.family == "klipper" else "printers")
    except _Conflict as e:
        return _err(409, "exists", str(e), field="address")
    except registry.RenameBlocked as e:
        return _err(409, "printer_rename_blocked", str(e), field="name")
    log.info("printer edit device_id=%s serial=%s changed=%s", device, serial, ",".join(out["changed"]))
    return JSONResponse(out)


async def printer_delete(request: Request):
    printers = get_ctx(request).printers
    serial = request.path_params["id"]
    device = request.state.device
    proof = _proof(request)

    def run() -> tuple[bool, str, str | None]:
        _editable(printers, serial)
        with moonraker_takeover.registering(proof):
            gone = registry.remove(serial)
        if gone:
            auto_slot.default_store().drop_printer(serial)
        printers.sync()
        return (gone, *_listener_notes())      # what the Klipper listener did about it

    try:
        gone, listener, handoff = await run_in_threadpool(run)
    except _ModuleOffError as e:
        return _module_off("klipper" if e.family == "klipper" else "printers")
    except registry.RenameBlocked as e:
        return _err(409, "printer_rename_blocked", str(e))
    if not gone:
        return _err(404, "not_found", "no such printer")
    log.info("printer forget device_id=%s serial=%s", device, serial)
    return JSONResponse({"ok": True, "id": serial, **_listener_part(listener, handoff)})


ROUTES = (
    route("GET", "/api/printers", printer_list),
    route("POST", "/api/printers", printer_add),
    route("POST", "/api/printers/scan", printer_scan),
    route("POST", "/api/printers/test", printer_test),
    route("GET", "/api/printers/{id}", printer_get),
    route("PATCH", "/api/printers/{id}", printer_patch),
    route("DELETE", "/api/printers/{id}", printer_delete),
    route("POST", "/api/printers/{id}/command", printer_command),
)
