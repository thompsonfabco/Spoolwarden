"""The store guards of the native inventory, the migration runner, restore and the backup SQLite
write, and the native service's 503 answers with the reason
(NFC, readiness, metadata, both dispatch paths, --init-empty).

Each guarded writer: allowed in HOME and LEGACY_SPLIT (the guard is called with its code and lets the call go on),
refused in RECOVERY_REQUIRED before its first side effect; a seal beside a store refuses it in HOME; a seal that
appears between two opens of a writer that opens more than once is seen at the next open."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from spoolwarden import datastore_mode as dm, hostlayout
from spoolwarden import inventory_database as idb
from spoolwarden import inventory_identity as ident
from spoolwarden import inventory_meta as imeta
from spoolwarden import inventory_migration as mig
from spoolwarden import backup_io as bio
from spoolwarden import native_inventory_service as nis
from spoolwarden import moonraker_takeover as takeover
from spoolwarden.backup import archive, restore_flow
from spoolwarden.inventory import observations
from fakes.hub_settings import native_at
from test_backup import kit  # noqa: F401  (the backup tests' Hub in tmp, with a native store)
from test_inventory_migration import spoolman_zip  # noqa: F401  (a whole-Hub backup with a real Spoolman database)

pytestmark = [pytest.mark.datastore_record,   # these tests write their own record
              pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")]
ALLOWING = (dm.HOME, dm.LEGACY_SPLIT)       # the modes in which today's file and SQLite stores stay the authority
PRINTER = "192.168.50.18"                   # a registered printer's address in the listener cases
READER = "192.168.50.19"                    # an NFC reader's address in the listener cases
PRINTER_URL = f"http://print-hub.home.arpa:{takeover.PORT}"  # LAN inventory listener.
LOCAL_URL = mig.SOURCE_URL         # Local inventory listener.
UID = "04:A1:B2:C3"                         # a tag the NFC case looks up


class _Stop(Exception):
    """Raised by a patched step after the guards: the writer got past them."""


@pytest.fixture
def rec(tmp_path, monkeypatch):
    """Point the reader at a record in tmp_path; returns a writer: rec(mode, **fields)."""
    d = tmp_path / "authority"
    d.mkdir()
    path = d / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()

    def write(mode: str, **fields) -> Path:
        path.write_bytes(dm.render(dm.Record(mode=mode, **fields)))
        dm.forget_cache()
        return path
    yield write
    dm.forget_cache()


@pytest.fixture
def guards(monkeypatch):
    """Every guard_store call as (code, path, outcome): the mode allowed, or the refusal's reason."""
    seen: list[tuple[str, str | None, str]] = []
    real = dm.guard_store

    def spy(code, path=None, **kw):
        try:
            state = real(code, path, **kw)
        except dm.DatastoreRefused as e:
            seen.append((code, None if path is None else str(path), "refused:" + e.reason))
            raise
        seen.append((code, None if path is None else str(path), state.mode))
        return state
    monkeypatch.setattr(dm, "guard_store", spy)
    return seen


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A Hub in tmp: settings, state, backups and the native folder; no systemd; the service user is the test user."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "backups"))
    (tmp_path / "backups").mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    target = tmp_path / "var" / "native" / "inventory.db"
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(target))
    target.parent.parent.mkdir(parents=True)
    monkeypatch.setattr(mig, "_service_ids", lambda: (os.getuid(), os.getgid()))
    monkeypatch.setattr(mig, "release_freeze", lambda: None)
    monkeypatch.setattr(mig, "ROOT_UID", os.getuid())
    return SimpleNamespace(tmp=tmp_path, target=target, mp=monkeypatch)


def _stop(mp, obj, name):
    """Make `obj.name` raise _Stop when called."""
    def stop(*_a, **_k):
        raise _Stop(name)
    mp.setattr(obj, name, stop)


def _store(path: Path) -> Path:
    with closing(sqlite3.connect(path)) as db:
        idb.import_inventory(db, vendors=[{"id": 1, "name": "Beta"}],
                             filaments=[{"id": 1, "vendor_id": 1, "name": "PLA", "diameter": 1.75, "density": 1.24}],
                             spools=[{"id": 1, "filament_id": 1, "initial_weight": 1000, "remaining_weight": 300}])
    return path


# ---------------------------------------------------------------- the writers
# Each case: (prepare(e) -> context, call(e, ctx), codes the call guards, untouched(e, ctx) -> True when nothing was
# done). `prepare` runs in HOME before the record under test is written; `call` may end in _Stop once past the guards.

def _c_create_empty():
    return (lambda e: e.tmp / "inv.db", lambda e, p: idb.create_empty(p), ["I01"], lambda e, p: not p.exists())


def _c_meta_create():
    return (lambda e: e.tmp / "meta.db", lambda e, p: imeta.create(p), ["I02"], lambda e, p: not p.exists())


def _c_open_meta():
    def prep(e):
        p = e.tmp / "meta.db"
        imeta.create(p)
        return p
    return (prep, lambda e, p: imeta.open_meta(p, write=True).close(), ["I02"], lambda e, p: True)


