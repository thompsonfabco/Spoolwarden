"""W01 T08-1: the backup of a converted Hub belongs to this installation's cutover, and every class of the data
registry is in that encrypted backup or named here as left out (AT08-1, AT08-10).

AT08-1's row counts and planted secrets on a filled database are in test_w01_t08_1_pg.py."""
from __future__ import annotations

import contextlib
import hashlib
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import pytest

import spoolwarden
from spoolwarden import backup_crypt, backup_io, config, datastore_mode as dm, update_preflight
from spoolwarden.backup import archive, policy
from spoolwarden.enterprise.store import conversion_seals, datastore_epoch, import_registry, render, restore
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.enterprise.store.types import ChainHeadRecord, DumpManifest

ETC, STATE, WEB, STATION = (name for name, _ in policy.roots())  # backup roots: settings, Hub state, web state, station
PACKAGE = Path(spoolwarden.__file__).parent    # the product sources searched for store codes
CLASSES = 201                                  # classes in the accepted registry
CUTOVER = "cutover-this"                       # the live record's cutover id in these tests
PASSWORD = "correct horse battery"             # made-up backup password

# The data registry: the 201 accepted store classes. Each is in exactly one of the four groups below.
IN_DUMP = frozenset((          # rows of the database dump
    "I01 I02 I03 I05 I06 I08 I16 I18 I19 I22 I23 I24 I25 I26 I27 I28 I30 O01 O02 O03 O04b O05 O06 O07 O08 O09 O10 O11 "
    "O12 O13 O14 O15 O16 O17 O20 O21 O22 O23 O24 O25 O26 O27 O28 O29 O31 O32 O33 O34 O35 O36 O37 O38 O39 O40 O42 "
    "O44 O45 O46 C01 C02 C03 C04 C05 C06 C07 C08 C09 C11 C12 C13 C14 C15 C16 C17 C18 C19 C21 C29 C34 C35 C36 E01 "
    "E05 E07b E13a S04 S08 S09 S10 S12 S13 S14 S15 S16 S26 M03 M04 M05 M07 M08 M10 M11 M12 M13 M14 M15 M16 M18 M19 "
    "M20 M21 M22 M26 M27 "
).split())
IN_FILES = {                   # class -> (root, path) not excluded; a converted Hub holds the bootstrap ones
    "I04": (ETC, "config.xml"),
    "E04": (ETC, "enterprise/database.xml"),
    "E14": (ETC, "cert.pem"),
    "S01": (ETC, "config.xml"),
    "S05": (ETC, "bambu_hardware.xml"),
    "S18": (ETC, "setup_code"),
    "S19": (ETC, "setup_lockout.xml"),
    "S20": (ETC, "setup_trusted.xml"),
    "S21": (ETC, "web_passphrase"),
    "C30": (ETC, "web_passphrase"),
    "S22": (ETC, "pending_port"),
    "M01": (STATE, "alert-test"),
    "M02": (STATE, "reader-fw"),
    "M23": (WEB, ".migrated"),
    "M06": (STATE, "printers/x/printer-report-1.xml"),
    "S02": (ETC, "config.xml.unreadable"),
    "O18": (WEB, "events-outbox.xml"),
    "O19": (WEB, "events-outbox-rejected.xml"),
    "C22": (STATION, "station_server.xml"),
    "C23": (STATION, "station_token"),
    "C31": (WEB, "kit_token"),
    "C32": (STATE, "intake_kit_token"),
    "C33": (STATE, "cli_kit_token"),
}
EXCLUDED = {                   # class -> (root, path, why) the backup policy leaves out
    "I11": (STATE, "inventory-upload/import.bin", "an uploaded import file, kept only until it is imported"),
    "C10": (STATE, "library/versions", "downloaded library versions, fetched again"),
    "C20": (ETC, "reader-setup.xml", "a one-time reader setup handoff holding a Wi-Fi password"),
    "E06": (ETC, "enterprise/master.key", "a key never enters a backup; key-export moves it"),
    "E07a": (ETC, "root-mfa", "the root second-factor key never enters a backup"),
    "E08a": (ETC, "enterprise/restore-pending.xml", "the marker of a restore running on this machine"),
    "E10": (ETC, "enterprise/audit-spool", "local audit spool"),
    "E11": (ETC, "enterprise/break-glass.xml", "an emergency override of this machine only"),
    "E12": (ETC, "enterprise/network-lkg.xml", "this machine's last working network settings"),
    "M31": (ETC, "enterprise/session_seals.xml", "old session files; a restore must not bring sessions back"),
    "S03": (ETC, ".print-management-enabled", "this machine's own approval"),
    "O30a": (ETC, ".print-management-admission-epoch", "local recovery epoch, never imported"),
    "S23": (ETC, "backup_password", "the password of the backup cannot travel inside it"),
    "S24": (STATE, "restore-upload/backup.zip", "an uploaded backup waiting to be restored"),
}
LEFT_OUT = {                   # class -> why no backup of a converted Hub holds it
    "O04a": "a rebuildable cache in the sealed events folder",
    "I07": "labels are generated again",
    "I09": "the external spool server's own file, replaced by the database",
    "I10": "a remote server holds it",
    "I12": "a copy in the backups folder",
    "I13": "a one-time import handoff",
    "I14": "import staging, nothing is kept from it",
    "I15": "report of an unfinished import",
    "I17": "report beside a pending restore, in the backups folder",
    "I20": "set-aside old files beside the old store",
    "I21": "an earlier archive of old data",
    "I29": "the operator supplies it again",
    "O30b": "production.control is the database's own control row, rebuilt by migrations",
    "O41a": "unfinished upload chunks",
    "O41b": "unfinished upload sessions",
    "O43": "the old key file; the secrets are sealed in the database under the Hub's secret store",
    "E02": "schema state and the context key are made by the migrations",
    "E03": "temporary control and admission rows",
    "E08b": "rows of a restore in progress",
    "E09": "restore work copies",
    "E13b": "drill working tree",
    "M09": "cluster configuration of this machine",
    "M17": "install record outside the backed up folders",
    "M24": "units are written again by apply",
    "M25": "a backup does not hold backups",
    "M28": "resources installed with the release",
    "M29": "router setting outside the backed up folders",
    "M30": "a report export",
    "S06": "installed releases",
    "S07": "installed releases",
    "S11": "a file the operator configures and keeps",
    "S17": "retry context on the station",
    "S25": "passwords of pending restores",
    "S27": "web server files, written again by apply",
    "S28": "router files outside the backed up folders",
    "S29": "installed hooks",
    "S30": "router TLS files outside the backed up folders",
    "C24": "station state",
    "C25": "station state",
    "C26": "station state",
    "C27": "station state",
    "C28": "station state",
    "C37": "a browser cookie",
    "C38": "kept in the phone's browser",
    "C39": "kept on the PC",
    "C40": "kept on the PC",
    "C41": "kept on the PC",
    "C42": "kept on the phone",
    "C43": "kept on the phone",
    "C44": "kept on the phone",
}
SCHEMA_ONLY = {                # table -> why the dump holds no rows of it
    "production.lifecycle_edge": "lifecycle catalogue written by migrations",
    "production.upload_session": "unfinished uploads",
    "production.upload_chunk": "unfinished uploads",
    "production.control": "control rows written by migrations",
    "production.endpoint_target_revision": "gateway working state",
    "production.gateway_media_ticket": "short-lived tickets",
    "production.assignment_outbox_cursor": "a worker's position",
    "restore_state.restore_pending": "a restore in progress",
    "inventory.named_lock": "locks",
    "sw_meta.import_pending": "an import in progress",
    "ops.hub_lock": "locks",
    "ops.schema_state": "made by the migrations",
    "ops.schema_migration": "made by the migrations",
    "ops.process": "seeded by migrations",
    "ops.process_role": "seeded by migrations",
    "ops.task": "seeded by migrations",
    "ops.task_grant": "seeded by migrations",
    "ops.ldap_sync_snapshot": "a snapshot the next sync makes again",
    "policy.function": "seeded by migrations",
    "identity.credential_type": "seeded by migrations",
    "identity.enrol_code": "short-lived enrolment codes",
    "identity.helper_attempt": "attempt counters",
    "auth.session": "sessions are never restored",
    "auth.session_seal": "sessions are never restored",
    "auth.seal_credential": "sessions are never restored",
    "auth.signin_pending": "sign-ins in progress",
    "auth.signin_proof": "sign-ins in progress",
    "auth.pkce_code": "sign-ins in progress",
    "auth.code_grant": "sign-ins in progress",
    "auth.attempt_counter": "attempt counters",
    "auth.attempt": "attempt counters",
    "auth.network_marker": "this network's marks",
    "auth.challenge": "sign-ins in progress",
    "federation.saml_request": "sign-ins in progress",
    "federation.oidc_flow": "sign-ins in progress",
    "audit.kind": "seeded by migrations",
    "ctx.key": "a key never enters a backup",
    "profiles.live_system_file": "bundled profiles, installed with the release",
    "profiles.library_version": "library versions, fetched again",
    "profiles.library_entry": "library versions, fetched again",
}


