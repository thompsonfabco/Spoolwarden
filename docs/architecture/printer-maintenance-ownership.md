# Decision record for printer maintenance ownership

**Status.** This decision records the separation between Printer Care service facts and Print Management authority. See [Print Management](../print-management-release-runbook.md) for the current runtime and profile limits. Historical qualification evidence is not physical-printer sign-off.

## Decision

Printer Care owns the service schedule, cumulative meter and service-completion records for a configured printer. The printer ID and schedule UUID identify a schedule. Each completion has its own immutable request UUID, printer, model, schedule, actor, record time, service time, meter unit, observed baseline and source where available, parts, duration and notes. Repeating the same request from the same actor returns the recorded result. Reusing its UUID with a different actor or payload is refused. A completion updates the named schedule’s baseline. [Printer Care implementation](../../server/spoolwarden/printer_care.py)

Print Management owns the production maintenance lock, checklist, approval and clearance decisions described by PM-605 and PM-210. A due reminder, manual completion, locally observed idle printer, or handoff acknowledgement carries no authority to release a hold, authorize dispatch or start equipment. Print Management is now an optional runtime in this repository. Its own authority, rather than the Printer Care completion record, governs production clearance. [Print Management plugin](../../server/spoolwarden/plugins/print_management/plugin.py)

## Current readers and writers

| Entry point | Authority and effect |
| --- | --- |
| Printer Actions → Printer care | The guarded Hub route resolves a configured printer and identifies the verified account or local setup actor. The POST handler calls the printer-domain writer. It checks schedule identity, time, inputs and replay receipts before publishing the atomic printer record. [Route](../../server/spoolwarden/setup_console/printer_care_tab.py) |
| Scheduled maintenance | With printers enabled, the Hub registers the hourly `printers.service-due` task. Its callback is `printer_care.due_check`. It refreshes eligible existing schedules using observed busy time and retained usage. Enterprise and demo skip the automatic meter refresh. The cadence ledger records task execution. Service records remain in the per-printer store. [Task registration](../../server/spoolwarden/core/maintenance.py) |
| Enterprise shift handoff | The workshop reader snapshots authorized schedule references and their then-current status. Its read path checks current printer access before exposing the snapshot. A recipient acknowledgement records receipt of the handoff. [Workshop reader](../../server/spoolwarden/enterprise/workshop.py) |

The Hub stores these facts under its state directory in `printer-care/<hash-of-printer-ID>.json`. Clients go through the authenticated owner. Missing hours or grams leave due status unknown until a baseline and current reading are available. A changed meter source establishes its own baseline. Read access and service-recording rights follow the applicable Hub and Enterprise permissions.

## Integration and acceptance

A future PM adapter should consume the printer ID, schedule ID and completion ID as references, obtain the service facts from their owner, and evaluate its own active interlock and checklist in the caller’s fresh authorization context. Any requested clearance must go through the PM-owned action. Record clearance with the associated completion reference so the two actions can be audited independently.

Before enabling that adapter, the printer and PM owners must agree on reference stability, read permissions, retention, replay and recovery semantics. Demonstrate that a manual completion under an active hold leaves the hold active, that an unauthorized caller cannot clear it by replaying the completion, and that a separately authorized PM clearance links to the original completion without writing a second service record. These cross-owner scenarios require the actual external runtime. Standalone service scheduling and local completion can be used independently. [Operator guide](../workshop-operations.md#printers-and-maintenance)
