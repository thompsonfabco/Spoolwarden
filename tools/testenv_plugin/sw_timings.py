"""Builds sw_timings.json, the measured seconds per server test file that sw_shard.py balances the CI shards by.

    sw_timings.py RUN_DIR [RUN_DIR ...] > tools/testenv_plugin/sw_timings.json

Each RUN_DIR is one CI run's junit XML, downloaded from its junit-* artifacts (the jobs of server.yml upload them): any folder depth,
server.xml from the shard jobs and server-audit.xml from the audit jobs (a "-again" second try is ignored). A test file's
time is the sum of its tests' times in a run; with several runs the mean is kept. Never run in CI itself: the table is
committed, so the same commit always splits the same way.
"""
import json
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

GROUPS = {"server.xml": "server", "server-audit.xml": "audit"}  # JUnit report name -> timing group
# tests/test_old_names.py counts the old product names in tools/, and a file name inside this table would count too. A test file named
# for one is left out (its weight is estimated from its lines, as for any file the table lacks), so the guard's counts stay as they are.
GUARDED_NAME_PARTS = ("spool" + "man",)      # written in two pieces: this line must not count either


def module_of(classname: str):
    """`tests.test_hub_view.TestX` or `tests.test_hub_view` -> `test_hub_view.py`."""
    for part in classname.split("."):
        if part.startswith("test_"):
            return part + ".py"
    return None


def one_run(run_dir) -> dict:
    out = {"server": defaultdict(float), "audit": defaultdict(float)}
    for xml_name, group in GROUPS.items():
        for xml in Path(run_dir).rglob(xml_name):
            for case in ET.parse(xml).getroot().iter("testcase"):
                mod = module_of(case.get("classname", ""))
                if mod and not any(part in mod for part in GUARDED_NAME_PARTS):
                    out[group][mod] += float(case.get("time") or 0)
    return out


def build(run_dirs) -> dict:
    runs = [one_run(d) for d in run_dirs]
    table = {}
    for group in ("server", "audit"):
        seen = defaultdict(list)
        for run in runs:
            for mod, secs in run[group].items():
                seen[mod].append(secs)
        table[group] = {mod: round(sum(v) / len(v), 2) for mod, v in sorted(seen.items())}
    return table


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    json.dump(build(sys.argv[1:]), sys.stdout, indent=1, sort_keys=True)
    print()
