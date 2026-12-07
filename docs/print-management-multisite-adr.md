# ADR: Multi-Site Gateway Feasibility Design (`PM-705` / `edge_design`)

- **Status:** Design-Only Feasibility ADR (Not Deployed)
- **Ticket / Capability:** `PM-705` / `edge_design`
- **Target Profile Baseline:** `manual_core` (profile revision `8`, `edge_design` disabled)
- **Related Anchors:** `server/filament_kit/plugins/print_management/plugin.py`, `server/filament_kit/plugins/print_management/service.py`, `server/filament_kit/plugins/print_management/admission_anchor.py`, `server/filament_kit/plugins/print_management/control_gate.py`, `docs/print-management-release-runbook.md`

---

## 1. Scope & Explicit Non-Goals

This document is a **design-only feasibility Architecture Decision Record (ADR)** evaluating how a future multi-site edge gateway could operate under Spoolwarden Print Management's trust, safety, and isolation invariants.

**Explicit Non-Goals & Negative Guarantees (Current Release):**
- **NO edge deployment:** No edge agent binary, container, systemd unit, or remote site gateway runtime is shipped or deployed.
- **NO high-availability (HA) claim:** Neither the central Hub nor any proposed edge agent claims active-active failover, automatic leader election, or uninterrupted print admission during outages.
- **NO cross-site automatic dispatch:** Jobs, plates, or work orders are never automatically re-routed or dispatched across sites. Every site assignment and physical actuation remains explicitly scoped and operator-authorized.
- **NO new runtime routes, CLI commands, or database tables:** `PLUGIN.api_routes` and `PLUGIN.commands` introduce zero `edge` or `/sites` runtime endpoints or CLI subcommands, and no multi-site schema migrations are added.

---

## 2. Outbound Authenticated Edge Agent

Remote manufacturing sites must connect to the central Hub without exposing inbound network surfaces at the site perimeter.

1. **Outbound-Only Control Plane:** A future site edge agent initiates an outbound **TLS 1.2+ mutual-TLS (`strict_mtls`)** connection to the central Hub. The central Hub never dials into a remote site.
2. **Zero Inbound Firewall Ports:** Remote site firewalls require zero inbound listening ports for Spoolwarden control, telemetry, or media relay.
3. **Non-Routable Site Subnets:** Site-local printer and camera VLANs/subnets remain private and non-routable from the central Hub. The central Hub addresses logical site-scoped endpoint identifiers, never raw printer LAN IP addresses.
4. **Protocol & Framing Discipline:** Control frames travel over the authenticated outbound stream with explicit per-message sequence numbers, bounded payload sizes, and server-side schema validation before reaching any site-scoped state projection.

---

## 3. Separate Identity & Trust Boundary

A compromised remote site or edge agent must never become a pivot into the central Hub or into other sites.

1. **Dedicated Edge Cryptographic Identity:** Each site edge agent authenticates with a per-site X.509 client certificate issued by a dedicated **Edge Agent CA** that is cryptographically distinct from:
   - Operator user sessions (cookie/bearer tokens),
   - Local service accounts and host admin credentials, and
   - Dedicated inventory-writer CAs (`inventory-authority`).
2. **Site-Scoped RBAC / RLS Tuple:** Every central Hub projection and authorization check for edge-reported state is bound to the composite scope tuple:
   `site_id` + `owner_id` + `project_key` + `pool_id`.
3. **Compromise Containment:**
   - An edge agent credential is valid **only** for its bound `site_id`.
   - A compromised edge agent **cannot** read or mutate records belonging to any other `site_id`.
   - A compromised edge agent **cannot** alter central policy, profile selection (`_PROFILES`), capability gates, admission rules, or global fleet exclusion qualifications.
   - Certificate revocation or `site_id` suspension on the central Hub immediately terminates the outbound stream and rejects subsequent reconnects without affecting other sites.

---

## 4. Local Fencing & Readiness Authority

Physical safety and hardware state are strictly local properties of the site where the printers reside.

1. **Site-Local Admission Epoch Anchor:** Each site maintains its own local admission epoch anchor (`admission_anchor` semantics). Restore, host clone, or unverified config copy at a site rotates/holds that site's local epoch closed until an authorized local operator clears the recovery hold with recorded evidence.
2. **Authoritative Local Hardware Fencing:** Local hardware readiness, physical E-stop, enclosure interlocks, and electrical circuit fencing (`circuits`) remain authoritative at the site.
3. **No Central Bypass:** The central Hub **cannot** override or bypass:
   - Site-local printer readiness checks,
   - Configuration-drift floors (mismatched `config_digest` / `registry_generation`), or
   - Site-local maintenance locks (`maintenance` / `draining`).
