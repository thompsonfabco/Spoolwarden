"""RTA-X0009 follow-up 1, on PostgreSQL: `spoolwarden enterprise egress --proxy` builds its save on a read taken
under the policy save lock, so a save committed between its read and its write is not overwritten. A real race: a
second root process holds an uncommitted policy save while the command runs; the command waits for it and keeps
that change next to its own proxy."""
from __future__ import annotations

import threading
import types

from test_enterprise_helper_pg import pg_helper_env  # noqa: F401

from spoolwarden import apply, cli
from spoolwarden.cli import enterprise_ops
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store import pool
from spoolwarden.helper import ops_enterprise_policy, tx as helper_tx

PROXY = "192.0.2.1:3128"      # a documentation address the egress proxy check takes


def _stored(pg_store) -> dict:
    with pg_store["helper"].read.helper() as rtx:
        return helper_tx._pg_load_policy(rtx)


def test_x0009_egress_keeps_a_save_committed_while_it_waited(pg_helper_env, monkeypatch):
    monkeypatch.setattr(apply, "refresh_enterprise_egress", lambda: False)
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)          # the command is root's (helper database role)
    other = policy._normalize_policy(policy.DEFAULTS)
    other["toggles"]["admins_local_only"] = False
    other["sessions"]["client_abs_s"] = 1234
    got: dict = {}

    def egress():
        try:
            got["rc"] = enterprise_ops._enterprise_egress(types.SimpleNamespace(proxy=PROXY, no_proxy=False), policy)
        except Exception as e:  # noqa: BLE001 - an error is a result here
            got["rc"] = repr(e)

    run = threading.Thread(target=egress, name="egress")
    other_root = pool.open_store("helper", config=pg_helper_env["helper"].config)   # a second root process
    try:
        with other_root.write.helper() as tx:
            ops_enterprise_policy._pg_save_policy(tx, other, actor_type="cli", actor_id="t", actor_name="t",
                                                  reason="other writer")
            run.start()
            run.join(1.5)                    # the command waits on the other save's lock (or reads around it)
    finally:
        other_root.close()
        if run.ident is not None:
            run.join(30)
    assert got["rc"] == 0, got
    stored = _stored(pg_helper_env)
    assert stored["network"]["egress_proxy"] == PROXY
    assert stored["sessions"]["client_abs_s"] == 1234          # the other save is not overwritten


def test_x0009_egress_proxy_is_root_only(monkeypatch, capsys):
    """Its save opens the helper's database role, which only root may use: without root it asks for sudo before it
    reads or saves the policy or rewrites the egress (as `enterprise devices`)."""
    def must_not_run(*a, **kw):
        raise AssertionError("the policy or the egress was touched without root")
    monkeypatch.setattr(apply, "refresh_enterprise_egress", must_not_run)
    monkeypatch.setattr(policy, "load_policy", must_not_run)
    monkeypatch.setattr(policy, "save_policy", must_not_run)
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    monkeypatch.setattr(cli.context, "_invoked", [])                  # what an earlier test's main() left would name its command
    rc = enterprise_ops._enterprise_egress(types.SimpleNamespace(proxy=PROXY, no_proxy=False), policy)
    assert rc == 3 and "sudo spoolwarden enterprise egress" in capsys.readouterr().err
