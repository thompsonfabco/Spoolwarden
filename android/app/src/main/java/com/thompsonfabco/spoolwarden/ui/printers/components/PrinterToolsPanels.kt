package com.thompsonfabco.spoolwarden.ui.printers.components

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwIcon
import com.thompsonfabco.spoolwarden.ui.components.SwProgress
import com.thompsonfabco.spoolwarden.ui.components.SwSkeletonRows
import com.thompsonfabco.spoolwarden.ui.history.MonthRows
import com.thompsonfabco.spoolwarden.ui.history.MonthTable
import com.thompsonfabco.spoolwarden.ui.history.csvFileName
import com.thompsonfabco.spoolwarden.ui.history.csvTarget
import com.thompsonfabco.spoolwarden.ui.printers.MainButton
import com.thompsonfabco.spoolwarden.ui.printers.MapAction
import com.thompsonfabco.spoolwarden.ui.printers.MapShape
import com.thompsonfabco.spoolwarden.ui.printers.Note
import com.thompsonfabco.spoolwarden.ui.printers.PanelDivider
import com.thompsonfabco.spoolwarden.ui.printers.PrinterPanel
import com.thompsonfabco.spoolwarden.ui.printers.PrinterScreenTokens
import com.thompsonfabco.spoolwarden.ui.printers.PrinterToolsViewModel
import com.thompsonfabco.spoolwarden.ui.printers.PrinterUiState
import com.thompsonfabco.spoolwarden.ui.printers.PrinterViewModel
import com.thompsonfabco.spoolwarden.ui.printers.ReportHelp
import com.thompsonfabco.spoolwarden.ui.printers.ResultLine
import com.thompsonfabco.spoolwarden.ui.printers.Say
import com.thompsonfabco.spoolwarden.ui.printers.ShapeWords
import com.thompsonfabco.spoolwarden.ui.printers.SlotMapHelp
import com.thompsonfabco.spoolwarden.ui.printers.SlotMapOutcome
import com.thompsonfabco.spoolwarden.ui.printers.SlotMapView
import com.thompsonfabco.spoolwarden.ui.printers.ToolsUiState
import com.thompsonfabco.spoolwarden.ui.printers.UsageHelp
import com.thompsonfabco.spoolwarden.ui.printers.mainButton
import com.thompsonfabco.spoolwarden.ui.printers.mapShapeLook
import com.thompsonfabco.spoolwarden.ui.printers.problemText
import com.thompsonfabco.spoolwarden.ui.printers.sayText
import com.thompsonfabco.spoolwarden.ui.printers.usageNotCounted
import com.thompsonfabco.spoolwarden.ui.printers.usageNote
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle

@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun MappingPanel(
    printer: Printer,
    state: PrinterUiState,
    s: ToolsUiState,
    tools: PrinterToolsViewModel,
    onMapByLoading: () -> Unit,
) {
    val space = SpoolwardenTheme.space
    val klipper = printer.family == PrinterScreenTokens.FAMILY_KLIPPER
    val canStart = SlotMapHelp.canStart(printer.state, state.printing)
    val v = SlotMapHelp.view(s.map)
    val mapEnabled = !klipper && s.mapEnabled(canStart)
    val manualEnabled = canStart && !s.mapRunning
    val main = mainButton(
        pauseEnabled = state.printing && state.controlsEnabled,
        action = if (klipper) MapAction.NONE else v.action,
        mapEnabled = mapEnabled,
        manualEnabled = manualEnabled,
        reportWanted = ReportHelp.wanted(s.map),
        reportEnabled = !s.reportBusy,
    )
    PrinterPanel(title = stringResource(if (klipper) R.string.printer_map_title_klipper else R.string.printer_map_title_bambu)) {
        if (!klipper) MappingBambuStatus(v, s)
        FlowRow(horizontalArrangement = Arrangement.spacedBy(space.s2), verticalArrangement = Arrangement.spacedBy(space.s2)) {
            if (!klipper) {
                SwButton(
                    stringResource(SlotMapHelp.buttonLabel(s.map)), tools::askMap,
                    kind = if (main == MainButton.MapSlots) SwButtonKind.Main else SwButtonKind.Plain, enabled = mapEnabled,
                )
            }
            SwButton(
                stringResource(R.string.printers_map_loading), onMapByLoading,
                kind = if (main == MainButton.MapByLoading) SwButtonKind.Main else SwButtonKind.Plain, enabled = manualEnabled,
            )
        }
        SlotMapHelp.blockedReason(printer.state, state.printing)?.let { Reason(it) }
        if (!klipper) CollectReport(s, tools, main == MainButton.Report)
    }
}

