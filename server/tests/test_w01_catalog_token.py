"""F107: the daily catalog update has no master key. The Hub opens the stored GitHub token for it and records its events.

The job is imitated by taking the master key away from every thread but the Hub's socket threads (`hub-job`); the token
is asked for by a local https source. What only an installed Hub shows (the units' own credentials and accounts) is not
covered here."""
from __future__ import annotations

import http.server
import errno
import logging
import os
import shutil
import socket
import ssl
import stat
import tempfile
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anyio
import pytest
import uvicorn
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from test_library import BUNDLED, FIXTURE, _next, reindex

from spoolwarden import audit_read, cli, config, datastore_mode, event_sink, events, hub_jobs, library, moved_store
from spoolwarden import pairing, release
from spoolwarden.cli import cmd_catalog_presets, context, event_handover
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store.repos import intake_state_c

pytestmark = pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="the Hub's job socket is Linux only")  # these need the socket

TOKEN = "ghp_F107secretF107secret"     # what the private source wants; must never show up anywhere else


class Source:
    """An https library source: `private` answers only the right token; `seen` is every request's Authorization."""

    def __init__(self, root: Path, tls: Path):
        self.private, self.redirect, self.seen = True, None, []
        source = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                source.seen.append(self.headers.get("Authorization"))
                if source.redirect:
                    self.send_response(302)
                    self.send_header("Location", source.redirect + self.path.lstrip("/"))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if source.private and self.headers.get("Authorization") != "Bearer " + TOKEN:
                    self.send_error(404)
                    return
                super().do_GET()

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), lambda *a: Handler(*a, directory=str(root)))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(tls / "cert.pem", tls / "key.pem")
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"https://localhost:{self.httpd.server_address[1]}/"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


async def _no_app(scope, receive, send):
    """A server with nothing to serve: only its start and stop are looked at."""


@pytest.fixture
def tls(tmp_path, monkeypatch):
    folder = tmp_path / "tls"
    folder.mkdir()
    pairing.make_cert("localhost", ["127.0.0.1"], folder)
    monkeypatch.setenv("SSL_CERT_FILE", str(folder / "cert.pem"))
    return folder


@pytest.fixture
def sources(tmp_path, tls, monkeypatch):
    root = tmp_path / "served"
    shutil.copytree(FIXTURE, root)
    reindex(root, _next())
    first, other = Source(root, tls), Source(root, tls)
    other.private = False
    # the first stands for api.github.com: the token goes to it and to no other
    host = first.url
    monkeypatch.setattr(release, "_host_ok_for_token", lambda url: url.startswith(host))
    yield first, other
    first.close()
    other.close()


