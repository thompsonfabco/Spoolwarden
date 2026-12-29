"""Which run a piece of the job log belongs to: the id the job runner writes, and the Hub's refusal of a piece of another run's log.

Owns the Hub's side with disposable log files. What the page does with it is in test_hub_job_log.py."""
from __future__ import annotations

import sys

import pytest

from spoolwarden import helper as setup_helper
from spoolwarden.setup_console import jobs
from test_console_core import app, client, env, helper, post, write_log  # noqa: F401

RUN_A, RUN_B = "a" * 32, "b" * 32      # two runs of the same job
END = "==> finished (exit 0)\n"        # the runner's last line


def run_line(run: str) -> str:
    """The second line of a job's log, as the job runner writes it."""
    return f"==> run {run}\n"


def _log(run: str | None, tag: str, end: str = END, size: int = jobs.MAX_LOG) -> str:
    """A backup's log with a character of three bytes at the end of the first piece, and `tag` at its start and end."""
    head = setup_helper.header("backup") + "\n"
    body = (head + tag + "-HEAD\n").ljust(size - 1, ".") + "界\n" + tag + "-TAIL\n" + end
    return body if run is None else body.replace(head, head + run_line(run), 1)


def _shown(log: str, run: str) -> str:
    """What the page may show of `log`: all of it but the run's own line."""
    return log.replace(run_line(run), "", 1)


@pytest.mark.parametrize("when", ["before the first piece", "between two pieces"])
def test_a_log_of_the_same_length_by_a_newer_run_is_refused(app, when):  # noqa: F811
    c = client(app)
    a, b = _log(RUN_A, "A"), _log(RUN_B, "B")
    assert len(a.encode()) == len(b.encode())
    write_log(a)
    status = c.get("/setup/api/job?from=0").json()
    assert status["run"] == RUN_A and "A-HEAD" in status["text"] and RUN_A not in status["text"]
    at = 0
    if when == "between two pieces":
        first = post(c, "job/log", {"from": 0, "run": RUN_A}).json()
        at = first["next"]
        assert first["run"] == RUN_A and at == jobs.MAX_LOG and first["text"] == _shown(a, RUN_A)[:at]
    write_log(b)
    r = post(c, "job/log", {"from": at, "run": RUN_A})
    assert r.status_code == 409 and r.json()["code"] == "job_replaced" and "B-" not in r.text and "text" not in r.json()


def test_a_log_that_grows_keeps_its_run_and_comes_out_whole(app):  # noqa: F811
    c = client(app)
    a = _log(RUN_A, "A", end="")
    write_log(a)
    first = post(c, "job/log", {"from": 0, "run": RUN_A}).json()
    write_log(a + "追加\n" + END)
    second = post(c, "job/log", {"from": first["next"], "run": RUN_A}).json()
    last = post(c, "job/log", {"from": second["next"], "run": RUN_A}).json()
    assert first["running"] and not second["running"] and second["exit"] == 0
    assert first["text"] + second["text"] == _shown(a, RUN_A) + "追加\n" + END
    assert last["text"] == "" and last["next"] == second["next"]


def test_a_log_without_a_run_is_still_read_and_never_continues_past_a_shorter_one(app):  # noqa: F811
    c = client(app)
    write_log(_log(None, "A"))
    first = post(c, "job/log", {"from": 0}).json()
    assert first["run"] is None and first["next"] == jobs.MAX_LOG
    write_log(setup_helper.header("backup") + "\nB\n" + END)
    assert post(c, "job/log", {"from": first["next"]}).status_code == 409
    assert post(c, "job/log", {"from": 0, "run": RUN_A}).status_code == 409
    assert post(c, "job/log", {"from": 0, "run": 7}).status_code == 400


def test_each_run_of_a_job_gets_its_own_id_outside_its_text(env):  # noqa: F811
    runs = []
    for _ in range(2):
        assert setup_helper.run_job("backup", [sys.executable, "-c", "print('==> run " + RUN_B + "')"]) == 0
        v = jobs.view(0, whole=True)
        runs.append(v["run"])
        assert v["name"] == "backup" and v["exit"] == 0
        assert v["text"].splitlines()[:2] == [setup_helper.header("backup"), "==> run " + RUN_B]      # the program's own line stays text
    assert None not in runs and RUN_B not in runs and runs[0] != runs[1]


def test_a_port_change_is_named_by_its_own_job_and_keeps_its_first_two_lines(env):  # noqa: F811
    first = setup_helper.header("port_change")
    write_log(f"{first}\n==> port job {RUN_A} 8443\n\n==> port ready {RUN_A} 8443\n{END}")
    v = jobs.view(0)
    assert v["run"] == v["job_id"] == RUN_A and v["ready_port"] == 8443 and v["text"].startswith(f"{first}\n==> port job {RUN_A} 8443\n")
