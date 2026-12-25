"""AT02-10. Order the real service commit callback at the ZIP snapshot boundary."""
import hashlib
import json
import os
from threading import Event, current_thread

import pytest
from test_enterprise_c2r_restore_zip import kit, BREAK_GLASS, LKG
from test_enterprise_pg_backup_restore import _release
from spoolwarden import backup, backup_io
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import admin_ops, audit_spool as spool, restore
from spoolwarden.enterprise.store.repos import events

pytestmark = pytest.mark.datastore_legacy_split  # needs the PostgreSQL record, not HOME


def log(phase, **facts):
    print("ZIP", phase, json.dumps(facts, sort_keys=True), flush=True)


def seen(connect, sid):
    conn = connect("sw_owner")
    try:
        db = conn.execute("SELECT current_database(), oid FROM pg_database WHERE datname=current_database()").fetchone()
        rows = conn.execute("""
            SELECT s.written_by::text, s.event_id, e.kind, e.written_by::text, e.value_names, e.value_values
            FROM audit.spool_seen s LEFT JOIN audit.event e ON s.event_id=e.id WHERE s.spool_id=%s
        """, (sid,)).fetchall()
        return db, [(writer, eid, kind, author, dict(zip(names or [], values or [])))
                    for writer, eid, kind, author, names, values in rows]
    finally:
        _release(conn)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def event(source, kind):
    if kind == "audit.restored":
        sid = spool.spool_event(source=source, kind=kind, severity="high",
                                subject={"type":"database", "id":"restore", "name":"enterprise"},
                                actor={"type":"cli", "id":"restore", "name":"restore"},
                                data={"outcome":"refused", "reason":"probe " + source})
    else:
        sid = spool.spool_event(source=source, kind=kind, severity="warn",
                                subject={"type":"hub", "id":"auth", "name":"auth"},
                                actor={"type":"hub", "id":"", "name":""},
                                data={"username":"zip-service", "reason":"store_down"})
    folder = spool.spool_dir(source)
    path, = folder.glob("*-" + str(sid) + ".xml")
    raw = path.read_bytes()
    item = spool._parse_spool_xml(raw)
    assert item["spool_id"] == sid and item["kind"] == kind
    chain = spool._read_chain_head(folder)
    assert chain[1] == item["hash"]
    log("seed", source=source, kind=kind, sid=str(sid), file=path.name, sha256=digest(raw), chain=chain)
    return sid, path, raw


def state(path):
    return {p.name:digest(p.read_bytes()) for p in (path, path.with_name(path.name + ".refused"))
            if p.is_file()}