def test_every_class_is_in_the_backup_or_named_as_left_out():
    groups = (IN_DUMP, set(IN_FILES), set(EXCLUDED), set(LEFT_OUT))
    named = set().union(*groups)
    assert sum(len(g) for g in groups) == len(named) == CLASSES
    source = "\n".join(p.read_text(encoding="utf-8") for p in PACKAGE.rglob("*.py"))
    used = set(re.findall(r'(?:guard_store|in_database)\(\s*"([A-Z]\d\d[a-z]?)"', source))
    new = (used | set(import_registry.census()) | dm.PG_FILE_EXCEPTIONS) - named
    assert not new, f"name these classes as included or left out: {sorted(new)}"


def test_the_file_classes_are_what_the_backup_policy_says():
    for code, (root, rel) in IN_FILES.items():
        assert not policy._excluded(root, rel), code
    for code, (root, rel, why) in EXCLUDED.items():
        assert policy._excluded(root, rel) and why, code


def test_every_table_is_dumped_or_named_as_left_out():
    spec = render.backup_spec()
    assert set(spec.exclude_table_data) == set(SCHEMA_ONLY) - {"restore_state.restore_pending", "ctx.key"}
    for (schema, table) in render._load_manifest().tables:
        name = f"{schema}.{table}"
        assert name in restore.restore_data_tables() or name in SCHEMA_ONLY, name


