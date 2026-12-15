"""Preset callers distinguish an unavailable catalog from a datastore refusal."""
from __future__ import annotations

import json
import os

import pytest
import test_builds as tb
import test_generate as tg
from test_presets_updates import LID, env  # noqa: F401 (fixture)

from spoolwarden import cli, datastore_mode as dm, library, output
from spoolwarden.profiles import builds, index


def test_catalog_refusal_is_not_a_missing_product(monkeypatch):
    filament = {"vendor": {"name": "Sunlu"}, "id": 7}
    build = {"lines": {}, "filaments": {}}
    refusal = dm.DatastoreRefused("sealed_source")

    def refused():
        raise refusal

    monkeypatch.setattr(library, "load", refused)
    with pytest.raises(dm.DatastoreRefused) as error:
        index._line_of(filament, build)
    assert error.value is refusal
    build["filaments"]["7"] = LID
    assert index._line_of(filament, build) == LID

    def broken():
        raise ValueError("invalid library")

    monkeypatch.setattr(library, "load", broken)
    build["filaments"].clear()
    assert index._line_of(filament, build) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows uses HOME without seals")
@pytest.mark.parametrize("args", [("set-parent", LID, "Generic PLA"), ("restore-deleted",)])
def test_rebuild_seal_refuses_before_changing_presets(env, capsys, args):
    tb.synced(env)
    assert builds.run_build(env, now=tg.NOW)["ok"]
    root = tb.profiles_dir()
    original = (root / "lines.xml").read_bytes()
    request = root / "rebuild-request"
    previous = request.read_bytes() if request.exists() else None
    seal = dm.seal_path(request)
    seal.write_text("cutover", encoding="utf-8")
    capsys.readouterr()
    rc = cli.main(["presets", *args, "--json"], sm_factory=lambda: env)
    reply = json.loads(capsys.readouterr().out)
    assert rc == output.FAILED and reply["ok"] is False
    assert reply["code"] == dm.REFUSAL_CODE and reply["reason"] == "sealed_source"
    assert reply["action"] and reply["fix"] == reply["action"]
    assert str(root) not in json.dumps(reply)
    assert (root / "lines.xml").read_bytes() == original
    assert not (root / "restore-deleted").exists()
    assert (request.read_bytes() if request.exists() else None) == previous


@pytest.mark.skipif(os.name == "nt", reason="Windows uses HOME without seals")
def test_shared_restore_refuses_before_leaving_a_flag(env):
    root = tb.profiles_dir()
    root.mkdir(parents=True, exist_ok=True)
    dm.seal_path(root / "rebuild-request").write_text("cutover", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as error:
        builds.restore_deleted_next()
    assert error.value.reason == "sealed_source"
    assert not (root / "restore-deleted").exists()
