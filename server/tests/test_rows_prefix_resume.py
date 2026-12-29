"""A prefix-only change that stopped during the moves: finishing it must not rename the container set."""
import copy

import pytest

from spoolwarden import csv_io, storage, storage_api as api
from test_s1_data_locations_csv import HEAD, FakeSm, _saved, state_env  # noqa: F401


class Stops(FakeSm):
    """The inventory of the first attempt: the process ends after this many moves."""
    left = 1        # the moves that still succeed

    def patch(self, path, body):
        super().patch(path, body)
        self.left -= 1
        if not self.left:
            raise KeyboardInterrupt


@pytest.mark.parametrize("moved", [1, 2])
def test_finishing_a_prefix_change_keeps_the_set_name(state_env, moved):  # noqa: F811
    _saved()
    sm = Stops(["Box 01", "Box 02"])
    sm.left = moved
    with pytest.raises(KeyboardInterrupt):
        csv_io.import_locations(HEAD + "Box,containers,,3,Annex ,any,,no,no,no\n", sm=sm, dry_run=False)
    storage._cache = None
    assert storage.load().rename_pending and storage.load().locations[1].name == "Box"
    again = FakeSm([s["location"] for s in sm.spools])
    base = api.current_view(again)["locations"]
    assert api.save(again, {"base_locations": base, "locations": copy.deepcopy(base)})["saved"]
    storage._cache = None
    row = storage.load().locations[1]
    print("PREFIX RESUME", moved, row.id, repr(row.name), repr(row.container_prefix()), again.spools)
    assert [s["location"] for s in again.spools] == ["Annex 01", "Annex 02"] and not storage.load().rename_pending
    assert row.container_prefix() == "Annex " and row.id == "loc-2"
    assert row.name == "Box", "only the prefix was changed, the set itself was renamed"
