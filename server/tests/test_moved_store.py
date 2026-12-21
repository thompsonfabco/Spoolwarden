"""The shared layer of the moved stores: the mode choice and one round trip for each table form."""
from __future__ import annotations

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
<<<<<<< HEAD
=======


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
>>>>>>> db/line
