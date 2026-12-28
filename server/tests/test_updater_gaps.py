"""The updater's own small faults (stage2-gaps rows 1, 2, 4 to 7) and the rollback refusal of D1108 point 4."""
from __future__ import annotations

import contextlib
import subprocess
from types import SimpleNamespace

import pytest

from spoolwarden import database_ask, update_preflight, updates, work_admission
from spoolwarden.enterprise.store import errors, pool
from test_updates import Runner, _cfg, env, key, srv, systemd  # noqa: F401 - fixtures

_STARTING = "connection failed: FATAL:  das Datenbanksystem startet"    # a starting server, in another language
_NO_LOGIN = 'connection failed: FATAL:  password authentication failed for user "u"'    # a refused login
_FULL = "connection failed: FATAL:  sorry, too many clients already"    # every place of the server is taken


def _two_releases(srv, env, **cfg):
    srv.add("1.0.0")
    srv.add("1.1.0")
    return _cfg(env, **cfg)


def _order(monkeypatch) -> list[str]:
    """What the updater did, in order: the package check, the holds, closing the Hub, each command."""
    done: list[str] = []
    real = update_preflight.admission

    @contextlib.contextmanager
    def held(*args, **kwargs):
        with real(*args, **kwargs) as still_held:
            done.append("held")
            yield still_held

    monkeypatch.setattr(update_preflight, "admission", held)
    monkeypatch.setattr(update_preflight, "program_ready", lambda root, work: done.append("packages"))
    monkeypatch.setattr(updates, "_close_hub", lambda: done.append("closed"))
    return done


def _rolled_back_to(monkeypatch, srv, cfg) -> None:
    """Update 1.0.0 to 1.1.0, so that 1.0.0 is the kept version."""
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")


# ---- rows 1 and 2 ----

def test_the_packages_are_checked_before_anything_is_held(env, srv, key, systemd, monkeypatch):
    cfg = _two_releases(srv, env)
    done = _order(monkeypatch)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    assert done == ["packages", "held"]
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    done.clear()
    assert updates.rollback(cfg, run=Runner()) == 0
    assert done == ["packages", "held", "closed"]


@pytest.mark.parametrize("way", ["update", "rollback"])
def test_a_print_that_starts_meanwhile_is_asked_about_before_the_stop(env, srv, key, systemd, monkeypatch, capsys, way):
    cfg = _two_releases(srv, env)
    if way == "rollback":
        _rolled_back_to(monkeypatch, srv, cfg)
    asked = []

    def check_idle(_printers):
        asked.append(1)
        if len(asked) > 1:    # idle when the holds were taken, printing just before the stop
            raise work_admission.WorkBusy("Voron is printing")

    monkeypatch.setattr(work_admission, "check_idle", check_idle)
    done = _order(monkeypatch)
    run = Runner()
    before = updates._read_state()
    if way == "update":
        assert updates.update(cfg, fetcher=srv.fetcher(), run=run) == 1
        assert updates._read_state().get("failed") is None    # not the release's fault: tried again
    else:
        assert updates.rollback(cfg, run=run) == 1
        assert updates._read_state()["previous"] == before["previous"]
    assert run.cmds == [] and "closed" not in done, run.cmds
    assert "Voron is printing" in capsys.readouterr().err
    with updates.printers_idle():    # every hold was released
        pass
    assert not (env / "opt" / "releases" / ".work").exists()


# ---- row 4 ----

def test_a_refused_rollback_leaves_the_hub_open(env, srv, key, systemd, monkeypatch):
    cfg = _two_releases(srv, env)
    _rolled_back_to(monkeypatch, srv, cfg)
    done = _order(monkeypatch)

    def no_room(root, work):
        raise update_preflight.Unready("not enough free space; nothing was changed")

    monkeypatch.setattr(update_preflight, "program_ready", no_room)
    assert updates.rollback(cfg, run=Runner()) == 1
    assert "closed" not in done


# ---- D1108 point 4 ----

def _apt(monkeypatch, *, installed: bool, candidate: str | None):
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if cmd[0] == "dpkg-query":
            out = "install ok installed" if installed else ""
            return SimpleNamespace(returncode=0 if installed else 1, stdout=out, stderr="")
        if cmd[0] == "apt-cache":
            out = "" if candidate is None else f"postgresql-16:\n  Installed: (none)\n  Candidate: {candidate}\n"
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("installed, candidate, enterprise, target, refused", [
    (False, None, True, "0.8.2", True), (False, "(none)", True, "0.8.2", True), (True, None, True, "0.8.2", False),
    (False, "16.9-0ubuntu0.24.04.1", True, "0.8.2", False), (False, None, False, "0.8.2", False),
    (False, None, True, "0.9.0", False)])
