package com.thompsonfabco.filamentkit.ui.printers.components

import android.app.Activity
import android.content.pm.ActivityInfo
import androidx.annotation.StringRes
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import com.thompsonfabco.filamentkit.R
import com.thompsonfabco.filamentkit.net.Printer
import com.thompsonfabco.filamentkit.net.PrinterStatus
import com.thompsonfabco.filamentkit.ui.components.NoticeCard
import com.thompsonfabco.filamentkit.ui.components.NoticeKind
import com.thompsonfabco.filamentkit.ui.components.StatusLabel
import com.thompsonfabco.filamentkit.ui.components.SwAction
import com.thompsonfabco.filamentkit.ui.components.SwButton
import com.thompsonfabco.filamentkit.ui.components.SwButtonKind
import com.thompsonfabco.filamentkit.ui.components.SwIcon
import com.thompsonfabco.filamentkit.ui.components.SwIconButton
import com.thompsonfabco.filamentkit.ui.components.SwIconSize
import com.thompsonfabco.filamentkit.ui.components.SwProgress
import com.thompsonfabco.filamentkit.ui.printers.CameraSource
import com.thompsonfabco.filamentkit.ui.printers.HlsPlayer
import com.thompsonfabco.filamentkit.ui.printers.MjpegView
import com.thompsonfabco.filamentkit.ui.printers.PrinterHelp
import com.thompsonfabco.filamentkit.ui.printers.PrinterPanel
import com.thompsonfabco.filamentkit.ui.printers.PrinterScreenTokens
import com.thompsonfabco.filamentkit.ui.printers.PrinterTexts
import com.thompsonfabco.filamentkit.ui.printers.PrinterUiState
import com.thompsonfabco.filamentkit.ui.printers.PrinterViewModel
import com.thompsonfabco.filamentkit.ui.printers.ResultLine
import com.thompsonfabco.filamentkit.ui.printers.ShapeWords
import com.thompsonfabco.filamentkit.ui.printers.fixLine
import com.thompsonfabco.filamentkit.ui.printers.hoursAndMinutes
import com.thompsonfabco.filamentkit.ui.printers.jobWord
import com.thompsonfabco.filamentkit.ui.printers.sayText
import com.thompsonfabco.filamentkit.ui.printers.statusKind
import com.thompsonfabco.filamentkit.ui.theme.SpoolwardenTheme
import kotlin.math.roundToInt

private const val PERCENT = 100f
internal const val SEPARATOR = " · "
private const val CAMERA_RATIO = 16f / 9f
private const val NOT_SAVED = Int.MIN_VALUE

/**
 * The one notice of an Auto assignment on this printer (A4): what it waits for with Stop waiting, or, when two slots were
 * loaded, the question with the slots to choose from. Nothing when no Auto is waiting.
 */
@Composable
internal fun AutoNotice(printer: Printer, state: PrinterUiState, viewModel: PrinterViewModel) {
    val auto = state.auto ?: return
    val notice = PrinterTexts.autoNotice(auto, printer.name)
    val stop = SwAction(stringResource(R.string.live_auto_stop)) { if (!state.autoBusy) viewModel.stopWaiting() }
    NoticeCard(
        NoticeKind.Info, sayText(notice.text),
        actions = notice.choices.map { label -> SwAction(label) { if (!state.autoBusy) viewModel.chooseAutoSlot(label) } } + stop,
    )
}

/** The panel under the top bar: the state, the progress of a print, temperatures, alerts and the controls. */
@Composable
internal fun StatusPanel(printer: Printer, state: PrinterUiState, viewModel: PrinterViewModel) {
    val colors = SpoolwardenTheme.colors
    val status = state.status
    PrinterPanel(title = null) {
        val kind = statusKind(printer.state)
        val connected = PrinterHelp.isConnected(printer.state)
        if (connected && status != null) {
            val word = jobWord(status.gcodeState)
            val text = when {
                word == null -> stringResource(R.string.status_connected)
                status.job.isBlank() -> stringResource(word.word)
                else -> stringResource(R.string.printer_state_job, stringResource(word.word), status.job)
            }
            ShapeWords(R.drawable.sw_st_filled, colors.ok, false, text)
        } else {
            StatusLabel(kind)
            fixLine(printer.state)?.let { Text(stringResource(it), color = kind.colour(colors), style = MaterialTheme.typography.bodyMedium) }
        }
        if (status == null) {
            if (connected) Text(stringResource(R.string.printer_no_status), style = MaterialTheme.typography.bodyMedium)
            return@PrinterPanel
        }
        if (PrinterHelp.isPrinting(status.gcodeState)) PrintProgress(status)
        Text(temperatures(status), style = SpoolwardenTheme.type.data)
        HmsAlerts(status)
        Controls(printer, state, viewModel)
    }
}

