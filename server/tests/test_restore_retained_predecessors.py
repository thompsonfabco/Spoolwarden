from contextlib import contextmanager
from datetime import datetime, timezone
import os
import stat

from spoolwarden.plugins.print_management import admission_anchor

import pytest

from test_backup import kit  # noqa: F401
from spoolwarden import backup, backup_io as bio, config
from spoolwarden.backup import archive, policy, restore_flow as flow
from spoolwarden.core import hooks
from spoolwarden.enterprise.store import audit_spool as spool


@pytest.fixture(autouse=True)
def _private_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(archive, "_emit_event", lambda *a, **kw: None)
    monkeypatch.setattr(flow, "_emit_event", lambda *a, **kw: None)
    # Bind both environment spellings before the existing kit fixture writes.
    for key, rel in {
        "ETC": "etc", "STATE": "state", "OPT": "opt", "WEB_STATE": "state-web",
        "BACKUPS": "backups", "NATIVE_INVENTORY_DB": "native/inventory.db",
    }.items():
        for prefix in ("SPOOLWARDEN_", "FK_"):
            monkeypatch.setenv(prefix + key, str(tmp_path / rel))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setattr(spool, "_service_drain_due", False)
    monkeypatch.setattr(spool._ROOT_JOURNAL_LOG, "disabled", True)


def _seed(source, second):
    when = datetime(2026, 12, 1, 12, 0, second, tzinfo=timezone.utc)
    uid = spool.spool_event(source=source, kind="audit.restored", severity="info",
                            actor={"type": "hub"}, subject={"type": "hub"}, at=when,
                            data={"marker": "private-predecessor-marker"})
    path = spool.spool_dir(source) / f"{spool._filename_utc(when)}-{uid}.xml"
    event = spool._parse_spool_xml(path.read_bytes())
    assert event["spool_id"] == uid
    assert spool._read_chain_head(path.parent)[1] == event["hash"]
    return path


def _directory(path):
    info = path.lstat()
    assert stat.S_ISDIR(info.st_mode) and path.resolve() == path
    return info.st_dev, info.st_ino


def _files(folder):
    _directory(folder)
    rows = {}
    for item in folder.iterdir():
        info = item.lstat()
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        rows[item.name] = info.st_dev, info.st_ino, item.read_bytes()
    return rows


def _spools(roots):
    rows = {}
    for root in roots:
        if not os.path.lexists(root):
            rows[root.name] = None
            continue
        root_id = _directory(root)
        folder = root / "enterprise" / "audit-spool"
        rows[root.name] = root_id, _directory(folder), _files(folder)
    return rows


def _old(root):
    return root.with_name(root.name + policy.OLD)


def _prepare(kit, provision_audit_parent):
    provision_audit_parent()
    paths = config.paths()
    assert policy._no_systemd() and type(hooks.get_providers().backup_guard) is hooks.DefaultBackupRestoreGuard
    assert all(path.parent == kit and path.resolve() == path for _, path in policy.roots())
    assert policy.native_db() == kit / "native/inventory.db" and paths.backups == kit / "backups"
    return backup.create(), paths.etc, paths.state


def _refuse(saved, roots, monkeypatch):
    archive_bytes = saved.read_bytes()
    backups = _files(saved.parent)
    messages, actions = [], []
    original = bio.audit_restore_guard

    @contextmanager
    def guard():
        with original():
            actions.append("entered")
            try:
                yield
            finally:
                actions.append("released")

    def forbidden(*args, **kwargs):
        pytest.fail("admission reached prebackup, service stop or mutation")

    monkeypatch.setattr(bio, "audit_restore_guard", guard)
    for attr in ("create", "_stop_kit", "_swap_in_archive", "_emit_event"):
        monkeypatch.setattr(flow, attr, forbidden)
    rc = backup.restore(saved, yes=True, run=forbidden, out=messages.append)
    with spool.restore_guard():
        pass
    text = " ".join(messages)
    print("REFUSAL", rc, actions, text)
    assert rc == 1 and actions == ["entered", "released"]
    assert "recovery" in text.lower() and all(str(_old(root)) in text for root in roots)
    assert "private-predecessor-marker" not in text and "hidden-link" not in text
    assert _files(saved.parent) == backups and saved.read_bytes() == archive_bytes


