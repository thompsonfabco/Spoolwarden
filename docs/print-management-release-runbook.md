# Print Management Release Runbook (`manual_core` rev 8)

## 1. Release Baseline & Frozen Profile

- **Product Version:** `0.7.5` (`server/spoolwarden/__init__.py`)
- **Baseline -> Integration Commits:** `e301d79109` (`Release Spoolwarden 0.7.5`) -> `79b090288a` (`Implement revision 3 workshop operations and verify end-to-end flows`)
- **Frozen Release Profile:** `manual_core` (profile revision `8`)
- **Enabled Capabilities:** `core`, `manual_execution`
- **Disabled / Unselected Capabilities (`observe_only` narrows to `core` only):** `companion_submission`, `native_slicer`, `assignment`, `work_orders`, `auto_start`, `analytics`, `metering`, `maintenance_schedule`, `environment`, `webhooks`, `edge_design`, `cura_profile`, `prusalink_client_profile`, `bambu_research`
- **Ticket & Gate Disposition Summary (`76` total):** `manual_core` software and simulated verification implemented and verified across `32` applicable tickets (`44` unselected Stage 3–6 / extension tickets disabled and refused via `AT-092` / `AT-098`); physical hardware gates (`AT-006`, `AT-013`, `AT-034`, `AT-088` physical, `AT-089` hardware) remain unexecuted/blocked pending physical printer bench sign-off.
- **`full_production` Status:** Rejected at `service.validate_config()`, `service.validate_transition()`, and `config.save()`. Cannot be enabled without completing all missing Stage 3–6 qualification gates and regenerating profile applicability.

---

## 2. Framework Anchors & Boundary Contracts

| Anchor | Location | Contract |
|---|---|---|
| Plugin descriptor | `server/spoolwarden/plugins/print_management/plugin.py` (`PLUGIN`) | Registers opt-in `print_management` module (`depends=("server", "enterprise")`), `/api/production/v1/*` routes, CLI subcommands, Hub tabs, and 4 maintenance tasks. |
| Profile & policy admission | `server/spoolwarden/plugins/print_management/service.py` (`_PROFILES`, `require_capability`, `policy_record`, `next_approval`, `validate_transition`) | Enforces `observe_only` / `manual_core`, local activation marker (`PRINT_MANAGEMENT_MARKER`), non-demo mode, and live Enterprise PostgreSQL reachability before I/O. |
| Admission epoch anchor | `server/spoolwarden/plugins/print_management/admission_anchor.py` | Binds durable intake and dispatch to a host-local admission epoch; rotated/held closed on restore or clone (`--recover`), opened explicitly (`--open-intake`), cleared with recorded evidence (`--clear-recovery-hold --evidence ...`). |
| Control gate interlock | `server/spoolwarden/plugins/print_management/control_gate.py` (`acquire_printer`) | Fails closed on `draining`, `observe_only`, maintenance lock, or PostgreSQL outage; never restricts unmanaged (`print_management` off) workflows. |
| Webhook allowlist (`PM-704`) | `server/spoolwarden/webhooks.py` (`KINDS`, `_public_event`, `configure`) | Permits only `hub.started`, `hub.updated`, `backup.finished`, `backup.failed`. Rejects all private production events (`owner_id`, `project_id`, `employee_id`, `cost_center_id`, `private`, non-`hub` subjects, non-public scopes). `/api/production/v1/webhooks` is unmounted (`404`). |
| Edge design (`PM-705`) | N/A (not shipped) | No edge tunnel, multi-site runtime, or `/api/production/v1/edge*` / `/api/production/v1/sites` routes exist. |

---

## 3. CI, Testbox & Verification Commands

### Server & Full Suite (`tools/testenv.sh` and `.github/workflows/server.yml`)

CI runs `tools/testenv.sh` across partitioned jobs on `testbox-linux` (with PostgreSQL 16–18 binaries available and `v0.3.0` tag fetched for `test_rollback_modules`):

```bash
# Non-browser server shards (1..6)
bash tools/testenv.sh --shard 1/6

# Browser audit shards (1..4)
bash tools/testenv.sh --shard audit:1/4

# Other suites (pc-sync, printer-pack, design tokens, get.sh, root tests, shellcheck)
bash tools/testenv.sh --only pc-sync,other,get --root --lint
```

### Targeted PM-706 Release Verification

```bash
# Syntax and variable-comment maintainability check
py -3 -m py_compile server/tests/test_print_management_pm706_release.py
py -3 tools/check_maintainability.py --var-comments --include-tests --changed-only

# Run PM-706 release compatibility, drain/rollback, and refusal matrix tests
pytest server/tests/test_print_management_pm706_release.py
```

---

## 4. Release Packaging & Ed25519 Signing (`tools/make_release.sh`, `tools/sign_release.py`, `.github/workflows/release.yml`)

