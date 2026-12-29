"""F64 and F69: every text from the Hub is cleaned before it is kept, logged or printed, an upload id is checked, and
`submit-queue watch` goes on after a refusal of one file. The Hubs here are small TLS servers that answer badly."""
from __future__ import annotations

import io
import json
import re
import socket
import ssl
import sys
import threading
import unicodedata
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_cli import LINK_TOKEN, _dirs, _link, _main, _respond, _studio_closed, paths  # noqa: F401
from test_companion_submit import MockSubmitHub, _client_for

from sw_sync import __main__ as cli
from sw_sync import client, config_gui, export_install, store, submit_client, submit_queue, submit_store, sync_io
from sw_sync.sync_slicers import native_adapters
from tls_helper import TlsServer, make_cert

HOSTILE = "Hub\x1b]0;own\x07\x00\r\nFAKE line\t\ud800\u202e\u200f\u2028end" + "x" * 3_000_000  # as a faulty Hub could send
CLEAN = client.hub_text(HOSTILE)  # what may be kept and shown of it
NOT_HTTP = b"\x1b]0;own\x07\x00 NOT\tHTTP \xe2\x80\xae\xed\xa0\x80 " + b"x" * 65_000 + b"\r\n"  # an answer that is no HTTP
ENCODINGS = ("cp1252", "cp437", "utf-8")  # the outputs a console or a redirected run can have
LINE_MAX = 2000  # no line shown or logged comes near this when the Hub's texts are capped
SESSION = "_".join(("fk", "usr", "u" * 32))  # a sign-in token of the Hub's form


def _safe(text: str) -> None:
    for line in text.split("\n"):
        assert not any(ch in client._DIRECTION_MARKS or unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp")
                       for ch in line) and len(line) < LINE_MAX, ascii(line[:200])


def _strings(value: object):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def _safe_files(dirs: store.AppDirs) -> str:
    """The log and what the state files hold; returns the log."""
    log = dirs.log_file.read_text(encoding="utf-8") if store.win_long_path(dirs.log_file).exists() else ""
    _safe(log)
    for value in _strings([store.load_config(dirs), sync_io.load_state(dirs), store.load_user_session(dirs)]):
        _safe(value)
    return log


def _output(monkeypatch, encoding: str) -> io.BytesIO:
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(out, encoding=encoding, newline="\n"))
    return out


def _shown(out: io.BytesIO, encoding: str) -> str:
    sys.stdout.flush()
    text = out.getvalue().decode(encoding)
    _safe(text)
    return text


def _paired(dirs: store.AppDirs, port: int, fp: str, device: str = "dev42") -> dict:
    dirs.ensure()
    cfg = {"host": "127.0.0.1", "port": port, "fp": fp, "ips": [], "device": device}
    store.save_config(dirs, cfg)
    store.save_token(dirs, LINK_TOKEN)
    return cfg


def _whole(request: bytes) -> bool:
    """The head and the body are in: closing with unread bytes would reset the connection before the answer is read."""
    head, end, body = request.partition(b"\r\n\r\n")
    length = re.search(rb"(?i)content-length:\s*(\d+)", head)
    return bool(end) and len(body) >= int(length[1] if length else 0)


class _RawHub:
    """A TLS server that answers every request with the same bytes, HTTP or not."""

    def __init__(self, tmp_path: Path, answer: bytes):
        self.cert, key, self.fp = make_cert(tmp_path / "raw-cert")
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(self.cert, key)
        self._answer = answer
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            try:
                conn.settimeout(5)
                with self._ctx.wrap_socket(conn, server_side=True) as tls:
                    got = b""
                    while not _whole(got) and (block := tls.recv(65536)):
                        got += block
                    if got:
                        tls.sendall(self._answer)
            except OSError:
                pass
            finally:
                conn.close()

    def __enter__(self) -> "_RawHub":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)  # wakes accept() on Linux
        except OSError:
            pass
        self._sock.close()
        self._thread.join(5)


