"""No folder of the kit is writable by the web unit's user. Its preset/line writes, the
shared label-read cap and the order history go through the kit API; its failed reads stay in its own folder; the
kit's writers never follow a link planted where the web could once write; the H2D slot token is readable by it."""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from spoolwarden import api, config, intake, modules, pairing, web_access
from spoolwarden.profiles import statexml
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.apply import executor as apply_executor

ROOT = Path(__file__).resolve().parents[2]
LINUX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")


@pytest.fixture
def kit(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    cfg = config.load()
    modules.native_settings(cfg)      # the settings a 0.8.0 Hub has: the built-in inventory
    cfg["modules"] = {n: True for n in modules.MODES["server"] | {"ai_intake", "orders"}}
    config.save(cfg)
    return tmp_path


def _client(**kw):
    app = api.create_app(InventoryClient("http://127.0.0.1:9"), printers=object(), camera_hub=object(), mapper=object(),
                         enabled_modules=frozenset(modules.enabled(config.load())) - {"printers"}, **kw)
    tok = pairing.redeem_code(pairing.issue("web (MCP)", role="web").code)
    return TestClient(app), {"Authorization": f"Bearer {tok}"}


def _bearer(name: str, role=None) -> dict:
    return {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue(name, role=role).code)}"}


# ---------- the read cap and the orders, through the kit ----------

def test_kit_cap_routes_take_and_refund_the_kits_cap(kit):
    cfg = config.load()
    cfg["reads_per_day"] = 2
    config.save(cfg)
    c, h = _client()
    t1 = c.post("/api/intake/cap/take", headers=h, json={}).json()["ticket"]
    assert c.post("/api/intake/cap/take", headers=h, json={}).status_code == 200
    r = c.post("/api/intake/cap/take", headers=h, json={})
    assert r.status_code == 429 and r.json()["error"] == "daily_cap"
    assert c.post("/api/intake/cap/refund", headers=h, json={"ticket": t1}).status_code == 200
    assert c.post("/api/intake/cap/take", headers=h, json={}).status_code == 200
    assert c.post("/api/intake/cap/take", json={}).status_code == 401


def test_kit_cap_refund_needs_a_live_ticket_of_the_same_device(kit):
    c, h = _client()
    other = {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue('phone').code)}"}
    reads = kit / "state" / "reads.json"
    t = c.post("/api/intake/cap/take", headers=h, json={}).json()["ticket"]
    for body in ({}, {"ticket": "made-up"}, {"ticket": 5}):
        r = c.post("/api/intake/cap/refund", headers=h, json=body)
        assert r.status_code == 409 and r.json()["error"] == "refund_refused", body
    r = c.post("/api/intake/cap/refund", headers=other, json={"ticket": t})
    assert r.status_code == 409 and intake.reads_today(reads) == 1
    assert c.post("/api/intake/cap/refund", headers=h, json={"ticket": t}).status_code == 200
    assert intake.reads_today(reads) == 0
    assert c.post("/api/intake/cap/refund", headers=h, json={"ticket": t}).status_code == 409
    assert c.post("/api/intake/cap/refund", json={"ticket": t}).status_code == 401


def test_kit_orders_route_leaves_the_block_out_for_a_missing_file(kit):
    cfg = config.load()
    cfg["orders"] = {"file": str(kit / "state" / "no-such-orders.json")}
    config.save(cfg)
    c, h = _client()
    assert c.get("/api/intake/orders", headers=h).json() == {"orders": None}


def test_kit_orders_route_reads_the_orders_file(kit):
    f = kit / "state" / "orders.json"
    f.write_text(json.dumps({"items": [{"order": "o1", "asin": "B0EXAMPLE", "title": "PLA"}]}), encoding="utf-8")
    cfg = config.load()
    cfg["orders"] = {"file": str(f)}
    config.save(cfg)
    c, h = _client()
    assert c.get("/api/intake/orders", headers=h).json()["orders"][0]["asin"] == "B0EXAMPLE"
    assert c.get("/api/intake/orders").status_code == 401


