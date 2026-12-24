"""The setup console's Backups card: every route takes the code or a trusted computer, nothing is sent without one."""
from __future__ import annotations

import hashlib
import os
import shutil
import socket
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest
from test_setup_page import CODE, H, Helper, client, env, make, post  # noqa: F401

from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.inventory_database import import_inventory
from spoolwarden import backup, cli, config, helper as setup_helper
from spoolwarden.helper import _jobs as helper_jobs, ops_system, protocol as helper_protocol, server as helper_server

STATIC = Path(cli.__file__).parent.parent / "setup_static"


class Mgr:
    def sync(self):
        pass

    def state(self, serial):
        return None


@pytest.fixture
def app(env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_NATIVE_INVENTORY_DB", str(tmp_path / "native" / "inventory.db"))
    cfg = config.load()
    cfg.update(spoolman_url=NATIVE_URL, inventory_backend="native")
    config.save(cfg)
    (tmp_path / "native").mkdir()
    db = sqlite3.connect(tmp_path / "native" / "inventory.db")
    import_inventory(db, vendors=[], filaments=[], spools=[])
    db.close()
    meta = sqlite3.connect(tmp_path / "native" / "inventory-meta.db")
    meta.execute("create table setting (key text primary key, value text)")
    meta.commit()
    meta.close()
    return make(env, Helper(), Mgr())


def test_listing_needs_the_code(app):
    backup.create()
    assert post(client(app), "backups/list", {}, code=None).status_code in (401, 403)
    assert post(client(app), "backups/list", {}, code="0000-0000").status_code == 403
    r = post(client(app), "backups/list", {}).json()
    assert len(r["backups"]) == 1 and r["keep_days"] == 14


def test_download_gives_the_zip_under_its_own_name(app):
    z = backup.create()
    r = post(client(app), "backups/download", {"name": z.name})
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert f'filename="{z.name}"' in r.headers["content-disposition"] and r.headers["cache-control"] == "no-store"
    assert r.content == z.read_bytes()


def test_a_nightly_tar_downloads_as_a_zip(app, tmp_path):
    import tarfile
    (tmp_path / "backups").mkdir()
    tgz = tmp_path / "backups" / "2026-11-08.tar.gz"
    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(config.paths().etc, arcname="etc/filament-kit")
    r = post(client(app), "backups/download", {"name": tgz.name})
    assert r.status_code == 200 and 'filename="filament-kit-backup-' in r.headers["content-disposition"]
    (tmp_path / "got.zip").write_bytes(r.content)
    assert backup.verify(tmp_path / "got.zip").source == "daily 2026-11-08.tar.gz"


@pytest.mark.parametrize("name", ["../etc/passwd", "nope.zip", "", None, 5, ".restore-1.zip"])
def test_download_takes_only_a_listed_name(app, tmp_path, name):
    backup.create()
    (tmp_path / "backups" / ".restore-1.zip").write_bytes(b"PK")
    assert post(client(app), "backups/download", {"name": name}).status_code == 404


def test_download_needs_the_code(app):
    z = backup.create()
    assert post(client(app), "backups/download", {"name": z.name}, code="0000-0000").status_code == 403


def _upload(app, data, code=CODE):
    headers = {**H, "Content-Type": "application/zip"}
    if code is not None:
        headers["X-Setup-Code"] = code
    return client(app).post("/setup/api/restore/upload", content=data, headers=headers)


def test_upload_checks_the_zip_and_says_what_it_holds(app):
    z = backup.create()
    r = _upload(app, z.read_bytes())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kit"] and body["files"] >= 1 and body["spoolman"] is False and body["replaces_data"] is True
    assert body["sha256"] == hashlib.sha256(z.read_bytes()).hexdigest()
    assert backup.pending().read_bytes() == z.read_bytes() and not backup.uploaded().exists()   # pinned by root


def test_upload_needs_the_code_and_keeps_nothing_without_it(app):
    z = backup.create()
    assert _upload(app, z.read_bytes(), code=None).status_code in (401, 403)
    assert _upload(app, z.read_bytes(), code="0000-0000").status_code == 403
    assert not backup.uploaded().exists()


def test_a_bad_upload_is_refused_and_removed(app, tmp_path):
    z = backup.create()
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(z) as zin, zipfile.ZipFile(bad, "w") as zout:
        for i in zin.infolist():
            zout.writestr(i.filename, zin.read(i) + (b"x" if i.filename.endswith("config.json") else b""))
    r = _upload(app, bad.read_bytes())
    assert r.status_code == 400 and "damaged" in r.json()["error"]
    assert not backup.uploaded().parent.exists()
    assert _upload(app, b"not a zip").status_code == 400


def test_an_upload_over_the_limit_is_refused_by_its_declared_size(app, monkeypatch):
    from spoolwarden.setup_console import backup_tab
    monkeypatch.setattr(backup_tab, "MAX_UPLOAD", 100)
    r = _upload(app, b"x" * 101)
    assert r.status_code == 413 and "spoolwarden restore" in r.json()["error"]
    assert not backup.uploaded().parent.exists() and not backup.pending().exists()


def test_an_upload_over_the_limit_is_cut_off_while_streaming_and_removed(app, monkeypatch):
    from spoolwarden.setup_console import backup_tab
    monkeypatch.setattr(backup_tab, "MAX_UPLOAD", 100)

    def chunks():       # no Content-Length: the size is only known as it arrives
        for _ in range(5):
            yield b"x" * 40
    r = _upload(app, chunks())
    assert r.status_code == 413
    assert not backup.uploaded().parent.exists() and not backup.pending().exists()


def test_a_newer_kits_upload_is_refused(app, monkeypatch):
    from spoolwarden.backup import verifier as backup_verifier
    z = backup.create()
    for mod in (backup.archive, backup_verifier):
        monkeypatch.setattr(mod, "__version__", "0.0.1")
    r = _upload(app, z.read_bytes())
    assert r.status_code == 409 and "install" in r.json()["error"]


def test_a_hub_on_postgresql_refuses_the_upload_and_tells_the_page_so(app, monkeypatch):
    from spoolwarden.enterprise.store.restore import command
    z = backup.create().read_bytes()
    assert post(client(app), "state", {}).json()["restore_database"] == ""
    monkeypatch.setattr(command, "closed_here", lambda: True)
    r = _upload(app, z)
    assert r.status_code == 409 and "not finished in this release" in r.text and not backup.uploaded().exists()
    assert post(client(app), "state", {}).json()["restore_database"] == "closed"


def test_a_hub_with_a_remote_database_server_refuses_the_upload(app, monkeypatch):
    from spoolwarden.enterprise.store.restore import command
    z = backup.create().read_bytes()
    monkeypatch.setattr(command, "page_restore", lambda: "remote")
    r = _upload(app, z)
    assert r.status_code == 409 and "its operator restores it" in r.text and not backup.uploaded().exists()
    assert post(client(app), "state", {}).json()["restore_database"] == "remote"


@pytest.mark.skipif(os.name == "nt", reason="a database restore is POSIX-only")
def test_a_database_backup_on_a_hub_not_on_postgresql_yet_is_left_to_the_command(app, monkeypatch):
    from types import SimpleNamespace

    from spoolwarden.enterprise.store.restore import command
    z = backup.create().read_bytes()
    monkeypatch.setattr(command, "page_restore", lambda: "new")
    assert _upload(app, z).status_code == 200        # any other backup is taken as before
    monkeypatch.setattr(command, "_manifest", lambda _found: object())      # a database backup, nothing against it
    monkeypatch.setattr(command, "database_hub", lambda: True)
    monkeypatch.setattr(command.conninfo, "load_config", lambda: SimpleNamespace(mode="local"))
    monkeypatch.setattr(command.restore_load, "newer_schema", lambda _m: "")
    monkeypatch.setattr(command.key_check, "check_key", lambda _m: None)
    monkeypatch.setattr(command, "_refuse_before_the_stop", lambda _m, new_machine: None)
    r = _upload(app, z)
    assert r.status_code == 409 and "spoolwarden restore <file>" in r.text and "old Hub off" in r.text
    assert not backup.pending().exists()


def test_the_page_restore_follows_the_mode_and_the_database_server(monkeypatch):
    from types import SimpleNamespace

    from spoolwarden import datastore_mode as dm
    from spoolwarden.enterprise.store.restore import command
    monkeypatch.setattr(command.os, "name", "posix")
    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", True)
    mode, server, prepared = [dm.ENTERPRISE_PG], ["local"], [False]     # what the three readers below answer
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode[0]))
    monkeypatch.setattr(command.conninfo, "load_config", lambda: SimpleNamespace(mode=server[0]))
    monkeypatch.setattr(command, "database_hub", lambda: prepared[0])
    assert command.page_restore() == "same"
    server[0] = "remote"
    assert command.page_restore() == "remote"
    mode[0] = dm.LEGACY_SPLIT
    assert command.page_restore() == ""
    prepared[0] = True
    assert command.page_restore() == "new"