def _c_observations():
    def call(e, _):
        observations._db().close()
    return (lambda e: None, call, ["I03"],
            lambda e, _: not (Path(os.environ["SPOOLWARDEN_STATE"]) / "inventory-observations.sqlite3").exists())


def _c_dataset_id():
    def call(e, _):
        ident.dataset_id("native", "http://127.0.0.1:7913", False)
    return (lambda e: None, call, ["I05"],
            lambda e, _: not (Path(os.environ["SPOOLWARDEN_STATE"]) / "inventory-epochs").exists())


def _c_rotate():
    def prep(e):
        e.mp.setattr(ident, "validate_selection", lambda cfg: None)
        _stop(e.mp, ident.pairing, "make_state_dir")
    cfg = native_at("http://127.0.0.1:7913")
    cfg.pop("inventory_url")  # Settings saved with only the older address key.
    return (prep, lambda e, _: ident.rotate(cfg),
            ["I05"], lambda e, _: True)


def _c_new_epoch():
    def prep(e):
        _stop(e.mp, ident.pairing, "_write_atomic")
        return e.tmp / "epoch"
    return (prep, lambda e, p: ident._new_epoch(p), ["I05"], lambda e, p: not p.exists())


def _c_init_empty():
    return (lambda e: (e.tmp / "inv.db", e.tmp / "inventory-meta.db"), lambda e, ps: nis.init_empty(*ps),
            ["I01", "I02"], lambda e, ps: not any(p.exists() for p in ps))


def _c_flatten():
    def prep(e):
        src = e.tmp / "src.db"
        with closing(sqlite3.connect(src)) as db:
            db.execute("CREATE TABLE t (x)")
            db.commit()
        (e.tmp / "scr").mkdir()
        return src
    def call(e, src):
        with closing(sqlite3.connect(src)) as db:
            mig._flatten(db, e.tmp / "scr", e.tmp / "flat-out.db")
    return (prep, call, [dm.GUARD_GENERIC],
            lambda e, _: not (e.tmp / "flat-out.db").exists() and not (e.tmp / "scr" / "flat.db").exists())


def _c_capture_file():
    def prep(e):
        (e.tmp / "scr").mkdir()
        e.mp.setattr(mig, "_scratch_root", lambda: e.tmp / "scr")
        _stop(e.mp, mig, "read_database_file")
        f = e.tmp / "old.db"
        f.write_bytes(b"x")
        return f
    return (prep, lambda e, f: mig._capture_file(f), ["I12"], lambda e, _: not any((e.tmp / "scr").iterdir()))


def _c_prepare_native_folder():
    def prep(e):
        _stop(e.mp, mig.apply, "execute")
    return (prep, lambda e, _: mig.prepare_native_folder(), ["I01", "I02"], lambda e, _: True)


def _c_build():
    def prep(e):
        _stop(e.mp, mig, "import_inventory")
        folder = e.tmp / "stage"
        folder.mkdir()
        return folder
    snap = SimpleNamespace(vendors=[], filaments=[], spools=[])
    return (prep, lambda e, f: mig.build(snap, f), ["I14"], lambda e, f: not any(f.iterdir()))


def _c_stage():
    def prep(e):
        _stop(e.mp, mig, "build")
    return (prep, lambda e, _: mig.stage(SimpleNamespace()), ["I01", "I02", "I14"],
            lambda e, _: not list(e.target.parent.parent.glob(mig.STAGE_PREFIX + "*")) and not e.target.parent.exists())


def _c_cleanup_at_start():
    def prep(e):
        folder = e.target.parent.parent / (mig.STAGE_PREFIX + "abc")
        folder.mkdir()
        return folder
    return (prep, lambda e, f: mig.cleanup_at_start({"inventory_backend": "native"}), ["I01", "I02", "I14", "I15"],
            lambda e, f: f.exists())


def _c_cutover():
    def prep(e):
        folder = e.target.parent.parent / (mig.STAGE_PREFIX + "abc")
        folder.mkdir()
        return SimpleNamespace(folder=folder, report=SimpleNamespace(kind="file"))
    def call(e, staged):
        def step(_text):
            raise _Stop("step")
        mig.cutover(staged, {}, {}, units=[], policy=None, step=step)
    return (prep, call, ["I01", "I02", "I14", "I15", "I16"], lambda e, s: s.folder.exists())


def _c_write_missing_report():
    def prep(e):
        from spoolwarden import inventory_backends
        e.mp.setattr(inventory_backends, "names_spoolman", lambda raw: False)
        folder = e.target.parent.parent / (mig.STAGE_PREFIX + "abc")
        folder.mkdir()
        (folder / mig.PENDING_REPORT).write_bytes(b"<report/>")
        _stop(e.mp, mig, "_open_root_file")
        return folder
    return (prep, lambda e, f: mig.write_missing_report(), ["I14", "I15", "I16"], lambda e, f: f.exists())


