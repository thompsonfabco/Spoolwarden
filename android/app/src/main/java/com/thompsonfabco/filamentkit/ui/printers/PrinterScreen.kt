package com.thompsonfabco.filamentkit.ui.printers

import android.content.Context
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LifecycleStartEffect
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.currentStateAsState
import com.thompsonfabco.filamentkit.R
import com.thompsonfabco.filamentkit.net.Printer
import com.thompsonfabco.filamentkit.net.SlotSpool
import com.thompsonfabco.filamentkit.ui.components.LocalToast
import com.thompsonfabco.filamentkit.ui.components.ScreenState
import com.thompsonfabco.filamentkit.ui.components.ScreenTopBarActions
import com.thompsonfabco.filamentkit.ui.components.SwIconButton
import com.thompsonfabco.filamentkit.ui.components.SwMenu
import com.thompsonfabco.filamentkit.ui.components.SwMenuItem
import com.thompsonfabco.filamentkit.ui.history.CsvOutcome
import com.thompsonfabco.filamentkit.ui.history.shareCsv
import com.thompsonfabco.filamentkit.ui.history.showUndoable
import com.thompsonfabco.filamentkit.ui.printers.components.AutoNotice
import com.thompsonfabco.filamentkit.ui.printers.components.CameraPanel
import com.thompsonfabco.filamentkit.ui.printers.components.ClearDialog
import com.thompsonfabco.filamentkit.ui.printers.components.MapDialog
import com.thompsonfabco.filamentkit.ui.printers.components.MappingPanel
import com.thompsonfabco.filamentkit.ui.printers.components.SettingsRow
import com.thompsonfabco.filamentkit.ui.printers.components.SlotSheet
import com.thompsonfabco.filamentkit.ui.printers.components.SlotsPanel
import com.thompsonfabco.filamentkit.ui.printers.components.StatusPanel
import com.thompsonfabco.filamentkit.ui.printers.components.StopDialog
import com.thompsonfabco.filamentkit.ui.printers.components.UndoDialog
import com.thompsonfabco.filamentkit.ui.printers.components.UnloadDialog
import com.thompsonfabco.filamentkit.ui.printers.components.UsagePanel
import com.thompsonfabco.filamentkit.ui.theme.SpoolwardenTheme
import java.time.format.DateTimeFormatter
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient

/** How long the answer to a command stays under the controls. */
private const val COMMAND_MESSAGE_MS = 6_000L

/** Protocol and formatting tokens used by [PrinterScreen] and its extracted components. */
internal object PrinterScreenTokens {
    const val FAMILY_KLIPPER = "klipper"
    const val CAMERA_HLS = "hls"
    const val CAMERA_MJPEG = "mjpeg"
    const val ACTION_UNLOAD = "unload"
    const val ACTION_CLEAR = "clear"
    const val CSV_USAGE = "usage"
    val WHEN_FORMAT: DateTimeFormatter = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm")
}

/** Where the camera streams come from: the app's pinned client, the stream URLs and the Bearer header. */
class CameraSource(
    val client: OkHttpClient,
    val hlsUrl: String,
    val mjpegUrl: String,
    val headers: Map<String, String>,
)

/**
 * Whether the mapping question opens by itself now: asked for, not yet asked, and the printer can use the Hub's mapping.
 */
internal fun mapQuestionDue(askMap: Boolean, asked: Boolean, klipper: Boolean, mapEnabled: Boolean) =
    askMap && !asked && !klipper && mapEnabled

@Composable
internal fun Landscape() = com.thompsonfabco.filamentkit.ui.printers.components.Landscape()

/**
 * One printer (05-android-app 9.4 to 9.10): the status and its controls, the camera, the slots, the slot mapping and
 * the filament used, in one scrolling column.
 */