def test_every_imported_class_writes_tables_the_dump_holds():
    for adapter in import_registry.ADAPTERS:
        for table in set(adapter.tables) - set(adapter.control):
            assert table in restore.restore_data_tables() or table in SCHEMA_ONLY, table
        assert not adapter.tables or set(adapter.tables) & restore.restore_data_tables(), adapter.codes   # O41a: report only


def test_no_migration_makes_a_large_object():
    # pg_dump with --schema leaves large objects out; T04-1 stores binary data in bytea and files instead
    for path in (PACKAGE / "enterprise" / "store" / "migrations").glob("*.sql"):
        assert not re.search(r"\blo_(creat|create|import|from_bytea|put)\b", path.read_text(encoding="utf-8")), path.name


def manifest(cutover=CUTOVER):
    return DumpManifest(sha256="0" * 64, pg_major=16, schema_version=1, compatible_from=1, row_counts={},
                        chain_head=ChainHeadRecord(0, 0, bytes(32), 0, None), partition_ranges={},
                        mode=dm.ENTERPRISE_PG if cutover else dm.LEGACY_SPLIT, cutover_id=cutover,
                        epoch=3 if cutover else 0, migrations=((1, "base", "1" * 64), (2, "ctx_rls", "2" * 64)),
                        source_package="0.0.0", database_name="made-up", system_identifier_sha256="3" * 64,
                        table_digests={"ops.hub_document": "4" * 64})


