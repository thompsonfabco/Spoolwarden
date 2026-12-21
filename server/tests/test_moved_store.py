"""The shared layer of the moved stores: the mode choice and one round trip for each table form."""
from __future__ import annotations

import contextlib
import hashlib
import threading
from types import SimpleNamespace

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import datastore_mode, moved_store
from spoolwarden.enterprise.store.repos import forms


def test_the_file_modes_keep_the_files(monkeypatch):
    for mode in (datastore_mode.HOME, datastore_mode.LEGACY_SPLIT):
        monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None, mode=mode: datastore_mode.ModeState(mode))
        assert moved_store.in_database("M22") is False


def test_an_unreachable_database_is_never_an_empty_store(moved_unreachable):
    assert moved_store.in_database("M22") is True
    for opened in (moved_store.read, moved_store.write):
        with pytest.raises(moved_store.Unreachable) as caught, opened():
            pass
        assert isinstance(caught.value, OSError)


def test_pg_a_document_is_saved_only_over_the_version_read(moved_pg):
    voice = forms.Document("ops.hub_document", ("name",), body="doc", version="version")
    with moved_store.write() as tx:
        assert voice.read(tx, "voice") is None
        assert voice.save(tx, "voice", document={"a": 1}, expect=None)
        assert not voice.save(tx, "voice", document={"a": 9}, expect=None)
        assert voice.save(tx, "voice", document={"a": 2}, expect=0)
        assert not voice.save(tx, "voice", document={"a": 3}, expect=0)
    with moved_store.read() as tx:
        assert voice.read(tx, "voice") == ({"a": 2}, 1)


def test_pg_records_and_a_queue_keep_their_order_and_claim_once(moved_pg):
    rules = forms.Records("delivery.webhook_rule", ("id",))
    queue = forms.Queue("delivery.pm_webhook_egress", ("address",))
    offers = forms.Records("printer.manual_map_offer", ("serial",))
    with moved_store.write() as tx:
        offers.put(tx, {"serial": "b", "share": True})
        offers.put(tx, {"serial": "a", "share": True})
        offers.put(tx, {"serial": "b", "share": False})
        assert [(r["serial"], r["share"]) for r in offers.rows(tx)] == [("a", True), ("b", False)]
        assert offers.delete(tx, {"serial": "a"}) == 1 and offers.get(tx, "a") is None
        assert rules.rows(tx, order=("seq",)) == [] and queue.rows(tx) == []


def test_pg_a_queue_row_is_claimed_once(moved_pg):
    queue = forms.Queue("delivery.pm_webhook_delivery", ("delivery_id",), json_columns=())
    subscriptions = forms.Records("delivery.pm_webhook_subscription", ("id",))
    with moved_store.write() as tx:
        subscriptions.add(tx, {"id": "s", "owner_id": "o", "url": "https://hook.invalid", "event_kinds": [],
                               "secret_fingerprint": "f", "secret_sha256": "h"})
        queue.add(tx, {"delivery_id": "d", "subscription_id": "s", "owner_id": "o", "event_kind": "k",
                       "idempotency_key": "i", "body": "{}", "status": "queued"})
    claim = dict(state="status", ready=("queued",), taken="sending", order=("seq",))
    with moved_store.write() as tx:
        assert [row["delivery_id"] for row in queue.claim(tx, **claim)] == ["d"]
    with moved_store.write() as tx:
        assert queue.claim(tx, **claim) == []


def test_pg_a_sealed_secret_is_not_clear_in_the_database(moved_pg):
    secret = forms.Sealed("O17")
    with moved_store.write() as tx:
        secret.put(tx, "private", "not-for-the-dump", actor="test")
    with moved_store.read() as tx:
        assert secret.get(tx, "private") == "not-for-the-dump" and secret.keys(tx) == ["private"]
        assert "not-for-the-dump" not in secret.records.get(tx, "private")["value_enc"]


def test_pg_a_master_key_rotation_moves_the_sealed_secrets_too(moved_pg):
    from spoolwarden.enterprise.store.repos import secrets as secrets_repo

    secret = forms.Sealed("O17")
    with moved_store.write() as tx:
        secret.put(tx, "private", "kept", actor="test")
    with moved_store.write("helper") as tx:
        secrets_repo.lock_encrypted(tx)
        before = secrets_repo.sealed_names(tx)
        assert list(before.values()) == ["sealed:O17:private"] and set(before) <= set(secrets_repo.list_encrypted(tx))
        secrets_repo.rotate_all_encrypted(tx, lambda stored: "enc:v1:BBBB", "root")
        assert list(secrets_repo.sealed_names(tx)) == ["enc:v1:BBBB"]


