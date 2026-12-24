"""`datastore migrate` of a Hub whose Enterprise was switched off: it ends rc 0 with the units' database settings, also
when it was killed and resumed, and a condition that was raised, changed or cleared while off takes its later state.

The command, the move and the apply's Enterprise actions on test_w01_e11_moves' Hub. Stand-ins beside that file's: the
local cluster's provisioning, and of the whole apply that the command runs only its two Enterprise actions."""
from types import SimpleNamespace

import pytest
from test_enterprise_pg_apply import INSTALL, FakeRunner
from test_w01_e11_handover import Cut, connection, hub, kit, no_late_note  # noqa: F401 - fixtures
from test_w01_e11_moves import _all_once, move  # noqa: F401 - fixtures
from test_w01_t06_3 import posix_only

from spoolwarden import apply, config, datastore_mode as dm, enterprise_removal, events, modules
from spoolwarden.apply.plan import Action
from spoolwarden.cli import cmd_datastore, context
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store import activation, activation_archive, cluster, conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.import_adapters import core
from spoolwarden.import_adapters import events as event_files

pytestmark = posix_only    # the move runs on Linux only

RUN = "4" * 32    # the run of the tests that import without a move
ADAPTERS = tuple(a for a in event_files.ADAPTERS if a.codes[0] in ("O01", "O02", "O03", "O04b"))    # the event store's
KEY = "check:weigh-station.answering"    # the one condition of these tests
RAISE = ("SELECT api.event_append(now(), 'check.failed', 'warn', ARRAY['hub','',''], ARRAY['hub','',''],"    # as on
         " ARRAY[%s,'raised'], NULL, ARRAY['text'], ARRAY['on'], NULL)")


def _on_apply(root) -> None:
    """The apply's Enterprise actions with the module on, under the folder `root`."""
    apply.execute([Action("enterprise_db", "on"), Action("enterprise_key_mode")], run=FakeRunner(has_group=True),
                  resources=INSTALL, root=root)


