"""`restore --disaster` for a Hub on PostgreSQL: its own typed confirmation, which --yes never answers."""
from __future__ import annotations

from types import SimpleNamespace

from spoolwarden.enterprise.store.restore import command


def test_yes_never_answers_for_a_disaster_restore():
    said: list[str] = []                                            # what the owner was shown
    found = SimpleNamespace(host="h", created="c", kit="k", summary=lambda: {"files": 1})
    for typed, expected in (("", False), ("restore", True)):
        assert command._confirmed(None, found, yes=True, lost=False, ask=lambda _p: typed, out=said.append,
                                  disaster=True) is expected
    assert any("never-wider rules" in line for line in said)
