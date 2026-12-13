"""RTA-X0158: a PC that once uploaded Bambu Studio presets and now syncs Orca Slicer only gets a build with Bambu
Studio presets and no Orca Slicer preset. The Hub still counts the Bambu Studio presets, so only this PC can tell:
it refuses the build with `empty_build` and reports that class to the Hub."""
import orca_fixture
from sw_sync import store, sync, sync_io, treehash
from test_orca_sync import N, OINFO, OPRESET, OrcaClient, _zip
from test_sync import PRESET, STAMP, T0

OLD_LIVE = "b" * 64  # the Bambu Studio folder this PC uploaded before it went Orca-only


def test_orca_only_pc_reports_a_build_without_orca_presets(tmp_path):
    orca = orca_fixture.make(tmp_path / "appdata", presets={N: (OPRESET, OINFO)},
                             install=tmp_path / "pf" / "OrcaSlicer 2.5.0",
                             opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    olive = treehash.tree_hash(orca.user_filament)
    osys = sync.zips.orca_system(orca)[1]
    base = {"owner": "dev1", "you": "dev1", "live_hash": OLD_LIVE, "system_hash": "c" * 64,
            "orca_live_hash": None, "orca_system_hash": None, "orca_target": True, "build": None, "installed": None}
    first = OrcaClient(dict(base))
    assert sync.run_once(first, None, dirs, running=lambda: True, now=T0, orca=orca,
                         orca_running=lambda: False) == "uploaded"

    z = _zip(stamp=STAMP, live_hash=OLD_LIVE, orca_live_hash=olive, base={"Acme PLA @BBL H2D": PRESET}, orca={})
    state = {**base, "orca_live_hash": olive, "orca_system_hash": osys,
             "build": {"stamp": STAMP, "live_hash": OLD_LIVE, "orca_live_hash": olive, "presets": 1}}
    c = OrcaClient(state, build_zip=z)
    assert sync.run_once(c, None, dirs, running=lambda: True, now=T0 + 60, orca=orca,
                         orca_running=lambda: False) == "refused"
    assert sync_io.load_state(dirs)["last"]["code"] == "empty_build"
    assert ("heartbeat", "empty_build") in c.calls
    assert not any(call[0] == "installed" for call in c.calls)
