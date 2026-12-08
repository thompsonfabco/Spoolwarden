"""bridge.klipper.moonraker: the HTTP client and the websocket subscriber, against FakeMoonraker."""
import http.server
import json
import threading
import time

import pytest

from spoolwarden.bridge.klipper import moonraker as mr


def _client(fake, **kw):
    return mr.Moonraker(fake.host, fake.port, **kw)


def wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_info_objects_and_query(moonraker):
    c = _client(moonraker)
    assert c.info()["state"] == "ready"
    assert "print_stats" in c.objects()
    st = c.query({"print_stats": ["state"], "toolhead": None, "nope": None})
    assert st == {"print_stats": {"state": "standby"}, "toolhead": {"extruder": "extruder"}}


def test_gcode_ok_and_spool(moonraker):
    c = _client(moonraker)
    c.gcode("SET_ACTIVE_SPOOL ID=7")
    assert moonraker.gcode_log == ["SET_ACTIVE_SPOOL ID=7"]
    assert c.spool_id() == 7


def test_gcode_error_message(moonraker):
    moonraker.gcode_errors["FOO"] = "Unknown command:\"FOO\""
    with pytest.raises(mr.GcodeError) as e:
        _client(moonraker).gcode("FOO")
    assert "Unknown command" in str(e.value)


def test_unauthorized(moonraker):
    moonraker.api_key = "s3cret"
    with pytest.raises(mr.Unauthorized):
        _client(moonraker).info()


def test_api_key_header_sent(moonraker):
    moonraker.api_key = "s3cret"
    assert _client(moonraker, api_key="s3cret").info()["state"] == "ready"


def test_offline():
    with pytest.raises(mr.Offline):
        mr.Moonraker("127.0.0.1", 9, timeout=0.5).info()


def test_a_reply_cut_off_is_offline_not_a_raw_exception():
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()

    def serve():
        conn, _ = srv.accept()
        conn.recv(4096)
        conn.sendall(b"garbage\r\n\r\n")        # not a status line: BadStatusLine, as when Moonraker restarts mid-reply
        conn.close()
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        with pytest.raises(mr.Offline):
            mr.Moonraker("127.0.0.1", srv.getsockname()[1], timeout=3).info()
    finally:
        srv.close()
        t.join(5)


def test_print_actions_history_db_webcams(moonraker):
    c = _client(moonraker)
    c.print_action("pause")
    assert moonraker.actions == ["pause"]
    with pytest.raises(ValueError):
        c.print_action("explode")
    moonraker.history = [{"job_id": "2"}, {"job_id": "1"}]
    assert c.history_last() == {"job_id": "2"}
    assert c.db_get("lane_data") is None
    c.db_post("lane_data", "lane0", {"lane": "0"})
    assert c.db_get("lane_data") == {"lane0": {"lane": "0"}}
    assert c.db_namespaces() == ["lane_data"]
    moonraker.webcams = [{"name": "cam", "enabled": True, "stream_url": "/webcam/?action=stream"}]
    assert c.webcams()[0]["name"] == "cam"
    assert c.server_config()["spoolman"]["server"].endswith(":7912")
    assert c.spoolman_status()["spoolman_connected"] is True


def test_subscriber_gets_status_events_and_reconnects(moonraker):
    got, events = [], []
    sub = mr.Subscriber(_client(moonraker), {"print_stats": None}, got.append,
                        lambda name, params: events.append(name), backoff=(0.1, 0.5))
    sub.start()
    try:
        assert wait_for(lambda: got and got[0] == {"print_stats": {"state": "standby", "filename": "", "info": {}}})
        assert wait_for(lambda: moonraker._subs)
        moonraker.push({"print_stats": {"state": "printing"}})
        assert wait_for(lambda: {"print_stats": {"state": "printing"}} in got)
        moonraker.set_spool(5)
        assert wait_for(lambda: "notify_active_spool_set" in events)
        n = len(got)
        moonraker.drop()
        assert wait_for(lambda: len(got) > n, 5)          # a fresh snapshot after the reconnect
        assert sub.connected
    finally:
        sub.stop()
    assert not sub.connected


def test_subscriber_resubscribes_on_klippy_ready(moonraker):
    got = []
    sub = mr.Subscriber(_client(moonraker), {"print_stats": None}, got.append, lambda *a: None, backoff=(0.1, 0.5))
    sub.start()
    try:
        assert wait_for(lambda: len(got) == 1)
        moonraker.event("notify_klippy_ready")
        assert wait_for(lambda: len(got) == 2)
    finally:
        sub.stop()