def test_restore_closed_follows_the_command_and_the_mode(monkeypatch):
    from spoolwarden import datastore_mode as dm
    from spoolwarden.enterprise.store.restore import command
    monkeypatch.setattr(command.os, "name", "posix")
    for mode, closed in ((dm.ENTERPRISE_PG, True), (dm.HOME, False), (dm.LEGACY_SPLIT, False)):
        monkeypatch.setattr(dm, "read_mode", lambda path=None, mode=mode: dm.ModeState(mode))
        monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", False)
        assert command.closed_here() is closed
        monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", True)
        assert command.closed_here() is False


def test_the_restore_job_takes_the_typed_word(app, monkeypatch):
    started = []
    from spoolwarden import helper as setup_helper
    for mod in (helper_jobs, helper_server):
        monkeypatch.setattr(mod, "_start_job", lambda name, why="", checked=False: started.append(name))
    sha = _upload(app, backup.create().read_bytes()).json()["sha256"]
    assert post(client(app), "job", {"name": "restore", "confirm": "yes", "sha256": sha}).status_code == 400
    assert post(client(app), "job", {"name": "restore", "sha256": sha}).status_code == 400
    assert post(client(app), "job", {"name": "restore", "confirm": "restore"}).status_code == 409    # no hash shown
    assert post(client(app), "job", {"name": "restore", "confirm": "restore", "sha256": "0" * 64}).status_code == 409
    assert post(client(app), "job", {"name": "restore", "confirm": "restore", "sha256": sha}).status_code == 200
    assert started == ["restore"]