@pytest.mark.parametrize("kind", ["audit.restored", "auth.login_failed"])
def test_service_zip(kit, pg_store, pg_role_conn, provision_audit_parent, monkeypatch, kind):
    archive = backup.create()
    prior = spool._service_drain_thread
    if prior is not None:
        prior.join(30)
        assert not prior.is_alive()
    provision_audit_parent()
    rid, root, rbytes = event("root", "audit.restored")
    sid, service, sbytes = event("service", kind)
    assert sid != rid and service.parent == kit / "state/enterprise/audit-spool"
    assert root.parent == kit / "etc/enterprise/audit-spool"
    ent = kit / "etc/enterprise"
    lkg, bg = ent / "network-lkg.xml", ent / "break-glass.xml"
    lkg.write_bytes(LKG)
    bg.write_bytes(BREAK_GLASS)
    db, initial = seen(pg_role_conn, sid)
    assert not initial
    log("before", db=db, root=state(root), service=state(service))

    ready, release = Event(), Event()
    gate = []
    def observe(fd, op):
        if op != spool.fcntl.LOCK_SH | spool.fcntl.LOCK_NB or not os.path.samestat(os.fstat(fd), kit.stat()):
            return flock(fd, op)
        try:
            result = flock(fd, op)
        except BlockingIOError:
            gate.append((current_thread(), "busy"))
            raise
        gate.append((current_thread(), "admitted"))
        return result
    if os.name == "nt":
        from test_t02_zip_boundaries import observe_windows_gate

        def record_gate(restoring, outcome):
            if not restoring:
                gate.append((current_thread(), outcome))
        observe_windows_gate(monkeypatch, kit, record_gate)
    else:
        flock = spool.fcntl.flock
        monkeypatch.setattr(spool.fcntl, "flock", observe)
    real_drain = spool.drain_service_spool
    drains = []
    def timed_drain():
        ready.set()
        if not release.wait(120):
            raise TimeoutError("snapshot not reached")
        result = real_drain()
        drains.append(result)
        return result

    real_read = backup_io.read_dir_files
    real_list = os.listdir
    main = current_thread()
    snapshots = []
    def ordered_read(folder, *args, **kwargs):
        if folder != service.parent:
            return real_read(folder, *args, **kwargs)
        def ordered_list(fd):
            names = real_list(fd)
            if current_thread() is main and service.name in names and not release.is_set():
                if os.name == "nt":
                    assert os.path.samefile(fd, folder)
                else:
                    assert isinstance(fd, int) and os.path.samestat(os.fstat(fd), folder.stat())
                log("listed", sid=str(sid), original=service.name in names,
                    refused=service.name + ".refused" in names)
                release.set()
                worker.join(45)
                assert not worker.is_alive()
                rows = seen(pg_role_conn, sid)
                log("drained", outcomes=drains, service=state(service), seen=rows,
                    chain=spool._read_chain_head(folder))
                assert state(service) == {service.name: digest(sbytes)}
                assert spool._service_drain_due
                assert not spool._service_drain_lock.locked()
                assert gate == [(worker, "busy")] and drains == [(0, 0)]
                snapshots.append(rows)
            return names
        with monkeypatch.context() as scope:
            scope.setattr(os, "listdir", ordered_list)
            files = real_read(folder, *args, **kwargs)
        log("snapshot", names=sorted(files))
        assert files[service.name] == sbytes
        return files

    monkeypatch.setattr(spool, "drain_service_spool", timed_drain)
    monkeypatch.setattr(backup_io, "read_dir_files", ordered_read)
    with pg_store["service"].write.task("maintenance"):
        pass
    worker = spool._service_drain_thread
    assert worker is not None and worker is not prior
    commands = []
    try:
        assert ready.wait(10)
        rc = backup.restore(archive, yes=True, run=lambda cmd: commands.append(True) or 0,
                            out=lambda line: None)
    finally:
        release.set()
        worker.join(45)
        assert not worker.is_alive()
    final_db, final = seen(pg_role_conn, sid)
    root_rows = seen(pg_role_conn, rid)[1]
    network = lkg.is_file() and lkg.read_bytes() == LKG
    emergency = bg.is_file() and bg.read_bytes() == BREAK_GLASS
    log("final", rc=rc, commands=len(commands), db=final_db, root=state(root), root_seen=root_rows,
        root_chain=spool._read_chain_head(root.parent), service=state(service), service_seen=final,
        service_chain=spool._read_chain_head(service.parent), network=network, break_glass=emergency)
    assert rc == 0 and network and emergency
    assert root.read_bytes() == rbytes and not root_rows and len(state(root)) == 1
    assert len(snapshots) == 1 and snapshots[0][0] == db and final_db[0] == db[0]
    assert not snapshots[0][1] and not final
    assert state(service) == {service.name: digest(sbytes)}
    assert [p.name for p in service.parent.glob("*" + str(sid) + "*")] == [service.name]
    assert service.read_bytes() == sbytes and spool._service_drain_due
    assert all(outcome == "busy" for _, outcome in gate)
    assert all(result == (0, 0) for result in drains)
    replay = real_drain()
    after_db, after = seen(pg_role_conn, sid)
    log("replay", db=after_db, result=replay, files=state(service), rows=after,
        gate=[outcome for _, outcome in gate], chain=spool._read_chain_head(service.parent))
    assert after_db == final_db and not spool._service_drain_due
    assert gate[-1] == (main, "admitted") and len(gate) == len(drains) + 1
    assert root.read_bytes() == rbytes and not seen(pg_role_conn, rid)[1]
    assert lkg.read_bytes() == LKG and bg.read_bytes() == BREAK_GLASS
    if kind == "audit.restored":
        refused = service.with_name(service.name + ".refused")
        assert replay == (0, 1) and state(service) == {refused.name: digest(sbytes)}
        assert refused.read_bytes() == sbytes and not after
    else:
        assert replay == (1, 0) and not list(service.parent.glob("*" + str(sid) + "*"))
        check_service_commit(after)


