"""T04-8b review findings on the connector's sign-ins (C29): a lost Hub answer, revocations and a Hub that is away."""
from __future__ import annotations

import pytest

pytest.importorskip("mcp")

from spoolwarden import moved_store  # noqa: E402
from spoolwarden.enterprise.store.repos import connector  # noqa: E402
from spoolwarden.web import auth  # noqa: E402
from spoolwarden.web.slots import SlotError  # noqa: E402
from test_w01_t04_8b_1 import HubKit, _entry, _own_dirs, moved_pg  # noqa: E402,F401  (fixtures)


class LostAnswer(HubKit):
    """The Hub takes (`taken`) or never gets a change, and no answer comes back."""

    def __init__(self, taken: bool):
        super().__init__()
        self.taken = taken  # whether the change arrives

    def post(self, path, body):
        if not path.endswith("/change"):
            return super().post(path, body)
        if self.taken:
            super().post(path, body)
        raise SlotError("not reachable", code="unreachable")


def _rotate(store) -> None:
    with store.edit():
        store.d["refresh"].pop("old")
        store.d["used"]["old"] = _entry()
        store.d["refresh"]["new"] = _entry()
        store.save()


@pytest.mark.parametrize("taken", [True, False])
def test_a_rotation_whose_answer_is_lost(moved_pg, tmp_path, taken):
    with moved_store.write() as tx:
        connector.change(tx, {"refresh": {"old": _entry()}}, {}, actor="t")
    store = auth.Store(tmp_path / "oauth.json", kit=LostAnswer(taken))
    if taken:
        _rotate(store)
    else:
        with pytest.raises(SlotError):
            _rotate(store)
    with moved_store.read() as tx:
        assert set(connector.state(tx)["refresh"]) == ({"new"} if taken else {"old"})
