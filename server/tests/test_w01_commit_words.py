"""A change whose commit got no answer is told as unconfirmed by the helper, the Hub, the web unit, the page and the
setup console. PostgreSQL stores the commit; the answer to it is lost."""
import io
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import api, config, pairing, setup_code, helper as setup_helper
from spoolwarden.api.commit_unknown import TellUnconfirmed
from spoolwarden.enterprise import sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.errors import note_unconfirmed
from spoolwarden.helper.dispatch import OPS
from spoolwarden.setup_page import proxy
from test_enterprise_c2_c_login import (ADMIN_PW, OP_PW, _h, _lockouts, _session, _toggles, _wrong_code,
                                        api_app)  # noqa: F401

pytestmark = [pytest.mark.datastore_legacy_split,  # config.json and the database both hold settings here
              pytest.mark.skipif(sys.platform != "linux", reason="the helper listens on a Unix socket")]

PKG = Path(api.__file__).resolve().parent.parent  # the product package under test
CODE = "13572468"                                 # the setup code of the test's Hub
ORIGIN = {"Origin": "https://127.0.0.1:8710"}     # the setup page's own address
NEW_PW = "Nq4-copper-harbor-58"                   # the password a change sets
SENTENCE = "The database did not confirm the change. It may have been stored: check before you try again."  # English


class Helper:
    """The root helper behind a real Unix socket. `silent`: it takes a request and never answers."""

    def __init__(self, path: str):
        self.silent = False                  # whether requests stay unanswered
        self.drop_refusals = False           # whether a refusal is made and its answer is then lost
        self.checked = 0                     # the codes and passwords the helper was asked to check
        self.held = []                       # the connections left unanswered
        self.replies = []                    # every reply sent
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # the listening socket
        self.sock.bind(path)
        self.sock.listen(16)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            if self.silent:
                self.held.append(conn)
                continue
            req = json.loads(data)
            self.checked += req.get("op") in ("enterprise_factor_verify", "enterprise_factor_step_up")
            reply = setup_helper.handle(req)
            reply.pop("fd", None)
            if self.drop_refusals and not reply.get("ok"):
                conn.close()
                continue
            self.replies.append(reply)
            with conn:
                conn.sendall(json.dumps(reply).encode() + b"\n")

    def close(self):
        for conn in [self.sock, *self.held]:
            conn.close()


@pytest.fixture
def lossy(monkeypatch, pg_cluster, pg_db):
    """`lose(table)`: the first commit after which `table` differs is stored, and its answer is lost. Patched before any
    store is opened, since a connection keeps the wait it was born with."""
    import psycopg

    real = psycopg.Connection.wait
    state = SimpleNamespace(table="", before="", lost=[])  # the table watched and the roles whose answer was lost
    admin = []                                            # the superuser's connection, once opened

    def rows(table):
        if not admin:
            admin.append(psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True))
        return admin[0].execute(f"SELECT coalesce(string_agg(t::text, ',' ORDER BY t::text), '') FROM {table} t"
                                ).fetchone()[0]

    def wait(self, gen, *args, **kwargs):
        result = real(self, gen, *args, **kwargs)
        if state.table and getattr(self, "sw_committing", False) and rows(state.table) != state.before:
            state.table = ""
            state.lost.append(self.info.user)
            self.close()
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        return result

    def lose(table):
        state.before = rows(table)
        state.table = table

    monkeypatch.setattr(psycopg.Connection, "wait", wait)
    yield SimpleNamespace(lose=lose, lost=state.lost, rows=rows)
    if admin:
        admin[0].close()