@pytest.mark.parametrize("case", ["root", "service", "both", "empty", "file", "link", "unreadable",
                                  "omitted-root", "omitted-service"])
def test_retained_at_entry(kit, monkeypatch, case, provision_audit_parent):
    saved, root, service = _prepare(kit, provision_audit_parent)
    prior = [root, service] if case == "both" else [root if case.endswith("root") else service]
    if case.startswith("omitted"):
        selected = [(name, path) for name, path in policy.roots() if path not in prior]
        monkeypatch.setattr(archive, "roots", lambda: selected)
        saved = backup.create()
        assert not any(dict(policy.roots())[i.root] in prior for i in backup.verify(saved).items)
    for path in prior:
        dest = _old(path)
        if case == "link":
            dest.symlink_to(kit / "hidden-link")
        elif case == "file":
            dest.write_text("private-predecessor-marker")
        elif case in ("empty", "unreadable"):
            dest.mkdir(mode=0 if case == "unreadable" else 0o700)
        else:
            event = _seed("root" if path == root else "service", 1)
            (dest / "enterprise").mkdir(parents=True)
            event.parent.rename(dest / "enterprise/audit-spool")
    _seed("root", 2)
    _seed("service", 3)
    before = _spools([root, service])
    old_ids = {p: _old(p).lstat() for p in prior}
    prior_files = {p: _files(_old(p) / "enterprise/audit-spool") for p in prior
                   if case not in ("empty", "file", "link", "unreadable")}
    _refuse(saved, prior, monkeypatch)
    assert _spools([root, service]) == before
    assert all(os.path.samestat(st, _old(p).lstat()) for p, st in old_ids.items())
    assert all(_files(_old(p) / "enterprise/audit-spool") == files for p, files in prior_files.items())


@pytest.mark.parametrize("fault", ["rotation", "root", "service", "partial"])
def test_failed_restore_keeps_both_generations_on_retry(kit, monkeypatch, fault, provision_audit_parent):
    saved, root, service = _prepare(kit, provision_audit_parent)
    first = _seed("root", 1)
    early = _seed("service", 2)
    last = _seed("service", 3) if fault == "partial" else early
    if fault == "rotation":
        (root / config.PRINT_ADMISSION_ANCHOR).write_bytes(b"fixture")
    before = _spools([root, service])
    hit = []
    def fail(*args, **kw):
        hit.append(fault)
        raise OSError("synthetic carry failure")
    real = bio.write_atomic

    def write(path, *args, **kw):
        if path == (first if fault == "root" else last):
            if fault == "partial":
                assert early.read_bytes() == before[service.name][2][early.name][2]
            fail()
        return real(path, *args, **kw)

    with monkeypatch.context() as patch:
        if fault == "rotation":
            patch.setattr(admission_anchor, "rotate", fail)
        else:
            patch.setattr(bio, "write_atomic", write)
        rc = backup.restore(saved, yes=True, run=lambda cmd: 0)
    assert rc == 1 and hit == [fault]
    for path in (root, service):
        assert _spools([_old(path)])[_old(path).name] == before[path.name]
    assert not (first if fault in ("root", "rotation") else last).exists()
    with spool.restore_guard():
        pass
    _seed("service", 4)
    paths = [root, service, _old(root), _old(service)]
    def image():
        return {p: (_directory(p), bio.read_dir_files(p / "enterprise/audit-spool")) for p in paths}
    failed = image()
    _refuse(saved, [root, service], monkeypatch)
    assert image() == failed


