"""X0397 pairing and sign-in under Enterprise multi-user login."""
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
    assert "Update the Hub for scoped PC pairing" in out
    assert "devices --legacy allow" not in out
    assert "expired" not in out


def test_a_scoped_pairing_saves_the_device_before_enterprise_login(paths, other, capsys):  # noqa: F811
    def respond(method, path, body):
        if path == "/api/info":
            return 200, "application/json", {
                "name": "test Hub", "api": 1, "enterprise": {"enabled": True, "login_required": True},
            }
        if path == "/api/sync/state?pairing=1":
            return 200, "application/json", {"you": "scoped-pc", "login_required": True}
        return _respond(method, path, body)

    hub = other(respond)
    assert _main(paths, "pair", stdin=_link(hub) + "\n") == 0
    assert _dirs(paths).token.exists()
    assert "Run 'spoolwarden-sync login'" in capsys.readouterr().out
    assert any(r["path"] == "/api/sync/state?pairing=1" and r["pc"] is None for r in hub.requests)
