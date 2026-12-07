# Orca Spoolwarden Agent (`orca-spoolwarden-agent`)

Standalone, separately distributable `PrinterAgentBase` adapter for Orca Slicer.
Never imported by `server/filament_kit/`.

## Security & Contract Guarantees

- **Unique Agent Identity**: Registers as `spoolwarden` with collision detection and per-endpoint unique HTTPS origins.
- **No Placeholder Passwords**: Rejects 8-digit numeric placeholder passwords (`AT-059`); requires scoped service-account tokens (`fka_...`).
- **Strict TLS on HTTP & WSS**: Enforces `ssl.CERT_REQUIRED`, `check_hostname=True`, `TLSv1.2+`, and optional mTLS (`AT-058`).
- **Off-UI-Thread Bounded Queue**: Dispatches network work off the UI thread with monotonic `generation_id` and `None` callback guards on `detach` and `verify_job` (`AT-050`, `AT-051`, `AT-060`, `AT-064`).
- **Raw G-Code / Motion / Heater Override**: Overrides raw motion/heating/G-code methods to return `-7010` / `-7020` (`AT-062`).
- **Normalized Status & Stale Clearing**: Maps `gateway-status.json` snapshots to Orca's native `print` JSON envelope and clears stale state on disconnect or endpoint switch (`AT-045`, `AT-063`).
- **Permission Denial & Reinstall Recovery**: Handles denied plugin network grants and reinstall cleanly with explicit re-enrollment (`AT-061`).
