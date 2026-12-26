# Workshop operations

Use this guide at the Hub and the phone web app to trace a spool, plan a print, review costs and maintain a recoverable installation. For installation, pairing and the rest of the Hub controls, see the [Hub manual](hub-manual.md) and [user guide](user-guide.md).

## Inventory and intake

**Find a spool.** In **Spools**, open a spool and choose **Spool Passport and locator**. Read its last recorded location, the time of the movement when available, weight changes and linked usage. **Print locator** makes a paper copy. A shelf entry can outlive the spool’s last physical move. Use the earliest linked record and any warning about older unbound history to judge coverage. A QR label printed from the spool selection refers to that inventory generation. After a database replacement, refresh the list and print new labels.

**Add another spool of a known product.** Open its detail sheet in the phone web app and choose the duplicate action. Check the filament, count, weight and destination in the new intake draft, then preview and save. The new spool gets its own identity and tag. If the inventory changes while the draft is open, start again from the current spool. The separately installed web service needs its Hub pairing to verify the source of a duplicate. Ordinary adds still work with its configured inventory connection. In the add form, save defaults for material, net weight, count and sealed state on this browser. Product data and explicit draft entries take precedence.

**Keep a list you use often.** In **Favorites and saved searches**, add a favorite filament, or set search text, filters and spool order before saving a named search. Preferences belong to the signed-in account or standalone browser and the selected inventory. In the Spools menu choose **Print inventory sheet** or **Export filtered inventory**. Review the selection toggle and columns. The printable sheet includes spool number and location. CSV protects spreadsheet formula cells. Choose JSON when you need original text values.

**Review stock before ordering.** In the shopping list, select a product and enter a target, pending quantity and optional override in the displayed unit. Check remaining weight and the opened and sealed counts before downloading the shopping CSV. Unknown quantities need review. Purchasing and receiving are separate operator actions. Open **Inventory health** for issues including missing or duplicate tags, unknown mass and conflicting slot locations. Follow the spool link to correct a record or acknowledge that specific finding. Changed evidence can bring it back.

**Plan a print.** Expand **Spool recommendations**, select the exact product and enter demand. Review the eligible spool IDs, their known usable mass and the reason for their order. Review substitution groups explicitly. Under **Material availability and copy coverage**, enter demand per tool, fixed and per-copy purge, supports, safety margin and material-profile confirmation. Choose the printer and slot when requiring verified loaded stock. A missing fresh report leaves the loaded state unknown. Allowing manual swaps can change the result. These calculations use available physical stock. Scheduling, reservations and printer starts require their own controls.

The same panel offers recent use, inactive stock, partial-spool combinations, color palette, recall notices and suggested storage. Review lot coverage before acting on a recall and confirm a destination has room before moving stock. A last-use date depends on retained, attributable usage. Record a tare measurement only after verifying that spool is empty. Keep like packaging revisions together and inspect the range and quarantined measurements before applying a suggested tare to a new spool. Record manual print ratings with printer, profile revision and print conditions so future comparisons have context.

**Change several records or reverse one.** Select spools and preview the bulk operation. Confirm the reviewed rows. For NFC registration, scan and confirm one physical spool at a time. Check each row’s outcome before retrying remaining rows. In recent activity, use **Undo** where the event offers it. The Hub checks the current spool and expected state before reversing an eligible weight, move or checkout change. A stale or reused ID requires review. For a Bambu usage deduction within seven days, use its usage entry’s undo action. If a credit’s network result is uncertain, inspect the original inventory and weight history before any manual adjustment. Moonraker owns its recorded deductions.

## Overview and displays

Use **Customize dashboard** on **Overview** to show, hide and reorder available widgets. Restore the default layout if a card has gone missing. Personal layouts follow the signed-in account or the standalone browser. **Search the Hub** opens matching items the current reader can access. In **Settings → General**, select the browser’s weight, temperature and currency display. Reports retain their source units and currency. Changing how a currency is printed performs no exchange-rate conversion.