def test_pg_an_unreadable_document_is_not_read_as_nothing(moved_pg):
    voice = forms.Document("ops.hub_document", ("name",), body="doc", version="version", flag="unreadable")
    with moved_store.write() as tx:
        forms.Records("ops.hub_document", ("name",)).add(tx, {"name": "voice", "unreadable": True})
    with moved_store.write() as tx:
        with pytest.raises(forms.UnreadableDocument) as seen:
            voice.read(tx, "voice")
        assert voice.save(tx, "voice", document={"a": 1}, expect=seen.value.version)
        assert voice.read(tx, "voice") == ({"a": 1}, seen.value.version + 1)


def test_pg_two_workers_claiming_at_once_take_different_rows(moved_pg):
    queue = forms.Queue("delivery.pm_webhook_delivery", ("delivery_id",), json_columns=())
    with moved_store.write() as tx:
        forms.Records("delivery.pm_webhook_subscription", ("id",)).add(
            tx, {"id": "s", "owner_id": "o", "url": "https://hook.invalid", "event_kinds": [],
                 "secret_fingerprint": "f", "secret_sha256": "h"})
        for name in ("d1", "d2"):
            queue.add(tx, {"delivery_id": name, "subscription_id": "s", "owner_id": "o", "event_kind": "k",
                           "idempotency_key": name, "body": "{}", "status": "queued"})
    take = dict(state="status", ready=("queued",), taken="sending", order=("seq",), lease=("lease_until", 60),
                due="next_attempt_at")
    with moved_store.write() as first:
        one = queue.claim(first, **take)
        with moved_store.write() as second:
            two = queue.claim(second, **take)
    assert [r["delivery_id"] for r in one + two] == ["d1", "d2"]


def test_pg_an_expired_lease_is_claimed_again_and_a_running_one_is_not(moved_pg):
    queue = forms.Queue("delivery.pm_webhook_delivery", ("delivery_id",), json_columns=())
    with moved_store.write() as tx:
        forms.Records("delivery.pm_webhook_subscription", ("id",)).add(
            tx, {"id": "s", "owner_id": "o", "url": "https://hook.invalid", "event_kinds": [],
                 "secret_fingerprint": "f", "secret_sha256": "h"})
        queue.add(tx, {"delivery_id": "d", "subscription_id": "s", "owner_id": "o", "event_kind": "k",
                       "idempotency_key": "i", "body": "{}", "status": "queued"})
    take = dict(state="status", ready=("queued", "sending"), taken="sending", order=("seq",), lease=("lease_until", 60))
    with moved_store.write() as tx:
        assert len(queue.claim(tx, **take)) == 1 and queue.claim(tx, **take) == []
        tx.cur.execute("UPDATE delivery.pm_webhook_delivery SET lease_until = now() - interval '1 second'")
        assert len(queue.claim(tx, **take)) == 1


def test_pg_a_first_save_sets_the_version_where_the_table_has_no_default(moved_pg):
    policy = forms.Document("monitoring.environment_policy", ("scope", "authority"), body="document", version="revision")
    with moved_store.write() as tx:
        assert policy.save(tx, "local", "auth", document={"a": 1}, expect=None)
        assert policy.read(tx, "local", "auth") == ({"a": 1}, 0)


@contextlib.contextmanager
def _as_owner(cluster, dbname):
    """A transaction with direct access to the artifact tables, which the service and helper roles do not have."""
    import psycopg

    with psycopg.connect(cluster.conninfo(dbname=dbname, user="postgres")) as connection, connection.cursor() as cur:
        yield SimpleNamespace(cur=cur)


def test_pg_a_damaged_payload_chunk_is_not_returned(pg_cluster, pg_db):
    from spoolwarden.enterprise.store.errors import StoreError

    payload = forms.Payload("production.artifact_blob", "production.artifact_chunk")
    with _as_owner(pg_cluster, pg_db) as tx:
        digest = payload.put(tx, b"bytes")
        assert payload.put(tx, b"bytes") == digest and payload.get(tx, digest) == b"bytes"
        tx.cur.execute("SET session_replication_role = replica")     # past the trigger that keeps stored bytes as they are
        tx.cur.execute("UPDATE production.artifact_chunk SET data = %s", (b"other",))
        with pytest.raises(StoreError):
            payload.get(tx, digest)


def test_pg_two_writers_of_one_payload_both_commit(pg_cluster, pg_db):
    payload = forms.Payload("production.artifact_blob", "production.artifact_chunk")
    digests: list = []  # what each writer got

    def writer() -> None:
        with _as_owner(pg_cluster, pg_db) as tx:
            digests.append(payload.put(tx, b"shared"))

    with _as_owner(pg_cluster, pg_db) as tx:
        digests.append(payload.put(tx, b"shared"))
        other = threading.Thread(target=writer)
        other.start()
        other.join(1)           # it waits for this transaction
    other.join(30)
    assert len(digests) == 2 and len(set(digests)) == 1