def _orders_file(kit):
    f = kit / "state" / "orders.json"
    f.write_text(json.dumps({"items": [{"order": "o1", "asin": "B0EXAMPLE", "title": "PLA"}]}), encoding="utf-8")
    cfg = config.load()
    cfg["orders"] = {"file": str(f)}
    config.save(cfg)


@pytest.mark.parametrize("name", ["phone", "pc", "station"])
def test_kit_orders_route_refuses_every_device_but_the_web_unit(kit, name):
    _orders_file(kit)
    c, h = _client()
    r = c.get("/api/intake/orders", headers=_bearer(name))
    assert r.status_code == 403 and r.json()["error"] == "forbidden"
    assert c.get("/api/intake/orders", headers=h).status_code == 200


def test_kit_orders_route_refuses_a_device_only_named_like_the_web_unit_until_apply_marks_it(kit):
    _orders_file(kit)
    c, _ = _client()
    old = _bearer("web (MCP)")                           # paired before roles existed
    assert c.get("/api/intake/orders", headers=old).status_code == 403
    assert web_access.mark_web_device() == 1
    assert c.get("/api/intake/orders", headers=old).json()["orders"][0]["asin"] == "B0EXAMPLE"
    assert web_access.mark_web_device() == 0             # marked once


@LINUX
def test_root_pairing_of_the_web_unit_marks_its_device(kit):
    web_access.pair(os.getuid(), os.getgid(), chown=lambda *a: None)
    devs = json.loads((kit / "state" / "devices.json").read_text(encoding="utf-8"))
    assert [d.get("role") for d in devs if d["name"] == "web (MCP)"] == ["web"]


def test_apply_marks_the_web_units_old_pairing(kit, monkeypatch):
    from spoolwarden import apply
    import types
    seen = []
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.setitem(sys.modules, "pwd", types.SimpleNamespace(getpwnam=lambda n: types.SimpleNamespace(
        pw_uid=54321, pw_gid=54321)))
    for name in ("migrate", "shared_files", "pair", "grant"):
        monkeypatch.setattr(web_access, name, lambda *a, _n=name, **k: seen.append(_n) or [])
    monkeypatch.setattr(web_access, "mark_web_device", lambda: seen.append("mark") or 0)
    apply_executor._web_state(apply._Exec(lambda cmd: None, Path("."), Path("/")))
    assert seen.index("mark") < seen.index("pair")


def test_web_cap_asks_the_kit():
    pytest.importorskip("mcp")  # the web extra
    from spoolwarden.web import slots
    from spoolwarden.web.intake import KitCap

    class Kit:
        def __init__(self):
            self.calls = []

        def post(self, path, body):
            self.calls.append((path, body))
            if len(self.calls) > 1 and path.endswith("/take"):
                raise slots.SlotError("daily limit of 60 label reads reached", code="daily_cap", http=429)
            return {"ok": True, "ticket": "T1"} if path.endswith("/take") else {"ok": True}
    k = Kit()
    cap = KitCap(k)
    cap.take()
    cap.refund()
    assert k.calls == [("/api/intake/cap/take", {}), ("/api/intake/cap/refund", {"ticket": "T1"})]
    with pytest.raises(intake.CapReached):
        KitCap(k).take()
    KitCap(k).refund()                     # nothing taken: nothing to give back, no call
    assert len(k.calls) == 3


def test_read_context_takes_the_orders_from_the_kit(kit, monkeypatch):
    monkeypatch.setattr(intake.tagsources, "fresh_unknown_tag", lambda cfg, sm: None)
    ctx = intake.read_context(config.load(), None, None, orders_from=lambda: [{"asin": "B0EXAMPLE"}])
    assert ctx["orders"] == [{"asin": "B0EXAMPLE"}]