1. **Pre-tag checks (`.github/workflows/release.yml`):**
   - Tag `v<MAJOR>.<MINOR>.<PATCH>` must be an ancestor of `origin/main` (unless the repository variable `SPOOLWARDEN_RELEASE_ANY_BRANCH` is `1`; the old `FK_RELEASE_ANY_BRANCH` is still accepted).
   - Tag version must match `__version__` in both `server/spoolwarden/__init__.py` and `pc-sync/sw_sync/__init__.py`.
   - `release-notes/v<version>.md` must exist and be non-empty.
   - All `server.yml` test jobs must pass on the tagged commit before build/signing begins.

2. **Build release tarball & assets (`tools/make_release.sh`):**
   ```bash
   # Builds dist/spoolwarden-<version>.tar.gz (plus bambu_hardware.xml, klipper_hardware.xml, fk-printer-pack.tar.gz)
   # Set FK_NO_APP=1 only for non-APK server tarball verification.
   bash tools/make_release.sh
   ```

3. **Verify `get.sh` carries `release.py` and sign `SHA256SUMS` (`tools/sign_release.py`):**
   ```bash
   # Sync embedded release.py into get.sh if PUBKEY changed
   python3 tools/sign_release.py sync-get

   # Generate checksums over release assets and sign with Ed25519 private key (FK_RELEASE_KEY or --key-file)
   (cd dist && sha256sum spoolwarden-<version>.tar.gz spoolwarden.apk \
     spoolwarden-sync-setup-<version>.exe spoolwarden-sync-linux-x86_64-<version>.tar.gz \
     get.sh bambu_hardware.xml klipper_hardware.xml fk-printer-pack.tar.gz library.tar.gz > SHA256SUMS)
   python3 tools/sign_release.py sign dist/SHA256SUMS
   ```
   `sign_release.py sign` refuses to write `SHA256SUMS.sig` if `FK_RELEASE_KEY` does not match `PUBKEY` in `server/spoolwarden/release.py` (and `get.sh`).

---

## 5. Compatibility, Recovery & Extension-Family Rollback Limits

- **Enterprise PostgreSQL Required:** `print_management` requires `server=true`, `enterprise=true`, and a reachable Enterprise PostgreSQL store. Unreachable PostgreSQL fails closed (`503` / `ControlBlocked`).
- **Demo Mode Incompatibility:** Enabling `demo` mode disables `print_management` admission and CLI execution before DB access.
- **No Unreviewed Config Copy / Restore Activation:** Copying `config.json`/`config.xml` to another host without matching `PRINT_MANAGEMENT_MARKER` (`service.policy_record`) leaves `print_management` inactive. Restoring or cloning a host rotates/holds the admission epoch closed (`admission-anchor --recover`) until an operator clears the recovery hold with recorded evidence.
- **Extension-Family Retention During Drain:** `printers` and `klipper` family flags recorded in the local `policy_record` cannot be removed while `print_management` is active or has unresolved drain work (`validate_transition` / `next_approval` enforce retaining observation dependencies until `production_drain_clear()` returns `True`).
- **Profile Downgrade / Narrowing:** Narrowing `manual_core -> observe_only` requires an active drain (`draining=True`) and `production_drain_clear() == True` first.

---

## 6. `print-management drain` Rollback Procedure

Use this procedure to safely stop new admissions, reconcile in-flight work, and disable `print_management` without losing observation or corrupting device state:

1. **Enter Drain Mode (as root):**
   ```bash
   sudo spoolwarden print-management drain
   ```
   This sets `print_management.draining = true`, updates `PRINT_MANAGEMENT_MARKER` (`reconcile_print_policy=True`), and closes admission intake (`admission_anchor.close_intake`).

2. **Verify Drain State & Retained Observation:**
   ```bash
   spoolwarden print-management status
   ```
   Expected output reports `"state": "DRAINING"`. Pre-admission dispatch endpoints (`/stage`, `/start`, `/resume`) return `503`, while read-only observation (`/jobs`, `/fleet`, `/events`) and `/commands/{id}` remain available (`200`).

3. **Reconcile or Cancel In-Flight Work:**
   - Inspect uncertain commands via `GET /api/production/v1/commands/{id}`.
   - Issue `POST /api/production/v1/attempts/{id}/pause` or `/cancel` if physical stop is required.
   - Reconcile admitted/uncertain attempts via `POST /api/production/v1/attempts/{id}/reconcile` with `revision`, `target_state`, and `evidence`.

4. **Disable `print_management` (or Narrow to `observe_only`):**
   - Once `ctx.production_drain_clear()` is `true`, save the updated configuration with `modules.print_management = false` (or `print_management.profile = "observe_only"`).
   - If `production_drain_clear()` is `false`, `config.save()` refuses the transition (`"print management has unresolved work or an unconfirmed drain"`).
