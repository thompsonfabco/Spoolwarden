"""A receipt whose `released` is not a list of preset names is a damaged one (D1119)."""
import json
import types

import pytest

from sw_sync import export_install


@pytest.mark.parametrize("released, sound", [([], True), (["A preset.json"], True), ("A preset.json", False),
                                             ([1], False), ({"a": 1}, False)])
def test_released_is_a_list_of_names(released, sound):
    adapter = types.SimpleNamespace(schema_version=3, format="json", name="Slicer")
    raw = json.dumps({"version": 1, "schema_version": 3, "destination": "d", "owned": {}, "released": released})
    if sound:
        assert export_install._parse(raw, adapter)["released"] == released
    else:
        with pytest.raises(ValueError):
            export_install._parse(raw, adapter)