def _c_write_report():
    def prep(e):
        written = []
        e.mp.setattr(mig.bio, "write_file", lambda *a, **k: written.append(a))
        return written
    return (prep, lambda e, w: mig._write_report(SimpleNamespace(to_xml=lambda: b"<r/>")), ["I16"],
            lambda e, w: not w)


def _c_queue_follow():
    def prep(e):
        written = []
        e.mp.setattr(mig.bio, "write_file", lambda *a, **k: written.append(a))
        return written
    return (prep, lambda e, w: mig.queue_follow("lab-stub", "add"), ["I18", "I19"], lambda e, w: not w)


def _c_take_follow_queue():
    def prep(e):
        mig.follow_queue_path().write_bytes(b"add lab-stub\n")
        return mig.follow_queue_path()
    return (prep, lambda e, q: mig.take_follow_queue(), ["I18", "I19"],
            lambda e, q: q.exists() and not mig.follow_work_path().exists())


def _c_drop_follow_batch():
    def prep(e):
        mig.follow_work_path().write_bytes(b"add lab-stub\n")
        return mig.follow_work_path()
    return (prep, lambda e, w: mig.drop_follow_batch(), ["I19"], lambda e, w: w.exists())


def _c_run_cli_import():
    def prep(e):
        e.mp.setattr(mig, "import_refusals", lambda cfg: None)
        e.mp.setattr(mig.config, "load", lambda: {})
        _stop(e.mp, mig, "check_file")
        f = e.tmp / "old.db"
        f.write_bytes(b"x")
        return f
    def call(e, f):
        lines = []
        code = mig.run_cli_import(path=str(f), yes=True, out=lines.append)
        if code == 1 and lines and "reason" in lines[0]:
            raise dm.DatastoreRefused(lines[0].split("(reason ")[1].split(")")[0])   # the refusal, as printed
        return code
    return (prep, call, ["I12"], lambda e, f: not mig.inventory_file_path().with_name(mig.PENDING_FILE + ".part").exists())


def _c_run_import():
    def prep(e):
        _stop(e.mp, mig.config, "load")
    return (prep, lambda e, _: mig._run_import({"job": "inventory_import_url"}), ["I01", "I02", "I12", "I16"],
            lambda e, _: True)


def _c_restore():
    def prep(e):
        _stop(e.mp, restore_flow, "_take_job_password")
        return []
    def call(e, lines):
        code = restore_flow.restore(e.tmp / "b.zip", out=lines.append)
        if code == 1 and lines and "reason" in lines[0]:
            raise dm.DatastoreRefused(lines[0].split("(reason ")[1].split(")")[0])
        return code
    return (prep, call, ["I01", "I02"], lambda e, lines: True)


def _c_restore_inventory_db():
    def prep(e):
        _stop(e.mp, restore_flow.bio, "put_spoolman_db")
        _stop(e.mp, restore_flow.bio, "plain_put_spoolman_db")
    return (prep, lambda e, _: restore_flow._put_spoolman_db(None, e.target, SimpleNamespace(mode=0o600), native=True),
            ["I01"], lambda e, _: True)


def _c_put_meta():
    def prep(e):
        _stop(e.mp, restore_flow.bio, "put_spoolman_db")
        _stop(e.mp, restore_flow.bio, "plain_put_spoolman_db")
    return (prep, lambda e, _: restore_flow._put_meta(None, e.target.with_name("inventory-meta.db"), None),
            ["I02"], lambda e, _: True)


def _c_copy_inventory():
    def prep(e):
        e.mp.setattr(archive.config, "load", lambda: {"inventory_backend": "native"})
        _stop(e.mp, archive, "_spoolman_pin")
        _stop(e.mp, archive.bio, "lstat")
    return (prep, lambda e, _: archive._spoolman_copy(None, e.tmp), ["I01"], lambda e, _: True)


def _c_sqlite_scratch():
    return (lambda e: e.tmp / "copy.db", lambda e, p: bio.sqlite_scratch(p).close(), [dm.GUARD_GENERIC],
            lambda e, p: not p.exists())


def _c_inventory_file_upload():
    def prep(e):
        from spoolwarden.helper import ops_system
        _stop(e.mp, mig, "sweep_import_scratch")
        return ops_system
    return (prep, lambda e, ops: ops._inventory_file_upload({}), ["I12"], lambda e, ops: True)


