import json
import socket

import pytest

from sw_sync import client
from tls_helper import TlsServer, make_cert

FP = "ab" * 32


def test_parse_link_two_ips():
    link = (f"fkit://pair?h=fk-server.local&p=8710&t=tok%2Fen_1&fp={FP.upper()}"
            "&ip=192.168.1.20&ip=10.0.0.5")
    got = client.parse_link(link)
    assert got == client.PairLink(host="fk-server.local", port=8710, token="tok/en_1", fp=FP,
                                  ips=["192.168.1.20", "10.0.0.5"])
    assert client.parse_link("  " + link + "\n").ips == ["192.168.1.20", "10.0.0.5"]


def test_parse_link_takes_the_new_scheme_like_the_old_one():
    q = f"pair?h=fk-server.local&p=8710&t=tok%2Fen_1&fp={FP}&ip=192.168.1.20"
    old = client.parse_link("fkit://" + q)
    assert client.parse_link("spoolwarden://" + q) == old
    assert client.parse_link("SpoolWarden://" + q) == old
    assert client.parse_link("FKIT://" + q) == old


@pytest.mark.parametrize("text, is_link", [
    ("fkit://pair?h=a", True), ("FKIT:x", True), ("  spoolwarden://pair?h=a", True), ("SpoolWarden://", True),
    ("fk-server.local", False), ("spoolwarden.local", False), ("spoolwarden-hub:8710", False), ("", False),
    ("spoolwarden:8710", False), ("spoolwarden", False), (None, False),
    ("spoolwarden:/pair?h=a&t=x", True), ("spoolwarden:pair?t=x", True), ("Spoolwarden:", True),
    (" SPOOLWARDEN:8710 ", False),
])
def test_is_pair_link_knows_both_schemes(text, is_link):
    assert client.is_pair_link(text) is is_link


@pytest.mark.parametrize("bad", [
    "https://fk-server.local:8710/",
    "spoolwarden://other?h=a&p=1&t=x&fp=" + FP,
    "spoolwarden://pair?h=a&p=1&t=x",                # no fp
    "spoolwardn://pair?h=a&p=1&t=x&fp=" + FP,        # misspelt scheme
    "fkit://other?h=a&p=1&t=x&fp=" + FP,
    "fkit://pair?h=a&p=1&t=x",                       # no fp
    "fkit://pair?h=a&p=0&t=x&fp=" + FP,              # bad port
    "fkit://pair?h=a&p=1&t=x&fp=1234",               # short fp
    "fkit://pair?h=a&h=b&p=1&t=x&fp=" + FP,          # two hosts
    "fkit://pair?h=a&p=1&fp=" + FP,                  # no token
    "fk-server.local",
])
def test_parse_link_rejects(bad):
    with pytest.raises(ValueError):
        client.parse_link(bad)


@pytest.fixture
def certs(tmp_path):
    return make_cert(tmp_path / "a", "a"), make_cert(tmp_path / "b", "b")


def _cfg(server, fp, host=None, ips=()):
    return {"host": host or server.host, "port": server.port, "fp": fp, "ips": list(ips)}


def test_fetch_fingerprint(certs):
    (cert, key, fp), _ = certs
    with TlsServer(cert, key) as srv:
        assert client.fetch_fingerprint("127.0.0.1", srv.port, timeout=5) == fp
        assert client.fetch_peer("localhost", srv.port, timeout=5) == (fp, "127.0.0.1")
        assert srv.requests == []


def test_fetch_fingerprint_offline():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(client.Offline):
        client.fetch_fingerprint("127.0.0.1", port, timeout=2)


def test_matching_fp_works_and_sends_token(certs):
    (cert, key, fp), _ = certs

    def respond(m, p, b):
        if p == "/api/sync/state":
            return 200, "application/json", {"owner": None, "you": "dev1", "build": None}
        if p.startswith("/api/sync/build"):
            return 200, "application/zip", b"PK-zipbytes"
        if p.startswith("/api/sync/live"):
            return 200, "application/json", {"live_hash": "h"}
        return 200, "application/json", {"name": "fk", "api": 1}

    with TlsServer(cert, key, respond=respond) as srv:
        c = client.Client(_cfg(srv, fp), "secret-token", timeout=5)
        assert c.info()["name"] == "fk"
        assert c.state()["you"] == "dev1"
        assert c.build("20261102-010203") == b"PK-zipbytes"
        assert c.upload("live", b"zip", user_id="123") == {"live_hash": "h"}
        reqs = srv.requests
        assert [r["path"] for r in reqs] == ["/api/info", "/api/sync/state", "/api/sync/build?stamp=20261102-010203&format=xml",
                                             "/api/sync/live?user_id=123"]
        assert reqs[1]["auth"] == "Bearer secret-token"
        assert reqs[3]["method"] == "PUT" and reqs[3]["type"] == "application/zip" and reqs[3]["body"] == b"zip"
        # the stamp of a half-finished install rides along as `partial`
        assert c.upload("live", b"zip", user_id="123", partial="20261102-010203") == {"live_hash": "h"}
        assert srv.requests[-1]["path"] == "/api/sync/live?user_id=123&partial=20261102-010203"


