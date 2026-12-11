"""RTA-X0090: the GPU tier's base-model download goes under the state dir, the one place the service may write.

The unit runs as a user with no home and ProtectHome=true, so the default Hugging Face cache ($HOME/.cache) cannot be
written and the GPU tier could never load. snapshot_download now gets a cache_dir under SPOOLWARDEN_VISION_STATE_DIR,
and the unit and the installer's unit text set HF_HOME to the same place."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from spoolwarden_vision.gpu_tier import pipeline

VISION = Path(__file__).resolve().parents[1]  # services/vision, root of the unit and installer texts


class _Stop(Exception):
    pass


def test_the_download_cache_is_under_the_state_dir(tmp_path, monkeypatch):
    seen = {}

    def fake_download(**kw):
        seen.update(kw)
        raise _Stop

    monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(snapshot_download=fake_download))
    state = tmp_path / "state"
    monkeypatch.setenv("SPOOLWARDEN_VISION_STATE_DIR", str(state))
    pipeline._VERIFIED_BASE_CACHE.clear()
    manifest = tmp_path / "base-model.json"
    manifest.write_text(json.dumps({"model_id": "org/model", "revision": "abc", "files": {"a.json": {}}}))
    with pytest.raises(_Stop):
        pipeline.verify_pinned_base_model(manifest)
    assert Path(seen["cache_dir"]) == state / "hf-cache"


@pytest.mark.parametrize("rel,home", [
    ("install/systemd/spoolwarden-vision.service", "HF_HOME=/var/lib/spoolwarden-vision/hf-cache"),
    ("install/spoolwarden-vision.sh", "HF_HOME=${STATE_DIR}/hf-cache"),
])
def test_the_unit_text_sets_hf_home_under_the_state_dir(rel, home):
    assert f"Environment={home}\n" in (VISION / rel).read_text(encoding="utf-8")
