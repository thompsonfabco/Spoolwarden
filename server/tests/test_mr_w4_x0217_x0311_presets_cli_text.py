"""RTA-X0217: `presets lines` printed "filaments: 2" under a line, which reads as a count while it is the inventory
filament id #2; it now says "filament ids: #2". RTA-X0311: the help showed the scope of `presets updates` and
`presets accept-updates` as required, `(--line ID | --all)`, while the commands take it as optional (bare = all);
the help now shows `[--line ID | --all]`, as the commands parse it."""
from __future__ import annotations

import test_builds as TB
import test_generate as TG
from test_cli_presets import run, sm  # noqa: F401  (sm is the fixture)
from test_presets_updates import env  # noqa: F401  (env is the fixture)

from spoolwarden import cli
from spoolwarden.cli import help_text
from spoolwarden.profiles import builds


def test_lines_name_the_filament_ids_as_ids(env, capsys):  # noqa: F811
    TB.synced(env)
    builds.run_build(env, now=TG.NOW)
    rc, out, _ = run(capsys, "presets", "lines")
    flat = " ".join(out.split())
    assert rc == 0 and "filament ids: #3, #17" in flat
    assert "filaments: " not in flat


def _rows(command):
    return [row for row in help_text._COMMAND_TABLE if row[0].startswith(f"`presets {command} ")]


def test_help_shows_the_scope_as_optional(capsys):
    assert [r[0] for r in _rows("updates")] == ["`presets updates [--line ID \\| --all]`"]
    assert [r[0] for r in _rows("accept-updates")] == ["`presets accept-updates [--line ID \\| --all]`"]
    assert cli.main(["help", "--markdown"]) == 0
    md = capsys.readouterr().out
    assert "presets updates [--line ID \\| --all]" in md and "presets updates (--line" not in md
    assert "presets accept-updates [--line ID \\| --all]" in md and "presets accept-updates (--line" not in md


def test_the_commands_take_no_scope_as_all(env, capsys):  # noqa: F811
    TB.synced(env)
    builds.run_build(env, now=TG.NOW)
    rc, _, err = run(capsys, "presets", "updates")
    assert rc == 0 and "required" not in err