def _capture_tool():
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location(
        "capture_klipper", pathlib.Path(__file__).parents[2] / "tools" / "capture_klipper.py")
    cap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cap)
    return cap


def test_capture_strips_secrets(moonraker, tmp_path):
    cap = _capture_tool()
    moonraker.server_config = {"spoolman": {"server": "http://x"}, "authorization": {"api_key": "abc"},
                               "notifier": {"token": "t"}}
    moonraker.history = [{"job_id": "1", "filename": "a.gcode"}]
    assert cap.main(["--host", moonraker.host, "--port", str(moonraker.port), "--out", str(tmp_path)]) == 0
    names = sorted(p.name for p in tmp_path.iterdir())
    for want in ("objects.json", "info.json", "server_info.json", "status.json", "webcams.json", "history.json",
                 "spoolman_status.json", "db_namespaces.json", "server_config.json"):
        assert want in names
    blob = "".join(p.read_text() for p in tmp_path.iterdir())
    assert "abc" not in blob and '"t"' not in blob
    assert json.loads((tmp_path / "status.json").read_text())["print_stats"]["state"] == "standby"


def _capture_with_private_values(moonraker, tmp_path, *extra):
    cap = _capture_tool()
    moonraker.hostname = "voron-lab"
    moonraker.webcams = [{"name": "cam", "stream_url": "http://cam-lab.example.net:8080/webcam/?action=stream",
                          "snapshot_url": "http://198.51.100.20/snap", "icon": "/webcam/icon"}]
    moonraker.server_config = {"spoolman": {"server": "http://198.51.100.7:7912"},
                               "files": {"path": "/home/tester/printer_data/gcodes", "alt": r"C:\Users\Tester\gc"}}
    assert cap.main(["--host", moonraker.host, "--port", str(moonraker.port), "--out", str(tmp_path), *extra]) == 0
    return "".join(p.read_text() for p in tmp_path.iterdir())


def test_capture_scrubs_host_name_addresses_urls_and_user_paths(moonraker, tmp_path):
    blob = _capture_with_private_values(moonraker, tmp_path)
    for private in ("voron-lab", "cam-lab", "198.51.100", "tester", "Tester", moonraker.host):
        assert private not in blob
    assert "printer.example" in blob and "/webcam/?action=stream" in blob and "/home/user/printer_data" in blob
    assert json.loads((tmp_path / "info.json").read_text())["hostname"] == "printer.example"


def test_capture_scrubs_bare_ipv6_local_names_and_dict_keys():
    cap = _capture_tool()
    got = cap.scrub({"trusted_clients": ["fe80::1/64", "2001:db8:aaaa::5", "10:30:45 v1.2"],
                     "cors_domains": ["mainsail.lab-home.arpa", "*.cam-box.lan"],
                     "webcam cam-box.local": {"service": "mjpegstreamer"}, "spoolman box-7.lan": 1}, "other.test")
    assert got["trusted_clients"] == ["2001:db8::1/64", "2001:db8::1", "10:30:45 v1.2"]
    assert got["cors_domains"] == ["printer.example", "*.printer.example"]
    assert set(got) == {"trusted_clients", "cors_domains", "webcam printer.example", "spoolman printer.example"}
    assert cap.scrub({"webcam cam-box.local": 1}, None, addresses=False) == {"webcam cam-box.local": 1}
    assert cap.scrub_text("PID_CALIBRATE http://pi:7125 pi.local", host="pi") == (
        "PID_CALIBRATE http://printer.example:7125 printer.example"
    )


def test_capture_keep_addresses_leaves_them(moonraker, tmp_path):
    blob = _capture_with_private_values(moonraker, tmp_path, "--keep-addresses")
    assert "voron-lab" in blob and "cam-lab" in blob and "/home/tester/" in blob


# ---------- redirects are refused: the API key must never follow one, to the same host or another ----------

