package com.thompsonfabco.spoolwarden.ui.printers.components

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.AmsSlot
import com.thompsonfabco.spoolwarden.net.AmsUnit
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.net.SlotSpool
import com.thompsonfabco.spoolwarden.ui.ColorSwatch
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwIcon
import com.thompsonfabco.spoolwarden.ui.components.SwSheet
import com.thompsonfabco.spoolwarden.ui.printers.Note
import com.thompsonfabco.spoolwarden.ui.printers.PanelDivider
import com.thompsonfabco.spoolwarden.ui.printers.PrinterHelp
import com.thompsonfabco.spoolwarden.ui.printers.PrinterPanel
import com.thompsonfabco.spoolwarden.ui.printers.PrinterScreenTokens
import com.thompsonfabco.spoolwarden.ui.printers.PrinterUiState
import com.thompsonfabco.spoolwarden.ui.printers.ResultLine
import com.thompsonfabco.spoolwarden.ui.printers.Say
import com.thompsonfabco.spoolwarden.ui.printers.sayText
import com.thompsonfabco.spoolwarden.ui.printers.spoolHeadline
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlin.math.roundToInt

@Composable
internal fun SlotsPanel(state: PrinterUiState, onSlot: (AmsSlot) -> Unit) {
    val units = state.status?.ams.orEmpty()
    PrinterPanel(title = stringResource(R.string.printers_col_slots), padded = false) {
        if (units.isEmpty()) {
            Text(
                stringResource(R.string.spool_load_no_slots), Modifier.padding(SpoolwardenTheme.space.s4),
                color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodyMedium,
            )
        }
        units.forEach { unit -> UnitGroup(unit, onSlot) }
        state.status?.reused.orEmpty().forEach {
            Text(it, Modifier.padding(SpoolwardenTheme.space.s4), style = MaterialTheme.typography.bodyMedium)
        }
        state.slotNote?.let { Box(Modifier.padding(SpoolwardenTheme.space.s3)) { SlotResult(it, state.slotAlso) } }
    }
}

@Composable
private fun UnitGroup(unit: AmsUnit, onSlot: (AmsSlot) -> Unit) {
    val space = SpoolwardenTheme.space
    Text(
        PrinterHelp.unitTitle(unit), Modifier.padding(horizontal = space.s4, vertical = space.s2).semantics { heading() },
        color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.labelLarge,
    )
    unit.slots.forEach { slot ->
        PanelDivider()
        SlotRow(slot) { onSlot(slot) }
    }
}

@Composable
private fun SlotRow(slot: AmsSlot, onClick: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val empty = PrinterHelp.slotEmpty(slot)
    val spool = slot.spool
    val material = slot.type.ifBlank { spool?.material.orEmpty() }
    val waiting = PrinterHelp.slotWaiting(slot)
    val headline = if (waiting) {
        stringResource(R.string.slot_waiting)
    } else if (PrinterHelp.slotReading(slot)) {
        stringResource(R.string.common_reading)
    } else if (PrinterHelp.slotUnknown(slot)) {
        stringResource(R.string.slot_unknown)
    } else if (PrinterHelp.slotUnidentified(slot)) {
        stringResource(R.string.printer_slot_unknown)
    } else if (empty) {
        stringResource(R.string.common_empty)
    } else {
        listOfNotNull(material.ifBlank { null }, spool?.name?.ifBlank { null }).joinToString(SEPARATOR)
            .ifBlank { stringResource(R.string.printer_slot_unknown) }
    }
    val left = spool?.remainingWeight?.let { stringResource(R.string.printer_slot_left, it.roundToInt()) }
    val open = stringResource(R.string.a11y_action_open)
    Row(
        Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).clickable(onClickLabel = open, onClick = onClick)
            .padding(horizontal = space.s4, vertical = space.s2),
        horizontalArrangement = Arrangement.spacedBy(space.s3),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(slot.label, Modifier.width(SpoolwardenTheme.sizes.slotLabel), style = SpoolwardenTheme.type.data)
        ColorSwatch(PrinterHelp.slotHex(slot), empty = empty && !waiting && !PrinterHelp.slotUnknown(slot), waiting = waiting)
        Column(Modifier.weight(1f)) {
            Text(headline, style = MaterialTheme.typography.bodyLarge)
            if (left != null) Text(left, color = colors.muted, style = SpoolwardenTheme.type.dataSmall)
            if (slot.sensorEmpty) SensorEmpty()
        }
        if (slot.active) {
            Text(stringResource(R.string.slot_in_use), color = colors.accentText, style = MaterialTheme.typography.labelMedium)
        }
        SwIcon(R.drawable.sw_ic_chevron, null, tint = colors.muted)
    }
}

@Composable
private fun SensorEmpty() {
    Text(
        stringResource(R.string.slot_sensor_empty),
        color = SpoolwardenTheme.colors.muted, style = SpoolwardenTheme.type.dataSmall,
    )
}

