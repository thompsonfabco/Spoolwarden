from dataclasses import replace

import pytest

from fksync.sync_slicers import build_adapter_registry, get_adapter


def extra():
    return replace(get_adapter("prusa"), key="extra", tree_name="extra",
                   live_kind="extra_live", system_kind="extra_system",
                   server_live_hash_key="extra_live_hash", server_system_hash_key="extra_system_hash",
                   server_target_key="extra_target")


def test_extra_adapter_is_isolated():
    adapter = extra()
    registry = build_adapter_registry((adapter,))
    assert get_adapter("extra", adapters=registry) is adapter
    with pytest.raises(KeyError):
        get_adapter("extra")
    with pytest.raises(TypeError):
        registry["extra"] = adapter


@pytest.mark.parametrize("changes", [{"key": "prusa"}, {"tree_name": "../escape"},
                                    {"live_subpath": ("..",)}, {"live_kind": "live"},
                                    {"server_target_key": "prusa_target"}, {"tree_name": "PRUSA"}])
def test_conflicting_or_unsafe_adapter_rejected(changes):
    with pytest.raises(ValueError):
        build_adapter_registry((replace(extra(), **changes),))