@pytest.mark.parametrize("case", ["late", "at-rename", "source", "second", "live", "drift", "cleanup", "partial-cleanup", "late-cleanup", "success"])
def test_swaps_and_cleanup(kit, monkeypatch, case, provision_audit_parent):
    saved, root, service = _prepare(kit, provision_audit_parent)
    evidence = {p: _seed(src, n).read_bytes() for n, (src, p) in enumerate(
        [("root", root), ("service", service)], 1)}
    messages, hit = [], []
    extract = flow._extract
    move = bio._rename_restore
    remove = bio._remove_restore_tree
    late = _old(service)
    def changed():
        hit.append(case)
        late.mkdir()
        hit.append(_directory(late))

    def extract_hook(zf, items, target, folder=None):
        extract(zf, items, target, folder)
        if case == "late" and target.name == root.name + policy.NEW:
            changed()
        if case == "second" and target.name == service.name + policy.NEW:
            assert _old(root).exists()
            changed()

    def move_hook(parent, src, dest):
        if src == service.name and dest == late.name:
            if case == "at-rename":
                changed()
            if case == "source":
                service.rename(kit / "original")
                service.mkdir()
                (service / "replacement").write_text("keep")
                hit.append(case)
        return move(parent, src, dest)

    def run(cmd):
        if cmd[1:3] == ["modules", "apply"] and not hit:
            if case == "drift":
                _old(service).rename(kit / "original")
                late.mkdir()
                (late / "replacement").write_text("keep")
                hit.append(case)
            if case == "live":
                for f in spool.spool_dir("service").glob("*.xml"):
                    f.write_bytes(b"changed")
                hit.append(case)
        return 0

    def remove_hook(*args):
        if case == "late-cleanup" and not hit:
            hit.append(case)
            retiring = root.with_name(root.name + policy.OLD + ".retiring")
            retiring.rename(kit / "original")
            retiring.mkdir()
            (retiring / "replacement").write_text("keep")
        if case == "partial-cleanup" and not hit:
            hit.append(case)
            retiring = root.with_name(root.name + policy.OLD + ".retiring")
            (retiring / "cert.pem").unlink()
            raise OSError("interrupted cleanup")
        if case == "cleanup" and not hit:
            hit.append(case)
            raise OSError("injected cleanup failure")
        return remove(*args)
    monkeypatch.setattr(flow, "_extract", extract_hook)
    monkeypatch.setattr(bio, "_rename_restore", move_hook)
    monkeypatch.setattr(bio, "_remove_restore_tree", remove_hook)
    rc = backup.restore(saved, yes=True, run=run, out=messages.append)
    with spool.restore_guard():
        pass
    print("OUTCOME", case, rc, hit, messages)
    if case == "success":
        assert rc == 0 and not list(kit.glob("*" + policy.OLD))
        assert all(raw in bio.read_dir_files(p / "enterprise/audit-spool").values() for p, raw in evidence.items())
        return
    assert hit[0] == case and rc == 1 and "Restored. The Hub is back." not in messages
    if case in ("late", "at-rename", "second"):
        assert _directory(late) == hit[1]
    if case in ("source", "drift"):
        assert (late / "replacement").read_text() == "keep" or (service / "replacement").is_file()
    if case == "late-cleanup":
        assert (root.with_name(root.name + policy.OLD + ".retiring") / "replacement").read_text() == "keep"
    if case in ("live", "drift", "partial-cleanup", "cleanup"):
        assert _old(root).is_dir()
    assert all(any(f.read_bytes() == raw for f in kit.rglob("*.xml") if "audit-spool" in f.parts)
               for raw in evidence.values())


def test_parent_replaced_between_admission_and_swap(kit):
    probe = kit / "probe"
    probe.mkdir(mode=0o700)
    live = probe / "data"
    live.mkdir()
    (live / "kept").write_text("original")
    from contextlib import ExitStack
    with ExitStack() as stack:
        slot = bio._RestoreSlot(live, policy.OLD, policy.NEW, None)
        slot.pin(stack)
        probe.rename(kit / "displaced")
        probe.mkdir(mode=0o700)
        live.mkdir()
        (live / "kept").write_text("replacement")
        with pytest.raises(OSError):
            slot.prepare()
        assert (live / "kept").read_text() == "replacement"
        assert (kit / "displaced/data/kept").read_text() == "original"
        assert not _old(live).exists()


@pytest.fixture(autouse=True)
def _default_restore_providers(monkeypatch):
    # An earlier Hub startup may have installed and sealed the Enterprise providers.
    previous = hooks.get_providers()
    guard = previous.backup_guard
    with monkeypatch.context() as scoped:
        scoped.setattr(hooks, "core_providers", hooks.CoreProviderRegistry())
        yield
    assert hooks.get_providers() is previous
    assert previous.backup_guard is guard
