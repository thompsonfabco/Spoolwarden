"""The admin-login-lost state is also checked at service start (A1-14): when the kit server starts, its Enterprise
scheduler asks the root helper (op `enterprise_admin_sign_in_check`, the accounts are the helper role's) to run the
state check the maintenance pass runs. A start with multi-user login on and no built-in administrator who can sign
in raises the condition and its Checks row at once, not at the next maintenance pass.

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

import pytest
from test_enterprise_a1_alarm_state import (  # noqa: F401  (enterprise_env is an autouse fixture)
    ADMIN_PW,
    _of,
    _policy,
    _row,
    _set_active_unchecked,
    enterprise_env,
)

from spoolwarden import helper as setup_helper, status
from spoolwarden.enterprise import scheduler, siem, users
from spoolwarden.enterprise.auth import helper_client


@pytest.fixture
def start(monkeypatch):
    """The kit server's start of its Enterprise scheduler, as a process that is not root (it asks the helper), with
    one tick that does nothing and stops the loop."""
    asked: list[dict] = []

    def via_helper(req):
        asked.append(dict(req))
        return setup_helper.handle(req)

    helper_client.set_transport(via_helper)
    monkeypatch.setattr(scheduler, "_root", lambda: False)
    monkeypatch.setattr(siem, "start", lambda: None)
    monkeypatch.setattr(siem, "stop", lambda timeout=5.0: None)

    def one_tick() -> dict:
        scheduler._STOP_EVENT.set()
        return {}
    monkeypatch.setattr(scheduler, "run_once", one_tick)

    def run() -> None:
        scheduler.start(interval_s=3600.0)
        thread = scheduler._THREAD
        assert thread is not None
        thread.join(timeout=60)
        assert not thread.is_alive()
        scheduler.stop()

    run.asked = asked
    yield run
    scheduler.stop()


def test_a1_14_a_start_with_none_who_can_sign_in_raises_the_condition(start):
    """Before: the service start checked nothing; the condition waited for the next maintenance pass (up to about
    17 minutes after a boot or a `--disaster` restore)."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _policy(multiuser_login=True)
    _set_active_unchecked(boss["id"], False)                    # as a --disaster restore can leave it
    assert not users.admin_sign_in_condition_raised()

    start()

    assert [r["op"] for r in start.asked] == ["enterprise_admin_sign_in_check"]
    assert users.admin_sign_in_condition_raised()
    row = _row()
    assert row.state == status.FAIL and row.key == "hub.admin-sign-in"
    lost = _of("enterprise.admin_login_lost")
    assert len(lost) == 1 and lost[0]["data"].get("reason") == "service_start", lost

    start()                                                      # a second start: still raised, alerted once
    assert len(_of("enterprise.admin_login_lost")) == 1

    _set_active_unchecked(boss["id"], True)
    start()                                                      # one can sign in again: cleared at start
    assert not users.admin_sign_in_condition_raised()
    assert _row().state == status.OK


def test_a1_14_a_start_with_multi_user_login_off_raises_nothing(start):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _set_active_unchecked(boss["id"], False)
    start()
    assert not users.admin_sign_in_condition_raised()
    assert _of("enterprise.admin_login_lost") == []


def test_a1_14_the_start_check_answers_nothing_about_the_accounts():
    """The op the kit server calls at start says nothing about the accounts; the Checks row and the alert do."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _policy(multiuser_login=True)
    reply = setup_helper.handle({"op": "enterprise_admin_sign_in_check", "client": "loopback"})
    assert reply == {"ok": True, "status": 200}, reply