# ---------- answers that are not HTTP ----------

@pytest.mark.parametrize("encoding", ENCODINGS)
def test_an_answer_that_is_not_http_is_cleaned_in_the_run(tmp_path, paths, monkeypatch, encoding):  # noqa: F811
    dirs = _dirs(paths)
    with _RawHub(tmp_path, NOT_HTTP) as hub:
        cfg = _paired(dirs, hub.port, hub.fp)
        with pytest.raises(client.Offline) as caught:
            client.Client(cfg, LINK_TOKEN, timeout=5).info()
        _safe(str(caught.value))
        with pytest.raises(client.Offline) as found:
            client.find_hub("127.0.0.1", ports=(hub.port,), timeout=5)
        _safe(str(found.value))
        out = _output(monkeypatch, encoding)
        _main(paths, "run")
        _main(paths, "status")
    assert client.NOT_A_HUB in _safe_files(dirs)
    assert client.NOT_A_HUB in _shown(out, encoding)


def test_an_answer_that_is_not_http_is_cleaned_for_submit(tmp_path):
    with _RawHub(tmp_path, NOT_HTTP) as hub:
        cfg = {"host": "localhost", "port": hub.port, "ips": ["127.0.0.1"], "tls_mode": "strict_ca_pinned",
               "ca_cert": str(hub.cert), "fp": hub.fp}
        with pytest.raises(client.Offline) as caught:
            submit_client.SubmitClient(cfg, "fka_token", timeout=5).create_upload(size=1, sha256="0" * 64, filename="a")
    assert client.CUT_OFF not in str(caught.value) and client.NOT_A_HUB in str(caught.value)
    _safe(str(caught.value))


# ---------- the Hub's name and device ids ----------

def _hostile_hub(m, p, b):
    if p == "/api/info":
        return 200, "application/json", {"name": HOSTILE, "version": "0.2.0", "api": 1}
    if p == "/api/sync/state":
        state = _respond(m, p, b)[2]
        return 200, "application/json", {**state, "you": "dev" + HOSTILE, "owner": "own" + HOSTILE}
    return _respond(m, p, b)


@pytest.fixture
def hostile(tmp_path):
    cert, key, fp = make_cert(tmp_path / "cert")
    with TlsServer(cert, key, respond=_hostile_hub) as server:
        server.fp = fp
        yield server


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_pairing_keeps_and_shows_the_hubs_name_and_ids_cleaned(hostile, paths, monkeypatch, encoding):  # noqa: F811
    out = _output(monkeypatch, encoding)
    assert _main(paths, "pair", stdin=_link(hostile) + "\n") == 0
    dirs = _dirs(paths)
    assert store.load_config(dirs)["device"] == client.hub_text("dev" + HOSTILE)
    assert f"paired with {CLEAN} at" in _safe_files(dirs)
    text = _shown(out, encoding)
    assert "Paired with Hub" in text and "spoolwarden unpair ownHub" in text
    assert client.find_hub("127.0.0.1", ports=(hostile.port,), timeout=5)[0] == hostile.port


def test_a_pairing_on_trial_is_settled_with_cleaned_texts(hostile, paths):  # noqa: F811
    dirs = _dirs(paths)
    cfg = _paired(dirs, hostile.port, hostile.fp)
    store.set_pair_aside(dirs)
    store.mark_pair_waiting(dirs)
    settled, _token = cli._settle_pair(dirs, cfg, LINK_TOKEN, None)
    assert settled["device"] == client.hub_text("dev" + HOSTILE)
    assert f"paired with {CLEAN} at" in _safe_files(dirs)