@Composable
private fun HmsAlerts(status: PrinterStatus) {
    val links = LocalUriHandler.current
    val helpLabel = stringResource(R.string.printer_alert_help)
    status.hms.forEach { alert ->
        val raw = alert.text.ifBlank { stringResource(R.string.printer_alert_code, alert.code) }
        val matcher = android.util.Patterns.WEB_URL.matcher(raw)
        val url = if (matcher.find()) matcher.group() else null
        val display = if (url != null) raw.substringBefore(url).substringBeforeLast(':').trim() else raw
        NoticeCard(
            NoticeKind.Bad,
            display,
            actions = listOfNotNull(
                url?.let { SwAction(helpLabel) { runCatching { links.openUri(it) } } },
            ),
        )
    }
}

@Composable
internal fun PrintProgress(s: PrinterStatus) {
    val space = SpoolwardenTheme.space
    val clock = s.eta?.let { formatClock(it) }
    val parts = listOfNotNull(
        if (s.layer != null && s.totalLayers != null) stringResource(R.string.printer_progress_layer, s.layer, s.totalLayers) else null,
        if (s.remainingMin > 0) stringResource(R.string.printer_progress_left, timeLeft(s.remainingMin)) else null,
        clock?.let { stringResource(R.string.printer_progress_done, it) },
    )
    val spoken = if (s.layer != null && s.totalLayers != null && s.remainingMin > 0) {
        stringResource(
            R.string.a11y_printer_progress, s.stage.ifBlank { stringResource(R.string.printer_job_printing) }, s.job,
            s.percent, s.layer, s.totalLayers, timeLeft(s.remainingMin),
        )
    } else {
        null
    }
    val percent = stringResource(R.string.printer_percent, s.percent)
    Column(
        Modifier.semantics(mergeDescendants = true) { if (spoken != null) contentDescription = spoken },
        verticalArrangement = Arrangement.spacedBy(space.s1),
    ) {
        Row(horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically) {
            SwProgress(s.percent / PERCENT, Modifier.weight(1f))
            Text(percent, style = SpoolwardenTheme.type.data)
        }
        if (parts.isNotEmpty()) Text(parts.joinToString(SEPARATOR), style = SpoolwardenTheme.type.dataSmall)
    }
}

@Composable
internal fun timeLeft(minutes: Int): String {
    val (hours, rest) = hoursAndMinutes(minutes)
    return if (hours > 0) stringResource(R.string.printer_time_hours, hours, rest) else stringResource(R.string.printer_time_minutes, rest)
}

@Composable
internal fun temperatures(s: PrinterStatus): String {
    val t = s.temps
    val parts = buildList {
        t.nozzle.forEachIndexed { i, n ->
            add(
                if (t.nozzle.size > 1) stringResource(R.string.printer_temp_nozzle_n, i + 1, degrees(n.current), degrees(n.target))
                else stringResource(R.string.printer_temp_nozzle, degrees(n.current), degrees(n.target)),
            )
        }
        t.bed?.let { add(stringResource(R.string.printer_temp_bed, degrees(it.current), degrees(it.target))) }
        t.chamber?.let { add(stringResource(R.string.printer_temp_chamber, degrees(it.current))) }
    }
    return parts.joinToString(SEPARATOR)
}

/** A temperature in whole degrees; a dash when the printer does not say. */
internal fun degrees(value: Double?): String = value?.roundToInt()?.toString() ?: "–"

