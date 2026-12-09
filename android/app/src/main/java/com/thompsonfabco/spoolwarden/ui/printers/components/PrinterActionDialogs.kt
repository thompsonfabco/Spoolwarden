package com.thompsonfabco.spoolwarden.ui.printers.components

import androidx.annotation.StringRes
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardType
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.net.UsageEntry
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwDialog
import com.thompsonfabco.spoolwarden.ui.components.SwDialogButton
import com.thompsonfabco.spoolwarden.ui.printers.AddDialog
import com.thompsonfabco.spoolwarden.ui.printers.BusyBack
import com.thompsonfabco.spoolwarden.ui.printers.ClearAsk
import com.thompsonfabco.spoolwarden.ui.printers.FormField
import com.thompsonfabco.spoolwarden.ui.printers.KlipperDialog
import com.thompsonfabco.spoolwarden.ui.printers.MapOffer
import com.thompsonfabco.spoolwarden.ui.printers.PrinterTexts
import com.thompsonfabco.spoolwarden.ui.printers.PrinterToolsViewModel
import com.thompsonfabco.spoolwarden.ui.printers.PrinterUiState
import com.thompsonfabco.spoolwarden.ui.printers.PrinterViewModel
import com.thompsonfabco.spoolwarden.ui.printers.PrintersScreenTokens
import com.thompsonfabco.spoolwarden.ui.printers.PrintersViewModel
import com.thompsonfabco.spoolwarden.ui.printers.Problem
import com.thompsonfabco.spoolwarden.ui.printers.ProblemNotice
import com.thompsonfabco.spoolwarden.ui.printers.ToolsUiState
import com.thompsonfabco.spoolwarden.ui.printers.UnloadAsk
import com.thompsonfabco.spoolwarden.ui.printers.grams
import com.thompsonfabco.spoolwarden.ui.printers.problemText
import com.thompsonfabco.spoolwarden.ui.printers.rememberBusySay
import com.thompsonfabco.spoolwarden.ui.printers.sayText
import com.thompsonfabco.spoolwarden.ui.printers.withMono
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme

@Composable
internal fun StopDialog(printer: Printer, state: PrinterUiState, viewModel: PrinterViewModel) {
    val job = state.status?.job?.ifBlank { null }
    SwDialog(
        title = stringResource(R.string.printer_stop_dialog_title),
        onClose = viewModel::cancelStop,
        confirm = SwDialogButton(stringResource(R.string.printer_stop), viewModel::confirmStop, kind = SwButtonKind.DestructiveFilled),
        cancel = SwAction(stringResource(R.string.printer_stop_keep), viewModel::cancelStop),
    ) {
        Text(
            if (job != null) stringResource(R.string.printer_stop_dialog_body, job, printer.name)
            else stringResource(R.string.printer_stop_dialog_body_nojob, printer.name),
            style = MaterialTheme.typography.bodyMedium,
        )
    }
}

@Composable
internal fun ClearDialog(ask: ClearAsk, state: PrinterUiState, viewModel: PrinterViewModel) {
    val say = rememberBusySay()
    SwDialog(
        title = sayText(PrinterTexts.clearTitle(ask.label)),
        onClose = { if (state.clearing) say() else viewModel.cancelClear() },
        confirm = SwDialogButton(
            stringResource(R.string.live_clear), viewModel::confirmClear, kind = SwButtonKind.DestructiveFilled, busy = state.clearing,
        ),
        cancel = SwAction(stringResource(R.string.common_cancel), viewModel::cancelClear),
        cancelEnabled = !state.clearing,
    ) {
        BusyBack(state.clearing, say)
        Text(sayText(PrinterTexts.clearBody(ask.spool, ask.place, ask.note)), style = MaterialTheme.typography.bodyMedium)
    }
}

@Composable
internal fun UnloadDialog(ask: UnloadAsk, klipper: Boolean, state: PrinterUiState, viewModel: PrinterViewModel) {
    val say = rememberBusySay()
    SwDialog(
        title = stringResource(R.string.printer_unload_title, ask.label),
        onClose = { if (state.unloading) say() else viewModel.cancelUnload() },
        confirm = SwDialogButton(
            stringResource(R.string.common_unload), viewModel::confirmUnload, kind = SwButtonKind.Main, busy = state.unloading,
        ),
        cancel = SwAction(stringResource(R.string.common_cancel), viewModel::cancelUnload),
        cancelEnabled = !state.unloading,
    ) {
        BusyBack(state.unloading, say)
        Text(
            if (klipper) sayText(PrinterTexts.unloadKlipperBody(ask.spool, ask.label, ask.location))
            else if (ask.location.isBlank()) stringResource(R.string.printer_unload_body_noplace, ask.spool, ask.label)
            else stringResource(R.string.printer_unload_body, ask.spool, ask.label, ask.location),
            style = MaterialTheme.typography.bodyMedium,
        )
    }
}