@Composable
private fun MappingBambuStatus(v: SlotMapView, s: ToolsUiState) {
    val colors = SpoolwardenTheme.colors
    v.headline?.let { headline ->
        val (shape, colour, large) = mapShapeLook(v.shape ?: MapShape.Filled)
        ShapeWords(shape, colour, large, sayText(headline))
    }
    if (v.outcome == SlotMapOutcome.RUNNING) SwProgress(null)
    v.detail?.let { Text(sayText(it), color = colors.muted, style = MaterialTheme.typography.bodySmall) }
    if (s.map?.observe == true && !v.saysObserve) {
        NoticeCard(NoticeKind.Info, stringResource(R.string.printer_map_not_counted))
    }
    v.problemsHeading?.let { heading ->
        Text(stringResource(heading), style = MaterialTheme.typography.labelLarge)
        val colour = if (v.problemsAreError) colors.bad else colors.muted
        v.problems.forEach { Text(it, color = colour, style = MaterialTheme.typography.bodySmall) }
    }
    if (v.notes.isNotEmpty()) {
        Text(stringResource(R.string.printer_map_notes), style = MaterialTheme.typography.labelLarge)
        v.notes.forEach { Text(it, style = MaterialTheme.typography.bodySmall) }
    }
    s.mapProblem?.let { NoticeCard(NoticeKind.Bad, problemText(it)) }
}

/** "Collect a report": the Hub builds reports for Bambu printers only; the file goes straight to the share sheet. */
@Composable
private fun CollectReport(s: ToolsUiState, tools: PrinterToolsViewModel, filled: Boolean) {
    val space = SpoolwardenTheme.space
    ReportHelp.why(s.map)?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
    SwButton(
        stringResource(if (s.reportBusy) R.string.printer_report_collecting else R.string.printers_collect_report),
        tools::collectReport,
        kind = if (filled) SwButtonKind.Main else SwButtonKind.Plain, enabled = !s.reportBusy,
    )
    Text(
        stringResource(R.string.printer_map_report_note), Modifier.padding(top = space.s1),
        color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodySmall,
    )
    s.reportProblem?.let {
        NoticeCard(
            NoticeKind.Bad, sayText(it),
            actions = listOf(SwAction(stringResource(R.string.common_try_again), tools::collectReport)),
        )
    }
}

@Composable
internal fun UsagePanel(s: ToolsUiState, tools: PrinterToolsViewModel, state: PrinterUiState, vm: PrinterViewModel) {
    val space = SpoolwardenTheme.space
    val context = LocalContext.current
    PrinterPanel(
        title = stringResource(R.string.printer_usage_title), padded = false,
        action = {
            SwButton(
                stringResource(if (state.monthsOn) R.string.printer_used_last_days else R.string.history_by_month), { vm.showMonths(!state.monthsOn) },
                kind = SwButtonKind.Quiet,
            )
        },
    ) {
        if (state.monthsOn) MonthsBody(state, vm) else UsageList(s, tools)
        PanelDivider()
        Column(Modifier.padding(horizontal = space.s4, vertical = space.s2), verticalArrangement = Arrangement.spacedBy(space.s2)) {
            state.csvProblem?.let { NoticeCard(NoticeKind.Bad, sayText(it)) }
            SwButton(
                stringResource(if (state.csvBusy) R.string.history_downloading else R.string.common_download_csv),
                { csvTarget(context, csvFileName(PrinterScreenTokens.CSV_USAGE, vm.printerId))?.let(vm::downloadUsageCsv) ?: vm.csvShown(Say.Words(R.string.history_csv_not_saved)) },
                kind = SwButtonKind.Plain, enabled = !state.csvBusy,
            )
        }
    }
}

