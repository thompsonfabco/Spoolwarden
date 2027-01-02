"""Exercise the HTTP ownership boundary independently of the installed worker implementation."""
import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import inventory_api_clients, work_admission
from spoolwarden import native_inventory_service as service
from spoolwarden.enterprise.store.errors import UNCONFIRMED_CODE, UNCONFIRMED_TEXT


@pytest.mark.parametrize("peer", ["ready", "disconnected", "stalled"])
def test_blocked_writes_have_one_response_owner(monkeypatch, tmp_path, peer, inventory_api):
    async def run():
        app = service.create_app(tmp_path / "inventory.db", on_store_moved=lambda: True)
        entered = asyncio.Event()
        release = asyncio.Event()
        workers = []
        stops = []
        dispatch = service._dispatch_in_pool
        pooled = service.run_in_threadpool

        async def ending_now(ending, *args):
            stops.append(ending)
            return await dispatch(ending, *args)

        async def delayed(function, *args):
            if function.__name__ != "dispatch_admitted":
                return await pooled(function, *args)
            workers.append(asyncio.current_task())
            if len(workers) == 2:
                entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()  # cancellation cannot dislodge this worker
            if asyncio.current_task() is workers[1]:
                # This request was still queued. Even a late start must stop at admission.
                return await pooled(function, *args)
            return {"id": 17}  # late success has no route to the client

        monkeypatch.setattr(service, "_dispatch_in_pool", ending_now)
        monkeypatch.setattr(service, "run_in_threadpool", delayed)

        async def request(messages, started):
            async def receive():
                return {"type": "http.request", "body": b'{"name":"test"}'}

            async def send(message):
                messages.append(message)
                if message["type"] == "http.response.start":
                    started.set()
                    if peer == "disconnected":
                        raise OSError("closed peer")
                    if peer == "stalled":
                        await asyncio.Event().wait()

            await app({"type": "http", "method": "POST", "path": inventory_api + "vendor", "query_string": b"",
                       "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")]}, receive, send)

        replies = [([], asyncio.Event()) for _ in range(2)]
        tasks = [asyncio.create_task(request(*pair)) for pair in replies]
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                for stop in stops:
                    stop.set()  # both bodies are complete before shutdown
                for task in tasks:
                    task.cancel()
                for _, started in replies:
                    await started.wait()
                if peer == "stalled":
                    for task in tasks:
                        task.cancel()
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
                assert all(not worker.done() for worker in workers)
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            results = await asyncio.gather(*workers, return_exceptions=True)
            await asyncio.gather(*tasks, return_exceptions=True)
        assert results == [{"id": 17}, None]
        for (messages, _), outcome in zip(replies, outcomes, strict=True):
            assert messages[0]["status"] == 500
            assert (b"cache-control", b"no-store") in messages[0]["headers"]
            if peer == "ready":
                assert outcome is None
                assert [message["type"] for message in messages] == ["http.response.start", "http.response.body"]
                assert not messages[1].get("more_body", False)
                assert json.loads(messages[1]["body"]) == {
                    "code": UNCONFIRMED_CODE, "error": UNCONFIRMED_CODE, "message": UNCONFIRMED_TEXT}
            else:
                assert len(messages) == 1
                assert isinstance(outcome, asyncio.CancelledError if peer == "stalled" else OSError)

    asyncio.run(run())


@pytest.mark.parametrize("refused", [False, True])
def test_completed_work_wins_grace_race(monkeypatch, refused):
    async def run():
        ending = asyncio.Event()
        ending.set()
        caller = asyncio.current_task()

        async def completed(function, closed):
            caller.cancel()  # the result is ready before the caller resumes
            if refused:
                raise service.InventoryError("busy", 503)
            return 17

        monkeypatch.setattr(service, "run_in_threadpool", completed)
        if refused:
            with pytest.raises(service.InventoryError, match="busy"):
                await service._dispatch_in_pool(ending, True, None)
        else:
            assert await service._dispatch_in_pool(ending, True, None) == 17

    asyncio.run(run())


def test_hard_end_keeps_the_worker_operation_after_the_server_returns(monkeypatch):
    product = Path(service.__file__).parent

    def frame(path, name, caller=None, scope=None):
        code = SimpleNamespace(co_filename=str(path), co_name=name)
        return SimpleNamespace(f_code=code, f_lineno=17, f_back=caller, f_globals=scope,
                               f_locals={"body": "private payload"})

    # No event-loop thread or exception traceback. Only the blocked worker
    # still has a service frame. A second worker has no such caller.
    outer = frame(service.__file__, "dispatch_admitted", scope=vars(service))
    dispatch = frame(service.__file__, "dispatch", outer, vars(service))
    write = frame(product / "inventory_database.py", "create_vendor", dispatch)
    wait = frame(product / "enterprise/store/pool.py", "limited", write)
    other = frame(product / "inventory_database.py", "create_vendor")
    monkeypatch.setattr(service, "sys", SimpleNamespace(_current_frames=lambda: {101: wait, 102: other}))
    worker = SimpleNamespace(ident=101, name="worker")
    monkeypatch.setattr(service, "threading", SimpleNamespace(enumerate=lambda: [worker]))
    assert service._still_running() == (
        "worker in pool.py:17 limited called by native_inventory_service.py:17 dispatch; "
        "102 in inventory_database.py:17 create_vendor"
    )