CASES = {  # writer -> its guard case
    "inventory_database.create_empty": _c_create_empty,
    "inventory_meta.create": _c_meta_create,
    "inventory_meta.open_meta": _c_open_meta,
    "inventory.observations._db": _c_observations,
    "inventory_identity.dataset_id": _c_dataset_id,
    "inventory_identity.rotate": _c_rotate,
    "inventory_identity._new_epoch": _c_new_epoch,
    "native_inventory_service.init_empty": _c_init_empty,        # --init-empty
    "inventory_migration._flatten": _c_flatten,
    "inventory_migration._capture_file": _c_capture_file,
    "inventory_migration.prepare_native_folder": _c_prepare_native_folder,
    "inventory_migration.build": _c_build,
    "inventory_migration.stage": _c_stage,
    "inventory_migration.cleanup_at_start": _c_cleanup_at_start,
    "inventory_migration.cutover": _c_cutover,
    "inventory_migration.write_missing_report": _c_write_missing_report,
    "inventory_migration._write_report": _c_write_report,
    "inventory_migration.queue_follow": _c_queue_follow,
    "inventory_migration.take_follow_queue": _c_take_follow_queue,
    "inventory_migration.drop_follow_batch": _c_drop_follow_batch,
    "inventory_migration.run_cli_import": _c_run_cli_import,
    "inventory_migration._run_import": _c_run_import,
    "backup.restore_flow.restore": _c_restore,
    "backup.restore_flow._put_spoolman_db": _c_restore_inventory_db,
    "backup.restore_flow._put_meta": _c_put_meta,
    "backup.archive._spoolman_copy": _c_copy_inventory,
    "backup_io.sqlite_scratch": _c_sqlite_scratch,
    "helper.ops_system._inventory_file_upload": _c_inventory_file_upload,
}


@pytest.mark.parametrize("mode", ALLOWING)
@pytest.mark.parametrize("name", sorted(CASES))
def test_each_writer_is_allowed_in_home_and_legacy_split(name, mode, rec, guards, env):
    prepare, call, codes, _untouched = CASES[name]()
    rec(dm.HOME)
    ctx = prepare(env)
    rec(mode)
    guards.clear()
    try:
        call(env, ctx)
    except _Stop:
        pass
    got = [code for code, _path, outcome in guards if outcome == mode]
    assert [c for c in codes if c not in got] == [], guards
    assert not [g for g in guards if g[2].startswith("refused")], guards


@pytest.mark.parametrize("name", sorted(CASES))
def test_each_writer_is_refused_in_recovery_required_before_it_acts(name, rec, guards, env):
    prepare, call, codes, untouched = CASES[name]()
    rec(dm.HOME)
    ctx = prepare(env)
    rec(dm.RECOVERY_REQUIRED, reason="sealed_source")
    guards.clear()
    with pytest.raises(dm.DatastoreRefused) as e:
        call(env, ctx)
    assert e.value.reason == "sealed_source"
    assert guards and guards[0][0] == codes[0] and guards[-1][2] == "refused:sealed_source", guards
    assert untouched(env, ctx)


def test_a_seal_beside_the_store_refuses_it_in_home(rec, tmp_path):
    rec(dm.HOME)
    store = tmp_path / "inventory.db"
    dm.seal_path(store).write_text("c1")
    with pytest.raises(dm.DatastoreRefused) as e:
        idb.create_empty(store)
    assert e.value.reason == "sealed_source" and e.value.mode == dm.HOME and not store.exists()
    meta = tmp_path / "inventory-meta.db"
    imeta.create(meta)
    dm.seal_path(meta).write_text("c1")
    with pytest.raises(dm.DatastoreRefused):
        imeta.open_meta(meta)


def test_the_follow_job_sees_a_seal_that_appears_between_two_takes(rec, env):
    """The follow job takes the queue again while it fills (_run_follow_queue): each take checks again."""
    rec(dm.HOME)
    queue = mig.follow_queue_path()
    queue.write_bytes(b"add lab-stub\n")
    queue.chmod(0o600)          # the job reads only a root-only file
    assert mig.take_follow_queue() == [("lab-stub", True)]
    mig.drop_follow_batch()
    queue.write_bytes(b"add lab-stub-2\n")
    queue.chmod(0o600)
    dm.seal_path(mig.follow_queue_path()).write_text("c1")
    with pytest.raises(dm.DatastoreRefused) as e:
        mig.take_follow_queue()
    assert e.value.reason == "sealed_source" and mig.follow_queue_path().exists()


# ---------------------------------------------------------------- the native service's answers

def _refusal_body(reply, reason="sealed_source"):
    body = reply.json()
    assert reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
    assert set(body) == {"code", "reason", "mode", "action", "message"}       # refusal_fields only: no detail, no path
    assert body["code"] == dm.REFUSAL_CODE and body["reason"] == reason and body["message"] == dm.REASONS[reason]
    assert body["action"] and "inventory" not in body["message"] and ".db" not in reply.text   # the detail stays in the log
    assert len(reply.content) < 4000       # the Hub keeps 503 bodies up to 4000 characters
    return body


@pytest.mark.parametrize("mode", ALLOWING)
def test_the_native_service_serves_reads_writes_and_metadata_in_the_file_modes(mode, rec, tmp_path, inventory_api):
    rec(mode)
    path = _store(tmp_path / "inventory.db")
    imeta.create(tmp_path / "inventory-meta.db")
    with TestClient(nis.create_app(path), base_url="http://localhost") as client:
        assert client.get(inventory_api + "spool").status_code == 200
        assert client.post(inventory_api + "vendor", json={"name": "Workshop"}).status_code == 200
        assert client.get(inventory_api + "setting/currency").status_code == 200