def check_service_commit(rows):
    (writer, eid, kind, author, values), = rows
    assert writer == author == "sw_service_w" and eid > 0 and kind == "auth.login_failed"
    assert values == {"username":"zip-service", "reason":"store_down", "spooled":"1"}


def query(connect, sql, args=()):
    conn = connect("sw_owner")
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        _release(conn)


def head(connect):
    row, = query(connect, "SELECT last_id,chain_id,encode(chain_hash,'hex') FROM audit.chain_head WHERE singleton")
    return row


def commit_service(stores, connect, label):
    old = spool._service_drain_thread
    if old is not None:
        old.join(30)
        assert not old.is_alive()
    sid = spool.spool_event(kind="auth.login_failed", severity="warn", source="service",
                            subject={"type":"hub","id":"auth","name":"auth"}, actor={"type":"hub"},
                            data={"username":label, "reason":"store_down"})
    file, = spool.spool_dir("service").glob(f"*-{sid}.xml")
    raw = file.read_bytes()
    item = spool._parse_spool_xml(raw)
    assert item["spool_id"] == sid
    with stores["service"].write.task("maintenance"):
        pass
    worker = spool._service_drain_thread
    assert worker is not None and worker is not old
    worker.join(30)
    assert not worker.is_alive() and not state(file)
    db, rows = seen(connect, sid)
    row, = rows
    assert row[0] == row[3] == "sw_service_w" and row[2] == "auth.login_failed"
    assert row[4] == {"username":label, "reason":"store_down", "spooled":"1"}
    chain = head(connect)
    assert row[1] == chain[1]
    log("commit", sid=str(sid), db=db, row=row, chain=chain, xml=digest(raw))
    return sid, file, item, db, row, chain


def append(process, item):
    def party(name):
        return tuple(item[name][k] for k in ("type", "id", "name"))
    # The restore can close a process pool. Resolve the current writer on every attempt.
    handle = store.get(process).write
    with (handle.helper() if process == "helper" else handle.task("maintenance")) as tx:
        return events.append_via_api(tx, at=item["at"], kind=item["kind"], severity=item["severity"],
                                     actor=party("actor"), subject=party("subject"),
                                     data={**item["data"], "spooled":"1"}, spool_id=item["spool_id"])