For a wall display, open **Read-only status display** in General settings, issue a pairing code, and open the displayed `/setup/display` address in a separate signed-out browser. Enter the code there. Revoke display sessions and unused codes in General settings if a display changes hands.

## Alerts

Open **Settings → Alerts** for the receiving channel. Set **Use quiet hours**, the IANA time zone and separate start and end times. Choose whether critical alerts may interrupt and whether to send a summary afterward. Snooze a condition for one hour, acknowledge it, or resume delivery. Repeated reports of an unchanged condition are grouped. Escalation, clearance and a later new incident are handled separately. Delivery settings belong to their recipient and channel. The activity history remains available during quiet hours. **Preset export failed** is a separate Hub alert that starts switched off.

## Analytics and reports

In **Analytics → Monthly operating report**, choose the month, time zone and optional printer. Open the printable report or download its CSV. Check the period, included sources, known mass, identified prints and unpriced records before using the totals. The report prices a recorded transaction using its historical spool or filament price, weight basis and declared currency. It shows costs separately by currency. Set **Currency of inventory prices** for the selected inventory before collecting future usage if its source prices lack currency. Optional overhead applies per identified print. A delayed print-history import uses its recorded completion time when available. Legacy transactions with insufficient source evidence can lack a price or reporting period.

Enable **Workshop activity digest** for a daily or weekly in-Hub summary and choose a time zone. The default is off. Use **Show report** after a period becomes due. Under **Printer utilization**, select one printer and the denominator. Observed busy and idle time answers how connected, classified time was used. Full elapsed capacity includes the whole reporting window. Check offline and unknown intervals alongside the percentage. Local hours include their UTC offset across clock changes.

## Printers and maintenance

Under **Printers**, open a printer’s **Actions → Printer care**. Record the installed capabilities and their source. Review the compatibility matrix for the inventory product, including temperature range and nozzle requirements. Missing guidance or capability evidence leaves the relevant check unknown.

Create a service schedule with the maintenance task, interval and model guidance. Choose days, known print hours or known grams. Enter a cumulative reading and its source when needed. After the work is done, use **Complete service** to record the date, parts, duration and notes. Reopen the log to check the completion and its counter baseline. Record manual downtime with start, end and reason. Classify a failed print against its recorded event. The connection history distinguishes observed online and offline minutes from gaps. Service completion records workshop maintenance and leaves print-management holds under their existing owner. [Maintenance ownership decision](architecture/printer-maintenance-ownership.md)

## Slicer presets