def test_failed_reads_go_to_the_web_units_own_folder(kit, monkeypatch, tmp_path):
    monkeypatch.setenv("FK_FAILED_DIR", str(tmp_path / "web-failed"))
    assert intake._failed_dir() == tmp_path / "web-failed"
    unit = (ROOT / "install/systemd/filament-kit-web.service").read_text(encoding="utf-8")
    assert "Environment=FK_FAILED_DIR=/var/lib/filament-kit-web/failed\n" in unit


def test_an_unconfigured_web_unit_is_not_restarted_forever():
    """FA-044: __main__ exits 2 when web.public_url is missing; a restart every 5 s would only repeat it."""
    unit = (ROOT / "install/systemd/filament-kit-web.service").read_text(encoding="utf-8")
    assert "RestartPreventExitStatus=2\n" in unit and "return 2" in (
        ROOT / "server/spoolwarden/web/__main__.py").read_text(encoding="utf-8")


# ---------- preset writes through the kit ----------

def test_kit_routes_for_the_webs_preset_writes(kit, monkeypatch):
    from spoolwarden.web import presets
    seen = []
    monkeypatch.setattr(presets, "add_ids", lambda sm, line, ids: seen.append(("add", line, ids)) or {"output": "a"})
    monkeypatch.setattr(presets, "add_line", lambda sm, *a: seen.append(("new", *a)) or {"output": "n"})
    monkeypatch.setattr(presets, "generate", lambda: seen.append(("gen",)) or {"output": "g"})
    c, h = _client()
    assert c.post("/api/profiles/web/line_add", headers=h, json={"line": "L", "ids": [3]}).json() == {"output": "a"}
    assert c.post("/api/profiles/web/line_new", headers=h, json={
        "name": "Acme PLA", "vendor": "Acme", "ids": [3], "orca_parent": "", "bs_template": "Generic PLA"}).json() \
        == {"output": "n"}
    assert c.post("/api/profiles/web/generate", headers=h, json={}).json() == {"output": "g"}
    assert seen == [("add", "L", [3]), ("new", "Acme PLA", "Acme", [3], "", "Generic PLA"), ("gen",)]
    assert c.post("/api/profiles/web/line_add", headers=h, json={"line": "L", "ids": ["x"]}).status_code == 400
    assert c.post("/api/profiles/web/generate", json={}).status_code == 401


def test_web_tools_send_preset_writes_to_the_kit(kit):
    from spoolwarden.web import mcp_tools

    class Kit:
        calls = []

        def post(self, path, body):
            self.calls.append((path, body))
            return {"output": "ok"}
    tools = mcp_tools.Tools(None, kit_api=Kit(), kit_writes=True)
    tools.add_filaments_to_line("L", [3])
    tools.add_line("Acme PLA", "Acme", [3], "", "Generic PLA")
    tools.generate()
    assert [p for p, _ in Kit.calls] == ["/api/profiles/web/line_add", "/api/profiles/web/line_new",
                                         "/api/profiles/web/generate"]


def test_the_web_app_builds_its_tools_with_kit_writes():
    src = (ROOT / "server/spoolwarden/web/app.py").read_text(encoding="utf-8")
    assert "mcp_tools.Tools(sm, kit_api=kit_api, kit_writes=True)" in src


# ---------- what the web user is granted now ----------

@LINUX
def test_no_kit_folder_is_writable_by_the_web_user(kit, tmp_path):
    from spoolwarden import acl
    if not acl.supported():
        pytest.skip("no xattrs")
    try:
        acl.grant(tmp_path, {54321: acl.R})
    except OSError:
        pytest.skip("no ACLs on this file system")
    st = kit / "state"
    for d in ("profiles", "failed", "library", "web"):
        (st / d).mkdir()
    web_access.shared_files(os.getuid(), os.getgid(), chown=lambda *a: None)
    web_access.grant(54321, os.getuid())
    for d in ("profiles", "library"):
        assert acl.users_of(st / d)[54321] & acl.W == 0, d
    # Reader tokens moved to Hub-only state/web. The web service must not
    # regain read or write access there merely to satisfy the legacy test.
    assert 54321 not in acl.users_of(st / "web")
    assert 54321 not in acl.users_of(st / "failed")
    assert acl.users_of(st / "profiles", acl.DEFAULT)[54321] & acl.W == 0
    assert not (st / "reads.json").exists() or 54321 not in acl.users_of(st / "reads.json")
    assert acl.users_of(st / "inventory.lock") == {54321: acl.R}       # a lock is taken on a read-only fd


