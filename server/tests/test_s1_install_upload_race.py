"""Two restore uploads from the page at once: the second is refused while the first streams, so it can neither remove
nor replace the first one's file in the one upload folder (RTA-X0128)."""
from __future__ import annotations

import anyio
import httpx

from test_console_backup import Mgr, app  # noqa: F401  (the console app on a native Hub with a backups folder)
from test_setup_page import BASE, CODE, H, HOME, env  # noqa: F401

from spoolwarden import backup

UPLOAD = "/setup/api/restore/upload"    # the console's restore upload route


def test_x0128_a_second_upload_while_the_first_streams_is_refused_and_the_first_finishes(app):  # noqa: F811
    data = backup.create().read_bytes()
    headers = {**H, "Content-Type": "application/zip", "X-Setup-Code": CODE}

    async def both():
        started, release = anyio.Event(), anyio.Event()
        got = {}

        async def slow():
            yield data[:1024]
            started.set()
            await release.wait()
            yield data[1024:]

        transport = httpx.ASGITransport(app=app, client=HOME)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, timeout=60) as c:
            async def first():
                got["first"] = await c.post(UPLOAD, content=slow(), headers=headers)

            async with anyio.create_task_group() as tg:
                tg.start_soon(first)
                await started.wait()
                got["second"] = await c.post(UPLOAD, content=data, headers=headers)
                release.set()
        return got

    got = anyio.run(both)
    assert got["second"].status_code == 409 and "being uploaded" in got["second"].text
    assert got["first"].status_code == 200, got["first"].text
    assert got["first"].json()["sha256"]


def test_x0128_an_upload_that_stops_sending_gives_way_to_a_new_one(app, monkeypatch):  # noqa: F811
    """A laptop that went to sleep mid-upload holds the one upload slot only until it has sent nothing for a while."""
    from spoolwarden.setup_console import backup_tab
    monkeypatch.setattr(backup_tab, "UPLOAD_IDLE_SECONDS", 0.5, raising=False)
    data = backup.create().read_bytes()
    headers = {**H, "Content-Type": "application/zip", "X-Setup-Code": CODE}

    async def both():
        started, release = anyio.Event(), anyio.Event()
        got = {}

        async def stalled():
            yield data[:1024]
            started.set()
            await release.wait()            # sends nothing more until the test ends
            yield data[1024:]

        transport = httpx.ASGITransport(app=app, client=HOME)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, timeout=60) as c:
            async def first():
                got["first"] = await c.post(UPLOAD, content=stalled(), headers=headers)

            async with anyio.create_task_group() as tg:
                tg.start_soon(first)
                await started.wait()
                with anyio.fail_after(10):
                    while "first" not in got:   # the stalled upload is given up once it has been quiet long enough
                        await anyio.sleep(0.1)
                got["second"] = await c.post(UPLOAD, content=data, headers=headers)
                release.set()
        return got

    got = anyio.run(both)
    assert got["first"].status_code == 408 and "stopped" in got["first"].text
    assert got["second"].status_code == 200, got["second"].text