@pytest.mark.parametrize("cutover", [CUTOVER, ""], ids=["bound", "pre-cutover"])
def test_the_dump_manifest_keeps_its_binding(cutover):
    read = restore.parse_dump_manifest(restore.serialize_dump_manifest(manifest(cutover)))
    assert read == manifest(cutover)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """Empty Hub folders and a converted Hub's record; the returned call sets the saved modules (None: unreadable)."""
    for name in ("etc", "state", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    record = dm.Record(mode=dm.ENTERPRISE_PG, cutover_id=CUTOVER)
    monkeypatch.setattr(dm, "windows", lambda: False)
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.ENTERPRISE_PG, record=record))
    monkeypatch.setattr(config, "_in_database", lambda: False)   # there is no database: settings come from the files

    def saved(enterprise):
        def load():
            if enterprise is None:
                raise OSError("unreadable")
            return {"modules": {"server": True, "enterprise": enterprise}}
        monkeypatch.setattr(config, "load_bootstrap", load)
    saved(False)
    return saved


@pytest.mark.parametrize("cutover,accepted", [(CUTOVER, True), ("", False), ("cutover-other", False)],
                         ids=["this-cutover", "pre-cutover", "other-cutover"])
def test_at08_1_the_update_needs_a_dump_of_this_cutover(hub, monkeypatch, cutover, accepted):
    from spoolwarden import updates
    from spoolwarden.enterprise.store import migrate

    evidence = {"created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "source": "made", "integrity": "verified",
                "enterprise": {"integrity": "verified", **({"cutover_id": cutover} if cutover else {})}}
    monkeypatch.setattr(migrate, "read_schema_state", lambda: None)
    monkeypatch.setattr(updates, "_target_schema_requirement", lambda target: None)  # no release kept
    monkeypatch.setattr(update_preflight.moved_store, "in_database", lambda code: True)
    monkeypatch.setattr(update_preflight, "listing", lambda: [archive.Entry("b.zip.enc", "b.zip.enc", 1, 0, "made")])
    monkeypatch.setattr(update_preflight.assurance, "inspect_retained", lambda name: evidence)
    if accepted:
        update_preflight.require_backup({"inventory_backend": "native"}, "1.0.0")
    else:
        with pytest.raises(update_preflight.release.ReleaseError, match="verified backup"):
            update_preflight.require_backup({"inventory_backend": "native"}, "1.0.0")


@pytest.mark.parametrize("saved", [False, None], ids=["saved-off", "unreadable"])
def test_at08_10_the_backup_holds_the_bound_dump_and_is_encrypted(hub, tmp_path, monkeypatch, saved):
    hub(saved)

    def dump(path):
        path.write_bytes(b"dump")
        return manifest()

    monkeypatch.setattr(archive.bio, "enterprise_dump", dump)
    load = config.load      # the real settings, with no inventory file to copy: the inventory is in the dump
    monkeypatch.setattr(config, "load", lambda *a, **k: {**load(*a, **k), "inventory_backend": "none"})
    with pytest.raises(archive.BackupError, match="backup password is required"):
        archive.create(tmp_path / "backups", actor="")
    out = archive.create(tmp_path / "backups", actor="", password=PASSWORD)
    assert out.name.endswith(".zip.enc") and backup_crypt.is_encrypted(out)
    backup_crypt.decrypt_file(out, tmp_path / "plain.zip", PASSWORD)
    with zipfile.ZipFile(tmp_path / "plain.zip") as zf:
        assert zf.read("enterprise/spoolwarden.dump") == b"dump"
        assert f'cutover_id="{CUTOVER}"'.encode() in zf.read("manifest.xml")

