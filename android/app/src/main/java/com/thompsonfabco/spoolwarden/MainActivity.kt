package com.thompsonfabco.spoolwarden

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.view.accessibility.AccessibilityManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.viewModels
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.core.splashscreen.SplashScreen.Companion.installSplashScreen
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.thompsonfabco.spoolwarden.alerts.AlertNotifier
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.HubAnswer
import com.thompsonfabco.spoolwarden.net.ServerInfo
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.session.Startup
import com.thompsonfabco.spoolwarden.session.isPaired
import com.thompsonfabco.spoolwarden.tags.disableTagReader
import com.thompsonfabco.spoolwarden.tags.enableTagReader
import com.thompsonfabco.spoolwarden.ui.app.applyNightMode
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.LocalTopBarActions
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.components.TopBarActions
import com.thompsonfabco.spoolwarden.ui.demo.DemoNotice
import com.thompsonfabco.spoolwarden.ui.demo.demoNoticeShown
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.BUILT_LOOKS
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.resolveDark
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import com.thompsonfabco.spoolwarden.ui.app.AppFrame as ShellAppFrame
import com.thompsonfabco.spoolwarden.ui.app.LookedAppFrame as ShellLookedAppFrame
import com.thompsonfabco.spoolwarden.ui.app.RememberHubLook as ShellRememberHubLook
import com.thompsonfabco.spoolwarden.ui.app.SpoolwardenApp as ShellSpoolwardenApp
import com.thompsonfabco.spoolwarden.ui.app.appEdgeToEdge as shellAppEdgeToEdge

class MainActivity : ComponentActivity() {
    private val app: AppViewModel by viewModels()
    private val authCallbackUri = MutableStateFlow<Uri?>(null)