@LINUX
def test_the_apply_takes_back_the_web_users_read_on_the_old_slot_token(kit, tmp_path):
    """An install that used the old scanner's slot service granted the web unit read on its token
    file; with slot_service gone, the next `modules apply` (web_access.grant) takes that grant back."""
    from spoolwarden import acl
    if not acl.supported():
        pytest.skip("no xattrs")
    token = kit / "etc" / "h2d_token"
    token.write_text("t" + chr(10), encoding="utf-8")
    try:
        acl.grant(token, {54321: acl.R, 54322: acl.R})
    except OSError:
        pytest.skip("no ACLs on this file system")
    cfg = config.load()
    cfg["slot_service"] = {"state_url": "x", "set_url": "y", "token_file": str(token)}
    config.save(cfg)
    for d in ("profiles", "failed", "library", "web"):
        (kit / "state" / d).mkdir(exist_ok=True)
    web_access.grant(54321, os.getuid())
    assert acl.users_of(token) == {54322: acl.R}                      # only the web user's grant is taken
    assert token.read_text() == "t" + chr(10)
    assert acl.revoke(token, {54321}) is False                         # nothing left to take


def test_the_web_writes_only_its_own_folder():
    assert web_access.RW_TREES == ()
    assert set(web_access.LOCK_FILES) == {"inventory.lock", "profiles/lines.lock", "profiles/live.lock",
                                          "profiles/state.lock", "profiles/build.lock"}
    unit = (ROOT / "install/systemd/filament-kit-web.service").read_text(encoding="utf-8")
    assert [ln for ln in unit.splitlines() if ln.startswith("ReadWritePaths=")] == [
        "ReadWritePaths=/var/lib/filament-kit-web"]


@LINUX
def test_a_lock_is_taken_on_a_file_the_process_may_only_read(kit):
    import fcntl
    f = kit / "state" / "ro.lock"
    f.write_text("", encoding="utf-8")
    os.chmod(f, 0o444)
    if os.access(f, os.W_OK):
        pytest.skip("running as root")
    with pairing.open_lock(f) as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@pytest.mark.parametrize("err", [13, 1, 30])     # EACCES, EPERM, EROFS
def test_open_lock_falls_back_to_read_only_on_any_refused_write(kit, monkeypatch, err):
    f = kit / "state" / "ro.lock"
    f.write_text("", encoding="utf-8")
    real = os.open

    def opener(path, flags, *a):
        if flags & (os.O_WRONLY | os.O_RDWR):
            raise OSError(err, os.strerror(err), str(path))
        return real(path, flags, *a)
    monkeypatch.setattr(pairing.os, "open", opener)
    with pairing.open_lock(f) as fh:
        assert fh.mode == "r"


def test_open_lock_says_what_is_wrong_when_a_read_only_lock_is_missing(kit, monkeypatch):
    f = kit / "state" / "gone.lock"

    def opener(path, flags, *a):
        if flags & (os.O_WRONLY | os.O_RDWR):
            raise OSError(30, "Read-only file system", str(path))
        raise FileNotFoundError(2, "No such file or directory", str(path))
    monkeypatch.setattr(pairing.os, "open", opener)
    with pytest.raises(pairing.LockUnavailable) as e:
        pairing.open_lock(f)
    assert "gone.lock" in str(e.value) and "modules apply" in str(e.value)
    assert isinstance(e.value, OSError)


