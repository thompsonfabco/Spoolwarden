"""B3: cookie names after the rename.

New names: the seven in `spoolwarden.newnames`. The device marker and the trusted-computer token are set under both names and
read old name first; the other five are set under the new name only and read new name first, the old name only when the
new one is missing. Every read goes through one helper per cookie; a scan fails on a direct read anywhere else."""
from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.responses import Response

from spoolwarden import camera_ticket, newnames, trusted
from spoolwarden.enterprise import sessions, users
from spoolwarden.enterprise.users import roles_binding
from spoolwarden.setup_console.enterprise import context
from spoolwarden.setup_page import Refused
from spoolwarden.station import page as station_page

OLD_NAMES = {"__Host-fk_session", "__Host-fk_device", "__Host-fk_sso_nonce", "__Host-fk_consent", "fk_setup_trusted",
             "fk_setup_camera", "fk_station_session"}      # every cookie name from before the rename
NEW_NAMES = {newnames.SESSION_COOKIE, newnames.DEVICE_COOKIE, newnames.SSO_NONCE_COOKIE, newnames.CONSENT_COOKIE, newnames.TRUSTED_COOKIE,
             newnames.CAMERA_COOKIE, newnames.STATION_COOKIE}      # the same seven under the new scheme
MARKER_OLD = "M" * 32       # a device marker as an older release set it
MARKER_NEW = "N" * 32       # a device marker as this release set it
TOKEN_A, TOKEN_B = "A" * 43, "B" * 43      # two trusted-computer tokens (43 characters of the token alphabet)
SRC = Path(__file__).resolve().parents[1] / "spoolwarden"      # the production package the scan reads


def _set_cookie_names(resp: Response) -> list[str]:
    """The names of every Set-Cookie header on a response, in order."""
    return [h.split("=", 1)[0] for h in resp.headers.getlist("set-cookie")]


def _jar(resp: Response) -> dict[str, str]:
    """What a browser would keep from a response's Set-Cookie headers (an emptied cookie is dropped)."""
    jar: dict[str, str] = {}
    for h in resp.headers.getlist("set-cookie"):
        name, _, rest = h.partition("=")
        value = rest.split(";", 1)[0]
        if value and 'max-age=0' not in h.lower():
            jar[name] = value
    return jar


def _req(cookies: dict) -> SimpleNamespace:
    """A request with just cookies."""
    return SimpleNamespace(cookies=cookies)


# ---- the names ---------------------------------------------------------------------------------------------------

def test_the_constants_hold_the_new_scheme_and_keep_the_old_names():
    assert sessions.SESSION_COOKIE == newnames.SESSION_COOKIE and sessions.LEGACY_SESSION_COOKIE == "__Host-fk_session"
    assert users.DEVICE_COOKIE == newnames.DEVICE_COOKIE and roles_binding.LEGACY_DEVICE_COOKIE == "__Host-fk_device"
    assert context._SSO_NONCE_COOKIE == newnames.SSO_NONCE_COOKIE and context._LEGACY_SSO_NONCE_COOKIE == "__Host-fk_sso_nonce"
    assert context._CONSENT_COOKIE == newnames.CONSENT_COOKIE and context._LEGACY_CONSENT_COOKIE == "__Host-fk_consent"
    assert trusted.COOKIE == newnames.TRUSTED_COOKIE and trusted.LEGACY_COOKIE == "fk_setup_trusted"
    assert camera_ticket.COOKIE_NAME == newnames.CAMERA_COOKIE and camera_ticket.LEGACY_COOKIE_NAME == "fk_setup_camera"
    assert station_page.COOKIE == newnames.STATION_COOKIE and station_page.LEGACY_COOKIE == "fk_station_session"


# ---- session: new first, old only when the new one is missing ---------------------------------------------------

