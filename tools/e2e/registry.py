"""Declarative scenario registry for tools/e2e."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ScenarioSpec:
    """Declarative specification of a single e2e scenario."""

    key: str
    title: str
    method: str
    needs: str | None


# The state each scenario starts from (E2E.prepare): "clean" no kit; "release" v1 on the fake release server;
# "server" this checkout's v1 installed by get.sh with spoolman,server,printers,web; "seeded" that plus the
# e2e pairing and the spool with its tag (what d leaves); None: the scenario sets itself up (f, h).
SCENARIO_SPECS: tuple[ScenarioSpec, ...] = (
    ScenarioSpec("a", "a) fake release server: get.sh install, tampered tarball, bad signature", "a_install", "clean"),
    ScenarioSpec("d", "d) manual add without AI (server mode, no API key)", "d_manual_add", "server"),
    ScenarioSpec("c", "c) fake 16-unit printer through the reader API", "c_printer", "seeded"),
    ScenarioSpec("b", "b) updater: check, update, hardware feed, rollback", "b_updater", "server"),
    ScenarioSpec("e", "e) station upgraded by the updater keeps its server address", "e_station", "release"),
    ScenarioSpec("f", "f) the last released tag: real update from it, real rollback to it", "f_cross_tag", None),
    ScenarioSpec("g", "g) backup zip, wipe, fresh install, restore: the same kit comes back", "g_backup_restore", "seeded"),
    ScenarioSpec("h", "h) storage locations: the old release's settings, upgraded to this checkout", "h_storage", None),
    ScenarioSpec("i", "i) the installer's port: 443 when free with the capability drop-in, 8710 when taken", "i_install_port", "clean"),
)

NEEDS: dict[str, str | None] = {spec.key: spec.needs for spec in SCENARIO_SPECS}
SCENARIOS: dict[str, tuple[str, str]] = {spec.key: (spec.title, spec.method) for spec in SCENARIO_SPECS}
