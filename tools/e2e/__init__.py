"""End-to-end test harness package for Spoolwarden (run by tools/e2e/run.sh)."""
from __future__ import annotations

from tools.e2e.fixtures import Fail, Releases, Run, Skip
from tools.e2e.registry import NEEDS, SCENARIO_SPECS, SCENARIOS, ScenarioSpec
from tools.e2e.runner import E2E, main

__all__ = [
    "E2E",
    "Fail",
    "NEEDS",
    "Releases",
    "Run",
    "SCENARIOS",
    "SCENARIO_SPECS",
    "ScenarioSpec",
    "Skip",
    "main",
]
