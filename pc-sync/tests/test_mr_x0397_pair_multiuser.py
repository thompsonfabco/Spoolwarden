"""RTA-X0397 (client half): pairing a PC with a Hub whose Enterprise multi-user login refuses device links.

The Hub answers the new pairing's first call with 403 `legacy_tokens_disabled`. Until the Hub has a pairing path for
PC Sync in that mode (server side), the PC says what happened and the way forward an admin has today, instead of only
"Not paired: server said 403 ...".
"""
from __future__ import annotations

from test_cli import _dirs, _link, _main, _respond, paths, srv  # noqa: F401
from test_pair_and_status_honest import other  # noqa: F401

from sw_sync import statexml

REFUSAL = {"error": "legacy_tokens_disabled",
           "message": "Enterprise multi-user mode requires user authentication"}  # the Hub's answer (middleware)


def _multiuser(m, p, b):
    if p.startswith("/api/sync/"):
        return 403, "application/json", REFUSAL
    return _respond(m, p, b)


def test_a_multiuser_hub_s_refusal_names_the_way_forward(paths, other, capsys):  # noqa: F811
    hub = other(_multiuser)
    assert _main(paths, "pair", stdin=_link(hub) + "\n") == 1
    out = capsys.readouterr().out
    dirs = _dirs(paths)
    assert not dirs.token.exists() and not statexml.exists(dirs.pair_aside)
    assert "multi-user" in out
    assert "sudo spoolwarden enterprise devices --legacy allow" in out
    assert "expired" not in out
