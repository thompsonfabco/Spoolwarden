"""The Printers tab, beyond what setup_page.py had: both families' controls. Addresses are kept as typed (hostaddr).

    POST printers/klipper {code, host[, port, name, api_key]}     add one (no Access Code; its API key is optional)
    POST printers/klipper/probe {code, host[, port, api_key]}    read /printer/info before adding, without saving
    GET export/printers.csv  (X-Setup-Code or trusted cookie)    export printer and slot data already held by the Hub
    POST printers/scan {code[, subnet]}             look for Moonraker on this server's /24 or a private one: it records what
                                                    it finds, unconfigured, so it needs the code; one at a time, 30 s apart
    POST printers/pack {}                           the printer pack's commands, checked against the signed release
    POST printers/{serial}/rename {code, name}      POST printers/{serial}/address {code, address[, port]}
    POST printers/{serial}/unpin {code, access_code}   Bambu: forget its pinned certificate; the Access Code comes with it
    POST printers/{serial}/connect {code[, api_key]}   Klipper: a scanned printer goes into use
    POST printers/{serial}/api_key {code, key}      Klipper: write-only; empty clears it
    POST printers/{serial}/lane_data {code, mode}   Klipper: auto, on or off
    POST printers/{serial}/detect {}                Klipper: what it is
    POST printers/{serial}/map {code}  GET printers/{serial}/map  POST printers/{serial}/map/stop {code}
        Bambu: slot mapping on the server's own connection, so the printer never sees a second LAN client
    POST printers/{serial}/report {code}            Bambu: collect a printer report now (bridge/printer_report.py), as the app's
                                                    "Collect a report"; kept beside the printer's other files, the last five
    POST printers/{serial}/reports {code}           the kept reports: [{name, size, at}], newest first, and what they never hold
    POST printers/{serial}/reports/{name} {code}    one of them, to save (the server's own files: no root needed)
"""
from __future__ import annotations

import csv
import functools
import io
import ipaddress
import re
import threading
import time

import anyio

from .. import config, csv_io, datastore_mode, demo, hostaddr, moonraker_takeover, release, updates
from ..bridge import ams, camera, mapping, registry
from ..bridge.connection import PrinterOffline, UnknownPrinter
from ..bridge.klipper import discovery
from ..bridge.klipper.moonraker import Moonraker, MoonrakerError, Unauthorized
from ..bridge.slottest import NoStatus, PrinterBusy
from .texts import say

# Map by loading filament (bridge/manual.py): (route, method, call)
MANUAL_STEPS = [
    ("start", "POST", lambda mm, s, b: mm.start(s)),
    ("", "GET", lambda mm, s, b: mm.view(s)),
    ("confirm", "POST", lambda mm, s, b: mm.confirm(s, b.get("session"), b.get("position"), b.get("reported"),
                                                     b.get("nozzle"), b.get("by_hand") is True)),
    ("skip", "POST", lambda mm, s, b: mm.skip(s, b.get("session"), b.get("position"))),
    ("stop", "POST", lambda mm, s, b: mm.stop(s, b.get("session"))),
    ("offer", "POST", lambda mm, s, b: mm.answer_offer(s, b.get("share") is True)),
]

SCAN_GAP = 30.0
API_KEY = re.compile(r"[!-~]{1,64}")
BAD_API_KEY = "a Moonraker API key has no spaces and at most 64 characters"
OFFLINE = "the printer is offline; check that it is on and on the network"


def port_of(body: dict) -> int:
    from ..setup_page import Refused

    port = body.get("port", discovery.DEFAULT_PORT)
    try:
        if isinstance(port, bool):
            raise ValueError
        port = int(port)
    except (TypeError, ValueError):
        raise Refused(400, "the port must be a number from 1 to 65535", field="port") from None
    if not 1 <= port <= 65535:
        raise Refused(400, "the port must be a number from 1 to 65535", field="port")
    return port


def checked_address(body: dict, key: str = "address") -> hostaddr.Inspected:
    """The address as it will be kept, with the note to show beside it (the unit doesn't reach it) or None."""
    from ..setup_page import Refused

    a = hostaddr.inspect(body.get(key))
    if a.problem:
        raise Refused(400, a.problem, field=key)
    return a


