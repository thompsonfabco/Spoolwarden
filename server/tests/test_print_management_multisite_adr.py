"""PM-705 multi-site gateway feasibility design (edge_design) ADR and negative boundary tests."""
from __future__ import annotations

from pathlib import Path

from spoolwarden.plugins.print_management.plugin import PLUGIN

_REPO_ROOT = Path(__file__).resolve().parents[2]  # Repository root containing docs/ and server/.
_ADR_PATH = _REPO_ROOT / "docs" / "print-management-multisite-adr.md"  # PM-705 feasibility ADR document.
_REQUIRED_SECTIONS = (
    "Scope & Explicit Non-Goals",
    "Outbound Authenticated Edge Agent",
    "Separate Identity & Trust Boundary",
    "Local Fencing & Readiness Authority",
    "Network Partition Model",
    "Site Data Residency & Artifact Authorization",
    "Failure Ownership Matrix",
    "Future Proof Gates",
)  # Mandatory architectural sections in the PM-705 feasibility ADR.
_REQUIRED_CONTRACTS = (
    "strict_mtls",
    "TLS 1.2+",
    "site_id",
    "owner_id",
    "project_key",
    "pool_id",
    "DISARMED",
    "HELD",
    "sha256",
    "admission_epoch",
    "Partition Drill",
    "Separate-CA mTLS Compromise Containment Test",
    "Local Fencing Precedence Test",
    "Restore-While-Partitioned Never-Wider Test",
    "Explicit Operator-Approved Profile Revision",
)  # Key security, fencing, partition, residency, and proof-gate terms.
_REQUIRED_NEGATIVE_STATEMENTS = (
    "NO edge deployment",
    "NO high-availability (HA) claim",
    "NO cross-site automatic dispatch",
    "NO new runtime routes, CLI commands, or database tables",
)  # Explicit negative non-goals required for design-only PM-705 acceptance.


def test_multisite_adr_exists_with_required_sections_and_non_goals() -> None:
    """Verify the PM-705 feasibility ADR exists and documents all required sections and non-goals."""
    assert _ADR_PATH.is_file(), f"Missing PM-705 ADR at {_ADR_PATH}"
    content = _ADR_PATH.read_text(encoding="utf-8")

    for section in _REQUIRED_SECTIONS:
        assert section in content, f"Missing required ADR section: {section}"

    for contract in _REQUIRED_CONTRACTS:
        assert contract in content, f"Missing required ADR contract term: {contract}"

    for statement in _REQUIRED_NEGATIVE_STATEMENTS:
        assert statement in content, f"Missing explicit negative statement: {statement}"


def test_plugin_exposes_zero_edge_or_sites_routes_and_commands() -> None:
    """Verify PM-705 design-only scope adds zero edge or /sites runtime routes or CLI commands."""
    route_paths = [route.path for route in PLUGIN.api_routes]
    assert route_paths, "Expected PLUGIN.api_routes to be populated"
    for path in route_paths:
        lower_path = path.lower()
        assert "edge" not in lower_path, f"Unexpected edge route in PLUGIN.api_routes: {path}"
        assert "/sites" not in lower_path, f"Unexpected /sites route in PLUGIN.api_routes: {path}"

    command_names = [" ".join(cmd.path) for cmd in PLUGIN.commands]
    assert command_names, "Expected PLUGIN.commands to be populated"
    for name in command_names:
        lower_name = name.lower()
        assert "edge" not in lower_name, f"Unexpected edge command in PLUGIN.commands: {name}"
        assert "sites" not in lower_name, f"Unexpected sites command in PLUGIN.commands: {name}"