def test_a_name_that_is_no_text_is_dropped(tmp_path):
    cert, key, fp = make_cert(tmp_path / "cert")
    with TlsServer(cert, key, respond=lambda m, p, b: (200, "application/json", {"name": [HOSTILE], "api": 1})) as s:
        assert "name" not in client.Client({"host": s.host, "port": s.port, "fp": fp}, None, timeout=20).info()


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_ids_kept_as_sent_by_an_older_version_are_cleaned_where_shown(paths, monkeypatch, encoding):  # noqa: F811
    dirs = _dirs(paths)
    _paired(dirs, 1, "ab" * 32, device="dev" + HOSTILE)
    out = _output(monkeypatch, encoding)
    _main(paths, "status")
    assert "Device id:" in _shown(out, encoding)
    out = _output(monkeypatch, encoding)
    assert _main(paths, "unpair", "--yes") == 0
    assert "spoolwarden unpair devHub" in _shown(out, encoding)


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_the_build_of_a_local_export_is_cleaned(tmp_path, monkeypatch, encoding):
    monkeypatch.setattr(export_install, "local_status", lambda _adapter, _dirs: [("preset", "installed", HOSTILE)])
    out = _output(monkeypatch, encoding)
    assert cli.cmd_exports(store.data_dirs(tmp_path / "local"), next(iter(native_adapters())), status=True) == 0
    assert "(build Hub" in _shown(out, encoding)


# ---------- user name, role, permissions ----------

@pytest.mark.parametrize("encoding", ENCODINGS)
def test_a_sign_in_keeps_and_shows_cleaned_texts(tmp_path, monkeypatch, encoding):
    def respond(m, p, b):
        if p == "/api/info":
            return 200, "application/json", {"name": "Hub", "api": 1,
                                             "enterprise": {"enabled": True, "methods": ["local"]}}
        return 200, "application/json", {"token": SESSION, "user": {"username": HOSTILE},
                                         "role": "role" + HOSTILE, "permissions": [HOSTILE]}

    cert, key, fp = make_cert(tmp_path / "cert")
    dirs = store.data_dirs(tmp_path / "local")
    monkeypatch.setattr("getpass.getpass", lambda _prompt="": "pw")
    out = _output(monkeypatch, encoding)
    with TlsServer(cert, key, respond=respond) as s:
        _paired(dirs, s.port, fp)
        assert cli.cmd_login(dirs, username="bob") == 0
    session = store.load_user_session(dirs)
    assert (session["username"], session["role"], session["permissions"]) == \
        (CLEAN, client.hub_text("role" + HOSTILE), [CLEAN])
    _safe_files(dirs)
    assert "Signed in as Hub" in _shown(out, encoding)


def test_a_user_or_permissions_of_another_shape_are_cleaned_too():
    res = client._complete_session({"token": "t", "user": HOSTILE, "permissions": HOSTILE})
    assert res["user"] == CLEAN and res["permissions"] == []


def test_the_settings_window_shows_an_older_pairing_and_session_cleaned(tmp_path):
    class Var:
        value = ""

        def set(self, value):
            self.value = value

    dirs = store.data_dirs(tmp_path / "local")
    _paired(dirs, 8710, "ab" * 32, device="dev" + HOSTILE)
    store.save_user_session(dirs, {"token": SESSION, "username": "name" + HOSTILE.replace("\ud800", ""),
                                   "role": "role" + HOSTILE.replace("\ud800", ""), "permissions": []})
    button = SimpleNamespace(configure=lambda **_kw: None)
    asked = []
    window = SimpleNamespace(
        controller=SimpleNamespace(dirs=dirs), busy=False, root=None, pair_btn=button, auth_btn=button,
        hub_var=Var(), auth_var=Var(), sync_var=Var(), report_row=SimpleNamespace(pack_forget=lambda: None),
        messagebox=SimpleNamespace(askyesno=lambda _title, text, **_kw: asked.append(text)),
    )
    config_gui.ConfigWindow.refresh_status_banner(window)
    config_gui.ConfigWindow.on_sign_in_or_out(window)
    for text in (window.hub_var.value, window.auth_var.value, *asked):
        _safe(text)
    assert "(devHub" in window.hub_var.value and "Signed in as nameHub" in window.auth_var.value
    assert "(roleHub" in window.auth_var.value and asked[0].startswith("Sign out nameHub")