@LINUX
def test_open_lock_does_not_follow_a_link(kit, tmp_path):
    target = tmp_path / "printers.json"
    target.write_text("{}", encoding="utf-8")
    link = kit / "state" / "x.lock"
    link.symlink_to(target)
    with pytest.raises(OSError):
        pairing.open_lock(link)


@LINUX
def test_give_to_state_owner_does_not_follow_a_link(kit, tmp_path, monkeypatch):
    target = tmp_path / "root-file"
    target.write_text("x", encoding="utf-8")
    (kit / "state" / "anything").symlink_to(target)
    calls = []
    monkeypatch.setattr(pairing.os, "geteuid", lambda: 0)
    monkeypatch.setattr(pairing.os, "chown", lambda p, u, g, **kw: calls.append(("chown", kw)))
    monkeypatch.setattr(pairing.os, "fchown", lambda fd, u, g: calls.append(("fchown", os.fstat(fd).st_ino)))
    try:        # by name without following the link (lchown), or through a descriptor that refuses the link
        pairing.give_to_state_owner(kit / "state" / "anything")
    except OSError:
        pass
    assert all(c == ("chown", {"follow_symlinks": False}) for c in calls if c[0] == "chown"), calls
    assert ("fchown", os.stat(target).st_ino) not in calls, calls


@LINUX
def test_write_atomic_sets_mode_and_owner_on_the_open_file(kit, monkeypatch):
    monkeypatch.setattr(pairing.os, "chmod", lambda *a, **k: pytest.fail("chmod by path"))
    f = kit / "state" / "x.json"
    pairing._write_atomic(f, b"{}", 0o640)
    assert f.read_bytes() == b"{}" and (f.stat().st_mode & 0o777) == 0o640


@LINUX
def test_keep_does_not_follow_a_planted_link(kit, monkeypatch, tmp_path):
    monkeypatch.setenv("FK_FAILED_DIR", str(tmp_path / "failed"))
    target = tmp_path / "printers.json"
    target.write_text("{}", encoding="utf-8")
    d = tmp_path / "failed" / "r1"
    d.mkdir(parents=True)
    (d / "meta.xml").symlink_to(target)
    with pytest.raises(OSError):
        intake._keep("r1", [b"jpeg"], "hint", None)
    assert target.read_text(encoding="utf-8") == "{}"


# ---------- minors ----------

