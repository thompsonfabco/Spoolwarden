"""`spoolwarden enterprise policy repair`: a damaged or blank stored policy is replaced by a new whole document, the
last readable version or the defaults with the admin IP allow-list on, with an audit event, and the policy table
stays append-only. Real PostgreSQL (the helper's role stands in for root)."""
from __future__ import annotations

import json

import pytest

from spoolwarden import cli, output
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store import network_lkg

LAN = "192.168.1.0/24"  # the allow-list a test puts in the policy
OTHER = "10.20.0.0/16"  # an allow-list given to the repair by hand
SIGN_IN = ("multiuser_login", "rbac", "local_accounts")  # the toggles a repair must keep as they were
BLANK_DOC = ""  # a blank stored document
BARE_DOC = "<enterprise-policy/>"  # a root with no settings
CUT_DOC = "<enterprise-policy><toggles>"  # a document cut off


def _run(monkeypatch, capsys, *argv, root=True):
    """Run the command line as root (or not); returns (exit code, standard output, standard error)."""
    from spoolwarden.enterprise.auth import helper_client

    monkeypatch.setattr(cli.context, "_is_root", lambda: root)
    monkeypatch.setattr(helper_client, "root_process", lambda: root)
    monkeypatch.setenv("SUDO_USER", "opsadmin")
    rc = cli.main(list(argv))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _rows(pg_cluster, dbname):
    """Every stored version as (version, document), oldest first, read as the superuser."""
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=dbname, user="postgres")) as conn:
        return [(int(v), d) for v, d in conn.execute("SELECT version, document FROM policy.document ORDER BY version")]


def _damage(pg_cluster, dbname, version, document):
    """Put `document` in the place of one version's text, as a fault would (the table's own guard refuses an update)."""
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=dbname, user="postgres")) as conn:
        conn.execute("SET session_replication_role = replica")
        assert conn.execute("UPDATE policy.document SET document = %s WHERE version = %s", (document, version)).rowcount


def _save(**edits):
    """Save a whole policy with the sign-in toggles on and `edits` ({section: {key: value}}); returns it."""
    pol = policy.load_policy(apply_break_glass=False)
    pol["toggles"].update({key: True for key in SIGN_IN})
    for section, values in edits.items():
        pol[section].update(values)
    return policy.save_policy(pol)


def _events(pg_store):
    """The policy-changed events written so far, oldest first."""
    from spoolwarden.enterprise.store.repos import events as events_repo

    with pg_store["helper"].read.helper() as tx:
        return [e for e in events_repo.read(tx, since_id=0, limit=200, order="asc") if e.kind == "enterprise.policy_changed"]


def _current_toggles(pg_store):
    """The sign-in toggles of the stored policy, as the Hub reads it."""
    with pg_store["helper"].read.helper() as tx:
        return policy.load_policy(tx=tx, apply_break_glass=False)["toggles"]


def test_repair_writes_the_last_readable_version_as_a_new_one(pg_cluster, pg_db, pg_store, monkeypatch, capsys):
    _save(network={"admin_allowlist": [LAN]}, password={"min_length": 14})
    _save(password={"min_length": 16})
    before = _rows(pg_cluster, pg_db)
    newest = before[-1][0]
    _damage(pg_cluster, pg_db, newest, CUT_DOC)
    damaged = _rows(pg_cluster, pg_db)

    rc, out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes", "--json")

    assert rc == 0, err
    doc = json.loads(out)
    assert doc["repaired"] is True and doc["source"] == "version" and doc["version"] == newest - 1
    assert doc["admin_allowlist"] == [LAN]
    after = _rows(pg_cluster, pg_db)
    assert after[:len(damaged)] == damaged and len(after) == len(damaged) + 1      # append-only: one more, none touched
    pol = policy.load_policy(apply_break_glass=False)
    assert pol["password"]["min_length"] == 14 and pol["network"]["admin_allowlist"] == [LAN]
    assert all(pol["toggles"][key] for key in SIGN_IN)