@Composable
internal fun MapDialog(printer: Printer, s: ToolsUiState, tools: PrinterToolsViewModel) {
    val say = rememberBusySay()
    SwDialog(
        title = stringResource(R.string.printers_map_title, printer.name),
        onClose = { if (s.mapBusy) say() else tools.cancelMap() },
        confirm = SwDialogButton(stringResource(R.string.printers_map_slots), tools::confirmMap, kind = SwButtonKind.Main, busy = s.mapBusy),
        cancel = SwAction(stringResource(R.string.common_cancel), tools::cancelMap),
        cancelEnabled = !s.mapBusy,
    ) {
        BusyBack(s.mapBusy, say)
        Text(stringResource(R.string.printers_map_body), style = MaterialTheme.typography.bodyMedium)
    }
}

@Composable
internal fun UndoDialog(e: UsageEntry, s: ToolsUiState, tools: PrinterToolsViewModel) {
    val say = rememberBusySay()
    SwDialog(
        title = stringResource(R.string.printer_usage_undo_title),
        onClose = { if (s.undoBusy) say() else tools.cancelUndo() },
        confirm = SwDialogButton(
            stringResource(R.string.printer_usage_undo_confirm), tools::confirmUndo, kind = SwButtonKind.Main, busy = s.undoBusy,
        ),
        cancel = SwAction(stringResource(R.string.common_keep), tools::cancelUndo),
        cancelEnabled = !s.undoBusy,
    ) {
        BusyBack(s.undoBusy, say)
        Text(
            stringResource(
                R.string.printer_usage_undo_body, grams(e.grams), e.job?.ifBlank { null } ?: "–", e.slot?.ifBlank { null } ?: "–",
                formatWhen(e.at) ?: e.at,
            ),
            style = MaterialTheme.typography.bodyMedium,
        )
    }
}

/** 9.2: asks for the Access Code of a printer the Hub found, and a name if the person wants one. The code lives only in this form's memory. */
@Composable
internal fun AddBambuDialog(d: AddDialog, onPairAgain: () -> Unit, viewModel: PrintersViewModel) {
    var code by remember(d.serial) { mutableStateOf("") }
    var name by rememberSaveable(d.serial) { mutableStateOf(d.name) }
    var address by rememberSaveable(d.serial) { mutableStateOf(d.address) }
    val field = (d.problem as? Problem.HubSaid)?.field?.takeIf {
        it == PrintersScreenTokens.FIELD_ADDRESS || it == PrintersScreenTokens.FIELD_ACCESS_CODE
    }
    val fieldText = d.problem?.takeIf { field != null }?.let { problemText(it) }
    val model = if (d.model == null) {
        stringResource(R.string.common_bambu_lab)
    } else {
        stringResource(R.string.printer_list_model_bambu, d.model)
    }
    SwDialog(
        title = stringResource(R.string.printer_add_title, model),
        onClose = { if (!d.busy) viewModel.cancelAdd() },
        confirm = SwDialogButton(
            label = stringResource(if (d.busy) R.string.printer_add_connecting else R.string.common_add_printer),
            onClick = { viewModel.submitAdd(code, name, address) }, kind = SwButtonKind.Main, busy = d.busy,
        ),
        cancel = SwAction(stringResource(if (d.guided) R.string.common_back else R.string.common_cancel), viewModel::cancelAdd),
        cancelEnabled = !d.busy,
    ) {
        if (d.busy) BusyReason(R.string.common_busy_wait)
        if (field == null) d.problem?.let { ProblemNotice(it, onPairAgain) }
        if (d.serial.isNotBlank()) {
            val facts = stringResource(R.string.printer_add_facts, model, d.serial)
            Text(withMono(facts, d.serial), style = MaterialTheme.typography.bodyMedium)
        }
        FormField(
            address, { address = it }, stringResource(R.string.printers_field_address), enabled = !d.busy, mono = true,
            placeholder = stringResource(R.string.printers_add_address_placeholder), keyboard = KeyboardType.Uri,
            error = if (d.addressMissing) stringResource(R.string.common_error_address) else if (field == PrintersScreenTokens.FIELD_ADDRESS) fieldText else null,
        )
        FormField(
            code, { code = it }, stringResource(R.string.common_field_access_code), secret = true, enabled = !d.busy,
            hint = stringResource(R.string.common_hint_access_code),
            error = if (d.codeMissing) stringResource(R.string.common_error_access_code) else if (field == PrintersScreenTokens.FIELD_ACCESS_CODE) fieldText else null,
        )
        FormField(
            name, { name = it }, stringResource(R.string.common_field_name_optional), enabled = !d.busy,
            placeholder = stringResource(R.string.printer_add_name_placeholder),
        )
    }
}

