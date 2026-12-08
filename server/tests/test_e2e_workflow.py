"""The installer's end-to-end workflow: by hand, bounded, read-only token, and the cross-tag scenario is really in it."""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLOW = (ROOT / ".github/workflows/e2e.yml").read_text(encoding="utf-8")
RUN = (ROOT / "tools/e2e/run.sh").read_text(encoding="utf-8")
REGISTRY = (ROOT / "tools/e2e/registry.py").read_text(encoding="utf-8")
RUNNER = (ROOT / "tools/e2e/runner.py").read_text(encoding="utf-8")
FIXTURES = (ROOT / "tools/e2e/fixtures.py").read_text(encoding="utf-8")
SCENARIOS_ENT = (ROOT / "tools/e2e/scenarios_enterprise.py").read_text(encoding="utf-8")


def test_it_runs_only_by_hand_with_a_limit_and_a_read_only_token():
    trigger = FLOW.split("\non:", 1)[1].split("\npermissions:", 1)[0]
    assert "workflow_dispatch" in trigger and "push" not in trigger and "schedule" not in trigger
    assert "permissions:\n  contents: read\n" in FLOW and re.search(r"timeout-minutes: \d+", FLOW)


def test_it_has_the_tags_and_gives_the_previous_one():
    assert "fetch-depth: 0" in FLOW and 'run.sh --previous "$PREVIOUS"' in FLOW


def test_a_typed_tag_reaches_the_shell_only_through_the_environment():
    for block in re.findall(r"run: \|?\n?((?:.*\n)*?)(?=\n      - |\Z)", FLOW):
        assert "${{" not in block, block


def test_the_run_passes_previous_on_and_the_scenario_is_there():
    assert '"${PREVIOUS[@]}"' in RUN and '"f) ' in REGISTRY and "def f_cross_tag" in SCENARIOS_ENT


def test_every_scenario_names_the_host_state_it_starts_from_and_the_run_prepares_it():
    """f leaves the previous release installed and e a station: a scenario after them (g after f failed, 2026-11-09)
    must not inherit that. Each scenario names its state and the loop prepares it before running it."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    reg = importlib.import_module("tools.e2e.registry")
    scenarios = set(reg.SCENARIOS)
    needs = reg.NEEDS
    assert scenarios == set(needs) and {"a", "f", "g"} <= scenarios
    assert needs["g"] == "seeded" and needs["c"] == "seeded" and needs["a"] == "clean"
    loop = RUNNER.split("for key in want:", 1)[1]
    assert loop.index("e2e.prepare(key)") < loop.index("getattr(e2e, meth)()")
    assert '"--version", self.v1' in RUNNER.split("def prepare", 1)[1].split("def _seed", 1)[0]   # b made v2 the latest


def test_the_previous_tree_is_not_what_clean_up_takes_uninstall_from():
    assert '"$WORK"/tree-*/install/uninstall.sh' in RUN and 'f"previous-{tag}"' in FIXTURES


def _e2e_module():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    return importlib.import_module("tools.e2e.fixtures")


def test_wait_for_retries_a_refused_connection_and_names_the_cause(capsys):
    """FA-078: right after get.sh a service may not listen yet; a timeout says what the last try saw."""
    mod = _e2e_module()
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionRefusedError("refused")
        return "up"
    assert mod.wait_for(flaky, 5, 0.01, "the service") == "up" and len(calls) == 3

    def never():
        raise ConnectionRefusedError("refused")
    assert mod.wait_for(never, 0.05, 0.01, "the service") is None
    out = capsys.readouterr().out
    assert "waiting for the service" in out and "ConnectionRefusedError" in out