@pytest.mark.parametrize("damage", [BLANK_DOC, BARE_DOC, CUT_DOC], ids=["blank", "bare root", "cut off"])
def test_repair_takes_the_defaults_with_the_allow_list_on_when_no_version_reads(pg_cluster, pg_db, pg_store,
                                                                               monkeypatch, capsys, damage):
    _save(network={"admin_allowlist": [LAN], "trusted_proxies": ["192.168.1.30/32"]})
    for version, _doc in _rows(pg_cluster, pg_db):
        _damage(pg_cluster, pg_db, version, damage)
    assert network_lkg.read()["admin_allowlist"] == [LAN]

    rc, out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes", "--json")

    assert rc == 0, err
    doc = json.loads(out)
    assert doc["source"] == "defaults" and doc["version"] is None and doc["admin_allowlist"] == [LAN]
    pol = policy.load_policy(apply_break_glass=False)
    assert pol["network"]["admin_allowlist"] == [LAN] and pol["network"]["trusted_proxies"] == ["192.168.1.30/32"]
    assert all(pol["toggles"][key] for key in SIGN_IN)       # the typed columns of the damaged row kept sign-in on
    assert network_lkg.read()["admin_allowlist"] == [LAN]


def test_repair_without_any_known_allow_list_stops_and_changes_nothing(pg_cluster, pg_db, pg_store, monkeypatch, capsys):
    _save()
    for version, _doc in _rows(pg_cluster, pg_db):
        _damage(pg_cluster, pg_db, version, BLANK_DOC)
    network_lkg.lkg_path().unlink(missing_ok=True)
    before = _rows(pg_cluster, pg_db)
    events = len(_events(pg_store))

    rc, _out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes")

    assert rc == 1 and "nothing was changed" in err and "--allow-list" in err and "db restore" in err
    assert _rows(pg_cluster, pg_db) == before and len(_events(pg_store)) == events

    rc, out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes", "--allow-list", f"{OTHER}, {LAN}",
                        "--json")
    assert rc == 0, err
    assert json.loads(out)["admin_allowlist"] == [OTHER, LAN]
    assert policy.load_policy(apply_break_glass=False)["network"]["admin_allowlist"] == [OTHER, LAN]


@pytest.mark.parametrize("given", ["0.0.0.0/0", "::/0", "not-a-range"])
def test_repair_refuses_an_allow_list_that_is_off_or_not_a_range(pg_cluster, pg_db, pg_store, monkeypatch, capsys, given):
    _save(network={"admin_allowlist": [LAN]})
    _damage(pg_cluster, pg_db, _rows(pg_cluster, pg_db)[-1][0], BLANK_DOC)
    before = _rows(pg_cluster, pg_db)

    rc, _out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes", "--allow-list", given)

    assert rc == 1 and "nothing was changed" in err
    assert _rows(pg_cluster, pg_db) == before


def test_repair_of_a_readable_policy_changes_nothing(pg_cluster, pg_db, pg_store, monkeypatch, capsys):
    _save(network={"admin_allowlist": [LAN]})
    before = _rows(pg_cluster, pg_db)
    events = len(_events(pg_store))

    rc, out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes", "--json")

    assert rc == 0, err
    assert json.loads(out) == {"ok": True, "repaired": False}
    assert _rows(pg_cluster, pg_db) == before and len(_events(pg_store)) == events


def test_repair_leaves_an_audit_event_that_says_which_document(pg_cluster, pg_db, pg_store, monkeypatch, capsys):
    _save(network={"admin_allowlist": [LAN]})
    _save(password={"min_length": 15})
    newest = _rows(pg_cluster, pg_db)[-1][0]
    _damage(pg_cluster, pg_db, newest, BARE_DOC)
    seen = len(_events(pg_store))

    rc, _out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes")

    assert rc == 0, err
    new = _events(pg_store)[seen:]
    assert len(new) == 1
    values = new[0].values
    assert values["setting"] == "policy" and values["state"] == "repaired"
    assert values["changes"] == f"restored from version {newest - 1}"
    assert (new[0].actor_type, new[0].actor_name) == ("cli", "opsadmin")


def test_repair_is_for_root_on_the_hub_only(pg_cluster, pg_db, pg_store, monkeypatch, capsys):
    _save(network={"admin_allowlist": [LAN]})
    _damage(pg_cluster, pg_db, _rows(pg_cluster, pg_db)[-1][0], BLANK_DOC)
    before = _rows(pg_cluster, pg_db)

    rc, _out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes", root=False)

    assert rc == output.NEEDS_SUDO and "sudo" in err
    assert _rows(pg_cluster, pg_db) == before


