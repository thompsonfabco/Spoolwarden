"""The setup console's Logs tab and the helper's journal op: a closed list of units, an argument list, the code first."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from test_setup_page import CODE, Helper, client, env, make, post  # noqa: F401

from spoolwarden import cli, config, helper as setup_helper, modules, redact
from spoolwarden.helper import _jobs as helper_jobs

UNIT = "filament-kit.service"       # a service of this Hub
STATIC = Path(cli.__file__).parent.parent / "setup_static"
STRINGS = json.loads((Path(__file__).resolve().parents[2] / "strings" / "en.json").read_text(encoding="utf-8"))


class Mgr:
    def sync(self):
        pass

    def state(self, serial):
        return None


@pytest.fixture
def app(env):  # noqa: F811
    return make(env, Helper(), Mgr())


@pytest.fixture
def journal(env, monkeypatch):  # noqa: F811
    """journalctl stands in: records its arguments, and setup_helper thinks systemd is here."""
    monkeypatch.delenv("FK_NO_SYSTEMD")
    calls = []
    out = {"stdout": "line one\nline two\n", "rc": 0}

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, out["rc"], stdout=out["stdout"].encode(), stderr=b"oops")
    monkeypatch.setattr(subprocess, "run", run)
    return calls, out


def test_the_units_are_the_services_of_the_modules_that_are_on(app):
    units = client(app).get("/setup/api/logs/units").json()["units"]
    assert "filament-kit.service" in units and "spoolman.service" not in units       # the inventory runs inside the Hub's own service now
    assert all(u.endswith(".service") and "@" not in u for u in units)
    assert "spoolman.service" not in setup_helper.journal_units(config.load())
    cfg = config.load()
    before = setup_helper.journal_units(cfg)
    gone = next(n for n, m in modules.MODULES.items() if n != "server" and cfg["modules"].get(n) and m.units
                and set(setup_helper.journal_units({**cfg, "modules": {**cfg["modules"], n: False}})) < set(before))
    cfg["modules"][gone] = False                       # a unit leaves the list when its module is switched off
    config.save(cfg)
    assert set(setup_helper.journal_units(config.load())) < set(before)


def test_reading_needs_the_code(app, journal):
    calls, _ = journal
    body = {"unit": "filament-kit.service"}
    assert post(client(app), "logs", body, code=None).status_code in (401, 403)
    assert post(client(app), "logs", body, code="0000-0000").status_code == 403
    assert calls == []


def test_it_runs_journalctl_with_an_argument_list(app, journal):
    calls, _ = journal
    r = post(client(app), "logs", {"unit": "filament-kit.service", "lines": 50})
    assert r.status_code == 200
    assert r.json() == {"unit": "filament-kit.service", "text": "line one\nline two\n", "truncated": False}
    cmd, kw = calls[0]
    # more lines than asked for: a secret in the first of the 50 is known by what stands before it
    assert cmd == ["journalctl", "-u", UNIT, "-n", str(50 + redact.SPAN), "-o", "short-iso", "--no-pager"]
    assert not kw.get("shell") and kw["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize("unit", ["ssh.service", "filament-kit.service; rm -rf /", "../x", "-f", "", 5, None,
                                  "filament-kit-setup@.service"])
def test_any_other_unit_is_refused(app, journal, unit):
    calls, _ = journal
    assert post(client(app), "logs", {"unit": unit}).status_code == 400
    assert calls == []


def test_a_unit_of_a_module_that_is_off_is_refused(app, journal):
    calls, _ = journal
    cfg = config.load()
    cfg["modules"]["spoolman"] = False
    config.save(cfg)
    assert post(client(app), "logs", {"unit": "spoolman.service"}).status_code == 400
    assert calls == []


@pytest.mark.parametrize("lines", [0, -1, 201, "50", 1.5, True, None])
def test_lines_is_a_number_up_to_200(app, journal, lines):
    calls, _ = journal
    assert post(client(app), "logs", {"unit": "filament-kit.service", "lines": lines}).status_code == 400
    assert calls == []


def test_long_output_keeps_its_end_on_a_whole_line(app, journal):
    _, out = journal
    out["stdout"] = "".join(f"line {i:06d}\n" for i in range(20000))     # 240 KB
    r = post(client(app), "logs", {"unit": "filament-kit.service"}).json()
    assert r["truncated"] is True and len(r["text"]) <= helper_jobs.JOURNAL_MAX
    assert r["text"].startswith("line ") and r["text"].endswith("line 019999\n")


STAMP = "2026-12-20T08:00:00-0500 hub spoolwarden[1]: "     # what the journal puts before a line


def test_secrets_are_taken_out_of_the_services_log_and_addresses_stay(app, journal):
    _, out = journal
    out["stdout"] = "".join(STAMP + line + "\n" for line in (
        "printer 00M09A123456789 at 10.20.30.11:8883", "cannot reach http://bob:HUSH1@hub.lan:8765/api", "password:", "HUSH2 HUSH3",
        "-----BEGIN PRIVATE KEY-----", "MIIEHUSH4", "-----END PRIVATE KEY-----", "ready"))
    text = post(client(app), "logs", {"unit": UNIT}).json()["text"]
    assert "HUSH" not in text and text.endswith(STAMP + "ready\n") and text.count("\n") == 8
    assert "printer 00M09A123456789 at 10.20.30.11:8883" in text and "http://hub.lan:8765/api" in text


@pytest.mark.parametrize("end", ["\n", ""])
def test_a_secret_whose_name_is_before_the_first_line_shown_is_hidden_too(app, journal, end):
    _, out = journal
    rows = [f"line {i}" for i in range(redact.SPAN - 1)] + ["password:", "HUSH"] + [f"shown {i}" for i in range(49)]
    out["stdout"] = "\n".join(STAMP + row for row in rows) + end
    r = post(client(app), "logs", {"unit": UNIT, "lines": 50}).json()
    shown = r["text"].splitlines()
    assert len(shown) == 50 and shown[0] == STAMP + redact.HIDDEN and shown[-1] == STAMP + "shown 48" and r["truncated"] is False


def test_a_secret_at_the_size_limit_is_not_shown(app, journal):
    _, out = journal
    for before in range(helper_jobs.JOURNAL_MAX - 60, helper_jobs.JOURNAL_MAX + 60, 7):
        out["stdout"] = "first\n" + STAMP + 'password="HUSH1\n' + STAMP + 'HUSH2 HUSH3"\n' + "x" * before + "\n"
        r = post(client(app), "logs", {"unit": UNIT}).json()
        assert "HUSH" not in r["text"], before


def test_a_failed_read_says_so_with_no_journal_text(app, journal):
    _, out = journal
    out.update(stdout="", rc=1)
    r = post(client(app), "logs", {"unit": "filament-kit.service"})
    assert r.status_code == 500 and "oops" not in r.text


def test_bad_bytes_do_not_break_the_reply(app, journal, monkeypatch):
    monkeypatch.setattr(subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b"ok \xff\xfe end\n", stderr=b""))
    assert "ok" in post(client(app), "logs", {"unit": "filament-kit.service"}).json()["text"]


def test_with_no_systemd_there_is_nothing_to_read(app):
    r = post(client(app), "logs", {"unit": "filament-kit.service"})
    assert r.status_code == 200 and r.json()["text"] == ""


def test_the_page_has_the_tab():
    assert 'logs: ["nav_logs", "logs", () => [logsTab]]' in (STATIC / "setup.js").read_text(encoding="utf-8")
    src = (STATIC / "setup_logs.js").read_text(encoding="utf-8")
    assert 'api("logs/units")' in src and "code: theCode()" in src and "needCode(" in src and "innerHTML" not in src
    assert CODE


def test_the_section_is_the_designed_one():
    """The design, Hub page: a labelled service select, Lines as a segmented 50 | 100 | 200, the log in a code block with Copy, the
    locked line and Unlock and show; its texts come from the catalogue (no literal in the script)."""
    src = (STATIC / "setup_logs.js").read_text(encoding="utf-8")
    assert "SW.field(" in src and 'type: "select"' in src and "SW.segmented(" in src
    assert "const LOG_LINES = [50, 100, 200];" in src and 'value: "100"' in src
    assert 'class: "code"' in src and '"code__text"' in src and 'action: text ? "copy" : null' in src
    for key in ("logs_service", "logs_lines", "logs_locked", "logs_unlock_show", "logs_show_again", "logs_truncated",
                "logs_empty", "logs_read_error", "common_copy", "common_reading"):
        assert f'"{key}"' in src and key in STRINGS
    assert "code: theCode()" in src and "needCode(" in src
    assert 'textContent: "' not in src and "SW.t(" in src