def _settings_files(root) -> dict[str, bytes]:
    """Every file those actions leave under `root`: the units' drop-ins and the credentials."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ("/etc/systemd/" in p.as_posix() or "cred" in p.name)}


@pytest.fixture
def provisioned(monkeypatch, tmp_path):
    credential = tmp_path / "credstore" / "master-key"    # in place of /etc/credstore.encrypted
    monkeypatch.setattr(secrets_store, "credential_path", lambda: credential)
    monkeypatch.setattr(cluster, "provision_local_cluster", lambda **kw: (SimpleNamespace(major=16), False))

    def use_credential() -> bool:    # systemd-creds answers root only
        credential.parent.mkdir(parents=True, exist_ok=True)
        credential.write_bytes(b"c")
        return False

    monkeypatch.setattr(secrets_store, "effective_key_mode", lambda setting: "credential")
    monkeypatch.setattr(secrets_store, "use_credential", use_credential)


@pytest.fixture
def command(kit, move, provisioned, monkeypatch):  # noqa: F811
    """`sudo spoolwarden datastore migrate` on the moving Hub; `applies` counts the applies it runs."""
    start, resume = recovery.start, recovery.resume
    monkeypatch.setattr(recovery, "start", lambda **kw: start(
        move.live, work=move.work, siem_targets=(), **{**kw, "activate": activation.activate}, **move.freeze))
    monkeypatch.setattr(recovery, "resume", lambda **kw: resume(
        move.live, **{**kw, "activate": activation.activate}, **move.freeze))
    monkeypatch.setattr(activation_archive, "finish", lambda: [])    # starts units and waits for them
    monkeypatch.setattr(enterprise_removal, "settle", lambda: "")
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    made = SimpleNamespace(applies=[], cut=False)

    def run_apply(*, pairing: bool = True) -> int:
        assert dm.read_mode().mode == dm.ENTERPRISE_PG
        made.applies.append(pairing)
        if made.cut:
            made.cut = False
            raise Cut()
        copy = kit.root / dm.record_path().as_posix().lstrip("/")    # the record the apply reads under its root
        copy.write_bytes(dm.record_path().read_bytes())
        _on_apply(kit.root)
        return 0

    monkeypatch.setattr(context, "_run_apply", run_apply)

    def call(*, resume: bool = False) -> int:
        return cmd_datastore._handle_migrate(SimpleNamespace(
            abandon=False, resume=resume, resolve=None, keep=None, row=None, yes=True, trail_word=None))

    made.call = call
    return made


@pytest.mark.parametrize("killed", [None, "before the activation", "after the activation"])
def test_the_move_leaves_what_a_move_with_enterprise_on_leaves(
        kit, command, monkeypatch, tmp_path, killed):  # noqa: F811
    on_root = tmp_path / "on-root"    # the Hub whose Enterprise stayed on: its move writes no unit's settings
    with monkeypatch.context() as patch:
        patch.setattr(cluster, "migrate_and_import_events", lambda **kw: (0, 0))
        _on_apply(on_root)
    expected = _settings_files(on_root)
    assert {name.rsplit("/", 1)[1] for name in expected} >= {"40-enterprise-db.conf", "30-enterprise-master-key.conf"}
    assert _settings_files(kit.root) != expected    # the switch off took them away

    if killed == "before the activation":
        with monkeypatch.context() as patch:
            def cut(*args, **kwargs):
                raise Cut()
            patch.setattr(activation.intake_state_c, "save", cut)
            with pytest.raises(Cut):
                command.call()
        assert dm.read_mode().mode == dm.MIGRATING
    elif killed:
        command.cut = True
        with pytest.raises(Cut):
            command.call()
        assert dm.read_mode().mode == dm.ENTERPRISE_PG

    assert command.call(resume=bool(killed)) == 0
    assert _settings_files(kit.root) == expected
    assert command.applies[-1] is False    # no pairing code is made by a move
    assert "enterprise" not in modules.enabled(config.load())    # the move leaves the saved switch off


@pytest.fixture
def raised_while_on(kit):  # noqa: F811
    kit.conn.execute(RAISE, (KEY,))


def _write(store, kind: str, text: str) -> None:
    """One check event of the Hub with Enterprise off."""
    store.write(kind, {"type": "hub"}, "hub", {"text": text}, key=KEY.removeprefix("check:"))


def _conditions(connection) -> list[tuple]:
    return connection.execute("SELECT key, value_values FROM audit.condition ORDER BY key").fetchall()


def _of_the_condition(connection) -> list[str]:
    return [s for (s,) in connection.execute(
        "SELECT condition_state FROM audit.event WHERE condition_key = %s ORDER BY id", (KEY,))]


@pytest.mark.parametrize("kind, held, states", [
    ("check.failed", [(KEY, ["changed"])], ["raised", "raised"]),
    ("check.ok", [], ["raised", "cleared"]),
])
def test_a_condition_changed_or_cleared_while_off_takes_the_later_state(
        kit, raised_while_on, move, kind, held, states):  # noqa: F811
    _write(events.EventStore(kit.folder), kind, "changed")
    move.start()
    assert _conditions(kit.conn) == held
    assert _of_the_condition(kit.conn) == states
    _all_once(kit, move)


def test_a_condition_raised_while_off_is_moved(kit, move):  # noqa: F811
    _write(events.EventStore(kit.folder), "check.failed", "off")
    move.start()
    assert _conditions(kit.conn) == [(KEY, ["off"])]
    assert _of_the_condition(kit.conn) == ["raised"]


def test_the_same_number_with_other_content_still_collides(pg_role_conn, tmp_path):
    for name in ("etc", "state", "web", "inventory", "backups"):
        (tmp_path / name).mkdir()
    source = core.Source(*(tmp_path / n for n in ("etc", "state", "web", "inventory", "backups")))
    _write(events.EventStore(source.state / "events"), "check.failed", "file")
    with pg_role_conn("sw_owner", autocommit=True) as owner:
        ci.open_run(owner, RUN, "cut-4", ADAPTERS)
        ci.import_all(owner, None, RUN, source, ADAPTERS)
        owner.execute(
            "INSERT INTO audit.condition (key, state, event_id, event_at, event_kind, event_severity, subject_type,"
            " subject_id, subject_name, actor_type, actor_id, actor_name, value_names, value_values)"
            " VALUES (%s, 'raised', 1, now(), 'check.failed', 'warn', 'hub', '', '', 'hub', '', '',"
            " ARRAY['text'], ARRAY['other'])", (KEY,))
        report = cv.validate(owner, RUN, source, ADAPTERS, trail=lambda connection: True)
        assert [(f.table, f.kind) for f in report.findings] == [("audit.condition", "collision")]
