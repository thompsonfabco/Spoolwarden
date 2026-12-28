package com.thompsonfabco.spoolwarden.ui.spool

import androidx.activity.compose.BackHandler
import androidx.annotation.StringRes
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.AmsSlot
import com.thompsonfabco.spoolwarden.net.AmsUnit
import com.thompsonfabco.spoolwarden.net.AutoLoadResult
import com.thompsonfabco.spoolwarden.net.LoadResult
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.ui.ColorSwatch
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.NeedsHubReason
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.StatusKind
import com.thompsonfabco.spoolwarden.ui.components.StatusLabel
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwCollection
import com.thompsonfabco.spoolwarden.ui.components.SwIcon
import com.thompsonfabco.spoolwarden.ui.components.ScreenState
import com.thompsonfabco.spoolwarden.ui.components.SwSkeletonRows
import com.thompsonfabco.spoolwarden.ui.components.SwTile
import com.thompsonfabco.spoolwarden.ui.printers.PrinterHelp
import com.thompsonfabco.spoolwarden.ui.printers.sayText
import com.thompsonfabco.spoolwarden.ui.swatchColor
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.launch

/** The page of one load step: scrolls, centred, at most `columnMax` wide, the spool's summary row pinned at the top. */
@Composable
private fun LoadPage(spool: SpoolSummary?, modifier: Modifier, content: @Composable () -> Unit) {
    val space = SpoolwardenTheme.space
    Column(modifier.fillMaxSize()) {
        Column(
            Modifier.weight(1f).fillMaxWidth().verticalScroll(rememberScrollState()).padding(space.s4),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Column(Modifier.widthIn(max = SpoolwardenTheme.sizes.columnMax).fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(space.s3)) {
                spool?.let { SpoolRow(it) }
                content()
            }
        }
    }
}

@Composable
private fun Header(text: String) {
    Text(text, Modifier.semantics { heading() }, style = MaterialTheme.typography.titleLarge)
}

private fun statusOf(p: Printer): StatusKind = when (p.state) {
    Printer.STATE_CONNECTED -> StatusKind.Connected
    Printer.STATE_OFFLINE -> StatusKind.Offline
    else -> StatusKind.NeedsLook
}

/** What to do about a printer that is not connected, in the catalogue's words; null when nothing is wrong. */
@StringRes
internal fun fixText(state: String): Int? = when (state) {
    Printer.STATE_OFFLINE -> R.string.printers_fix_offline
    Printer.STATE_WRONG_CODE -> R.string.printers_fix_wrong_code
    Printer.STATE_NOT_CONFIGURED -> R.string.printers_fix_not_configured
    NEEDS_DEVELOPER_MODE -> R.string.printers_fix_developer_mode
    CERT_CHANGED -> R.string.printers_fix_cert_changed
    else -> null
}

private const val NEEDS_DEVELOPER_MODE = "needs_developer_mode"
private const val CERT_CHANGED = "cert_changed"

/**
 * Load into a printer, step 1: the configured printers. One that cannot take a load now is shown off with the
 * reason. With exactly one that can, the step is skipped ([onPick] with `skipped` true replaces this step).
 */
