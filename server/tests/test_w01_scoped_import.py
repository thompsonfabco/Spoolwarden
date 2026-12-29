"""F86 (D732): the move to the database names every user's drying sessions and environment policies. The files are
written by the Hub itself, signed in, with no sensor enrolled."""
from __future__ import annotations

import os
import shutil
import uuid

import enterprise_seal
import psycopg
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, helper, inventory_meta, inventory_migration, setup_page
from spoolwarden.enterprise import policy, sessions, users
from spoolwarden.enterprise.store import conversion_import, conversion_preflight, import_registry
from spoolwarden.enterprise.store.repos import operations_b
from spoolwarden.import_adapters import core
from spoolwarden.inventory_identity import authority_id
from spoolwarden.plugins.environment_monitoring import manual, policies
from test_enterprise_environment_visibility import _configure_workshop
from test_enterprise_users_sessions import enterprise_env  # noqa: F401 -- isolated PostgreSQL role authority
from sw_pg import write_database_xml
from test_nested_inventory_visibility import selected_workshop, upstream_workshop  # noqa: F401 -- selected transports

pytestmark = pytest.mark.parametrize("selected_workshop", ["native"], indirect=True)     # the built-in inventory only

_RUN = "8" * 32                                     # the conversion run of these tests
_BASE = "https://workshop-hub:8710"                 # the Hub's address in the test client
_DRYING = "/setup/api/environment/drying"           # drying history route
_POLICIES = "/setup/api/environment/policies"       # environment policy route
_NAMES = ("admin", "second", "disabled", "deleted")  # the users who save records, none with a sensor
_ADAPTERS = tuple(a for a in import_registry.ADAPTERS if a.codes[0] in ("O12", "O13"))  # the two stores under test


@pytest.fixture
def hub_env(enterprise_env, pg_db, pg_cluster):  # noqa: F811 - the fixture imported above
    """`enterprise_env` with database.xml where its Hub keeps it, as on an installed Hub."""
    write_database_xml(config.paths().etc, pg_cluster, pg_db)
    return enterprise_env


def _hub(selected_workshop, monkeypatch):
    _configure_workshop(selected_workshop, monkeypatch)
    rule = policy.load_policy()
    rule["toggles"].update(multiuser_login=True, local_accounts=True, mfa_require_admins=False, rbac=True,
                           setup_code_fallback=False)
    policy.save_policy(rule)
    app = Starlette(routes=setup_page.SetupPage(helper=helper.handle, hosts=lambda: {"workshop-hub"}).routes())
    return TestClient(app, base_url=_BASE, client=("127.0.0.1", 5000))


def _sign_in(hub, user):
    token, _ = enterprise_seal.mint_test_session(user)
    hub.cookies.set(sessions.SESSION_COOKIE, token)


def _shown(hub, user, **params):
    """What the Hub shows this user: (drying sessions, policy document)."""
    _sign_in(hub, user)
    drying = hub.get(_DRYING, params=params)
    rules = hub.get(_POLICIES, params=params)
    assert drying.status_code == 200 and rules.status_code == 200, (drying.text, rules.text)
    return drying.json()["sessions"], rules.json()


def _save(hub, user, place, **params):
    _sign_in(hub, user)
    authority = hub.get(_DRYING, params=params).json()["authority"]
    started = hub.post(_DRYING, params=params, json={
        "id": str(uuid.uuid4()), "authority": authority, "action": "start", "temperature_kind": "unknown",
        "spool_ids": [1], "dryer_location": place})
    assert started.status_code == 200, started.text
    saved = hub.post(_POLICIES, params=params, json={
        "authority": authority, "action": "desiccant", "location": place, "interval_days": 30,
        "replaced_on": "2026-01-02", "revision": 0})
    assert saved.status_code == 200, saved.text


def _source(tmp_path) -> core.Source:
    paths = config.paths()
    (tmp_path / "inventory-folder").mkdir(exist_ok=True)
    return core.Source(paths.etc, paths.state, paths.web, tmp_path / "inventory-folder", tmp_path / "backups")


def _records(hub):
    """Every user's records, written by the Hub; then one user is disabled and one deleted."""
    hub.headers.update({"Origin": _BASE})
    made = {name: users.create_user("dry-" + name, "administrator", password="workshop-pass-12345")
            for name in _NAMES}
    for name, user in made.items():
        _save(hub, user, name)
    _save(hub, made["admin"], "workshop", scope="workshop")
    before = {name: _shown(hub, made[name]) for name in _NAMES}
    before["workshop"] = _shown(hub, made["admin"], scope="workshop")
    users.update_user(made["disabled"]["id"], active=False)
    users.delete_user(made["deleted"]["id"])
    return made, before


def _files() -> list:
    return sorted(path for kind in ("drying", "policies")
                  for path in (config.paths().state / "environment" / kind).glob("*.json"))


def _preflight(source):
    """(what stops the move, what it would leave out) for the two stores."""
    _data, stopping, listed = conversion_preflight.read_sources(source, _ADAPTERS)
    return list(stopping), list(listed)


def _scoped_to(user, authority) -> list:
    """The files of one user, by the name the Hub gives them."""
    return [manual.path_for("user:" + user["id"], authority), policies.path_for("user:" + user["id"], authority)]