def scan_net(subnet):
    """The network `printers/scan` looks at (an own or a private IPv4 one, at most a /24), or Refused."""
    from ..setup_page import Refused
    if not subnet:
        net = discovery.own_subnet()
        if net is None:
            raise Refused(400, "can't tell this Hub's network; give a subnet such as 192.168.1.0/24", field="subnet")
        return net
    try:
        net = ipaddress.ip_network(str(subnet).strip(), strict=False)
    except ValueError:
        raise Refused(400, "give a subnet such as 192.168.1.0/24", field="subnet") from None
    if net.version != 4 or not net.is_private or net.is_loopback or net.is_link_local or net.is_multicast:
        raise Refused(400, "scan your own network: a private IPv4 subnet such as 192.168.1.0/24", field="subnet") from None
    if net.prefixlen < 24:
        raise Refused(400, "scan at most a /24 (256 addresses)", field="subnet")
    return net


def printer_states(page, rows=None, *, unlocked: bool = True) -> list[dict]:
    """One entry per listed printer: `serial`, `family`, `state` (as `G state` gives it), `job` (None while the Hub has
    no status: the printer's `gcode_state`, `name`, `percent`, `remaining_min`, `eta`, `layer`, `total_layers`) and
    `slots` (the units of the printer's status, None while there is none) and, for a Bambu printer, `mapped` (the
    server holds a slot map for it: the file only, no connection). Read from the managers' held reports and cached
    spool lists; no address or key, only the serial the list already shows."""
    from ..setup_page import _serial_hash

    out = []
    for i, row in enumerate(page._printer_rows(unlocked=True) if rows is None else rows, 1):
        serial = row["serial"]
        st = None
        if row["configured"] and page.printers is not None:
            try:
                st = page.printers.status(serial)
            except Exception as exc:  # noqa: BLE001 - one odd report must not fail the whole list
                refused = datastore_mode.refusal_from(exc)
                if refused is not None:
                    raise refused from None
                st = None
        job = None
        if isinstance(st, dict):
            job = {"gcode_state": st.get("gcode_state"), "name": st.get("job") or None, "percent": st.get("percent"),
                   "remaining_min": st.get("remaining_min"), "eta": st.get("eta"), "layer": st.get("layer"),
                   "total_layers": st.get("total_layers")}
        entry = {"serial": serial if unlocked else f"locked-{i}", "serial_hash": _serial_hash(serial),
                 "family": row["family"], "state": row["state"], "job": job,
                 "slots": st.get("ams") if isinstance(st, dict) else None, "redacted": not unlocked}
        if row["family"] == "bambu":
            entry["mapped"] = bool(row["configured"] and ams.load_map(serial).slots)
        out.append(entry)
    return out


def printers_csv(page) -> str:
    def cell(value):
        return "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else value

    rows = page._printer_rows()
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("name", "kind", "model", "slot", "spool"))
    for row, state in zip(rows, printer_states(page, rows), strict=True):
        kind = row["family"]
        # the kit's rule, so both exports name a printer alike (an address or the serial is never in the file)
        name = csv_io.export_printer_name(row["name"], kind, row["serial"], (row["ip"], row.get("host", "")))
        printer = (cell(name), kind, cell(row["model"]))
        slots = [slot for unit in state["slots"] or [] for slot in unit["slots"]]
        if not slots:
            writer.writerow((*printer, "", ""))
        for slot in slots:
            spool = (slot.get("spool") or {}).get("id")
            writer.writerow((*printer, cell(slot["label"]), spool if type(spool) is int else None))
    return output.getvalue()


async def rename_printer(page, request, body) -> registry.RenameResult:
    """Return the locked result to the in-process caller without changing the HTTP response."""
    from ..setup_page import Refused

    serial = page._serial(request)
    name = page._opt_text(body, "name")
    if not name:
        raise Refused(400, "give the printer a name", field="name")

    def run() -> registry.RenameResult:
        page._entry(serial)
        try:
            result = registry.rename_with_result(serial, name, inventory_client=page.inventory_client)
        except registry.RenameBlocked as e:
            raise Refused(409, str(e), field="name") from None
        except demo.NotInDemo:
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE) from None
        if result is None:
            raise Refused(404, "no such printer")
        page.printers.sync()
        return result

    return await anyio.to_thread.run_sync(run)