def test_session_token_reads_new_first_and_old_only_when_new_is_missing():
    assert sessions.session_token({"__Host-fk_session": "old"}) == "old"
    assert sessions.session_token({newnames.SESSION_COOKIE: "new"}) == "new"
    assert sessions.session_token({"__Host-fk_session": "old", newnames.SESSION_COOKIE: "new"}) == "new"
    assert sessions.session_token({"__Host-fk_session": "old", newnames.SESSION_COOKIE: ""}) == "old"
    assert sessions.session_token({}) is None


def test_the_session_cookie_is_set_under_the_new_name_only_and_cleared_under_both():
    resp = Response()
    context._set_session_cookie(resp, "fks_tok", 600)
    assert _set_cookie_names(resp) == [newnames.SESSION_COOKIE]
    gone = Response()
    context._clear_session_cookie(gone)
    assert sorted(_set_cookie_names(gone)) == ["__Host-fk_session", newnames.SESSION_COOKIE]


# ---- device marker: old first, new when old is missing or invalid; set under both -------------------------------

def test_device_marker_reads_old_first_then_new_when_old_is_missing_or_invalid():
    both = {"__Host-fk_device": MARKER_OLD, newnames.DEVICE_COOKIE: MARKER_NEW}
    assert roles_binding.device_cookie_marker(both) == MARKER_OLD
    assert roles_binding.device_cookie_marker({newnames.DEVICE_COOKIE: MARKER_NEW}) == MARKER_NEW
    assert roles_binding.device_cookie_marker({"__Host-fk_device": "bad!", newnames.DEVICE_COOKIE: MARKER_NEW}) == MARKER_NEW
    assert roles_binding.device_cookie_marker({"__Host-fk_device": MARKER_OLD, newnames.DEVICE_COOKIE: "bad!"}) == MARKER_OLD
    assert roles_binding.device_cookie_marker({"__Host-fk_device": "bad!", newnames.DEVICE_COOKIE: "bad!"}) == ""
    assert roles_binding.device_cookie_marker({}) == ""


def test_the_device_marker_is_set_under_both_names_only_when_it_changed():
    resp = Response()
    context._set_device_cookie(resp, MARKER_NEW, "")
    assert sorted(_set_cookie_names(resp)) == ["__Host-fk_device", newnames.DEVICE_COOKIE]
    assert set(_jar(resp).values()) == {MARKER_NEW}
    same = Response()
    context._set_device_cookie(same, MARKER_NEW, MARKER_NEW)
    assert _set_cookie_names(same) == []


def test_new_code_then_old_code_resets_the_device_cookie_then_new_code_keeps_the_binding():
    browser: dict[str, str] = {}
    first = Response()                                  # new code signs the browser in
    context._set_device_cookie(first, MARKER_NEW, roles_binding.device_cookie_marker(browser))
    browser.update(_jar(first))
    assert roles_binding.device_cookie_marker(browser) == MARKER_NEW
    browser["__Host-fk_device"] = MARKER_OLD            # a rolled-back release re-sets the device marker (old name only)
    assert roles_binding.device_cookie_marker(browser) == MARKER_OLD     # new code again: the old name, kept current, wins
    again = Response()                                  # a sign-in with that marker already held sets nothing new
    context._set_device_cookie(again, MARKER_OLD, roles_binding.device_cookie_marker(browser))
    assert _set_cookie_names(again) == []


# ---- trusted computer: old first, new when old is missing or invalid; set under both ----------------------------

def test_trusted_token_reads_old_first_then_new_when_old_is_missing_or_invalid():
    assert trusted.cookie_token({"fk_setup_trusted": TOKEN_A, newnames.TRUSTED_COOKIE: TOKEN_B}) == TOKEN_A
    assert trusted.cookie_token({newnames.TRUSTED_COOKIE: TOKEN_B}) == TOKEN_B
    assert trusted.cookie_token({"fk_setup_trusted": "short", newnames.TRUSTED_COOKIE: TOKEN_B}) == TOKEN_B
    assert trusted.cookie_token({"fk_setup_trusted": "short"}) == "short"      # the caller checks the form
    assert trusted.cookie_token({}) is None