def test_the_native_service_answers_503_with_the_reason_and_opens_nothing(rec, tmp_path, monkeypatch, inventory_api):
    rec(dm.HOME)
    path = _store(tmp_path / "inventory.db")
    imeta.create(tmp_path / "inventory-meta.db")
    opened = []
    real = sqlite3.connect
    monkeypatch.setattr(nis.sqlite3, "connect", lambda *a, **k: opened.append(a[0]) or real(*a, **k))
    rec(dm.RECOVERY_REQUIRED, reason="sealed_source")
    with TestClient(nis.create_app(path), base_url="http://localhost") as client:
        _refusal_body(client.get(inventory_api + "spool"))                                   # dispatch, read
        _refusal_body(client.post(inventory_api + "vendor", json={"name": "Workshop"}))      # dispatch, write
        _refusal_body(client.get(inventory_api + "setting/currency"))                        # metadata
    assert opened == []
    assert not list(tmp_path.glob("*.admission-lock")) and not list(tmp_path.glob(".*admission-lock"))


def test_the_native_service_sees_a_seal_that_appears_between_two_requests(rec, tmp_path, inventory_api):
    rec(dm.HOME)
    path = _store(tmp_path / "inventory.db")
    with TestClient(nis.create_app(path), base_url="http://localhost") as client:
        assert client.get(inventory_api + "spool").status_code == 200
        dm.seal_path(path).write_text("c1")
        assert _refusal_body(client.get(inventory_api + "spool"))["mode"] == dm.HOME


def _listener(tmp_path):
    path = _store(tmp_path / "inventory.db")
    imeta.create(tmp_path / "inventory-meta.db")
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"bind": "0.0.0.0", "clients": [PRINTER, READER], "nfc_readers": [READER], "armed": True}),
                      encoding="utf-8")
    return nis.create_app(path, legacy_policy=policy)


@pytest.mark.parametrize("mode", ALLOWING)
def test_the_listener_paths_answer_in_the_file_modes(mode, rec, tmp_path, inventory_api):
    rec(mode)
    app = _listener(tmp_path)
    with TestClient(app, base_url=PRINTER_URL, client=(PRINTER, 4000)) as printer:
        assert printer.get(inventory_api + "spool/1").status_code == 200                     # client dispatch
    with TestClient(app, base_url=LOCAL_URL, client=("127.0.0.1", 4000)) as local:
        assert local.get(takeover.READY).status_code == 200                           # readiness
    with TestClient(app, base_url=PRINTER_URL, client=(READER, 4000)) as reader:
        assert reader.get(inventory_api + f"nfc/{UID}").status_code != 503                    # NFC lookup


def test_the_listener_proves_its_answer_with_the_secret_of_its_start(rec, tmp_path, inventory_api, monkeypatch):
    """The root check asks with a challenge; only a unit that reads the secret of its start answers with the proof."""
    rec(dm.HOME)
    secret = tmp_path / "ready-key"
    monkeypatch.setattr(takeover, "READY_KEY", secret)
    app = _listener(tmp_path)
    nonce = "1f" * 16
    with TestClient(app, base_url=LOCAL_URL, client=("127.0.0.1", 4000)) as local:
        assert local.get(takeover.READY + "?nonce=" + nonce).json() == {"name": takeover.NAME}      # no secret: no proof
        secret.write_text("ab" * 32, encoding="ascii")
        got = local.get(takeover.READY + "?nonce=" + nonce).json()
        assert got == {"name": takeover.NAME, "proof": takeover.ready_proof("ab" * 32, nonce)}
        assert local.get(takeover.READY).json() == {"name": takeover.NAME}                         # no challenge: no proof
        assert local.get(takeover.READY + "?nonce=not-hex").json() == {"name": takeover.NAME}
        assert local.get(takeover.READY + "?nonce=" + "a" * 65).json() == {"name": takeover.NAME}


def test_the_listener_paths_answer_503_with_the_reason(rec, tmp_path, inventory_api):
    rec(dm.HOME)
    app = _listener(tmp_path)
    rec(dm.RECOVERY_REQUIRED, reason="sealed_source")
    with TestClient(app, base_url=PRINTER_URL, client=(PRINTER, 4000)) as printer:
        _refusal_body(printer.get(inventory_api + "spool/1"))
        _refusal_body(printer.get(inventory_api + "setting/currency"))
    with TestClient(app, base_url=LOCAL_URL, client=("127.0.0.1", 4000)) as local:
        _refusal_body(local.get(takeover.READY))
    with TestClient(app, base_url=PRINTER_URL, client=(READER, 4000)) as reader:
        _refusal_body(reader.get(inventory_api + f"nfc/{UID}"))


def test_the_hub_reads_the_native_refusal_back_with_its_reason(rec, tmp_path, inventory_api):
    """W06 end to end on the native side: the body the service sends is what refusal_from reads back."""
    rec(dm.HOME)
    path = _store(tmp_path / "inventory.db")
    rec(dm.MIGRATING, earlier_mode=dm.HOME, generation=2)
    with TestClient(nis.create_app(path), base_url="http://localhost") as client:
        reply = client.get(inventory_api + "spool")
    err = SimpleNamespace(status=reply.status_code, body=reply.json(), __cause__=None)
    back = dm.refusal_from(err)
    assert back is not None and back.reason == "migrating" and back.action == dm.ACTIONS["migrating"]