def routes(page) -> list[tuple]:
    from .. import klipper_cli
    from . import printer_care_tab
    from ..setup_page import Refused

    def stopped_in_demo(fn):
        """A registry writer stops in the demo (`demo.NotInDemo`): the route answers the stop, not "internal error"."""
        @functools.wraps(fn)
        async def route(request, body):
            try:
                return await fn(request, body)
            except demo.NotInDemo:
                raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE) from None
        return route

    w = lambda fn: page.guard(stopped_in_demo(fn), write=True)  # noqa: E731
    g = lambda fn: page.guard(stopped_in_demo(fn))  # noqa: E731

    def not_in_demo() -> None:
        """The demo reaches no printer, no network and no download: add, probe, scan and the add-on pack stop here."""
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
    scan_lock = threading.Lock()
    last_scan = [-SCAN_GAP]

    def api_key(body: dict) -> str:
        key = body.get("api_key", body.get("key"))
        key = key.strip() if isinstance(key, str) else ""
        if key and not API_KEY.fullmatch(key):
            raise Refused(400, BAD_API_KEY, field="key" if "key" in body and "api_key" not in body else "api_key")
        return key

    def klipper_entry(serial: str) -> registry.Printer:
        p = page._entry(serial)
        if p.family != "klipper":
            raise Refused(400, "that is for a Klipper printer")
        return p

    def found_by_name(host: str, port: int) -> registry.Printer | None:
        """The unconfigured entry a scan left at the address a typed name resolves to, if any."""
        if hostaddr.is_literal(host):
            return None
        at = hostaddr.addresses(host)
        return next((p for p in registry.load().values()
                     if p.family == "klipper" and not p.configured and p.port == port and p.host in at), None)

    def bambu_entry(serial: str) -> registry.Printer:
        p = page._entry(serial)
        if p.family != "bambu":
            raise Refused(400, "that is for a Bambu printer")
        return p

    async def klipper_add(request, body):
        not_in_demo()
        page._manager("klipper")
        name, key, port = page._opt_text(body, "name"), api_key(body), port_of(body)

        proof = page._helper_proof(body)

        def run() -> tuple[str, str | None, str]:
            host, _, note = checked_address(body, "host")
            same = registry.klipper_at(registry.load(), host, port) or found_by_name(host, port)
            if same is not None and same.configured:
                raise Refused(409, f"{registry.display_name(same)} is already at {host}:{port}", field="host")
            with moonraker_takeover.registering(proof):     # the listener follows once, when the printer is all in
                if same is not None:        # a scan found it (by this address, or the address this name stands for): into use
                    registry.configure_klipper(same.serial, name)
                    if same.host.lower() != host.lower():
                        registry.set_address(same.serial, host, port)       # the name, as typed, is what the owner wants kept
                    pid = same.serial
                else:
                    pid = registry.add_klipper(name or host, host, port).serial
            if key:
                registry.set_api_key(pid, key)
            page.printers.sync()
            return pid, note, " ".join(moonraker_takeover.take_notes())     # what the Klipper listener did about it, or the offer
        pid, note, listener = await anyio.to_thread.run_sync(run)
        page.audit(request, f"klipper printer {pid} added")
        return {"ok": True, "serial": pid, **({"note": note} if note else {}), **({"listener": listener} if listener else {})}

    async def klipper_probe(request, body):
        not_in_demo()
        page._manager("klipper")
        key, port = api_key(body), port_of(body)
        host, _, _ = await anyio.to_thread.run_sync(checked_address, body, "host")
        page._gap()

        def run() -> bool:
            try:
                info = Moonraker(host, port, key).info()
            except Unauthorized:
                raise Refused(400, say("hub_moonraker_bad_key"), field="api_key") from None
            except MoonrakerError:
                return False
            return isinstance(info, dict) and isinstance(info.get("state"), str)

        return {"reachable": await anyio.to_thread.run_sync(run)}

    async def scan(request, body):
        not_in_demo()
        fam = body.get("family", "klipper")
        if fam != "klipper":
            from ..bridge import family, onboarding
            if (not isinstance(fam, str) or not isinstance(page.printers, family.Printers)
                    or fam not in page.printers.extension_names()
                    or set(body) - {"code", "family"}):
                raise Refused(400, "invalid extension discovery request")

            def scan_extension():
                if not scan_lock.acquire(blocking=False):
                    raise Refused(429, "a scan is running")
                try:
                    wait = last_scan[0] + SCAN_GAP - time.monotonic()
                    if wait > 0:
                        raise Refused(429, f"wait {wait:.0f} s between scans")
                    last_scan[0] = time.monotonic()
                    try:
                        return onboarding.discover(page.printers, fam)
                    except (ValueError, family.ModuleOff, family.NotSupported):
                        raise Refused(400, "invalid provider discovery response") from None
                finally:
                    scan_lock.release()

            rows = await anyio.to_thread.run_sync(scan_extension)
            page.audit(request, f"scanned for {fam} printers, {len(rows)} found")
            return {"ok": True, "found": rows}
        page._manager("klipper")
        subnet = body.get("subnet")

        def run() -> dict:
            net = scan_net(subnet)
            if not scan_lock.acquire(blocking=False):
                raise Refused(429, "a scan is running")
            try:
                wait = last_scan[0] + SCAN_GAP - time.monotonic()
                if wait > 0:
                    raise Refused(429, f"wait {wait:.0f} s between scans")
                last_scan[0] = time.monotonic()
                found = discovery.scan(net, port=discovery.DEFAULT_PORT)
                rows = []
                for host, port in found:
                    p = registry.detected_klipper(host, port)
                    rows.append({"serial": p.serial, "host": host, "port": port, "configured": p.configured})
                return {"ok": True, "subnet": str(net), "found": rows}
            finally:
                scan_lock.release()
        r = await anyio.to_thread.run_sync(run)
        page.audit(request, f"scanned for Klipper printers, {len(r['found'])} found")
        return r

    async def pack(request, body):
        not_in_demo()
        page._manager("klipper")
        page._gap()

        def run() -> dict:
            try:
                info = klipper_cli.pack_info(updates.current_version(), config.load())
            except release.ReleaseError as e:       # no command at all, never an unchecked one
                raise Refused(409, f"no Klipper add-on command: {e}", reason=str(e)) from None
            return {k: info[k] for k in ("version", "instead_of", "lines") if k in info}
        return await anyio.to_thread.run_sync(run)

    async def rename(request, body):
        result = await rename_printer(page, request, body)
        action = "renamed" if result.changed else "name unchanged"
        page.audit(request, f"printer {page._serial(request)} {action}")
        return {"ok": True}

    async def change_address(request, body):
        """`access_code` (Bambu Lab only, optional): saved with the new address, as `PATCH /api/printers` does:
        the page, the web app and the app all ask for it, so every interface behaves the same."""
        serial = page._serial(request)
        access = page._access_code(body) if "access_code" in body else None
        proof = page._helper_proof(body)

        def run() -> tuple[str | None, str]:
            p = page._entry(serial)
            if access is not None and p.family == "klipper":
                raise Refused(400, "a Klipper printer has no Access Code", field="access_code")
            port = port_of({"port": body.get("port", p.port)}) if p.family == "klipper" else None
            host, _, note = checked_address(body)
            if p.family == "klipper":
                other = registry.klipper_at(registry.load(), host, port)
                if other is not None and other.serial != serial:
                    raise Refused(409, f"{registry.display_name(other)} is already at {host}:{port}", field="address")
            with moonraker_takeover.registering(proof):     # the old address goes out of the listener, the new one comes in
                registry.set_address(serial, host, port)
            if access is not None:
                registry.set_code(serial, access, replace=True)     # clears the pin, as adding the printer again
            page.printers.sync()
            return note, " ".join(moonraker_takeover.take_notes())
        note, listener = await anyio.to_thread.run_sync(run)
        page.audit(request, f"printer {serial} address changed")
        return {"ok": True, **({"note": note} if note else {}), **({"listener": listener} if listener else {})}

    async def unpin(request, body):
        serial = page._serial(request)
        if "access_code" not in body:       # the stored code never goes to a certificate it hasn't seen
            raise Refused(400, "trusting a new certificate needs the printer's Access Code in the same request")
        access = page._access_code(body)

        def run() -> None:
            if not bambu_entry(serial).configured:
                raise Refused(409, "that printer is not set up here; add it with its Access Code first")
            registry.set_code(serial, access, replace=True)     # clears the pin, as adding the printer again
            page.printers.sync()
        await anyio.to_thread.run_sync(run)
        page.audit(request, f"printer {serial} certificate pin cleared, access code replaced")
        return {"ok": True}

    async def connect(request, body):
        serial, key = page._serial(request), api_key(body)
        proof = page._helper_proof(body)

        def run() -> str:
            klipper_entry(serial)
            with moonraker_takeover.registering(proof):     # the listener follows once, when the printer is in use
                registry.configure_klipper(serial, "")
            if key:
                registry.set_api_key(serial, key)
            page.printers.sync()
            return " ".join(moonraker_takeover.take_notes())     # what the Klipper listener did about it, or the offer
        listener = await anyio.to_thread.run_sync(run)
        page.audit(request, f"klipper printer {serial} put into use")
        return {"ok": True, **({"listener": listener} if listener else {})}

    async def set_key(request, body):
        serial, key = page._serial(request), api_key(body)

        def run() -> None:
            klipper_entry(serial)
            registry.set_api_key(serial, key)
            page.printers.sync()
        await anyio.to_thread.run_sync(run)
        page.audit(request, f"printer {serial} API key {'stored' if key else 'cleared'}")
        return {"ok": True, "set": bool(key)}

    async def lane_data(request, body):
        serial, mode = page._serial(request), body.get("mode")
        if mode not in registry.LANE_DATA:
            raise Refused(400, "mode must be one of: " + ", ".join(registry.LANE_DATA))

        def run() -> None:
            klipper_entry(serial)
            registry.set_lane_data(serial, mode)
            page.printers.sync()
        await anyio.to_thread.run_sync(run)
        page.audit(request, f"printer {serial} lane data {mode}")
        return {"ok": True}

    async def detect(request, body):
        not_in_demo()
        serial = page._serial(request)
        await anyio.to_thread.run_sync(klipper_entry, serial)
        page._gap()
        return await anyio.to_thread.run_sync(lambda: klipper_cli.detect(klipper_entry(serial)))

    def mapper_of(serial: str):
        bambu_entry(serial)
        if page.mapper is None:
            raise Refused(409, "slot mapping isn't running on this Hub")
        return page.mapper

    async def map_start(request, body):
        not_in_demo()                       # the slot test writes to a printer: the pretend ones are not mapped
        serial = page._serial(request)

        def run() -> str:
            from ..plugins.print_management import control_gate

            m = mapper_of(serial)
            try:
                return m.start(serial)
            except control_gate.ControlBlocked as e:
                raise Refused(409, str(e)) from None
            except mapping.AlreadyRunning as e:
                raise Refused(409, e.message) from None
            except mapping.CertChanged:
                raise Refused(409, camera.CERT_CHANGED) from None
            except PrinterBusy as e:
                raise Refused(409, f"the printer is busy ({e}); try again once it is idle") from None
            except NoStatus as e:
                raise Refused(409, str(e)) from None
            except PrinterOffline:
                raise Refused(409, OFFLINE) from None
            except UnknownPrinter:
                raise Refused(404, "no such printer") from None
        job = await anyio.to_thread.run_sync(run)
        page.audit(request, f"printer {serial} slot mapping started")
        return {"ok": True, "job_id": job}

    async def report_collect(request, body):
        serial = page._serial(request)

        def run() -> dict:
            m = mapper_of(serial)
            try:
                r = m.report(serial)
            except PrinterOffline:
                raise Refused(409, "the printer cannot be reached and the Hub has saved nothing about it yet") from None
            except UnknownPrinter:
                raise Refused(404, "no such printer") from None
            except OSError as e:
                raise Refused(500, f"the report could not be kept ({type(e).__name__})") from None
            note = None if r.get("live", True) else (
                "The printer could not be reached: this report is built from what the Hub saved"
                + (f" (newest record {time.strftime('%Y-%m-%d %H:%M', time.localtime(r['saved_until']))})"
                   if r.get("saved_until") else "") + ".")
            return {"ok": True, "name": r["name"], "live": r.get("live", True), "note": note}
        res = await anyio.to_thread.run_sync(run)
        page.audit(request, f"printer {serial} report collected")
        return res

    async def report_list(request, body):
        serial = page._serial(request)

        def run() -> dict:
            bambu_entry(serial)
            from ..bridge import printer_report
            return {"reports": printer_report.saved(serial), "never": printer_report.NEVER}
        return await anyio.to_thread.run_sync(run)

    async def report_download(request, body):
        from starlette.responses import Response
        serial, name = page._serial(request), request.path_params["name"]

        def run() -> bytes:
            bambu_entry(serial)
            from ..bridge import printer_report
            try:
                return printer_report.read_saved(serial, name)
            except OSError:
                raise Refused(404, "no such report") from None
        data = await anyio.to_thread.run_sync(run)
        page.audit(request, f"printer {serial} report downloaded")
        return Response(data, media_type="application/xml",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    def manual(what: str, fn):
        """A manual-map step (bridge/manual.py): the same answers as the kit API gives the app."""
        from ..bridge import manual as manual_mod

        async def route(request, body):
            serial = page._serial(request)

            def run():
                if page._entry(serial).family == "klipper":
                    kf = getattr(page.printers, "klipper", None)
                    if kf is None:
                        raise Refused(409, "the \"Klipper printers\" Feature is off on this Hub")
                    session = kf.manual
                else:
                    session = mapper_of(serial).manual
                try:
                    return fn(session, serial, body)
                except manual_mod.ManualError as e:
                    raise Refused(e.status, str(e)) from None
            out = await anyio.to_thread.run_sync(run)
            if what != "view":
                page.audit(request, f"printer {serial} manual map {what}")
            return out
        return route

    async def map_get(request, body):
        serial = page._serial(request)
        return await anyio.to_thread.run_sync(lambda: mapper_of(serial).view(serial))

    async def map_stop(request, body):
        serial = page._serial(request)
        m = await anyio.to_thread.run_sync(mapper_of, serial)
        m.abort(serial, pending=False)  # the slots are put back first, as when the command line's run is stopped
        page.audit(request, f"printer {serial} slot mapping stopped")
        return {"ok": True}

    async def states(request, body):
        """Every printer's state, job and slots in one read: what the Hub already holds, no new connection."""
        unlocked = True if request.method == "POST" else await page._is_unlocked(
            request, allow_explicit_in_enterprise=(request.method == "POST"), propagate_explicit_refusal=True
        )
        return {"printers": await anyio.to_thread.run_sync(lambda: printer_states(page, unlocked=unlocked)),
                "printers_redacted": not unlocked}

    async def export_csv(request, body):
        from starlette.responses import Response

        body = {"code": request.headers.get("x-setup-code", "")}
        token = page._trusted_token(request, body)
        await page._code_ok(request, body)
        data = await anyio.to_thread.run_sync(printers_csv, page)
        page.audit(request, "printers CSV downloaded")
        if token:
            request.state.set_trust = token
        return Response(data, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="printers.csv"'})

    one = "/printers/{serial}"
    return [*printer_care_tab.routes(page), ("/printers/states", g(states), "GET"), ("/printers/states", w(states), "POST"), ("/printers/klipper", w(klipper_add), "POST"), ("/printers/scan", w(scan), "POST"),
            ("/printers/klipper/probe", w(klipper_probe), "POST"), ("/export/printers.csv", g(export_csv), "GET"),
            ("/printers/pack", g(pack), "POST"),
            (one + "/rename", w(rename), "POST"), (one + "/address", w(change_address), "POST"),
            (one + "/unpin", w(unpin), "POST"), (one + "/connect", w(connect), "POST"),
            (one + "/api_key", w(set_key), "POST"), (one + "/lane_data", w(lane_data), "POST"),
            (one + "/detect", g(detect), "POST"),
            (one + "/map", w(map_start), "POST"), (one + "/map", g(map_get), "GET"),
            (one + "/map/stop", w(map_stop), "POST"),
            (one + "/report", w(report_collect), "POST"), (one + "/reports", w(report_list), "POST"),
            (one + "/reports/{name}", w(report_download), "POST"),
            *[(one + "/manual-map" + (f"/{name}" if name else ""), (w if method == "POST" else g)(manual(name or "view", fn)),
               method) for name, method, fn in MANUAL_STEPS]]
