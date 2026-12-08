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
# "server" this checkout's v1 installed by get.sh with server,printers,web (native inventory); "seeded" that plus the
# e2e pairing and the spool with its tag (what d leaves); None: the scenario sets itself up (f, h, v1-v8).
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
    ScenarioSpec("v1", "V1) fresh guided install: no Spoolman anywhere, empty inventory, first spool", "v1_fresh_guided", None),
    ScenarioSpec("v2", "V2) fresh non-interactive and custom list: no Spoolman entry or prompt", "v2_fresh_flags", None),
    ScenarioSpec("v3", "V3) all-in-one, station-only and Enterprise fresh installs", "v3_modes", None),
    ScenarioSpec("v5", "V5) import content check against the fixture Spoolman", "v5_import_content", None),
    ScenarioSpec("v6", "V6) the previous native release updated to this checkout: store identical, meta file made", "v6_native_update", None),
    ScenarioSpec("v6b", "V6b) a previous native release updated by a release whose install.sh fails: the updater restores it", "v6b_update_fails", None),
    ScenarioSpec("v7", "V7) API import from the remote fixture: self-signed certificate, active writer, import anyway", "v7_remote_api", None),
    ScenarioSpec("v7b", "V7b) a foreign process on the listener port: the Klipper listener switch is refused", "v7b_foreign_listener", None),
    ScenarioSpec("v8", "V8) file import against API import of the same data", "v8_file_vs_api", None),
)

NEEDS: dict[str, str | None] = {spec.key: spec.needs for spec in SCENARIO_SPECS}
SCENARIOS: dict[str, tuple[str, str]] = {spec.key: (spec.title, spec.method) for spec in SCENARIO_SPECS}