def test_forget_drops_the_upload(app):
    _upload(app, backup.create().read_bytes())
    assert post(client(app), "restore/forget", {}).status_code == 200 and not backup.uploaded().exists()
    assert not backup.pending().exists()


def test_keep_days_goes_through_the_helper(app):
    assert post(client(app), "backups/keep", {"days": 30}).json() == {"ok": True, "days": 30}
    assert backup.keep_days(config.load()) == 30
    assert post(client(app), "backups/keep", {"days": 0}).status_code == 400


def test_the_settings_tab_has_the_card_and_the_page_its_script(app):
    assert "[settingsTab]" in (STATIC / "setup.js").read_text(encoding="utf-8")
    src = (STATIC / "setup_backup.js").read_text(encoding="utf-8")
    assert "innerHTML" not in src and "confirm: values[0].trim()" in src and "function backupsGroup(" in src
    assert '"settings_backups_warning"' in src
    assert "/setup/setup_backup.js" in client(app).get("/setup").text


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(socket, "send_fds"), reason="unix sockets")
def test_the_helper_hands_the_backup_over_its_socket_as_an_open_file(app, monkeypatch, tmp_path):
    """Both real ends: the helper's main on an accepted unix socket, HelperClient.open_file on the other side."""
    import tempfile
    import threading

    from spoolwarden import helper as setup_helper, setup_page
    z = backup.create()
    where = Path(tempfile.mkdtemp(prefix="fk-sock-", dir="/tmp"))
    path = str(where / "s.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    monkeypatch.setattr(helper_protocol, "_allowed_uids", lambda: {os.getuid()})

    def helper_side():
        conn, _ = srv.accept()
        with conn:
            out = os.fdopen(os.dup(conn.fileno()), "wb")
            monkeypatch.setattr(helper_server, "_stdin_fd", lambda: conn.fileno())
            monkeypatch.setattr(sys, "stdout", type("O", (), {"buffer": out})())
            setup_helper.main([])
            out.close()
    t = threading.Thread(target=helper_side, daemon=True)
    t.start()
    try:
        reply, fh = setup_page.HelperClient(path, timeout=20).open_file(
            {"op": "backup_open", "code": CODE, "name": z.name, "client": "test"})
        t.join(20)
        assert reply["ok"] is True and reply["download"] == z.name and "fd" not in reply
        with fh:
            assert fh.read() == z.read_bytes()
    finally:
        srv.close()
        shutil.rmtree(where, ignore_errors=True)


@pytest.mark.skipif(not hasattr(socket, "send_fds") or not os.path.isdir("/proc/self/fd"), reason="SCM_RIGHTS, Linux")
def test_a_file_that_comes_with_a_broken_reply_is_closed(tmp_path):
    """Audit v0.5.0 finding 2: open_file used to leave the received descriptor open when the reply was not JSON."""
    import threading
    from spoolwarden import setup_page
    path = str(tmp_path / "h.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    target = tmp_path / "f"
    target.write_bytes(b"x")

    def serve():
        c, _ = srv.accept()
        with c:
            c.recv(65536)
            fd = os.open(target, os.O_RDONLY)
            try:
                socket.send_fds(c, [b"this is not json"], [fd])
            finally:
                os.close(fd)

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    before = set(os.listdir("/proc/self/fd"))
    reply, fh = setup_page.HelperClient(path, timeout=10).open_file({"op": "backup_open"})
    t.join(5)
    srv.close()
    assert fh is None and reply["ok"] is False
    leaked = [fd for fd in set(os.listdir("/proc/self/fd")) - before
              if os.path.realpath(f"/proc/self/fd/{fd}") == str(target)]
    assert leaked == []


def test_the_last_backup_time_needs_no_code_and_shows_nothing_else(app):
    import re
    assert client(app).get("/setup/api/state").json()["backup"] == {"last": None}
    z = backup.create()
    c = client(app)                                   # no code, no cookie
    s = c.get("/setup/api/state")
    assert s.status_code == 200 and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", s.json()["backup"]["last"])
    assert set(s.json()["backup"]) == {"last"}
    assert z.name not in s.text and str(z.parent) not in s.text
    r = setup_helper.handle({"op": "backup_last"})     # the helper: no code either, and only the time
    assert set(r) == {"ok", "status", "last"}
    assert post(client(app), "backups/list", {}, code=None).status_code in (401, 403)


def test_restore_upload_refuses_oversized_content_length_and_midstream_cutoff(app, monkeypatch):
    from spoolwarden.setup_console import backup_tab

    monkeypatch.setattr(backup_tab, "MAX_UPLOAD", 64)
    # 1) Declared Content-Length above MAX_UPLOAD is refused before touching disk
    r_cl = client(app).post(
        "/setup/api/restore/upload",
        content=b"x" * 100,
        headers={**H, "Content-Type": "application/zip", "X-Setup-Code": CODE},
    )
    assert r_cl.status_code == 413
    assert not backup.uploaded().exists()

    # 2) Chunked stream without Content-Length that crosses MAX_UPLOAD mid-stream is refused and cleaned up
    def chunks():
        yield b"a" * 40
        yield b"b" * 40

    r_stream = client(app).post(
        "/setup/api/restore/upload",
        content=chunks(),
        headers={**H, "Content-Type": "application/zip", "X-Setup-Code": CODE},
    )
    assert r_stream.status_code == 413
    assert not backup.uploaded().exists()
    assert not backup.uploaded().parent.exists()
