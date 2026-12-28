# Print Management

Print Management is an optional Enterprise feature. It requires the Hub, Enterprise and an available Enterprise PostgreSQL database. Its capabilities depend on the locally approved profile, user permissions, configuration and printer qualification.

## Profiles

| Profile | Capabilities allowed by the profile |
|---|---|
| `observe_only` | Core observation |
| `manual_core` (default) | Core observation and manual execution |
| `manual_assignment_analytics` | Manual core, assignment, work orders, analytics and maintenance scheduling |
| `native_manual` | Manual assignment and analytics, companion submission and native slicer integration |
| `full_production` | Native manual capabilities plus automatic start, metering and environment integration |

A profile allows the corresponding capability checks; it does not establish that a particular printer, gateway or physical workflow is qualified. Webhooks are a separate [opt-in extension](print-management-webhooks.md). Multi-site edge gateways are not shipped.

## Check availability

On the Hub, run:

```bash
sudo spoolwarden print-management status
```

Check the active profile and any reported refusal. Do not bypass printer qualification, local activation, permissions or maintenance holds. Copying configuration to another machine is not sufficient to activate Print Management.

Switch Print Management on with `sudo spoolwarden features on print_management`; it offers Enterprise too.

## Stop new work before disabling or narrowing Print Management

1. On the Hub, run `sudo spoolwarden print-management drain`.
2. Run `sudo spoolwarden print-management status` and review the drain state. Pending, admitted and uncertain work is shown on the Hub page under **Production**, only after signing in (multi-user sign-in on).
3. Reconcile all admitted, running or uncertain work. Confirm physical printer state before treating an uncertain command as complete. Do not remove printer integrations that are still required for reconciliation.
4. Disable Print Management using `sudo spoolwarden features menu`, or apply the intended narrower configuration. The Hub refuses changes while work remains unresolved or the drain is unconfirmed.

For backup and database recovery, see [Enterprise administration](enterprise.md).

## End a drain

Run `sudo spoolwarden print-management end-drain` on the Hub, or press **End drain** under Production on the Hub page (it asks for the setup code). It is refused, with the reason, while a run, command or material reservation is open, a recovery hold is set, or closing job intake is not confirmed. A switched-off Print Management keeps its drain: switch it on first. Job intake stays closed until you run `sudo spoolwarden print-management admission-anchor --open-intake`; queued jobs wait until then.

## Historical maintainer record

The [0.7.5 release qualification runbook](https://github.com/thompsonfabco/Spoolwarden/blob/2392e97508aa3bb8c55630b1b69e729e003bd3cd/docs/print-management-release-runbook.md) is retained in Git history. It documents an older rollout and is not the capability matrix or release procedure for 0.8.0.
