"""Which run a request started: the helper names it before the unit starts, the job runner writes that id, and the reply carries it.

Owns the Hub's side with a fake systemctl. What the page does with it is in test_hub_job_start.py."""
from __future__ import annotations

import sys

import pytest

from spoolwarden import config, setup_code
from spoolwarden import helper as setup_helper
from spoolwarden.helper import _jobs as helper_jobs
from spoolwarden.setup_console import jobs
from test_console_core import CODE, app, client, env, helper, post, systemd, write_log  # noqa: F401

START_APPLY = helper_jobs._start_apply         # the real one: the fixture puts a stub in its place
NOTHING = [sys.executable, "-c", "pass"]      # a job's command that does nothing


def _start(name: str = "check") -> dict:
    return setup_helper.handle({"op": "job", "code": CODE, "name": name})


def test_the_log_of_a_started_job_carries_the_run_its_reply_named(env, monkeypatch):  # noqa: F811
    systemd(monkeypatch)
    write_log(setup_helper.header("check") + "\n==> run " + "a" * 32 + "\n==> finished (exit 0)\n")
    first = _start()["job_run"]
    assert first["name"] == "check" and jobs.view(0)["run"] == "a" * 32 != first["run"]      # the job before is still there
    assert not list(config.paths().etc.glob("job_run.*"))
    assert setup_helper.run_job("check", NOTHING) == 0 and jobs.view(0)["run"] == first["run"]
    assert setup_helper.run_job("check", NOTHING) == 0 and jobs.view(0)["run"] not in (None, first["run"])      # an id names one run


def test_the_id_is_for_the_job_it_was_made_for(env, monkeypatch):  # noqa: F811
    systemd(monkeypatch)
    wanted = _start("backup")["job_run"]["run"]
    assert setup_helper.run_job("check", NOTHING) == 0 and jobs.view(0)["run"] != wanted
    assert setup_helper.run_job("backup", NOTHING) == 0 and jobs.view(0)["run"] == wanted


@pytest.mark.parametrize("left", ["", "check\n", "check " + "z" * 32 + "\n", "check " + "a" * 32 + "\nmore\n", "\xff"])
def test_a_damaged_id_is_not_used(env, left):  # noqa: F811
    (config.paths().etc / "job_run").write_bytes(left.encode("latin-1"))
    assert setup_helper.run_job("check", NOTHING) == 0
    run = jobs.view(0)["run"]
    assert run and run != "a" * 32


def test_a_job_whose_run_could_not_be_named_still_starts_and_names_none(env, monkeypatch):  # noqa: F811
    calls = systemd(monkeypatch)

    real = setup_code._write

    def full(dest, *a):
        if dest.name == "job_run":
            raise OSError("no space")
        return real(dest, *a)
    monkeypatch.setattr(setup_code, "_write", full)
    assert _start()["job_run"] == {"name": "check"}
    assert any(c[1] == "start" for c in calls)


def test_a_job_that_did_not_start_names_no_run(env, monkeypatch):  # noqa: F811
    systemd(monkeypatch, start_rc=1)
    r = _start()
    assert r["ok"] is False and "job_run" not in r


def test_a_reply_names_only_a_run_its_own_request_started(env, monkeypatch):  # noqa: F811
    systemd(monkeypatch)
    assert "job_run" in _start()
    later = setup_helper.handle({"op": "check", "code": CODE})
    assert later["ok"] and "job_run" not in later


@pytest.mark.parametrize("path,body", [("job", {"name": "check"}), ("apply", {}), ("report", {}),
                                       ("settings", {"key": "station.url", "value": "https://station.example.net:5003"})])
def test_each_route_that_starts_a_job_says_which_run(app, env, monkeypatch, path, body):  # noqa: F811
    c = client(app)
    monkeypatch.setattr(helper_jobs, "_no_systemd", lambda: False)
    monkeypatch.setattr(helper_jobs, "_asked", lambda *a: "")
    monkeypatch.setattr(helper_jobs, "_start_apply", START_APPLY)
    real, started = helper_jobs.subprocess.run, []

    def run(cmd, **kw):
        if cmd[:2] != ["systemctl", "start"]:
            return real(cmd, **kw)
        started.append(cmd[-1])
        return helper_jobs.subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(helper_jobs.subprocess, "run", run)
    r = post(c, path, body)
    assert r.status_code == 200, r.text
    named = r.json()["job_run"]
    assert [setup_helper.job_unit(named["name"])] == started and len(named["run"]) == 32
    assert (config.paths().etc / "job_run").read_text() == f"{named['name']} {named['run']}\n"
    assert "job_run" not in c.get("/setup/api/job").json()


def test_a_log_that_names_a_run_does_not_continue_one_that_names_none(app):  # noqa: F811
    c = client(app)
    head, end = setup_helper.header("backup") + "\n", "==> finished (exit 0)\n"
    write_log(head + "older release\n" + end)
    first = post(c, "job/log", {"from": 0, "run": None}).json()
    assert first["run"] is None and "older release" in first["text"]
    write_log(head + "==> run " + "b" * 32 + "\n" + "a newer run\n" * 20 + end)
    for at in (0, first["next"]):
        r = post(c, "job/log", {"from": at, "run": None})
        assert r.status_code == 409 and r.json()["code"] == "job_replaced" and "newer" not in r.text
