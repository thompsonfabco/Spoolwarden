"""After a restore every print that was running or waiting can be settled, and the guide's steps lead to a new job."""
import os
import re
import shlex
from pathlib import Path
from uuid import uuid4

import pytest

from spoolwarden import backup, cli, config
from spoolwarden.plugins.print_management import admission_anchor, service
from test_enterprise_pg_job_lifecycle import _session
from test_enterprise_pg_reservations import _plan_and_assign, _ready_assignment
from test_enterprise_pg_restore_scope import _release
from test_print_management_admission_anchor import host  # noqa: F401 -- fixture
from test_print_management_ownership import _login
from test_print_management_recovery_pm211 import _seed_valid_policy, _setup_backup_env
from test_print_management_reservation_release import _bearer, _client, _new_job

_GUIDE = Path(__file__).resolve().parents[2] / "docs" / "enterprise.md"    # the guide whose steps are run below
# plate: (its start command at the backup, what the person saw, what happens to the filament)
_PLATES = {
    "unsent": (None, "not_started", "release"),
    "finished": ("confirmed", "completed", "release"),
    "failed": ("acknowledged", "failed", "release"),
    "cancelled": ("confirmed", "cancelled", "release"),
    "running": ("acknowledged", "running", "keep"),
    "paused": ("confirmed", "paused", "keep"),
}


def _guide_section() -> str:
    """The guide's text on held print work."""
    text = _GUIDE.read_text(encoding="utf-8")
    return text.split("### Held print work after a restore", 1)[1].split("\n#", 1)[0]


def _start_command(owner, attempt, uid, state):
    """The start command of a print under way, in `state`."""
    claim, generation = owner.execute("SELECT claim_id,generation FROM production.execution_claim WHERE attempt_id=%s",
                                      (attempt,)).fetchone()
    event = owner.execute("SELECT event_id FROM production.private_event WHERE source_key=%s",
                          (str(attempt),)).fetchone()[0]
    command = owner.execute(
        "INSERT INTO production.command_intent(attempt_id,owner_id,project_key,actor_id,claim_id,claim_generation,"
        "operation_key,action,state,event_id) VALUES(%s,%s,'',%s,%s,%s,%s,'start',%s,%s) RETURNING command_id",
        (attempt, uid, uid, claim, generation, uuid4(), state, event)).fetchone()[0]
    owner.execute("INSERT INTO production.command_outbox(command_id,delivery_epoch,send_admitted_at) "
                  "VALUES(%s,%s,now()-interval '1 minute')", (command, uuid4()))