def test_wrong_fp_cert_changed_and_no_bytes_sent(certs):
    (cert, key, fp), (_, _, other_fp) = certs
    with TlsServer(cert, key) as srv:
        c = client.Client(_cfg(srv, other_fp), "secret-token", timeout=5)
        with pytest.raises(client.CertChanged) as ei:
            c.state()
        assert ei.value.actual == fp and ei.value.expected == other_fp
        assert srv.requests == []
        assert srv.wait_received() and all(r == b"" for r in srv.received)


def test_mismatch_moves_to_next_address_without_sending(certs):
    (cert_a, key_a, fp_a), (cert_b, key_b, fp_b) = certs
    with TlsServer(cert_b, key_b, host="127.0.0.1") as good:
        try:
            bad = TlsServer(cert_a, key_a, host="127.0.0.3", port=good.port)
        except OSError:
            pytest.skip("cannot bind 127.0.0.3 here")
        with bad:
            logged = []
            c = client.Client({"host": "127.0.0.3", "port": good.port, "fp": fp_b, "ips": ["127.0.0.1"]},
                              "secret-token", timeout=5, log=logged.append)
            assert c.info()["name"] == "fk"
            assert logged == ["certificate mismatch on 127.0.0.3, using 127.0.0.1"]
            assert bad.wait_received() and all(r == b"" for r in bad.received)
            assert bad.requests == []
            assert len(good.requests) == 1


def test_unreachable_host_then_ip(certs):
    (cert, key, fp), _ = certs
    with TlsServer(cert, key) as srv:
        c = client.Client({"host": "127.0.0.2", "port": srv.port, "fp": fp, "ips": ["127.0.0.1"]}, None, timeout=5)
        try:
            assert c.info()["name"] == "fk"
        except client.Offline:
            pytest.skip("127.0.0.2 reaches the 127.0.0.1 listener on this OS")
        assert srv.requests[0]["auth"] is None


def test_all_offline():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    c = client.Client({"host": "127.0.0.1", "port": port, "fp": FP, "ips": []}, "t", timeout=2)
    with pytest.raises(client.Offline):
        c.info()


def test_api_error_and_pair(certs):
    (cert, key, fp), _ = certs

    def respond(m, p, b):
        if p == "/api/pair":
            if json.loads(b)["code"] == "123456":
                return 200, "application/json", {"token": "new-token"}
            return 401, "application/json", {"error": "unauthorized", "message": "invalid code"}
        if p == "/api/sync/rebuild":
            return 409, "application/json", {"error": "other_pc", "message": "another PC syncs"}
        return 200, "application/json", {}

    with TlsServer(cert, key, respond=respond) as srv:
        c = client.Client(_cfg(srv, fp), None, timeout=5)
        assert c.pair("123456") == "new-token"
        with pytest.raises(client.ApiError) as ei:
            c.pair("000000")
        assert (ei.value.status, ei.value.code) == (401, "unauthorized")
        c2 = client.Client(_cfg(srv, fp), "t", timeout=5)
        with pytest.raises(client.ApiError) as ei:
            c2.rebuild("h")
        assert (ei.value.status, ei.value.code, ei.value.message) == (409, "other_pc", "another PC syncs")
        assert json.loads(srv.requests[-1]["body"]) == {"live_hash": "h"}


def test_heartbeat_and_fresh_upload(certs):
    """The heartbeat is a tiny JSON body (outcome, waiting_since, app), nothing else; a folder's first
    live upload carries fresh=1."""
    (cert, key, fp), _ = certs

    def respond(m, p, b):
        if p == "/api/sync/heartbeat":
            return 200, "application/json", {"ok": True}
        return 200, "application/json", {"live_hash": "h", "fresh": True}

    with TlsServer(cert, key, respond=respond) as srv:
        c = client.Client(_cfg(srv, fp), "secret-token", timeout=5)
        assert c.heartbeat("studio_running", 1_800_000_000.0, "Bambu Studio") == {"ok": True}
        r = srv.requests[-1]
        assert r["method"] == "POST" and r["type"] == "application/json" and r["auth"] == "Bearer secret-token"
        assert json.loads(r["body"]) == {"outcome": "studio_running", "waiting_since": 1_800_000_000.0,
                                         "app": "Bambu Studio"}
        assert len(r["body"]) < 1024
        c.heartbeat("up_to_date")
        assert json.loads(srv.requests[-1]["body"]) == {"outcome": "up_to_date", "waiting_since": None, "app": None}
        assert c.upload("live", b"zip", user_id="123", fresh=True)["fresh"] is True
        assert srv.requests[-1]["path"] == "/api/sync/live?user_id=123&fresh=1"