@pytest.fixture
def place(tmp_path, monkeypatch, sources, no_library):
    for name in ("etc", "state"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(library, "BUNDLED", BUNDLED)
    monkeypatch.setattr(library, "DEFAULT_LIBRARY_URL", sources[0].url)
    monkeypatch.setattr(cmd_catalog_presets, "_request_rebuild", lambda why: None)
    folder = tempfile.mkdtemp(prefix="hj-")        # a socket's path has about 100 characters at most
    monkeypatch.setattr(hub_jobs, "SOCKET", os.path.join(folder, "jobs.sock"))
    monkeypatch.setattr(hub_jobs, "START_WAIT", 0)           # a stopped Hub is not waited for
    yield tmp_path
    shutil.rmtree(folder, ignore_errors=True)


def no_key_here(monkeypatch, *, hub_too: bool = False) -> None:
    """The catalog unit: no master key. The Hub's own threads keep it unless `hub_too`."""
    real = secrets_store._load_or_create_kek      # the key as the fixture gave it

    def kek(**kw):
        if not hub_too and threading.current_thread().name == "hub-job":
            return real(**kw)
        raise secrets_store.SecretsError("no key was given to this unit")

    monkeypatch.setattr(secrets_store, "_load_or_create_kek", kek)


def store_token(value: str = TOKEN) -> None:
    """As root stores it (`catalog token`): only the helper's role may add a sealed secret."""
    with moved_store.write(process="helper") as tx:
        intake_state_c.set_secret(tx, "S26", value)


@pytest.fixture
def pg(moved_pg, place):  # noqa: F811
    config.save({"modules": {"library": True}})
    return place


@pytest.fixture
def hub(pg):
    server = hub_jobs.start()
    assert server is not None
    yield server
    server.stop()


def recorded() -> list[dict]:
    got = events.read(since=0, limit=events.LIMIT_MAX, audit=audit_read.decide({"role": "administrator"}))["events"]
    return [e for e in got if e["kind"] == "catalog.changed"]


def run_job(monkeypatch, capsys, *args) -> tuple[int, str]:
    """`library update` as the unit runs it: the service user with systemd, so events are handed over."""
    monkeypatch.setattr(context, "_is_root", lambda: False)
    monkeypatch.setattr(context, "_no_systemd", lambda: False)
    monkeypatch.setattr(context, "_server_api", lambda: pytest.fail("the job tried to pair"))
    before = event_sink.sink()
    rc = cli.main(["library", "update", *args])
    assert event_sink.sink() is before
    out = capsys.readouterr()
    return rc, " ".join((out.out + " " + out.err).split())


def assert_token_nowhere(*texts: str) -> None:
    for text in texts:
        assert TOKEN not in text


# ---------- the job asks the Hub ----------

def test_the_daily_job_opens_the_token_through_the_hub_and_its_events_arrive(monkeypatch, capsys, caplog, hub, sources):
    caplog.set_level(logging.DEBUG)
    store_token()
    no_key_here(monkeypatch)
    rc, said = run_job(monkeypatch, capsys, "--scheduled")
    assert rc == 0 and "Installed" in said, said
    assert "not recorded" not in said and "not used" not in said
    assert "Bearer " + TOKEN in sources[0].seen
    got = recorded()
    assert [e["data"]["what"] for e in got] == ["updated"]
    assert got[0]["actor"]["name"] == "command line (scheduled)"
    assert_token_nowhere(said, caplog.text, str(got))


def test_a_token_moved_to_the_database_no_longer_meets_the_old_file_s_guard(hub, sources):
    """Root, the page and the wrapper's command line have the key: they open it themselves, the Hub is not asked."""
    store_token()
    hub.stop()
    r = library.update()
    assert r.error is None and r.changed, r.error
    assert r.note is None or "not used" not in r.note


# ---------- the Hub stopped, without its key, or unable ----------

def test_hub_stopped_a_private_source_says_the_true_reason(monkeypatch, pg):
    store_token()
    no_key_here(monkeypatch)
    r = library.update()
    assert r.error and r.http_status == 404
    assert "the Hub, which opens it, could not be reached" in r.error
    assert_token_nowhere(r.error)


def test_hub_stopped_a_public_source_still_updates_and_says_why_the_token_was_not_used(monkeypatch, pg, sources):
    store_token()
    sources[0].private = False
    no_key_here(monkeypatch)
    r = library.update()
    assert r.error is None and r.changed
    assert "could not be reached" in r.note
    assert set(sources[0].seen) == {None}


def test_hub_stopped_the_events_are_said_to_be_lost(monkeypatch, capsys, pg, sources):
    sources[0].private = False
    no_key_here(monkeypatch)
    monkeypatch.setattr(context, "_is_root", lambda: False)
    monkeypatch.setattr(context, "_no_systemd", lambda: False)
    monkeypatch.setattr(context, "_server_api", lambda: None)       # nothing answers on the port either
    assert cli.main(["library", "update"]) == 0
    err = " ".join(capsys.readouterr().err.split())
    assert "were not recorded: the Hub is not running or does not answer" in err


def test_the_hub_without_its_key_says_so(monkeypatch, hub):
    store_token()
    no_key_here(monkeypatch, hub_too=True)
    r = library.update()
    assert r.error and "the Hub has no key to open it" in r.error


def test_a_token_that_does_not_open_is_said(monkeypatch, hub):
    store_token()
    monkeypatch.setattr(library, "stored_token", lambda: (_ for _ in ()).throw(ValueError("bad tag")))
    r = library.update()
    assert r.error and "cannot be opened: set it again" in r.error


def test_the_hub_that_cannot_read_the_database_says_so(monkeypatch, pg):
    def stored():
        if threading.current_thread().name == "hub-job":
            raise OSError("no database")
        raise ValueError("no key")

    monkeypatch.setattr(library, "stored_token", stored)
    monkeypatch.setattr(library, "key_here", lambda: False)
    server = hub_jobs.start()
    try:
        with pytest.raises(library.LibraryError, match="could not read it from the database"):
            library._token()
    finally:
        server.stop()


# ---------- no token, a wrong token, a redirect ----------

def test_no_token_asks_nobody(monkeypatch, pg, sources):
    sources[0].private = False
    no_key_here(monkeypatch)
    monkeypatch.setattr(hub_jobs, "ask", lambda m: pytest.fail("the Hub was asked"))
    r = library.update()
    assert r.error is None and r.changed and (r.note is None or "not used" not in r.note)


def test_a_wrong_token_fails_without_showing_it(monkeypatch, caplog, hub, sources):
    wrong = "ghp_wrongwrongwrong"
    store_token(wrong)
    no_key_here(monkeypatch)
    r = library.update()
    assert r.error and r.http_status == 404 and wrong not in r.error and wrong not in caplog.text
    assert "Bearer " + wrong in sources[0].seen


def test_a_redirect_to_another_host_does_not_get_the_token(monkeypatch, hub, sources):
    first, other = sources
    store_token()
    no_key_here(monkeypatch)
    first.redirect = other.url
    r = library.update()
    assert r.error is None and r.changed, r.error
    assert "Bearer " + TOKEN in first.seen
    assert other.seen and set(other.seen) == {None}


# ---------- the file modes ----------

@pytest.mark.parametrize("mode", [datastore_mode.HOME, datastore_mode.LEGACY_SPLIT])
def test_the_file_modes_read_the_file_and_never_ask(monkeypatch, place, sources, mode):
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(mode))
    monkeypatch.setattr(hub_jobs, "ask", lambda m: pytest.fail("the Hub was asked"))
    (place / "etc" / "github_token").write_text(TOKEN + "\n", encoding="utf-8")
    r = library.update()
    assert r.error is None and r.changed, r.error