# ---------- the upload: ids, the quota, the fields the queue keeps ----------

@pytest.mark.parametrize("bad", ["a/../b", "a b", "a\r\nHost: x", "\u00fcber", "\u0661\u0662", "a.b",
                                 pytest.param(HOSTILE, id="hostile")])  # the value is no id
def test_an_upload_id_that_is_not_plain_is_refused(tmp_path, bad):
    artifact = tmp_path / "part.gcode"
    artifact.write_bytes(b"G28\n")
    with MockSubmitHub(tmp_path) as hub:
        hub.dispatch = lambda *_a: (201, {"upload_id": bad, "offset": 0})
        with pytest.raises(client.ApiError) as caught:
            _client_for(hub).upload_file(artifact)
        assert len(hub.requests) == 1  # nothing was sent to a path made from it
    assert caught.value.code == "bad_response" and "upload id that cannot be used" in caught.value.message
    _safe(str(caught.value))


@pytest.mark.parametrize("sent,shown", [("", submit_client.UPLOAD_QUOTA_MSG), ("Come back at noon.", "Come back at noon.")])
def test_a_full_upload_quota_says_what_to_do(tmp_path, sent, shown):
    with MockSubmitHub(tmp_path) as hub:
        hub.dispatch = lambda *_a: (429, {"error": "upload_quota", "message": sent})
        with pytest.raises(client.ApiError) as caught:
            _client_for(hub).create_upload(size=1, sha256="0" * 64, filename="a.gcode")
    assert (caught.value.status, caught.value.message) == (429, shown)


def test_the_ids_and_context_the_queue_keeps_are_cleaned(tmp_path):
    artifact = tmp_path / "part.gcode"
    artifact.write_bytes(b"G28\n")
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
    fields = ("admission_context_id", "admission_epoch", "idempotency_key", "context_issued_at")
    asked = []  # the artifact ids an admission context was asked for

    def context(artifact_id, **_kw):
        asked.append(artifact_id)
        return {name: name + HOSTILE for name in fields}

    sender = SimpleNamespace(upload_file=lambda *_a, **_kw: {"artifact_id": "art" + HOSTILE},
                             create_admission_context=context, account_key=lambda: "a")
    wanted = client.hub_text("art" + HOSTILE)
    queued = submit_queue.enqueue(dirs, sender, artifact)
    submit_store.update_record(dirs, queued.queue_id, lambda r: setattr(r, "artifact_id", None))
    renewed = submit_queue.new_order(dirs, sender, queued.queue_id, confirm=True)
    assert asked == [wanted, wanted] and queued.artifact_id == wanted
    for record in (queued, renewed):
        assert [getattr(record, name) for name in fields] == [client.hub_text(name + HOSTILE) for name in fields]
    for value in _strings(json.loads(dirs.journal_file.read_text(encoding="utf-8"))):
        _safe(value)


# ---------- submit-queue watch ----------

class _Watched(Exception):
    """The test has seen enough ticks."""


def _ticks(monkeypatch, *, count: int, step: float = 1.0, at: dict | None = None) -> None:
    """A clock for the watcher: each sleep moves it `step` seconds, runs at[tick] and ends the watch after `count`."""
    now, tick = [0.0], [0]

    def sleep(_seconds):
        now[0] += step
        tick[0] += 1
        if tick[0] >= count:
            raise _Watched
        (at or {}).get(tick[0], lambda: None)()

    monkeypatch.setattr(submit_queue, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))


