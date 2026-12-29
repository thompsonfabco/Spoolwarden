"""The corrections waiting to be shared (Share corrections), on the Hub page's Label Reader group: a thin pass-through
to the reader's queue (reader_corrections.py). Reads need no code; Remove and Send now take it.

    GET  label-reader/corrections               {opt_in, endpoint_configured, count, bytes, bundle_mb, capabilities, entries,
                                                review, send_max, not_queued: [{record, at, name, reason}]}
    GET  label-reader/corrections/package[?review=<code>]   the exact zip Send now would send (attachment, size-capped);
                                                with the list's `review` code a 409 `changed` when the list is another one
    GET  label-reader/corrections/{id}/photos/{n}?digest=<sha256>   the photo as it waits at the reader (image/jpeg); 409
                                                `changed` when it is not the one the list named in `photo_digests`
    POST label-reader/corrections/{id}/remove {code}   take one out of the list; nothing is sent
    POST label-reader/corrections/remove-all {code}    take all out; {removed}
    POST label-reader/corrections/{id}/retry {code}    {id} is the record's id (an entry of `not_queued`): queue its
                                                correction again now; answers the record's new share state
    POST label-reader/corrections/send {code, ids, review}   start the job `corrections_send` (the job strip follows it;
                                                the reader does the upload) for exactly the corrections `ids` whose code
                                                is `review`; 409 when they changed, are more than `send_max`, or
                                                Share corrections is off

A refusal is `{error: <the Hub's text>, code: <code>}` (reader_corrections.CorrectionsError)."""
from __future__ import annotations

import anyio
from starlette.responses import Response

from .. import config, reader_corrections


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    def call(fn, *a):
        try:
            return fn(config.load(), *a)
        except reader_corrections.CorrectionsError as e:
            raise Refused(e.status, str(e), code=e.code, **e.extra) from None

    async def listing(request, body):
        return await anyio.to_thread.run_sync(lambda: call(reader_corrections.waiting))

    async def package(request, body):
        review = request.query_params.get("review")
        data, name = await anyio.to_thread.run_sync(lambda: call(reader_corrections.package, review))
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    async def photo(request, body):
        cid, number, digest = request.path_params["cid"], request.path_params["n"], request.query_params.get("digest")
        data = await anyio.to_thread.run_sync(lambda: call(reader_corrections.photo, cid, number, digest))
        return Response(data, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def remove(request, body):
        eid = request.path_params["cid"]
        out = await anyio.to_thread.run_sync(lambda: call(reader_corrections.remove, eid))
        page.audit(request, "a correction waiting was removed")
        return out

    async def retry(request, body):
        rid = request.path_params["cid"]
        out = await anyio.to_thread.run_sync(lambda: call(lambda cfg: reader_corrections.retry(rid)))
        page.audit(request, "a correction that was not queued was tried again")
        return out

    async def remove_all(request, body):
        out = await anyio.to_thread.run_sync(lambda: call(reader_corrections.remove_all))
        page.audit(request, f"{out['removed']} corrections waiting were removed")
        return out

    async def send(request, body):
        ids, review = body.get("ids"), body.get("review")
        if isinstance(ids, list) and len(ids) > reader_corrections.SEND_MAX:
            raise Refused(409, reader_corrections.TOO_MANY, code="too_many")
        chosen = await anyio.to_thread.run_sync(lambda: call(reader_corrections.reviewed, ids, review))
        await page._helper({"op": "job", "code": body.get("code", ""), "name": "corrections_send", "ids": ids,
                            "review": review})
        page.audit(request, "job corrections_send started")
        return {"ok": True, "name": "corrections_send", "count": len(chosen)}

    return [("/label-reader/corrections", page.guard(listing), "GET"),
            ("/label-reader/corrections/package", page.guard(package), "GET"),
            ("/label-reader/corrections/{cid}/photos/{n:int}", page.guard(photo), "GET"),
            ("/label-reader/corrections/remove-all", page.guard(remove_all, write=True), "POST"),
            ("/label-reader/corrections/send", page.guard(send, write="helper"), "POST"),
            ("/label-reader/corrections/{cid}/remove", page.guard(remove, write=True), "POST"),
            ("/label-reader/corrections/{cid}/retry", page.guard(retry, write=True), "POST")]