4. **Immediate Local Precedence:** A local operator E-stop, physical disarm, or local `drain` takes immediate local precedence over any pending or in-flight central Hub instruction.

---

## 5. Network Partition Model

Multi-site links are assumed to be intermittently partitioned. Safety requires failing closed for new work while preserving safe observation of already-running prints.

1. **Behavior During Hub Disconnect:**
   - **In-flight supervised prints:** Continue safely under site-local observation and local safety interlocks; local telemetry/receipts are buffered within bounded local storage for post-partition audit.
   - **New admissions & actuations:** All new job admissions, auto-start latches, remote start/resume actuations, and cross-boundary control grants **fail closed** (`DISARMED` / `HELD`).
2. **Post-Partition Recovery:**
   - Re-establishing the outbound `strict_mtls` session does **not** trigger silent replay of queued central commands.
   - Any command or admission whose acknowledgement was uncertain across the partition boundary transitions to `uncertain` / `HELD` and requires **explicit operator reconciliation** before new work is admitted to the affected printer or site.

---

## 6. Site Data Residency & Artifact Authorization

Raw production artifacts and LAN media must not leak outside the site boundary by default.

1. **Default Local Residency:** Raw G-code artifacts, local camera frames, and raw printer-LAN telemetry remain within the site boundary. The central Hub receives only bounded status projections, metadata summaries, and audit receipts unless an explicit transfer lease is granted.
2. **Signed Content-Addressed Transfer Leases:** Cross-boundary artifact transfers require a short-lived, signed, content-addressed transfer lease binding:
   - `sha256` (content digest of the artifact),
   - `site_id` (authorized source/target site),
   - `expires_at` (strict expiry timestamp), and
   - `admission_epoch` (active site admission epoch at lease issuance).
3. **Bounded Media Relay:** Camera and media streams terminate locally at the site gateway. Any remote operator view must use a bounded, ticketed, time-limited outbound relay initiated by the edge agent—never exposing printer LAN IP addresses, credentials, or direct LAN routes to the central Hub or browser clients.

---

## 7. Failure Ownership Matrix

| Failure Domain | Primary Owner | Required Behavior & Boundary |
|---|---|---|
| **Site physical safety** (E-stop, thermal runaway, enclosure interlock, power circuit) | **Site Operator & Local Fencing** | Local hardware/operator disarm takes immediate precedence; edge agent and central Hub cannot override. |
| **Site VLAN / ACL isolation** (printer/camera subnet segmentation, outbound-only firewall) | **Site Network Administrator** | Zero inbound ports; printer/camera LANs remain non-routable from central Hub. |
| **Edge agent outage** (process crash, host reboot, local disk full) | **Site Operator** | In-flight prints continue locally; new remote admissions fail closed (`DISARMED` / `HELD`); no automatic failover. |
| **Central Hub outage / WAN partition** | **Central Platform / Site Operator** | Existing site prints continue under local observation; new admissions fail closed; post-partition requires explicit operator reconciliation. |
| **Artifact store corruption** (`sha256` mismatch, missing chunk, tampered file) | **Site Storage / Central Audit** | Transfer lease and print staging reject digest mismatches; affected job held for operator inspection. |
| **Restore / rollback fencing** (VM snapshot restore, host clone, config rollback) | **Site & Central Operators** | Local admission epoch rotates/holds closed (`--recover`); never widens active capabilities; requires recorded evidence to clear. |

---

## 8. Future Proof Gates (Exit Criteria Before Any Implementation)

No runtime code, database migration, CLI command, or API route for `edge_design` may be enabled or shipped until all of the following proof gates are satisfied and signed off:

1. **Partition Drill:** Simulated Hub-to-edge WAN partition verifies in-flight prints continue safely under local observation, all new admissions and auto-start latches fail closed (`DISARMED` / `HELD`), and reconnect performs zero silent command replay.
2. **Separate-CA mTLS Compromise Containment Test:** Compromised or revoked per-site edge certificate from Site A is verified unable to access or mutate Site B state, unable to escalate to operator/admin privileges, and unable to alter central policy or admission rules.
3. **Local Fencing Precedence Test:** Local E-stop, local maintenance lock, and configuration-drift floor are verified to reject central Hub start/resume/admit requests immediately with deterministic fail-closed status.
4. **Restore-While-Partitioned Never-Wider Test:** Restoring a site edge host or central Hub backup while partitioned verifies the admission epoch rotates/holds closed and never widens enabled capabilities or clears recovery holds without recorded operator evidence.
5. **Explicit Operator-Approved Profile Revision:** A new profile revision explicitly enabling `edge_design` is reviewed, qualified against physical hardware and network VLAN fixtures, and approved by the site/central operator—preserving `manual_core` (rev `8`) unaltered.