def test_every_plate_is_settled_and_the_guides_steps_lead_to_a_new_job(
    pg_cluster, pg_db, pg_store, pg_role_conn, tmp_path, monkeypatch
):
    if os.name != "posix":
        pytest.skip("root-owned admission authority is POSIX-only")
    _setup_backup_env(tmp_path, monkeypatch, pg_store, backend="native")
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_valid_policy(cur)
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)

    real_read = admission_anchor.read  # `_ready_assignment` replaces it; the restore needs the real one
    attempts, jobs = {}, {}
    for name, (command, _, _) in _PLATES.items():
        uid, token = _session(owner, f"settle-{name}")
        plate, body, _ = _ready_assignment(owner, pg_store, uid, monkeypatch, remaining=1000)
        result = _plan_and_assign(pg_store["service"].write, token, uid, plate, body)
        assert result["outcome"] == "ok", result
        attempts[name] = attempt = body["attempt_id"]
        jobs[name] = str(owner.execute("SELECT job_id FROM production.plate WHERE plate_id=%s", (plate,)).fetchone()[0])
        if command is None:
            continue
        for revision, before, after in ((2, "allocated", "staging"), (3, "staging", "staged"),
                                        (4, "staged", "starting"), (5, "starting", "running")):
            owner.execute("INSERT INTO production.lifecycle_fact(machine,subject_id,from_state,to_state,revision,"
                          "actor,evidence) VALUES('attempt',%s,%s,%s,%s,%s,'{}')",
                          (attempt, before, after, revision, uid))
            owner.execute("UPDATE production.attempt SET state=%s,revision=%s,run_identity=%s WHERE attempt_id=%s",
                          (after, revision, f"run-{name}", attempt))
        before, revision = owner.execute("SELECT state,revision FROM production.plate WHERE plate_id=%s",
                                         (plate,)).fetchone()
        owner.execute("INSERT INTO production.lifecycle_fact(machine,subject_id,from_state,to_state,revision,actor,"
                      "evidence) VALUES('plate',%s,%s,'executing',%s,%s,'{}')", (plate, before, revision + 1, uid))
        owner.execute("UPDATE production.plate SET state='executing',revision=%s WHERE plate_id=%s",
                      (revision + 1, plate))
        _start_command(owner, attempt, uid, command)
    monkeypatch.setattr(admission_anchor, "read", real_read)

    archive = backup.create()
    _release(owner)
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(config.load()))
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _, admin = _login(cur, "settle-admin", "administrator")

    guide = _guide_section()
    commands = [shlex.split(c) for c in re.findall(r"`sudo spoolwarden (print-management [^`]+)`", guide)]
    assert [c[2] for c in commands] == ["--recover", "--clear-recovery-hold", "--open-intake"], commands
    words = ("**Reconcile**", "**Release**", "**Keep**", "--open-intake", "**Reconciliation**", "**Open the job**")
    at = [guide.index(w) for w in words]
    assert at == sorted(at), dict(zip(words, at))

    assert cli.main(commands[0]) == 0
    with _client() as client:
        api = "/api/production/v1"

        def send(path, body):
            return client.post(f"{api}/{path}", headers=_bearer(admin), json=body)

        def job(name):
            return client.get(f"{api}/jobs/{jobs[name]}", headers=_bearer(admin)).json()

        for name, (command, answer, choice) in _PLATES.items():
            shown = job(name)
            attempt = shown["attempts"][0]
            run = None if command is None else f"run-{name}"
            assert attempt["run_identity"] == run, name
            body = {"revision": attempt["revision"], "target_state": answer, "evidence": "looked at the printer"}
            uncertain = [c for c in shown["commands"] if c["state"] == "uncertain"]
            assert bool(uncertain) == (command == "acknowledged"), (name, shown["commands"])
            url = f"attempts/{attempts[name]}/reconcile"
            if uncertain:
                command_id = uncertain[0].get("command_id") or uncertain[0]["id"]
                assert send(url, {**body, "command_id": command_id}).status_code == 422
                body.update(command_id=command_id, command_outcome="confirmed")
            if command is not None:    # what was refused stays refused
                assert send(url, {**body, "run_identity": "some other run"}).status_code == 409, name
                assert send(url, {**body, "target_state": "not_started"}).status_code == 409, name
            assert send(url, {**body, "evidence": " "}).status_code == 422
            if name == "failed":
                body["run_identity"] = ""    # an empty field means the stored run, as a missing one does
            answered = send(url, body)
            assert answered.status_code == 200, (name, answered.text)
            reservation = job(name)["attempts"][0]["uncertain_reservations"][0]["reservation_id"]
            settled = send(f"reservations/{reservation}/reconcile", {"choice": choice, "evidence": "looked"})
            assert settled.status_code == 200, (name, settled.text)

        assert cli.main(commands[1]) == 0
        assert cli.main(commands[2]) == 0

        listed = client.get(f"{api}/submission-reconciliation", headers=_bearer(admin)).json()["items"]
        entry = {str(i["job_id"]): i["reconciliation_id"] for i in listed}
        for name, (_, answer, choice) in _PLATES.items():
            assert job(name)["recovery_held"], name
            resolved = send(f"submission-reconciliation/{entry[jobs[name]]}/resolve",
                            {"resolution": "retained_original", "evidence": "looked at the job"})
            if choice == "keep":    # the print still runs: its job waits, as the guide says
                assert resolved.status_code == 409, (name, resolved.text)
                continue
            assert resolved.status_code == 200, (name, resolved.text)
            assert not job(name)["recovery_held"], name

        released = send(f"jobs/{jobs['unsent']}/release", {"revision": job("unsent")["revision"], "reason": "go on"})
        assert released.status_code == 200, released.text
        accepted = _new_job(client, admin, b"; a plate sliced after the restore\nG28\n")
        assert accepted.status_code == 201, accepted.text