@Composable
fun LoadPrintersScreen(
    vm: LoadPrintersViewModel,
    spool: SpoolSummary?,
    onPick: (Printer, Boolean) -> Unit,
    onOpenPrinters: () -> Unit,
    onPairAgain: () -> Unit,
    modifier: Modifier = Modifier,
    online: Boolean = true,
) {
    val ui by vm.state.collectAsStateWithLifecycle()
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val pick by rememberUpdatedState(onPick)
    val only = ui.only
    LaunchedEffect(only?.id) { only?.let { pick(it, true) } }
    LoadPage(spool, modifier) {
        Header(stringResource(R.string.spool_load_which_printer))
        HubNoticeOf(ui.failure, onPairAgain)
        val printers = ui.printers
        // the states every Hub screen has; the skeleton rows are the loading state of this list
        ScreenState(
            loaded = printers != null,
            loading = ui.loading,
            isEmpty = printers?.isEmpty() == true,
            empty = {
                Text(stringResource(R.string.spool_load_no_printers), style = MaterialTheme.typography.bodyLarge)
                SwButton(stringResource(R.string.spool_load_open_printers), onOpenPrinters, kind = SwButtonKind.Quiet)
            },
            error = ui.failure?.let { hubFailureText(it) },
            onTryAgain = vm::load,
            offline = !online,
            loadedSecondsAgo = secondsSince(ui.loadedAt),
            skeleton = {
                Text(stringResource(R.string.spool_load_loading_printers), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
                SwSkeletonRows(SKELETON_ROWS)
            },
        ) {
            SwCollection(
                printers.orEmpty(), inset = space.s4, surface = true,
                tile = { _, p ->
                    val can = canTakeLoad(p)
                    val kind = statusOf(p)
                    // the reason it is off, as the row says it; Offline is said by its label
                    val why = if (!can && p.state != Printer.STATE_OFFLINE) fixText(p.state)?.let { stringResource(it) } else null
                    SwTile(
                        title = p.name,
                        description = listOfNotNull(p.name, p.shownModel, stringResource(kind.word), why).joinToString(", "),
                        actionLabel = stringResource(R.string.spool_load_choose),
                        onAction = { pick(p, false) },
                        subtitle = p.shownModel,
                        status = { StatusLabel(kind, small = true) },
                        enabled = can,
                    ) {
                        if (why != null) Text(why, style = MaterialTheme.typography.bodySmall, color = colors.muted)
                    }
                },
            ) { _, p ->
                val can = canTakeLoad(p)
                Row(
                    Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).clickable(enabled = can) { pick(p, false) },
                    horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically,
                ) {
                    Column(Modifier.weight(1f).padding(vertical = space.s2)) {
                        Text(p.name, style = MaterialTheme.typography.bodyLarge, color = if (can) colors.text else colors.muted)
                        StatusLabel(statusOf(p), small = true)
                        p.shownModel?.let { Text(it, style = MaterialTheme.typography.bodySmall, color = colors.muted) }
                        // the reason it is off; Offline is said by its label
                        if (!can && p.state != Printer.STATE_OFFLINE) {
                            fixText(p.state)?.let { Text(stringResource(it), style = MaterialTheme.typography.bodySmall, color = colors.muted) }
                        }
                    }
                    if (can) SwIcon(R.drawable.sw_ic_chevron, null, tint = colors.muted)
                }
            }
        }
    }
}

private const val SKELETON_ROWS = 3

/** "PETG · Bambu Lab PETG HF Orange · in use": the parts the printer or the inventory gave. */
@Composable
private fun slotLine(s: AmsSlot): String = listOfNotNull(
    if (PrinterHelp.slotWaiting(s)) stringResource(R.string.slot_waiting)
    else if (PrinterHelp.slotReading(s)) stringResource(R.string.common_reading)
    else if (PrinterHelp.slotUnknown(s)) stringResource(R.string.slot_unknown)
    else if (PrinterHelp.slotEmpty(s)) stringResource(R.string.common_empty)
    else s.type.ifBlank { null } ?: stringResource(R.string.printer_slot_unknown).takeIf { s.spool == null },
    s.spool?.name?.ifBlank { null }?.takeUnless { PrinterHelp.slotEmpty(s) },
    stringResource(R.string.slot_sensor_empty).takeIf { s.sensorEmpty },
    stringResource(R.string.spool_load_in_use).takeIf { s.active },
).joinToString(DOT)

/**
 * Load into a printer, step 2: the slots the printer reports, grouped by unit. [skipped] says step 1 was
 * skipped, so the printer is named here.
 */