/** What a tap on a slot offers (05-android-app 9.5): its spool, or to load one. */
@Composable
internal fun SlotSheet(
    slot: AmsSlot,
    printer: Printer,
    state: PrinterUiState,
    onDismiss: () -> Unit,
    onUnload: () -> Unit,
    onClear: () -> Unit,
    onLoad: () -> Unit,
    onOpenSpool: (SlotSpool) -> Unit,
) {
    val space = SpoolwardenTheme.space
    val spool = slot.spool
    SwSheet(onDismiss = onDismiss, gesturesEnabled = state.slotBusy == null) {
        Column(
            Modifier.fillMaxWidth().padding(horizontal = space.s4).padding(bottom = space.s4),
            verticalArrangement = Arrangement.spacedBy(space.s3),
        ) {
            Text(
                stringResource(R.string.printer_slot_title, slot.label), Modifier.semantics { heading() },
                style = MaterialTheme.typography.titleMedium,
            )
            if (spool != null) {
                SlotSheetSpoolBody(slot, spool, state, onOpenSpool, onUnload, onClear)
            } else {
                SlotSheetEmptyBody(slot, printer, state, onLoad, onClear)
            }
            state.slotNote?.takeIf { !it.ok }?.let { SlotResult(it, null) }
        }
    }
}

@Composable
private fun SlotSheetSpoolBody(
    slot: AmsSlot,
    spool: SlotSpool,
    state: PrinterUiState,
    onOpenSpool: (SlotSpool) -> Unit,
    onUnload: () -> Unit,
    onClear: () -> Unit,
) {
    val space = SpoolwardenTheme.space
    Row(horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically) {
        ColorSwatch(slot.colorHex.ifBlank { spool.colorHex }, empty = false)
        Column {
            Text(spoolHeadline(PrinterHelp.spoolName(spool)), style = MaterialTheme.typography.bodyLarge)
            spool.remainingWeight?.let {
                Text(
                    stringResource(R.string.printer_slot_left, it.roundToInt()),
                    color = SpoolwardenTheme.colors.muted, style = SpoolwardenTheme.type.dataSmall,
                )
            }
            if (slot.sensorEmpty) SensorEmpty()
        }
    }
    SwButton(stringResource(R.string.printer_slot_open_spool), { onOpenSpool(spool) }, Modifier.fillMaxWidth(), kind = SwButtonKind.Main)
    SwButton(
        stringResource(R.string.common_unload), onUnload, Modifier.fillMaxWidth(),
        enabled = state.slotBusy == null && !state.unloading,
        busy = state.slotBusy == slot.label && state.slotBusyAction == PrinterScreenTokens.ACTION_UNLOAD,
    )
    ClearButton(onClear, state, slot)
}

@Composable
private fun SlotSheetEmptyBody(
    slot: AmsSlot,
    printer: Printer,
    state: PrinterUiState,
    onLoad: () -> Unit,
    onClear: () -> Unit,
) {
    val connected = PrinterHelp.isConnected(printer.state)
    val empty = PrinterHelp.slotEmpty(slot)
    val waiting = PrinterHelp.slotWaiting(slot)
    Text(
        if (waiting) stringResource(R.string.printer_slot_waiting)
        else if (PrinterHelp.slotReading(slot)) stringResource(R.string.common_reading)
        else if (PrinterHelp.slotUnknown(slot)) stringResource(R.string.printer_slot_not_known)
        else if (PrinterHelp.slotUnidentified(slot)) stringResource(R.string.printer_slot_unknown)
        else if (empty) stringResource(R.string.printer_slot_empty)
        else if (slot.type.isBlank()) stringResource(R.string.printer_slot_unknown)
        else stringResource(R.string.printer_slot_unlinked, slot.type),
        style = MaterialTheme.typography.bodyMedium,
    )
    if (slot.sensorEmpty) SensorEmpty()    // a spool the inventory does not know
    SwButton(stringResource(R.string.printer_slot_load), onLoad, Modifier.fillMaxWidth(), kind = SwButtonKind.Main, enabled = connected)
    if (!connected) Reason(R.string.slot_load_disabled)
    ClearButton(onClear, state, slot)
}

/** Clear slot is offered on every slot, with or without a spool recorded. */
@Composable
private fun ClearButton(onClear: () -> Unit, state: PrinterUiState, slot: AmsSlot) {
    SwButton(
        stringResource(R.string.live_clear), onClear, Modifier.fillMaxWidth(),
        enabled = state.slotBusy == null && !state.unloading && !state.clearing,
        busy = state.slotBusy == slot.label && state.slotBusyAction == PrinterScreenTokens.ACTION_CLEAR && state.clearAsk == null,
    )
}

/** The result of an unload or clear: its sentence and, when the Hub ended a waiting spool, the second one. */
@Composable
private fun SlotResult(note: Note, also: Say?, modifier: Modifier = Modifier) {
    if (also == null) {
        ResultLine(note, modifier)
    } else {
        NoticeCard(if (note.ok) NoticeKind.Ok else NoticeKind.Bad, sayText(note.say) + " " + sayText(also), modifier)
    }
}
