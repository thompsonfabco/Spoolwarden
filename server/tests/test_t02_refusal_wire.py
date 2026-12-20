"""P1. A stub native service answers the Hub's list reads with refusals, good and bad, over a real loopback listener."""
import json

import pytest

from fakes.hub_settings import native_at
from spoolwarden import config, datastore_mode as dm, inventory_backends, pairing
from test_t02_endpoint_decisions import _hub, _listen

MARK = "STUBTEXT-7f3a /srv/inventory.db"  # text only the stub sends: no reply of the Hub may repeat it
PHONE = {"Authorization": "Bearer synthetic"}  # the synthetic device that the API route accepts
LIMIT = 4000  # bytes of a 503 body that the Hub's client keeps whole (inventory_client._request)
ROUTES = ("/api/spools", "/setup/api/spools")  # the two list reads of the Hub
GOOD = {"code": dm.REFUSAL_CODE, "reason": "sealed_source", "mode": "HOME", "message": dm.REASONS["sealed_source"],
        "action": dm.ACTIONS["sealed_source"]}  # the refusal the real native service sends for a sealed source
FIELDS = {"api": {"error", "message", "reason", "mode", "action"},
          "setup": {"error", "code", "reason", "mode", "action"}}  # the only keys a refusal reply may carry


def _body(size=None, **over):
    """A refusal with an unknown key; `size` pads it to exactly that many bytes (ASCII)."""
    body = {**GOOD, "detail": MARK, **over}
    if size is not None:
        body["pad"] = ""
        body["pad"] = "x" * (size - len(json.dumps(body)))
    raw = json.dumps(body).encode()
    assert size is None or len(raw) == size
    return raw


def _stub(raw, hits):
    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        hits.append((scope["method"], scope["path"]))
        head = [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]
        await send({"type": "http.response.start", "status": 503, "headers": head})
        await send({"type": "http.response.body", "body": raw})

    return app


def _reads(raw, monkeypatch):
    """(path, reply) of both Hub routes while the stub answers every read with `raw` and a 503."""
    hits = []
    monkeypatch.setattr(pairing, "authorize", lambda token, client=None:
                        ("test-phone", None) if token == "synthetic" else None)
    with _listen(_stub(raw, hits)) as service:
        url = str(service.base_url).rstrip("/")
        monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
        config.save({**native_at(url), "modules": {"server": True, "enterprise": False}})
        with _listen(_hub()) as hub:
            replies = [(path, hub.get(path, headers=PHONE if path == ROUTES[0] else {})) for path in ROUTES]
    assert hits, "the stub was never asked"
    return replies


MALFORMED = {
    "foreign_code": _body(code="other_refusal"),
    "unknown_reason": _body(reason="no_such_reason"),
    "bad_mode": _body(mode="BOGUS"),
    "action_513": _body(action="A" * 513),
    "action_newline": _body(action="first line\nsecond line"),
    "hint_newline": _body(hint="first line\nsecond line"),
    "reason_type": _body(reason=7),
    "mode_type": _body(mode=["HOME"]),
    "action_type": _body(action=5),
    "body_4001": _body(LIMIT + 1),
    "body_9000": _body(9000),
}  # refusal bodies that the Hub must treat as an upstream failure
VALID = {
    "plain": json.dumps(GOOD).encode(),
    "extra_keys": _body(hint="one printable line", path="/srv/inventory.db"),
    "action_512": _body(action="A" * 512),
    "body_3999": _body(LIMIT - 1),
    "body_4000": _body(LIMIT),
}  # refusal bodies that the Hub must translate


@pytest.mark.parametrize("case", MALFORMED)
def test_malformed_refusal_is_502(case, monkeypatch):
    for path, reply in _reads(MALFORMED[case], monkeypatch):
        assert reply.status_code == 502, (path, reply.text[:200])
        assert not {"reason", "mode", "action", "code"} & reply.json().keys()


@pytest.mark.parametrize("case", MALFORMED)
def test_malformed_refusal_is_not_echoed(case, monkeypatch):
    replies = _reads(MALFORMED[case], monkeypatch)
    assert [reply.status_code for _, reply in replies] == [502, 502]
    echoed = [path for path, reply in replies if "STUBTEXT" in reply.text]
    assert not echoed, [(path, reply.text[:200]) for path, reply in replies]


@pytest.mark.parametrize("case", VALID)
def test_valid_refusal_is_503_with_known_fields(case, monkeypatch):
    for path, reply in _reads(VALID[case], monkeypatch):
        kind = "api" if path == ROUTES[0] else "setup"
        body = reply.json()
        assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store", (path, reply.text[:200])
        assert body.keys() == FIELDS[kind], body
        assert body["error" if kind == "api" else "code"] == GOOD["code"] == dm.REFUSAL_CODE
        assert body["reason"] == GOOD["reason"] and body["mode"] == GOOD["mode"]
        assert body["action"] == json.loads(VALID[case])["action"]
        assert (body["message"] if kind == "api" else body["error"]).startswith(GOOD["message"])
        assert MARK not in reply.text and "inventory.db" not in reply.text and "pad" not in body
