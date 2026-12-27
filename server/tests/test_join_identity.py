"""Joined read paths. Synthetic native SQLite and real persisted storage intent."""
import pytest
from spoolwarden import inventory_identity as identity, storage, storage_api as api
from test_storage_authority import BIRTH, Client, client
from test_storage_api import listing


def partial(tmp_path, monkeypatch, state):
    storage.save(listing())
    sm = Client(tmp_path / "partial.db", ("Annex", "Rack 1"))
    if state == "rotated":
        from spoolwarden import inventory_backends
        sm.base_url = inventory_backends.NATIVE_URL
    path = identity._epoch_path("native", sm.base_url, False)
    plan = {"renames": [["Rack 1", "Annex", False]],
            "spools": [[sid, "Rack 1", "Annex"] for sid in (1, 2)]}
    if state not in ("legacy", "none"):
        plan["registered"] = {1: BIRTH[1], 2: BIRTH[2]}
        if state.startswith("registration"):
            sm.inventory_backend_key = None
            if state == "registration-changed":
                plan["registered"][2] = BIRTH[3]
        else:
            plan["authority"] = identity.client_authority(sm)
            if state == "missing":
                path.unlink()
            if state == "rotated":
                identity.rotate(dict(inventory_backend="native", spoolman_url=sm.base_url),
                                expected=plan["authority"])
    if state != "none":
        storage.set_rename_plan(plan)
    monkeypatch.setattr(storage, "_cache", None)
    monkeypatch.setattr(api, "_job", None)
    def snapshot():
        return storage._file().read_bytes(), sm.get("spool"), path.read_bytes() if path.exists() else None
    original = snapshot()

    def unchanged():
        assert not sm.moves
        assert snapshot()[:2] == original[:2]
        if state in ("none", "legacy"):
            # Ordinary listing retains its first-use behavior.
            assert path.exists()
        else:
            assert snapshot()[2] == original[2]
    return sm, unchanged


@pytest.mark.parametrize("state", ["matching","missing","rotated","registration",
                                    "registration-changed","legacy","none"])
def test_projection(client, tmp_path, monkeypatch, state):
    sm, unchanged = partial(tmp_path, monkeypatch, state)
    page = api.display_view(sm)
    body = {"locations":page["locations"]}
    target = "Rack 1" if state == "none" else "Annex"
    row = next(x for x in page["locations"] if x["name"] == target)
    if state in ("missing","rotated","registration-changed"):
        reason = "storage_error_inventory_identity" if state == "missing" else "storage_error_inventory_mismatch"
        kind = "unverified" if state == "missing" else "mismatch"
        assert page["counts_refusal"]["inventory_reason"] == kind
        assert page["counts_refusal"]["message"] == api.say(reason)
        assert page["counts_refusal"]["action"] == api.say("storage_fix_review_inventory")
        assert page["counts_unavailable"] and all(x["used"] is None for x in page["locations"])
        with pytest.raises(api.StorageRefused) as error:
            api.preview(sm, body)
        assert error.value.status == 409
        assert error.value.inventory_reason == kind
        assert api.say("storage_fix_review_inventory") in str(error.value)
        assert api.say("storage_fix_review_inventory") in api.job_state()["error"]
    else:
        assert not page["counts_unavailable"]
        assert row["used"] == (1 if state == "none" else 2)
        preview = api.preview(sm, body)
        assert preview["ok"] and preview["locations"] == page["locations"]
    unchanged()


@pytest.mark.parametrize("fault",["away","lost","store","transport"])
def test_bound_rows(client,tmp_path,monkeypatch,fault):
    from spoolwarden import datastore_mode
    from spoolwarden.inventory_client import InventoryError
    sm, unchanged=partial(tmp_path,monkeypatch,"matching")
    rows=sm.get("spool")
    original=sm.get
    refused=datastore_mode.DatastoreRefused("sealed_source","/private")
    def changed(key):
        if fault=="store":
            raise refused
        if fault=="transport":
            raise InventoryError("offline",500)
        if fault=="away":
            return [rows[0],dict(rows[1],location="Overflow")]
        return rows[:1]
    monkeypatch.setattr(sm,"get",changed)
    data=api.display_view(sm)
    body={"locations":data["locations"]}
    if fault=="away":
        assert api.preview(sm,body)["locations"]==data["locations"]
        counts={r["name"]:r["used"] for r in data["locations"]}
        assert counts["Annex"]==counts["Overflow"]==1
    else:
        assert data["counts_unavailable"] and all(x["used"] is None for x in data["locations"])
        if fault=="store":
            assert data["counts_refusal"]==datastore_mode.refusal_fields(refused)
        elif fault=="transport":
            assert "counts_refusal" not in data
        with pytest.raises({"store":datastore_mode.DatastoreRefused,"transport":InventoryError,
                            "lost":api.StorageRefused}[fault]):
            api.preview(sm,body)
    monkeypatch.setattr(sm,"get",original)
    unchanged()