def test_the_trusted_cookie_is_set_and_cleared_under_both_names():
    resp = Response()
    trusted.set_cookie(resp, TOKEN_A)
    assert sorted(_set_cookie_names(resp)) == ["fk_setup_trusted", newnames.TRUSTED_COOKIE]
    assert set(_jar(resp).values()) == {TOKEN_A}
    gone = Response()
    trusted.clear_cookie(gone)
    assert sorted(_set_cookie_names(gone)) == ["fk_setup_trusted", newnames.TRUSTED_COOKIE]


# ---- consent and sign-in nonce: new first, set new only, cleared under both -------------------------------------

def test_an_old_consent_cookie_does_not_override_a_consent_changed_on_new_code():
    user = {"username": "u", "user_id": "1"}
    stale = {"__Host-fk_consent": "stale-old-bind"}
    first = context._pkce_consent_reply(user, "pc-sync", "c" * 43, "http://127.0.0.1:5000/cb", "s1")
    assert _set_cookie_names(first) == [newnames.CONSENT_COOKIE]                         # set under the new name only
    rec_id = re.search(r"id=([^&;\s]+)", first.headers["location"]).group(1)
    jar = {**stale, **_jar(first)}                                                   # old cookie still in the browser
    assert context._consent_bind(jar) == jar[newnames.CONSENT_COOKIE] != "stale-old-bind"
    assert context._consent_record(_req(jar), rec_id, pop=False)["state"] == "s1"    # the new choice is used
    changed = context._pkce_consent_reply(user, "pc-sync", "c" * 43, "http://127.0.0.1:5000/cb", "s2")
    rec_id2 = re.search(r"id=([^&;\s]+)", changed.headers["location"]).group(1)
    jar = {**stale, **_jar(changed)}
    assert context._consent_record(_req(jar), rec_id2, pop=True)["state"] == "s2"
    with pytest.raises(Refused) as refused:                                          # the old cookie alone is no proof
        context._consent_record(_req(stale), rec_id, pop=False)
    assert refused.value.status == 403


def test_consent_and_nonce_read_old_only_when_new_is_missing_and_clear_both():
    assert context._consent_bind({"__Host-fk_consent": "o"}) == "o"
    assert context._consent_bind({"__Host-fk_consent": "o", newnames.CONSENT_COOKIE: "n"}) == "n"
    assert context._sso_nonce({"__Host-fk_sso_nonce": "o"}) == "o"
    assert context._sso_nonce({"__Host-fk_sso_nonce": "o", newnames.SSO_NONCE_COOKIE: "n"}) == "n"
    assert context._sso_nonce({}) == "" and context._consent_bind({}) == ""
    gone = Response()
    context._delete_consent(gone)
    context._delete_sso_nonce(gone, "none")
    assert sorted(_set_cookie_names(gone)) == sorted(["__Host-fk_consent", newnames.CONSENT_COOKIE,
                                                      "__Host-fk_sso_nonce", newnames.SSO_NONCE_COOKIE])


# ---- camera session and station session: new first, old when new is missing -------------------------------------

def test_camera_session_id_reads_new_first():
    assert camera_ticket.session_id_from({"fk_setup_camera": "o"}) == "o"
    assert camera_ticket.session_id_from({"fk_setup_camera": "o", newnames.CAMERA_COOKIE: "n"}) == "n"
    assert camera_ticket.session_id_from({}) is None
    assert camera_ticket.session_cookie("P1", "abc")["name"] == newnames.CAMERA_COOKIE      # set under the new name only


def test_station_session_accepts_either_name_and_prefers_the_new_one():
    now = [1000.0]
    access = station_page.Access(lambda: b"k" * 32, clock=lambda: now[0])
    sid = access.open_session(access.new_ticket())
    other = access.open_session(access.new_ticket())
    assert access.session_ok(f"fk_station_session={sid}") and access.session_ok(f"{newnames.STATION_COOKIE}={sid}")
    assert access.session_ok(f"fk_station_session={other}; {newnames.STATION_COOKIE}={sid}")       # the new one decides
    assert not access.session_ok(f"fk_station_session={sid}; {newnames.STATION_COOKIE}=nope")      # old cannot override new
    assert not access.session_ok("fk_station_session=guess") and not access.session_ok(None)
    assert station_page.cookie_header(sid).startswith(f"{newnames.STATION_COOKIE}=")                # set under the new name only