/** 9.3: the address and port of a Klipper printer's Moonraker, its name and, if Moonraker asks for one, its API key. */
@Composable
internal fun AddKlipperDialog(d: KlipperDialog, onPairAgain: () -> Unit, viewModel: PrintersViewModel) {
    var host by rememberSaveable(d.host, d.port) { mutableStateOf(d.host) }
    var port by rememberSaveable(d.host, d.port) { mutableStateOf(d.port.toString()) }
    var name by rememberSaveable(d.host, d.port) { mutableStateOf("") }
    var key by remember(d.host, d.port) { mutableStateOf("") }
    val fixed = d.busy || d.createdId != null
    val field = (d.problem as? Problem.HubSaid)?.field?.takeIf {
        it in setOf(PrintersScreenTokens.FIELD_HOST, PrintersScreenTokens.FIELD_ADDRESS, PrintersScreenTokens.FIELD_PORT, PrintersScreenTokens.FIELD_API_KEY)
    }
    val fieldText = d.problem?.takeIf { field != null }?.let { problemText(it) }
    SwDialog(
        title = stringResource(R.string.common_add_klipper_printer),
        onClose = { if (!d.busy) viewModel.cancelAddKlipper() },
        confirm = SwDialogButton(
            label = stringResource(if (d.busy) R.string.printer_klipper_connecting else R.string.common_add_printer),
            onClick = { viewModel.submitAddKlipper(host, port, name, key) }, kind = SwButtonKind.Main, busy = d.busy,
        ),
        cancel = SwAction(stringResource(if (d.guided && d.createdId == null) R.string.common_back else R.string.common_cancel), viewModel::cancelAddKlipper),
        cancelEnabled = !d.busy,
    ) {
        if (d.busy) BusyReason(R.string.common_busy_wait)
        FormField(
            host, { host = it }, stringResource(R.string.common_address), enabled = !fixed, mono = true,
            placeholder = stringResource(R.string.printer_klipper_address_placeholder), keyboard = KeyboardType.Uri,
            error = if (d.addressMissing) stringResource(R.string.common_error_address) else if (field == PrintersScreenTokens.FIELD_HOST || field == PrintersScreenTokens.FIELD_ADDRESS) fieldText else null,
        )
        FormField(
            port, { port = it.filter(Char::isDigit).take(MAX_PORT_DIGITS) }, stringResource(R.string.printer_field_port), enabled = !fixed, mono = true, keyboard = KeyboardType.Number,
            error = if (d.portInvalid) stringResource(R.string.common_error_port) else if (field == PrintersScreenTokens.FIELD_PORT) fieldText else null,
        )
        FormField(name, { name = it }, stringResource(R.string.common_field_name_optional), enabled = !fixed)
        FormField(
            key, { key = it }, stringResource(R.string.printers_key_optional), secret = true, enabled = !d.busy,
            hint = stringResource(R.string.printer_moonraker_key_hint),
            error = d.keyProblem?.let { problemText(it) } ?: if (field == PrintersScreenTokens.FIELD_API_KEY) fieldText else null,
        )
        d.notReached?.let {
            NoticeCard(
                NoticeKind.Bad, stringResource(R.string.printer_guided_klipper_unreached, it),
                actions = listOf(
                    SwAction(stringResource(R.string.printer_guided_try_again)) { viewModel.submitAddKlipper(host, port, name, key) },
                    SwAction(stringResource(R.string.printer_guided_add_anyway)) { viewModel.addKlipperAnyway(host, port, name, key) },
                ),
            )
        }
        if (field == null) d.problem?.let { ProblemNotice(it, onPairAgain) }
    }
}

/** The last step: "Map its slots now?" Map slots opens the printer with the mapping question open; Later opens the printer. */
@Composable
internal fun MapOfferDialog(offer: MapOffer, viewModel: PrintersViewModel, onChoose: (id: String, mapNow: Boolean) -> Unit) {
    SwDialog(
        title = stringResource(R.string.printer_guided_map_title),
        onClose = viewModel::dismissMapOffer,
        confirm = SwDialogButton(stringResource(R.string.printers_map_slots), { onChoose(offer.id, true) }, kind = SwButtonKind.Main),
        cancel = SwAction(stringResource(R.string.printer_guided_map_later)) { onChoose(offer.id, false) },
    ) {
        Text(offer.name, style = MaterialTheme.typography.titleSmall)
        Text(stringResource(R.string.printer_guided_map_body), style = MaterialTheme.typography.bodyMedium)
    }
}

/** Why Cancel is off while an add runs. */
@Composable
internal fun BusyReason(@StringRes words: Int) {
    Text(
        stringResource(words), Modifier.semantics { liveRegion = LiveRegionMode.Polite },
        style = MaterialTheme.typography.bodySmall, color = SpoolwardenTheme.colors.muted,
    )
}

private const val MAX_PORT_DIGITS = 5