NOT_BOOTSTRAP = {"C22", "C23", "C31", "C32", "C33", "M06", "O18", "O19", "S02"}  # of IN_FILES


def test_the_bootstrap_set_is_the_classes_held_as_files():
    for code, (root, rel) in IN_FILES.items():
        assert (policy._bootstrap_class(root, rel) is None) == (code in NOT_BOOTSTRAP), code
        if code in NOT_BOOTSTRAP:
            assert policy._kept_class(root, rel) == code
    for _code, (root, rel, _why) in EXCLUDED.items():
        assert policy._bootstrap_class(root, rel) is None or policy._excluded(root, rel)


def made_backup(tmp_path, monkeypatch, files):
    """Write `files` ((root, path) pairs) into the Hub's folders, back it up, and return the manifest and member names."""
    folders = dict(policy.roots())
    for root, rel in files:
        path = folders[root] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rel.encode())
    load = config.load
    monkeypatch.setattr(config, "load", lambda *a, **k: {**load(*a, **k), "inventory_backend": "none"})
    monkeypatch.setattr(archive.bio, "enterprise_dump", lambda path: (path.write_bytes(b"dump"), manifest())[1])
    out = archive.create(tmp_path / "backups", actor="", password=PASSWORD)
    backup_crypt.decrypt_file(out, tmp_path / "plain.zip", PASSWORD)
    with zipfile.ZipFile(tmp_path / "plain.zip") as zf:
        return ET.fromstring(zf.read("manifest.xml")), set(zf.namelist())


BOOTSTRAP = [(ETC, "cert.pem"), (ETC, "key.pem"), (ETC, "enterprise/database.xml")]  # bootstrap files of the sample Hub
OTHER = {                                    # the other files of the sample Hub -> class (None: unregistered)
    (WEB, "kit_token"): "C31", (STATE, "intake_kit_token"): "C32", (STATE, "cli_kit_token"): "C33",
    (STATION, "station_server.xml"): "C22", (STATION, "station_token"): "C23",
    (STATE, "printers/x/printer-report-1.xml"): "M06", (WEB, "events-outbox.xml"): "O18",
    (STATE, "reader-ota.pub"): None,
}
SEALED = [(STATE, "moved.json"), (STATE, "moved-folder/rows.xml")]  # stores whose content is in the database
SEALS = [(STATE, "moved.json" + dm.SEAL_SUFFIX), (STATE, "moved-folder" + dm.SEAL_SUFFIX)]  # their seals, kept
WINDOWS_HOST = dm.windows()                  # this machine's own answer, read before `hub` stands in a Linux Hub


def whole_on_windows(tmp_path, monkeypatch, files):
    """On Windows the narrowed walk cannot run, and a Windows Hub is never narrowed: whatever record it reads, each of
    `files` is in the backup and none is listed as left out."""
    monkeypatch.setattr(dm, "windows", lambda: True)
    root, names = made_backup(tmp_path, monkeypatch, files)
    assert {f"files/{name}/{rel}" for name, rel in files} <= names
    assert all(root.find(tag) is None for tag in ("bootstrap-files", "kept-files", "left-out"))