def test_init_empty_refuses_with_the_reason_and_writes_nothing(rec, tmp_path, monkeypatch, capsys):
    rec(dm.RECOVERY_REQUIRED, reason="sealed_source")
    db = tmp_path / "inventory.db"
    monkeypatch.setattr(sys, "argv", ["native_inventory_service", "--init-empty", "--db", str(db)])
    with pytest.raises(SystemExit) as stop:
        nis.main()
    err = capsys.readouterr().err
    with pytest.raises(dm.DatastoreRefused) as want:     # the action the record gives, as the guard reports it
        dm.guard_store("I01", db)
    assert stop.value.code == 1 and "(reason sealed_source)" in err and want.value.action in err
    assert not db.exists() and not db.with_name("inventory-meta.db").exists()


def test_the_import_job_prints_the_reason_and_fails(rec, env, capsys):
    rec(dm.HOME)
    env.mp.setattr(mig, "read_request", lambda: {"job": "inventory_import_url"})
    rec(dm.RECOVERY_REQUIRED, reason="cutover_row")
    assert mig.run_pending() == 1
    out = capsys.readouterr().out
    assert "error: " in out and "(reason cutover_row)" in out and dm.RECORD_ACTIONS.get("cutover_row", "") in out


def test_restore_refuses_with_the_reason_before_anything_is_kept_or_swapped(rec, env):
    rec(dm.MIGRATING, earlier_mode=dm.HOME, generation=2)
    kept = []
    env.mp.setattr(restore_flow, "_take_job_password", lambda z: kept.append(z))
    lines = []
    assert restore_flow.restore(env.tmp / "b.zip", out=lines.append) == 1
    assert kept == [] and "(reason migrating)" in lines[0] and lines[0].endswith("Nothing was changed.")


def test_a_legacy_restore_target_is_not_the_native_store(rec, guards, env):
    """The restore guard covers only the native store, not a legacy inventory file."""
    rec(dm.HOME)
    env.mp.setattr(restore_flow.bio, "put_spoolman_db", lambda *a, **k: None)
    env.mp.setattr(restore_flow.bio, "plain_put_spoolman_db", lambda *a, **k: None)
    env.mp.setattr(restore_flow.bio, "make_dirs", lambda *a, **k: None)
    guards.clear()
    restore_flow._put_spoolman_db(None, env.tmp / "spoolman.db", SimpleNamespace(mode=0o600), native=False)
    assert guards == []


def test_a_seal_that_appears_before_the_swap_rolls_the_restore_back(rec, kit, monkeypatch, capsys):
    """At the swap: the entry check passed, then the store was sealed; the restore puts back what was here."""
    from test_backup import Runner, _spools
    from spoolwarden import backup
    rec(dm.HOME)
    archive = backup.create()
    with closing(sqlite3.connect(kit / "native" / "inventory.db")) as db:
        db.execute("UPDATE filament SET payload=json_set(payload, '$.name', 'Current material')")
        db.commit()
    real = restore_flow._put_spoolman_db

    def sealed_first(zf, db_target, it, *, native=False):
        dm.seal_path(db_target).write_text("c1")
        return real(zf, db_target, it, native=native)
    monkeypatch.setattr(restore_flow, real.__name__, sealed_first)
    assert backup.restore(archive, yes=True, run=Runner()) == 1
    said = capsys.readouterr()
    assert "(reason sealed_source)" in said.out + said.err
    assert _spools(kit) == [(1, "Current material")]


@pytest.mark.parametrize("operation", ["cleanup", "finish"])
@pytest.mark.parametrize("sealed", ["folder", "pending"])
def test_import_cleanup_respects_both_independent_seals(rec, env, operation, sealed):
    rec(dm.HOME)
    prepare, finish, *_ = _c_write_missing_report()
    folder = prepare(env)
    pending = folder / mig.PENDING_REPORT
    seal = dm.seal_path(folder if sealed == "folder" else pending)
    seal.write_text("cutover")
    with pytest.raises(dm.DatastoreRefused) as exc:
        if operation == "cleanup":
            mig.cleanup_at_start({"inventory_backend": "native"})
        else:
            finish(env, folder)
    assert exc.value.reason == "sealed_source"
    assert pending.read_bytes() == b"<report/>" and seal.read_text() == "cutover"
    assert not mig.report_path().exists()


def test_staging_scans_skip_orphan_seals_and_regular_files(rec, env, guards):
    from spoolwarden import inventory_backends

    rec(dm.HOME)
    env.mp.setattr(inventory_backends, "names_spoolman", lambda raw: False)
    root = env.target.parent.parent
    seal = dm.seal_path(root / (mig.STAGE_PREFIX + "gone"))
    other = root / (mig.STAGE_PREFIX + "file")
    seal.write_text("cutover")
    other.write_text("untouched")
    assert not mig.write_missing_report()
    assert mig.cleanup_at_start({"inventory_backend": "native"}) == []
    assert not any(code in ("I14", "I15") for code, _, _ in guards)
    assert seal.read_text() == "cutover" and other.read_text() == "untouched"


