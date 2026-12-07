package com.thompsonfabco.spoolwarden.ui.pair

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.ContextWrapper
import android.content.pm.PackageManager
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.camera.core.CameraSelector
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.navigationBars
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBars
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsBottomHeight
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.layout.windowInsetsTopHeight
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedCard
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.hapticfeedback.HapticFeedbackType
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalHapticFeedback
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwIconButton
import com.thompsonfabco.spoolwarden.ui.openAppSettings
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LifecycleEventEffect
import androidx.lifecycle.compose.LocalLifecycleOwner
import kotlinx.coroutines.delay
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The scanner (05-android-app 4.4): the camera preview full screen under a hint chip, the close button and a square
 * viewfinder, the system bars on a `scrim` band. Reports the first QR code it sees through [onResult] with a short
 * haptic tick. Asks for the camera permission itself. Decodes with zxing-cpp ([QrDecoder]), so no Google Play services
 * are needed. [onClose] is the same as Back; [onEnterAddress] leaves for the address step.
 *
 * [label] puts the scanner in label mode (4.4, "Label mode"): the label texts, no address step, and only a spool label's
 * code ends the scan; any other code shows [LabelScan.NOT_LABEL_TEXT] over the preview and scanning goes on.
 */
@Composable
fun QrScanner(
    onResult: (String) -> Unit,
    onClose: () -> Unit,
    modifier: Modifier = Modifier,
    onEnterAddress: () -> Unit = onClose,
    label: LabelScan? = null,
) {
    val context = LocalContext.current
    val haptic = LocalHapticFeedback.current
    var granted by remember {
        mutableStateOf(ContextCompat.checkSelfPermission(context, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
    }
    var denied by remember { mutableStateOf(false) }
    var cameraFailed by remember { mutableStateOf(false) }
    // label mode: a code that is not a label shows its notice for a while
    var notLabel by remember { mutableIntStateOf(0) }
    var notLabelShown by remember { mutableStateOf(false) }
    LaunchedEffect(notLabel) {
        if (notLabel > 0) {
            notLabelShown = true
            delay(LabelScan.NOTICE_MS)
            notLabelShown = false
        }
    }
    val launcher = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) {
        granted = it
        denied = !it
    }
    LaunchedEffect(Unit) { if (!granted) launcher.launch(Manifest.permission.CAMERA) }
    // back from the app's settings page with the camera allowed
    LifecycleEventEffect(Lifecycle.Event.ON_RESUME) {
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            granted = true
        }
    }
    // Once Android will not ask again, "Try again" can only send the person to the app's settings page.
    val tryAgain = {
        if (context.activity()?.shouldShowRequestPermissionRationale(Manifest.permission.CAMERA) == false) {
            context.openAppSettings()
        } else {
            launcher.launch(Manifest.permission.CAMERA)
        }
    }

    // the camera is dark in both appearances: the scanner uses the theme's dark set
    SpoolwardenTheme(Look.Console, Appearance.Dark) {
        val state = when {
            cameraFailed -> ScannerState.CameraFailed
            granted -> ScannerState.Scanning
            denied -> ScannerState.Denied
            else -> ScannerState.Asking
        }
        val notLabelText = stringResource(R.string.label_scan_not_label)
        ScannerFrame(
            state = state,
            onClose = onClose,
            onTryAgain = tryAgain,
            onEnterAddress = onEnterAddress,
            modifier = modifier,
            labelMode = label != null,
            notice = if (notLabelShown) notLabelText else label?.notice,
        ) {
            CameraPreview(
                onResult = { text ->
                    haptic.performHapticFeedback(HapticFeedbackType.TextHandleMove)
                    onResult(text)
                },
                onFailed = { cameraFailed = true },
                accept = if (label != null) ({ text -> labelSpoolNumber(text) != null || inventoryLabelRef(text) != null }) else null,
                onRejected = { notLabel++ },
                rescan = label?.rescan ?: 0,
            )
        }
    }
}