def test_a_converted_hub_backs_up_every_file_that_is_not_in_the_database(hub, tmp_path, monkeypatch):
    files = [*BOOTSTRAP, *OTHER, *SEALED, *SEALS, (ETC, "reader-setup.xml")]
    if WINDOWS_HOST:
        return whole_on_windows(tmp_path, monkeypatch, files[:-1])   # reader-setup.xml is excluded on every Hub
    root, names = made_backup(tmp_path, monkeypatch, files)
    for element, expected in (("bootstrap-files", set(BOOTSTRAP)), ("kept-files", set(OTHER) | set(SEALS))):
        held = {(f.get("root"), f.get("path")): f for f in root.findall(f"{element}/file")}
        held.pop((STATE, "inventory-generation.lock"), None)    # the run's own lock file, empty: kept like any file
        assert set(held) == expected
        for (name, rel), entry in held.items():
            assert entry.get("sha256") == hashlib.sha256(rel.encode()).hexdigest()
            assert f"files/{name}/{rel}" in names
            if element == "kept-files":
                code = OTHER.get((name, rel))
                assert (entry.get("class"), entry.get("registered")) == ((code, None) if code else (None, "no"))
    left = {(f.get("root"), f.get("path")): f.get("reason") for f in root.findall("left-out/file")}
    assert left[(STATE, "moved.json")] == left[(STATE, "moved-folder/")] == "in-database"
    assert left[(STATE, "moved-folder/rows.xml")] == "in-sealed-folder"
    assert not {f"files/{name}/{rel}" for name, rel in SEALED} & names
    assert left[(ETC, "reader-setup.xml")] == "excluded"
    assert left[(STATE, policy.WEBHOOK_DB)] == "in-database"


def test_a_hub_before_the_cutover_backs_up_every_file_as_before(hub, tmp_path, monkeypatch):
    record = dm.Record(mode=dm.LEGACY_SPLIT)
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.LEGACY_SPLIT, record=record))
    root, names = made_backup(tmp_path, monkeypatch, [*BOOTSTRAP, *OTHER, *SEALED, *SEALS])
    assert {f"files/{name}/{rel}" for name, rel in (*BOOTSTRAP, *OTHER, *SEALED)} <= names
    assert all(root.find(tag) is None for tag in ("bootstrap-files", "kept-files", "left-out"))


CACHE = (STATE, "events/db-high.xml")     # O04a
LATE = [(STATE, "library/late/added.bin"), (STATE, "production/added.bin")]  # files put in sealed folders


def test_the_real_seal_places_leave_out_no_file_class_and_name_what_they_hold(hub, tmp_path, monkeypatch):
    roots = {"etc": ETC, "state": STATE, "web": WEB}    # conversion_seals.PLACES folder -> backup root
    seals = [(roots[top], place.replace("*", "x") + dm.SEAL_SUFFIX)
             for top, places in conversion_seals.PLACES.items() if top in roots for place in places]
    held = [pair for pair in IN_FILES.values() if pair != (ETC, "config.xml")]    # the settings stay readable
    if WINDOWS_HOST:
        return whole_on_windows(tmp_path, monkeypatch, [*held, CACHE, *LATE, *seals])
    manifest_root, names = made_backup(tmp_path, monkeypatch, [*held, CACHE, *LATE, *seals])
    assert {f"files/{name}/{rel}" for name, rel in held} <= names
    left = {(f.get("root"), f.get("path")): f.get("reason") for f in manifest_root.findall("left-out/file")}
    for name, rel in (CACHE, *LATE):
        assert f"files/{name}/{rel}" not in names and left[(name, rel)] == "in-sealed-folder"
    assert not any(path.endswith(dm.SEAL_SUFFIX) for _name, path in left)


class StagingCursor:
    """Answers the staging queries with the given hidden tables, open runs and waiting rows."""

    def __init__(self, runs, rows, hidden=()):
        self.answers = [(True,), (runs, rows)]  # one per single-row query, in order
        self.hidden = list(hidden)              # (schema, table) rows of the row level security query

    def execute(self, query, params=None):
        pass

    def fetchall(self):
        return self.hidden

    def fetchone(self):
        return self.answers.pop(0)


@pytest.mark.parametrize("runs,rows", [(0, 0), (1, 0), (0, 3)], ids=["inactive", "open-run", "waiting-rows"])
def test_a_dump_needs_the_conversion_staging_inactive(runs, rows):
    spec = render.backup_spec()
    assert "sw_meta.import_pending" in spec.exclude_table_data
    check = restore.pg_dump_restore._refuse_active_staging
    if runs or rows:
        with pytest.raises(StoreError, match="staging is active"):
            check(StagingCursor(runs, rows), spec)
    else:
        check(StagingCursor(runs, rows), spec)


