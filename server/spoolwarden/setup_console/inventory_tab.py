"""The inventory screens of the console (plan 5.2): import, report, old data, Klipper compatibility, field definitions,
currency, vendors. The screens sit at the hashes of INTERFACES-wave1-builder2.md section 1.

    GET  inventory/state                 {empty, demo, report, printers_pending, old_data, fail_closed, listener, sources,
                                         console}, addresses taken out. No code
    GET  inventory/restore-preview       the import report of the pending backup upload (restore with import), or null
    GET  inventory/klipper               the Klipper printers and the ones still on another address (each is asked)
    POST inventory/printer-edits {code, on}      the D7 switch `inventory_printer_edits` (the helper saves the setting)
    POST inventory/reader-only {code, on}        the switch `inventory_reader_only`, saved the same way
    POST inventory/probe {code, url}     the certificate of the other inventory (helper op inventory_source_probe checks, this server reads), nothing stored
    POST inventory/upload  (the file as the body; X-Setup-Code)   the file to import, written to the state folder, then
                                         pinned by the helper (inventory_file_upload)
    GET  inventory/fields/{entity}       the field definitions of spool, filament or vendor
    POST inventory/fields/{entity}/{key} {code, name, order, ...}   with field_type: add one, never change a stored one
                                         (409 `field_exists`); without: change only the parts sent. Never delete or retype
    GET  inventory/currency, POST inventory/currency {code, currency}
    GET  inventory/vendors               the vendors with how many filaments each has, and the filaments
    POST inventory/vendors/{id} {code, ...} edit, POST inventory/filaments/{id}/delete, POST inventory/vendors/{id}/delete
                                         {code} (409 `in_use` with `used_by` while a record still refers to it)
    POST inventory/not-sent/seen {code}  D457: mark the changes kept before a restore, never sent, as seen; {marked: n}.
                                         The Checks row `hub.inventory-not-sent` offers it (status.not_sent_rows)
    POST inventory/klipper-jobs/go-on {code}  waiting Klipper printers record what Moonraker still holds; {printers: n}
    POST inventory/klipper-jobs/seen {code}   the counted Klipper jobs leave the Checks rows; {jobs: n}
The page's own client sends only GET and POST, so these are POSTs here; the Hub API's twins use PUT, PATCH and DELETE.
The root jobs (import, "Remove old Spoolman data", the Klipper switch) are started through `POST job` (jobs.py).
"""
from __future__ import annotations

import json
import os
import shlex

import anyio

from .. import config, demo, inventory_migration, redact, safe_fs
from ..backup import restore_flow
from ..inventory import admin
from . import inventory_state as state
from .texts import say

MAX_UPLOAD = inventory_migration.MAX_IMPORT_FILE_BYTES    # largest file the page takes
UPLOAD_DIR = "inventory-upload"     # folder in the state folder where the upload waits for the helper (as restore-upload)
UPLOAD_NAME = "import.bin"          # the uploaded file's name inside it: the helper pins it to NI-5's inventory_file_path
CURRENCY = "setting/currency"       # the native service's route for the currency


def upload_path():
    """Where the uploaded body waits for the helper's `inventory_file_upload` op, which reads it, pins it to
    `inventory_file_path()` (root's file, never written or removed here) and checks it. This console removes its own copy."""
    return config.paths().state / UPLOAD_DIR / UPLOAD_NAME


def _clean(value, known):
    """`value` with addresses taken out of every text in it."""
    if isinstance(value, str):
        return redact.text(value, known)
    if isinstance(value, list):
        return [_clean(v, known) for v in value]
    if isinstance(value, dict):
        return {k: _clean(v, known) for k, v in value.items()}
    return value


def _client():
    from ..inventory_backends import configured_client
    from ..spoolman import Spoolman
    return configured_client(config.load(), default=Spoolman)