def _watch_setup(tmp_path: Path, monkeypatch, sender) -> tuple[submit_store.SubmitDirs, Path, SimpleNamespace]:
    folder = tmp_path / "exports"
    folder.mkdir()
    for name in ("a", "b", "c"):
        (folder / f"{name}.gcode").write_bytes(f"; {name}\n".encode())
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
    monkeypatch.setattr(cli, "_build_submit_client", lambda _dirs: (dirs, sender))
    monkeypatch.setattr(submit_store.SubmitDirs, "from_base", lambda _base: dirs)
    command = SimpleNamespace(queue_cmd="watch", folder=str(folder), project="", destination="hub", interval=0.01,
                              once=False)
    return dirs, folder, command


def _refusing(hub: MockSubmitHub, name: str, status: int, answer: dict) -> list[str]:
    """Refuse the upload of one file; returns the names an upload was started for."""
    real, started = hub.dispatch, []

    def dispatch(method, path, headers, body):
        if method == "POST" and path == "/api/production/v1/uploads":
            started.append(json.loads(body)["filename"])
            if started[-1] == name:
                return status, answer
        return real(method, path, headers, body)

    hub.dispatch = dispatch
    return started


def _queued_names(dirs: submit_store.SubmitDirs) -> list[str]:
    return sorted(r.filename for r in submit_store.list_records(dirs))


@pytest.mark.parametrize("status,code", [(422, "artifact_rejected"), (400, "bad_file"), (413, "request_too_large")])
@pytest.mark.parametrize("encoding", ENCODINGS)
def test_the_watch_goes_on_after_one_refused_file_and_says_so_once(tmp_path, monkeypatch, encoding, status, code):
    with MockSubmitHub(tmp_path) as hub:
        dirs, folder, command = _watch_setup(tmp_path, monkeypatch, _client_for(hub))
        started = _refusing(hub, "b.gcode", status, {"error": code, "message": HOSTILE})
        _ticks(monkeypatch, count=12, step=100.0,
               at={3: lambda: (folder / "d.gcode").write_bytes(f"; {uuid.uuid4()}\n".encode())})
        out = _output(monkeypatch, encoding)
        with pytest.raises(_Watched):
            cli.cmd_submit_queue(None, command)
    assert _queued_names(dirs) == ["a.gcode", "c.gcode", "d.gcode"]
    assert started.count("b.gcode") == 1  # what the Hub refuses for its content is not sent again
    assert _shown(out, encoding).count(f"b.gcode: not queued: server said {status} {code}: Hub") == 1


def test_the_watch_tries_a_full_quota_again_later_and_says_so_once(tmp_path, monkeypatch):
    said = []
    with MockSubmitHub(tmp_path) as hub:
        sender = _client_for(hub)
        dirs, folder, _command = _watch_setup(tmp_path, monkeypatch, sender)
        started = _refusing(hub, "b.gcode", 429, {"error": "upload_quota"})
        _ticks(monkeypatch, count=10)
        with pytest.raises(_Watched):
            submit_queue.watch_folder(dirs, sender, folder, settle_seconds=0.5, retry_seconds=3.0, say=said.append)
    assert _queued_names(dirs) == ["a.gcode", "c.gcode"]
    assert 1 < started.count("b.gcode") < 5
    assert said == [f"b.gcode: not queued: server said 429 upload_quota: {submit_client.UPLOAD_QUOTA_MSG}"]


def test_a_full_local_queue_does_not_end_the_watch(tmp_path, monkeypatch):
    real, said = submit_store.stage_submission, []

    def stage(dirs, src, **kw):
        if src.name == "b.gcode":
            raise submit_store.QuotaExceeded("the queue is full")
        return real(dirs, src, **kw)

    monkeypatch.setattr(submit_store, "stage_submission", stage)
    with MockSubmitHub(tmp_path) as hub:
        sender = _client_for(hub)
        dirs, folder, _command = _watch_setup(tmp_path, monkeypatch, sender)
        _ticks(monkeypatch, count=4)
        with pytest.raises(_Watched):
            submit_queue.watch_folder(dirs, sender, folder, settle_seconds=0.5, say=said.append)
    assert _queued_names(dirs) == ["a.gcode", "c.gcode"] and said == ["b.gcode: not queued: the queue is full"]


