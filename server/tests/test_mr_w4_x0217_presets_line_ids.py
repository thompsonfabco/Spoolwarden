"""RTA-X0217: `presets lines` marks each inventory filament ID so the line cannot read as a count."""
from __future__ import annotations

import test_builds as TB
import test_generate as TG
from test_cli_presets import run, sm  # noqa: F401  (sm is the fixture)
from test_presets_updates import env  # noqa: F401  (env is the fixture)

from spoolwarden.profiles import builds


def test_lines_name_the_filament_ids_as_ids(env, capsys):  # noqa: F811
    TB.synced(env)
    builds.run_build(env, now=TG.NOW)
    rc, out, _ = run(capsys, "presets", "lines")
    flat = " ".join(out.split())
    assert rc == 0 and "filament ids: #3, #17" in flat
    assert "filaments: " not in flat
