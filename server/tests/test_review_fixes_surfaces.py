"""Regression tests for M-06, LM-03, LM-08, LM-09, LM-11, and SU-01."""
from __future__ import annotations

import os
from pathlib import Path

import anyio
import pytest
from starlette.testclient import TestClient

from spoolwarden import backup, config, modules, setup_code
from spoolwarden.setup_console import backup_tab, jobs, summaries
from spoolwarden.station import panel, state as st
from test_enterprise_c3_fixes import (  # noqa: F401
    ADMIN_PW,
    _make_page_and_client,
    _multiuser,
    _signed_in,
    enterprise_env,
    users,
)
from test_setup_page import BASE, CODE, HOME, Helper, client, make


def test_m06_trust_rejects_non_string_code_with_400(enterprise_env):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _, c = _make_page_and_client()
    _signed_in(c, boss, kind="browser", auth_method="local", seal=True)
    for bad_code in (None, 123):
        r = c.post("/setup/api/trust", json={"code": bad_code}, headers={"Origin": str(c.base_url)})
        assert r.status_code == 400, (bad_code, r.text)


def test_lm03_station_state_view_copies_photos_list():
    with st.lock:
        orig_photos = st.state.get("photos")
        st.state["photos"] = ["a.jpg", "b.jpg"]
    try:
        snap = st.view()
        assert snap["photos"] == ["a.jpg", "b.jpg"]
        snap["photos"].append("c.jpg")
        with st.lock:
            assert st.state["photos"] == ["a.jpg", "b.jpg"]
    finally:
        with st.lock:
            st.state["photos"] = orig_photos


def test_lm08_jobs_redacted_does_not_overwrite_longer_memo_with_prefix(monkeypatch):
    with jobs._memo_lock:
        orig_memo = jobs._memo
        jobs._memo = (b"line1\nline2\n", "LINE1\nLINE2\n")
    try:
        monkeypatch.setattr(jobs.redact, "text", lambda s: s.upper())
        out = jobs._redacted(b"line1\n")
        assert out == "LINE1\n"
        with jobs._memo_lock:
            assert jobs._memo == (b"line1\nline2\n", "LINE1\nLINE2\n")
    finally:
        with jobs._memo_lock:
            jobs._memo = orig_memo


def test_lm09_upload_zip_closes_fd_when_fdopen_fails(tmp_path, monkeypatch):
    for d in ("etc", "state", "backups"):
        (tmp_path / d).mkdir()
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    cfg = config.load()
    cfg["web"] = {**cfg["web"], "lan": ["192.0.2.0/24"]}
    config.save(cfg)
    setup_code.write(CODE)

    c = TestClient(make(tmp_path, Helper()), base_url=BASE, client=HOME, raise_server_exceptions=False)

    opened_fd: int | None = None
    real_open = os.open

    def spy_open(path, flags, mode=0o777, *args, **kwargs):
        nonlocal opened_fd
        fd = real_open(path, flags, mode, *args, **kwargs)
        if Path(path).name == "backup.zip.part":
            opened_fd = fd
        return fd

    closed: list[int] = []
    real_close = os.close

    def spy_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    real_fdopen = os.fdopen

    def fail_fdopen(fd: int, mode: str):
        if mode == "wb" and opened_fd is not None and fd == opened_fd:
            raise OSError("fdopen failed")
        return real_fdopen(fd, mode)

    monkeypatch.setattr(backup_tab.os, "open", spy_open)
    monkeypatch.setattr(backup_tab.os, "fdopen", fail_fdopen)
    monkeypatch.setattr(backup_tab.os, "close", spy_close)

    r = c.post(
        "/setup/api/restore/upload",
        content=b"PK\x03\x04test",
        headers={"X-Setup-Code": CODE, "Origin": str(c.base_url)},
    )
    assert r.status_code == 500
    assert opened_fd is not None and opened_fd in closed


def test_lm09_upload_zip_closes_fh_and_removes_temp_on_cancellation(tmp_path, monkeypatch):
    for d in ("etc", "state", "backups"):
        (tmp_path / d).mkdir()
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    cfg = config.load()
    cfg["web"] = {**cfg["web"], "lan": ["192.0.2.0/24"]}
    config.save(cfg)
    setup_code.write(CODE)

    class _DummyPage:
        def guard(self, fn, **kwargs):
            return fn

    upload_zip = dict((path, fn) for path, fn, _ in backup_tab.routes(_DummyPage()))["/restore/upload"]

    class _FakeRequest:
        headers: dict[str, str] = {}

        async def stream(self):
            yield b"PK\x03\x04"
            raise anyio.get_cancelled_exc_class()()

    opened_fhs: list = []
    real_fdopen = os.fdopen

    def spy_fdopen(fd: int, mode: str, *args, **kwargs):
        fh = real_fdopen(fd, mode, *args, **kwargs)
        if mode == "wb":
            opened_fhs.append(fh)
        return fh

    monkeypatch.setattr(backup_tab.os, "fdopen", spy_fdopen)

    async def _run():
        with pytest.raises(anyio.get_cancelled_exc_class()):
            await upload_zip(_FakeRequest(), {"code": CODE})

    anyio.run(_run)

    assert len(opened_fhs) == 1
    assert opened_fhs[0].closed
    assert not backup.uploaded().parent.exists()


def test_lm11_panel_on_scale_rejects_extra_or_missing_parts():
    with st.lock:
        orig = st.state.get("panel_scale")
        st.state["panel_scale"] = None
    try:
        panel.on_scale(b"W 123.4 1 extra")
        panel.on_scale(b"W 123.4")
        with st.lock:
            assert st.state["panel_scale"] is None
    finally:
        with st.lock:
            st.state["panel_scale"] = orig


def test_su01_summaries_enterprise_status_and_store_unavailable(monkeypatch):
    cfg_off = {"modules": {"enterprise": False}}
    assert summaries._enterprise(cfg_off) is None

    cfg_on = {"modules": {n: True for n in modules.MODULES}}

    class _Pub:
        def __init__(self, toggles_on):
            self.toggles_on = toggles_on

    import spoolwarden.setup_page as sp

    monkeypatch.setattr(sp, "_public_policy", lambda: _Pub(frozenset({"oidc_sso"})))
    assert summaries._enterprise(cfg_on) == "SSO on"

    monkeypatch.setattr(sp, "_public_policy", lambda: _Pub(frozenset()))
    assert summaries._enterprise(cfg_on) == "Enabled"

    class _Unavailable(RuntimeError):
        pass

    def _boom():
        raise _Unavailable("db down")

    monkeypatch.setattr(sp, "_public_policy", _boom)
    monkeypatch.setattr(sp, "_is_store_unavailable", lambda exc: isinstance(exc, _Unavailable))
    with pytest.raises(_Unavailable, match="db down"):
        summaries._enterprise(cfg_on)