    private fun handleAuthCallbackIntent(intent: Intent?) {
        val data = intent?.data ?: return
        if (data.scheme == "spoolwarden" && data.host == "auth" && data.path?.startsWith("/callback") == true) {
            authCallbackUri.value = data
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        // The system splash stays on the --bg ground until the stored pairing and appearance are read.
        val splash = installSplashScreen()
        super.onCreate(savedInstanceState)
        splash.setKeepOnScreenCondition { app.startup.value == null }
        appEdgeToEdge()
        // a tapped alert notification names the place it opens; a recreated activity has used it already
        if (savedInstanceState == null) {
            app.openAlert(AlertNotifier.targetOf(intent))
            handleAuthCallbackIntent(intent)
        }
        setContent {
            val startup by app.startup.collectAsStateWithLifecycle()
            // Nothing is drawn (the splash shows) until the stored pairing and appearance have been read.
            startup?.let { start ->
                val appearance by app.settings.appearance.collectAsStateWithLifecycle(initialValue = start.appearance)
                val dark = resolveDark(appearance, isSystemInDarkTheme())
                // The bars follow the resolved appearance; the phone's own flip is keyed too (API 29/30 handle uiMode).
                val systemDark = isSystemInDarkTheme()
                LaunchedEffect(appearance, systemDark) { appEdgeToEdge(if (dark) Appearance.Dark else Appearance.Light) }
                // The next launch follows the choice.
                LaunchedEffect(appearance) { applyNightMode(appearance) }
                // the shell's toast queue: screens reach it through LocalToast
                val toastContext = LocalContext.current
                val toast = remember {
                    SwToastState(touchExploration = {
                        toastContext.getSystemService(AccessibilityManager::class.java)?.isTouchExplorationEnabled == true
                    })
                }
                val topBarActions = remember { TopBarActions() }
                LookedAppFrame(appearance, start, app.settings.lookChoice, app.settings.hubLook) { look ->
                    CompositionLocalProvider(LocalToast provides toast, LocalTopBarActions provides topBarActions) {
                        SpoolwardenApp(app, start.paired, appearance, look, toast, topBarActions, authCallbackUri)
                    }
                }
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        app.openAlert(AlertNotifier.targetOf(intent))
        handleAuthCallbackIntent(intent)
    }

    override fun onResume() {
        super.onResume()
        enableTagReader()
    }

    override fun onPause() {
        disableTagReader()
        super.onPause()
    }
}

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
internal fun SpoolwardenApp(
    app: AppViewModel,
    paired: Boolean,
    appearance: Appearance,
    look: Look,
    toast: SwToastState,
    topBarActions: TopBarActions,
    authCallbackUri: MutableStateFlow<Uri?> = MutableStateFlow(null),
) = ShellSpoolwardenApp(app, paired, appearance, look, toast, topBarActions, authCallbackUri)

internal fun ComponentActivity.appEdgeToEdge(appearance: Appearance = Appearance.System) =
    shellAppEdgeToEdge(appearance)

@Composable
internal fun AppFrame(
    appearance: Appearance = Appearance.System,
    handleInsets: Boolean = true,
    look: Look = Look.Console,
    content: @Composable () -> Unit,
) = ShellAppFrame(appearance, handleInsets, look, content)

/**
 * The app's root with the theme it resolves: the phone's own choice wins; without one, the Hub's default as last seen;
 * without that, Console (S6.3). Both come as flows, so a choice made in Settings recomposes the theme at once. [content]
 * gets the look in use.
 */
@Composable
internal fun LookedAppFrame(
    appearance: Appearance,
    start: Startup,
    lookChoice: Flow<Look?>,
    hubLook: Flow<Look?>,
    built: List<Look> = BUILT_LOOKS,
    content: @Composable (Look) -> Unit,
) = ShellLookedAppFrame(appearance, start, lookChoice, hubLook, built, content)

/** The Hub's default theme ([wire], from `GET api/info`) is kept for the phones that have not chosen (S6.3). */
@Composable
internal fun RememberHubLook(wire: String?, remember: (Look) -> Unit) =
    // The Hub's default theme is kept for the phones that have not chosen (S6.3).
    ShellRememberHubLook(wire, remember)

/**
 * The demo notice of the selected Hub. The paired answer ([hub]) decides; the public one ([info]) counts only until that
 * Hub's paired answer has come. A change of [api] (another Hub) starts again with nothing known.
 */
@Composable
internal fun DemoNoticeBanner(
    info: ServerInfo?,
    hub: HubAnswer?,
    config: ServerConfig?,
    inPairing: Boolean,
    settingsOverPairing: Boolean,
    scanning: Boolean,
    api: Api?,
) {
    // kept while the phone is offline and [info] is gone
    var publicDemo by remember(api) { mutableStateOf(false) }
    var demoOn by remember(api, hub) { mutableStateOf(hub?.demo ?: publicDemo) }
    LaunchedEffect(api, info) {
        info?.let {
            publicDemo = it.demo
            if (hub == null) demoOn = it.demo
        }
    }
    if (demoNoticeShown(demoOn, config.isPaired(), inPairing || settingsOverPairing)) {
        DemoNotice(
            leave = { api?.leaveDemo() ?: throw ApiError.noHubPaired() },
            onGone = { demoOn = false },
            // the full-screen scanner has no top bar: the notice clears the status bar itself
            modifier = if (scanning) Modifier.statusBarsPadding() else Modifier,
        )
    }
}

internal fun hubVmKey(hubKey: String): String = "$hubKey:0"
internal fun healthVmKey(hubKey: String): String = "$hubKey:1"
internal fun datastoreVmKey(hubKey: String): String = "$hubKey:2"
internal fun enterpriseLoginVmKey(hubKey: String): String = "enterprise-login:$hubKey"
internal fun presetUpdatesVmKey(api: Api): String = "preset-updates-${System.identityHashCode(api)}"
internal fun spoolVmKey(id: Int): String = "spool-${id}"

internal const val EXPORT_SPOOLS_SET = "inventory-spools" // CSV set of every spool; Api.exportCsv falls back to the 0.7.x name on an older Hub
internal const val CATALOG_PREFILL = "catalog_prefill"
internal const val PRESETS_BUILD_REQUESTED_NOTE = "A build was asked for. It finishes in a minute or two."
internal const val PRESETS_BUILD_FAILED_NOTE = "Could not ask the Hub for a build."