def test_grant_web_read_warns_with_the_file_name(kit, monkeypatch, caplog):
    from spoolwarden import acl
    monkeypatch.setattr(config.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(config, "uid_of", lambda u: 54321)
    monkeypatch.setattr(acl, "supported", lambda: True)

    def boom(*a, **k):
        raise OSError(95, "Operation not supported")
    monkeypatch.setattr(acl, "grant", boom)
    with caplog.at_level(logging.WARNING):
        config.grant_web_read(kit / "etc" / "config.json")
    assert "config.json" in caplog.text and "filament-kit-web" in caplog.text


def test_read_cap_is_replaced_atomically_again(kit):
    f = kit / "state" / "reads.json"
    cap = intake.ReadCap(f, 5)
    cap.take()
    x = f.with_suffix(".xml")
    before = x.stat().st_ino
    cap.take()
    assert statexml.read_list(f) and (sys.platform == "win32" or x.stat().st_ino != before)
    assert not list(f.parent.glob("reads.xml.*tmp*"))


def test_backup_keeps_the_acls(monkeypatch):
    # the nightly is written by spoolwarden/backup.py (nightly-tar), which keeps ACLs and extended attributes as GNU
    # tar's --acls --xattrs keep them (SCHILY.acl.access, SCHILY.xattr.*)
    from spoolwarden import backup
    text = (ROOT / "install/backup.sh").read_text(encoding="utf-8")
    assert "spoolwarden.backup nightly-tar" in text
    entries = ((0x01, 6, 0xFFFFFFFF), (0x02, 4, 4242), (0x04, 4, 0xFFFFFFFF), (0x10, 4, 0xFFFFFFFF),
               (0x20, 0, 0xFFFFFFFF))
    blob = (2).to_bytes(4, "little") + b"".join(t.to_bytes(2, "little") + bytes([p, 0]) + i.to_bytes(4, "little")
                                                for t, p, i in entries)
    monkeypatch.setattr(os, "listxattr", lambda fd: ["system.posix_acl_access", "user.grant"], raising=False)
    monkeypatch.setattr(os, "getxattr", lambda fd, n: blob if n.startswith("system.") else b"v", raising=False)
    got = backup._pax_attrs(0, False)
    acl = got["SCHILY.acl.access"]
    assert acl.startswith("user::rw-,user:") and acl.endswith(":r--,group::r--,mask::r--,other::---"), acl
    assert got["SCHILY.xattr.user.grant"] == "v"


@LINUX
def test_standalone_selected_inventory_with_distinct_service_uids(monkeypatch):
    import pwd
    import shutil
    import subprocess
    import tempfile
    import traceback
    from spoolwarden import inventory_backends, inventory_identity
    from spoolwarden.inventory_port import inventory_provider
    from spoolwarden.web import mcp_tools

    other = pwd.getpwnam("nobody")
    cfg = {"spoolman_url": inventory_backends.NATIVE_URL, "inventory_backend": "native"}
    class TestTransport(InventoryClient):
        def get(self, path):
            row = {"id": 1, "filament": {"id": 2, "name": "Blue", "vendor": {"name": "Mill"}}}
            return [row] if path == "spool" else row

        def post(self, path, body):
            assert path == "spool"
            return {"id": 3, **body}

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        root.chmod(0o711)
        state = root / "state"
        state.mkdir(mode=0o755)
        monkeypatch.setenv("FK_STATE", str(state))
        epoch = inventory_identity._epoch_path("native", cfg["spoolman_url"], False)
        epoch.parent.mkdir(mode=0o700)
        epoch.write_text("a" * 64)
        epoch.chmod(0o600)
        if os.geteuid() != 0:
            sudo = shutil.which("sudo")
            if not sudo or subprocess.run([sudo, "-n", "true"], capture_output=True).returncode:
                pytest.skip("Two Unix service identities require root or passwordless sudo")
            subprocess.run([sudo, "-n", "chown", str(other.pw_uid), str(epoch)], check=True)

        def check():
            with pytest.raises(PermissionError):
                epoch.read_bytes()
            from spoolwarden.web.app import _inventory_client
            client = _inventory_client(cfg, lambda: pytest.fail("ordinary read contacted the Hub"), TestTransport)
            port = inventory_provider(client)
            assert port.get_spool(1)["id"] == 1 and port.list_spools()[0]["id"] == 1
            assert port.create_spool({"filament_id": 2})["id"] == 3
            assert mcp_tools.Tools(client).find_spools("Mill")["matches"] == 1

        if os.geteuid() == 0:
            child = os.fork()
            if child == 0:
                try:
                    os.setgroups([])
                    os.setgid(other.pw_gid)
                    os.setuid(other.pw_uid)
                    check()
                except BaseException:
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            assert os.waitpid(child, 0)[1] == 0
        else:
            check()


def test_paired_web_inventory_origin_does_not_disclose_endpoint_or_grant_viewers(kit):
    from spoolwarden.inventory_backends import configured_client
    from spoolwarden.inventory_identity import authority_id, selection_key, web_draft_authority

    cfg = config.load()
    app = api.create_app(configured_client(cfg), enabled_modules=frozenset())
    route = "/api/hub?view=inventory-origin"
    with TestClient(app) as hub:
        assert hub.get(route).status_code == 401
        assert hub.get(route, headers=_bearer("viewer", role=pairing.VIEWER_ROLE)).status_code == 403
        reply = hub.get(route, headers=_bearer("web (MCP)", role="web"))
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"selection": selection_key(cfg["inventory_backend"], cfg["spoolman_url"], False),
                                "authority": web_draft_authority(cfg["inventory_backend"], cfg["spoolman_url"], False)}
        assert authority_id(cfg) not in reply.text
