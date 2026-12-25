"""A background job's log in Service logs: what there is to read about the job, always redacted, also after another job has taken
the log's place, and after a start that failed.

Owns the Hub's side without Enterprise. Who may read it under multi-user login is in test_enterprise_job_logs.py, the page in
test_hub_job_start.py."""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from spoolwarden import helper as setup_helper
from spoolwarden import redact
from spoolwarden.helper import _jobs as helper_jobs, ops_system
from test_console_core import CODE, app, client, env, helper, post, write_log  # noqa: F401

BACKUP = setup_helper.job_unit("backup")      # the unit of the backup job
SECRETS = ("hunter2-in-the-log", "192.168.50.77", "sk-ant-planted-key")      # what must never be read here
# log output that holds each secret in a form the reader must hide
SECRET_LINES = f"password={SECRETS[0]}\nprinter at {SECRETS[1]}\nkey {SECRETS[2]}\n"


def _say(words: str) -> list[str]:
    """A job's command that prints `words`."""
    return [sys.executable, "-c", f"print({words!r})"]


def _read(app, unit=BACKUP, **kw):  # noqa: F811
    return post(client(app), "job/unit", {"unit": unit, **kw})


def test_every_job_is_listed_beside_the_services_not_among_them(app):  # noqa: F811
    c = client(app)
    assert c.get("/setup/api/job/units").json()["units"] == [setup_helper.job_unit(n) for n in setup_helper.JOBS]
    assert not any("@" in u for u in c.get("/setup/api/logs/units").json()["units"])


def test_the_log_another_job_has_replaced_is_still_read_under_its_own_job(app):  # noqa: F811
    setup_helper.run_job("backup", _say("the first backup"))
    setup_helper.run_job("backup", _say("the second backup"))
    both = _read(app).json()
    assert both["unit"] == BACKUP and both["text"].index("the first backup") < both["text"].index("the second backup")
    setup_helper.run_job("check", _say("a check"))
    kept = _read(app).json()["text"]
    assert "the second backup" in kept and "==> finished (exit 0)" in kept and "a check" not in kept and "==> run" not in kept
    check = _read(app, setup_helper.job_unit("check")).json()["text"]
    assert "a check" in check and "backup" not in check


def test_a_secret_in_a_job_log_is_hidden_now_and_after_the_next_job(app):  # noqa: F811
    setup_helper.run_job("backup", _say(SECRET_LINES + "the end"))
    for _ in range(2):
        text = _read(app).json()["text"]
        assert "the end" in text and "printer at <hidden>" in text and not any(s in text for s in SECRETS), text
        setup_helper.run_job("check", _say("a check"))
    kept = helper_jobs.kept_log("backup").read_text(encoding="utf-8")
    assert "the end" in kept and not any(s in kept for s in SECRETS)


def test_the_number_of_lines_never_cuts_a_secret_from_the_word_that_marks_it(app):  # noqa: F811
    """`password:` ends one line and its value is the next one: the last two lines alone do not say what the value is."""
    write_log(setup_helper.header("backup") + f"\npassword:\n{SECRETS[0]}\n==> finished (exit 0)\n")
    for lines in (1, 2, 3):
        assert SECRETS[0] not in _read(app, lines=lines).json()["text"], lines


def test_a_line_that_is_still_being_written_is_left_out(app):  # noqa: F811
    write_log(setup_helper.header("backup") + "\ncomplete\nprinter at 192.168.5")
    text = _read(app).json()["text"]
    assert "complete" in text and "printer at" not in text


def test_a_job_that_did_not_start_says_why_and_the_journal_is_redacted(app, monkeypatch):  # noqa: F811
    monkeypatch.delenv("FK_NO_SYSTEMD")
    asked = []

    def run(cmd, **kw):
        asked.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"Failed to start the job\n{SECRET_LINES}".encode(), stderr=b"")
    monkeypatch.setattr(subprocess, "run", run)
    text = _read(app, lines=50).json()["text"]
    assert "Failed to start the job" in text and not any(s in text for s in SECRETS)
    assert asked == [["journalctl", "-u", BACKUP, "-n", str(200 + redact.SPAN), "-o", "short-iso", "--no-pager"]]      # cut to 50 after the redaction


def test_a_long_log_keeps_its_end(app):  # noqa: F811
    write_log(setup_helper.header("backup") + "\n" + "".join(f"line {i:05d} {'x' * 400}\n" for i in range(400)))
    got = _read(app, lines=200).json()
    assert got["truncated"] is True and len(got["text"]) <= helper_jobs.JOURNAL_MAX
    assert got["text"].startswith("line ") and "line 00399" in got["text"]


