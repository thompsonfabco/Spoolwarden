"""`enterprise key-start-anew` (D785): a Hub whose master key is lost for good gets a new one. What was sealed is set
aside, kept for the old key, and read as not stored; nothing else changes; a run that was cut off is run again."""
import builtins
import os
from types import SimpleNamespace

import pytest

from spoolwarden import apply, cli_credentials, datastore_mode, output, status
from spoolwarden.cli import enterprise_key_anew, enterprise_ops
from spoolwarden.enterprise import acme_client, key_anew, policy, secrets_store, users
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store import reverse_export_files
from spoolwarden.enterprise.store.repos import connector, forms, intake_state_c, webhook_outbox
from spoolwarden.enterprise.store.repos import policy as policy_repo
from spoolwarden.enterprise.store.repos import secrets as secrets_repo
from test_enterprise_root_proof_and_files import enterprise_env as _enterprise_env  # noqa: F401 - a Hub with a database

enterprise_env = _enterprise_env    # the fixture, under its own name
CONFIG = sorted(secrets_store.CONFIG_SECRET_NAMES)      # the sign-in and integration secrets
STORES = ("O16", "O17", "O20", "O42", "S04", "S08", "S09", "S26", "C15", "C29")      # stores of ops.sealed_secret
PLAIN = "value-of-"     # how every stored value in these tests begins; none may be printed


# the program counts no set-aside value on Windows (key_anew._count_set_aside): the Windows Hub never runs Enterprise
linux = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub has no Enterprise database, so no such row")


@pytest.fixture
def hub(enterprise_env, monkeypatch):
    """Root on a Hub with one sealed value of every kind, a terminal that types the word, and the events kept."""
    monkeypatch.setattr(secrets_store, "_is_root", lambda: True)
    monkeypatch.setattr(output, "terminal", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda prompt="": enterprise_key_anew.WORD)
    events = []     # the data of each event queued
    queue = enterprise_ops._queue_enterprise_event

    def kept(tx, kind, data):
        events.append(data)
        queue(tx, kind, data)
    monkeypatch.setattr(enterprise_ops, "_queue_enterprise_event", kept)
    for name in CONFIG:
        users.set_secret(name, PLAIN + name)
    with get_store("helper").write.helper() as tx:
        for store in STORES:
            forms.Sealed(store).put(tx, "main", PLAIN + store, actor="test")
    acme_client._store_account_key(PLAIN + "acme", directory_url="https://ca.example", account_url="")
    return SimpleNamespace(events=events, old=secrets_store._load_or_create_kek(create=False))


def _lose() -> None:
    secrets_store._master_key_path().unlink()


def _values() -> dict[str, str]:
    """{name bound into the value: the value as stored}."""
    with get_store("helper").write.helper() as tx:
        return {row.name: row.value for row in key_anew.rows(tx.cur)}


def _read(store: str) -> str | None:
    with get_store("helper").write.helper() as tx:
        return forms.Sealed(store).get(tx, "main")


def _config(name: str) -> str | None:
    with get_store("helper").write.helper() as tx:
        return secrets_repo.get_config_secret(tx, name)


def _run() -> int:
    return enterprise_key_anew.start_anew(SimpleNamespace())


def test_every_stored_kind_is_listed_and_set_aside_and_reads_as_not_stored(hub, capsys):
    assert set(STORES) | set(CONFIG) | {"acme"} == set(key_anew.KINDS)
    before = _values()
    _lose()
    assert _run() == 0
    out = " ".join(capsys.readouterr().out.split())      # as printed, without the line wrapping
    for what, todo in key_anew.KINDS.values():
        assert what in out and todo in out
    assert PLAIN not in out and not any(v[len("enc:v1:"):] in out for v in before.values())
    after = _values()
    assert after == {name: secrets_store.put_aside(value) for name, value in before.items()}
    assert secrets_store._load_or_create_kek(create=False) != hub.old
    assert all(_read(store) is None for store in STORES) and all(_config(name) is None for name in CONFIG)
    assert users.get_secret("ldap_bind_pw") in ("", None)
    with get_store("helper").write.helper() as tx:
        assert not intake_state_c.has_secret(tx, "S08") and intake_state_c.secret(tx, "S08") is None
    assert hub.events == [{"setting": "master_key", "state": "started_anew", "changes": f"set aside: {len(before)}"}]