def test_import_rechecks_report_seal_after_staging_before_install(rec, env):
    from contextlib import nullcontext

    rec(dm.HOME)
    env.mp.setattr(mig.config, "load", lambda: {"inventory_backend": "native"})
    env.mp.setattr(mig, "leases", lambda cfg: nullcontext())
    env.mp.setattr(mig, "check_trust", lambda *a: None)
    env.mp.setattr(mig, "capture", lambda *a: object())
    _stop(env.mp, mig, "import_into_empty")

    def seal_report(snapshot):
        dm.seal_path(mig.report_path()).write_text("cutover")
        return object()

    env.mp.setattr(mig, "stage", seal_report)
    with pytest.raises(dm.DatastoreRefused) as exc:
        mig._run_import({"job": "inventory_import_url", "url": "http://localhost"})
    assert exc.value.reason == "sealed_source" and not env.target.exists()


@pytest.fixture
def import_zip(rec, request):
    rec(dm.HOME)  # the fixture creates a backup before we simulate a cutover
    return request.getfixturevalue("spoolman_zip")


@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_import_check_reports_refusal_and_cleans_scratch(rec, import_zip, mode, guards):
    if mode == dm.MIGRATING:
        rec(mode, earlier_mode=dm.HOME, generation=2)
    else:
        rec(mode, reason="cutover_row")
    lines = []
    with pytest.raises(dm.DatastoreRefused) as refusal:
        dm.guard_store("I14", mig._scratch_root())
    guards.clear()
    assert mig.check_archive(import_zip, out=lines.append) == 1
    assert any(code == "I14" and outcome == "refused:" + refusal.value.reason for code, _, outcome in guards)
    assert mig.refusal_text(refusal.value) in lines[0]
    assert not list(mig._scratch_root().glob(".import-check-*"))


@pytest.mark.parametrize("point", ["conversion", "report"])
def test_import_restore_refuses_before_backup_or_stop(import_zip, rec, monkeypatch, point):
    from test_backup import Runner
    from spoolwarden import backup

    _stop(monkeypatch, restore_flow, "create")
    _stop(monkeypatch, restore_flow, "_stop_kit")
    if point == "conversion":
        build = mig.build

        def cutover(*args, **kwargs):
            rec(dm.MIGRATING, earlier_mode=dm.HOME, generation=2)
            return build(*args, **kwargs)

        monkeypatch.setattr(mig, "build", cutover)
        reason = "migrating"
    else:
        dm.seal_path(mig.report_path()).write_text("cutover")
        reason = "sealed_source"
    lines = []
    assert backup.restore(import_zip, yes=True, import_ok=True, run=Runner(), out=lines.append) == 1
    assert any(f"(reason {reason})" in line and dm.ACTIONS[reason] in line and "Nothing was changed." in line
               for line in lines)


@pytest.mark.parametrize("point", ["report", "event"])
def test_import_restore_late_refusal_warns_and_checks_readiness(import_zip, monkeypatch, point):
    from test_backup import Runner
    from spoolwarden import backup

    runner = Runner()
    lines, finished = [], []
    seal = dm.seal_path(mig.report_path())

    def run(cmd):
        if point == "report" and cmd[:3] == [backup.WRAPPER, "modules", "apply"]:
            seal.write_text("cutover")
        return runner(cmd)

    def emit(name, *args):
        finished.append(name)
        if point == "event":
            raise dm.DatastoreRefused("sealed_source", "private path")

    hooks = SimpleNamespace(pre_restore=lambda info: None, post_restore=lambda info: finished.append("post_restore"))
    monkeypatch.setattr(restore_flow, "get_providers", lambda: SimpleNamespace(backup_guard=hooks))
    monkeypatch.setattr(restore_flow, "_emit_event", emit)
    assert backup.restore(import_zip, yes=True, import_ok=True, run=run, out=lines.append) == 0
    assert finished == ["post_restore", "hub.restored"]
    assert runner.cmds[-2:] == [restore_flow.HUB_READY, [backup.WRAPPER, "status"]]
    warning = "import report" if point == "report" else "hub.restored"
    assert any(warning in line and "(reason sealed_source)" in line and dm.ACTIONS["sealed_source"] in line
               for line in lines)
    assert all("private path" not in line for line in lines)
    if point == "report":
        assert seal.read_text() == "cutover" and not mig.report_path().exists()


@pytest.mark.parametrize("copy", [archive._spoolman_copy, archive._meta_copy])
def test_backup_closes_the_pinned_source_when_scratch_refuses(rec, kit, monkeypatch, copy):
    rec(dm.HOME)
    with closing(sqlite3.connect(":memory:")) as source:
        monkeypatch.setattr(archive, "_sqlite_pinned", lambda *a: source)

        def refused(path):
            raise dm.DatastoreRefused("migrating")

        monkeypatch.setattr(bio, "sqlite_scratch", refused)
        with pytest.raises(dm.DatastoreRefused):
            copy(None, kit)
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            source.execute("SELECT 1")


