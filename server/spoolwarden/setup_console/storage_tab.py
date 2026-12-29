"""The Storage locations group of the Settings tab: one list, saved whole.

    GET  settings/storage                the saved list as GET api/storage gives it (locations with how full, the order a
                                         new spool goes by material, notices), no code; `rename_unfinished` (save|review)
                                         while a rename that stopped half-way is recorded
    POST settings/storage/preview {locations}   the same for a list not saved yet, plus `errors` (a list of
                                         {row, id, name, field, error, fix}; empty = it could be saved) and `renames`:
                                         the panel "Where a new spool goes" is built from it. Writes nothing, no code
    POST settings/storage {code, locations[, job_id, dry_run]}   save the whole list (ids kept for existing rows, none for new
                                         ones). Answers {ok, saved: true, text, updated, locations, ...} or, when more
                                         than 20 spools are renamed, {ok, saved: false, job: {id, steps}}. `job_id` (32 hex
                                         digits) is the id the caller gives that job. A refusal is 400
                                         with `error` (the first line) and `errors` per row and field; 409 while a rename
                                         job runs. `dry_run: true` answers as the preview, with the code checked
    GET  settings/storage/job            the rename job: {id, state: none|running|done|failed, step: {index, count, text},
                                         progress, text, error}; no id: not of a job of this Hub process
"""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

import anyio

from .. import config, demo, storage, storage_api
from ..spoolman import Spoolman, SpoolmanError


def routes(page) -> list[tuple]:
    from ..setup_page import Refused
    from .spools_tab import inventory_refusal

    def sm() -> Spoolman:
        return configured_client(config.load(), default=Spoolman)

    def run(fn, *a):
        try:
            return fn(*a)
        except storage_api.StorageRefused as e:
            refused = inventory_refusal(e)      # a save that finishes a rename says why the inventory refused it
            if refused is not None:
                raise refused from None
            extra = {"inventory_reason": e.inventory_reason} if e.inventory_reason is not None else {}
            raise Refused(e.status, e.shown, errors=e.errors, **extra) from None
        except storage.StorageError as e:
            raise Refused(500, str(e).replace("\n", " ")) from None
        except SpoolmanError as e:
            refused = inventory_refusal(e)
            if refused is not None:
                raise refused from None
            raise Refused(502, storage_api.say("storage_error_spoolman_unreachable") if e.status is None
                          else e.said or str(e)) from None

    def read() -> dict:
        return {**storage_api.display_view(sm()), **storage_api.unfinished_rename()}

    async def get(request, body):
        return await anyio.to_thread.run_sync(run, read)

    async def preview(request, body):
        return await anyio.to_thread.run_sync(run, lambda b: storage_api.preview(sm(), b), body)

    async def write(request, body):
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        if body.get("dry_run") is True:
            return await anyio.to_thread.run_sync(run, lambda b: storage_api.preview(sm(), b), body)
        r = await anyio.to_thread.run_sync(run, lambda b: storage_api.save(sm(), b), body)
        page.overview_cache.clear()                    # a good save drops the Checks row of a failed one at once
        page.audit(request, "storage locations saved" if r["saved"] else "storage locations saving (rename job)")
        return r

    async def job(request, body):
        return storage_api.job_state()

    return [("/settings/storage", page.guard(get), "GET"),
            ("/settings/storage/preview", page.guard(preview, write=False), "POST"),
            ("/settings/storage/job", page.guard(job), "GET"),
            ("/settings/storage", page.guard(write, write=True), "POST")]
