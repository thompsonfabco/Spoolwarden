"""The safety rules of the bound restore on a real PostgreSQL (T08-2, D559): each case fails when its rule is removed.
The file steps, the stopped services and the root account are stand-ins."""
from __future__ import annotations

import contextlib
import json
import os
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, perms
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import datastore_rebind, restore
from spoolwarden.enterprise.store.restore import bound_run, journal as restore_journal
from spoolwarden.plugins.print_management import admission_anchor

pytestmark = pytest.mark.datastore_record      # the epg fixture binds a record of its own

# one saved Weigh Station spool that has not finished, which refuses a restore
_SAVE = ("INSERT INTO inventory.save_intent (installation, producer, save_id, request_digest, dataset_generation, "
         "spool_id, pending_uid) VALUES ('i', 'p', 's', 'd', 1, 7, 'AA')")
# one inventory change still waiting to be sent
_WAITING = ("INSERT INTO ops.inventory_outbox (operation_id, producer, method, path, request_body, request_digest, "
            "dataset_id) VALUES (%s, 'hub', 'POST', '/x', '{}', repeat('a', 64), repeat('b', 64))")
_PIN = "c" * 64      # the certificate digest a Weigh Station was pinned with after the backup
_SUB_KEPT, _SUB_GONE, _SUB_MOVED = "1" * 64, "2" * 64, "3" * 64      # endpoint digests of three subscriptions
# what the Hub holds when the backup is made
_AT_BACKUP = (
    "INSERT INTO identity.app_user (id, username, source, role_id) VALUES "
    "('usr_keep', 'keep', 'local', 'administrator'), ('usr_gone', 'gone', 'local', 'administrator'), "
    "('usr_off', 'off', 'local', 'administrator'), ('usr_down', 'down', 'local', 'administrator')",
    "INSERT INTO identity.credential (id, user_id, type, state) VALUES ('cr_keep', 'usr_keep', 'password', 'active')",
    "INSERT INTO identity.credential_password (credential_id, phc) VALUES ('cr_keep', '$scrypt$ln=15,r=8,p=1$"
    + "A" * 22 + "$" + "A" * 43 + "')",
    "INSERT INTO devices.paired_device (device_id, name, token_hash) VALUES "
    "('gone', 'phone', 'hash-gone'), ('station', 'scale', 'hash-station')",
    "INSERT INTO devices.reader_token (token_id, name, token_sha256, created_at) VALUES ('r2', 'reader', 'sha-r2', 'x')",
    "INSERT INTO devices.reader_token_counter (singleton, next_id) VALUES (true, 3) "
    "ON CONFLICT (singleton) DO UPDATE SET next_id = 3",
    "INSERT INTO devices.connector_client (client_id, metadata) VALUES ('app', '{}')",
    "INSERT INTO devices.connector_token (token_hash, kind, client_id, body) VALUES ('tok', 'access', 'app', '{}')",
    "INSERT INTO devices.pc_sync_binding (session_hash, verified_at) VALUES ('session', now())",
    "INSERT INTO ops.api_client_list (singleton, bind, clients) VALUES (true, '0.0.0.0', "
    """'[{"address": "192.168.1.40", "name": "a", "role": "read-write"}, """
    """{"address": "192.168.1.41", "name": "b", "role": "read-write"}]') """
    "ON CONFLICT (singleton) DO UPDATE SET bind = EXCLUDED.bind, clients = EXCLUDED.clients",
    "INSERT INTO delivery.push_subscription (endpoint_sha256, owner_user_id) VALUES "
    f"('{_SUB_KEPT}', 'usr_keep'), ('{_SUB_GONE}', 'usr_keep'), ('{_SUB_MOVED}', 'usr_gone')",
)
# what the owner does between the backup and the restore
_SINCE = (
    "UPDATE identity.app_user SET active = false WHERE id = 'usr_off'",
    "DELETE FROM identity.app_user WHERE id = 'usr_gone'",
    "UPDATE identity.app_user SET role_id = 'viewer' WHERE id = 'usr_down'",
    "DELETE FROM devices.paired_device WHERE device_id = 'gone'",
    f"""UPDATE devices.paired_device SET body = '{{"fp": "{_PIN}", "port": 8443}}' WHERE device_id = 'station'""",
    "DELETE FROM devices.reader_token",
    "UPDATE devices.reader_token_counter SET next_id = 9",
    "DELETE FROM devices.connector_token",
    "DELETE FROM devices.connector_client",
    "DELETE FROM devices.pc_sync_binding",
    "UPDATE ops.api_client_list SET bind = NULL, clients = "
    """'[{"address": "192.168.1.41", "name": "b", "role": "read"}]'""",
    f"DELETE FROM delivery.push_subscription WHERE endpoint_sha256 = '{_SUB_GONE}'",
    f"UPDATE delivery.push_subscription SET owner_user_id = 'usr_keep' WHERE endpoint_sha256 = '{_SUB_MOVED}'",
)


