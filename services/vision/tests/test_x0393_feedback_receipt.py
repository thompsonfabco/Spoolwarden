"""X0393-RECIPIENT-CONTRACT: corrections leave the queue only on the recipient's explicit `{"ok": true}`.

A real FeedbackQueue, both real send paths and a loopback recipient that answers HTTP 200 with the body under test."""
from __future__ import annotations

import base64
import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from PIL import Image

from spoolwarden_vision.service.feedback import FeedbackQueue

# HTTP 200 bodies that do not say whether the corrections were received, by test name.
NO_RECEIPT = {
    "empty": b"",
    "blank": b" \n",
    "unreadable": b"not-json",
    "not_utf8": b"\xff\xfe",
    "null": b"null",
    "true_alone": b"true",
    "list": b'[{"ok": true}]',
    "without_ok": b'{"file_id": "local_7"}',
    "ok_null": b'{"ok": null}',
    "ok_text_true": b'{"ok": "true"}',
    "ok_text_false": b'{"ok": "false"}',
    "ok_zero": b'{"ok": 0}',
    "ok_one": b'{"ok": 1}',
}
# HTTP 200 bodies that confirm receipt, by test name.
RECEIPT = {
    "ok_only": b'{"ok": true}',
    "full": b'{"ok": true, "file_id": "synthetic", "meta_file_id": "metadata", "bytes": 976}',
}


def _jpeg_b64(color):
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def _ids(queue):
    return sorted(entry["id"] for entry in queue.status()["entries"])


def _send(tmp_path, mode, reply):
    """Queue two corrections and send them once. Returns (state, error, server response, queued before, queued after)."""
    received = []

    class Recipient(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["entry_count"])
            self.send_response(200)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    queue = FeedbackQueue(tmp_path / "q", state_dir=tmp_path)
    for color in ("red", "blue"):
        queue.enqueue([_jpeg_b64(color)], {"vendor": "Seed"}, {"vendor": color}, note=color)
    before = _ids(queue)
    server = HTTPServer(("127.0.0.1", 0), Recipient)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/up"
    try:
        if mode == "sync":
            try:
                result = {"state": "completed", "error": "", **queue.submit(url, queue.selection(), pow_difficulty=1)}
            except RuntimeError as exc:
                result = {"state": "failed", "error": str(exc)}
        else:
            queue.submit_async(url, queue.selection(), pow_difficulty=1)
            deadline = time.monotonic() + 20
            while queue.submit_status()["state"] == "running" and time.monotonic() < deadline:
                time.sleep(0.02)
            result = queue.submit_status()
    finally:
        server.shutdown()
        server.server_close()
    assert received == [2]                                                   # sent once, never repeated by itself
    reopened = FeedbackQueue(tmp_path / "q", state_dir=tmp_path)             # what a restart reads
    assert _ids(reopened) == _ids(queue)
    for entry in reopened.status()["entries"]:
        assert all((reopened.queue_dir / name).is_file() for name in entry["images"])
    return result["state"], result["error"], result.get("server_response"), before, _ids(reopened)


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("case", NO_RECEIPT)
def test_reply_without_a_receipt_keeps_the_queue_and_is_unknown(tmp_path, case, mode):
    state, error, _, before, after = _send(tmp_path, mode, NO_RECEIPT[case])
    assert after == before and len(before) == 2
    assert state == "failed" and "unknown" in error


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("case", RECEIPT)
def test_explicit_receipt_clears_the_queue(tmp_path, case, mode):
    state, error, response, _, after = _send(tmp_path, mode, RECEIPT[case])
    assert (state, error, after) == ("completed", "", [])
    assert response == json.loads(RECEIPT[case])


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_explicit_refusal_is_still_reported_as_a_refusal(tmp_path, mode):
    state, error, _, before, after = _send(tmp_path, mode, b'{"ok": false, "error": "declined"}')
    assert after == before
    assert (state, error) == ("failed", "Upload rejected by server: declined")