/** What the scanner shows (05-android-app 4.4). */
internal enum class ScannerState { Asking, Scanning, Denied, CameraFailed }

/**
 * The scanner as drawn, without the camera: [preview] fills the screen under the viewfinder, the hint chip and the close
 * button; the system bars sit on a `scrim` band; a refused or failed camera is a panel in its place.
 */
@Composable
internal fun ScannerFrame(
    state: ScannerState,
    onClose: () -> Unit,
    onTryAgain: () -> Unit,
    onEnterAddress: () -> Unit,
    modifier: Modifier = Modifier,
    /** Label mode (4.4): the label's texts, no address step. */
    labelMode: Boolean = false,
    /** A notice line over the preview (label mode). */
    notice: String? = null,
    preview: @Composable () -> Unit,
) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val viewfinder = stringResource(R.string.a11y_qr_viewfinder)
    Box(modifier.fillMaxSize().background(colors.bg)) {
        if (state == ScannerState.Scanning) {
            preview()
            Box(
                Modifier.align(Alignment.Center).fillMaxWidth(VIEWFINDER_FRACTION).aspectRatio(1f)
                    .border(space.s1 / 2, colors.borderStrong).semantics { contentDescription = viewfinder },
            )
        }
        when (state) {
            ScannerState.CameraFailed -> ScanProblem(false, onEnterAddress, onEnterAddress, Modifier.align(Alignment.Center), labelMode)
            ScannerState.Denied -> ScanProblem(true, onTryAgain, onEnterAddress, Modifier.align(Alignment.Center), labelMode)
            else -> Unit
        }
        // the system bars stay visible over a scrim band
        Box(Modifier.align(Alignment.TopCenter).fillMaxWidth().windowInsetsTopHeight(WindowInsets.statusBars).background(colors.scrim))
        Box(
            Modifier.align(Alignment.BottomCenter).fillMaxWidth().windowInsetsBottomHeight(WindowInsets.navigationBars)
                .background(colors.scrim),
        )
        Column(
            Modifier.align(Alignment.TopCenter).fillMaxWidth().windowInsetsPadding(WindowInsets.statusBars).padding(space.s2),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(space.s2),
        ) {
            Box(Modifier.align(Alignment.Start).clip(CircleShape).background(colors.surface)) {
                SwIconButton(R.drawable.sw_ic_close, stringResource(R.string.pair_scan_close), onClose)
            }
            if (state == ScannerState.Scanning) {
                Surface(shape = SpoolwardenTheme.shapes.r, color = colors.surface, contentColor = colors.text) {
                    Text(
                        stringResource(if (labelMode) R.string.label_scan_hint else R.string.pair_scan_hint),
                        Modifier.padding(horizontal = space.s3, vertical = space.s2),
                        style = MaterialTheme.typography.bodyMedium,
                    )
                }
                notice?.let { NoticeCard(NoticeKind.Warn, it) }
            }
        }
    }
}

/** What stands in place of the preview: the camera is refused ([denied]) or could not start (4.4). */
@Composable
internal fun ScanProblem(
    denied: Boolean, onPrimary: () -> Unit, onEnterAddress: () -> Unit, modifier: Modifier = Modifier, labelMode: Boolean = false,
) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    OutlinedCard(
        modifier.padding(space.s4).widthIn(max = SpoolwardenTheme.sizes.columnMax).fillMaxWidth(),
        shape = SpoolwardenTheme.shapes.r,
        colors = CardDefaults.outlinedCardColors(containerColor = colors.surface, contentColor = colors.text),
        border = BorderStroke(SpoolwardenTheme.sizes.hairline, colors.border),
    ) {
        Column(Modifier.padding(space.s4), verticalArrangement = Arrangement.spacedBy(space.s3)) {
            Text(
                stringResource(
                    when {
                        labelMode -> if (denied) R.string.label_scan_denied else R.string.label_scan_failed
                        denied -> R.string.pair_scan_denied
                        else -> R.string.pair_scan_failed
                    },
                ),
                style = MaterialTheme.typography.bodyMedium,
            )
            if (denied) {
                SwButton(stringResource(R.string.common_try_again), onPrimary, Modifier.fillMaxWidth(), kind = SwButtonKind.Main)
                if (!labelMode) SwButton(stringResource(R.string.pair_start_enter_address), onEnterAddress, Modifier.fillMaxWidth())
            } else if (!labelMode) {
                SwButton(stringResource(R.string.pair_start_enter_address), onEnterAddress, Modifier.fillMaxWidth(), kind = SwButtonKind.Main)
            }
        }
    }
}

