"""MR-AT-X0047 / RTA-X0047: a correction queued while an upload is in flight is not deleted by that upload.

Oracle (ACCEPTANCE.csv): queue a correction while the upload is held at a barrier; only the IDs that were sent are
acknowledged (removed); the correction queued during the upload stays queued.
Real FeedbackQueue on a temp dir, real submit_async worker, real HTTP POST to a controlled loopback endpoint (allowed by
_validate_endpoint) that blocks until the second correction is queued. PoW difficulty 1 to keep it fast."""
from __future__ import annotations

import base64
import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image

from spoolwarden_vision.service.feedback import FeedbackQueue


def _jpeg_b64(color):
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def _endpoint(gate: threading.Event, received: list, status: int = 200):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(json.loads(body)["entry_count"])
            gate.wait(20)                      # the barrier: upload in flight until the test releases it
            out = b'{"ok": true}' if status == 200 else b'{"ok": false, "error": "refused"}'
            self.send_response(status)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_control_plain_submit_clears_sent_entries(tmp_path):
    gate, received = threading.Event(), []
    gate.set()
    srv = _endpoint(gate, received)
    try:
        q = FeedbackQueue(tmp_path / "q", state_dir=tmp_path)
        q.enqueue([_jpeg_b64("red")], {"vendor": "A"}, {"vendor": "B"})
        q.submit(f"http://127.0.0.1:{srv.server_port}/up", q.selection(), pow_difficulty=1)
        assert q.status()["count"] == 0 and received == [1]
    finally:
        srv.shutdown()


def test_x0047_correction_queued_during_upload_survives(tmp_path):
    gate, received = threading.Event(), []
    srv = _endpoint(gate, received)
    try:
        q = FeedbackQueue(tmp_path / "q", state_dir=tmp_path)
        q.enqueue([_jpeg_b64("red")], {"vendor": "A"}, {"vendor": "B"}, note="first")
        q.submit_async(f"http://127.0.0.1:{srv.server_port}/up", q.selection(), pow_difficulty=1)
        deadline = time.time() + 20
        while not received and time.time() < deadline:   # wait until the POST with 1 entry is in flight
            time.sleep(0.02)
        assert received == [1]
        q.enqueue([_jpeg_b64("blue")], {"vendor": "C"}, {"vendor": "D"}, note="queued during upload")
        assert q.status()["count"] == 2
        gate.set()
        while q.submit_status()["state"] == "running" and time.time() < deadline:
            time.sleep(0.02)
        assert q.submit_status()["state"] == "completed"
        left = q.status()
        assert left["count"] == 1, f"sent 1 entry, queue now holds {left['count']}: the unsent correction was deleted"
    finally:
        srv.shutdown()


def test_x0047_failed_upload_keeps_every_entry(tmp_path):
    gate, received = threading.Event(), []
    gate.set()
    srv = _endpoint(gate, received, status=503)
    try:
        q = FeedbackQueue(tmp_path / "q", state_dir=tmp_path)
        q.enqueue([_jpeg_b64("red")], {"vendor": "A"}, {"vendor": "B"})
        q.enqueue([_jpeg_b64("blue")], {"vendor": "C"}, {"vendor": "D"})
        q.submit_async(f"http://127.0.0.1:{srv.server_port}/up", q.selection(), pow_difficulty=1)
        deadline = time.time() + 20
        while q.submit_status()["state"] == "running" and time.time() < deadline:
            time.sleep(0.02)
        assert q.submit_status()["state"] == "failed" and received == [2]
        st = q.status()
        assert st["count"] == 2
        assert all((q.queue_dir / f).is_file() for e in st["entries"] for f in e["images"])
    finally:
        srv.shutdown()


def test_x0047_only_the_sent_entry_and_its_images_are_removed(tmp_path):
    gate, received = threading.Event(), []
    srv = _endpoint(gate, received)
    try:
        q = FeedbackQueue(tmp_path / "q", state_dir=tmp_path)
        first = q.enqueue([_jpeg_b64("red")], {"vendor": "A"}, {"vendor": "B"})["id"]
        q.submit_async(f"http://127.0.0.1:{srv.server_port}/up", q.selection(), pow_difficulty=1)
        deadline = time.time() + 20
        while not received and time.time() < deadline:
            time.sleep(0.02)
        second = q.enqueue([_jpeg_b64("blue")], {"vendor": "C"}, {"vendor": "D"})["id"]
        gate.set()
        while q.submit_status()["state"] == "running" and time.time() < deadline:
            time.sleep(0.02)
        ids = [e["id"] for e in q.status()["entries"]]
        assert ids == [second]
        assert not list(q.queue_dir.glob(f"{first}_*.jpg")) and list(q.queue_dir.glob(f"{second}_*.jpg"))
        q2 = FeedbackQueue(tmp_path / "q", state_dir=tmp_path)          # a restart reads the same unsent entry
        assert [e["id"] for e in q2.status()["entries"]] == [second]
    finally:
        srv.shutdown()