/** The By month view: the table, or why there is none (reading, an older Hub, nothing yet, a failed read). */
@Composable
private fun MonthsBody(state: PrinterUiState, vm: PrinterViewModel) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val months = state.months
    when {
        state.monthsProblem != null -> Column(Modifier.padding(horizontal = space.s4)) {
            NoticeCard(
                NoticeKind.Bad, sayText(state.monthsProblem),
                actions = listOf(SwAction(stringResource(R.string.common_try_again), vm::loadMonths)),
            )
        }
        state.monthsBusy && months == null -> Text(
            stringResource(R.string.common_working), Modifier.padding(space.s4), color = colors.muted, style = MaterialTheme.typography.bodyMedium,
        )
        state.monthsOlderHub -> Text(
            stringResource(R.string.history_months_update_hub), Modifier.padding(space.s4), color = colors.muted, style = MaterialTheme.typography.bodyMedium,
        )
        months != null && months.isEmpty() -> Text(
            stringResource(R.string.history_no_months), Modifier.padding(space.s4), color = colors.muted, style = MaterialTheme.typography.bodyMedium,
        )
        months != null -> MonthRows(MonthTable.lines(LocalContext.current, months))
    }
}

@Composable
private fun UsageList(s: ToolsUiState, tools: PrinterToolsViewModel) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    Column(Modifier.padding(horizontal = space.s4), verticalArrangement = Arrangement.spacedBy(space.s2)) {
        s.usageProblem?.let {
            NoticeCard(
                NoticeKind.Bad, problemText(it),
                actions = listOf(SwAction(stringResource(R.string.common_try_again), tools::refreshUsage)),
            )
        }
        s.undoneNote?.let { ResultLine(Note(it)) }
    }
    if (!s.usageLoaded && s.usageProblem == null) Box(Modifier.padding(space.s4)) { SwSkeletonRows(3) }
    if (s.usageLoaded && s.usage.isEmpty()) {
        Text(stringResource(R.string.printer_usage_empty), Modifier.padding(space.s4), color = colors.muted, style = MaterialTheme.typography.bodyMedium)
    }
    s.usage.forEach { e ->
        PanelDivider()
        Row(
            Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).padding(start = space.s4, end = space.s2, top = space.s2, bottom = space.s2),
            horizontalArrangement = Arrangement.spacedBy(space.s2), verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(Modifier.weight(1f)) {
                Text(sayText(UsageHelp.headline(e)), style = SpoolwardenTheme.type.data)
                val notes = listOfNotNull(usageNote(e), usageNotCounted(e))
                Text(listOfNotNull(formatWhen(e.at), *notes.map { sayText(it) }.toTypedArray()).joinToString(SEPARATOR), color = colors.muted, style = SpoolwardenTheme.type.dataSmall)
            }
            if (UsageHelp.canUndo(e)) SwButton(stringResource(R.string.common_undo), { tools.askUndo(e) }, kind = SwButtonKind.Quiet, enabled = !s.undoBusy)
        }
    }
}

/** The last row: "Printer settings" with a chevron opens 9.9. */
@Composable
internal fun SettingsRow(onOpen: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val open = stringResource(R.string.a11y_action_open)
    PrinterPanel(title = null, padded = false) {
        Row(
            Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).clickable(onClickLabel = open, onClick = onOpen)
                .padding(horizontal = space.s4),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(stringResource(R.string.printer_settings_title), style = MaterialTheme.typography.bodyLarge)
            SwIcon(R.drawable.sw_ic_chevron, null, tint = colors.muted)
        }
    }
}

/** "2026-11-12 14:05" in the phone's time zone; null when the Hub gives no time. */
internal fun formatWhen(iso: String): String? = try {
    OffsetDateTime.parse(iso).atZoneSameInstant(ZoneId.systemDefault()).format(PrinterScreenTokens.WHEN_FORMAT)
} catch (_: Exception) {
    iso.ifBlank { null }
}

internal fun formatClock(iso: String): String? = try {
    OffsetDateTime.parse(iso).atZoneSameInstant(ZoneId.systemDefault())
        .format(DateTimeFormatter.ofLocalizedTime(FormatStyle.SHORT))
} catch (_: Exception) {
    null
}