def test_an_older_release_that_needs_a_package_this_system_has_not(env, monkeypatch, installed, candidate, enterprise,
                                                                   target, refused):
    _cfg(env, on=("server", "enterprise") if enterprise else ("server",))
    _apt(monkeypatch, installed=installed, candidate=candidate)
    said = updates._packages_unfit_text(target)
    assert bool(said) == refused, said
    if refused:
        assert "postgresql-16" in said and "nothing was changed" in said


def test_that_rollback_is_refused_before_anything_changes(env, srv, key, systemd, monkeypatch, capsys):
    srv.add("0.8.2")
    srv.add("1.1.0")
    cfg = _cfg(env, on=("server", "updates", "enterprise"))
    updates._write_state(previous="0.8.2")
    monkeypatch.setattr(updates, "_kept", lambda _version: True)
    monkeypatch.setattr(updates, "_mode_unfit_text", lambda _target: None)
    monkeypatch.setattr(updates, "_modules_fit", lambda _target: pytest.fail("the settings are rewritten there"))
    _apt(monkeypatch, installed=False, candidate=None)
    run = Runner()
    assert updates.rollback(cfg, run=run) == 1
    assert run.cmds == [] and "postgresql-16" in capsys.readouterr().err


# ---- rows 5 to 7 ----

def _libpq(monkeypatch, status: str):
    """libpq's ping, which says in SQLSTATE terms what no English word can: REJECT is 57P03."""
    from psycopg import pq

    monkeypatch.setattr(pq.PGconn, "ping", classmethod(lambda cls, _dsn: getattr(pq.Ping, status)))


def _refusal_after(words: str):
    """What the pool's connection class notes when the server answers a new connection with `words`."""
    class Base:
        @classmethod
        def connect(cls, _dsn="", **_kwargs):
            raise OSError(words)

    connector = SimpleNamespace(_refusal=None, _role_key="app",
                                _cfg=SimpleNamespace(roles={"app": "u"}, dbname="d"))
    made = next(cls for cls in vars(pool).values()
                if isinstance(cls, type) and "_connection_class" in vars(cls))
    with pytest.raises(OSError):
        made._connection_class(connector, SimpleNamespace(Connection=Base)).connect("host=x")
    return connector._refusal


@pytest.mark.parametrize("words, ping, kind", [
    (_FULL, "OK", errors.StoreBusy), (_NO_LOGIN, "OK", errors.StoreUnavailable), (_STARTING, "REJECT", type(None))])
def test_a_new_connection_that_is_refused_is_told_for_what_it_is(monkeypatch, words, ping, kind):
    _libpq(monkeypatch, ping)
    said = _refusal_after(words)
    assert type(said) is kind, said
    if kind is errors.StoreUnavailable:
        assert said.reason == "login_refused"


@pytest.mark.parametrize("ping, refused", [("REJECT", False), ("OK", True)])
def test_a_starting_server_is_known_in_every_language(monkeypatch, ping, refused):
    _libpq(monkeypatch, ping)
    exc = OSError(_STARTING)
    database_ask.note_starting(exc, "host=x")
    assert database_ask.server_refused(exc) == refused
    wrapped = errors.StoreUnavailable(str(exc), reason="connect_failed")
    wrapped.__cause__ = exc
    assert database_ask.server_refused(wrapped) == refused


def test_a_refused_login_is_not_told_as_busy_to_a_waiting_request(monkeypatch):
    """Row 7: others are served, the login is refused: the request that waited hears the refusal."""
    refusal = errors.StoreUnavailable(_NO_LOGIN, reason="login_refused")

    monkeypatch.setattr(pool, "_check_before_connect", lambda: None)

    class PoolTimeout(Exception):
        pass

    made = next(cls for cls in vars(pool).values()
                if isinstance(cls, type) and "_connection_class" in vars(cls))
    connector = made.__new__(made)
    served = []

    @contextlib.contextmanager
    def connection(timeout):
        connector._served += 1    # others got a connection while this one waited
        connector._refusal = refusal
        served.append(timeout)
        raise PoolTimeout()
        yield

    connector._pool, connector._closed = SimpleNamespace(connection=connection), False
    connector._spec = SimpleNamespace(timeout=1, max_size=4)
    connector._checkout, connector._refusal = SimpleNamespace(), None
    connector._served, connector._taken = 0, 0
    with pytest.raises(errors.StoreUnavailable) as told:
        with connector.connection():
            pass
    assert not isinstance(told.value, errors.StoreBusy) and told.value.reason == "login_refused"