@pytest.mark.parametrize("status", [401, 403])
def test_the_watch_ends_when_the_sign_in_is_lost(tmp_path, monkeypatch, status):
    with MockSubmitHub(tmp_path) as hub:
        dirs, folder, command = _watch_setup(tmp_path, monkeypatch, _client_for(hub))

        def lose():
            hub.dispatch = lambda *_a: (status, {"error": "unauthorized", "message": HOSTILE})
            (folder / "d.gcode").write_bytes(b"; d\n")

        _ticks(monkeypatch, count=12, at={3: lose})
        out = _output(monkeypatch, "cp437")
        assert cli.cmd_submit_queue(None, command) == 1
    assert _queued_names(dirs) == ["a.gcode", "b.gcode", "c.gcode"]
    assert f"Watch stopped: server said {status} unauthorized: Hub" in _shown(out, "cp437")


def test_the_watch_ends_when_the_certificate_changes(tmp_path, monkeypatch):
    def upload_file(*_args, **_kwargs):
        raise client.CertChanged("a" * 64, "b" * 64)

    sender = SimpleNamespace(upload_file=upload_file, account_key=lambda: "a")
    _dirs_, _folder, command = _watch_setup(tmp_path, monkeypatch, sender)
    _ticks(monkeypatch, count=5)
    out = _output(monkeypatch, "utf-8")
    assert cli.cmd_submit_queue(None, command) == 1
    assert "Watch stopped: the Hub's certificate changed" in _shown(out, "utf-8")


# ---------- waits between tries ----------