def test_what_was_set_aside_stops_no_rotation_and_no_restore_check(hub):
    _lose()
    assert _run() == 0
    users.set_secret("ldap_bind_pw", "entered again")
    with get_store("helper").write.helper() as tx:
        values, sealed = secrets_repo.list_encrypted(tx), secrets_repo.sealed_names(tx)
    assert secrets_store.count_unopened(values, sealed) == 0
    aside = {n: v for n, v in _values().items() if secrets_store.set_aside(v)}
    secrets_store.rotate_all_secrets()
    assert {n: v for n, v in _values().items() if secrets_store.set_aside(v)} == aside
    assert secrets_store.get_config_secret("ldap_bind_pw") == "entered again"


@linux
def test_status_says_how_many_wait_and_stops_when_they_are_entered_again(hub):
    assert key_anew.status_rows() == []
    _lose()
    assert _run() == 0
    # without the certificate account, which the Hub makes again, and the push and connector rows, never entered again
    count = len(CONFIG) + len(STORES) - len({"O16", "O17", "C29"})
    (row,) = key_anew.status_rows()
    assert str(count) in row["text"] and "Enter them again" in row["text"] and "key-import" in row["fix"]
    users.set_secret("ldap_bind_pw", "entered again")
    assert str(count - 1) in key_anew.status_rows()[0]["text"]


def test_webhook_rules_without_their_key_are_switched_off_and_stop_being_counted(hub, monkeypatch, capsys):
    with get_store("helper").write.helper() as tx:
        for rid, enabled in (("live", True), ("old", False)):
            webhook_outbox.save_rule(tx, {"id": rid, "version": 1, "url": "https://example.test/hook", "private_ip": None,
                                          "kinds": ["print.failed"], "enabled": enabled, "enterprise": False,
                                          "issuer": None}, PLAIN + rid, actor="test")
        webhook_outbox.add_delivery(tx, {"id": "d1", "rule": "live", "version": 1, "event_id": 1,
                                         "kind": "print.failed", "stamp": "2026-11-01T00:00:00Z", "fingerprint": "f"})
    _lose()
    assert _run() == 0
    assert "webhook rules" in " ".join(capsys.readouterr().out.split())
    assert hub.events[0]["changes"].endswith("; webhook rules off: 1")
    with get_store("helper").write.helper() as tx:
        rules, deliveries = webhook_outbox.listing(tx)
    assert [r["enabled"] for r in rules] == [False, False]
    assert [d["state"] for d in deliveries] == ["revoked"]
    # the two switched-off rules are not counted; the fixture's O20 value, which no rule owns, still is
    count = len(CONFIG) + len(STORES) - len({"O16", "O17", "C29"})
    assert f": {count}." in key_anew.status_rows()[0]["text"]
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)    # and as root, which reads with the helper
    assert key_anew._count()[0] == count


def test_a_sign_in_provider_without_its_secret_is_switched_off_and_nothing_else(hub, capsys):
    with get_store("helper").write.helper() as tx:
        policy_repo.lock_saves(tx)
        pol = policy.load_policy(tx=tx, apply_break_glass=False)
        pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "ldap_sso": True})
        policy.save_policy(pol, tx=tx)
    _lose()
    assert _run() == 0
    after = policy.load_policy(apply_break_glass=False)["toggles"]
    assert not after["ldap_sso"] and after["multiuser_login"] and after["local_accounts"]
    assert "create-admin" in capsys.readouterr().out       # this Hub has no local administrator