def test_same_host_zip_committed_range(kit, pg_store, pg_role_conn, provision_audit_parent, monkeypatch):
    connect = pg_role_conn
    provision_audit_parent()
    keep, kpath, kitem, db, kept, ka = commit_service(pg_store, connect, "zip-in-dump")
    dumps, live = [], []
    original = backup_io.enterprise_dump
    def observe_dump(path):
        before = head(connect)
        result = original(path)
        assert head(connect) == before
        dumps.append((before, digest(path.read_bytes())))
        return result
    monkeypatch.setattr(backup_io, "enterprise_dump", observe_dump)
    archive = backup.create()
    (dump, sha), = dumps
    assert dump[1:] == ka[1:]
    erased, epath, eitem, same, prior, ea = commit_service(pg_store, connect, "zip-after-dump")
    assert same == db and keep != erased and kept[1] <= dump[0] < prior[1]

    def observe_live(step, restore_id):
        if step in (0, 1):
            live.append((step, restore_id, head(connect)))
    monkeypatch.setattr(restore, "_after_step_hook", observe_live)
    rc = backup.restore(archive, yes=True, run=lambda cmd: 0, out=lambda line: None)
    log("restore", rc=rc, dumps=dumps, live=live)
    assert rc == 0 and [v[0] for v in live] == [0, 1]
    _, token, end = live[0]
    assert live[1][1:] == (token, end)
    assert end[1:] == ea[1:]
    (rid, version, prev, keys, values), = query(connect, """
        SELECT id,chain_version,encode(prev_hash,'hex'),value_names,value_values
        FROM audit.event WHERE kind='audit.restored'
    """)
    data = dict(zip(keys, values, strict=True))
    lo, hi = dump[0] + 1, end[0]
    log("range", rid=rid, lo=lo, hi=hi, keep=kept[1], erased=prior[1], prev=prev)
    assert data["mode"] == "same_host" and data["restore_id"] == token and data["dump_sha256"] == sha
    assert version == 2 and prev == dump[2] and rid > hi
    for prefix, expected in (("dump", dump), ("live", end)):
        assert tuple(data[prefix + "_" + k] for k in ("last_id","chain_id","chain_hash")) == tuple(map(str, expected))
    assert (int(data["erased_from_id"]), int(data["erased_to_id"])) == (lo, hi)
    assert kept[1] < lo <= prior[1] <= hi
    assert not query(connect, "SELECT id FROM audit.event WHERE id BETWEEN %s AND %s", (lo, hi))
    assert seen(connect, keep) == (db, [kept])
    gap = ("sw_service_w", prior[1], None, None, {})
    assert seen(connect, erased) == (db, [gap])
    assert not state(kpath) and not state(epath)

    def verify(*anchors):
        return admin_ops.audit_verify(anchors=[{"head_id":i, "head_hash":h} for i,h in anchors],
                                      helper_store=store.get("helper"))
    good = verify(ka[1:], ea[1:])
    log("anchor", ok=good.ok, notes=good.notes)
    assert good.ok
    assert any(f"anchored event {prior[1]} was erased by the restore recorded at event {rid} (events {lo} to {hi})"
               in note for note in good.notes)
    assert not verify((ea[1], ka[2])).ok
    assert not verify((ka[1], ea[2])).ok
    assert not verify((rid, ea[2])).ok
    assert not verify((head(connect)[0] + 1, ea[2])).ok
    log("rejections", wrong_live=True, wrong_dump=True, past_range=True, beyond_trail=True)

    before = head(connect)
    assert append("service", kitem) is None
    assert head(connect) == before and seen(connect, keep) == (db, [kept])
    assert append("service", eitem) is None
    assert head(connect) == before and seen(connect, keep) == (db, [kept])
    assert seen(connect, erased) == (db, [gap])
    assert not query(connect, "SELECT id FROM audit.event WHERE id BETWEEN %s AND %s", (lo, hi))
    other = append("helper", eitem)
    published = head(connect)
    assert published[0] == other > before[0] >= rid
    assert seen(connect, keep) == (db, [kept])
    assert append("helper", eitem) is None
    duplicate = head(connect)
    db2, rows = seen(connect, erased)
    log("writer", db=db2, restore_id=token, same_writer_suppressed=True, new_id=other, rows=rows,
        before=before, published=published, duplicate=duplicate)
    assert duplicate == published
    assert seen(connect, keep) == (db, [kept])
    assert db2 == db and len(rows) == 2 and gap in rows
    assert ("sw_helper_w", other, prior[2], "sw_helper_w", prior[4]) in rows
    assert not query(connect, "SELECT id FROM audit.event WHERE id BETWEEN %s AND %s", (lo, hi))
    assert verify(ka[1:], ea[1:]).ok