# --- a bare host: the Hub's port is found (443, then 8710) -------------------------------------------------------------------

HUB = lambda m, p, b: (200, "application/json", {"name": "Workshop hub", "api": 1})                # noqa: E731
PROXY = lambda m, p, b: (404, "text/html", b"<html>nginx</html>")                                    # noqa: E731
NOT_A_HUB = lambda m, p, b: (200, "application/json", {"hello": "world"})                            # noqa: E731


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_find_hub_takes_the_first_port_when_a_hub_answers_there(certs):
    (cert, key, fp), _ = certs
    with TlsServer(cert, key, respond=HUB) as a, TlsServer(cert, key, respond=HUB) as b:
        assert client.find_hub("127.0.0.1", (a.port, b.port), timeout=5) == (a.port, fp, "127.0.0.1")


def test_find_hub_falls_to_the_next_port_when_the_first_is_closed(certs):
    (cert, key, fp), _ = certs
    with TlsServer(cert, key, respond=HUB) as b:
        assert client.find_hub("127.0.0.1", (_closed_port(), b.port), timeout=5)[0] == b.port


@pytest.mark.parametrize("answer", [PROXY, NOT_A_HUB], ids=["a proxy's page", "json that is no Hub"])
def test_find_hub_does_not_count_a_tls_answer_that_is_not_a_hub(certs, answer):
    """Remote access's nginx owns 443 on a Hub that sits on 8710: its certificate answers, the Hub does not."""
    (cert, key, _), (cert2, key2, fp2) = certs
    with TlsServer(cert, key, respond=answer) as proxy, TlsServer(cert2, key2, respond=HUB) as hub:
        assert client.find_hub("127.0.0.1", (proxy.port, hub.port), timeout=5) == (hub.port, fp2, "127.0.0.1")


def test_find_hub_names_both_ports_when_none_answers(certs):
    (cert, key, _), _ = certs
    a, b = _closed_port(), _closed_port()
    with pytest.raises(client.Offline) as e:
        client.find_hub("127.0.0.1", (a, b), timeout=2)
    assert f"{a} or {b}" in str(e.value)
    with TlsServer(cert, key, respond=NOT_A_HUB) as proxy, pytest.raises(client.Offline) as e:
        client.find_hub("127.0.0.1", (proxy.port,), timeout=5)
    assert "not a Hub" in str(e.value)


def test_a_typed_address_without_a_port_is_left_open_for_the_search():
    from sw_sync.__main__ import _parse_address
    assert _parse_address("hub.local", bare=None) == ("hub.local", None)
    assert _parse_address("https://hub.local/", bare=None) == ("hub.local", None)
    assert _parse_address("hub.local:8710", bare=None) == ("hub.local", 8710)
    assert _parse_address("[fe80::1]", bare=None) == ("fe80::1", None)
    assert _parse_address("hub.local") == ("hub.local", 8710)


def test_every_call_names_this_program_and_its_version(certs):
    """The Hub's Devices list shows the kind and version from this header."""
    from sw_sync import __version__
    (cert, key, fp), _ = certs
    with TlsServer(cert, key, respond=HUB) as srv:
        c = client.Client(_cfg(srv, fp), "a" * 32, timeout=5)
        c.info()
        c.state()
        assert [r["client"] for r in srv.requests] == [f"slicer-sync/{__version__}"] * 2
        client.find_hub("127.0.0.1", (srv.port,), timeout=5)
        assert srv.requests[-1]["client"] == f"slicer-sync/{__version__}"


@pytest.mark.parametrize("host,port,text", [("hub.local", 443, "hub.local"), ("hub.local", 8710, "hub.local:8710"),
                                            ("10.0.0.5", 443, "10.0.0.5"), ("fe80::1", 8710, "[fe80::1]:8710"), ("fe80::1", 443, "[fe80::1]")])
def test_an_address_on_443_is_written_without_the_port(host, port, text):
    from sw_sync.__main__ import _at
    assert _at(host, port) == text
