"""Proving tests for break-glass override and local hash-chained XML audit spools (S11)."""
from __future__ import annotations

import logging
import os
import stat
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from spoolwarden.enterprise.store import audit_spool, break_glass


@pytest.fixture
def env_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    etc = tmp_path / "etc"
    state = tmp_path / "state"
    backups = tmp_path / "backups"
    etc.mkdir()
    state.mkdir()
    backups.mkdir()
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setenv("FK_STATE", str(state))
    monkeypatch.setenv("FK_BACKUPS", str(backups))
    return {"etc": etc, "state": state, "backups": backups}


# ---------------------------------------------------------------- break-glass XML unit tests

def test_break_glass_inactive_by_default(env_paths: dict[str, Path]) -> None:
    assert break_glass.is_active() is False
    assert break_glass.read_state() is None
    original = {"multiuser_login": True, "rbac": True, "local_accounts": True}
    overlaid = break_glass.overlay_toggles(original)
    assert overlaid == original
    assert overlaid is not original


def test_break_glass_set_login_off_writes_xml_and_overlays_toggles(
    env_paths: dict[str, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spoolwarden.enterprise.break_glass.security")
    break_glass.set_login_off(reason="database unreachable", actor="cli-root")

    path = env_paths["etc"] / "enterprise" / "break-glass.xml"
    assert path.is_file()
    raw = path.read_text(encoding="utf-8")
    assert not raw.lstrip().startswith("{")
    root = ET.fromstring(raw)
    assert root.tag == "break-glass"
    assert root.get("version") == "1"
    assert root.get("login") == "off"
    assert root.get("set_by") == "cli-root"
    assert root.get("reason") == "database unreachable"
    assert root.get("set_at", "").endswith("Z")

    assert break_glass.is_active() is True
    state = break_glass.read_state()
    assert state is not None and state["login"] == "off" and state["set_by"] == "cli-root"

    # Overlays multiuser_login and rbac to False without mutating caller dict or other toggles.
    original = {"multiuser_login": True, "rbac": True, "local_accounts": True, "activity_audit": True}
    overlaid = break_glass.overlay_toggles(original)
    assert overlaid["multiuser_login"] is False
    assert overlaid["rbac"] is False
    assert overlaid["local_accounts"] is True
    assert overlaid["activity_audit"] is True
    assert original["multiuser_login"] is True

    # Works even over empty toggles (when DB is down).
    assert break_glass.overlay_toggles({}) == {"multiuser_login": False, "rbac": False}

    # Journal line recorded.
    assert any("enterprise.break_glass" in r.message and "state=on" in r.message for r in caplog.records)

    # DB was unavailable in this unit test, so enterprise.break_glass was spooled to root spool.
    assert audit_spool.backlog_count(source="root") == 1


def test_break_glass_clear_removes_file_and_returns_status(
    env_paths: dict[str, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert break_glass.clear(actor="cli-root") is False

    break_glass.set_login_off(reason="maintenance", actor="cli-root")
    assert break_glass.is_active() is True

    caplog.clear()
    caplog.set_level(logging.INFO, logger="spoolwarden.enterprise.break_glass.security")
    assert break_glass.clear(actor="cli-root") is True
    assert break_glass.is_active() is False
    assert not (env_paths["etc"] / "enterprise" / "break-glass.xml").exists()
    assert any("enterprise.break_glass" in r.message and "state=off" in r.message for r in caplog.records)

    # Second clear is a no-op returning False.
    assert break_glass.clear(actor="cli-root") is False


def test_break_glass_malformed_xml_fails_closed(env_paths: dict[str, Path]) -> None:
    ent_dir = env_paths["etc"] / "enterprise"
    ent_dir.mkdir(parents=True, exist_ok=True)
    path = ent_dir / "break-glass.xml"

    # JSON or malformed XML must never enable break-glass.
    path.write_text('{"login": "off"}', encoding="utf-8")
    assert break_glass.is_active() is False

    path.write_text('<wrong-tag version="1" login="off"/>', encoding="utf-8")
    assert break_glass.is_active() is False

    path.write_text('<break-glass version="1" login="on"/>', encoding="utf-8")
    assert break_glass.is_active() is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink and mode checks")
def test_break_glass_refuses_symlink_and_sets_0640_mode(env_paths: dict[str, Path]) -> None:
    ent_dir = env_paths["etc"] / "enterprise"
    ent_dir.mkdir(parents=True, exist_ok=True)
    target = env_paths["etc"] / "target.xml"
    target.write_text('<break-glass version="1" login="off"/>', encoding="utf-8")
    link = ent_dir / "break-glass.xml"
    link.symlink_to(target)

    # Reading symlink fails closed.
    assert break_glass.is_active() is False
    # Writing or clearing symlink refuses with OSError.
    with pytest.raises(OSError):
        break_glass.set_login_off(reason="test", actor="cli")
    with pytest.raises(OSError):
        break_glass.clear(actor="cli")

    link.unlink()
    break_glass.set_login_off(reason="ok", actor="cli")
    mode = stat.S_IMODE(link.lstat().st_mode)
    assert mode == 0o640


# ---------------------------------------------------------------- audit spool unit tests

def test_audit_spool_writes_chained_xml_and_mirrors_root_to_journal(
    env_paths: dict[str, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spoolwarden.enterprise.audit_spool.root")
    t1 = datetime(2026, 11, 29, 14, 0, 0, 100000, tzinfo=timezone.utc)
    t2 = t1 + timedelta(seconds=5)

    sid1 = audit_spool.spool_event(
        kind="enterprise.break_glass",
        severity="warn",
        subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
        actor={"type": "cli", "id": "root", "name": "root"},
        data={"state": "on", "reason": "db down"},
        at=t1,
        source="root",
    )
    sid2 = audit_spool.spool_event(
        kind="enterprise.break_glass",
        severity="info",
        subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
        actor={"type": "cli", "id": "root", "name": "root"},
        data={"state": "off"},
        at=t2,
        source="root",
    )
    sid3 = audit_spool.spool_event(
        kind="auth.login_failed",
        severity="warn",
        subject={"type": "hub", "id": "auth", "name": "auth"},
        actor={"type": "user", "id": "alice", "name": "alice"},
        data={"reason": "bad_password"},
        at=t2,
        source="service",
    )

    assert isinstance(sid1, UUID) and isinstance(sid2, UUID) and isinstance(sid3, UUID)
    assert audit_spool.backlog_count(source="root") == 2
    assert audit_spool.backlog_count(source="service") == 1
    assert audit_spool.backlog_count(source="all") == 3

    root_dir = env_paths["etc"] / "enterprise" / "audit-spool"
    svc_dir = env_paths["state"] / "enterprise" / "audit-spool"
    if os.name != "nt":
        assert stat.S_IMODE(root_dir.lstat().st_mode) == 0o700
        assert stat.S_IMODE(svc_dir.lstat().st_mode) == 0o700

    files = sorted(f for f in root_dir.iterdir() if f.name.endswith(".xml") and not f.name.startswith("."))
    assert len(files) == 2
    el1 = ET.fromstring(files[0].read_bytes())
    el2 = ET.fromstring(files[1].read_bytes())
    assert el1.tag == "event"
    assert el1.get("spool_id") == str(sid1)
    assert el1.get("prev-hash") == audit_spool.ZERO_HASH
    assert el2.get("spool_id") == str(sid2)
    assert el2.get("prev-hash") == el1.get("hash")

    # Root journal mirror logged both root events, not the service event.
    root_msgs = [r.message for r in caplog.records]
    assert any(str(sid1) in m for m in root_msgs)
    assert any(str(sid2) in m for m in root_msgs)
    assert not any(str(sid3) in m for m in root_msgs)


def test_audit_spool_rejects_naive_datetime_and_bad_source(env_paths: dict[str, Path]) -> None:
    with pytest.raises(ValueError):
        audit_spool.spool_event(
            kind="auth.login_failed",
            severity="warn",
            subject={"type": "hub"},
            actor={"type": "hub"},
            at=datetime(2026, 11, 29, 14, 0, 0),  # naive
            source="service",
        )
    with pytest.raises(ValueError):
        audit_spool.spool_event(
            kind="auth.login_failed",
            severity="warn",
            subject={"type": "hub"},
            actor={"type": "hub"},
            source="invalid",  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------- PostgreSQL integration tests

def test_pg_break_glass_and_spool_drain_idempotency(
    pg_store: dict,
    pg_role_conn,
) -> None:
    """When DB is reachable, break_glass writes directly; spooled events drain once idempotently."""
    from spoolwarden.enterprise.store.repos import events as events_repo

    # 1. Spool two root events as if DB were down.
    t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
    sid1 = uuid4()
    sid2 = uuid4()
    audit_spool.spool_event(
        kind="enterprise.break_glass",
        severity="warn",
        subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
        actor={"type": "cli", "id": "root", "name": "root"},
        data={"state": "on", "reason": "db offline"},
        at=t0,
        spool_id=sid1,
        source="root",
    )
    audit_spool.spool_event(
        kind="enterprise.break_glass",
        severity="info",
        subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
        actor={"type": "cli", "id": "root", "name": "root"},
        data={"state": "off"},
        at=t0 + timedelta(seconds=10),
        spool_id=sid2,
        source="root",
    )
    assert audit_spool.backlog_count(source="root") == 2

    # Save a copy of the first spooled file and head to simulate crash-before-unlink re-drain.
    root_dir = audit_spool.spool_dir("root")
    first_file = sorted(f for f in root_dir.iterdir() if f.name.endswith(".xml") and not f.name.startswith("."))[0]
    saved_name = first_file.name
    saved_bytes = first_file.read_bytes()

    drained, broken = audit_spool.drain(source="root")
    assert drained == 2
    assert broken == 0
    assert audit_spool.backlog_count(source="root") == 0

    helper_store = pg_store["helper"]
    with helper_store.read.helper() as tx:
        evs = events_repo.read(tx, since_id=0, limit=50)
    bg_evs = [e for e in evs if e.kind == "enterprise.break_glass"]
    assert len(bg_evs) == 2
    assert bg_evs[0].values.get("spooled") == "1"
    assert bg_evs[0].at == t0
    assert bg_evs[1].values.get("spooled") == "1"

    # Verify audit.spool_seen prevents duplicate insertion if the file is re-drained.
    (root_dir / saved_name).write_bytes(saved_bytes)
    head_el = ET.Element(
        "spool-chain",
        {
            "version": "1",
            "last-drained-hash": audit_spool.ZERO_HASH,
            "last-spooled-hash": ET.fromstring(saved_bytes).get("hash", ""),
        },
    )
    (root_dir / audit_spool.HEAD_FILENAME).write_bytes(ET.tostring(head_el, encoding="utf-8") + b"\n")

    drained_again, broken_again = audit_spool.drain(source="root")
    assert drained_again == 0
    assert broken_again == 0
    assert audit_spool.backlog_count(source="root") == 0

    with helper_store.read.helper() as tx:
        evs_after = [e for e in events_repo.read(tx, since_id=0, limit=50) if e.kind == "enterprise.break_glass"]
    assert len(evs_after) == 2

    # 2. Break-glass while DB is up writes enterprise.break_glass directly to PostgreSQL.
    break_glass.set_login_off(reason="live test", actor="admin-cli")
    assert break_glass.is_active() is True
    assert break_glass.clear(actor="admin-cli") is True
    assert break_glass.is_active() is False

    with helper_store.read.helper() as tx:
        evs_live = [e for e in events_repo.read(tx, since_id=0, limit=50) if e.kind == "enterprise.break_glass"]
    assert len(evs_live) == 4


def test_pg_audit_spool_detects_broken_local_chain_on_missing_or_tampered_file(
    pg_store: dict,
) -> None:
    """Deleting a middle file, tampering a file, or removing the tail emits `audit.spool_broken`."""
    from spoolwarden.enterprise.store.repos import events as events_repo

    t0 = datetime(2026, 11, 29, 11, 0, 0, tzinfo=timezone.utc)
    for i in range(3):
        audit_spool.spool_event(
            kind="auth.login_failed",
            severity="warn",
            subject={"type": "hub", "id": "auth", "name": "auth"},
            actor={"type": "user", "id": f"u{i}", "name": f"u{i}"},
            data={"reason": f"try_{i}"},
            at=t0 + timedelta(seconds=i),
            source="service",
        )

    svc_dir = audit_spool.spool_dir("service")
    files = sorted(f for f in svc_dir.iterdir() if f.name.endswith(".xml") and not f.name.startswith("."))
    assert len(files) == 3

    # Delete the middle file -> breaks local chain between file[0] and file[2].
    files[1].unlink()

    # Tamper with file[2]'s payload without updating its hash.
    tampered = files[2].read_text(encoding="utf-8").replace("try_2", "tampered")
    files[2].write_text(tampered, encoding="utf-8")

    drained, broken = audit_spool.drain(source="service")
    assert drained == 2
    assert broken >= 1
    assert audit_spool.backlog_count(source="service") == 0

    helper_store = pg_store["helper"]
    with helper_store.read.helper() as tx:
        evs = events_repo.read(tx, since_id=0, limit=50)
    broken_evs = [e for e in evs if e.kind == "audit.spool_broken"]
    assert len(broken_evs) >= 1
    assert broken_evs[0].severity == "bad"
    assert broken_evs[0].security is True

    # Also prove tail deletion is detected against `.chain-head.xml`.
    audit_spool.spool_event(
        kind="auth.login_failed",
        severity="warn",
        subject={"type": "hub", "id": "auth", "name": "auth"},
        actor={"type": "user", "id": "tail", "name": "tail"},
        at=t0 + timedelta(seconds=30),
        source="service",
    )
    tail_files = sorted(f for f in svc_dir.iterdir() if f.name.endswith(".xml") and not f.name.startswith("."))
    assert len(tail_files) == 1
    tail_files[0].unlink()

    drained_t, broken_t = audit_spool.drain(source="service")
    assert drained_t == 0
    assert broken_t == 1

    with helper_store.read.helper() as tx:
        evs2 = events_repo.read(tx, since_id=0, limit=50)
    tail_broken = [e for e in evs2 if e.kind == "audit.spool_broken" and e.values.get("reason") == "tail_missing"]
    assert len(tail_broken) == 1