@pytest.fixture
def hub(lossy, request, tmp_path, monkeypatch):
    """An Enterprise Hub whose helper answers on a real socket, over a real PostgreSQL."""
    request.getfixturevalue("pg_store")
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    short = tempfile.mkdtemp(prefix="swh-")    # a socket's path has a short limit
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setenv("SPOOLWARDEN_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("SPOOLWARDEN_SETUP_SOCKET", f"{short}/h.sock")
    monkeypatch.setattr(proxy.HelperClient.__init__, "__defaults__", (None, 10.0))    # the page's wait for the helper
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    setup_code.write(CODE)
    sessions.clear_rate_limits()
    helper_client.set_transport(None)
    helper = Helper(f"{short}/h.sock")
    app = request.getfixturevalue("api_app")    # made after the names above, which it reads

    def client():
        return TestClient(app, client=("127.0.0.1", 1234), base_url="https://127.0.0.1:8710",
                          raise_server_exceptions=False)

    try:
        yield SimpleNamespace(app=app, client=client, helper=helper, socket=f"{short}/h.sock", lossy=lossy)
    finally:
        helper.close()
        sessions.clear_rate_limits()
        shutil.rmtree(short, ignore_errors=True)


def _counted():
    """The attempts counted against somebody now."""
    return {key: stamps for key, stamps in _lockouts().items() if stamps}


def _told(reply):
    body = reply.json()
    assert (reply.status_code, body.get("error"), body.get("code")) == (
        500, "ent_db_unconfirmed", "ent_db_unconfirmed"), (reply.status_code, body)
    assert body["message"] == SENTENCE and "retry-after" not in reply.headers, body


def _helper_lost(hub):
    """The lost commit was the helper's own, and the helper told it as unconfirmed."""
    assert hub.lossy.lost == ["sw_helper_w"]
    last = hub.helper.replies[-1]
    assert (last["ok"], last["status"], last["code"], last["error"]) == (
        False, 500, "ent_db_unconfirmed", SENTENCE), last


def test_a_lost_sign_in_commit(hub):
    users.create_user("op_a", "operator", password=OP_PW)
    _toggles()
    counted = _counted()
    hub.lossy.lose("auth.session")
    reply = hub.client().post("/api/auth/login", json={"username": "op_a", "password": OP_PW})
    _told(reply)
    _helper_lost(hub)
    assert hub.lossy.rows("auth.session")
    assert _counted() != counted    # it may have been a guess: it counts


def test_a_lost_second_factor_commit(hub):
    user = users.create_user("op_b", "operator", password=OP_PW)
    _secret, codes = enterprise_seal.enrol_totp(user["id"])
    _toggles()
    c = hub.client()
    token = c.post("/api/auth/login", json={"username": "op_b", "password": OP_PW}).json()["mfa_token"]
    counted = _counted()
    hub.lossy.lose("auth.session")
    _told(c.post("/api/auth/mfa/verify", json={"mfa_token": token, "code": codes.pop()}))
    _helper_lost(hub)
    assert _counted() != counted


def test_a_lost_password_commit(hub):
    user = users.create_user("op_c", "operator", password=OP_PW)
    _toggles()
    token = _session(user)
    hub.lossy.lose("identity.credential_password")
    _told(hub.client().post("/api/auth/change-password", headers=_h(token),
                            json={"current_password": OP_PW, "new_password": NEW_PW}))
    _helper_lost(hub)
    again = hub.client().post("/api/auth/login", json={"username": "op_c", "password": NEW_PW})
    assert again.status_code == 200, again.text    # the new password was stored


def _account_count(user) -> int:
    """The attempts counted against the account itself."""
    return max((len(v) for k, v in _lockouts().items() if user["id"] in k or user["username"] in k), default=0)


@pytest.mark.parametrize("at_once", [1, 12])
@pytest.mark.parametrize("kind", ["totp", "recovery", "password"])
def test_wrong_guesses_with_lost_refusals_are_counted(hub, kind, at_once):
    user = users.create_user("op_g", "operator", password=OP_PW)
    secret = "" if kind == "password" else enterprise_seal.enrol_totp(user["id"])[0]
    _toggles()
    token = "" if kind == "password" else hub.client().post(
        "/api/auth/login", json={"username": "op_g", "password": OP_PW}).json()["mfa_token"]
    hub.helper.checked, hub.helper.drop_refusals = 0, True

    def guess(number):
        if kind == "password":
            return hub.client().post("/api/auth/login", json={"username": "op_g", "password": f"wrong-{number}-pw"})
        wrong = _wrong_code(secret) if kind == "totp" else f"zzzz-{number:04d}"
        return hub.client().post("/api/auth/mfa/verify", json={"mfa_token": token, "code": wrong})

    with ThreadPoolExecutor(at_once) as pool:
        statuses = [r.status_code for r in pool.map(guess, range(40 if at_once == 1 else 80))]
    checked, count = hub.helper.checked, _account_count(user)
    print(f"ATTEMPTS {kind} at_once={at_once} checked={checked} account={count} "
          f"statuses={ {c: statuses.count(c) for c in sorted(set(statuses))} }")
    assert 1 <= checked <= 5, (checked, count, statuses)
    assert count >= min(checked, 5), (checked, count)
    if kind != "password":    # the sign-in token is spent
        hub.helper.drop_refusals = False
        again = hub.client().post("/api/auth/mfa/verify", json={"mfa_token": token, "code": "000000"})
        assert again.status_code in (401, 429) and hub.helper.checked == checked, again.text


@pytest.mark.parametrize("kind", ["password", "code", "step_up"])
def test_a_question_that_never_reached_the_helper_does_not_count(hub, monkeypatch, kind):
    user = users.create_user("op_n", "operator", password=OP_PW)
    secret = "" if kind == "password" else enterprise_seal.enrol_totp(user["id"])[0]
    _toggles()
    c = hub.client()
    token = c.post("/api/auth/login", json={"username": "op_n", "password": OP_PW}).json()["mfa_token"] \
        if kind == "code" else ""
    session = _session(user, satisfied=True) if kind == "step_up" else ""
    counted = _counted()
    monkeypatch.setenv("SPOOLWARDEN_SETUP_SOCKET", hub.socket + ".absent")
    for _ in range(7):
        if kind == "password":
            reply = c.post("/api/auth/login", json={"username": "op_n", "password": "wrong-guess-pw"})
        elif kind == "code":
            reply = c.post("/api/auth/mfa/verify", json={"mfa_token": token, "code": _wrong_code(secret)})
        else:
            reply = c.post("/api/auth/step-up/verify", headers=_h(session),
                           json={"provider": "totp", "proof": {"code": _wrong_code(secret)}})
        assert reply.status_code == 503, reply.text    # never locked, the sign-in never spent
    assert _counted() == counted


def test_the_revocation_question_commits_nothing(hub, monkeypatch):
    import psycopg

    user = users.create_user("op_r", "operator", password=OP_PW)
    assert sessions.sessions_revoked_at(user["id"]) == 0.0
    sessions.note_sessions_revoked(user["id"])
    noted = sessions.sessions_revoked_at(user["id"])

    real = psycopg.Connection.commit

    def no_commit(self):    # a commit with no transaction open sends nothing
        if self.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            raise psycopg.OperationalError("no commit is expected here")
        real(self)

    with monkeypatch.context() as patch:
        patch.setattr(psycopg.Connection, "commit", no_commit)
        assert noted > 0 and sessions.sessions_revoked_at(user["id"]) == noted


@pytest.mark.parametrize("path, body, table", [
    ("roles", {"id": "nightshift", "name": "Night shift", "sections": {}}, "policy.role"),
    ("toggles", {"toggles": {"activity_audit": True}}, "policy.document"),
])
def test_a_lost_role_or_policy_commit(hub, path, body, table):
    users.create_user("boss", "administrator", password=ADMIN_PW)    # the built-in policy asks for one
    hub.lossy.lose(table)
    reply = hub.client().post(f"/setup/api/enterprise/{path}", headers=ORIGIN, json={**body, "code": CODE})
    _told(reply)
    _helper_lost(hub)


def test_a_silent_and_an_absent_helper(hub, monkeypatch):    # the console waits as long as the Hub made it
    hub.helper.silent = True
    for req, code in (({"op": "enterprise_role_op", "action": "delete"}, "ent_db_unconfirmed"),
                      ({"op": "a_command_added_later"}, "ent_db_unconfirmed"),
                      ({"op": "enterprise_role_op", "action": "list"}, "helper_unavailable"),
                      ({"op": "cert_info"}, "helper_unavailable")):
        fields = {k: v for k, v in req.items() if k != "op"}
        with pytest.raises(helper_client.HelperRefused) as refused:
            helper_client.call(req["op"], fields, timeout=1.0)
        assert (refused.value.status, refused.value.code) == (503, code), req
        reply = proxy.HelperClient()(req)
        assert (reply["status"], reply.get("code", "helper_unavailable")) == (503, code), (req, reply)
    body = {"code": CODE, "toggles": {"activity_audit": True}}
    _told(hub.client().post("/setup/api/enterprise/toggles", headers=ORIGIN, json=body))

    monkeypatch.setenv("SPOOLWARDEN_SETUP_SOCKET", hub.socket + ".absent")
    with pytest.raises(helper_client.HelperRefused) as refused:
        helper_client.call("enterprise_role_op", {"action": "delete"}, timeout=1.0)
    assert refused.value.code == "helper_unavailable"
    reply = proxy.HelperClient()({"op": "enterprise_role_op", "action": "delete"})
    assert reply["status"] == 503 and "code" not in reply, reply


def test_every_command_is_read_or_written():
    named = helper_client.READING_OPS | set(helper_client.READING_ACTIONS)
    assert named <= set(OPS), named - set(OPS)    # a renamed command would else be classed by nobody
    for op in set(OPS) - named:
        assert helper_client.writes({"op": op}), op
    for op in helper_client.READING_OPS:
        assert not helper_client.writes({"op": op}), op
    for op, (field, values) in helper_client.READING_ACTIONS.items():
        assert not helper_client.writes({"op": op, field: values[0]}), op
        assert helper_client.writes({"op": op, field: "create"}) and helper_client.writes({"op": op}), op


@pytest.mark.parametrize("lost", [True, False])
def test_an_exception_nobody_catches(lost):
    def breaks(request):
        if lost:
            note_unconfirmed()
        raise RuntimeError("nobody catches this")

    app = Starlette(routes=[Route("/", breaks), Route("/ok", lambda r: PlainTextResponse("ok"))],
                    middleware=[Middleware(TellUnconfirmed)])
    reply = TestClient(app, raise_server_exceptions=False).get("/")
    if lost:
        _told(reply)
    else:
        assert (reply.status_code, reply.text) == (500, "Internal Server Error")
    with pytest.raises(RuntimeError):    # still raised for the server's log
        TestClient(app).get("/")


def test_the_web_units_approval_page(hub, tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app, auth as web_auth, slots

    users.create_user("boss", "administrator", password=ADMIN_PW)
    _toggles()
    hub_client = hub.client()

    def http_json(req, timeout, ctx):
        reply = hub_client.request(req.get_method(), req.full_url, content=req.data, headers=dict(req.header_items()))
        if reply.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, reply.status_code, "refused", {}, io.BytesIO(reply.content))
        return reply.json()

    monkeypatch.setattr(slots, "_http_json", http_json)
    kit = SimpleNamespace(base="https://127.0.0.1:8710", _token=lambda: "webtok", _ctx=lambda: None)
    passfile = tmp_path / "web_passphrase"
    passfile.write_text(web_auth.hash_passphrase("correct horse battery") + "\n", encoding="utf-8")
    oauth = web_auth.Store(tmp_path / "oauth.json")
    oauth.pending["r1"] = {"t": __import__("time").time(), "client_id": "cid", "client_name": "Example Client",
                           "params": {"code_challenge": "x" * 43, "redirect_uri": "https://example.invalid/cb",
                                      "redirect_uri_provided_explicitly": True, "state": "st",
                                      "scopes": ["filament"]}}
    lockout = web_auth.Lockout(max_fails=1, window=600)
    routes = web_auth.login_routes(oauth, "https://127.0.0.1:8720", passfile, lan_cidrs=["127.0.0.0/8"],
                                   lockout=lockout, admin_required=lambda: True,
                                   admin_check=partial(web_app.hub_admin_approval, lambda: kit))
    counted = _counted()
    hub.lossy.lose("auth.session")
    page = TestClient(Starlette(routes=routes), client=("127.0.0.1", 1234)).post(
        "/login", data={"req": "r1", "passphrase": "correct horse battery", "admin_username": "boss",
                        "admin_password": ADMIN_PW, "admin_code": ""},
        headers={"Origin": "https://127.0.0.1:8720"}, follow_redirects=False)
    _helper_lost(hub)
    assert page.status_code == 500 and SENTENCE in page.text, page.text
    assert "did not accept" not in page.text
    assert lockout.fails == [] and not oauth.pending["r1"].get("approved")    # the web unit's own count
    assert _counted() != counted                                              # the Hub's


def test_the_web_units_approval_question(monkeypatch):
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app, slots

    body = [b""]    # the Hub's answer to the approval question

    def refuses(req, timeout, ctx):
        raise urllib.error.HTTPError(req.full_url, 500, "refused", {}, io.BytesIO(body[0]))

    monkeypatch.setattr(slots, "_http_json", refuses)
    kit = SimpleNamespace(base="https://127.0.0.1:8710", _token=lambda: "webtok", _ctx=lambda: None)
    body[0] = b'{"error":"ent_db_unconfirmed","code":"ent_db_unconfirmed"}'
    with pytest.raises(urllib.error.HTTPError) as told:
        web_app.hub_approval(lambda: kit, "usr_1", 1.0, "tok")
    assert web_app._approval_error_key(told.value) == "ent_db_unconfirmed"
    body[0] = b"Internal Server Error"
    assert web_app.hub_approval(lambda: kit, "usr_1", 1.0, "tok") is None


def _node(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    done = subprocess.run([node], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _part(name: str, start: str, end: str) -> str:
    """The source of `name` from `start` up to `end`, without its export words."""
    source = (PKG / name).read_text(encoding="utf-8")
    part = source[source.index(start):source.index(end, source.index(start))]
    return re.sub(r"(?m)^export ", "", part)


def _sentence_js() -> str:
    """The shared function that gives the sentence, over the English strings."""
    return _part("shared_static/components-core.js", "const UNCONFIRMED", "export class HubError")


def test_the_page_shows_the_sentence_without_a_try_again(hub):
    users.create_user("op_d", "operator", password=OP_PW)
    _toggles()
    hub.lossy.lose("auth.session")
    body = hub.client().post("/api/auth/login", json={"username": "op_d", "password": OP_PW}).json()
    texts = (PKG / "shared_static" / "strings.js").read_text(encoding="utf-8")
    page = _part("web/static/app-core.js", "export function says", "export function ssoErrorNotice")
    offer = _part("web/static/app-core.js", "export function offer", "export function failed")
    one = re.search(r"(?m)^export (const unconfirmed = .*)$",
                    (PKG / "web/static/app-core.js").read_text(encoding="utf-8")).group(1)
    console = _part("setup_static/setup_core.js", "function _hubErrorImpl", "async function _apiImpl")
    regions = _part("setup_static/setup_regions.js", "export function readFailed", "export function readRegion")
    got = _node(f"""
const window = {{}};
{texts}
class HubError extends Error {{
  constructor(o) {{ super(o.message || ""); Object.assign(this, o); }}
  text(fallback) {{ return this.message || this.error || fallback; }}
}}
let shown;
const SW = {{ t: (k) => window.SW_TEXT[k] || k, HubError, isHeldGrant: () => false, doubtTrust() {{}},
  errorState: (o) => (shown = o) }};
const hooks = {{ trustGone() {{}} }}, location = {{}}, entDbBannerText = () => "", reauthAtIdp = () => false;
const fill = () => {{}}, hubText = (t) => t, enterpriseReadText = () => null;
const t = (k) => window.SW_TEXT[k] || k;
{_sentence_js()}
Object.assign(SW, {{ isUnconfirmed, unconfirmedText }});
{one}
{page}
{offer}
{console}
{regions}
const body = {json.dumps(body)};
const hubError = new HubError({{ status: 500, error: body.error, message: body.message, data: body }});
const setup = _hubErrorImpl(500, body);
readFailed({{}}, "settings_read_error", setup, () => {{}});
const retried = shown.onTry !== undefined;
const other = new HubError({{ status: 500, error: "boom", data: {{}} }});
process.stdout.write(JSON.stringify({{ page: says(hubError), button: offer(hubError, () => {{}}) || null,
  console: setup.message, retried, other: offer(other, () => {{}}) !== undefined }}));
""")
    assert got == {"page": SENTENCE, "button": None, "console": SENTENCE, "retried": False, "other": True}, got


# a line that reads the `error` word of a Hub answer
_READS_ERROR = re.compile(r"\.data(?:\?)?\.error\b|\b(?:d|data|j)(?:\?)?\.error\b|\.json\(\)\)?\.error\b")
# lines that read it and show nothing of it, or show another kind of record: file -> text on the line
_NOT_SHOWN = {
    "setup_static/setup_backup.js": ("const err = x.data && x.data.error;", "reject(hubError("),
    "setup_static/setup_core.js": ('data.error === "bad origin"', ": data.error || `HTTP", "data.error) throw"),
    "setup_static/setup_enterprise_auth.js": ("const code = (err && err.data", "data.error) throw"),
    "setup_static/setup_logs.js": ("const err = e.data && e.data.error",),
    "setup_static/setup_printer_live_slots.js": ("const raw = e.data && e.data.error",),
    "setup_static/setup_spools.js": ("const raw = e.data && e.data.error",),
    "setup_static/setup_start.js": ("(data && data.error)) {",),
    "setup_static/setup_storage.js": ("j.error",),    # the job's own record, never the answer
    "web/static/app-core.js": ("(e.data.error || e.data.message)",),    # whether the Hub said anything
    "web/static/app-offline.js": ("(d.error || d.message)",),            # the same
    "shared_static/datastore-status.js": ("(e.data.error || e.data.message)",),    # the same
    "shared_static/alerts.js": ("d.text || d.error",),                   # a printer's alert, not an answer
    "web/static/printers-live.js": ("d.error",),      # the camera's stream, which changes nothing
    "shared_static/components-core.js": ("data.error) {", "error: data && data.error"),
}
# a file that sets such a word aside to show it later says the sentence on the line that shows it
_SHOWN_LATER = {
    "setup_static/setup_backup.js": ('say(res, SW.unconfirmedText(x) ||', 'SW.result(result, "bad", SW.unconfirmedText(x) ||'),
    "setup_static/setup_logs.js": ("say(said, SW.unconfirmedText(e) ||",),
    "setup_static/setup_printer_live_slots.js": ("if (SW.isUnconfirmed(e)) SW.toast(SW.unconfirmedText(e)",),
    "setup_static/setup_spools.js": ("if (SW.isUnconfirmed(e)) SW.toast(SW.unconfirmedText(e)",),
    "setup_static/setup_enterprise_auth.js": ("new Error(SW.unconfirmedText(data) ||",),
    "setup_static/setup_start.js": ("sw().unconfirmedText(data) ||",),
}
# what only asks about the word and shows nothing: a comparison, or a list it is looked up in
_ASKS = re.compile(r"""[\w.?]*\.error\s*[!=]==|[!=]==\s*[\w.?]*\.error\b|\[[^\]]*\]\.(?:includes|find)\(""")


def _scripts():
    for folder in ("setup_static", "web/static", "shared_static"):
        for path in sorted((PKG / folder).glob("*.js")):
            if not path.name.endswith((".bundle.js", ".min.js")) and path.name != "strings.js":
                yield f"{folder}/{path.name}", path.read_text(encoding="utf-8")


def test_no_form_shows_a_bare_code():
    bare = []    # the lines that could show the code itself
    for name, source in _scripts():
        for number, line in enumerate(source.splitlines(), 1):
            if not _READS_ERROR.search(_ASKS.sub("", line)) or "unconfirmedText" in line:
                continue
            if not any(t in line for t in _NOT_SHOWN.get(name, ())):
                bare.append(f"{name}:{number}: {line.strip()[:120]}")
    assert bare == []
    text = dict(_scripts())
    for name, lines in _SHOWN_LATER.items():
        for wanted in lines:
            assert wanted in text[name], (name, wanted)
    for name, count in (("setup_static/setup_backup.js", 3), ("setup_static/setup_features.js", 2)):
        assert text[name].count("unconfirmedText") == count, name


def test_each_form_gets_the_sentence():
    texts = (PKG / "shared_static" / "strings.js").read_text(encoding="utf-8")
    auth = _part("setup_static/setup_enterprise_auth.js", "export function entAuthErrorText", "function passkeyEnvProblem")
    post = _part("setup_static/setup_enterprise_auth.js", "async function postAuthJson", "async function handleSignInOutcome")
    hub_error = re.search(r"(?s)(export class HubError.*?\n\})",
                          (PKG / "shared_static/components-core.js").read_text(encoding="utf-8")).group(1)
    undo = _part("web/static/app-hub.js", "const undoWhy", "export async function undoEvent")
    unsure = _part("setup_static/setup_inventory_screens.js", "const unsureSave", "// The fields of one entity")
    end = _part("setup_static/setup_storage.js", "const unknownEnd", "// The job stopped")
    save = _part("setup_static/setup_storage.js", "const newJobId", "function stFull")
    got = _node(f"""
const window = {{}};
{texts}
const t = (k) => window.SW_TEXT[k] || k, SW = {{ t }}, tt = t;
{_sentence_js()}
Object.assign(SW, {{ isUnconfirmed, unconfirmedText }});
{hub_error.replace("export ", "")}
const answer = {{ error: "ent_db_unconfirmed", code: "ent_db_unconfirmed", message: "English words" }};
globalThis.fetch = async () => ({{ ok: false, status: 500, json: async () => answer }});
const api = async () => {{ throw new HubError({{ status: 500, error: answer.error, data: answer }}); }};
const theCode = () => "", lostAnswer = (e) => !!e.unreachable, hubText = (m) => m;
{auth}
{post}
{undo}
{unsure}
{end}
{save}
(async () => {{
  const posted = await postAuthJson("auth/change-password", {{}}).catch((e) => e);
  const stored = await saveStorage([], "[]", () => {{}}).catch((e) => e);
  const refused = await api().catch((e) => e);
  process.stdout.write(JSON.stringify({{ console: entAuthErrorText(posted), undo: undoWhy(refused),
    unsure: unsureSave(refused), storage: [stored.message, !!stored.unknown], shared: refused.text(""),
    bare: unconfirmedText("ent_db_unconfirmed"), other: unconfirmedText({{ error: "boom" }}) }}));
}})();
""")
    assert got == {"console": SENTENCE, "undo": SENTENCE, "unsure": True, "storage": [SENTENCE, True],
                   "shared": SENTENCE, "bare": SENTENCE, "other": ""}, got
