"""X0393: a send delivers exactly the corrections and photos that were reviewed, or nothing.

The real daemon with its real queue, and a loopback recipient that keeps every package it gets."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from defusedxml import ElementTree
from PIL import Image

from spoolwarden_vision.service.daemon import start_daemon
from spoolwarden_vision.service.feedback import FeedbackQueue, ingest_feedback_bundles, verify_package_signature

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "google_apps_script_feedback.js"  # the documented recipient
REVIEWED = "/v1/feedback/submit/reviewed"  # the send that names what was reviewed


def _jpeg(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def reader(tmp_path, monkeypatch):
    """The daemon with sharing on. `packages`: what the recipient got; `gate`: cleared, the recipient does not answer;
    `reply`: what it answers, None to drop the connection after it took the package; `status` and `location`: the
    status of that answer and where it redirects to (`/kept`, `/refused`, or a path that is not there)."""
    monkeypatch.setenv("SPOOLWARDEN_VISION_POW_DIFFICULTY", "1")
    rig = SimpleNamespace(packages=[], gate=threading.Event(), reply=b'{"ok": true}', status=200, location="")
    rig.gate.set()

    class Recipient(BaseHTTPRequestHandler):
        def do_POST(self):
            rig.packages.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            rig.gate.wait(20)
            if rig.reply is None:
                self.close_connection = True
                return
            self._answer(rig.status, rig.reply)

        def do_GET(self):
            reply = {"/kept": b'{"ok": true}', "/refused": b'{"ok": false, "error": "quota"}'}.get(self.path)
            rig.location = ""
            self._answer(200 if reply else 404, reply or b"gone")

        def _answer(self, status, reply):
            self.send_response(status)
            if rig.location:
                self.send_header("Location", rig.location)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    recipient = ThreadingHTTPServer(("127.0.0.1", 0), Recipient)
    daemon = start_daemon(host="127.0.0.1", port=0, tier="cpu", feedback_opt_in=True, feedback_dir=tmp_path / "q",
                          feedback_endpoint=f"http://127.0.0.1:{recipient.server_port}/up")
    for server in (recipient, daemon):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    rig.recognizer = daemon.RequestHandlerClass.recognizer
    rig.queue = rig.recognizer.feedback_queue

    def call(path, body=None, method=None):
        req = urllib.request.Request(f"http://127.0.0.1:{daemon.server_address[1]}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())
    rig.call = call
    rig.add = lambda color, record="": rig.queue.enqueue([base64.b64encode(_jpeg(color)).decode()], {"vendor": "Seed"},
                                                         {"vendor": color, "material": "PLA"}, note=color,
                                                         record_id=record)["id"]
    try:
        yield rig
    finally:
        rig.gate.set()
        for server in (daemon, recipient):
            server.shutdown()
            server.server_close()


def _review(rig) -> list[dict]:
    """The selection a Hub makes from the list it shows."""
    return [{k: e.get(k) for k in ("id", "revision", "digest")} for e in rig.call("/v1/feedback")[1]["entries"]]


def _ids(rig) -> list[str]:
    return sorted(e["id"] for e in rig.queue.status()["entries"])


def _finished(rig) -> dict:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        state = rig.call("/v1/feedback/submit")[1]
        if state["state"] != "running":
            return state
        time.sleep(0.02)
    raise AssertionError("the send did not finish")


def _package(packet) -> tuple[dict, dict]:
    """({id: note} of the entries, {file name: bytes} of the photos) in one sent package."""
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(packet["zip_b64"]))) as pack:
        root = ElementTree.fromstring(pack.read("pending_feedback.xml"))
        photos = {n: pack.read(n) for n in pack.namelist() if n.endswith(".jpg")}
    return {e.get("id"): e.findtext("note") for e in root.findall("entry")}, photos


def _refused(rig, answer, status, code, kept):
    assert (answer[0], answer[1].get("code")) == (status, code), answer
    assert _finished(rig)["state"] == "idle" and rig.packages == [] and _ids(rig) == sorted(kept)


def test_a_send_that_names_no_corrections_sends_nothing(reader):
    """The call of a Hub from before reviewed sends: it used to send the whole queue."""
    kept = [reader.add("red"), reader.add("blue")]
    _refused(reader, reader.call("/v1/feedback/submit", {"api_version": "1.0"}), 400, "selection_required", kept)
    for selection in (None, [], "all", [kept[0]], [{"id": kept[0]}], [{"id": kept[0], "revision": 1, "digest": ""}]):
        _refused(reader, reader.call(REVIEWED, {"send_id": "s", "selection": selection}), 400, "bad_request", kept)


def test_an_entry_added_after_the_review_is_not_sent_and_stays(reader):
    first, second = reader.add("red"), reader.add("blue")
    selection = _review(reader)
    photos = {p.name: p.read_bytes() for p in reader.queue.queue_dir.glob("*.jpg")}
    late = reader.add("green")
    status, state = reader.call(REVIEWED, {"send_id": "s1", "selection": selection})
    assert status == 202 and state["send_id"] == "s1" and state["submitted_count"] == 2
    done = _finished(reader)
    assert done["state"] == "completed" and done["submitted_count"] == 2 and done["send_id"] == "s1"
    (packet,) = reader.packages
    entries, sent_photos = _package(packet)
    assert entries == {first: "red", second: "blue"} and sent_photos == photos and packet["entry_count"] == 2
    assert verify_package_signature(packet["package_sha256"], packet["signature_b64"], packet["public_key_b64"])
    assert _ids(reader) == [late]


def test_an_entry_added_before_the_package_is_signed_is_not_sent(reader, monkeypatch):
    """The gap between the answer to the Hub and the upload: the package is fixed before the answer."""
    first = reader.add("red")
    entered, release = threading.Event(), threading.Event()
    build = FeedbackQueue._build_signed_payload

    def paused(self, *args, **kwargs):
        entered.set()
        assert release.wait(20)
        return build(self, *args, **kwargs)
    monkeypatch.setattr(FeedbackQueue, "_build_signed_payload", paused)
    assert reader.call(REVIEWED, {"send_id": "s1", "selection": _review(reader)})[0] == 202
    assert entered.wait(10)
    late = reader.add("green")
    (reader.queue.queue_dir / f"{first}_0.jpg").write_bytes(_jpeg("yellow"))
    release.set()
    assert _finished(reader)["state"] == "completed"
    entries, photos = _package(reader.packages[0])
    assert entries == {first: "red"} and _jpeg("yellow") not in photos.values()
    assert _ids(reader) == sorted([first, late])          # its photo is another one now, and nobody sent that one


def test_a_photo_replaced_under_the_same_name_is_refused(reader):
    kept = [reader.add("red"), reader.add("blue")]
    selection = _review(reader)
    photo = next(reader.queue.queue_dir.glob(f"{kept[0]}_*.jpg"))
    photo.write_bytes(_jpeg("green"))
    _refused(reader, reader.call(REVIEWED, {"send_id": "s", "selection": selection}), 409, "selection_changed", kept)
    photo.unlink()
    _refused(reader, reader.call(REVIEWED, {"send_id": "s", "selection": selection}), 409, "selection_changed", kept)


def test_the_list_names_the_photos_behind_the_digest(reader):
    first = reader.add("red")
    (entry,) = reader.call("/v1/feedback")[1]["entries"]
    assert entry["photo_digests"] == [hashlib.sha256(reader.queue.get_entry_image(first)).hexdigest()]
    next(reader.queue.queue_dir.glob("*.jpg")).unlink()
    (gone,) = reader.call("/v1/feedback")[1]["entries"]
    assert gone["photo_digests"] == [None] and gone["digest"] != entry["digest"]


def test_a_correction_replaced_or_removed_after_the_review_is_refused(reader):
    first = reader.add("red", record="rec-1")
    other = reader.add("blue")
    selection = _review(reader)
    again = reader.add("green", record="rec-1")           # the same record, corrected once more
    _refused(reader, reader.call(REVIEWED, {"send_id": "s", "selection": selection}), 409, "selection_changed", [other, again])
    assert again == first                                 # the same correction, one revision on
    revisions = {e["id"]: e["revision"] for e in _review(reader)}
    assert revisions == {other: 1, again: 2}
    selection = _review(reader)
    reader.queue.delete(other)
    _refused(reader, reader.call(REVIEWED, {"send_id": "s", "selection": selection}), 409, "selection_changed", [again])


def test_one_wrong_revision_refuses_the_whole_send(reader):
    kept = [reader.add("red"), reader.add("blue")]
    selection = _review(reader)
    selection[1]["revision"] += 1
    _refused(reader, reader.call(REVIEWED, {"send_id": "s", "selection": selection}), 409, "selection_changed", kept)


def test_an_entry_from_before_revisions_can_be_reviewed_and_sent(reader):
    """The queue file of the reader before this one has no revisions."""
    first = reader.add("red")
    path = reader.queue.xml_path
    path.write_text(path.read_text(encoding="utf-8").replace(' revision="1"', ""), encoding="utf-8")
    assert "revision" not in path.read_text(encoding="utf-8")
    assert reader.call(REVIEWED, {"send_id": "s", "selection": _review(reader)})[0] == 202
    assert _finished(reader)["state"] == "completed" and _package(reader.packages[0])[0] == {first: "red"}


def test_the_same_send_asked_twice_is_sent_once_and_another_waits(reader):
    reader.add("red")
    selection = _review(reader)
    reader.gate.clear()
    assert reader.call(REVIEWED, {"send_id": "s1", "selection": selection})[0] == 202
    status, state = reader.call(REVIEWED, {"send_id": "s1", "selection": selection})        # its answer was lost
    assert status == 202 and state["send_id"] == "s1"
    late = reader.add("blue")
    status, answer = reader.call(REVIEWED, {"send_id": "s2", "selection": _review(reader)})   # another page
    assert status == 409 and answer["code"] == "send_running"
    reader.gate.set()
    assert _finished(reader)["send_id"] == "s1"
    assert reader.call(REVIEWED, {"send_id": "s1", "selection": selection})[1]["state"] == "completed"
    assert len(reader.packages) == 1 and _ids(reader) == [late]


def test_a_correction_changed_during_the_upload_stays(reader):
    first = reader.add("red", record="rec-1")
    reader.gate.clear()
    assert reader.call(REVIEWED, {"send_id": "s1", "selection": _review(reader)})[0] == 202
    deadline = time.monotonic() + 20
    while not reader.packages and time.monotonic() < deadline:
        time.sleep(0.02)
    again = reader.add("green", record="rec-1")
    reader.gate.set()
    assert _finished(reader)["state"] == "completed"
    assert _package(reader.packages[0])[0] == {first: "red"} and _ids(reader) == [again]


@pytest.mark.parametrize("reply, code", [
    (None, "upload_unknown"), (b"", "upload_unknown"), (b'{"ok": false}', "upload_failed"),
    (b'{"ok": false, "uncertain": true}', "upload_unknown"), (b'{"ok": true, "uncertain": true}', "upload_unknown")])
def test_a_lost_reply_is_told_apart_from_a_refusal_and_keeps_the_corrections(reader, reply, code):
    first = reader.add("red")
    reader.reply = reply
    assert reader.call(REVIEWED, {"send_id": "s1", "selection": _review(reader)})[0] == 202
    state = _finished(reader)
    assert (state["state"], state["error_code"]) == ("failed", code), state
    assert _ids(reader) == [first] and len(reader.packages) == 1


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _failed_send(rig) -> str:
    assert rig.call(REVIEWED, {"send_id": "s1", "selection": _review(rig)})[0] == 202
    state = _finished(rig)
    assert state["state"] == "failed", state
    return state["error_code"]


@pytest.mark.parametrize("status", [400, 403, 429, 500, 502, 503, 504])
def test_an_http_error_after_the_package_went_out_is_unknown(reader, status):
    """The recipient has the package; the error says nothing about it, not even with a refusal in its body."""
    first = reader.add("red")
    reader.status, reader.reply = status, b'{"ok": false}'
    assert _failed_send(reader) == "upload_unknown"
    assert len(reader.packages) == 1 and _ids(reader) == [first]


@pytest.mark.parametrize("to", ["/gone", "closed port"])
def test_a_redirect_that_leads_nowhere_is_unknown(reader, to):
    first = reader.add("red")
    reader.status, reader.location = 302, to if to == "/gone" else f"http://127.0.0.1:{_closed_port()}/"
    assert _failed_send(reader) == "upload_unknown"
    assert len(reader.packages) == 1 and _ids(reader) == [first]


def test_the_receipt_or_refusal_behind_a_redirect_counts(reader):
    """The documented recipient always answers through a redirect."""
    first = reader.add("red")
    reader.status, reader.location = 302, "/refused"
    assert _failed_send(reader) == "upload_failed" and _ids(reader) == [first]
    reader.location = "/kept"
    assert reader.call(REVIEWED, {"send_id": "s2", "selection": _review(reader)})[0] == 202
    assert _finished(reader)["state"] == "completed" and _ids(reader) == []


@pytest.mark.parametrize("case", ["closed port", "no TLS"])
def test_without_a_connection_the_send_certainly_failed(reader, case):
    first = reader.add("red")
    port = _closed_port() if case == "closed port" else urlsplit(reader.recognizer.feedback_endpoint).port
    reader.recognizer.feedback_endpoint = f"https://127.0.0.1:{port}/up"
    assert _failed_send(reader) == "upload_failed" and reader.packages == [] and _ids(reader) == [first]


def test_a_correction_in_a_running_send_is_not_removed(reader):
    """It would look withdrawn although the package already holds it."""
    first, other = reader.add("red"), reader.add("blue")
    selection = [item for item in _review(reader) if item["id"] == first]
    reader.gate.clear()
    assert reader.call(REVIEWED, {"send_id": "s1", "selection": selection})[0] == 202
    status, answer = reader.call(f"/v1/feedback/{first}", method="DELETE")
    assert (status, answer.get("code")) == (409, "send_running") and _ids(reader) == sorted([first, other])
    assert reader.call(f"/v1/feedback/{other}", method="DELETE")[0] == 200
    reader.reply = None
    reader.gate.set()
    assert _finished(reader)["error_code"] == "upload_unknown"
    assert reader.call(f"/v1/feedback/{first}", method="DELETE")[0] == 200 and _ids(reader) == []


RECIPIENT = r"""
const [script, failing] = process.argv.slice(1), kept = [], made = (name) => ({ getId: () => name });
const folder = { createFile(blob) { if (kept.length === Number(failing)) throw Error("Drive is down"); kept.push(blob); return made("f" + kept.length); } };
const context = {
  ContentService: { MimeType: {}, createTextOutput: (text) => ({ setMimeType: () => text }) },
  DriveApp: { getFolderById: () => folder },
  LockService: { getScriptLock: () => ({ tryLock: () => true, releaseLock() {} }) },
  PropertiesService: { getScriptProperties: () => ({ getProperty: () => null, setProperties() {} }) },
  Utilities: { Charset: {}, DigestAlgorithm: {}, base64Decode: () => [0x50, 0x4b, 3, 4], computeDigest: () => [0, 0, 0, 0], newBlob: () => ({}),
    unzip: () => { if (failing === "unzip") throw Error("not a zip"); return [{ getName: () => "pending_feedback.xml" }]; } },
};
const doPost = require("vm").runInNewContext(require("fs").readFileSync(script, "utf8") + "\ndoPost", context);
const contents = JSON.stringify({ zip_b64: "x", public_key_b64: "k", signature_b64: "s", pow_nonce: 1 });
const answer = JSON.parse(doPost({ postData: { contents } }));
console.log(JSON.stringify([kept.length, answer.ok ?? null, answer.uncertain ?? null]));
"""  # runs the recipient's doPost with stand-ins for its services: prints [files kept, ok, uncertain]


@pytest.mark.parametrize("failing, told", [
    ("unzip", [0, False, None]), ("0", [0, False, True]), ("1", [1, False, True]), ("never", [2, True, None])])
def test_the_recipient_says_not_kept_only_while_nothing_was_written(failing, told):
    """An error after that is marked uncertain, and still has `ok: false`: older readers delete after anything else."""
    out = subprocess.run(["node", "-e", RECIPIENT, str(SCRIPT), failing], check=True, capture_output=True, text=True, timeout=30)
    assert json.loads(out.stdout) == told


def test_with_sharing_off_nothing_is_sent(reader):
    kept = [reader.add("red")]
    selection = _review(reader)
    reader.recognizer.feedback_opt_in = False
    _refused(reader, reader.call(REVIEWED, {"send_id": "s", "selection": selection}), 403, "feedback_disabled", kept)


@pytest.fixture
def no_label_text(monkeypatch):
    """The import reads no text from these one-colour photos: loading that model takes seconds of every core."""
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("not needed here")
    monkeypatch.setattr("spoolwarden_vision.cpu_tier.ocr_helper.create_rapidocr", unavailable)


def _import(tmp_path, packages) -> list[tuple[str, str]]:
    """What the recipient has after importing the packages, newest first on disk: [(sample id, vendor)]."""
    inbox = tmp_path / "inbox"
    inbox.mkdir(exist_ok=True)
    for number, packet in enumerate(reversed(packages)):
        (inbox / f"{number}.zip").write_bytes(base64.b64decode(packet["zip_b64"]))
        (inbox / f"{number}.zip.meta.json").write_text(json.dumps(packet), encoding="utf-8")
    dest = tmp_path / "verified.xml"
    for _ in range(2):                                    # importing the same folder again changes nothing
        result = ingest_feedback_bundles(inbox, dest_xml=dest, dest_images_dir=tmp_path / "images", pow_difficulty=1)
        assert result["rejected"] == []
    samples = ElementTree.parse(dest).getroot().findall("sample")
    return [(s.get("id"), next(e.get("vendor") or e.findtext("vendor") for e in s.iter() if e.get("vendor") or e.findtext("vendor")))
            for s in samples]


@pytest.mark.parametrize("order", ["as sent", "newest first"])
def test_a_correction_changed_after_an_unknown_result_is_one_record_at_the_recipient(reader, no_label_text, tmp_path, order):
    """The recipient kept the first package, but its reply was lost; then the Hub queues the record's newer correction."""
    first = reader.add("red")
    reader.reply = None
    assert reader.call(REVIEWED, {"send_id": "s1", "selection": _review(reader)})[0] == 202
    assert _finished(reader)["error_code"] == "upload_unknown"
    status, answer = reader.call("/v1/feedback", {
        "images_b64": [base64.b64encode(_jpeg("green")).decode()], "predicted": {"vendor": "Seed"},
        "corrected": {"vendor": "green", "material": "PLA"}, "note": "green", "replaces": first})
    assert status == 200 and answer["id"] == first and answer["queued_count"] == 1
    assert [p.name for p in reader.queue.queue_dir.glob("*.jpg")] == [f"{first}_r2_0.jpg"]
    reader.reply = b'{"ok": true}'
    assert reader.call(REVIEWED, {"send_id": "s2", "selection": _review(reader)})[0] == 202
    assert _finished(reader)["state"] == "completed" and _ids(reader) == []
    packages = reader.packages if order == "newest first" else reader.packages[::-1]
    assert len(packages) == 2 and _import(tmp_path, packages) == [(first, "green")]


def test_another_sender_cannot_replace_an_imported_correction(reader, no_label_text, tmp_path):
    first = reader.add("red")
    package = reader.queue.build_bundle_zip()
    for key, revision in (("one", 1), ("two", 9)):
        with zipfile.ZipFile(io.BytesIO(package)) as pack, zipfile.ZipFile(tmp_path / f"{key}.zip", "w") as out:
            for name in pack.namelist():
                data = pack.read(name)
                if name.endswith(".xml"):
                    data = data.replace(b'revision="1"', f'revision="{revision}"'.encode())
                out.writestr(name, data)
        (tmp_path / f"{key}.zip.meta.json").write_text(json.dumps({"public_key_b64": key}), encoding="utf-8")
        ingest_feedback_bundles(tmp_path / f"{key}.zip", dest_xml=tmp_path / "v.xml", dest_images_dir=tmp_path / "images",
                                require_signature=False)
    samples = ElementTree.parse(tmp_path / "v.xml").getroot().findall("sample")
    assert [(s.get("id"), s.get("public-key")) for s in samples] == [(first, "one")]