@Composable
fun PrinterScreen(
    viewModel: PrinterViewModel,
    tools: PrinterToolsViewModel,
    camera: CameraSource,
    onPairAgain: () -> Unit,
    onOpenSettings: () -> Unit = {},
    onMapByLoading: () -> Unit = {},
    onPickSlot: (String) -> Unit = {},
    onOpenSpool: (SlotSpool) -> Unit = {},
    cameraShown: Boolean = true,
    onCameraShown: (Boolean) -> Unit = {},
    embedded: Boolean = false,
    askMap: Boolean = false,
) {
    val state by viewModel.state.collectAsState()
    val toolsState by tools.state.collectAsState()
    var sheetSlot by rememberSaveable { mutableStateOf<String?>(null) }

    PrinterScreenEffects(viewModel, tools, state, toolsState, askMap) { sheetSlot = null }
    val lifecycle by LocalLifecycleOwner.current.lifecycle.currentStateAsState()
    val visible = lifecycle.isAtLeast(Lifecycle.State.STARTED)

    if (!embedded) {
        ScreenTopBarActions {
            Overflow(
                onSettings = onOpenSettings,
                onReport = tools::collectReport,
                onRefresh = { viewModel.retry(); tools.refreshUsage() },
                reportEnabled = !toolsState.reportBusy && state.printer?.family != PrinterScreenTokens.FAMILY_KLIPPER,
            )
        }
    }

    PrinterScreenBody(
        viewModel, tools, state, toolsState, camera, visible, cameraShown, onCameraShown,
        embedded, onPairAgain, onOpenSettings, onMapByLoading, onOpenSlot = { sheetSlot = it },
    )

    state.printer?.let { printer ->
        PrinterDialogsAndSheets(
            printer, state, toolsState, viewModel, tools, sheetSlot,
            onDismissSheet = { sheetSlot = null },
            onPickSlot = onPickSlot,
            onOpenSpool = onOpenSpool,
        )
    }
}

@Composable
private fun PrinterScreenEffects(
    viewModel: PrinterViewModel,
    tools: PrinterToolsViewModel,
    state: PrinterUiState,
    toolsState: ToolsUiState,
    askMap: Boolean,
    onClearSheet: () -> Unit,
) {
    var mapAsked by rememberSaveable { mutableStateOf(false) }
    val loadedPrinter = state.printer
    val canMap = loadedPrinter != null && mapQuestionDue(
        askMap, mapAsked, loadedPrinter.family == PrinterScreenTokens.FAMILY_KLIPPER,
        toolsState.mapEnabled(SlotMapHelp.canStart(loadedPrinter.state, state.printing)),
    )
    LaunchedEffect(canMap) {
        if (canMap) {
            mapAsked = true
            tools.askMap()
        }
    }
    LifecycleStartEffect(viewModel, tools) {
        viewModel.onHubOk = tools::clearHubNotice
        tools.onHubOk = viewModel::clearHubNotice
        viewModel.start()
        tools.start()
        onStopOrDispose {
            viewModel.stop()
            tools.stop()
        }
    }
    LaunchedEffect(state.printer?.name) { state.printer?.name?.let { PrinterTitles.known(viewModel.printerId, it) } }
    var wasPrinting by remember { mutableStateOf(false) }
    LaunchedEffect(state.printing) {
        if (wasPrinting && !state.printing) tools.refreshUsage()
        wasPrinting = state.printing
    }
    LaunchedEffect(state.commandNote) {
        val note = state.commandNote
        if (note != null && note.ok) {
            delay(COMMAND_MESSAGE_MS)
            viewModel.dismissCommandMessage()
        }
    }
    PrinterShareEffects(viewModel, tools, state, toolsState, LocalContext.current)
    LaunchedEffect(state.unloadAsk, state.clearAsk) {
        if (state.unloadAsk != null || state.clearAsk != null) onClearSheet()
    }
}

@Composable
private fun PrinterShareEffects(
    viewModel: PrinterViewModel,
    tools: PrinterToolsViewModel,
    state: PrinterUiState,
    toolsState: ToolsUiState,
    context: Context,
) {
    val pending = toolsState.report
    val subject = stringResource(R.string.printer_report_subject)
    LaunchedEffect(pending) {
        if (pending != null) {
            tools.reportShown(
                when (shareReport(context, pending, subject)) {
                    ShareOutcome.Opened -> null
                    ShareOutcome.NoApp -> Say.Words(R.string.printer_report_no_app)
                    ShareOutcome.NotWritten -> Say.Words(R.string.common_hub_answer_unknown)
                },
            )
        }
    }
    val csv = state.csvFile
    val csvSubject = stringResource(R.string.printer_usage_title)
    LaunchedEffect(csv) {
        if (csv != null) {
            viewModel.csvShown(
                when (shareCsv(context, csv, csvSubject)) {
                    CsvOutcome.Opened -> null
                    CsvOutcome.NoApp -> Say.Words(R.string.printer_report_no_app)
                },
            )
        }
    }
    val toast = LocalToast.current
    val toastScope = rememberCoroutineScope()
    val undoLabel = stringResource(R.string.common_undo)
    val offer = state.undoOffer
    val offerText = state.slotNote?.say?.let { sayText(it) }
    LaunchedEffect(offer) {
        if (offer == null || offerText == null) return@LaunchedEffect
        viewModel.offerShown()
        toastScope.launch {
            val event = viewModel.findUndo(offer)
            toast?.showUndoable(offerText, undoLabel, event, context, viewModel::undoOnHub)
        }
    }
}

