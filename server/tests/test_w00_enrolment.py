"""X0153: a failed factor write must not revive an accepted enrolment code."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from types import SimpleNamespace

import enterprise_seal
import pytest
from test_enterprise_c2_b_helper import ADMIN_PW, _call, _multiuser, enterprise_env  # noqa: F401

from test_enterprise_s1_factor_revoke_race import _seed_passkey

from spoolwarden.enterprise import root_mfa, users
from spoolwarden.enterprise.store.repos import credentials
from spoolwarden.helper import _auth_enrol


@pytest.mark.parametrize("challenge", [False, True], ids=["totp", "provider"])
def test_enrol_code_stays_consumed_after_factor_write_fails(enterprise_env, pg_store, monkeypatch, challenge):
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=True)
    uid = admin["id"]
    session, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")
    attempts = []

    def begin(code):
        return _call("enterprise_factor_enrol_begin", session, provider="totp", user_id=uid, enrol_code=code)

    def write_factor(tx, *args, **kwargs):
        result = original(tx, *args, **kwargs)
        attempts.append(result[0])
        if len(attempts) == 1:
            raise _auth_enrol.Refused(409, "fixture write interrupted", code="fixture_interrupted")
        return result

    original = credentials.begin_pending_totp
    monkeypatch.setattr(credentials, "begin_pending_totp", write_factor)
    if challenge:
        def start(tx, user, policy):
            cid, expiry = write_factor(tx, user.id, "enc:v2:Zml4dHVyZQ==", name="fixture", ttl_s=600)
            return SimpleNamespace(credential_id=cid, expires_at=expiry, data={})

        provider = SimpleNamespace(id="totp", roles={"second"}, credential_type="totp", helper_enrol_begin=start)
        monkeypatch.setattr(_auth_enrol, "_helper_provider", lambda name: provider)

    code, _ = root_mfa.issue_enrol_code(uid)
    assert begin(code).get("code") == "fixture_interrupted"
    with pg_store["helper"].read.helper() as tx:
        assert not credentials.list_meta(tx, uid, state="pending")
    replay = begin(code)
    assert replay.get("status") == 403 and replay.get("code") == "invalid_enrol_code"
    assert len(attempts) == 1
    fresh, _ = root_mfa.issue_enrol_code(uid)
    assert begin(fresh).get("ok")
    assert len(attempts) == 2


@pytest.fixture
def enrol_request(enterprise_env):
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=True)
    uid = admin["id"]
    session, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local")

    def begin(code):
        return _call("enterprise_factor_enrol_begin", session, provider="totp", user_id=uid, enrol_code=code)

    code, _ = root_mfa.issue_enrol_code(uid)
    return uid, code, begin


def test_invalid_submission_preserves_the_issued_code(enrol_request):
    _, code, begin = enrol_request
    assert begin("not-the-issued-code").get("code") == "invalid_enrol_code"
    assert begin(code).get("ok")


def test_database_failure_preserves_consumption(enrol_request, monkeypatch):
    _, code, begin = enrol_request
    writes = []

    def fail(tx, *args, **kwargs):
        writes.append(True)
        tx.cur.execute("SELECT 1 / 0")

    with monkeypatch.context() as patch:
        patch.setattr(credentials, "begin_pending_totp", fail)
        assert begin(code).get("ok") is False
    assert writes == [True]
    assert begin(code).get("code") == "invalid_enrol_code"


def test_concurrent_redemption_only_starts_one_factor(enrol_request, monkeypatch):
    _, code, begin = enrol_request
    gate = Barrier(2, timeout=30)
    reserve = _auth_enrol._reserve_helper_attempt

    def gated(*args, **kwargs):
        result = reserve(*args, **kwargs)
        gate.wait()
        return result

    monkeypatch.setattr(_auth_enrol, "_reserve_helper_attempt", gated)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(begin, [code, code]))
    assert sum(reply.get("ok") is True for reply in replies) == 1
    assert sum(reply.get("code") == "invalid_enrol_code" for reply in replies) == 1


@pytest.mark.parametrize("aal, expected", [(1, 401), (2, 403)])
def test_new_active_factor_prevents_first_enrolment_after_consumption(enterprise_env, pg_store, monkeypatch, aal, expected):
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    # Keep enrol_factor restrictions unchanged to isolate the factor check from policy changes.
    _multiuser(mfa_require_admins=False, mfa_require_all_local=False)
    uid = admin["id"]
    session, _ = enterprise_seal.mint_test_session(admin, kind="browser", auth_method="local", aal=aal)
    before = _auth_enrol._validate_helper_session(session)
    assert before is not None and not before.has_second_factor
    code, _ = root_mfa.issue_enrol_code(uid)
    write = _auth_enrol._helper_write_tx
    inserted = []

    @contextmanager
    def change_after_commit():
        with write() as tx:
            yield tx
        if not inserted:
            inserted.append(_seed_passkey(pg_store, uid))

    monkeypatch.setattr(_auth_enrol, "_helper_write_tx", change_after_commit)
    reply = _call("enterprise_factor_enrol_begin", session, provider="totp", user_id=uid, enrol_code=code)
    assert inserted
    assert reply.get("status") == expected
    after = _auth_enrol._validate_helper_session(session)
    if aal == 1:
        assert after is None
        assert reply.get("error") == "enterprise session required"
    else:
        assert after is not None and after.has_second_factor
        assert after.session_id == before.session_id and after.restrictions == before.restrictions
        assert reply.get("error") == "enrolment requirements changed, start again"
    with pg_store["helper"].read.helper() as tx:
        assert not credentials.list_meta(tx, uid, state="pending")