def test_the_move_names_every_user_the_hub_knows_and_stops_for_a_deleted_one(
        hub_env, selected_workshop, monkeypatch, tmp_path, pg_db, pg_cluster):
    with _hub(selected_workshop, monkeypatch) as hub:
        made, before = _records(hub)
    authority = authority_id(config.load())
    source = _source(tmp_path)
    assert len(_files()) == 10                                  # five scopes, two stores
    lost = _scoped_to(made["deleted"], authority)
    assert all(path.exists() for path in lost)                  # the Hub keeps a deleted account's files

    stopping, listed = _preflight(source)
    assert listed == []                                         # nothing is left out unsaid
    assert sorted((r.message, r.action) for r in stopping) == sorted(
        (f"The {kind} file {path} cannot be imported: nothing on this Hub names whose file this is.",
         f"move {path} to a folder outside {config.paths().state} to keep it, then check again")
        for kind, path in zip(("drying history", "environment policy"), lost))

    kept = tmp_path / "kept"
    kept.mkdir()
    for number, path in enumerate(lost):                        # the way on the message gives
        shutil.move(path, kept / f"{number}.json")
    assert _preflight(source) == ([], [])

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) as owner:
        conversion_import.open_run(owner, _RUN, "cut-f86", _ADAPTERS)
        conversion_import.import_all(owner, None, _RUN, source, _ADAPTERS)
        with owner.cursor() as cur:
            tx = conversion_import._Tx(cur)
            scopes = {name: "user:" + made[name]["id"] for name in ("admin", "second", "disabled")}
            scopes["workshop"] = "workshop"
            for name, scope in scopes.items():
                where = operations_b.Scope(scope, authority)
                drying, rules = before[name]
                assert list(operations_b.sessions(tx, where).values()) == drying, name
                stored = operations_b.policy(tx, where)
                assert [row["location"] for row in stored["desiccant"]] == [name], name
                assert [row["location"] for row in rules["desiccant"]] == [name], name
            cur.execute("SELECT (SELECT count(*) FROM monitoring.drying_session),"
                        " (SELECT count(*) FROM monitoring.environment_policy)")
            assert cur.fetchone() == (4, 4)                     # and nothing under any other scope


def test_files_of_an_earlier_generation_or_another_hub_stop_the_move(
        hub_env, selected_workshop, monkeypatch, tmp_path, pg_db, pg_cluster):
    with _hub(selected_workshop, monkeypatch) as hub:
        made, _before = _records(hub)
    authority = authority_id(config.load())
    for path in _scoped_to(made["deleted"], authority):
        path.unlink()
    source = _source(tmp_path)
    assert _preflight(source) == ([], [])

    other = {"id": "usr_of_another_hub"}                        # a name this Hub's identity store does not hold
    foreign = _scoped_to(other, authority)
    for path, own in zip(foreign, _scoped_to(made["admin"], authority)):
        shutil.copyfile(own, path)
    stopping, listed = _preflight(source)
    assert listed == [] and len(stopping) == 2
    assert all(any(str(path) in r.message for r in stopping) for path in foreign)
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) as owner:
        conversion_import.open_run(owner, _RUN, "cut-f86", _ADAPTERS)    # the import itself stops too
        with pytest.raises(conversion_import.ImportStopped, match="whose file this is"):
            conversion_import.import_all(owner, None, _RUN, source, _ADAPTERS)
    for path in foreign:
        path.unlink()

    damaged = _scoped_to(made["second"], authority)[0]
    text = damaged.read_bytes()
    damaged.write_bytes(b"{")                                   # named, and unreadable: said, as before
    stopping, listed = _preflight(source)
    assert stopping == [] and listed == [f"O12 {damaged.name}: not valid JSON"]
    damaged.write_bytes(text)

    (generation,) = (p for p in (config.paths().state / "inventory-epochs").iterdir() if len(p.name) == 64)
    generation.write_text("f" * 64)                             # the generation moved on; its files stayed
    stopping, listed = _preflight(source)
    assert listed == [] and len(stopping) == len(_files())


def _report(vendors):
    return inventory_migration.ImportReport(
        kind="file", finished="2026-03-04T10:00:00Z",
        identity=inventory_migration.SourceIdentity("file", None, "0.22.1", None, "0" * 64),
        counts=inventory_migration.Counts(vendors, 2, 3), fields=inventory_meta.FieldMerge((), (), ()),
        settings=inventory_meta.SettingsResult(("currency",), ()), difference=None,
        anomalies=inventory_migration.Anomalies())


@pytest.mark.parametrize("final", [True, False])
def test_the_newest_pending_report_is_the_one_imported(tmp_path, selected_workshop, final):
    """As `write_missing_report` puts it over the final one; folder names are random, so the time decides."""
    root = tmp_path / "reports"
    source = core.Source(*(root / n for n in ("etc", "state", "web", "inventory", "backups")))
    source.state.mkdir(parents=True)
    source.inventory.mkdir()
    files = [(source.state / "inventory-import-report.xml", 1)] if final else []
    for name, vendors in ((".native-import-z", 2), (".native-import-a", 3)):
        (source.inventory.parent / name).mkdir()
        files.append((source.inventory.parent / name / "report.pending.xml", vendors))
    for age, (path, vendors) in enumerate(files):               # each newer than the one before: "a" is newest
        path.write_bytes(_report(vendors).to_xml())
        os.utime(path, (1000 + age, 1000 + age))

    found = []
    result = core.run(next(a for a in import_registry.ADAPTERS if "I16" in a.codes), source, found.append)
    assert [row.values["vendors"] for row in found] == [3]
    expected = [("I15", ".native-import-z/report.pending.xml", "older than another pending report, which is imported")]
    if final:
        expected.append(("I16", "inventory-import-report.xml", "older than a pending report, which is imported"))
    assert [(r.code, r.place, r.reason) for r in result.refused] == expected