@Composable
private fun PrinterScreenBody(
    viewModel: PrinterViewModel,
    tools: PrinterToolsViewModel,
    state: PrinterUiState,
    toolsState: ToolsUiState,
    camera: CameraSource,
    visible: Boolean,
    cameraShown: Boolean,
    onCameraShown: (Boolean) -> Unit,
    embedded: Boolean,
    onPairAgain: () -> Unit,
    onOpenSettings: () -> Unit,
    onMapByLoading: () -> Unit,
    onOpenSlot: (String) -> Unit,
) {
    val space = SpoolwardenTheme.space
    val scrollModifier = if (embedded) {
        Modifier.fillMaxWidth().padding(space.s4)
    } else {
        Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(space.s4)
    }
    Column(scrollModifier, verticalArrangement = Arrangement.spacedBy(space.s3)) {
        if (embedded) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
                Overflow(
                    onSettings = onOpenSettings,
                    onReport = tools::collectReport,
                    onRefresh = { viewModel.retry(); tools.refreshUsage() },
                    reportEnabled = !toolsState.reportBusy && state.printer?.family != PrinterScreenTokens.FAMILY_KLIPPER,
                )
            }
        }
        HubNotices(
            unauthorized = state.unauthorized || toolsState.unauthorized,
            mismatch = state.mismatch != null || toolsState.mismatch != null,
            onPairAgain = onPairAgain,
        )
        val printer = state.printer
        val offline = state.problem == Problem.Unreachable
        ScreenState(
            loaded = printer != null,
            loading = printer == null && state.problem == null,
            error = state.problem?.takeIf { !offline }?.let { problemText(it) },
            onTryAgain = viewModel::retry,
            offline = offline,
        ) {
            if (printer == null) return@ScreenState
            AutoNotice(printer, state, viewModel)
            StatusPanel(printer, state, viewModel)
            CameraPanel(printer, camera, visible, cameraShown, onCameraShown, onPairAgain)
            SlotsPanel(state, onSlot = { onOpenSlot(it.label) })
            MappingPanel(printer, state, toolsState, tools, onMapByLoading)
            UsagePanel(toolsState, tools, state, viewModel)
            SettingsRow(onOpenSettings)
        }
    }
}

@Composable
private fun PrinterDialogsAndSheets(
    printer: Printer,
    state: PrinterUiState,
    toolsState: ToolsUiState,
    viewModel: PrinterViewModel,
    tools: PrinterToolsViewModel,
    sheetSlot: String?,
    onDismissSheet: () -> Unit,
    onPickSlot: (String) -> Unit,
    onOpenSpool: (SlotSpool) -> Unit,
) {
    if (state.confirmStop) StopDialog(printer, state, viewModel)
    if (toolsState.confirmMap) MapDialog(printer, toolsState, tools)
    state.unloadAsk?.let { UnloadDialog(it, state.printer?.family == PrinterScreenTokens.FAMILY_KLIPPER, state, viewModel) }
    state.clearAsk?.let { ClearDialog(it, state, viewModel) }
    toolsState.undoTarget?.let { UndoDialog(it, toolsState, tools) }
    sheetSlot?.let { label ->
        val slot = state.status?.ams.orEmpty().flatMap { it.slots }.firstOrNull { it.label == label }
        if (slot == null) onDismissSheet() else SlotSheet(
            slot, printer, state,
            onDismiss = onDismissSheet,
            onUnload = { viewModel.askUnload(slot) },
            onClear = { viewModel.askClear(slot) },
            onLoad = { onDismissSheet(); onPickSlot(slot.label) },
            onOpenSpool = { sp -> onDismissSheet(); onOpenSpool(sp) },
        )
    }
}

@Composable
private fun Overflow(onSettings: () -> Unit, onReport: () -> Unit, onRefresh: () -> Unit, reportEnabled: Boolean) {
    var open by remember { mutableStateOf(false) }
    Box {
        SwIconButton(R.drawable.sw_ic_more, stringResource(R.string.common_more_actions), { open = true })
        SwMenu(open, { open = false }) {
            SwMenuItem(stringResource(R.string.printer_settings_title), { open = false; onSettings() }, icon = R.drawable.sw_ic_settings)
            SwMenuItem(
                stringResource(R.string.printers_collect_report), { open = false; onReport() }, icon = R.drawable.sw_ic_download,
                enabled = reportEnabled,
            )
            SwMenuItem(stringResource(R.string.common_refresh), { open = false; onRefresh() }, icon = R.drawable.sw_ic_refresh)
        }
    }
}