@Composable
fun LoadSlotsScreen(
    vm: LoadSlotsViewModel,
    spool: SpoolSummary?,
    skipped: Boolean,
    onPick: (String) -> Unit,
    onPairAgain: () -> Unit,
    modifier: Modifier = Modifier,
    online: Boolean = true,
) {
    val ui by vm.state.collectAsStateWithLifecycle()
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val printer = ui.printer
    LoadPage(spool, modifier) {
        if (printer != null) {
            Header(stringResource(R.string.spool_load_which_slot, printer.name))
            if (skipped) Text(stringResource(R.string.spool_load_printer, printer.name), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
            fixText(printer.state)?.let { NoticeCard(NoticeKind.Warn, stringResource(it)) }
        }
        HubNoticeOf(ui.failure, onPairAgain)
        val slots = ui.slots
        ScreenState(
            loaded = slots != null,
            loading = ui.loading,
            isEmpty = slots?.isEmpty() == true,
            empty = { Text(stringResource(R.string.spool_load_no_slots), style = MaterialTheme.typography.bodyLarge) },
            error = ui.failure?.let { hubFailureText(it) },
            onTryAgain = vm::load,
            offline = !online,
            loadedSecondsAgo = secondsSince(ui.loadedAt),
            skeleton = {
                Text(stringResource(R.string.spool_load_loading_slots), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
                SwSkeletonRows(SKELETON_ROWS)
            },
        ) {
            val can = printer?.let(::canTakeLoad) == true
            // one list: Automatic first and selected on a printer the Hub can watch (A5), the slots under it; a tap goes on
            if (ui.auto) {
                SpoolPanel {
                    ChoiceRow(
                        stringResource(R.string.common_option_automatic), stringResource(R.string.spool_load_auto_hint), selected = isAuto(ui.selected.orEmpty()), enabled = can,
                    ) { onPick(AUTO_SLOT) }
                }
            }
            ui.units.filter { u -> u.slots.any { it.label.isNotBlank() } }.forEach { unit ->
                Text(
                    PrinterHelp.unitTitle(unit), Modifier.semantics { heading() },
                    style = MaterialTheme.typography.titleSmall, color = colors.muted,
                )
                SpoolPanel {
                    unit.slots.filter { it.label.isNotBlank() }.forEachIndexed { i, slot ->
                        if (i > 0) HorizontalDivider(color = colors.border, thickness = SpoolwardenTheme.sizes.hairline)
                        if (ui.auto) SlotRow(slot, ui.units, can, selected = ui.selected == slot.label) { onPick(slot.label) }
                        else SlotRow(slot, ui.units, can) { onPick(slot.label) }
                    }
                }
            }
        }
    }
}

/** A choice of the slot step that is not a slot of the printer: a radio row with its hint. */
@Composable
private fun ChoiceRow(title: String, hint: String, selected: Boolean, enabled: Boolean, onClick: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    Row(
        Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row)
            .selectable(selected, enabled = enabled, role = Role.RadioButton, onClick = onClick),
        horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically,
    ) {
        RadioButton(selected, onClick = null, enabled = enabled)
        Column(Modifier.weight(1f).padding(vertical = space.s2)) {
            Text(title, style = MaterialTheme.typography.bodyLarge, color = if (enabled) colors.text else colors.muted)
            Text(hint, style = MaterialTheme.typography.bodySmall, color = colors.muted)
        }
    }
}

@Composable
private fun SlotRow(slot: AmsSlot, units: List<AmsUnit>, enabled: Boolean, selected: Boolean? = null, onClick: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val waiting = PrinterHelp.slotWaiting(slot)
    val hex = PrinterHelp.slotHex(slot)
    // a waiting slot keeps its spool's colour when it is known, with the dashed ring
    val empty = PrinterHelp.slotEmpty(slot) && !PrinterHelp.slotUnknown(slot) && !(waiting && swatchColor(hex) != null)
    Row(
        Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).let {
            // with Automatic offered the rows sit in one list with it: a radio each, a tap goes on
            if (selected == null) it.clickable(enabled = enabled, onClick = onClick)
            else it.selectable(selected, enabled = enabled, role = Role.RadioButton, onClick = onClick)
        },
        horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically,
    ) {
        if (selected != null) RadioButton(selected, onClick = null, enabled = enabled)
        Text(
            PrinterHelp.slotLabel(slot, units), Modifier.widthIn(min = SpoolwardenTheme.sizes.slotLabel),
            style = SpoolwardenTheme.type.data, color = if (enabled) colors.text else colors.muted,
        )
        ColorSwatch(hex, empty = empty, waiting = waiting)
        Text(slotLine(slot), Modifier.weight(1f).padding(vertical = space.s2), style = MaterialTheme.typography.bodyMedium, color = if (enabled) colors.text else colors.muted)
        if (enabled && selected == null) SwIcon(R.drawable.sw_ic_chevron, null, tint = colors.muted)
    }
}

/** The rows of the Hub's preview of an Auto load: the hint and, when another spool was waiting, that it is replaced. */
@Composable
private fun AutoPlanRows(plan: AutoLoadResult) {
    val replaced = plan.replaces?.let { sayText(LoadTexts.replaces(LoadTexts.replacedName(it.name, it.spoolId))) }
    val lines = listOfNotNull(stringResource(R.string.spool_load_auto_hint), replaced)
    SpoolPanel {
        lines.forEachIndexed { i, line ->
            if (i > 0) HorizontalDivider(color = SpoolwardenTheme.colors.border, thickness = SpoolwardenTheme.sizes.hairline)
            Text(line, Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).padding(vertical = SpoolwardenTheme.space.s3), style = MaterialTheme.typography.bodyMedium)
        }
    }
}

