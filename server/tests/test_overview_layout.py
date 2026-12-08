"""Personal Overview layouts, checked against authenticated request state on every read and save."""
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from spoolwarden.setup_console.overview_layout import WIDGETS, _layout, normalize
from spoolwarden.setup_page import Refused
from fakes.workshop_hub import hub_app  # noqa: F401 -- complete disposable Hub
from test_setup_page import CODE


def test_account_isolation_revisions_and_optional_widgets(monkeypatch, tmp_path):
    monkeypatch.setenv("FK_STATE", str(tmp_path))

    def account(uid):
        p = SimpleNamespace(type="user", id=uid, session_id="valid")
        return SimpleNamespace(state=SimpleNamespace(principal=p, enterprise_user={"user_id": uid}))

    a, b = account("a"), account("b")
    first = _layout(a)
    update = {"revision": first["revision"], "widgets": [{"id": "environment", "visible": False}]}
    saved = _layout(a, update)
    assert saved["widgets"][0] == update["widgets"][0]
    assert _layout(account("a")) == saved
    assert _layout(b)["widgets"] == normalize([])
    with pytest.raises(Refused) as conflict:
        _layout(b, update)
    assert conflict.value.status == 409
    with pytest.raises(Refused):
        _layout(a, update)
    reset = _layout(a, {"revision": saved["revision"], "widgets": []})
    assert [w["id"] for w in reset["widgets"] if w["visible"]] == list(WIDGETS)
    expired = SimpleNamespace(state=SimpleNamespace(enterprise_user=None, multiuser_login=True))
    assert not _layout(expired)["editable"]
    with pytest.raises(Refused):
        _layout(expired, update)


@pytest.mark.parametrize("rows", [[{"id": "checks", "visible": 1}], [{"id": "bogus", "visible": True}],
                                  [{"id": "low", "visible": True}] * 2, "bad"])
def test_invalid_layout_rejected(rows):
    with pytest.raises(ValueError):
        normalize(rows)


def test_browser_profile_and_guarded_route(hub_app):  # noqa: F811
    def client():
        return TestClient(hub_app[0], base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    one, two = client(), client()
    path = "/setup/api/overview/layout"
    old = one.get(path).json()
    change = {"revision": old["revision"], "widgets": [{"id": "usage", "visible": False}]}
    headers = {"Origin": "https://127.0.0.1"}
    assert one.post(path, json=change, headers=headers).status_code != 200
    result = one.post(path, json={**change, "code": CODE}, headers=headers)
    assert result.status_code == 200
    assert one.get(path).json()["widgets"][0] == change["widgets"][0]
    assert two.get(path).json() == old