@pytest.mark.parametrize("interrupt", [False, True], ids=["completed", "cancelled"])
def test_listed_write_after_admission(tmp_path, monkeypatch, interrupt, inventory_api):
    database = tmp_path / "inventory.db"
    meta = tmp_path / "meta.db"
    service.init_empty(database, meta)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"bind": "0.0.0.0", "clients": ["192.168.50.18"], "armed": True}))
    writer = inventory_api_clients.Client("192.168.50.21", "Tool", inventory_api_clients.READ_WRITE)
    listed = inventory_api_clients.ClientList("0.0.0.0", (writer,))
    app = service.create_app(database, legacy_policy=policy, meta=meta, api_clients=lambda: listed,
                             on_store_moved=lambda: True)
    peer = {"path": inventory_api + "vendor", "client": ("192.168.50.21", 4000), "query_string": b"",
            "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")]}
    lock = work_admission.inventory_lock(database)

    async def run():
        loop = asyncio.get_running_loop()
        saved, returned = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        stops, writes, results = [], [], []
        save = service.NativeInventory._save
        dispatch = service._dispatch_in_pool

        def hold(self, *args, **kwargs):
            row = save(self, *args, **kwargs)
            writes.append(row["id"])
            loop.call_soon_threadsafe(saved.set)  # inside create_vendor's transaction
            if not release.wait(15):
                raise TimeoutError("write was not released")
            return row

        async def observe(ending, write, function, *args):
            assert write and function.__name__ == "client_dispatch_admitted"
            stops.append(ending)

            def worker(*arguments):
                try:
                    result = function(*arguments)  # includes real admission, commit and lease release
                    results.append(result)
                    return result
                finally:
                    loop.call_soon_threadsafe(returned.set)

            return await dispatch(ending, write, worker, *args)

        monkeypatch.setattr(service.NativeInventory, "_save", hold)
        monkeypatch.setattr(service, "_dispatch_in_pool", observe)
        replies, notices = [], []
        connected = asyncio.Event()
        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "websocket.connect"})

        async def listen(message):
            notices.append(message)
            if message["type"] == "websocket.accept":
                connected.set()

        async def receive():
            return {"type": "http.request", "body": b'{"name":"Late"}', "more_body": False}

        async def send(message):
            replies.append(message)

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            socket = tasks.create_task(app(dict(peer, type="websocket", scheme="ws"), incoming.get, listen))
            await connected.wait()
            request = tasks.create_task(app(dict(peer, type="http", method="POST"), receive, send))
            try:
                await saved.wait()
                assert not replies and len(stops) == 1
                if interrupt:
                    stops[0].set()
                    request.cancel()
                    await request
                    assert len(replies) == 2 and not returned.is_set() and not results
                    with pytest.raises(work_admission.WorkBusy), work_admission.lease(lock, exclusive=True):
                        pytest.fail("writer lost admission before returning")
            finally:
                release.set()
            await returned.wait()
            await request
            assert not socket.done()
            incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})

        # Reconcile from a fresh connection, never by replaying the POST.
        with work_admission.lease(lock, exclusive=True), closing(sqlite3.connect(database)) as db:
            rows = db.execute("SELECT id, payload FROM vendor").fetchall()
        assert len(rows) == 1 and json.loads(rows[0][1])["name"] == "Late"
        assert writes == [rows[0][0]]
        (answer, events), = results
        assert answer["id"] == writes[0] and events == [("vendor", "added", answer)]
        start, body = replies
        assert start["type"] == "http.response.start"
        assert body["type"] == "http.response.body" and not body.get("more_body", False)
        assert notices[0]["type"] == "websocket.accept"
        if interrupt:
            assert start["status"] == 500 and (b"cache-control", b"no-store") in start["headers"]
            assert json.loads(body["body"]) == {
                "code": UNCONFIRMED_CODE, "error": UNCONFIRMED_CODE, "message": UNCONFIRMED_TEXT}
            assert len(notices) == 1  # the late worker has no HTTP owner left to publish its event
        else:
            assert start["status"] == 200 and json.loads(body["body"]) == answer
            assert len(notices) == 2 and notices[1]["type"] == "websocket.send"
            event = json.loads(notices[1]["text"])
            assert (event["resource"], event["type"], event["payload"]) == events[0]

    asyncio.run(run())