# ---------- the socket gives nothing else ----------

def test_the_socket_is_the_account_s_own_and_goes_with_the_hub(hub):
    assert stat.S_IMODE(os.stat(hub_jobs.SOCKET).st_mode) == 0o600
    hub.stop()
    assert not os.path.exists(hub_jobs.SOCKET)
    with pytest.raises(hub_jobs.Unreachable):
        hub_jobs.ask({"op": "token"})


def test_a_killed_hub_s_socket_is_replaced(pg):
    Path(hub_jobs.SOCKET).write_bytes(b"")
    server = hub_jobs.start()
    try:
        assert hub_jobs.ask({"op": "token"}) == {"ok": True, "token": None}
    finally:
        server.stop()


def test_another_account_gets_no_answer(monkeypatch, hub):
    store_token()
    me = os.geteuid()
    if me == 0:
        pytest.skip("root is let in")
    monkeypatch.setattr(os, "geteuid", lambda: me + 1)
    with pytest.raises(hub_jobs.Unreachable):
        hub_jobs.ask({"op": "token"})


@pytest.mark.parametrize("request_", [
    {"op": "secret", "code": "S08"}, {"op": "events", "events": []}, {"op": "events"}, {},
    {"op": "events", "events": [{"kind": "settings.changed", "at": "2026-12-01T00:00:00Z", "data": {"what": "updated"}}]},
    {"op": "events", "events": [{"kind": "catalog.changed", "at": "2026-12-01T00:00:00Z", "data": {"what": "other"}}]},
    {"op": "events", "events": [{"kind": "catalog.changed", "at": "2099-01-01T00:00:00Z", "data": {"what": "updated"}}]},
    {"op": "events", "events": [{"kind": "catalog.changed", "at": "x", "data": {"what": "updated"}}]},
])
def test_nothing_else_is_served(hub, request_):
    store_token()
    reply = hub_jobs.ask(request_)
    assert reply["ok"] is False and TOKEN not in str(reply)
    assert recorded() == []


@pytest.mark.parametrize("data, ahead, why", [
    ({"what": "other"}, -1, "only catalog events are taken"),
    ({"what": "updated", "kind": "x"}, -1, "only catalog events are taken"),
    ({"what": "updated"}, 1, "an event is dated ahead"),       # an hour: the store itself would still take it
])
def test_the_hub_itself_refuses_what_a_catalog_run_does_not_say(hub, data, ahead, why):
    at = (datetime.now(timezone.utc) + timedelta(hours=ahead)).isoformat()
    reply = hub_jobs.ask({"op": "events", "events": [{"kind": "catalog.changed", "at": at, "data": data}]})
    assert reply == {"ok": False, "why": why}


def test_the_hub_opens_the_socket_once_it_listens(pg):
    from spoolwarden import __main__ as hub_main

    seen = types.SimpleNamespace(up=False)      # whether the socket answered while the Hub listened
    server = hub_main._Server(uvicorn.Config(_no_app, host="127.0.0.1", port=0, lifespan="off"), lambda: None)

    async def run():
        server.config.load()
        server.lifespan = server.config.lifespan_class(server.config)
        await server.startup()
        seen.up = hub_jobs.ask({"op": "token"})["ok"]
        await server.shutdown()

    anyio.run(run)
    assert seen.up and not os.path.exists(hub_jobs.SOCKET)


def test_a_hub_whose_port_is_taken_leaves_the_running_hub_s_socket(pg):
    from spoolwarden import __main__ as hub_main

    running = hub_jobs.start()
    made = os.stat(hub_jobs.SOCKET).st_ino
    try:
        with socket.create_server(("127.0.0.1", 0)) as taken, pytest.raises(SystemExit):
            hub_main.serve(_no_app, types.SimpleNamespace(begin_stop=lambda: None), host="127.0.0.1",
                           port=taken.getsockname()[1], lifespan="off")
        assert os.stat(hub_jobs.SOCKET).st_ino == made
        assert hub_jobs.ask({"op": "token"})["ok"] is True
    finally:
        running.stop()


