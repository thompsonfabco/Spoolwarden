"""The safety rules of the bound restore on a real PostgreSQL (T08-2, D559): each case fails when its rule is removed.
The file steps, the stopped services and the root account are stand-ins."""
from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import random
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, inventory_api_clients, perms
from spoolwarden.enterprise import policy as policy_mod
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import datastore_rebind, restore
from spoolwarden.enterprise.store.restore import bound_live, bound_run, command, files, journal as restore_journal
from spoolwarden.enterprise.store.restore import target
from spoolwarden.plugins.print_management import admission_anchor

pytestmark = pytest.mark.datastore_record      # the epg fixture binds a record of its own
posix_only = pytest.mark.skipif(os.name == "nt", reason="needs os.geteuid: the Hub fixture names the test account as the trusted owner")    # the cases on the `hub` fixture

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

    # rows the epg fixture holds already, which would refuse the restore or blur what comes back
    run("DELETE FROM sw_meta.import_pending", "DELETE FROM ops.inventory_outbox",
        "DELETE FROM delivery.push_subscription", "DELETE FROM devices.paired_device WHERE device_id = 'dev1'",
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


@posix_only
def test_removed_devices_and_tokens_stay_removed(hub):
    hub.start()
    assert _devices(hub) == ["station"]
    for table in ("reader_token", "connector_client", "connector_token", "pc_sync_binding"):
        assert hub.read(f"SELECT count(*) FROM devices.{table}") == [(0,)], table


@posix_only
def test_accounts_are_never_wider(hub):
    hub.start()
    users = {row[0]: (row[1], row[2]) for row in hub.read("SELECT id, active, role_id FROM identity.app_user")}
    assert "usr_gone" not in users and not users.get("usr_off", (False,))[0]
    assert users["usr_down"][1] == "viewer" and users["usr_keep"] == (True, "administrator")


@posix_only
def test_the_client_list_is_not_wider(hub):
    hub.start()
    assert _client_list(hub) == (None, {"192.168.1.41": "read"})


@posix_only
def test_a_reader_number_is_not_given_again(hub):
    hub.start()
    assert _counter(hub) == 9


@posix_only
def test_removed_push_subscriptions_stay_removed(hub):
    hub.start()
    assert _subscriptions(hub) == {_SUB_KEPT}


@posix_only
def test_a_weigh_station_keeps_its_pin(hub):
    hub.start()
    assert hub.read("SELECT body->>'fp', body->>'port' FROM devices.paired_device WHERE device_id = 'station'") \
        == [(_PIN, "8443")]


@posix_only
def test_a_pending_save_refuses(hub):
    hub.run(_SAVE)
    _refused(hub, "saves")


@posix_only
def test_waiting_inventory_changes_refuse_and_are_counted(hub):
    hub.run(_WAITING.replace("%s", "'one'"), _WAITING.replace("%s", "'two'"))
    assert _refused(hub, "outbox").startswith("2 inventory change(s)")


def _during_the_load(monkeypatch, hub, statement: str) -> None:
    load = bound_run.restore_load.load      # the real load, followed by a change on the live Hub

    def changing(*args, **kwargs):
        load(*args, **kwargs)
        hub.run(statement)

    monkeypatch.setattr(bound_run.restore_load, "load", changing)


@posix_only
def test_a_device_removed_while_loading_stops_the_swap(hub, monkeypatch):
    _during_the_load(monkeypatch, hub, "DELETE FROM devices.paired_device WHERE device_id = 'station'")
    _refused(hub, "changed")


@posix_only
def test_a_save_begun_while_loading_stops_the_swap(hub, monkeypatch):
    _during_the_load(monkeypatch, hub, _SAVE)      # only the second admission reads the saves
    _refused(hub, "saves")


@posix_only
def test_disaster_brings_lists_back_and_still_reuses_no_reader_number(hub):
    hub.run(_WAITING.replace("%s", "'one'"))
    lines = "\n".join(hub.start(disaster=True))
    assert _counter(hub) == 1009      # above the live 9, plus the gap
    assert _client_list(hub) == ("0.0.0.0", {"192.168.1.40": "read-write", "192.168.1.41": "read-write"})
    assert _subscriptions(hub) == {_SUB_KEPT, _SUB_GONE, _SUB_MOVED}
    assert "client list" in lines and "notification subscriptions" in lines
    assert "waiting to be sent: 1." in lines


# ---------------------------------------------------------------- the client list, by what each address may do

def _entries(*pairs: tuple[str, str]) -> str:
    return json.dumps([{"address": address, "name": "n", "role": role} for address, role in pairs])


def _store_list(entries: str) -> str:
    return f"UPDATE ops.api_client_list SET bind = NULL, clients = '{entries}'"


def _backup_holds(monkeypatch, hub, *statements: str) -> None:
    """Change the loaded scratch database before the rules run, as if the backup had held it."""
    real = bound_run.bound_live.apply       # the rules themselves

    def apply(conn, *args):
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
        return real(conn, *args)

    monkeypatch.setattr(bound_run.bound_live, "apply", apply)


def _rights(hub, *peers: str) -> dict:
    """What the restored list lets each peer do: (by its network, by an entry for exactly it)."""
    bind, clients = hub.read("SELECT bind, clients::text FROM ops.api_client_list")[0]
    listed = inventory_api_clients.ClientList(bind, tuple(inventory_api_clients.Client(**c)
                                                         for c in json.loads(clients)))
    return {peer: (listed.role_for(peer), listed.exact_role(peer)) for peer in peers}


_R, _W = "read", "read-write"     # the two roles


@posix_only
@pytest.mark.parametrize("backup, live, expected", [
    pytest.param([("192.168.1.0/24", _W)], [("192.168.1.0/24", _W), ("192.168.1.40", _R)],
                 {"192.168.1.40": (_R, _R), "192.168.1.41": (_W, None)}, id="narrower-live-inside-wider"),
    pytest.param([("192.168.1.0/28", _R)], [("192.168.1.0/24", _W)],
                 {"192.168.1.5": (_R, None), "192.168.1.200": (None, None)}, id="wider-live-around-narrower"),
    pytest.param([("192.168.1.40", _W)], [("192.168.1.0/24", _W)],
                 {"192.168.1.40": (_R, _R), "192.168.1.41": (None, None)}, id="no-printer-write-the-live-hub-had-not"),
    pytest.param([("192.168.0.0/16", _W)], [("192.168.0.0/16", _W), ("192.168.1.0/24", _R), ("192.168.1.40", _W)],
                 {"192.168.1.40": (_R, _R), "192.168.1.41": (_R, None), "192.168.2.1": (_W, None)},
                 id="three-deep-live"),
    pytest.param([("192.168.0.0/16", _W), ("192.168.1.0/24", _R), ("192.168.1.40", _W)],
                 [("192.168.0.0/16", _R), ("192.168.1.0/24", _W), ("192.168.1.40", _W)],
                 {"192.168.1.40": (_W, _W), "192.168.1.41": (_R, None), "192.168.2.1": (_R, None)},
                 id="three-deep-both"),
    pytest.param([("192.168.1.0/24", _R), ("192.168.1.40", _W)], [("192.168.1.0/24", _W)],
                 {"192.168.1.40": (_R, _R), "192.168.1.41": (_R, None)}, id="entry-removed-inside-a-network"),
    pytest.param([("192.168.1.40", _W), ("192.168.1.41", _W)], [("192.168.1.41", _W)],
                 {"192.168.1.40": (None, None), "192.168.1.41": (_W, _W)}, id="entry-removed"),
    pytest.param([("192.168.1.0/24", _W)], [("192.168.1.0/24", _W), ("192.168.1.40", _W)],
                 {"192.168.1.40": (_W, None)}, id="exact-added-live-keeps-write"),
    pytest.param([("192.168.1.0/24", _W), ("192.168.1.40", _W)], [("192.168.1.0/24", _W)],
                 {"192.168.1.40": (_W, None)}, id="exact-removed-live-keeps-write"),
])
def test_no_address_does_more_than_before_or_than_the_backup_allowed(hub, monkeypatch, backup, live, expected):
    _backup_holds(monkeypatch, hub, _store_list(_entries(*backup)))
    hub.run(_store_list(_entries(*live)))
    hub.start()
    assert _rights(hub, *expected) == expected


@posix_only
@pytest.mark.parametrize("damaged", [
    '[{"x": 1}]', '["a"]', '[1]', _entries(("192.168.1.40", "admin")), _entries(("fd00::1", _W)),
    _entries(("::ffff:192.168.1.40", _R)), _entries(("192.168.1.1/24", _R)),
])
def test_a_damaged_live_client_list_refuses(hub, damaged):
    hub.run(_store_list(damaged))
    assert "client list of this Hub is damaged" in _refused(hub, "clients")


@posix_only
def test_an_ipv6_entry_in_the_backup_refuses(hub, monkeypatch):
    _backup_holds(monkeypatch, hub, _store_list(_entries(("fd00::/64", _W))))
    assert "client list of the backup is damaged" in _refused(hub, "clients")


# ---------------------------------------------------------------- certificate pins, device roles, the reader counter

_PINS = "SELECT kind, key, fingerprint FROM devices.endpoint_pin WHERE key LIKE 'pin-%' ORDER BY 1, 2"   # ours only
_BACKUP_PIN = "INSERT INTO devices.endpoint_pin (kind, key, fingerprint) VALUES ('tag', 'pin-1', 'old')"  # in the dump
_LIVE_PINS = (                                    # what the live Hub has pinned since
    "INSERT INTO devices.endpoint_pin (kind, key, fingerprint) VALUES ('tag', 'pin-1', 'new'), "
    "('reader', 'pin-2', 'late')")


@posix_only
def test_certificate_pins_keep_the_live_value(hub, monkeypatch):
    _backup_holds(monkeypatch, hub, _BACKUP_PIN)
    hub.run(_LIVE_PINS)
    hub.start()
    assert hub.read(_PINS) == [("reader", "pin-2", "late"), ("tag", "pin-1", "new")]


@posix_only
def test_disaster_brings_certificate_pins_back_and_says_to_check_them(hub, monkeypatch):
    _backup_holds(monkeypatch, hub, _BACKUP_PIN)
    hub.run(_LIVE_PINS)
    lines = "\n".join(hub.start(disaster=True))
    assert hub.read(_PINS) == [("tag", "pin-1", "old")]
    assert "Certificate pins" in lines and "check them" in lines
    assert "Certificate pins" in files.NEW_MACHINE_LINE      # the new machine's confirmation and closing text


@posix_only
def test_a_device_keeps_the_live_role_scope_and_name(hub):
    hub.run("UPDATE devices.paired_device SET role = 'viewer', scope = 'station', name = 'station' "
            "WHERE device_id = 'station'")
    hub.start()
    assert hub.read("SELECT role, scope, name FROM devices.paired_device WHERE device_id = 'station'") \
        == [("viewer", "station", "station")]


@posix_only
@pytest.mark.parametrize("statement", [
    "UPDATE devices.paired_device SET role = 'web' WHERE device_id = 'station'",
    "UPDATE devices.paired_device SET scope = 'pc-sync' WHERE device_id = 'station'",
    "INSERT INTO devices.endpoint_pin (kind, key, fingerprint) VALUES ('tag', 'pin-3', 'x')",
])
def test_a_change_of_rights_or_pins_while_loading_stops_the_swap(hub, monkeypatch, statement):
    _during_the_load(monkeypatch, hub, statement)
    _refused(hub, "changed")


@posix_only
@pytest.mark.parametrize("next_id, disaster", [(2147483647, False), (1000000, False), (999999, True),
                                               (2147483000, True)])
def test_a_counter_that_leaves_no_reader_number_refuses(hub, next_id, disaster):
    hub.run(f"UPDATE devices.reader_token_counter SET next_id = {next_id}")
    with pytest.raises(restore_journal.Refused) as refused:
        hub.start(disaster=disaster)
    assert refused.value.code == "counter" and restore_journal.load() is None
    assert _counter(hub) == next_id and _devices(hub) == ["station"]     # the live database, not the backup's


@posix_only
def test_the_last_reader_number_is_still_allowed(hub):
    hub.run("UPDATE devices.reader_token_counter SET next_id = 999999")
    hub.start()
    assert _counter(hub) == 999999


# ---------------------------------------------------------------- what is carried over, and what is said

@posix_only
def test_the_sealed_secret_of_a_removed_subscription_goes(hub, monkeypatch):
    values = ", ".join(f"('O16', '{key}', 'enc:v1:AAAA', 'p')" for key in (_SUB_KEPT, _SUB_GONE))
    _backup_holds(monkeypatch, hub,
                  f"INSERT INTO ops.sealed_secret (store, key, value_enc, updated_by) VALUES {values}")
    monkeypatch.setattr(bound_run.key_check, "check_key_opens", lambda *a, **k: None)     # the values are stand-ins
    hub.start()
    assert hub.read("SELECT key FROM ops.sealed_secret WHERE store = 'O16'") == [(_SUB_KEPT,)]


@posix_only
def test_a_pairing_code_used_since_the_backup_stays_used(hub):
    hub.run(f"INSERT INTO devices.pairing_spent_code (code_hmac, spent_at) VALUES ('{'d' * 64}', now())")
    hub.start()
    assert ("d" * 64,) in hub.read("SELECT code_hmac FROM devices.pairing_spent_code")


@posix_only
def test_a_connector_token_used_since_the_backup_stays_used(hub):
    hub.run("INSERT INTO devices.connector_token (token_hash, kind, client_id, body) "
            "VALUES ('spent', 'used', 'app', '{}')")
    hub.start()
    assert hub.read("SELECT token_hash, kind FROM devices.connector_token") == [("spent", "used")]


def _backup_found() -> SimpleNamespace:
    return SimpleNamespace(host="", created="now", kit="0.0.0", summary=lambda: {"files": 1})


def test_a_disaster_confirmation_names_the_lists_and_the_waiting_changes():
    said: list[str] = []      # every line shown before the question
    command._confirmed(SimpleNamespace(), _backup_found(), yes=True, lost=False, disaster=True,
                       ask=lambda _prompt: "no", out=said.append)
    shown = "\n".join(said)
    assert "paired devices" in shown and "inventory client list" in shown
    assert "notification subscriptions" in shown and "waiting to be sent are not sent" in shown


def test_a_new_machine_confirmation_says_what_comes_back(monkeypatch, tmp_path):
    for owner, name, value in (
            (command.demo, "is_on", lambda: False), (command, "database_hub", lambda: True),
            (command.policy, "_scratch_parent", lambda: tmp_path), (command.leftovers, "remove", lambda: None),
            (command.restore_flow, "_take_job_password", lambda _path: None),
            (command.restore_flow, "_copy_in", lambda _source, target: target.write_bytes(b"x") and target),
            (command.bio, "is_encrypted", lambda _path: False),
            (command.verifier, "verify", lambda _path, **_kw: SimpleNamespace(**{**vars(_backup_found()), "host": "oldbox"})),
            (command.verifier, "refusal", lambda _found: ""), (command, "_manifest", lambda _found: SimpleNamespace()),
            (command, "_require_open", lambda: None),
            (command.bio, "open_zip", lambda _path: contextlib.nullcontext()),
            (command.bio, "extract_member", lambda *_a: None), (command.key_check, "check_key", lambda _m: None),
            (command.dm, "read_mode", lambda: SimpleNamespace(mode=dm.LEGACY_SPLIT)),
            (command, "_certificate_lines", lambda: []),
            (command.conninfo, "load_config", lambda: SimpleNamespace(mode="local"))):
        monkeypatch.setattr(owner, name, value)
    said: list[str] = []      # every line shown before the question
    command.restore(tmp_path / "in.zip", yes=False, ask=lambda _prompt: "no", out=said.append)
    assert files.NEW_MACHINE_LINE in said and said[-1] == "Nothing changed."
    assert command.restore_flow.OLD_HUB_LINE in said and "off" in command.restore_flow.OLD_HUB_LINE      # said before the answer is taken


# ---------------------------------------------------------------- lists at random, sync bindings, claims, the limit

_RANK = {None: 0, _R: 1, _W: 2}      # roles by how much they let an address do


def _random_entry(rng: random.Random) -> str:
    """An address or network out of a small space, so that two lists overlap often."""
    if rng.random() < .4:
        return f"192.168.{rng.choice((1, 2))}.{rng.randrange(16)}" + ("/32" if rng.random() < .15 else "")
    base = rng.choice(("192.168.1.0", "192.168.1.8", "192.168.2.0", "192.168.0.0"))
    return str(ipaddress.ip_network(f"{base}/{rng.choice((16, 23, 24, 28, 29, 31))}", strict=False))


def _random_list(rng: random.Random, start: tuple = ()) -> tuple:
    out = {c.address: c for c in start if rng.random() < .7}      # address to entry
    for address in [_random_entry(rng) for _ in range(rng.randrange(8))] + [a for a in out if rng.random() < .3]:
        out[address] = inventory_api_clients.Client(address, "n", rng.choice((_R, _W)))
    return tuple(rng.sample(list(out.values()), len(out)))


def test_random_list_pairs_give_no_more_and_keep_what_networks_of_both_gave():
    rng = random.Random(591)
    listed = inventory_api_clients.ClientList
    for _ in range(4000):
        backup = listed(None, _random_list(rng))
        live = listed(None, _random_list(rng, backup.clients if rng.random() < .7 else ()))
        after = listed(None, tuple(bound_live._narrower_of(backup, live)))
        # each list without its exact entries: what it lets an ordinary tool do where no printer write is involved
        nets = [listed(None, tuple(c for c in x.clients if c.network.prefixlen < 32)) for x in (backup, live)]
        peers = {str(ip) for x in (backup, live) for c in x.clients
                 for ip in (c.network[0], c.network[-1], c.network[0] - 1, c.network[-1] + 1,
                            c.network[rng.randrange(c.network.num_addresses)])}
        for peer in peers:
            may, was = after.role_for(peer), (backup.role_for(peer), live.role_for(peer))
            seen = (backup.clients, live.clients, peer)
            assert _RANK[may] <= min(_RANK[r] for r in was), seen
            if after.exact_role(peer) == _W:
                assert (backup.exact_role(peer), live.exact_role(peer)) == (_W, _W), seen
            # read-write that both gave is lost only where keeping it would take a new exact (printer) entry
            if was == (_W, _W) and may != _W:
                assert [x.role_for(peer) for x in nets] != [_W, _W], seen


_BOUND = ("INSERT INTO devices.pc_sync_binding (session_hash, device_id, verified_at) "
          "VALUES ('copied', 'station', now())")      # a sync binding with its device, as the backup holds it
_UNBIND = "UPDATE devices.pc_sync_binding SET device_id = NULL"      # a session shown with two devices
_UNCLAIMED = ("UPDATE devices.paired_device SET paired_at = NULL, claimed_at = NULL, "
              "expires_at = now() - interval '1 hour' WHERE device_id = 'station'")      # link shown, never used
_CLAIM = "UPDATE devices.paired_device SET paired_at = now(), claimed_at = now() WHERE device_id = 'station'"      # the link's first use since


@posix_only
def test_a_binding_that_lost_its_device_does_not_get_it_back(hub, monkeypatch):
    _backup_holds(monkeypatch, hub, _BOUND)
    hub.run(_BOUND.replace("'station'", "NULL"))
    hub.start()
    assert hub.read("SELECT session_hash, device_id FROM devices.pc_sync_binding") == [("copied", None)]


@posix_only
def test_a_binding_changed_while_loading_stops_the_swap(hub, monkeypatch):
    hub.run(_BOUND)
    _during_the_load(monkeypatch, hub, _UNBIND)
    _refused(hub, "changed")


@posix_only
def test_a_device_claimed_since_the_backup_stays_claimed(hub, monkeypatch):
    _backup_holds(monkeypatch, hub, _UNCLAIMED)
    hub.run(_CLAIM)
    query = "SELECT paired_at, claimed_at, expires_at FROM devices.paired_device WHERE device_id = 'station'"
    live = hub.read(query)
    hub.start()
    assert hub.read(query) == live and live[0][1] is not None


@posix_only
def test_a_claim_made_while_loading_stops_the_swap(hub, monkeypatch):
    hub.run(_UNCLAIMED)
    _during_the_load(monkeypatch, hub, _CLAIM)
    _refused(hub, "changed")


@posix_only
@pytest.mark.parametrize("extra, refused", [(31, False), (32, True)])      # 64 and 65 entries together
def test_more_than_64_entries_together_refuse(hub, monkeypatch, extra, refused):
    wide = ("192.168.0.0/16", _W)
    _backup_holds(monkeypatch, hub, _store_list(_entries(wide, *((f"192.168.1.{i}", _R) for i in range(32)))))
    hub.run(_store_list(_entries(wide, *((f"192.168.1.{100 + i}", _R) for i in range(extra)))))
    before = _client_list(hub)
    if refused:
        assert "more than 64 entries" in _refused(hub, "clients")
        assert _client_list(hub) == before
    else:
        hub.start()
        assert len(_client_list(hub)[1]) == 64


@posix_only
def test_a_new_machine_sends_nothing_and_the_database_says_so(hub, epg, tmp_path):
    """Finding 4: committed, so read here by another connection."""
    psycopg = pytest.importorskip("psycopg")
    hub.run(_WAITING.replace("%s", "'one'"))
    with psycopg.connect(epg.cluster.conninfo(dbname=epg.dbname, user="postgres")) as conn:
        with conn.transaction(), conn.cursor() as cur:
            tx = SimpleNamespace(cur=cur)
            policy = policy_mod.load_policy(tx=tx, apply_break_glass=False)
            policy["toggles"].update(siem_forwarding=True, acme_enabled=True)
            policy_mod.save_policy(policy, actor_type="cli", actor_id="test", actor_name="test", reason="on", tx=tx)
        told = target.make_inert(conn, tmp_path, new_machine=True)
    assert told.unsent == 1 and set(told.outward) == {"siem_forwarding", "acme_enabled"}
    assert hub.read("SELECT count(*) FROM ops.inventory_outbox WHERE not_sent_at IS NULL") == [(0,)]
    with psycopg.connect(epg.cluster.conninfo(dbname=epg.dbname, user="postgres")) as conn, conn.cursor() as cur:
        toggles = policy_mod.load_policy(tx=SimpleNamespace(cur=cur), apply_break_glass=False)["toggles"]
    assert not toggles["siem_forwarding"] and not toggles["acme_enabled"]