def test_a_connector_whose_secret_is_set_aside_has_to_connect_again(hub):
    with get_store("helper").write.helper() as tx:
        connector.CLIENTS.put(tx, {"client_id": "main", "metadata": {"client_id": "main"}})
    _lose()
    assert _run() == 0
    with get_store("helper").write.helper() as tx:
        assert connector.state(tx)["clients"] == {}
        assert [r["client_id"] for r in connector.CLIENTS.rows(tx)] == ["main"]      # kept for the old key


def test_the_old_key_found_later_opens_everything_and_keeps_what_was_entered_since(hub):
    _lose()
    assert _run() == 0
    users.set_secret("ldap_bind_pw", "entered again")
    with get_store("helper").write.helper() as tx:
        forms.Sealed("S08").put(tx, "main", "new code", actor="test")
    secrets_store.install_kek(hub.old)
    assert secrets_store._load_or_create_kek(create=False) == hub.old
    assert not any(secrets_store.set_aside(v) for v in _values().values())
    assert secrets_store.get_config_secret("ldap_bind_pw") == "entered again" and _read("S08") == "new code"
    assert _read("S04") == PLAIN + "S04" and secrets_store.get_config_secret("ca_bundle") == PLAIN + "ca_bundle"


def test_an_import_cut_off_before_the_key_is_written_is_run_again(hub, monkeypatch):
    _lose()
    assert _run() == 0
    users.set_secret("ldap_bind_pw", "entered again")
    with monkeypatch.context() as cut:
        cut.setattr(secrets_store, "_write_root_file", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            secrets_store.install_kek(hub.old)
    secrets_store.install_kek(hub.old)
    assert secrets_store.get_config_secret("ldap_bind_pw") == "entered again" and _read("S04") == PLAIN + "S04"


def test_the_key_of_another_hub_loses_no_stored_value(hub):
    _lose()
    assert _run() == 0
    users.set_secret("ldap_bind_pw", "entered again")
    aside = {n: v for n, v in _values().items() if secrets_store.set_aside(v)}
    secrets_store.install_kek(b"z" * 32)
    assert {n: v for n, v in _values().items() if secrets_store.set_aside(v)} == aside
    assert secrets_store.get_config_secret("ldap_bind_pw") == "entered again"


@pytest.mark.parametrize("step", ["_set_aside", "_new_key"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_a_run_cut_off_at_any_step_is_run_again(hub, monkeypatch, capsys, step, when):
    _lose()
    real = getattr(enterprise_key_anew, step)

    def cut(kept):
        if when == "after":
            real(kept)
        raise KeyboardInterrupt
    with monkeypatch.context() as broken:
        broken.setattr(enterprise_key_anew, step, cut)
        with pytest.raises(KeyboardInterrupt):
            _run()
    made = secrets_store.key_here()
    assert made == (step == "_new_key" and when == "after")
    assert _run() == (1 if made else 0)
    assert not made or "features apply" in capsys.readouterr().err
    assert secrets_store.key_here() and all(secrets_store.set_aside(v) for v in _values().values())


def test_a_failed_apply_afterwards_names_the_way_on(hub, monkeypatch, capsys):
    def broken(**_k):
        raise apply.ApplyError("systemd says no")
    monkeypatch.setattr(apply, "refresh_enterprise_key_mode", broken)
    _lose()
    assert _run() == 1
    assert "features apply" in capsys.readouterr().err and secrets_store.key_here()


@pytest.mark.parametrize("why", ["key there", "database down", "wrong word", "no terminal", "json", "no database.xml"])
def test_it_refuses_and_changes_nothing(hub, monkeypatch, why):
    before = _values()
    if why != "key there":
        _lose()
    with monkeypatch.context() as patch:
        if why == "database down":
            patch.setattr(enterprise_key_anew, "_survey", lambda kept: (_ for _ in ()).throw(OSError()))
        if why == "wrong word":
            patch.setattr(builtins, "input", lambda prompt="": "yes")
        if why == "no terminal":
            patch.setattr(output, "terminal", lambda: False)
        if why == "json":
            patch.setattr(output, "json_mode", lambda: True)
        if why == "no database.xml":
            from spoolwarden.enterprise.store import conninfo
            patch.setattr(conninfo, "database_xml_path", lambda: secrets_store._master_key_path())
            patch.setattr(datastore_mode, "read_mode", lambda: SimpleNamespace(mode=datastore_mode.ENTERPRISE_PG))
        assert _run() != 0
    assert secrets_store.key_here() == (why == "key there")
    assert _values() == before and not hub.events


def _rotation() -> bytes:
    """A rotation that broke off before the key file was replaced, the old key lost since; its new key."""
    new = b"n" * 32
    secrets_store._write_root_file(secrets_store._new_master_key_path(), new.hex().encode(), 0o600)
    return new


def test_a_rotation_that_can_still_be_ended_is_not_thrown_away(hub, capsys):
    new = _rotation()
    with get_store("helper").write.helper() as tx:
        for row in key_anew.rows(tx.cur):
            plain = secrets_store._decrypt_with(hub.old, row.name, row.value)
            tx.cur.execute(row.sql, (secrets_store._encrypt_with_kek(new, row.name, plain), *row.where))
    _lose()
    before = _values()
    assert _run() == 1
    assert "rotate-master-key" in capsys.readouterr().err and _values() == before
    assert secrets_store._new_master_key_path().exists()


def test_what_only_the_rotations_key_opens_is_kept_with_that_key(hub):
    new = _rotation()
    with get_store("helper").write.helper() as tx:
        secrets_repo.set_config_secret(tx, "ca_bundle", secrets_store._encrypt_with_kek(new, "ca_bundle", "new ca"),
                                       "test")
    _lose()
    assert _run() == 0
    assert secrets_store._load_or_create_kek(create=False) == new
    assert not secrets_store._new_master_key_path().exists()
    assert secrets_store.get_config_secret("ca_bundle") == "new ca" and _read("S04") is None


def test_a_hub_with_no_database_gets_a_key_after_the_word(hub, monkeypatch):
    from spoolwarden.enterprise.store import conninfo
    _lose()
    monkeypatch.setattr(conninfo, "database_xml_path", lambda: secrets_store._master_key_path().with_name("none.xml"))
    monkeypatch.setattr(datastore_mode, "read_mode", lambda: SimpleNamespace(mode=datastore_mode.HOME))
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda kind, data: hub.events.append(data))
    assert _run() == 0
    assert secrets_store.key_here() and hub.events == [{"setting": "master_key", "state": "started_anew"}]


@linux
def test_the_checks_page_has_the_row(hub, monkeypatch):
    _lose()
    assert _run() == 0
    monkeypatch.setattr(status.modules, "enabled", lambda _cfg: ["enterprise"])
    rows = [row for row in status.enterprise_db_rows({}) if row.key == "hub.secrets-set-aside"]
    assert len(rows) == 1


def test_a_move_back_to_files_leaves_what_was_set_aside_behind(hub):
    _lose()
    assert _run() == 0
    with get_store("helper").write.helper() as tx:
        assert reverse_export_files.Data(tx.cur.connection).secrets("S04") == {}


def test_the_refusal_of_a_command_names_the_way_on_last(hub):
    _lose()
    fix = cli_credentials._refused_key("enterprise_master_key", "gone").fix
    assert fix.index("key-import") < fix.index("key-start-anew") and "entered again" in fix


def test_a_later_rotation_cut_off_is_ended_beside_what_was_set_aside(hub):
    _lose()
    assert _run() == 0
    _rotation()
    assert secrets_store.finish_key_rotation(committed=False) is False
    assert not secrets_store._new_master_key_path().exists()


def test_a_set_aside_value_is_read_as_nothing_and_not_as_stored(hub):
    with get_store("helper").write.helper() as tx:
        intake_state_c.set_secret(tx, "S08", PLAIN + "single")
    _lose()
    assert _run() == 0
    with get_store("helper").write.helper() as tx:
        assert not intake_state_c.has_secret(tx, "S08")
    assert secrets_store.decrypt_secret("ldap_bind_pw", _values()["ldap_bind_pw"]) == ""