class _Redirects:
    """A server that answers everything but /elsewhere with a redirect to `location`; `hits` holds the X-Api-Key of
    each request that reached /elsewhere, `seen` counts the redirects it gave."""

    def __init__(self, code=302, location="/elsewhere"):
        rec = self
        self.hits, self.seen = [], 0

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"       # websockets refuses an HTTP/1.0 answer before it looks at a redirect

            def _go(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/elsewhere":
                    rec.hits.append(self.headers.get("X-Api-Key"))
                    body = b'{"result": {"spool_id": 7, "state": "ready"}}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                rec.seen += 1
                self.send_response(code)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = _go

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def redirects():
    made = []

    def make(**kw):
        made.append(_Redirects(**kw))
        return made[-1]
    yield make
    for r in made:
        r.close()


def _pair(redirects, where, code=302, scheme="http"):
    """(the server the client talks to, the server that must never hear from it)."""
    if where == "same host":
        first = redirects(code=code)
        return first, first
    other = redirects()
    return redirects(code=code, location=f"{scheme}://localhost:{other.port}/elsewhere"), other


@pytest.mark.parametrize("where", ["same host", "cross host"])
@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_http_refuses_a_redirect_and_keeps_the_key(redirects, where, code):
    first, target = _pair(redirects, where, code)
    c = mr.Moonraker("127.0.0.1", first.port, api_key="PROBE-KEY", timeout=3)
    with pytest.raises(mr.MoonrakerError, match=f"127.0.0.1:{first.port}.*redirect.*{code}") as e:
        c.spool_id()
    assert "PROBE-KEY" not in str(e.value) and "elsewhere" not in str(e.value)
    assert first.seen == 1 and target.hits == []


@pytest.mark.parametrize("where", ["same host", "cross host"])
@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_gcode_redirect_is_an_error_not_a_false_success(redirects, where, code):
    """A POST on 301/302/303 used to become a bodiless GET and return as if the gcode had run."""
    first, target = _pair(redirects, where, code)
    with pytest.raises(mr.MoonrakerError, match="redirect"):
        mr.Moonraker("127.0.0.1", first.port, api_key="PROBE-KEY", timeout=3).gcode("G28")
    assert target.hits == []


@pytest.mark.parametrize("where", ["same host", "cross host"])
@pytest.mark.parametrize("code", [302, 307])
def test_websocket_refuses_a_redirect_and_keeps_the_key(redirects, where, code):
    first, target = _pair(redirects, where, code, scheme="ws")
    c = mr.Moonraker("127.0.0.1", first.port, api_key="PROBE-KEY", timeout=3)
    sub = mr.Subscriber(c, {}, lambda s: None, lambda n, p: None, backoff=(0.05, 0.1)).start()
    try:
        assert wait_for(lambda: first.seen >= 3)       # it kept trying, and each try stopped at the redirect
        assert sub.connected is False and target.hits == []
    finally:
        sub.stop()


def test_capture_tool_refuses_a_redirect_and_keeps_the_key(redirects, tmp_path, monkeypatch):
    other = redirects()
    first = redirects(location=f"http://localhost:{other.port}/elsewhere")
    monkeypatch.setenv("FK_MOONRAKER_KEY", "PROBE-KEY")
    assert _capture_tool().main(["--host", "127.0.0.1", "--port", str(first.port), "--out", str(tmp_path)]) == 1
    assert first.seen == 1 and other.hits == []


def test_websocket_on_its_own_socket_still_works(moonraker):
    """The socket the subscriber opens itself: subscribes, stays open past the connect timeout, stops cleanly."""
    got = []
    c = _client(moonraker, timeout=0.3)
    sub = mr.Subscriber(c, {"print_stats": None}, got.append, lambda n, p: None, backoff=(0.05, 0.1)).start()
    try:
        assert wait_for(lambda: sub.connected)
        time.sleep(0.8)     # a timeout left on the socket would have dropped this idle connection by now
        assert sub.connected
        moonraker.push({"print_stats": {"state": "printing"}})
        assert wait_for(lambda: any((d.get("print_stats") or {}).get("state") == "printing" for d in got))
    finally:
        sub.stop()


def test_the_subscriber_counts_its_drops(moonraker):
    sub = mr.Subscriber(_client(moonraker), {"print_stats": None}, lambda s: None, lambda n, p: None,
                        backoff=(0.05, 0.1)).start()
    try:
        assert wait_for(lambda: sub.connected) and sub.drops == 0
        moonraker.drop()
        assert wait_for(lambda: sub.drops == 1 and sub.connected)
    finally:
        sub.stop()


def test_a_refused_subscribe_reads_as_klipper_disconnected(moonraker):
    """Moonraker answers 503 while Klipper's host is away, and the event saying so went before the socket came up."""
    moonraker.subscribe_refused = True
    got, events = [], []
    sub = mr.Subscriber(_client(moonraker), {"print_stats": None}, got.append,
                        lambda name, params: events.append(name), backoff=(0.05, 0.1)).start()
    try:
        assert wait_for(lambda: "notify_klippy_disconnected" in events)
        assert not sub.connected and not got
        moonraker.subscribe_refused = False
        moonraker.event("notify_klippy_ready")
        assert wait_for(lambda: sub.connected)
    finally:
        sub.stop()


def test_another_object_sets_snapshot_is_applied_without_a_new_connect(moonraker):
    got, connects = [], []
    sub = mr.Subscriber(_client(moonraker), {"print_stats": None}, got.append, lambda n, p: None, backoff=(0.05, 0.1),
                        on_connect=lambda: connects.append(1)).start()
    try:
        assert wait_for(lambda: sub.connected)
        sub.set_objects({"toolhead": None})
        assert wait_for(lambda: {"toolhead": {"extruder": "extruder"}} in got)
        assert len(connects) == 1
    finally:
        sub.stop()


def test_a_refused_later_subscribe_is_not_a_disconnect(moonraker):
    """Only the subscribe a connect or a Klipper restart sends says so: set-up sends the other kind, and answering it
    with another set-up would never end."""
    events = []
    sub = mr.Subscriber(_client(moonraker), {"print_stats": None}, lambda s: None,
                        lambda name, params: events.append(name), backoff=(0.05, 0.1)).start()
    try:
        assert wait_for(lambda: sub.connected)
        moonraker.subscribe_refused = True
        sub.set_objects({"toolhead": None})
        moonraker.push({"print_stats": {"state": "printing"}})
        time.sleep(0.2)
        assert events == [] and sub.connected
    finally:
        sub.stop()


@pytest.mark.parametrize("code", [401, 403])
@pytest.mark.parametrize("body,expect_unauth", [
    (b"<html><body>401 Unauthorized</body></html>", False),
    (b'{"detail": "Forbidden"}', False),
    (b'{"error": {"code": 401, "message": "Unauthorized"}}', True),
])
def test_non_moonraker_401_403_is_not_unauthorized_or_discovered(code, body, expect_unauth):
    from spoolwarden.bridge.klipper import discovery

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = mr.Moonraker("127.0.0.1", srv.server_port, timeout=2.0)
        if expect_unauth:
            with pytest.raises(mr.Unauthorized):
                c.server_info()
            assert discovery._is_moonraker("127.0.0.1", srv.server_port, 1.0) is True
        else:
            with pytest.raises(mr.MoonrakerError) as exc:
                c.server_info()
            assert not isinstance(exc.value, mr.Unauthorized)
            assert discovery._is_moonraker("127.0.0.1", srv.server_port, 1.0) is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_config_file_api_reads_uploads_as_multipart_and_restarts_a_service():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _answer(self, body, kind="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            seen.append(("GET", self.path, None, None))
            self._answer("[server]\nhost: caf\u00e9\n".encode(), "text/plain")

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(("POST", self.path, self.headers.get("Content-Type"), body))
            self._answer(b'{"result": "ok"}')

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = mr.Moonraker("127.0.0.1", server.server_address[1])
        assert client.read_config_file("moonraker.conf") == "[server]\nhost: caf\u00e9\n"
        client.write_config_file("moonraker.conf", "[a]\nb: 1\n")
        client.restart_service("moonraker")
    finally:
        server.shutdown()
        server.server_close()
    assert seen[0][:2] == ("GET", "/server/files/config/moonraker.conf")
    _, path, kind, body = seen[1]
    boundary = kind.partition("boundary=")[2]
    crlf = bytes((13, 10))
    assert path == "/server/files/upload" and kind.startswith("multipart/form-data; boundary=spoolwarden")
    assert body.startswith(b"--" + boundary.encode() + crlf) and body.endswith(b"--" + boundary.encode() + b"--" + crlf)
    for want in (b'name="root"' + crlf + crlf + b"config", b'name="path"' + crlf + crlf + crlf,
                 b'name="file"; filename="moonraker.conf"' + crlf + b"Content-Type: application/octet-stream" + crlf + crlf
                 + b"[a]\nb: 1\n"):
        assert want in body
    assert seen[2][:2] == ("POST", "/machine/services/restart?service=moonraker")