def test_staging_rows_hidden_from_the_backup_role_stop_the_dump():
    cursor = StagingCursor(0, 0, hidden=[("sw_meta", "import_pending")])
    with pytest.raises(StoreError, match="not verified inactive"):
        restore.pg_dump_restore._refuse_active_staging(cursor, render.backup_spec())


@pytest.mark.parametrize("mode,raised", [(dm.ENTERPRISE_PG, True), (dm.LEGACY_SPLIT, False)], ids=["converted", "split"])
def test_the_epoch_is_raised_and_recorded_before_the_snapshot(monkeypatch, mode, raised):
    dumper = restore.pg_dump_restore
    source = datastore_epoch.VerifiedTarget(mode, "made-up", None, CUTOVER, 1, 7)
    steps = []  # what happened, in order
    monkeypatch.setattr(dumper, "verify_target", lambda cur, holder=None: (steps.append("verify"), source)[1])
    monkeypatch.setattr(dumper.datastore_epoch, "record_epoch", lambda **kw: steps.append(("raise", kw)))

    class Conn:
        cursor = staticmethod(lambda: contextlib.nullcontext(None))
        rollback = staticmethod(lambda: steps.append("rollback"))

    dumper._raise_before_snapshot(Conn(), None)
    assert steps == ["verify", "rollback"] + ([("raise", {"source": source, "required": True})] if raised else [])


def test_a_first_raise_that_fails_stops_the_dump_with_the_reason(hub, monkeypatch):
    def offline(source):
        raise OSError("offline")

    monkeypatch.setattr(datastore_epoch, "_raise_epoch", offline)
    monkeypatch.setattr(datastore_epoch, "_warning", lambda **kw: None)
    with pytest.raises(StoreError, match="offline.*no dump was made"):
        datastore_epoch.record_epoch(required=True)
    datastore_epoch.record_epoch()      # the raise after a dump keeps the finished dump


@pytest.mark.parametrize("converted", [True, False], ids=["converted", "split"])
def test_the_drill_looks_for_a_converted_hubs_artifacts_in_the_dump(tmp_path, monkeypatch, converted):
    whole, gone = b"first-second", b"not in the dump"
    digest, lost = hashlib.sha256(whole).hexdigest(), hashlib.sha256(gone).hexdigest()
    dumper = restore.pg_dump_restore

    def pg_restore(cmd, **kwargs):
        rows = "".join(f"{digest}\t{seq}\t\\\\x{part.hex()}\t{hashlib.sha256(part).hexdigest()}\n"
                       for seq, part in ((1, whole[6:]), (0, whole[:6])))      # out of order
        head = "COPY production.artifact_chunk (digest, seq, data, chunk_sha256) FROM stdin;\n"
        Path(cmd[cmd.index("--file") + 1]).write_text(head + rows + "\\.\n", encoding="utf-8")
        return dumper.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(dumper, "find_pg_binary", lambda name, preferred_major=None: Path(name))
    monkeypatch.setattr(dumper.subprocess, "run", pg_restore)
    blobs = ((digest, len(whole)), (lost, len(gone)))
    xml = restore.serialize_dump_manifest(replace(manifest(CUTOVER if converted else ""), artifact_blobs=blobs),
                                          tag="enterprise-db")
    got = backup_io.verify_isolated_production_blobs(ET.tostring(xml), tmp_path / "artifacts", tmp_path / "x.dump")
    held = {lost: "missing_blob"} if converted else {digest: "missing_blob", lost: "missing_blob"}
    assert got["verified"] == (1 if converted else 0)
    assert {row["digest"]: row["reason"] for row in got["held"]} == held