private const val VIEWFINDER_FRACTION = 0.6f

private fun Context.activity(): Activity? {
    var c = this
    while (c is ContextWrapper) {
        if (c is Activity) return c
        c = c.baseContext
    }
    return null
}

@Composable
private fun CameraPreview(
    onResult: (String) -> Unit,
    onFailed: () -> Unit,
    /** Label mode: only a code this accepts ends the scan; [onRejected] hears of the others. */
    accept: ((String) -> Boolean)? = null,
    onRejected: () -> Unit = {},
    /** Counts up to start scanning again after a result that did not end it. */
    rescan: Int = 0,
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val executor = remember { Executors.newSingleThreadExecutor() }
    val decoder = remember { QrDecoder() }
    val currentOnRejected by rememberUpdatedState(onRejected)
    val currentAccept by rememberUpdatedState(accept)
    val gate by rememberUpdatedState(
        remember(rescan) {
            QrFrameGate<ImageProxy> { frame ->
                decoder.decode(frame)?.let { text ->
                    if (currentAccept?.invoke(text) != false) text else {
                        ContextCompat.getMainExecutor(context).execute { currentOnRejected() }
                        null
                    }
                }
            }
        },
    )
    val currentOnResult by rememberUpdatedState(onResult)
    val currentOnFailed by rememberUpdatedState(onFailed)
    val preview = remember { Preview.Builder().build() }
    val analysis = remember {
        ImageAnalysis.Builder().setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST).build()
    }
    val disposed = remember { AtomicBoolean(false) }
    var provider by remember { mutableStateOf<ProcessCameraProvider?>(null) }

    DisposableEffect(Unit) {
        onDispose {
            disposed.set(true)
            // Unbind only our own use cases; other screens (e.g. photo capture) may have theirs bound.
            provider?.unbind(preview, analysis)
            analysis.clearAnalyzer()
            executor.shutdown()
        }
    }

    AndroidView(
        modifier = Modifier.fillMaxSize(),
        factory = { ctx ->
            val view = PreviewView(ctx)
            preview.surfaceProvider = view.surfaceProvider
            val future = ProcessCameraProvider.getInstance(ctx)
            future.addListener({
                if (disposed.get()) return@addListener
                // No camera, camera in use, or CameraX failed to start: offer typing the address instead of crashing.
                val cameraProvider = try {
                    future.get()
                } catch (_: Exception) {
                    currentOnFailed()
                    return@addListener
                }
                // Decodes on the executor; frames that arrive meanwhile are dropped (KEEP_ONLY_LATEST and the gate).
                analysis.setAnalyzer(executor) { proxy ->
                    gate.offer(proxy, proxy::close)?.let { text ->
                        ContextCompat.getMainExecutor(context).execute { currentOnResult(text) }
                    }
                }
                try {
                    cameraProvider.bindToLifecycle(lifecycleOwner, CameraSelector.DEFAULT_BACK_CAMERA, preview, analysis)
                    provider = cameraProvider
                } catch (_: Exception) { // IllegalArgumentException (no back camera), IllegalStateException, ...
                    analysis.clearAnalyzer()
                    currentOnFailed()
                }
            }, ContextCompat.getMainExecutor(context))
            view
        },
    )
}
