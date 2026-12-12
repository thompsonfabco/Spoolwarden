"""RTA-X0262: `local-intake install` answered no (or with the end of input) exits 5, as every other question of the
command line does after a no, not 0; under --json without --yes it is one refusal document."""
from __future__ import annotations

import json

import pytest

from spoolwarden import cli, output
from spoolwarden.cli import cmd_intake, common as cli_common, context


@pytest.fixture
def install_asked(monkeypatch):
    """`local-intake install` up to its question, with nothing downloaded or installed."""
    from spoolwarden import local_intake_install as lii
    plan = {"tier": "cpu", "tiers": ["cpu"], "version": "0.2.1"}
    installed = []
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(cmd_intake, "_resolve_install_plan",
                        lambda cfg, lii_, lr, tier, version, planned, fetcher: (plan, tier, version))
    monkeypatch.setattr(lii, "plan_text", lambda p: ["PLAN LINE"])
    monkeypatch.setattr(lii, "install", lambda *a, **k: installed.append(True) or pytest.fail("installed"))
    return installed


@pytest.mark.parametrize("answer", [None, "n", "", "maybe"])
def test_x0262_install_answered_no_exits_as_cancelled(install_asked, monkeypatch, capsys, answer):
    monkeypatch.setattr(cli_common, "_ask", lambda prompt: answer)
    assert cmd_intake.cmd_local_intake_install("cpu", None, False) == output.CANCELLED
    assert "Nothing was installed." in capsys.readouterr().out and not install_asked


def test_x0262_install_under_json_without_yes_is_one_refusal_document(install_asked, capsys):
    rc = cli.main(["--json", "local-intake", "install"])
    out = capsys.readouterr().out
    assert rc == output.USAGE and "PLAN LINE" not in out
    assert json.loads(out)["ok"] is False