In **Slicer Presets**, select a slicer in the build card, choose **Preset field sources**, then select the preset. Review its build ID, field sources and installation state. Older builds can lack field history. Check the local Slicer Sync receipt before assuming a successful Hub build has been installed. For PrusaSlicer and SuperSlicer, follow the [installation and recovery instructions](user-guide.md#prusaslicer-and-superslicer).

## Storage environment

Enable **Environment monitoring** under **Features**, then open its card on **Overview**. Select the paired station, identify the installed sensor and enter its calibration offsets and source. Re-enroll after sensor replacement or a sequence reset. Review the raw readings, corrected values, observation quality and last report. Dew point and absolute humidity are derived from a usable temperature and relative-humidity observation. Battery status shows what the source last reported and when. Remaining battery life is unknown.

Enter material and optional variant thresholds with their reference, warning level and lower clear level. Set desiccant inspection intervals and record actual replacements. Review humidity history and spool exposure by station, material, time window or spool. Read known time, above-limit time and unknown intervals alongside any score. A possible cabinet opening inferred from humidity needs confirmation. A drying reminder or exposure estimate is an aid to inspection. To log drying, enter the spools, dryer location and temperature source, record the start, then confirm completion or mark interruption. A setpoint and a measured temperature are recorded separately. Operating the dryer remains a manual step. Deployment-specific retention, sensor behavior and physical drying outcomes require site qualification.

## Enterprise workshop

With Enterprise enabled, sign in and open **Analytics → Enterprise workshop**. Employee usage in the last 90 days and checkout history show the attribution source. Review unpriced and unattributed rows before allocating costs. Administrators can create department and project cost centers and select their allowed users. An eligible user selects a center for subsequent activity. Printer groups organize printers already visible to the reader. Deleting a group preserves its printers.

After an upgrade to Enterprise schema 9, review historical allocations in this report before using them for chargebacks. The 90-day window uses the recorded time of consumption. A usage record appears in that window only when its occurrence time is known. A delayed entry can belong to an earlier checkout even if someone else now holds the spool. The report assigns usage to an employee only when the retained history identifies a single applicable checkout for that inventory, spool and registration. Ambiguous ownership stays unattributed. Historical department and project come from the checkout record when available. Selecting a center today leaves earlier allocations unchanged.

Create a shift handoff for the recipient’s user ID and add a note. The recipient can review the recorded issues and maintenance items still visible to them and acknowledge receipt. Current permissions also govern access to older handoffs. Job priority and material reservation controls depend on the active [Print Management profile](print-management-release-runbook.md) and authorization. [Enterprise administration](enterprise.md)

## Health and diagnostics

On **Overview**, expand a failed check and select **Troubleshoot this check**. Follow its targeted steps, rerun the check after correcting the underlying issue, and use **Logs** to collect a Hub report when authorized. Expand **Operations diagnostics and history** to enable sampling or check the configured inventory connection. Review the observation window, paired-device reports and capacity trend for each available store. Missing filesystem headroom or too little growth evidence leaves the forecast unknown. In **Logs → Activity**, filter settings changes to inspect recorded changes to supported fields. Credentials and secret values are excluded.

## Backups

In **Settings → Backups and restore**, open **Actions** for a retained archive. **Check integrity** verifies the archive against its manifest. **Run isolated restore** extracts into private temporary storage, checks the available inventory database and removes the temporary files. An encrypted archive requires its matching configured backup password for these checks. Without the key, the result is unverified. Check the reported inventory coverage. A remotely operated inventory needs its own backup and restoration procedure.

For an Enterprise dump, review its integrity and the independent database drill result. Copying a dump in the isolated test leaves that archive’s PostgreSQL restore unverified. A live managed restore changes the inventory generation; refresh inventory views and recheck saved references afterward. Restored webhook configurations remain disabled and queued deliveries are revoked. Review each destination before explicitly enabling it. For a live restore, follow the backup and recovery instructions and retain the archive and its password separately. [Hub manual](hub-manual.md#9-settings)

## Updates

Open **Updates** or run `sudo spoolwarden update --check` to inspect the available release. For an installation, allow active work to finish and ensure each configured printer can supply a fresh idle status. If verification fails, restore the provider connection and retry. For an applicable managed database or Enterprise migration, make a verified backup within 24 hours for the current generation. Resolve insufficient staging space or an incompatible rollback format before proceeding. An update or rollback is also refused, before anything is stopped, when a needed Python package cannot be downloaded (fix the network, proxy or package mirror), when the program's disk has no room for the new program, or when a local database has too little room for the release's migration (free space on the named disk). The installer checks the signed package and coordinates with managed writers. Automatic updates start off. [Update and rollback commands](user-guide.md#update)

## Webhook integrations

In **Settings → General → Event webhook subscriptions**, an authorized administrator can select public Hub-start, Hub-update or backup events and enter an HTTPS destination. Subscriptions start empty. For an intended private destination, explicitly allow its exact private IP. Save the signing key when shown and configure the receiver to verify the HMAC-SHA256 signature over the original request body against the `sha256=` value in the `X-Spoolwarden-Signature` header. Keep this key out of URLs and logs.

Deduplicate at the receiver using the delivery ID in the body and the `Idempotency-Key` header. The envelope contains the event kind, event ID and timestamp. Use **Recent delivery outcomes** to distinguish queued, delivered, denied, revoked and exhausted deliveries. Automatic retries stop after four attempts. Editing a subscription rotates its signing key. Disabling it revokes outstanding sends. Enterprise delivery rechecks the issuer’s current authorization and requires a supported direct HTTPS configuration.
