"""Companion submit CLI, offline queue, and reconciliation tests (AT-016, AT-074, AT-085)."""
from __future__ import annotations

import hashlib
import io
import json
import ssl
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from sw_sync import __main__ as cli, client, store, submit_client, submit_queue, submit_store
from tls_helper import make_cert


class _MockHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the companion submit TLS mock Hub."""

    def log_message(self, *args):
        return None

    def handle_one_request(self):
        try:
            self.raw_requestline = self.rfile.readline(65537)
        except (OSError, ssl.SSLError):
            self.raw_requestline = b""
        self.server.received.append(self.raw_requestline)
        if not self.raw_requestline:
            self.close_connection = True
            return
        if not self.parse_request():
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        auth = self.headers.get("Authorization") or ""
        self.server.requests.append({
            "method": self.command,
            "path": self.path,
            "auth": auth,
            "headers": dict(self.headers),
            "body": body,
        })
        if auth != f"Bearer {self.server.expected_token}":
            self._send_json(401, {"error": "unauthorized"})
            return
        status, payload = self.server.dispatch(self.command, self.path, self.headers, body)
        if status == -1:
            self.close_connection = True
            return
        self._send_json(status, payload)

    def _send_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()


class MockSubmitHub(ThreadingHTTPServer):
    """TLS-enabled mock Hub for companion submit integration tests."""

    def __init__(self, tmp_path: Path, *, expected_token: str = "fka_submit_secret_123"):
        self.cert_pem, self.key_pem, self.fp = make_cert(tmp_path / "certs", name="submit-hub")
        self.expected_token = expected_token
        self.received: list[bytes] = []
        self.requests: list[dict] = []
        self.uploads: dict[str, dict] = {}
        self.jobs_by_key: dict[str, dict] = {}
        self.current_epoch: str = str(uuid.uuid4())
        self.context_issued_at: str = submit_store.utc_now_iso()
        self.drop_next_job_response: bool = False
        self.printer_start_calls: int = 0
        self.ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_context.load_cert_chain(str(self.cert_pem), str(self.key_pem))
        super().__init__(("127.0.0.1", 0), _MockHandler)
        self.port = self.server_address[1]
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    def finish_request(self, request, client_address):
        try:
            tls = self.ssl_context.wrap_socket(request, server_side=True)
        except (OSError, ssl.SSLError):
            self.received.append(b"")
            request.close()
            return
        self.RequestHandlerClass(tls, client_address, self)

    def start(self) -> "MockSubmitHub":
        self._thread.start()
        return self

    def __enter__(self) -> "MockSubmitHub":
        return self.start()

    def __exit__(self, *args) -> None:
        self.shutdown()
        self.server_close()

    def dispatch(self, method: str, path: str, headers, body: bytes) -> tuple[int, dict]:
        if method == "POST" and path == "/api/production/v1/uploads":
            req = json.loads(body)
            uid = str(uuid.uuid4())
            self.uploads[uid] = {"size": req["size"], "sha256": req["sha256"], "buf": bytearray(), "finalized": False}
            return 201, {"upload_id": uid, "offset": 0}

        if method == "PUT" and path.startswith("/api/production/v1/uploads/") and path.endswith("/chunks"):
            uid = path.split("/")[5]
            entry = self.uploads[uid]
            offset = int(headers.get("Upload-Offset", "0"))
            if offset != len(entry["buf"]):
                return 409, {"error": "offset_mismatch"}
            entry["buf"].extend(body)
            return 200, {"offset": len(entry["buf"])}

        if method == "POST" and path.startswith("/api/production/v1/uploads/") and path.endswith("/finalize"):
            uid = path.split("/")[5]
            entry = self.uploads[uid]
            digest = hashlib.sha256(entry["buf"]).hexdigest()
            if digest != entry["sha256"] or len(entry["buf"]) != entry["size"]:
                return 422, {"error": "digest_mismatch"}
            entry["finalized"] = True
            entry["artifact_id"] = str(uuid.uuid4())
            return 200, {"artifact_id": entry["artifact_id"], "sha256": digest}

        if method == "POST" and path == "/api/production/v1/admission-contexts":
            ctx_id = str(uuid.uuid4())
            key = str(uuid.uuid4())
            return 201, {
                "outcome": "created",
                "admission_context_id": ctx_id,
                "admission_epoch": self.current_epoch,
                "idempotency_key": key,
                "context_issued_at": self.context_issued_at,
            }

        if method == "POST" and path == "/api/production/v1/jobs":
            req = json.loads(body)
            if self.drop_next_job_response:
                self.drop_next_job_response = False
                # Record job creation on server, then drop connection before replying
                key = req["idempotency_key"]
                if key not in self.jobs_by_key:
                    self.jobs_by_key[key] = {"job_id": str(uuid.uuid4()), "epoch": req["admission_epoch"]}
                return -1, {}
            if req["admission_epoch"] != self.current_epoch:
                return 409, {
                    "error": "submission_reconciliation_required",
                    "reconciliation_id": str(uuid.uuid4()),
                }
            key = req["idempotency_key"]
            if key in self.jobs_by_key:
                return 200, {"outcome": "existing", "job_id": self.jobs_by_key[key]["job_id"]}
            job_id = str(uuid.uuid4())
            self.jobs_by_key[key] = {"job_id": job_id, "epoch": req["admission_epoch"]}
            return 201, {"outcome": "created", "job_id": job_id}

        if method == "GET" and path.startswith("/api/production/v1/submission-reconciliation"):
            return 200, {"outcome": "ok", "items": list(self.jobs_by_key.values())}

        return 404, {"error": "not_found"}


def _client_for(hub: MockSubmitHub, *, token: str | None = None) -> submit_client.SubmitClient:
    cfg = {
        "host": "localhost",
        "port": hub.port,
        "ips": ["127.0.0.1"],
        "tls_mode": "strict_ca_pinned",
        "ca_cert": str(hub.cert_pem),
        "fp": hub.fp,
    }
    return submit_client.SubmitClient(cfg, token or hub.expected_token, timeout=5)


def test_at016_offline_enqueue_reconnect_and_idempotent_retry(tmp_path: Path) -> None:
    """AT-016: Offline export, reconnect, retry twice after dropped response -> 1 receipt, zero printer starts."""
    artifact = tmp_path / "part.gcode"
    artifact.write_bytes(b"; G-code body\nG28\n" * 64)
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        # Pre-issue context while online, then go offline and enqueue
        fin = sc.upload_file(artifact, project="proj-alpha")
        ctx = sc.create_admission_context(fin["artifact_id"], project_id="proj-alpha", pool_id="pool-a")
        ctx["artifact_id"] = fin["artifact_id"]
        rec = submit_queue.enqueue(dirs, None, artifact, project_id="proj-alpha", pool_id="pool-a", context=ctx)
        assert rec.status == "pending"

        # First attempt: server creates job, drops response before client receives it
        hub.drop_next_job_response = True
        after_drop = submit_queue.process_item(dirs, sc, rec.queue_id)
        assert after_drop.status == "pending"
        assert after_drop.idempotency_key == rec.idempotency_key
        assert after_drop.admission_context_id == rec.admission_context_id
        assert after_drop.admission_epoch == rec.admission_epoch

        # Second attempt (retry): Hub returns existing receipt, zero duplicate jobs, zero printer starts
        after_retry1 = submit_queue.process_item(dirs, sc, rec.queue_id)
        assert after_retry1.status == "submitted"
        assert after_retry1.job_id is not None
        after_retry2 = submit_queue.process_item(dirs, sc, rec.queue_id)
        assert after_retry2.job_id == after_retry1.job_id
        assert len(hub.jobs_by_key) == 1
        assert hub.printer_start_calls == 0
        assert not any("/start" in r["path"] or "/commands" in r["path"] for r in hub.requests)


def test_at074_disjoint_store_from_preset_sync(tmp_path: Path) -> None:
    """AT-074: Submit store/credentials/queue are completely disjoint from preset sync token.bin/state.json."""
    app_dirs = store.AppDirs(tmp_path / "sw_sync-data")
    app_dirs.ensure()
    preset_token = "preset_device_token_abc"
    store.save_token(app_dirs, preset_token)
    store.save_config(app_dirs, {"host": "preset.local", "port": 8710, "fp": "a" * 64})
    app_dirs.state.write_text(json.dumps({"build": "b123", "pending_conflict": True}), encoding="utf-8")

    sdirs = submit_store.SubmitDirs.from_base(app_dirs)
    submit_token = "fka_submit_token_xyz"
    submit_store.save_submit_token(sdirs, submit_token)
    submit_store.save_submit_config(sdirs, {"host": "submit.local", "port": 8443, "tls_mode": "strict_ca"})

    # Verify complete isolation in both directions
    assert store.load_token(app_dirs) == preset_token
    assert submit_store.load_submit_token(sdirs) == submit_token
    assert store.load_config(app_dirs)["host"] == "preset.local"
    assert submit_store.load_submit_config(sdirs)["host"] == "submit.local"
    assert json.loads(app_dirs.state.read_text(encoding="utf-8"))["pending_conflict"] is True

    # Submit retry during pending preset conflict does not touch preset state or token
    artifact = tmp_path / "bracket.3mf"
    artifact.write_bytes(b"PK\x03\x04dummy3mf")
    with MockSubmitHub(tmp_path, expected_token=submit_token) as hub:
        sc = _client_for(hub, token=submit_token)
        rec = submit_queue.enqueue(sdirs, sc, artifact, project_id="p1")
        done = submit_queue.process_item(sdirs, sc, rec.queue_id)
        assert done.status == "submitted"
    assert store.load_token(app_dirs) == preset_token
    assert json.loads(app_dirs.state.read_text(encoding="utf-8"))["pending_conflict"] is True


def test_at085_epoch_change_and_30d_expiry_hold_without_automint(tmp_path: Path) -> None:
    """AT-085: Epoch change (409) or >30d age marks reconciliation_required; never auto-mints; explicit new-order separate."""
    artifact = tmp_path / "gear.gcode"
    artifact.write_bytes(b"G1 X10 Y10\n")
    sdirs = submit_store.SubmitDirs.from_base(tmp_path / "data1")
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        rec = submit_queue.enqueue(sdirs, sc, artifact, project_id="p1")
        orig_key = rec.idempotency_key
        orig_ctx = rec.admission_context_id
        orig_epoch = rec.admission_epoch

        # Hub rotates epoch (e.g. restore/clone) and client re-authenticates with new token
        hub.current_epoch = str(uuid.uuid4())
        hub.expected_token = "fka_reauthed_token_456"
        sc_reauth = _client_for(hub, token=hub.expected_token)

        held = submit_queue.process_item(sdirs, sc_reauth, rec.queue_id)
        assert held.status == "reconciliation_required"
        assert held.idempotency_key == orig_key
        assert held.admission_context_id == orig_ctx
        assert held.admission_epoch == orig_epoch

        # Retrying again refuses to auto-mint a new context/key
        held_again = submit_queue.retry_all(sdirs, sc_reauth)
        assert held_again == []
        assert submit_store.get_record(sdirs, rec.queue_id).status == "reconciliation_required"

        # Reconcile query works without mutating identity
        rec_rows = submit_queue.reconcile(sdirs, sc_reauth, rec.queue_id)
        assert len(rec_rows) == 1
        assert rec_rows[0]["idempotency_key"] == orig_key

        # Explicit new-order requires confirmation and creates a separate record
        with pytest.raises(submit_queue.ConfirmationRequired):
            submit_queue.new_order(sdirs, sc_reauth, rec.queue_id, confirm=False)
        new_rec = submit_queue.new_order(sdirs, sc_reauth, rec.queue_id, confirm=True)
        assert new_rec.queue_id != rec.queue_id
        assert new_rec.idempotency_key != orig_key
        assert submit_store.get_record(sdirs, rec.queue_id).status == "superseded"

    # Also verify 30-day expiry from context_issued_at
    sdirs2 = submit_store.SubmitDirs.from_base(tmp_path / "data2")
    with MockSubmitHub(tmp_path) as hub2:
        sc2 = _client_for(hub2)
        t0 = 1_700_000_000.0
        rec2 = submit_queue.enqueue(sdirs2, sc2, artifact, project_id="p1", now=t0)
        expired = submit_queue.process_item(sdirs2, sc2, rec2.queue_id, now=t0 + (31 * 86400))
        assert expired.status == "reconciliation_required"
        assert expired.last_error == "context_expired_30d"
        assert expired.idempotency_key == rec2.idempotency_key


def test_immutable_identity_quota_watcher_and_cli_enroll(tmp_path: Path, monkeypatch) -> None:
    """Verify immutable identity guard, quota enforcement, folder watcher settle, and stdin CLI enroll."""
    sdirs = submit_store.SubmitDirs.from_base(tmp_path / "data3")
    f1 = tmp_path / "a.gcode"
    f2 = tmp_path / "b.gcode"
    f1.write_bytes(b"G28\n")
    f2.write_bytes(b"G29\n")

    rec = submit_store.stage_submission(
        sdirs,
        f1,
        artifact_sha256=submit_store.sha256_file(f1)[0],
        size_bytes=f1.stat().st_size,
        idempotency_key=str(uuid.uuid4()),
        admission_context_id=str(uuid.uuid4()),
        admission_epoch=str(uuid.uuid4()),
        context_issued_at=submit_store.utc_now_iso(),
        max_items=1,
    )
    with pytest.raises(submit_store.ImmutableRecordError):
        submit_store.update_record(sdirs, rec.queue_id, lambda r: setattr(r, "idempotency_key", str(uuid.uuid4())))
    with pytest.raises(submit_store.QuotaExceeded):
        submit_store.stage_submission(
            sdirs,
            f2,
            artifact_sha256=submit_store.sha256_file(f2)[0],
            size_bytes=f2.stat().st_size,
            idempotency_key=str(uuid.uuid4()),
            admission_context_id=str(uuid.uuid4()),
            admission_epoch=str(uuid.uuid4()),
            context_issued_at=submit_store.utc_now_iso(),
            max_items=1,
        )

    # Folder watcher skips .tmp and waits for settle
    watch_dir = tmp_path / "exports"
    watch_dir.mkdir()
    (watch_dir / "wip.gcode.tmp").write_bytes(b"partial")
    (watch_dir / "ready.gcode").write_bytes(b"G1 X1\n")
    sdirs_w = submit_store.SubmitDirs.from_base(tmp_path / "data_watch")
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        watch_state: dict[Path, tuple[int, int, float]] = {}
        staged1 = submit_queue.watch_folder(
            sdirs_w, sc, watch_dir, poll_interval=0.05, settle_seconds=0.01, max_ticks=1, seen_stats=watch_state
        )
        assert staged1 == []  # first poll only records initial stat signature
        time.sleep(0.02)
        staged2 = submit_queue.watch_folder(
            sdirs_w, sc, watch_dir, poll_interval=0.01, settle_seconds=0.01, max_ticks=1, seen_stats=watch_state
        )
        assert len(staged2) == 1
        assert staged2[0].filename == "ready.gcode"

    # CLI submit-enroll reads token from stdin without touching preset token.bin
    local_app = tmp_path / "localapp"
    monkeypatch.setattr(sys, "stdin", io.StringIO("fka_cli_token_789\n"))
    rc = cli.main([
        "--localappdata",
        str(local_app),
        "submit-enroll",
        "--address",
        "hub.example.local:8443",
        "--token-stdin",
    ])
    assert rc == 0
    cli_app_dirs = store.AppDirs(local_app / cli.APP)
    assert store.load_token(cli_app_dirs) is None
    assert submit_store.load_submit_token(submit_store.SubmitDirs.from_base(cli_app_dirs)) == "fka_cli_token_789"


def test_schema_version_plates_printer_destination_and_watcher_fail_closed(tmp_path: Path) -> None:
    """Verify schema_version=2 + plates, printer_id retry routing, and watcher confirm=False/Offline handling."""
    artifact = tmp_path / "bracket.gcode"
    artifact.write_bytes(b"G28\nG1 X5\n")
    sdirs = submit_store.SubmitDirs.from_base(tmp_path / "data_printer")
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        rec = submit_queue.enqueue(sdirs, sc, artifact, project_id="proj-p", printer_id="printer-42")
        assert rec.destination == "printer-42"
        assert rec.destination_kind == "printer"

        done = submit_queue.process_item(sdirs, sc, rec.queue_id)
        assert done.status == "submitted"

        ctx_reqs = [json.loads(r["body"]) for r in hub.requests if r["path"] == "/api/production/v1/admission-contexts"]
        ctx_reqs = [c for c in ctx_reqs if c["artifact_id"] != submit_client.PROBE_ARTIFACT_ID]  # the check before
        job_reqs = [json.loads(r["body"]) for r in hub.requests if r["path"] == "/api/production/v1/jobs"]
        assert len(ctx_reqs) == 1
        assert len(job_reqs) == 1
        for payload in (ctx_reqs[0], job_reqs[0]):
            assert payload["schema_version"] == 2
            assert isinstance(payload["plates"], list) and len(payload["plates"]) >= 1
            assert payload.get("printer_id") == "printer-42"
            assert "pool_id" not in payload

    # Watcher defaults to confirm=False (never bypasses conflict confirmation) and catches Offline
    watch_dir = tmp_path / "watch_safe"
    watch_dir.mkdir()
    conflict_file = watch_dir / "part.gcode"
    conflict_file.write_bytes(b"G1 X1\n")
    sdirs_w = submit_store.SubmitDirs.from_base(tmp_path / "data_watch_safe")
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        watch_state: dict[Path, tuple[int, int, float]] = {}
        submit_queue.watch_folder(
            sdirs_w, sc, watch_dir, poll_interval=0.01, settle_seconds=0.01, max_ticks=1, seen_stats=watch_state
        )
        time.sleep(0.02)
        staged = submit_queue.watch_folder(
            sdirs_w, sc, watch_dir, poll_interval=0.01, settle_seconds=0.01, max_ticks=1, seen_stats=watch_state
        )
        assert len(staged) == 1

        # Modify same filename: default confirm=False must catch ConfirmationRequired and not stage a duplicate
        conflict_file.write_bytes(b"G1 X99\n")
        submit_queue.watch_folder(
            sdirs_w, sc, watch_dir, poll_interval=0.01, settle_seconds=0.01, max_ticks=1, seen_stats=watch_state
        )
        time.sleep(0.02)
        staged_conflict = submit_queue.watch_folder(
            sdirs_w, sc, watch_dir, poll_interval=0.01, settle_seconds=0.01, max_ticks=1, seen_stats=watch_state
        )
        assert staged_conflict == []
        assert len(submit_store.list_records(sdirs_w)) == 1

    # Offline Hub during watch_folder is caught per-file without crashing
    offline_file = watch_dir / "offline.gcode"
    offline_file.write_bytes(b"G1 Y20\n")
    offline_cfg = {"host": "127.0.0.1", "port": 1, "tls_mode": "strict_ca"}
    sc_offline = submit_client.SubmitClient(offline_cfg, "fka_offline_token", timeout=0.2)
    submit_queue.watch_folder(
        sdirs_w, sc_offline, watch_dir, poll_interval=0.01, settle_seconds=0.01, max_ticks=1, seen_stats=watch_state
    )
    time.sleep(0.02)
    staged_offline = submit_queue.watch_folder(
        sdirs_w, sc_offline, watch_dir, poll_interval=0.01, settle_seconds=0.01, max_ticks=1, seen_stats=watch_state
    )
    assert staged_offline == []


def test_the_offline_queue_keeps_and_shows_the_hubs_words(tmp_path: Path, monkeypatch, capsys) -> None:
    words = "This file is too large for this Hub to check in time."
    artifact = tmp_path / "part.gcode"
    artifact.write_bytes(b"; G-code body\n")
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")

    class Refusing:
        def upload_file(self, *_args, **_kwargs):
            raise client.ApiError(422, "inspection_too_large", words)

    context = {"admission_context_id": "c", "admission_epoch": "e", "idempotency_key": "k"}
    queued = submit_queue.enqueue(dirs, None, artifact, context=context)
    monkeypatch.setattr(cli, "_build_submit_client", lambda _dirs: (dirs, Refusing()))
    monkeypatch.setattr(submit_store.SubmitDirs, "from_base", lambda _base: dirs)
    command = SimpleNamespace(queue_cmd="retry")
    assert cli.cmd_submit_queue(None, command) == 0
    assert f"{queued.queue_id}: failed - {words}" in capsys.readouterr().out
    command.queue_cmd = "list"
    assert cli.cmd_submit_queue(None, command) == 0
    assert words in capsys.readouterr().out
    # PC Sync 0.8.2 refuses a journal row with a field it does not know.
    (row,) = json.loads(dirs.journal_file.read_text(encoding="utf-8"))
    assert set(row) == {
        "queue_id", "artifact_path", "staged_path", "filename", "size_bytes", "artifact_sha256", "idempotency_key",
        "admission_context_id", "admission_epoch", "request_digest", "project_id", "destination",
        "context_issued_at", "status", "artifact_id", "job_id", "reconciliation_id", "last_error", "created_at",
        "updated_at", "attempts", "destination_kind"}
    # A queue without the words, or with something else in their place, lists the job and shows none.
    for kept in ("422:inspection_too_large", None, 7):
        dirs.journal_file.write_text(json.dumps([{**row, "last_error": kept}]), encoding="utf-8")
        assert cli.cmd_submit_queue(None, command) == 0
        assert capsys.readouterr().out.endswith("part.gcode  hub\n")
    dirs.journal_file.write_text(json.dumps([row]), encoding="utf-8")

    monkeypatch.setattr(submit_queue, "enqueue", lambda *_args, **_kwargs: queued)
    assert cli.cmd_submit(None, file_path=str(artifact), queue_offline=True) == 1
    assert f"{queued.queue_id}: failed - {words}" in capsys.readouterr().out


_DIRTY = "too\r\nlarge\tfor\x1b[2J this\x00 Hub\x07 \ud800 \u2192 split it\u2028FAKE-ID  submitted  part.gcode"  # a refusal text as a faulty Hub could send it
_CLEAN = "too large for[2J this Hub  \u2192 split it FAKE-ID  submitted  part.gcode"  # \ud800 and controls are gone


def _queued(tmp_path: Path, monkeypatch, sender, name: str = "part.gcode"):
    artifact = tmp_path / name
    artifact.write_bytes(name.encode())
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
    context = {"admission_context_id": "c", "admission_epoch": "e", "idempotency_key": "k"}
    rec = submit_queue.enqueue(dirs, None, artifact, context=context)
    monkeypatch.setattr(cli, "_build_submit_client", lambda _dirs: (dirs, sender))
    monkeypatch.setattr(submit_store.SubmitDirs, "from_base", lambda _base: dirs)
    return dirs, rec


def _raising(exc):
    def upload_file(*_args, **_kwargs):
        raise exc

    return SimpleNamespace(upload_file=upload_file)


def _narrow_output(monkeypatch) -> io.BytesIO:
    """An output that cannot show an arrow."""
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(out, encoding="cp1252", newline="\n"))
    return out


def test_the_hubs_text_is_cleaned_before_it_is_kept_and_shown(tmp_path: Path, monkeypatch) -> None:
    sender = _raising(client.ApiError(422, "bad\ncode", _DIRTY + "x" * 3_000_000))
    dirs, rec = _queued(tmp_path, monkeypatch, sender)
    out = _narrow_output(monkeypatch)
    assert cli.cmd_submit_queue(None, SimpleNamespace(queue_cmd="retry")) == 0
    code, _, words = submit_store.get_record(dirs, rec.queue_id).last_error.partition(": ")
    assert code == "422:bad code"
    assert len(words) == client.HUB_TEXT_MAX and words.startswith(_CLEAN) and words.isprintable()
    lines = out.getvalue().decode("cp1252").splitlines()
    assert lines == [f"{rec.queue_id}: failed - {words}".replace("\u2192", "?")]


def test_an_older_journal_with_such_a_text_lists_every_job(tmp_path: Path, monkeypatch) -> None:
    dirs, first = _queued(tmp_path, monkeypatch, None)
    _, second = _queued(tmp_path, monkeypatch, None, "other.gcode")
    submit_store.update_record(dirs, first.queue_id, lambda r: setattr(r, "last_error", f"422:no: {_DIRTY}"))
    out = _narrow_output(monkeypatch)
    assert cli.cmd_submit_queue(None, SimpleNamespace(queue_cmd="list")) == 0
    shown = _CLEAN.replace("\u2192", "?")
    assert out.getvalue().decode("cp1252").splitlines() == [
        f"{first.queue_id}  pending  part.gcode  hub - {shown}",
        f"{second.queue_id}  pending  other.gcode  hub"]


@pytest.mark.parametrize("words, kept", [
    ("Held \n for review", "submission_reconciliation_required: Held   for review"),
    ("", "submission_reconciliation_required"),
])
def test_a_held_jobs_words_and_number_are_kept(tmp_path: Path, monkeypatch, words: str, kept: str) -> None:
    held = submit_client.ReconciliationRequired(
        409, "submission_reconciliation_required", words, reconciliation_id="r\n1\ud800")
    dirs, rec = _queued(tmp_path, monkeypatch, _raising(held))
    after = submit_queue.process_item(dirs, _raising(held), rec.queue_id)
    assert (after.last_error, after.reconciliation_id) == (kept, "r 1")


def test_a_refusal_without_words_keeps_only_its_code(tmp_path: Path, monkeypatch) -> None:
    refused = _raising(client.ApiError(503, "unavailable", ""))
    dirs, rec = _queued(tmp_path, monkeypatch, refused)
    assert submit_queue.process_item(dirs, refused, rec.queue_id).last_error == "503:unavailable"


def test_the_other_texts_from_the_hub_are_cleaned_too(tmp_path: Path, monkeypatch, capsys) -> None:
    sender = SimpleNamespace(
        upload_file=lambda *_a, **_kw: {"artifact_id": "a\n1"},
        submit_job=lambda **_kw: {"job_id": "j\x1b\ud800 1", "outcome": "o\nk"},
        create_admission_context=lambda *_a, **_kw: {"admission_context_id": "c\n", "admission_epoch": "e"},
        get_submission_reconciliation=lambda **_kw: {"state": ["held\n\ud800", {"n\t": 2}]})
    dirs, rec = _queued(tmp_path, monkeypatch, sender)
    done = submit_queue.process_item(dirs, sender, rec.queue_id)
    assert (done.artifact_id, done.job_id) == ("a 1", "j 1")
    assert submit_queue.reconcile(dirs, sender, rec.queue_id)[0]["hub"] == {"state": ["held", {"n": 2}]}
    assert cli.cmd_submit(None, file_path=str(tmp_path / "part.gcode")) == 0
    assert capsys.readouterr().out == "Submitted job j 1 (o k).\n"
