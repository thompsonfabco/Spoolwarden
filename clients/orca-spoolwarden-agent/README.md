# Orca Spoolwarden Agent (`orca-spoolwarden-agent`)

Standalone, separately distributable `PrinterAgentBase` adapter for Orca Slicer.
Never imported by `server/spoolwarden/`.

## Security & Contract Guarantees

- **Unique Agent Identity**: Registers as `spoolwarden` with collision detection and per-endpoint unique HTTPS origins.
- **No Placeholder Passwords**: Rejects 8-digit numeric placeholder passwords (`AT-059`); requires scoped service-account tokens (`fka_...`).
- **Strict TLS on HTTP & WSS**: Enforces `ssl.CERT_REQUIRED`, `check_hostname=True`, `TLSv1.2+`, and optional mTLS (`AT-058`).
- **Off-UI-Thread Bounded Queue**: Dispatches network work off the UI thread with monotonic `generation_id` and `None` callback guards on `detach` and `verify_job` (`AT-050`, `AT-051`, `AT-060`, `AT-064`).
- **Raw G-Code / Motion / Heater Override**: Overrides raw motion/heating/G-code methods to return `-7010` / `-7020` (`AT-062`).
- **Resume on the Hub**: If the Hub refuses a resume with `422 circuit_required`, the agent returns `-7020` and directs the user to resume on the Hub. Older Hubs that accept the command still return success.
- **Normalized Status & Stale Clearing**: Maps `gateway-status.json` snapshots to Orca's native `print` JSON envelope and clears stale state on disconnect or endpoint switch; a temperature or heater target that the Hub does not know is then `null`, never 0, and one that the Hub's stale frame still gives is passed on (`AT-045`, `AT-063`). In every other frame, live or with an unknown connection, a temperature, heater target, progress or remaining time that the Hub does not know is `null` too. Orca keeps its last number for a `null` reading. A new print therefore has progress 0 from its start until its first reading, when the agent has heard the end of the print before it, an idle printer or the new print's preparing. A print the agent first sees under way without that, for example because the agent started during it, has `null` progress until its first reading, and Orca shows its last number until then.
- **Permission Denial & Reinstall Recovery**: Handles denied plugin network grants and reinstall cleanly with explicit re-enrollment (`AT-061`).
