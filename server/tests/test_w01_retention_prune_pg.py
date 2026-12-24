"""The prune of audit records follows the settings that hold when it runs, not the `audit_keep_days` column an earlier
save wrote, and removes nothing when they cannot be read (F121, D803)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import sw_pg
from spoolwarden import config
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store import health
from spoolwarden.helper import ops_enterprise_policy
from test_enterprise_c2_b_helper import enterprise_env  # noqa: F401
from test_w01_retention_policy import _kept, _save, admin  # noqa: F401


@pytest.fixture(autouse=True)
def owner(admin, tmp_path, pg_cluster, pg_db):
    """database.xml, from which the maintenance pass opens the owner's connection."""
    sw_pg.write_database_xml(tmp_path / "etc", pg_cluster, pg_db)


def _partition(pg_role_conn, age_days: int) -> str:
    """An empty monthly partition of audit records about `age_days` old."""
    start = (datetime.now(timezone.utc) - timedelta(days=age_days)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    name = f"event_y{start.year}m{start.month:02d}"
    with pg_role_conn("sw_owner") as conn:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(f"CREATE TABLE audit.{name} PARTITION OF audit.event FOR VALUES FROM ('{start:%Y-%m-%d} 00:00:00+00') "
                        f"TO ('{end:%Y-%m-%d} 00:00:00+00')")
    return f"audit.{name}"


def _dropped() -> list[str]:
    return health.run_maintenance(include_drill=False).partitions_dropped


def _column(monkeypatch, days: int) -> None:
    """Policy saves write `days` into the column, as 0.8.2 wrote the smaller value."""
    real = ops_enterprise_policy._policy_typed_cols
    monkeypatch.setattr(ops_enterprise_policy, "_policy_typed_cols", lambda pol: {**real(pol), "audit_keep_days": days})


def test_after_an_update_from_082_the_pages_retention_holds(admin, pg_role_conn, monkeypatch):
    _column(monkeypatch, 400)
    assert _save(admin, 1000).get("ok") is True
    young, old = _partition(pg_role_conn, 800), _partition(pg_role_conn, 1150)
    dropped = _dropped()
    assert young not in dropped and old in dropped, dropped


def test_events_keep_days_raised_while_enterprise_was_off_holds(admin, pg_role_conn):
    assert _save(admin, 0).get("ok") is True
    cfg = config.load()
    for on, days in ((False, 400), (False, 1000), (True, 1000)):
        cfg["modules"]["enterprise"] = on
        cfg.setdefault("events", {})["keep_days"] = days
        config.save(cfg)
    young = _partition(pg_role_conn, 800)
    assert young not in _dropped()


def test_nothing_is_removed_when_the_settings_cannot_be_read(admin, pg_role_conn, monkeypatch):
    assert _save(admin, 365).get("ok") is True
    old = _partition(pg_role_conn, 1150)

    def unreadable(_raw):
        raise policy.PolicyError("damaged")

    with monkeypatch.context() as patched:
        patched.setattr(policy, "_parse_xml", unreadable)
        assert _kept(pg_role_conn) is None
        assert old not in _dropped()
    assert old in _dropped()