/** Pause / Resume (the main button while a print runs), the light, and Stop print apart at the right. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun Controls(printer: Printer, state: PrinterUiState, viewModel: PrinterViewModel) {
    val space = SpoolwardenTheme.space
    val can = state.controlsEnabled
    val active = state.printing
    val showLight = state.status?.light != null
    if (active || showLight) {
        FlowRow(horizontalArrangement = Arrangement.spacedBy(space.s2), verticalArrangement = Arrangement.spacedBy(space.s2)) {
            if (state.running || state.paused) {
                SwButton(
                    stringResource(if (state.paused) R.string.printer_resume else R.string.printer_pause),
                    viewModel::pauseOrResume, kind = SwButtonKind.Main, enabled = can,
                )
            }
            if (showLight) {
                SwButton(
                    stringResource(if (state.lightOn) R.string.printer_light_off else R.string.printer_light_on),
                    viewModel::toggleLight, enabled = can,
                )
            }
        }
        if (active) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
                SwButton(stringResource(R.string.printer_stop), viewModel::askStop, kind = SwButtonKind.Destructive, enabled = can)
            }
        }
        when {
            !PrinterHelp.isConnected(printer.state) -> Reason(R.string.slot_load_disabled)
            state.commandBusy -> Reason(R.string.printer_waiting)
        }
    }
    state.commandNote?.let { ResultLine(it) }
}

@Composable
internal fun Reason(@StringRes words: Int) {
    Text(stringResource(words), color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodySmall)
}

@Composable
internal fun CameraPanel(
    printer: Printer,
    camera: CameraSource,
    visible: Boolean,
    shown: Boolean,
    onShown: (Boolean) -> Unit,
    onPairAgain: () -> Unit,
) {
    if (!printer.configured || printer.camera.kind == null) return
    var big by rememberSaveable { mutableStateOf(false) }
    val space = SpoolwardenTheme.space
    PrinterPanel(
        title = stringResource(R.string.printer_camera_title),
        action = {
            SwButton(
                stringResource(if (shown) R.string.common_hide else R.string.common_show), { onShown(!shown) },
                kind = SwButtonKind.Quiet,
            )
        },
    ) {
        if (!shown) return@PrinterPanel
        val kind = printer.camera.kind
        if (kind != PrinterScreenTokens.CAMERA_HLS && kind != PrinterScreenTokens.CAMERA_MJPEG) {
            Text(stringResource(R.string.printer_camera_unsupported), color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodyMedium)
            return@PrinterPanel
        }
        val open = stringResource(R.string.a11y_action_open)
        val picture = Modifier.fillMaxWidth().aspectRatio(CAMERA_RATIO).clip(SpoolwardenTheme.shapes.r)
            .background(SpoolwardenTheme.colors.surface3)
        Box(picture.clickable(onClickLabel = open) { big = true }) {
            if (visible && !big) CameraPlayer(printer, camera, onPairAgain)
            Box(
                Modifier.align(Alignment.BottomEnd).padding(space.s2)
                    .background(SpoolwardenTheme.colors.text.copy(alpha = 0.55f), CircleShape).padding(space.s1),
            ) {
                SwIcon(R.drawable.sw_ic_search, null, size = SwIconSize.Small, tint = SpoolwardenTheme.colors.surface)
            }
        }
    }
    if (big) CameraFullscreenDialog(printer, camera, visible, onPairAgain) { big = false }
}

@Composable
private fun CameraFullscreenDialog(
    printer: Printer,
    camera: CameraSource,
    visible: Boolean,
    onPairAgain: () -> Unit,
    onClose: () -> Unit,
) {
    val space = SpoolwardenTheme.space
    Dialog(
        onDismissRequest = onClose,
        properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false),
    ) {
        Landscape()
        Box(Modifier.fillMaxSize().background(SpoolwardenTheme.colors.surface3)) {
            if (visible) CameraPlayer(printer, camera, onPairAgain)
            Box(
                Modifier.align(Alignment.TopEnd).safeDrawingPadding().padding(space.s2)
                    .background(SpoolwardenTheme.colors.text.copy(alpha = 0.55f), CircleShape),
            ) {
                SwIconButton(
                    R.drawable.sw_ic_close, stringResource(R.string.common_close), onClose,
                    tint = SpoolwardenTheme.colors.surface,
                )
            }
        }
    }
}

@Composable
private fun CameraPlayer(printer: Printer, camera: CameraSource, onPairAgain: () -> Unit) {
    val fill = Modifier.fillMaxSize()
    when (printer.camera.kind) {
        PrinterScreenTokens.CAMERA_HLS -> HlsPlayer(camera.client, camera.hlsUrl, camera.headers, printer.name, fill, onPairAgain)
        PrinterScreenTokens.CAMERA_MJPEG -> MjpegView(camera.client, camera.mjpegUrl, camera.headers, printer.name, fill, onPairAgain)
    }
}

/**
 * The full-screen picture is shown in landscape; the phone's orientation is given back when it really closes.
 */
@Composable
internal fun Landscape() {
    val activity = LocalContext.current as? Activity ?: return
    var before by rememberSaveable { mutableIntStateOf(NOT_SAVED) }
    DisposableEffect(activity) {
        if (before == NOT_SAVED) before = activity.requestedOrientation
        activity.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
        onDispose { if (!activity.isChangingConfigurations) activity.requestedOrientation = before }
    }
}