# ---- no direct read of a cookie constant outside the helpers ----------------------------------------------------

COOKIE_CONSTANTS = {"SESSION_COOKIE", "LEGACY_SESSION_COOKIE", "DEVICE_COOKIE", "LEGACY_DEVICE_COOKIE",
                    "_SSO_NONCE_COOKIE", "_LEGACY_SSO_NONCE_COOKIE", "_CONSENT_COOKIE", "_LEGACY_CONSENT_COOKIE",
                    "COOKIE_NAME", "LEGACY_COOKIE_NAME", "LEGACY_COOKIE"}      # constants that hold a renamed cookie
BARE_COOKIE_FILES = {"trusted.py", "station/page.py"}      # where a bare `COOKIE` is one of the renamed cookies
HELPERS = {"session_token", "device_cookie_marker", "cookie_token", "session_id_from", "_sso_nonce", "_consent_bind"}      # the functions allowed to read a renamed cookie directly


def _is_cookie_arg(node: ast.AST, rel: str) -> bool:
    """True when `node` names one of the renamed cookies, by constant or by literal."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and node.value in OLD_NAMES | NEW_NAMES
    last = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""
    return last in COOKIE_CONSTANTS or (last == "COOKIE" and rel in BARE_COOKIE_FILES)


def direct_cookie_reads(source: str, rel: str) -> list[int]:
    """Line numbers of `<x>.cookies.get(<cookie>)`, `cookies.get(<cookie>)` and `cookies[<cookie>]` that are not inside a
    helper function."""
    found: list[int] = []

    def is_cookies(node: ast.AST) -> bool:
        return (isinstance(node, ast.Attribute) and node.attr == "cookies") or (isinstance(node, ast.Name) and node.id == "cookies")

    def walk(node: ast.AST, in_helper: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            in_helper = in_helper or node.name in HELPERS
        if not in_helper:
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                    and is_cookies(node.func.value) and node.args and _is_cookie_arg(node.args[0], rel)):
                found.append(node.lineno)
            elif isinstance(node, ast.Subscript) and is_cookies(node.value) and _is_cookie_arg(node.slice, rel):
                found.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, in_helper)

    walk(ast.parse(source), False)
    return found


def test_the_scan_catches_a_direct_read_and_lets_a_helper_through():
    bad = "def f(request):\n    return request.cookies.get(sessions.SESSION_COOKIE)\n"
    sub = "def f(request):\n    return request.cookies[sessions.SESSION_COOKIE]\n"
    bare = "def f(request):\n    return request.cookies[COOKIE]\n"
    lit = "def f(request):\n    return request.cookies.get('__Host-fk_consent')\n"
    ok = "def session_token(cookies):\n    return cookies.get(SESSION_COOKIE)\n"
    assert direct_cookie_reads(bad, "x.py") == [2]
    assert direct_cookie_reads(sub, "x.py") == [2] and direct_cookie_reads(sub.replace("sessions.SESSION_COOKIE", "k"), "x.py") == []
    assert direct_cookie_reads(lit, "x.py") == [2]
    assert direct_cookie_reads(ok, "x.py") == []
    assert direct_cookie_reads(bare, "x.py") == [] and direct_cookie_reads(bare, "trusted.py") == [2]


def test_no_module_reads_a_renamed_cookie_outside_its_helper():
    hits = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        hits += [f"{rel}:{line}" for line in direct_cookie_reads(path.read_text(encoding="utf-8"), rel)]
    assert hits == [], "read a cookie through its helper (sessions.session_token, roles_binding.device_cookie_marker, " \
                       "trusted.cookie_token, camera_ticket.session_id_from, context._sso_nonce, context._consent_bind)"