/** The rows of the Hub's preview: the preset, the nozzle, where the spool now in the slot goes back to, and its problems. */
@Composable
private fun PlanRows(plan: LoadResult) {
    val none = stringResource(R.string.common_value_none)
    val lines = buildList {
        add(stringResource(R.string.spool_load_plan_preset, plan.preset?.name?.ifBlank { null } ?: none))
        val mm = plan.nozzleMm?.let { java.math.BigDecimal.valueOf(it).stripTrailingZeros().toPlainString() }
        when {
            plan.nozzleAssumed -> add(stringResource(R.string.spool_load_plan_nozzle_assumed, mm ?: DEFAULT_NOZZLE_MM))
            mm != null -> add(stringResource(R.string.spool_load_plan_nozzle, mm))
        }
        plan.movedBack.forEach { m ->
            val id = m.id?.toString()
            add(
                when {
                    id == null && m.location.isBlank() -> stringResource(R.string.spool_load_plan_goes_back_unnumbered_noplace, plan.slot.label)
                    id == null -> stringResource(R.string.spool_load_plan_goes_back_unnumbered, plan.slot.label, m.location)
                    m.location.isBlank() -> stringResource(R.string.spool_load_plan_goes_back_noplace, id, plan.slot.label)
                    else -> stringResource(R.string.spool_load_plan_goes_back, id, plan.slot.label, m.location)
                },
            )
        }
        addAll(plan.problems)
    }
    SpoolPanel {
        lines.forEachIndexed { i, line ->
            if (i > 0) HorizontalDivider(color = SpoolwardenTheme.colors.border, thickness = SpoolwardenTheme.sizes.hairline)
            Text(monoNumbers(line), Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).padding(vertical = SpoolwardenTheme.space.s3), style = MaterialTheme.typography.bodyMedium)
        }
    }
}

private const val DEFAULT_NOZZLE_MM = "0.4"

/**
 * Load into a printer, step 3: the Hub's preview, then the load. While it is written Back, the back arrow and
 * every other way out are ignored with the toast of 2.5 rule 2. [onFinished] runs once it is written (the spool
 * screen shows the result); [onDone] leaves after the connection dropped; [onOpenPrinter] opens the printer's screen.
 */
@Composable
fun LoadPreviewScreen(
    vm: LoadPreviewViewModel,
    spool: SpoolSummary?,
    slot: String,
    onBack: () -> Unit,
    onFinished: (SpoolResult) -> Unit,
    onDone: () -> Unit,
    onOpenPrinter: () -> Unit,
    onPairAgain: () -> Unit,
    modifier: Modifier = Modifier,
    online: Boolean = true,
) {
    val ui by vm.state.collectAsStateWithLifecycle()
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val toast = LocalToast.current
    val scope = rememberCoroutineScope()
    val wait = stringResource(R.string.common_load_wait)
    BackHandler(enabled = ui.writing) { scope.launch { toast?.show(wait) } }
    val finished by rememberUpdatedState(onFinished)
    LaunchedEffect(ui.finished) { ui.finished?.let { finished(it) } }
    LoadPage(spool, modifier) {
        val printer = ui.printer
        if (printer != null) {
            Header(if (isAuto(slot)) sayText(LoadTexts.autoTitle(printer.name)) else stringResource(R.string.spool_load_confirm_title, printer.name, slot))
        }
        if (ui.checking) Text(stringResource(R.string.common_checking), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
        HubNoticeOf(ui.failure, onPairAgain)
        // the states every Hub screen has; Try again asks the preview again, or sends the load again
        ScreenState(
            loaded = ui.ready,
            loading = ui.checking,
            // a refused or unknown write is never offered again as Try again
            error = ui.failure?.takeIf { !ui.failedWrite }?.let { hubFailureText(it) },
            onTryAgain = vm::check,
            offline = !online,
        ) {
            ui.plan?.let { plan ->
                PlanRows(plan)
                Text(stringResource(R.string.spool_load_confirm_text), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
            }
            ui.autoPlan?.let { AutoPlanRows(it) }
        }
        if (ui.failedWrite) ui.failure?.let { f -> hubFailureText(f)?.let { NoticeCard(NoticeKind.Bad, it) } }
        if (ui.pairingRefused) NoticeCard(NoticeKind.Bad, stringResource(R.string.spool_load_pairing_refused))
        if (ui.dropped) {
            NoticeCard(
                NoticeKind.Bad, stringResource(R.string.spool_load_dropped),
                actions = listOf(
                    SwAction(stringResource(R.string.spool_load_open_printer), onOpenPrinter),
                    SwAction(stringResource(R.string.status_done), onDone),
                ),
            )
        }
        if (!online) NeedsHubReason()
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(space.s2)) {
            SwButton(stringResource(R.string.common_back), onBack, enabled = !ui.writing)
            SwButton(
                stringResource(if (ui.writing) R.string.spool_load_loading else R.string.common_load), vm::load,
                kind = SwButtonKind.Main, enabled = ui.ready && !ui.checking && !ui.dropped && online, busy = ui.writing,
            )
        }
    }
}