def test_the_end_of_a_cut_log_stays_when_its_lines_are_very_long(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(helper_jobs, "LOG_READ", 1000)
    write_log(setup_helper.header("backup") + "\n" + "part done\r" * 150 + "\nthe next line\nthe last words\n==> finished (exit 0)\n")
    assert _read(app).json()["text"] == "the last words\n==> finished (exit 0)\n"


def test_it_needs_the_code_and_a_jobs_unit(app):  # noqa: F811
    c = client(app)
    assert post(c, "job/unit", {"unit": BACKUP}, code=None).status_code in (401, 403)
    assert post(c, "job/unit", {"unit": BACKUP}, code="0000-0000").status_code == 403
    for unit in (*setup_helper.journal_units({}), setup_helper.job_unit("nothing"), setup_helper.job_unit(""), "ssh.service", "", 5, None, ["x"]):
        assert _read(app, unit).status_code == 400, unit
    assert post(c, "logs", {"unit": BACKUP}).status_code == 400      # the services' route has the services' right
    assert CODE


@pytest.mark.parametrize("failure", ["exit", "missing", "slow"])
def test_the_two_logs_are_read_without_the_journal_and_the_answer_says_so(app, monkeypatch, failure):  # noqa: F811
    setup_helper.run_job("backup", _say("the kept backup"))
    setup_helper.run_job("backup", _say("the present backup"))
    assert _read(app).json()["journal_missing"] is False
    monkeypatch.setattr(helper_jobs, "_no_systemd", lambda: False)

    def run(cmd, **kw):
        if failure == "exit":
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"no journal")
        raise FileNotFoundError("journalctl") if failure == "missing" else subprocess.TimeoutExpired(cmd, 30)
    monkeypatch.setattr(subprocess, "run", run)
    r = _read(app)
    assert r.status_code == 200, r.text
    got = r.json()
    assert "the kept backup" in got["text"] and "the present backup" in got["text"] and got["journal_missing"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for journalctl is a shell script")
def test_a_journal_that_hangs_is_given_up_before_the_page_gives_up(app, monkeypatch, tmp_path):  # noqa: F811
    """The page waits 30 s. The two logs must be there before that, and a service's log says why it is missing."""
    page = (Path(setup_helper.__file__).resolve().parents[1] / "setup_static" / "setup_core.js").read_text(encoding="utf-8")
    patience = int(re.search(r'ctrl\.abort\("timeout"\), (\d+)\)', page).group(1)) / 1000
    limit = getattr(ops_system, "JOURNAL_SECONDS", 30)
    write_log(setup_helper.header("backup") + "\nthe present backup\n==> finished (exit 0)\n")
    (tmp_path / "bin").mkdir()
    tool = tmp_path / "bin" / "journalctl"
    tool.write_text("#!/bin/sh\nexec sleep 8\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tool.parent), prepend=":")
    monkeypatch.setattr(helper_jobs, "_no_systemd", lambda: False)
    monkeypatch.setattr(ops_system, "JOURNAL_SECONDS", 1, raising=False)
    got = _read(app).json()
    assert "the present backup" in got["text"] and got["journal_missing"] is True
    service = setup_helper.journal_units({})[0]
    r = post(client(app), "logs", {"unit": service})
    assert r.status_code == 500 and r.json()["error"] == f"the system journal gave no answer in 1 seconds; at the Hub: sudo journalctl -u {service}"
    assert limit <= patience - 5


def test_the_limit_counts_bytes_and_cuts_between_characters(app):  # noqa: F811
    most = helper_jobs.JOURNAL_MAX
    write_log(setup_helper.header("backup") + "\n" + "".join(f"{i:05d} {'\u6253' * 300}\n" for i in range(400)))
    got = _read(app, lines=200).json()
    assert got["truncated"] is True and most // 2 < len(got["text"].encode()) <= most and "00399" in got["text"]
    setup_helper.run_job("check", _say("a check"))
    kept = helper_jobs.kept_log("backup").read_bytes()
    assert most // 2 < len(kept) <= most and "00399" in kept.decode("utf-8")
    for extra in range(3):      # one line longer than the limit, cut at each byte of a character
        cut = helper_jobs.whole_lines("\u6253" * most + "x" * extra)
        assert most - 3 < len(cut.encode()) <= most and set(cut) <= {"\u6253", "x"}


SHAPES = {      # how a secret stands in a log: before it, and it
    "one line": "password={}\n",
    "the next line": "password:\n{}\n",
    "an address": "see https://u:{}@workshop.example/x\n",
    "three lines": "authorization:\nbearer\n{}\n",
    "a sign by itself": "password\n=\n{}\n",
    "two in a row": "password:\nother-one\ntoken:\n{}\n",
    "three names in a row": "password:\ntoken:\nsecret=\n{}\n",
    "in quotes over some lines": 'password="one\ntwo\nthree\n{}"\n',
    "on indented lines": "password: one\n  two\n  three\n  {}\n",
    "on lines that go on": "password=one \\\ntwo \\\n{}\n",
}


@pytest.mark.parametrize("shape", SHAPES)
def test_a_secret_at_the_cut_of_a_long_log_stays_hidden(env, monkeypatch, shape):  # noqa: F811
    """The log is read from a place inside or beside the secret: at each of them nothing of the secret is kept."""
    from spoolwarden import redact
    monkeypatch.setattr(helper_jobs, "LOG_READ", 1000, raising=False)
    secret = "Zq7-Harbor-Maple"
    planted = SHAPES[shape].format(secret)
    parts = [secret[i:i + 5] for i in range(len(secret) - 4)]
    read = []
    whole = redact.text
    monkeypatch.setattr(redact, "text", lambda s, *a: read.append(len(s)) or whole(s, *a))
    for after in range(1000 - len(planted) - 3, 1003):      # the bytes behind the secret: the cut passes over all of it
        tail = ("ordinary line\n" * 80)[-(after - 4):] + "end\n"
        write_log(setup_helper.header("backup") + "\n" + "earlier line\n" * 50 + planted + tail)
        helper_jobs._keep_log()
        kept = helper_jobs.kept_log("backup").read_text(encoding="utf-8")
        assert kept.endswith("end\n") and not [p for p in parts if p in kept], (after, kept[:80])
    assert max(read) <= 1000      # the rest of the log was not read


@pytest.mark.skipif(sys.platform == "win32", reason="the limit uses a signal that Windows does not have")
@pytest.mark.parametrize("why", ["it does not end", "one pattern does not end", "it fails"])
def test_a_slow_or_failing_redaction_does_not_hold_up_the_next_job(env, monkeypatch, why):  # noqa: F811
    from spoolwarden import redact

    def endless(*_):
        while True:
            pass

    def broken(*_):
        raise RuntimeError("no redaction")

    def one_pattern(*_):
        return re.fullmatch(r"(?:a+)+", "a" * 60 + "b")      # tries every way to part the row of letters
    write_log(setup_helper.header("backup") + "\na backup\n==> finished (exit 0)\n")
    monkeypatch.setattr(redact, "text", {"it does not end": endless, "one pattern does not end": one_pattern, "it fails": broken}[why])
    begun = time.monotonic()
    helper_jobs._keep_log()
    assert time.monotonic() - begun < 2
    assert not helper_jobs.kept_log("backup").exists() and not [*helper_jobs.run_dir().glob("*.tmp")]
    assert setup_helper.run_job("check", _say("a check")) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="the limit uses a signal that Windows does not have")
def test_the_limit_leaves_no_lock_taken(env, monkeypatch):  # noqa: F811
    """The known values are read under the locks of the registry and the settings. When that takes longer than the limit, the
    new job does not wait for it, and the lock is given back all the same."""
    lock = threading.Lock()

    def slow():
        lock.acquire()
        time.sleep(helper_jobs.KEEP_SECONDS + 0.5)      # a stop in here is one between taking a lock and the `with` that frees it
        lock.release()
        return []
    write_log(setup_helper.header("backup") + "\na backup\n==> finished (exit 0)\n")
    monkeypatch.setattr(redact, "known_values", slow)
    begun = time.monotonic()
    helper_jobs._keep_log()
    assert time.monotonic() - begun < helper_jobs.KEEP_SECONDS + 0.4
    assert not helper_jobs.kept_log("backup").exists()
    assert lock.acquire(timeout=5), "the lock stays taken"


def test_the_known_values_are_read_once_and_hidden_in_the_kept_log(env, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(redact, "known_values", lambda *a: asked.append(1) or ["workshop-seven"])
    write_log(setup_helper.header("backup") + "\nat workshop-seven\n==> finished (exit 0)\n")
    helper_jobs._keep_log()
    kept = helper_jobs.kept_log("backup").read_text(encoding="utf-8")
    assert asked == [1] and "finished" in kept and "workshop-seven" not in kept


@pytest.mark.parametrize("damage", ["write", "read"])
def test_a_log_that_cannot_be_kept_does_not_stop_the_next_job(env, monkeypatch, damage):  # noqa: F811
    def broken(*a, **k):
        raise OSError("no space")
    setup_helper.run_job("backup", _say("a backup"))
    monkeypatch.setattr(helper_jobs.setup_code if damage == "write" else helper_jobs, "_write" if damage == "write" else "redacted_log", broken)
    assert setup_helper.run_job("check", _say("a check")) == 0
    assert "a check" in setup_helper.job_log().read_text(encoding="utf-8")
