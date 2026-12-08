"""Focused unit tests for core review fixes (LM-04, LM-05, LM-06, LM-07, LO-01, LBO-01)."""
from __future__ import annotations

import base64
import builtins
import errno
import hashlib
import logging
import os
import stat
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# LM-04: _verify_password_phc ImportError fallback hardening
# ---------------------------------------------------------------------------


def _block_password_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def _fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "spoolwarden.enterprise.auth" or (
            name == "spoolwarden.enterprise.auth.password_hash"
        ):
            raise ImportError("blocked for fallback test")
        if fromlist and "password_hash" in fromlist and name.endswith("enterprise.auth"):
            raise ImportError("blocked for fallback test")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fake_import)


def _b64_nopad(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii").rstrip("=")


def test_verify_password_phc_fallback_valid_and_validation_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    from spoolwarden.helper import _auth_crypto

    _block_password_hash(monkeypatch)
    salt = b"0123456789abcdef"
    dk = hashlib.scrypt(b"correct-horse", salt=salt, n=1 << 10, r=1, p=1, dklen=32)
    phc = f"$scrypt$ln=10,r=1,p=1${_b64_nopad(salt)}${_b64_nopad(dk)}"

    assert _auth_crypto._verify_password_phc("correct-horse", phc) == (True, True)
    assert _auth_crypto._verify_password_phc("wrong", phc) == (False, False)

    # Invalid base64 (non-alphabet char) rejected by validate=True
    bad_b64 = f"$scrypt$ln=10,r=1,p=1$!!!!${_b64_nopad(dk)}"
    assert _auth_crypto._verify_password_phc("correct-horse", bad_b64) == (False, False)

    # Salt too short (< 8 bytes)
    short_salt = f"$scrypt$ln=10,r=1,p=1${_b64_nopad(b'1234')}${_b64_nopad(dk)}"
    assert _auth_crypto._verify_password_phc("correct-horse", short_salt) == (False, False)

    # Expected dk too short (< 16 bytes)
    short_dk = f"$scrypt$ln=10,r=1,p=1${_b64_nopad(salt)}${_b64_nopad(b'12345678')}"
    assert _auth_crypto._verify_password_phc("correct-horse", short_dk) == (False, False)

    # Memory requirement exceeding 256 MiB rejected before calling scrypt
    huge_mem = f"$scrypt$ln=20,r=32,p=1${_b64_nopad(salt)}${_b64_nopad(dk)}"
    assert _auth_crypto._verify_password_phc("correct-horse", huge_mem) == (False, False)

    # ValueError from hashlib.scrypt returns (False, False)
    monkeypatch.setattr(hashlib, "scrypt", lambda *a, **kw: (_ for _ in ()).throw(ValueError("bad scrypt")))
    assert _auth_crypto._verify_password_phc("correct-horse", phc) == (False, False)


# ---------------------------------------------------------------------------
# LM-05: acl._read only returns None for _NO_ACL_ERRNOS
# ---------------------------------------------------------------------------


def test_acl_read_returns_none_only_for_no_acl_errnos(monkeypatch: pytest.MonkeyPatch) -> None:
    from spoolwarden import acl

    no_acl_err = next(iter(acl._NO_ACL_ERRNOS))
    monkeypatch.setattr(
        os,
        "getxattr",
        lambda *a, **kw: (_ for _ in ()).throw(OSError(no_acl_err, "no attr")),
        raising=False,
    )
    assert acl._read("/tmp/nonexistent", acl.ACCESS) is None

    monkeypatch.setattr(
        os,
        "getxattr",
        lambda *a, **kw: (_ for _ in ()).throw(OSError(errno.EACCES, "permission denied")),
        raising=False,
    )
    with pytest.raises(OSError) as exc_info:
        acl._read("/tmp/nonexistent", acl.ACCESS)
    assert exc_info.value.errno == errno.EACCES


# ---------------------------------------------------------------------------
# LM-06: web_access._copy closes raw fds if os.fdopen fails
# ---------------------------------------------------------------------------


def test_web_access_copy_closes_fds_on_fdopen_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from spoolwarden import nofollow, web_access

    closed: list[int] = []
    unlinked: list[str] = []

    monkeypatch.setattr(nofollow, "lstat_at", lambda *a, **kw: types.SimpleNamespace(st_mode=stat.S_IFREG | 0o640))
    monkeypatch.setattr(nofollow, "open_node", lambda *a, **kw: 100)
    monkeypatch.setattr(os, "open", lambda *a, **kw: 200)
    monkeypatch.setattr(os, "dup", lambda fd: 300)
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(os, "unlink", lambda name, **kw: unlinked.append(name))

    # Failure on first os.fdopen(out, "wb")
    def _fail_first(fd, mode):
        raise OSError("fdopen out failed")

    monkeypatch.setattr(os, "fdopen", _fail_first)
    with pytest.raises(OSError, match="fdopen out failed"):
        web_access._copy(10, 20, "cfg.json", Path("/tmp/src"), Path("/tmp/dst"), 1000, 1000, lambda *a: None)
    assert 200 in closed
    assert 100 in closed
    assert unlinked == ["cfg.json"]

    # Failure on second os.fdopen(dup_fd, "rb")
    closed.clear()
    unlinked.clear()

    class _DummyFile:
        def __init__(self, fd):
            self._fd = fd

        def __enter__(self):
            return self

        def __exit__(self, *a):
            closed.append(self._fd)

        def fileno(self):
            return self._fd

    def _fail_second(fd, mode):
        if mode == "wb":
            return _DummyFile(fd)
        raise OSError("fdopen dup failed")

    monkeypatch.setattr(os, "fdopen", _fail_second)
    with pytest.raises(OSError, match="fdopen dup failed"):
        web_access._copy(10, 20, "cfg.json", Path("/tmp/src"), Path("/tmp/dst"), 1000, 1000, lambda *a: None)
    assert 300 in closed
    assert 200 in closed
    assert 100 in closed
    assert unlinked == ["cfg.json"]


# ---------------------------------------------------------------------------
# LM-07: Outbox._load moves unreadable XML under events._FileLock
# ---------------------------------------------------------------------------


def test_outbox_load_moves_unreadable_under_file_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from spoolwarden import events
    from spoolwarden.web.event_outbox import Outbox

    outbox_path = tmp_path / "events-outbox.xml"
    outbox_path.write_text("<not-valid-xml", encoding="utf-8")

    calls: list[tuple[str, Path]] = []

    class _FakeLock:
        def __init__(self, path: Path, needed: bool = False):
            calls.append(("lock_init", path))
            assert needed is True

        def __enter__(self):
            calls.append(("lock_enter", outbox_path))
            return self

        def __exit__(self, *a):
            calls.append(("lock_exit", outbox_path))

    real_replace = events._replace
    monkeypatch.setattr(events, "_FileLock", _FakeLock)
    monkeypatch.setattr(events, "_replace", lambda s, d: calls.append(("replace", d)) or real_replace(s, d))
    monkeypatch.setattr(events, "_sync_dir", lambda p: calls.append(("sync_dir", p)))

    box = Outbox(outbox_path)
    items = box._load()
    assert items == []
    assert not outbox_path.exists()
    assert outbox_path.with_name("events-outbox.xml.unreadable").exists()
    assert [c[0] for c in calls] == ["lock_init", "lock_enter", "replace", "sync_dir", "lock_exit"]


# ---------------------------------------------------------------------------
# LO-01: event_sink._should_audit logs at DEBUG on policy read failure
# ---------------------------------------------------------------------------


def test_should_audit_logs_debug_on_policy_error(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    from spoolwarden import enterprise, event_sink

    monkeypatch.setattr(enterprise, "is_enabled", lambda: (_ for _ in ()).throw(RuntimeError("pg down")))
    with caplog.at_level(logging.DEBUG, logger="spoolwarden.event_sink"):
        assert event_sink._should_audit("spool.moved") is True
    assert any("policy read failed checking activity_audit" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# LBO-01: _enterprise_requires_admin and _check_mapped_role accept toggles
# ---------------------------------------------------------------------------


def test_enterprise_requires_admin_and_check_mapped_role_toggles(monkeypatch: pytest.MonkeyPatch) -> None:
    from spoolwarden.helper import access

    pg_calls = []
    monkeypatch.setattr(access, "_pg_get_toggles", lambda: pg_calls.append(1) or {"rbac": True})
    monkeypatch.setattr(access, "_pg_role_allows", lambda role_id, fn_key, lvl: True)
    monkeypatch.setattr(access, "_enterprise_subset_violation", lambda op, req, role_id: None)

    # 2-arg compatibility
    assert access._enterprise_requires_admin("enterprise_policy_set", {"toggles": {"rbac": False}}) is True
    assert len(pg_calls) == 1

    # 3-arg with explicit toggles avoids _pg_get_toggles
    pg_calls.clear()
    row = SimpleNamespace(role_id="operator")
    denied = access._check_mapped_role(
        "enterprise_policy_set",
        {"toggles": {"activity_audit": False}},
        row,
        rbac_on=True,
        toggles={"rbac": True, "activity_audit": True},
    )
    assert denied == "administrator role required for security-critical policy or secret changes"
    assert pg_calls == []