def test_a_hub_that_stops_removes_only_its_own_socket(pg):
    first = hub_jobs.start()
    second = hub_jobs.start()
    try:
        first.stop()
        assert hub_jobs.ask({"op": "token"})["ok"] is True
    finally:
        second.stop()
    assert not os.path.exists(hub_jobs.SOCKET)


class _OutOfDescriptors:
    """The listening socket of a Hub that has no descriptor left for the first two callers."""

    def __init__(self, sock):
        self.sock, self.failures = sock, 2

    def accept(self):
        if self.failures:
            self.failures -= 1
            raise OSError(errno.EMFILE, "Too many open files")
        return self.sock.accept()

    def close(self):
        self.sock.close()


def test_the_listener_goes_on_after_it_could_not_take_a_caller(monkeypatch, pg):
    monkeypatch.setattr(hub_jobs, "ACCEPT_RETRY", 0.05)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(hub_jobs.SOCKET)
    sock.listen(8)
    sock.settimeout(0.5)
    server = hub_jobs.Server(_OutOfDescriptors(sock), Path(hub_jobs.SOCKET))
    try:
        assert hub_jobs.ask({"op": "token"}) == {"ok": True, "token": None}
    finally:
        server.stop()


def test_only_so_many_callers_are_served_at_once(monkeypatch, pg):
    monkeypatch.setattr(hub_jobs, "CALLERS_LIMIT", 2)
    server = hub_jobs.start()
    idle = [socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) for _ in range(3)]
    try:
        for s in idle:
            s.settimeout(3)             # less than the Hub waits for a caller's line
            s.connect(hub_jobs.SOCKET)
        assert idle[2].recv(1) == b""   # closed at once; the first two are still waited for
    finally:
        for s in idle:
            s.close()
        server.stop()


@pytest.fixture
def hung(place):
    """A Hub that takes a connection and never answers: the socket listens, nothing accepts."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(hub_jobs.SOCKET)
    sock.listen(8)
    yield sock
    sock.close()


def test_a_hung_hub_is_not_said_to_have_lost_the_events(monkeypatch, capsys, hung):
    monkeypatch.setattr(hub_jobs, "CLIENT_TIMEOUT", 0.2)
    monkeypatch.setattr(datastore_mode, "read_mode",
                        lambda: types.SimpleNamespace(mode=datastore_mode.ENTERPRISE_PG))
    monkeypatch.setattr(library, "key_here", lambda: False)
    sink = event_handover.HandoverSink()
    sink.items.append({"kind": "catalog.changed", "at": "2026-12-01T00:00:00Z", "data": {"what": "updated"}})
    event_handover.finish(sink, lambda: pytest.fail("the Hub has the entries: they are not posted again"))
    err = " ".join(capsys.readouterr().err.split())
    assert "may or may not be recorded" in err and "were not recorded" not in err


def test_a_run_before_the_hub_listens_waits_for_it(monkeypatch, place):
    monkeypatch.setattr(hub_jobs, "START_WAIT", 20)
    monkeypatch.setattr(hub_jobs, "START_RETRY", 0.05)
    started = []

    def start_late():
        started.append(hub_jobs.start())

    later = threading.Timer(0.5, start_late)
    later.start()
    try:
        assert hub_jobs.ask_once_up({"op": "other"}) == {"ok": False, "why": "bad request"}
    finally:
        later.join()
        started[0].stop()


def test_the_job_s_unit_starts_after_the_hub_s():
    unit = Path(__file__).resolve().parents[2] / "install" / "systemd" / "filament-kit-library.service"
    after = [word for line in unit.read_text(encoding="utf-8").splitlines() if line.startswith("After=")
             for word in line[len("After="):].split()]
    assert "filament-kit.service" in after


def test_json_nested_too_deep_is_noted_without_a_trace(hub, caplog):
    deep = 100_000
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        s.connect(hub_jobs.SOCKET)
        s.sendall(b"[" * deep + b"]" * deep + b"\n")
        assert s.recv(1) == b""
    assert "request was not served: RecursionError" in caplog.text


@pytest.mark.parametrize("text", ["1.2\nforged line", "1.2\x1b[2J", "1\u2028"])
def test_a_version_with_control_characters_is_not_taken(hub, text):
    reply = hub_jobs.ask({"op": "events", "events": [
        {"kind": "catalog.changed", "at": "2026-12-01T00:00:00Z", "data": {"what": "updated", "version": text}}]})
    assert reply == {"ok": False, "why": "only catalog events are taken"}
    assert recorded() == []