@pytest.fixture
def hub(epg, tmp_path, monkeypatch):
    """A bound Hub, its backup taken, then changed as `_SINCE` says."""
    psycopg = pytest.importorskip("psycopg")

    def raw(name, autocommit, user="postgres"):
        return psycopg.connect(epg.cluster.conninfo(dbname=name, user=user), autocommit=autocommit)

    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(admission_anchor, "_trusted_owner", os.geteuid)
    monkeypatch.setattr(perms, "apply", lambda name, fd, *a, **k: os.fchmod(fd, 0o640))
    config.paths().etc.mkdir(parents=True, exist_ok=True)
    config.paths().etc.chmod(0o755)
    monkeypatch.setattr(bound_run, "_services_stopped", lambda: None)
    for step in ("prepare", "apply", "finish", "undo"):
        monkeypatch.setattr(bound_run.files, step, lambda *a, **k: None)
    monkeypatch.setattr(datastore_rebind, "_connect", lambda name: raw(name, False, "sw_owner"))
    monkeypatch.setattr(datastore_rebind, "conninfo",
                        SimpleNamespace(load_config=lambda *a, **k: SimpleNamespace(dbname=epg.dbname)))

    def run(*statements):
        with epg.connect() as su:
            for statement in statements:
                su.execute(statement)

    def read(query):
        with contextlib.closing(raw(epg.dbname, True)) as conn:
            return conn.execute(query).fetchall()

    run("DELETE FROM sw_meta.import_pending",
        r"UPDATE ops.schema_migration SET name = regexp_replace(name, '^\d+_(.*)\.sql$', '\1')", *_AT_BACKUP)
    manifest = restore.pg_dump_restore.dump_to_file(tmp_path / "d.dump")
    run("DELETE FROM inventory.save_intent", *_SINCE)
    work = tmp_path / "work"      # the restore's work folder
    work.mkdir()
    yield SimpleNamespace(run=run, read=read, start=lambda **how: bound_run.start(
        raw, tmp_path / "d.dump", manifest, work, **how))
    with contextlib.closing(raw("postgres", True)) as admin:
        for suffix in ("_restore", "_before_restore"):
            admin.execute(f'DROP DATABASE IF EXISTS "{epg.dbname}{suffix}" WITH (FORCE)')


def _devices(hub) -> list[str]:
    return [row[0] for row in hub.read("SELECT device_id FROM devices.paired_device ORDER BY 1")]


def _counter(hub) -> int:
    return hub.read("SELECT next_id FROM devices.reader_token_counter")[0][0]


def _client_list(hub) -> tuple:
    bind, clients = hub.read("SELECT bind, clients::text FROM ops.api_client_list")[0]
    return bind, {client["address"]: client["role"] for client in json.loads(clients)}


def _subscriptions(hub) -> set[str]:
    return {row[0] for row in hub.read("SELECT endpoint_sha256 FROM delivery.push_subscription")}


def _refused(hub, code: str) -> str:
    """The restore refuses with `code` and leaves the Hub's database in place."""
    with pytest.raises(restore_journal.Refused) as refused:
        hub.start()
    assert refused.value.code == code and restore_journal.load() is None
    assert _counter(hub) == 9      # the live database, not the backup's
    return refused.value.message


def test_removed_devices_and_tokens_stay_removed(hub):
    hub.start()
    assert _devices(hub) == ["station"]
    for table in ("reader_token", "connector_client", "connector_token", "pc_sync_binding"):
        assert hub.read(f"SELECT count(*) FROM devices.{table}") == [(0,)], table


def test_accounts_are_never_wider(hub):
    hub.start()
    users = {row[0]: (row[1], row[2]) for row in hub.read("SELECT id, active, role_id FROM identity.app_user")}
    assert "usr_gone" not in users and not users.get("usr_off", (False,))[0]
    assert users["usr_down"][1] == "viewer" and users["usr_keep"] == (True, "administrator")


def test_the_client_list_is_not_wider(hub):
    hub.start()
    assert _client_list(hub) == (None, {"192.168.1.41": "read"})


def test_a_reader_number_is_not_given_again(hub):
    hub.start()
    assert _counter(hub) == 9


def test_removed_push_subscriptions_stay_removed(hub):
    hub.start()
    assert _subscriptions(hub) == {_SUB_KEPT}


def test_a_weigh_station_keeps_its_pin(hub):
    hub.start()
    assert hub.read("SELECT body->>'fp', body->>'port' FROM devices.paired_device WHERE device_id = 'station'") \
        == [(_PIN, "8443")]


def test_a_pending_save_refuses(hub):
    hub.run(_SAVE)
    _refused(hub, "saves")


def test_waiting_inventory_changes_refuse_and_are_counted(hub):
    hub.run(_WAITING.replace("%s", "'one'"), _WAITING.replace("%s", "'two'"))
    assert _refused(hub, "outbox").startswith("2 inventory change(s)")


def _during_the_load(monkeypatch, hub, statement: str) -> None:
    load = bound_run.restore_load.load      # the real load, followed by a change on the live Hub

    def changing(*args, **kwargs):
        load(*args, **kwargs)
        hub.run(statement)

    monkeypatch.setattr(bound_run.restore_load, "load", changing)


def test_a_device_removed_while_loading_stops_the_swap(hub, monkeypatch):
    _during_the_load(monkeypatch, hub, "DELETE FROM devices.paired_device WHERE device_id = 'station'")
    _refused(hub, "changed")


def test_a_save_begun_while_loading_stops_the_swap(hub, monkeypatch):
    _during_the_load(monkeypatch, hub, _SAVE)      # only the second admission reads the saves
    _refused(hub, "saves")


def test_disaster_brings_lists_back_and_still_reuses_no_reader_number(hub):
    hub.run(_WAITING.replace("%s", "'one'"))
    lines = "\n".join(hub.start(disaster=True))
    assert _counter(hub) == 1009      # above the live 9, plus the gap
    assert _client_list(hub) == ("0.0.0.0", {"192.168.1.40": "read-write", "192.168.1.41": "read-write"})
    assert _subscriptions(hub) == {_SUB_KEPT, _SUB_GONE, _SUB_MOVED}
    assert "client list" in lines and "notification subscriptions" in lines
    assert "waiting to be sent: 1." in lines