def routes(page) -> list[tuple]:
    from ..inventory.admin import REFUSED
    from ..setup_page import Refused
    from ..spoolman import SpoolmanError
    from .spools_tab import inventory_refusal

    def run(fn, *a):
        """Run a call to the inventory service; its refusals become the page's. Only a refused change is called one."""
        try:
            return fn(*a)
        except SpoolmanError as e:
            if e.status == 409 and e.change:
                used = e.body.get("used_by") if isinstance(e.body, dict) else None
                used = used if isinstance(used, int) and not isinstance(used, bool) else None
                raise Refused(409, "a record still uses it", code="in_use", used_by=used) from None
            if e.status == 404:
                raise Refused(404, "no such record", code="not_found") from None
            if e.status in REFUSED and e.change:
                raise Refused(400, e.said or say("hub_inventory_change_refused"), code="bad_field") from None
            refused = inventory_refusal(e)      # a database mode refusal keeps its reason and action
            if refused is not None:
                raise refused from None
            if e.timed_out or e.status == 504:
                text = say("hub_inventory_no_answer")
            elif e.status in (None, 502):
                text = say("hub_inventory_unreachable")
            else:
                text = e.said or say("hub_inventory_change_failed" if e.change else "hub_inventory_read_failed")
            raise Refused(502, text) from None

    def entity(request) -> str:
        e = request.path_params["entity"]
        if e not in state.ENTITIES:
            raise Refused(400, "entity must be one of: " + ", ".join(state.ENTITIES), code="bad_entity")
        return e

    async def read_state(request, body):
        data = await anyio.to_thread.run_sync(state.view)
        return _clean(data, redact.known_values())

    async def restore_preview(request, body):
        def read():
            rep = restore_flow.import_preview()
            return state._plain(rep.to_dict()) if rep is not None else None
        try:
            rep = await anyio.to_thread.run_sync(read)
        except Exception:       # noqa: BLE001 - the screen shows no preview, the restore's own check still runs
            rep = None
        return {"report": _clean(rep, redact.known_values())}

    async def klipper(request, body):
        cfg = config.load()

        def read():
            from ..bridge import registry
            printers = [{"printer_id": sid, "name": p.name} for sid, p in registry.load().items()
                        if p.configured and p.family == "klipper"]
            return {"printers": printers, "off_hub": state.printers_off_hub(cfg), "listener": state.listener(cfg)}
        got = await anyio.to_thread.run_sync(read)
        known = redact.known_values()
        # the printer ids and names go through as the registry has them (the screen sends the ids back); only addresses are taken out
        got["off_hub"] = [{**o, "server": _clean(o.get("server"), known)} for o in got["off_hub"]]
        got["listener"] = _clean(got["listener"], known)
        return got

    async def printer_edits(request, body):
        if not isinstance(body.get("on"), bool):
            raise Refused(400, "on must be true or false", field="on")
        await page._helper({"op": "general", "code": body.get("code", ""), "key": "inventory_printer_edits",
                            "value": body["on"]})
        page.audit(request, "spool edits from printer pages " + ("on" if body["on"] else "off"))
        return {"ok": True, "on": body["on"]}

    async def reader_only(request, body):
        if not isinstance(body.get("on"), bool):
            raise Refused(400, "on must be true or false", field="on")
        await page._helper({"op": "general", "code": body.get("code", ""), "key": "inventory_reader_only",
                            "value": body["on"]})
        page.audit(request, "tag readers only look up " + ("on" if body["on"] else "off"))
        return {"ok": True, "on": body["on"]}

    async def probe(request, body):
        """The source's address and certificate: the helper checks the code and the address (NI-5 `inventory_source_probe`), this
        server reads the certificate (the helper has no network)."""
        url = body.get("url")
        if not isinstance(url, str) or not url.strip():
            raise Refused(400, "give the address of the other inventory", field="url")
        r = await page._helper({"op": "inventory_source_probe", "code": body.get("code", ""), "url": url.strip()})

        async def outside():
            """The Hub's kernel IP filter refuses this address (public, CGNAT, link-local): the page says so and the screen
            shows the command to run on the Hub instead (the command has no such filter). The command refuses plain http
            for a public address, so that one is told to use TLS instead of being given a line that fails."""
            if not await anyio.to_thread.run_sync(inventory_migration.plain_http_allowed, url.strip()):
                raise Refused(409, "this page can reach only addresses on this network, and plain http is accepted only for addresses "
                              "on a private network or a VPN overlay: this address needs https (TLS) in front of it. Then run on the Hub: "
                              "sudo spoolwarden inventory import --from-url https://<its address> --yes",
                              code="outside_network_tls", field="url")
            raise Refused(409, "this page can reach only addresses on this network; to import from this address run on "
                          f"the Hub: sudo spoolwarden inventory import --from-url {shlex.quote(url.strip())} --yes",
                          code="outside_network", field="url")

        try:
            if not await anyio.to_thread.run_sync(inventory_migration.console_can_reach, r.get("url") or url.strip()):
                await outside()         # the filter would give a timeout, not an error: the address is classified here
            got = await anyio.to_thread.run_sync(inventory_migration.probe_source, r.get("url") or url.strip())
        except ValueError as e:
            raise Refused(400, str(e), field="url") from None
        except inventory_migration.OutsideNetwork:
            await outside()
        except inventory_migration.MigrationError as e:
            raise Refused(409 if "own inventory" in str(e) else 502, str(e)) from None
        return {"url": got.url, "tls": got.tls, "cert_sha256": got.cert_sha256, "trusted": got.trusted,
                "subject": got.subject, "not_after": got.not_after, "version": got.version}

    async def upload(request, body):
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        dest = upload_path()
        part = dest.with_name(dest.name + ".part")

        def drop():
            for f in (part, dest):
                safe_fs.unlink(f, missing_ok=True)       # only our own two files, never the pinned copy

        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_UPLOAD:
            raise Refused(413, "the file is larger than 256 MiB, which the page takes; copy it to the Hub and use: sudo spoolwarden inventory import --from-file PATH --yes")

        def stage_folder():
            """The staging folder: 0700, the hub user's, and a real folder (a link in its place is refused)."""
            from .. import pairing
            if dest.parent.is_symlink():
                raise Refused(500, "the upload folder is not a plain folder")
            pairing.make_state_dir(dest.parent)
            safe_fs.chmod(dest.parent, 0o700)

        await anyio.to_thread.run_sync(stage_folder)
        await anyio.to_thread.run_sync(drop)        # a file or link left there goes (a link is removed, never followed)
        n = 0
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = await anyio.to_thread.run_sync(lambda: safe_fs.open_path(part, flags, 0o600))     # 0600, new, never through a link
        try:
            with os.fdopen(fd, "wb") as fh:
                async for chunk in request.stream():
                    n += len(chunk)
                    if n > MAX_UPLOAD:
                        raise Refused(413, "the file is larger than 256 MiB, which the page takes; copy it to the Hub and use: sudo spoolwarden inventory import --from-file PATH --yes")
                    await anyio.to_thread.run_sync(fh.write, chunk)
            await anyio.to_thread.run_sync(lambda: safe_fs.rename(part, dest))
            r = await page._helper({"op": "inventory_file_upload", "code": body.get("code", "")})
            await anyio.to_thread.run_sync(drop)     # the helper pinned its own checked copy: this one is of no further use
        except BaseException:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(drop)
            raise
        page.audit(request, "inventory file uploaded for an import")
        return {"ok": True, **{k: r[k] for k in ("size", "sha256") if k in r}}

    async def fields_read(request, body):
        e = entity(request)
        return {"fields": await anyio.to_thread.run_sync(run, lambda: _client().get(f"field/{e}"))}

    async def fields_write(request, body):
        e, key = entity(request), request.path_params["key"]

        def write():
            try:
                return admin.set_field(_client(), e, key, body)     # the Hub API's rules
            except admin.Refused as x:
                raise Refused(x.status, str(x), code=x.code, **({"field": x.field} if x.field else {})) from None
        out = await anyio.to_thread.run_sync(run, write)
        page.audit(request, f"{e} field {key} saved")
        return {"fields": out} if isinstance(out, list) else {"fields": None, "saved": out}

    async def currency_read(request, body):
        def read():
            got = _client().get(CURRENCY) or {}
            value = got.get("value")
            try:
                value = json.loads(value) if isinstance(value, str) else value
            except ValueError:
                pass
            return {"currency": value}       # a Hub that never set it answers the default
        return await anyio.to_thread.run_sync(run, read)

    async def currency_write(request, body):
        code = body.get("currency")
        if not isinstance(code, str) or len(code) != 3 or not code.isalpha():
            raise Refused(400, "give a three-letter currency code", code="bad_currency", field="currency")
        await anyio.to_thread.run_sync(run, lambda: _client().post(CURRENCY, {"value": json.dumps(code.upper())}))
        page.audit(request, "currency changed")
        return {"currency": code.upper()}

    async def vendors_read(request, body):
        def read():
            c = _client()
            vendors, filaments = c.get("vendor") or [], c.get("filament") or []
            return {"vendors": [{"id": v["id"], "name": v.get("name", ""), "comment": v.get("comment") or "",
                                 "filaments": sum(1 for f in filaments if (f.get("vendor") or {}).get("id") == v["id"])}
                                for v in vendors],
                    "filaments": [{"id": f["id"], "name": f.get("name", ""), "vendor": (f.get("vendor") or {}).get("name", "")}
                                  for f in filaments]}
        return await anyio.to_thread.run_sync(run, read)

    async def vendor_edit(request, body):
        vid = request.path_params["id"]
        allowed = ("name", "comment", "empty_spool_weight", "external_id", "extra")
        send = {k: body[k] for k in allowed if k in body}
        if "name" in send and (not isinstance(send["name"], str) or not send["name"].strip()):
            raise Refused(400, "name is required", code="bad_field", field="name")
        out = await anyio.to_thread.run_sync(run, lambda: _client().patch(f"vendor/{vid}", send))
        page.audit(request, f"vendor {vid} changed")
        return out

    def deleter(kind: str):
        async def handler(request, body):
            rid = request.path_params["id"]
            await anyio.to_thread.run_sync(run, lambda: _client().delete(f"{kind}/{rid}"))
            page.audit(request, f"{kind} {rid} deleted")
            return {"ok": True}
        return handler

    async def not_sent_seen(request, body):
        def mark() -> int:
            from ..inventory import outbox
            count = outbox.not_sent_count()     # a database that does not answer raises: the guard's 503, never 0
            if count:
                outbox.mark_seen()
            return count
        count = await anyio.to_thread.run_sync(mark)
        page.overview_cache.clear()     # the Checks row goes at once
        if count:
            page.audit(request, f"{count} inventory changes not sent after a restore marked as seen")
        return {"marked": count}

    async def klipper_jobs_go_on(request, body):
        from ..bridge.klipper import usage as klipper_usage
        count = await anyio.to_thread.run_sync(klipper_usage.go_on)
        page.overview_cache.clear()     # the Checks row is made anew
        if count:
            page.audit(request, f"Klipper jobs of {count} printers: recording goes on past a gap in Moonraker's history")
        return {"printers": count}

    async def klipper_jobs_seen(request, body):
        from ..bridge.klipper import usage as klipper_usage
        count = await anyio.to_thread.run_sync(klipper_usage.seen)
        page.overview_cache.clear()     # the Checks rows are made anew
        if count:
            page.audit(request, f"{count} Klipper jobs not in the usage history marked as seen")
        return {"jobs": count}

    return [("/inventory/state", page.guard(read_state), "GET"),
            ("/inventory/restore-preview", page.guard(restore_preview), "GET"),
            ("/inventory/klipper", page.guard(klipper), "GET"),
            ("/inventory/printer-edits", page.guard(printer_edits, write="helper"), "POST"),
            ("/inventory/reader-only", page.guard(reader_only, write="helper"), "POST"),
            ("/inventory/probe", page.guard(probe, write="helper"), "POST"),
            ("/inventory/upload", page.guard(upload, write=True, raw=True), "POST"),
            ("/inventory/fields/{entity}", page.guard(fields_read), "GET"),
            ("/inventory/fields/{entity}/{key}", page.guard(fields_write, write=True), "POST"),
            ("/inventory/currency", page.guard(currency_read), "GET"),
            ("/inventory/currency", page.guard(currency_write, write=True), "POST"),
            ("/inventory/vendors", page.guard(vendors_read), "GET"),
            ("/inventory/vendors/{id:int}", page.guard(vendor_edit, write=True), "POST"),
            ("/inventory/filaments/{id:int}/delete", page.guard(deleter("filament"), write=True), "POST"),
            ("/inventory/vendors/{id:int}/delete", page.guard(deleter("vendor"), write=True), "POST"),
            ("/inventory/not-sent/seen", page.guard(not_sent_seen, write=True), "POST"),
            ("/inventory/klipper-jobs/go-on", page.guard(klipper_jobs_go_on, write=True), "POST"),
            ("/inventory/klipper-jobs/seen", page.guard(klipper_jobs_seen, write=True), "POST")]