def test_legacy_restore_rechecks_meta_seal_before_setting_current_meta_aside(rec, kit, monkeypatch):
    from test_backup import Runner, _spools
    from spoolwarden import backup

    rec(dm.HOME)
    meta = kit / "native" / "inventory-meta.db"
    data = meta.read_bytes()
    meta.unlink()
    saved = backup.create()
    assert backup.verify(saved).meta_inventory is None
    meta.write_bytes(data)
    with closing(sqlite3.connect(kit / "native" / "inventory.db")) as db:
        db.execute("UPDATE filament SET payload=json_set(payload, '$.name', 'Current material')")
        db.commit()
    real = restore_flow._put_spoolman_db

    def seal_after_inventory(*args, **kwargs):
        old = real(*args, **kwargs)
        dm.seal_path(meta).write_text("cutover")
        return old

    monkeypatch.setattr(restore_flow, real.__name__, seal_after_inventory)
    lines = []
    assert backup.restore(saved, yes=True, run=Runner(), out=lines.append) == 1
    assert any("(reason sealed_source)" in line for line in lines)
    assert meta.read_bytes() == data and _spools(kit) == [(1, "Current material")]


@pytest.mark.parametrize("point", ["keep", "last_id", "extract", "carry"])
def test_restore_refusal_keeps_the_original_hub_and_restarts_only_after_stop(rec, kit, monkeypatch, point):
    from test_backup import Runner
    from spoolwarden import backup

    rec(dm.HOME)
    saved = backup.create()
    current = kit / "etc" / "key.pem"
    current.write_bytes(b"current key")
    stopped, refused, scratch = [], [], []
    runner = Runner()
    lines = []
    _stop(monkeypatch, restore_flow, "_carry_master_key")
    _stop(monkeypatch, restore_flow, "_revoke_sessions")

    def refuse(*args, **kwargs):
        refused.append(point)
        raise dm.DatastoreRefused("migrating", "private path")

    def extract(zf, items, target, folder=None):
        assert target.is_dir() and not any(target.iterdir())
        (target / "partial").write_bytes(b"unfinished")
        scratch.append(target)
        refuse()

    def stop(run):
        stopped.append(True)
        monkeypatch.setattr(restore_flow.events, "last_id", refuse if point == "last_id" else lambda: 7)
        if point == "carry":
            monkeypatch.setattr(restore_flow.events, "carry", refuse)
        if point == "extract":
            monkeypatch.setattr(restore_flow, "_extract", extract)
        return True

    monkeypatch.setattr(restore_flow, "_stop_kit", stop)
    if point == "keep":
        monkeypatch.setattr(restore_flow, "create", refuse)
    assert backup.restore(saved, yes=True, run=runner, out=lines.append) == 1
    assert refused == [point] and current.read_bytes() == b"current key"
    assert any("(reason migrating)" in line and dm.ACTIONS["migrating"] in line for line in lines)
    assert all("private path" not in line for line in lines)
    assert bool(stopped) == (point != "keep")
    assert runner.cmds == ([[backup.WRAPPER, "modules", "apply", "--no-pair"]] if stopped else [])
    assert all(not target.exists() for target in scratch)


@pytest.mark.parametrize("nightly", [False, True])
def test_epoch_warning_names_the_archive_but_is_not_in_it(rec, kit, monkeypatch, nightly):
    import tarfile
    import zipfile
    from spoolwarden.backup import __main__ as backup_cli, policy
    from spoolwarden.enterprise.store import datastore_epoch

    rec(dm.HOME)
    state = kit / "state"
    temporary = ("datastore-epoch.warning.012345abcdef.tmp", "datastore-epoch.warning.a3k4q_8b.tmp")
    for name in temporary:
        (state / name).write_text("interrupted")
        assert policy._excluded(hostlayout.STATE_DIR.lstrip("/"), name)

    def failed_raise(writer, scratch):
        datastore_epoch._warning(failed=True, backup=scratch / "spoolwarden.dump")

    monkeypatch.setattr(archive, "_enterprise_dump", failed_raise)
    if nightly:
        dest = kit / "2026-12-15.tar.gz.enc"
        tmp = kit / ".nightly-AbCd1234.tar.gz.tmp"
        tmp.touch(mode=0o600)  # The nightly script passes a file already reserved by mktemp.
        assert backup_cli.main(["nightly-tar", str(tmp), str(kit), str(dest)]) == 0
        assert not dest.exists()
        with tarfile.open(tmp) as tf:
            members = tf.getnames()
    else:
        dest = archive.create()
        with zipfile.ZipFile(dest) as zf:
            members = zf.namelist()

    assert (state / "datastore-epoch.warning").read_text() == f"epoch not recorded ({dest.name})"
    assert (state / "datastore-epoch.lock").is_file()
    assert any(name.endswith("/devices.json") for name in members)
    assert not any(Path(name).name in temporary for name in members)
    assert not any(name.endswith(("/datastore-epoch.warning", "/datastore-epoch.lock")) for name in members)