def test_a_restored_version_keeps_the_sign_in_toggles_in_force(pg_cluster, pg_db, pg_store, monkeypatch, capsys):
    pol = policy.load_policy(apply_break_glass=False)       # version 2: local accounts on, LDAP off
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "ldap_sso": False,
                           "activity_audit": False})
    pol["network"]["admin_allowlist"] = [LAN]
    policy.save_policy(pol)
    pol["toggles"].update({"local_accounts": False, "ldap_sso": True, "activity_audit": True})        # the newest: the reverse
    pol["password"]["min_length"] = 15
    policy.save_policy(pol)
    rows = _rows(pg_cluster, pg_db)
    _damage(pg_cluster, pg_db, rows[-1][0], CUT_DOC)

    rc, out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes", "--json")

    assert rc == 0, err
    doc = json.loads(out)
    assert doc["source"] == "version" and doc["version"] == rows[-2][0]
    now = policy.load_policy(apply_break_glass=False)
    assert now["toggles"]["local_accounts"] is False and now["toggles"]["ldap_sso"] is True    # in force, not v2's
    assert now["toggles"]["activity_audit"] is True        # every toggle, not only the sign-in ones
    assert now["password"]["min_length"] != 15 and now["network"]["admin_allowlist"] == [LAN]  # v2's other settings


def test_the_restore_says_which_version_and_that_all_toggles_were_kept(pg_cluster, pg_db, pg_store,
                                                                               monkeypatch, capsys):
    _save(network={"admin_allowlist": [LAN]})
    _save(password={"min_length": 15})
    rows = _rows(pg_cluster, pg_db)
    _damage(pg_cluster, pg_db, rows[-1][0], CUT_DOC)

    rc, out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes")

    assert rc == 0, err
    assert f"version {rows[-2][0]}" in out and "on/off switches in force were kept" in out
    assert "written again" not in out


def test_the_defaults_keep_the_mtls_switch_of_the_damaged_row(pg_cluster, pg_db, pg_store, monkeypatch, capsys):
    _save(network={"admin_allowlist": [LAN]})                 # mTLS off in every stored version
    for version, _doc in _rows(pg_cluster, pg_db):
        _damage(pg_cluster, pg_db, version, CUT_DOC)
    stale = {"mtls_enabled": True, "admin_allowlist": [LAN], "trusted_proxies": []}     # the last known file says on
    monkeypatch.setattr(network_lkg, "read", lambda: stale)

    rc, out, err = _run(monkeypatch, capsys, "enterprise", "policy", "repair", "--yes", "--json")

    assert rc == 0, err
    assert json.loads(out)["source"] == "defaults"
    assert policy.load_policy(apply_break_glass=False)["toggles"]["mtls_enabled"] is False


def test_the_repair_itself_refuses_a_caller_that_is_not_root(pg_cluster, pg_db, pg_store, monkeypatch):
    from spoolwarden.enterprise.auth import helper_client
    from spoolwarden.enterprise.policy import repair
    from spoolwarden.enterprise.store.errors import PermissionDenied

    _save(network={"admin_allowlist": [LAN]})
    _damage(pg_cluster, pg_db, _rows(pg_cluster, pg_db)[-1][0], BLANK_DOC)
    before = _rows(pg_cluster, pg_db)
    monkeypatch.setattr(helper_client, "root_process", lambda: False)

    with pytest.raises(PermissionDenied):
        repair.run(allowlist=[], actor={"id": "", "name": "x"})
    assert _rows(pg_cluster, pg_db) == before


def test_repair_asks_before_it_writes(pg_cluster, pg_db, pg_store, monkeypatch, capsys):
    _save(network={"admin_allowlist": [LAN]})
    _damage(pg_cluster, pg_db, _rows(pg_cluster, pg_db)[-1][0], BLANK_DOC)
    before = _rows(pg_cluster, pg_db)

    rc, _out, _err = _run(monkeypatch, capsys, "enterprise", "policy", "repair")      # no --yes, no terminal to answer

    assert rc != 0
    assert _rows(pg_cluster, pg_db) == before


def test_repair_texts_exist_in_every_language():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "strings"
    keys = ["ent_policy_unreadable_banner", "cli_policy_repair_question", "cli_policy_repair_readable",
            "cli_policy_repair_version", "cli_policy_repair_defaults", "cli_policy_repair_allowlist_none",
            "cli_policy_repair_no_allowlist", "cli_policy_repair_no_allowlist_fix"]
    en = json.loads((root / "en.json").read_text(encoding="utf-8"))
    for lang in ("de", "ru"):
        cat = json.loads((root / f"{lang}.json").read_text(encoding="utf-8"))
        for key in keys:
            assert cat.get(key) and cat[key] != en[key], (lang, key)
            assert set(re.findall(r"\{(\w+)\}", cat[key])) == set(re.findall(r"\{(\w+)\}", en[key])), (lang, key)
    assert "policy repair" in en["ent_policy_unreadable_banner"] and "{command}" in en["ent_policy_unreadable_banner"]