def _tried_at(tmp_path, monkeypatch, status: int, code: str, *, ticks: int, step: float, takes: float = 0.0):
    """When b.gcode was tried, and what the watch said, for a Hub that always answers it with this refusal."""
    said, tried, now = [], [], [0.0]
    with MockSubmitHub(tmp_path) as hub:
        sender = _client_for(hub)
        dirs, folder, _command = _watch_setup(tmp_path, monkeypatch, sender)
        for name in ("a", "c"):
            (folder / f"{name}.gcode").unlink()
        real = hub.dispatch

        def dispatch(method, path, headers, body):
            if path == "/api/production/v1/uploads":
                tried.append(now[0])
                now[0] += takes
                return status, {"error": code}
            return real(method, path, headers, body)

        hub.dispatch = dispatch
        left = [ticks]

        def sleep(_seconds):
            now[0] += step
            left[0] -= 1
            if not left[0]:
                raise _Watched

        monkeypatch.setattr(submit_queue, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
        with pytest.raises(_Watched):
            submit_queue.watch_folder(dirs, sender, folder, say=said.append)
    return tried, said


def test_the_waits_double_up_to_an_hour_and_end_after_30_tries(tmp_path, monkeypatch):
    tried, said = _tried_at(tmp_path, monkeypatch, 409, "conflict", ticks=1600, step=60.0, takes=100.0)
    gaps = [round(later - earlier - 100.0) for earlier, later in zip(tried, tried[1:])]  # from the end of the try
    assert gaps[:7] == [60, 120, 240, 480, 960, 1920, 3600] and set(gaps[6:]) == {3600}
    assert 86400 <= tried[-1] - tried[0] <= 2 * 86400  # about a day of trying, and none follows
    assert len(tried) == submit_queue.WATCH_GIVE_UP_TRIES
    assert len(said) == 2 and said[1].startswith("b.gcode: still not queued after 30 tries")


def test_a_file_too_large_to_check_in_time_is_tried_again(tmp_path, monkeypatch):
    tried, _said = _tried_at(tmp_path, monkeypatch, 422, "inspection_too_large", ticks=40, step=10.0)
    assert len(tried) > 1


@pytest.mark.parametrize("status,code", [(429, "inspection_busy"), (429, "slow_down"), (422, "invalid_declaration"),
                                         (422, "artifact_rejected"), (409, "upload_closed"),
                                         (503, "inspection_unavailable"), (500, "something_new")])
def test_a_refusal_without_words_gets_pc_syncs_own(tmp_path, status, code):
    with MockSubmitHub(tmp_path) as hub:
        hub.dispatch = lambda *_a: (status, {"error": code})
        with pytest.raises(client.ApiError) as caught:
            _client_for(hub).create_upload(size=1, sha256="0" * 64, filename="a.gcode")
    words = caught.value.message
    assert words == submit_client.REFUSAL_WORDS.get(code, submit_client.NO_WORDS) and words
    assert words != submit_client.UPLOAD_QUOTA_MSG


# ---------- names, and answers of a wrong shape ----------

@pytest.mark.parametrize("name", ["\U0001f468\u200d\U0001f469\u200d\U0001f467 shop", "A\u00a0B", "two  spaces",
                                  "Werk\u00adstatt"])
def test_an_honest_name_is_kept(name):
    assert client.hub_text(name) == client.shown_name(name) == name


@pytest.mark.parametrize("name", ["", "\u200b", " \u00a0 ", "\x07\u202e"])
def test_a_name_with_nothing_to_see_is_said_to_be_none(name):
    assert client.shown_name(name) == client.NO_NAME


def _answers(tmp_path, paths_, monkeypatch, replace: dict):  # noqa: F811
    """`pair` against a Hub that answers some paths with something else."""
    def respond(m, p, b):
        return (200, "application/json", json.dumps(replace[p]).encode()) if p in replace else _respond(m, p, b)

    cert, key, fp = make_cert(tmp_path / "cert")
    out = _output(monkeypatch, "utf-8")
    with TlsServer(cert, key, respond=respond) as server:
        server.fp = fp
        code = _main(paths_, "pair", stdin=_link(server) + "\n")
    return code, _shown(out, "utf-8")


@pytest.mark.parametrize("path,answer", [("/api/info", [1]), ("/api/info", "text"), ("/api/sync/state", [1]),
                                         ("/api/sync/state", 5)])
def test_pairing_with_an_answer_of_a_wrong_shape_ends_in_a_line(tmp_path, paths, monkeypatch, path, answer):  # noqa: F811
    code, text = _answers(tmp_path, paths, monkeypatch, {path: answer})
    assert code == 1 and "the Hub's answer is not an object" in text and "Traceback" not in text


@pytest.mark.parametrize("enterprise", ["yes", 5, ["a"]])
def test_an_enterprise_entry_that_is_no_object_is_ignored(tmp_path, paths, monkeypatch, enterprise):  # noqa: F811
    code, _text = _answers(tmp_path, paths, monkeypatch,
                           {"/api/info": {"name": "Hub", "api": 1, "enterprise": enterprise}})
    assert code == 0


def test_sign_in_methods_that_are_no_list_are_none(tmp_path):
    cert, key, fp = make_cert(tmp_path / "cert")
    answer = {"name": "Hub", "api": 1, "enterprise": {"enabled": True, "methods": 5}}
    with TlsServer(cert, key, respond=lambda m, p, b: (200, "application/json", answer)) as s:
        assert client.Client({"host": s.host, "port": s.port, "fp": fp}, None, timeout=20).enterprise_info()["methods"] == []


@pytest.mark.parametrize("token", ["a\r\nb", "a b", pytest.param("x" * 600, id="long"), "abc\n"])
def test_a_sign_in_token_no_request_can_carry_is_refused(tmp_path, token):
    with pytest.raises(client.ApiError) as caught:
        client._complete_session({"token": token})
    assert "cannot be used" in caught.value.message
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    store.save_user_session(dirs, {"token": token})  # as an older version kept it
    assert store.load_user_session(dirs) is None


@pytest.mark.parametrize("offset", ["x", [1], {"a": 1}, -5, 10**9, None, True])
def test_an_upload_position_of_a_wrong_shape_does_not_end_the_watch(tmp_path, monkeypatch, offset):
    with MockSubmitHub(tmp_path) as hub:
        sender = _client_for(hub)
        dirs, folder, _command = _watch_setup(tmp_path, monkeypatch, sender)
        real, said = hub.dispatch, []

        def dispatch(method, path, headers, body):
            answer = real(method, path, headers, body)
            if path == "/api/production/v1/uploads" and json.loads(body)["filename"] == "b.gcode":
                return 201, {"upload_id": "abc", "offset": offset}
            return answer

        hub.dispatch = dispatch
        _ticks(monkeypatch, count=4)
        with pytest.raises(_Watched):
            submit_queue.watch_folder(dirs, sender, folder, say=said.append)
    assert _queued_names(dirs) == ["a.gcode", "c.gcode"]
    assert len(said) == 1 and "upload position that cannot be used" in said[0]


@pytest.mark.parametrize("how", ["folder", "held"])
def test_an_uploads_file_in_the_way_sends_nothing_and_the_watch_goes_on(tmp_path, monkeypatch, how):
    if how == "held" and sys.platform != "win32":
        pytest.skip("only Windows refuses to replace a file another program has open")
    said: list[str] = []
    with MockSubmitHub(tmp_path) as hub:
        sender = _client_for(hub)
        dirs, folder, _command = _watch_setup(tmp_path, monkeypatch, sender)
        dirs.ensure()
        path = dirs.queue_dir / submit_store.UPLOADS_FILE
        if how == "folder":
            path.mkdir()
        else:
            path.write_text("[]", encoding="utf-8")
        holder = open(path, "rb") if how == "held" else None

        def clear() -> None:  # in the same run of the watch: the trouble goes, nothing has been sent till then
            assert hub.requests == [] and len(said) == 1 and submit_store.UPLOADS_FILE in said[0], said
            if holder:
                holder.close()
            else:
                path.rmdir()

        _ticks(monkeypatch, count=12, step=100.0, at={4: clear})
        try:
            with pytest.raises(_Watched):
                submit_queue.watch_folder(dirs, sender, folder, say=said.append)
        finally:
            if holder:
                holder.close()
    assert _queued_names(dirs) == ["a.gcode", "b.gcode", "c.gcode"] and len(said) == 1


def test_a_second_watch_of_the_same_folder_and_pairing_says_so_and_ends(tmp_path):
    said: list[str] = []
    with MockSubmitHub(tmp_path) as hub:
        sender = _client_for(hub)
        dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
        with submit_store.watch_lock(dirs, tmp_path, sender.account_key()):
            with pytest.raises(submit_queue.WatchNotStarted, match="already running"):
                submit_queue.watch_folder(dirs, sender, tmp_path, max_ticks=1, say=said.append)
        submit_queue.watch_folder(dirs, sender, tmp_path, max_ticks=1, say=said.append)
    assert said == []


def test_retry_with_an_issue_date_that_is_none_ends_in_a_status(tmp_path):
    artifact = tmp_path / "part.gcode"
    artifact.write_bytes(b"G28\n")
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
    queued = submit_queue.enqueue(dirs, None, artifact, context={
        "admission_context_id": "c", "admission_epoch": "e", "idempotency_key": "k", "context_issued_at": "soon"})
    done = submit_queue.process_item(dirs, None, queued.queue_id)
    assert (done.status, done.last_error) == ("reconciliation_required", "context_date_unreadable")


def test_no_word_of_another_pairing_when_this_one_owns_the_sync(tmp_path, paths, monkeypatch):  # noqa: F811
    state = {**_respond("GET", "/api/sync/state", b"")[2], "you": "dev" + HOSTILE, "owner": "dev" + HOSTILE}
    code, text = _answers(tmp_path, paths, monkeypatch, {"/api/sync/state": state})
    assert code == 0 and "Another pairing owns" not in text
