package com.thompsonfabco.filamentkit

import android.app.UiModeManager
import android.graphics.Color as AndroidColor
import android.net.Uri
import android.os.Build
import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.LocalOnBackPressedDispatcherOwner
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.isImeVisible
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.TextButton
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.nestedscroll.nestedScroll
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.core.splashscreen.SplashScreen.Companion.installSplashScreen
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.compose.ui.platform.LocalContext
import androidx.lifecycle.createSavedStateHandle
import androidx.navigation.NavBackStackEntry
import androidx.navigation.NavController
import androidx.navigation.NavDestination
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.NavGraphBuilder
import androidx.navigation.NavHostController
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.compose.navigation
import androidx.navigation.compose.rememberNavController
import androidx.navigation.toRoute
import com.thompsonfabco.filamentkit.alerts.AlertNotifier
import com.thompsonfabco.filamentkit.alerts.AlertTarget
import com.thompsonfabco.filamentkit.alerts.AlertsLauncher
import com.thompsonfabco.filamentkit.alerts.AlertsRoute
import com.thompsonfabco.filamentkit.alerts.AlertsUi
import com.thompsonfabco.filamentkit.alerts.SettingsAlertsRoute
import com.thompsonfabco.filamentkit.alerts.bannerState
import com.thompsonfabco.filamentkit.nav.AddProfileRoute
import com.thompsonfabco.filamentkit.nav.AddProfileTitle
import com.thompsonfabco.filamentkit.nav.PresetsRoute
import androidx.compose.ui.platform.LocalContext
import androidx.compose.material3.SnackbarResult
import com.thompsonfabco.filamentkit.nav.AddDoneRoute
import com.thompsonfabco.filamentkit.nav.AddOpened
import com.thompsonfabco.filamentkit.nav.AddPhotosRoute
import com.thompsonfabco.filamentkit.nav.AddPreviewRoute
import com.thompsonfabco.filamentkit.nav.AddReviewRoute
import com.thompsonfabco.filamentkit.nav.addDraftId
import com.thompsonfabco.filamentkit.nav.addRoute
import com.thompsonfabco.filamentkit.nav.closeAdd
import com.thompsonfabco.filamentkit.nav.inAdd
import com.thompsonfabco.filamentkit.nav.takesTagTaps
import com.thompsonfabco.filamentkit.nav.HomeGraph
import com.thompsonfabco.filamentkit.nav.HomeRoute
import com.thompsonfabco.filamentkit.nav.LicencesRoute
import com.thompsonfabco.filamentkit.nav.PairGraph
import com.thompsonfabco.filamentkit.nav.PairAddressRoute
import com.thompsonfabco.filamentkit.nav.PairCertificateRoute
import com.thompsonfabco.filamentkit.nav.PairCodeRoute
import com.thompsonfabco.filamentkit.nav.PairFingerprintRoute
import com.thompsonfabco.filamentkit.nav.PairNetworkAccessRoute
import com.thompsonfabco.filamentkit.nav.PairRoute
import com.thompsonfabco.filamentkit.nav.PairScanRoute
import com.thompsonfabco.filamentkit.nav.PrinterMapRoute
import com.thompsonfabco.filamentkit.nav.mapOfferRoute
import com.thompsonfabco.filamentkit.nav.PrinterPickRoute
import com.thompsonfabco.filamentkit.nav.PrinterRoute
import com.thompsonfabco.filamentkit.nav.PrinterSettingsRoute
import com.thompsonfabco.filamentkit.nav.PrintersGraph
import com.thompsonfabco.filamentkit.nav.PrintersRoute
import com.thompsonfabco.filamentkit.nav.RecentGraph
import com.thompsonfabco.filamentkit.nav.RecentCorrectionsRoute
import com.thompsonfabco.filamentkit.nav.RecentRoute
import com.thompsonfabco.filamentkit.nav.RecordEditRoute
import com.thompsonfabco.filamentkit.nav.RecordPhotoRoute
import com.thompsonfabco.filamentkit.nav.RecordRoute
import com.thompsonfabco.filamentkit.nav.SettingsAppearanceRoute
import com.thompsonfabco.filamentkit.nav.SettingsDeveloperRoute
import com.thompsonfabco.filamentkit.nav.SettingsGraph
import com.thompsonfabco.filamentkit.nav.SettingsHubRoute
import com.thompsonfabco.filamentkit.nav.SettingsRoute
import com.thompsonfabco.filamentkit.nav.SettingsUpdatesRoute
import com.thompsonfabco.filamentkit.nav.SpoolLoadPreviewRoute
import com.thompsonfabco.filamentkit.nav.SpoolLoadRoute
import com.thompsonfabco.filamentkit.nav.SpoolLoadSlotRoute
import com.thompsonfabco.filamentkit.nav.SpoolRoute
import com.thompsonfabco.filamentkit.nav.TagLinkPreviewRoute
import com.thompsonfabco.filamentkit.nav.TagLinkRoute
import com.thompsonfabco.filamentkit.nav.TagRoute
import com.thompsonfabco.filamentkit.nav.SpoolsGraph
import com.thompsonfabco.filamentkit.nav.SpoolsScanRoute
import com.thompsonfabco.filamentkit.ui.spool.LabelSource
import com.thompsonfabco.filamentkit.ui.pair.LabelLookup
import com.thompsonfabco.filamentkit.ui.pair.LabelScan
import com.thompsonfabco.filamentkit.ui.pair.labelSpoolNumber
import com.thompsonfabco.filamentkit.ui.pair.lookupLabelSpool
import com.thompsonfabco.filamentkit.nav.SpoolsRoute
import com.thompsonfabco.filamentkit.nav.Tab
import com.thompsonfabco.filamentkit.nav.TabTap
import com.thompsonfabco.filamentkit.nav.clearSavedStacks
import com.thompsonfabco.filamentkit.nav.hubAddress
import com.thompsonfabco.filamentkit.nav.hubIdentity
import com.thompsonfabco.filamentkit.nav.hubState
import com.thompsonfabco.filamentkit.nav.inPairing
import com.thompsonfabco.filamentkit.nav.isTabRoot
import com.thompsonfabco.filamentkit.nav.keepLastKnown
import com.thompsonfabco.filamentkit.nav.openAdd
import com.thompsonfabco.filamentkit.nav.popToRootThrough
import com.thompsonfabco.filamentkit.nav.selectTab
import com.thompsonfabco.filamentkit.nav.settingsOverPairing
import com.thompsonfabco.filamentkit.nav.showsBackArrow
import com.thompsonfabco.filamentkit.nav.tab
import com.thompsonfabco.filamentkit.nav.tabTap
import com.thompsonfabco.filamentkit.nav.TagTapped
import com.thompsonfabco.filamentkit.nav.openAddOnce
import com.thompsonfabco.filamentkit.nav.openTag
import com.thompsonfabco.filamentkit.nav.routeTagTap
import com.thompsonfabco.filamentkit.nav.tagUidOf
import com.thompsonfabco.filamentkit.net.Api
import com.thompsonfabco.filamentkit.net.ApiError
import com.thompsonfabco.filamentkit.net.ProfileStatus
import com.thompsonfabco.filamentkit.net.ServerInfo
import com.thompsonfabco.filamentkit.net.SpoolFilter
import com.thompsonfabco.filamentkit.session.CONNECTION_POLL_MS
import com.thompsonfabco.filamentkit.session.AppViewModel
import com.thompsonfabco.filamentkit.session.Startup
import com.thompsonfabco.filamentkit.session.Connection
import com.thompsonfabco.filamentkit.session.PairNotice
import com.thompsonfabco.filamentkit.session.canTrust
import com.thompsonfabco.filamentkit.session.isPaired
import com.thompsonfabco.filamentkit.tags.TagEvents
import com.thompsonfabco.filamentkit.tags.disableTagReader
import com.thompsonfabco.filamentkit.tags.enableTagReader
import com.thompsonfabco.filamentkit.ui.rememberLocalNetworkAccess
import com.thompsonfabco.filamentkit.ui.alerts.AlertBannerActions
import com.thompsonfabco.filamentkit.ui.demo.DemoNotice
import com.thompsonfabco.filamentkit.ui.demo.demoNoticeShown
import com.thompsonfabco.filamentkit.ui.alerts.AlertsScreen
import com.thompsonfabco.filamentkit.ui.alerts.alertsPlaceTitle
import com.thompsonfabco.filamentkit.ui.add.AddStep
import com.thompsonfabco.filamentkit.ui.add.AddStepRoute
import com.thompsonfabco.filamentkit.ui.add.text
import com.thompsonfabco.filamentkit.ui.add.IntakeApi
import com.thompsonfabco.filamentkit.ui.add.TagTaps
import com.thompsonfabco.filamentkit.ui.auth.EnterpriseLoginScreen
import com.thompsonfabco.filamentkit.ui.auth.EnterpriseLoginViewModel
import com.thompsonfabco.filamentkit.ui.home.DebugHomeExtra
import com.thompsonfabco.filamentkit.ui.components.AppearanceMenu
import com.thompsonfabco.filamentkit.ui.components.HubFacts
import com.thompsonfabco.filamentkit.ui.components.HubNotice
import com.thompsonfabco.filamentkit.ui.components.HubNoticeKind
import com.thompsonfabco.filamentkit.ui.components.NoticeKind
import com.thompsonfabco.filamentkit.ui.components.HubSheet
import com.thompsonfabco.filamentkit.ui.components.HubSheetActions
import com.thompsonfabco.filamentkit.ui.components.LocalNetworkNotice
import com.thompsonfabco.filamentkit.ui.components.LocalToast
import com.thompsonfabco.filamentkit.ui.components.LocalTopBarActions
import com.thompsonfabco.filamentkit.ui.components.TopBarActions
import com.thompsonfabco.filamentkit.ui.components.SwAction
import com.thompsonfabco.filamentkit.ui.components.SwButtonKind
import com.thompsonfabco.filamentkit.ui.components.SwConnectionChip
import com.thompsonfabco.filamentkit.ui.components.SwDialog
import com.thompsonfabco.filamentkit.ui.components.SwDialogButton
import com.thompsonfabco.filamentkit.ui.components.SwNav
import com.thompsonfabco.filamentkit.ui.components.PillMore
import com.thompsonfabco.filamentkit.ui.components.SwPills
import com.thompsonfabco.filamentkit.ui.components.SwSectionDrill
import com.thompsonfabco.filamentkit.ui.components.rememberSectionDrill
import com.thompsonfabco.filamentkit.ui.components.underSectionList
import com.thompsonfabco.filamentkit.ui.components.contentInsetSides
import com.thompsonfabco.filamentkit.ui.components.paletteMore
import com.thompsonfabco.filamentkit.ui.components.SwToastHost
import android.view.accessibility.AccessibilityManager
import com.thompsonfabco.filamentkit.ui.components.SwToastState
import com.thompsonfabco.filamentkit.ui.components.SwTopBar
import com.thompsonfabco.filamentkit.ui.history.HistoryEditEntry
import com.thompsonfabco.filamentkit.ui.history.CorrectionsEntry
import com.thompsonfabco.filamentkit.ui.history.HistoryListEntry
import com.thompsonfabco.filamentkit.ui.history.HistoryPhotoEntry
import com.thompsonfabco.filamentkit.ui.history.HistoryRecordEntry
import com.thompsonfabco.filamentkit.ui.history.UndoFlow
import com.thompsonfabco.filamentkit.ui.history.showUndoable
import com.thompsonfabco.filamentkit.ui.home.HomePrintersViewModel
import com.thompsonfabco.filamentkit.ui.hub.HubGlanceRoute
import com.thompsonfabco.filamentkit.ui.hub.HubScreen
import com.thompsonfabco.filamentkit.ui.hub.HealthViewModel
import com.thompsonfabco.filamentkit.ui.hub.HubViewModel
import com.thompsonfabco.filamentkit.ui.hub.gettingStartedLine
import com.thompsonfabco.filamentkit.ui.hub.hubPlaceTitle
import com.thompsonfabco.filamentkit.ui.hub.hubText
import com.thompsonfabco.filamentkit.ui.home.HomeScreen
import com.thompsonfabco.filamentkit.ui.home.VersionLine
import com.thompsonfabco.filamentkit.ui.home.labelReaderOff
import com.thompsonfabco.filamentkit.ui.home.showLabelPhotos
import com.thompsonfabco.filamentkit.ui.home.versionLine
import com.thompsonfabco.filamentkit.ui.pair.MismatchSource
import com.thompsonfabco.filamentkit.ui.pair.PairAddressScreen
import com.thompsonfabco.filamentkit.ui.pair.PairCertificateScreen
import com.thompsonfabco.filamentkit.ui.pair.PairCodeScreen
import com.thompsonfabco.filamentkit.ui.pair.PairFingerprintScreen
import com.thompsonfabco.filamentkit.ui.pair.PairNetworkAccessScreen
import com.thompsonfabco.filamentkit.ui.pair.PairTopBarOverflow
import com.thompsonfabco.filamentkit.ui.pair.PairRouteSync
import com.thompsonfabco.filamentkit.ui.pair.PairStartScreen
import com.thompsonfabco.filamentkit.ui.pair.QrScanner
import com.thompsonfabco.filamentkit.ui.pair.pairViewModel
import com.thompsonfabco.filamentkit.ui.pair.routeSource
import com.thompsonfabco.filamentkit.ui.printers.ManualMapEntry
import com.thompsonfabco.filamentkit.ui.printers.PickSpoolEntry
import com.thompsonfabco.filamentkit.ui.printers.PrinterEntry
import com.thompsonfabco.filamentkit.ui.printers.PrinterSettingsEntry
import com.thompsonfabco.filamentkit.ui.printers.printerPlaceTitle
import com.thompsonfabco.filamentkit.ui.printers.PrintersListEntry
import com.thompsonfabco.filamentkit.ui.presets.PresetsBackend
import com.thompsonfabco.filamentkit.ui.presets.PresetsScreen
import com.thompsonfabco.filamentkit.ui.presets.PresetsViewModel
import com.thompsonfabco.filamentkit.ui.profile.AddProfileScreen
import com.thompsonfabco.filamentkit.ui.profile.AddProfileViewModel
import com.thompsonfabco.filamentkit.ui.profile.ProfileApi
import com.thompsonfabco.filamentkit.ui.profile.ProfileField
import com.thompsonfabco.filamentkit.ui.search.SearchScreen
import com.thompsonfabco.filamentkit.ui.search.SearchViewModel
import com.thompsonfabco.filamentkit.ui.settings.AlertsActions
import com.thompsonfabco.filamentkit.ui.settings.AlertsConfigModel
import com.thompsonfabco.filamentkit.ui.settings.AlertsFacts
import com.thompsonfabco.filamentkit.ui.settings.HubPage
import com.thompsonfabco.filamentkit.ui.settings.SettingsActions
import com.thompsonfabco.filamentkit.ui.settings.SettingsFacts
import com.thompsonfabco.filamentkit.ui.settings.SettingsGroup
import com.thompsonfabco.filamentkit.ui.settings.SettingsGroupPage
import com.thompsonfabco.filamentkit.ui.settings.SettingsHub
import com.thompsonfabco.filamentkit.ui.settings.SettingsScreen
import com.thompsonfabco.filamentkit.ui.settings.SettingsVoiceRoute
import com.thompsonfabco.filamentkit.ui.settings.UpdateActions
import com.thompsonfabco.filamentkit.ui.settings.VoiceActions
import com.thompsonfabco.filamentkit.ui.settings.icon
import com.thompsonfabco.filamentkit.ui.settings.settingsGroups
import com.thompsonfabco.filamentkit.ui.settings.titleText
import com.thompsonfabco.filamentkit.ui.settings.voicePlaceTitle
import com.thompsonfabco.filamentkit.ui.spool.LinkFindScreen
import com.thompsonfabco.filamentkit.ui.spool.LinkFindViewModel
import com.thompsonfabco.filamentkit.ui.spool.LinkPreviewScreen
import com.thompsonfabco.filamentkit.ui.spool.LinkPreviewViewModel
import com.thompsonfabco.filamentkit.ui.spool.LoadBackend
import com.thompsonfabco.filamentkit.ui.spool.LoadPreviewScreen
import com.thompsonfabco.filamentkit.ui.spool.LoadPreviewViewModel
import com.thompsonfabco.filamentkit.ui.spool.LoadPrintersScreen
import com.thompsonfabco.filamentkit.ui.spool.LoadPrintersViewModel
import com.thompsonfabco.filamentkit.ui.spool.LoadSlotsScreen
import com.thompsonfabco.filamentkit.ui.spool.LoadSlotsViewModel
import com.thompsonfabco.filamentkit.ui.spool.SpoolBackend
import com.thompsonfabco.filamentkit.ui.spool.SpoolResult
import com.thompsonfabco.filamentkit.ui.spool.SpoolCache
import com.thompsonfabco.filamentkit.ui.spool.SpoolScreen
import com.thompsonfabco.filamentkit.ui.spool.SpoolSummary
import com.thompsonfabco.filamentkit.ui.spool.SpoolViewModel
import com.thompsonfabco.filamentkit.ui.spool.TagScreen
import com.thompsonfabco.filamentkit.ui.spool.TagViewModel
import com.thompsonfabco.filamentkit.ui.spool.toSpoolSummary
import com.thompsonfabco.filamentkit.ui.parseWeight
import com.thompsonfabco.filamentkit.ui.theme.Appearance
import com.thompsonfabco.filamentkit.ui.theme.BUILT_LOOKS
import com.thompsonfabco.filamentkit.ui.theme.LocalNavStyle
import com.thompsonfabco.filamentkit.ui.theme.Look
import com.thompsonfabco.filamentkit.ui.theme.NavStyle
import com.thompsonfabco.filamentkit.ui.theme.SpoolwardenTheme
import com.thompsonfabco.filamentkit.ui.theme.WindowClass
import com.thompsonfabco.filamentkit.ui.theme.lookFromWire
import com.thompsonfabco.filamentkit.ui.theme.resolveDark
import com.thompsonfabco.filamentkit.ui.theme.resolveLook
import com.thompsonfabco.filamentkit.update.UpdateUi
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.emptyFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.launch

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

/**
 * Navigation for the whole app (05-android-app 2.1): the pairing graph, and the main graph with one stack per tab.
 * Start is the pairing graph when no Hub is stored ([paired] false), else Home.
 */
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
) {
    // API 37: every LAN socket needs ACCESS_LOCAL_NETWORK. Asked once at start; the session waits for it.
    val localNetwork = rememberLocalNetworkAccess(autoRequest = true, onGranted = app.session::refresh)
    val nav = rememberNavController()
    val entry by nav.currentBackStackEntryAsState()
    val destination = entry?.destination
    val inPairing = destination.inPairing()
    val tab = destination.tab()
    // Settings opened from the pairing graph's overflow: part of pairing: no bottom bar, no Hub chip, Back returns to the step
    val pairingBelow = runCatching { nav.getBackStackEntry<PairGraph>() }.isSuccess
    val settingsOverPairing = settingsOverPairing(inPairing, tab, pairingBelow)

    val api by app.session.api.collectAsStateWithLifecycle()
    val config by app.session.config.collectAsStateWithLifecycle()
    val pairings by app.session.pairings.collectAsStateWithLifecycle()
    val skipFingerprintCheck by app.settings.skipFingerprintCheck.collectAsStateWithLifecycle(initialValue = false)
    val connection by app.session.connection.collectAsStateWithLifecycle()
    val notice by app.router.notice.collectAsStateWithLifecycle()
    val alertsUi by app.alerts.state.collectAsStateWithLifecycle()
    val alertsOn by app.alertsStore.on.collectAsStateWithLifecycle(initialValue = false)
    val alertsRulesScope = rememberCoroutineScope()
    val alertsConfigModel = remember(alertsRulesScope) {
        AlertsConfigModel(alertsRulesScope, { app.session.api.value }, app.router::report)
    }
    val alertsConfigUi by alertsConfigModel.state.collectAsStateWithLifecycle()
    val voiceUi by app.voice.state.collectAsStateWithLifecycle()
    // each ask for Spools with the Running low filter on (Home's line, an alert's action) counts one up
    var lowRequest by rememberSaveable { mutableIntStateOf(0) }

    // App-wide, persistent across Hub/GitHub changes (owned by AppViewModel).
    val updater = app.updater
    val online = connection is Connection.Online
    LaunchedEffect(api, online) {
        if (online) updater.onOnline()
        if (api != null) updater.check()
    }
    // Which modules are on (label reading is optional); read again whenever the server comes online.
    val info by produceState<ServerInfo?>(null, api, online) {
        val a = api
        value = if (a == null || !online) null else try {
            a.info()
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (_: Exception) {
            null
        }
    }
    // The Hub's default theme is kept for the phones that have not chosen (S6.3).
    RememberHubLook(info?.look, app::rememberHubLook)
    // The demo notice (05-android-app 3.7): what the Hub last said, kept while it is out of reach; gone once left
    var demoOn by remember { mutableStateOf(false) }
    LaunchedEffect(info) { info?.let { demoOn = it.demo } }
    val labelPhotos = showLabelPhotos(info)
    val version = versionLine(LocalContext.current, BuildConfig.VERSION_NAME, config.isPaired(), info?.version)
    // On screen: the chip follows the server, and is checked right away on return to the app. Not while pairing,
    // where nothing shows it.
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    LaunchedEffect(lifecycle, inPairing) {
        if (inPairing) return@LaunchedEffect
        lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) {
            while (true) {
                app.session.recheck()
                delay(CONNECTION_POLL_MS)
            }
        }
    }
    LaunchedEffect(lifecycle, updater) {
        lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) { updater.onResumed() }
    }
    // Alerts on this phone: on return to the app, a watching service that was stopped (the notification dismissed, Task
    // Manager) starts again while the app is showing
    val appContext = LocalContext.current.applicationContext
    LaunchedEffect(lifecycle, config) {
        lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) { AlertsLauncher.startIfNeeded(appContext) }
    }
    // The Weigh Station voice: read when the Hub answers, so the Settings list knows whether the group exists
    LaunchedEffect(api, online) {
        if (!inPairing && api != null && online) app.voice.refresh()
    }
    // Hub alert rules: read when connected so Settings > Alerts can show and edit them
    LaunchedEffect(api, online, inPairing) {
        if (api == null) alertsConfigModel.clear()
        else if (!inPairing && online) alertsConfigModel.refresh()
    }
    // The banners, the Alerts list and the running-low count are read about every 10 s while the app is showing: a day
    // back for the banners, seven days for the list
    val onAlertsList = destination?.hasRoute(AlertsRoute::class) == true
    LaunchedEffect(lifecycle, api, online, inPairing, onAlertsList) {
        if (inPairing || api == null || !online) return@LaunchedEffect
        lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) {
            var round = 0
            while (true) {
                app.alerts.refresh(if (onAlertsList) AlertsUi.LIST_DAYS else AlertsUi.BANNER_DAYS)
                if (round++ % LOW_EVERY == 0) app.alerts.refreshLow()
                delay(ALERTS_POLL_MS)
            }
        }
    }

    // the Hub that was paired when pairing was opened over the main graph
    var hubBefore by rememberSaveable { mutableStateOf<String?>(null) }
    // screens ask for the client at each call, so a trusted certificate or a re-pair reaches them with their state intact
    fun currentApi(): Api = app.session.api.value ?: throw ApiError.noHubPaired()
    // The Hub at a glance: one read per Api, shared by Home's Getting started line and the Hub screen
    val hubKey = "${config?.fingerprint.orEmpty()}:${System.identityHashCode(api)}"
    val hubVm: HubViewModel = viewModel(key = "$hubKey:0", factory = viewModelFactory {
        initializer { HubViewModel(load = { currentApi().hub() }) }
    })
    val hubUi by hubVm.state.collectAsStateWithLifecycle()
    // `api/hub` says it too (05-android-app 3.7)
    LaunchedEffect(hubUi.hub) { hubUi.hub?.let { demoOn = it.demo } }
    // Scan a label and Print a label are absent until the Hub has the label routes
    val labelRoutes by produceState(false, api, online) {
        val a = api
        value = if (a == null || !online) value else try {
            a.labelRoutes()
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (_: Exception) {
            false
        }
    }
    // the check history table on the Hub screen
    val healthVm: HealthViewModel = viewModel(key = "$hubKey:1", factory = viewModelFactory {
        initializer { HealthViewModel(load = { days -> currentApi().health(days) }) }
    })
    val healthUi by healthVm.state.collectAsStateWithLifecycle()
    fun openHubGlance() = nav.navigate(HubGlanceRoute) { launchSingleTop = true }
    fun pushPairing() {
        if (nav.leaveSettingsForPairing()) return
        hubBefore = hubIdentity(config)
        nav.navigate(PairGraph) { launchSingleTop = true }
    }
    val pairScope = rememberCoroutineScope()
    val context = LocalContext.current

    // The user asked to pair again (a screen's button, or the Hub sheet). A 401 or a changed certificate on its own
    // only changes the connection state: it never moves the user or clears a screen.
    val pairAgainRequests by app.router.pairAgainRequests.collectAsStateWithLifecycle()
    LaunchedEffect(pairAgainRequests) {
        if (pairAgainRequests > app.handledPairRequests) {
            app.handledPairRequests = pairAgainRequests
            if (!nav.currentDestination.inPairing()) pushPairing()
        }
    }

    var showEnterpriseLogin by rememberSaveable { mutableStateOf(false) }
    var handledLoginRequests by rememberSaveable { mutableIntStateOf(0) }
    val loginRequests by app.router.loginRequests.collectAsStateWithLifecycle()
    LaunchedEffect(loginRequests) {
        if (loginRequests > handledLoginRequests) {
            handledLoginRequests = loginRequests
            if (!nav.currentDestination.inPairing()) showEnterpriseLogin = true
        }
    }
    val pendingAuthCallbackUri by authCallbackUri.collectAsStateWithLifecycle()
    LaunchedEffect(pendingAuthCallbackUri) {
        if (pendingAuthCallbackUri != null && api != null) showEnterpriseLogin = true
    }

    // Pairing or trusting worked: back to the screen pairing was opened over, else (first start) to Home; the toast says so.
    fun finishPairing(sameHub: Boolean) {
        app.router.clear()
        pairScope.launch {
            // a read error keeps the stacks: it says nothing about which Hub is stored
            val saved = try { app.settings.server.first() } catch (e: java.io.IOException) { null }
            val hubNow = if (saved != null) hubIdentity(saved) else hubBefore
            val said = if (sameHub) {
                context.getString(R.string.pair_cert_stored_trusted)
            } else {
                context.getString(R.string.pair_done, saved?.name.orEmpty())
            }
            if (nav.previousBackStackEntry == null || (!sameHub && hubNow != hubBefore)) {
                // first start, or another Hub: nothing of the old one stays (stacks, saved stacks, their view models)
                nav.clearSavedStacks()
                nav.navigate(HomeGraph) {
                    popUpTo(nav.graph.id) { inclusive = true }
                    launchSingleTop = true
                }
            } else {
                nav.popBackStack<PairGraph>(inclusive = true)
            }
            launch { toast.show(said) }
        }
    }

    // The pairing destinations follow the pairing steps; done leaves through finishPairing.
    val pairOwner = if (inPairing) runCatching { nav.getBackStackEntry<PairGraph>() }.getOrNull() else null
    if (pairOwner != null) {
        PairRouteSync(
            nav, pairViewModel(pairOwner, app.settings), localNetwork.granted, notice,
            onPaired = { finishPairing(sameHub = false) },
        )
    }

    // A tag tap opens tag/{uid} on the stack of the selected tab, anywhere except pairing and the add steps that
    // take taps themselves (photos, check). While a load is being written it waits: the toast says so and the tag opens
    // when the write ends.
    val tapsOn = destination != null && !inPairing && !settingsOverPairing && !destination.takesTagTaps()
    val loadWriting by app.loadGate.writing.collectAsStateWithLifecycle()
    var queuedTag by rememberSaveable { mutableStateOf<String?>(null) }
    val tagWaits = stringResource(R.string.tag_read_wait)
    val tagWaitsLink = stringResource(R.string.tag_read_wait_link)
    // the tag that waited for a write to end opens now; once
    fun openQueued() {
        val uid = queuedTag ?: return
        queuedTag = null
        nav.openTag(uid)
    }
    // a load or a link is being written, or its screen is still showing its answer
    val onWriteStep = destination?.hasRoute(SpoolLoadPreviewRoute::class) == true || destination?.hasRoute(TagLinkPreviewRoute::class) == true
    LaunchedEffect(tapsOn, lifecycle) {
        if (!tapsOn) return@LaunchedEffect
        lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) {
            TagEvents.taps.collect { uid ->
                val routed = nav.routeTagTap(uid, app.loadGate.writing.value, queuedTag)
                queuedTag = routed.queued
                if (routed.what == TagTapped.Waits) {
                    pairScope.launch { toast.show(if (app.loadGate.forLink) tagWaitsLink else tagWaits) }
                }
            }
        }
    }
    // off the write's screen (its own result handling goes first), the waiting tag opens
    LaunchedEffect(loadWriting, tapsOn, onWriteStep) {
        if (!loadWriting && tapsOn && !onWriteStep) openQueued()
    }

    // The Hub connection chip and its sheet.
    val live = hubState(connection, notice, config)
    var shown by remember(config?.name, config?.token, config?.fingerprint) { mutableStateOf(live) }
    LaunchedEffect(live) { shown = keepLastKnown(shown, live) }
    var sheetOpen by rememberSaveable { mutableStateOf(false) }

    val phone = SpoolwardenTheme.window == WindowClass.Phone
    val imeVisible = WindowInsets.isImeVisible
    val openSettingsOverPairing: () -> Unit = { nav.navigate(SettingsGraph) { launchSingleTop = true } }
    val navVisible = !inPairing && !settingsOverPairing && destination != null && !(phone && imeVisible) &&
        destination?.hasRoute(SpoolsScanRoute::class) != true
    // Panes on a phone: the root page is the list of sections, choosing one drills in, and Back at that
    // section's root returns to the list with focus on its row; a screen deeper in a section keeps its own Back
    val listNav = LocalNavStyle.current == NavStyle.List
    val drill = rememberSectionDrill()
    val drillActive = listNav && phone && navVisible
    val atTabRoot = destination.isTabRoot()
    val sectionPage = drill.showsPage(drillActive, atTabRoot)
    val drilledIn = drill.drilledIn(drillActive, atTabRoot)
    val scroll = TopAppBarDefaults.pinnedScrollBehavior()
    val backDispatcher = LocalOnBackPressedDispatcherOwner.current?.onBackPressedDispatcher
    val pairingOverMain = remember(entry) { nav.previousBackStackEntry != null }
    val atPairStart = destination?.hasRoute(PairRoute::class) == true || destination?.hasRoute(PairNetworkAccessRoute::class) == true
    val showBack = showsBackArrow(atTabRoot, inPairing, pairingOverMain, atPairStart) || settingsOverPairing || drilledIn
    val scanning = destination?.hasRoute(PairScanRoute::class) == true || destination?.hasRoute(SpoolsScanRoute::class) == true
    val storedCertificate = destination?.hasRoute(PairCertificateRoute::class) == true &&
        entry?.toRoute<PairCertificateRoute>()?.source == MismatchSource.STORED.routeSource()
    val update by updater.state.collectAsStateWithLifecycle()

    val tabTapped: (Tab) -> Unit = { tapped ->
        // from the list page, or from a sheet over it (the Hub sheet's Hub settings): the section opens, so the list goes
        if (drillActive) drill.enter()
        val here = nav.currentDestination
        when (tabTap(here.tab(), tapped, here.isTabRoot())) {
            TabTap.Switch -> nav.selectTab(tapped)
            TabTap.PopToRoot -> nav.popToRootThrough { backDispatcher?.onBackPressed() }
            TabTap.Stay -> Unit
        }
    }

    // Where an alert's action goes: the printer, the running-low list, else the Alerts list
    fun openAlertTarget(target: AlertTarget) {
        when (target) {
            is AlertTarget.Printer -> {
                // the Printers stack goes back to its root first, so Back from the printer lands on the list
                nav.selectTab(Tab.Printers)
                nav.popBackStack<PrintersRoute>(inclusive = false)
                nav.navigate(PrinterRoute(target.id))
            }
            AlertTarget.RunningLow -> {
                lowRequest++
                tabTapped(Tab.Spools)
            }
            AlertTarget.AlertsList -> nav.navigate(AlertsRoute) { launchSingleTop = true }
            // a link builds its tab's stack, root first, so Back behaves as if the person had navigated there
            is AlertTarget.Spool -> {
                nav.selectTab(Tab.Spools)
                nav.popBackStack<SpoolsRoute>(inclusive = false)
                nav.navigate(SpoolRoute(target.id))
            }
            is AlertTarget.Record -> {
                nav.selectTab(Tab.Recent)
                nav.popBackStack<RecentRoute>(inclusive = false)
                nav.navigate(RecordRoute(target.hid))
            }
        }
    }
    // a tapped alert notification
    val alertTap by app.alertTap.collectAsStateWithLifecycle()
    LaunchedEffect(alertTap, inPairing, destination != null) {
        val target = alertTap ?: return@LaunchedEffect
        if (inPairing || destination == null) return@LaunchedEffect
        app.consumeAlertTap()
        openAlertTarget(target)
    }

    // The spool screens and the tag screens (the design, Android app, "Shared"): declared in the graph of every tab, so they open on the stack of
    // the tab that is selected and the bar keeps showing it.
    val sharedRoutes: NavGraphBuilder.() -> Unit = {
        composable<AlertsRoute> {
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            AlertsScreen(alertsUi, System.currentTimeMillis(), onAction = ::openAlertTarget)
        }

        composable<HubGlanceRoute> {
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            LaunchedEffect(api, online) { if (online) { hubVm.refresh(); healthVm.refresh() } }
            HubScreen(hubUi, online, onTryAgain = hubVm::refresh, health = healthUi, onHealthDays = healthVm::setDays, onHealthTryAgain = healthVm::refresh)
        }

        composable<SpoolRoute> { e ->
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            val route = e.toRoute<SpoolRoute>()
            val spoolVm: SpoolViewModel = viewModel(factory = viewModelFactory {
                initializer {
                    SpoolViewModel(
                        route.id, SpoolBackend.of(::currentApi), SpoolCache.get(route.id), route.tag,
                        route.result?.let(SpoolResult::decode), createSavedStateHandle(),
                    )
                }
            })
            SpoolScreen(
                vm = spoolVm,
                onLoad = { nav.navigate(SpoolLoadRoute(route.id)) },
                onPairAgain = app.router::pairAgain,
                online = online,
                printersOn = info?.printersOn != false,
                label = if (labelRoutes) LabelSource({ size -> currentApi().labelSvg(route.id, size) }) else null,
            )
        }

        composable<SpoolLoadRoute> { e ->
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            val route = e.toRoute<SpoolLoadRoute>()
            val vm: LoadPrintersViewModel = viewModel(factory = viewModelFactory {
                initializer { LoadPrintersViewModel(LoadBackend.of(::currentApi)) }
            })
            LoadPrintersScreen(
                vm = vm,
                spool = SpoolCache.get(route.id),
                onPick = { printer, skipped ->
                    nav.navigate(SpoolLoadSlotRoute(route.id, printer.id, skipped)) {
                        // a skipped step is not a step back: Back from the slots goes to the spool
                        if (skipped) popUpTo<SpoolLoadRoute> { inclusive = true }
                    }
                },
                onOpenPrinters = { tabTapped(Tab.Printers) },
                onPairAgain = app.router::pairAgain,
                online = online,
            )
        }

        composable<SpoolLoadSlotRoute> { e ->
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            val route = e.toRoute<SpoolLoadSlotRoute>()
            val vm: LoadSlotsViewModel = viewModel(factory = viewModelFactory {
                initializer { LoadSlotsViewModel(route.printerId, LoadBackend.of(::currentApi)) }
            })
            LoadSlotsScreen(
                vm = vm,
                spool = SpoolCache.get(route.id),
                skipped = route.skipped,
                onPick = { label -> nav.navigate(SpoolLoadPreviewRoute(route.id, route.printerId, label)) },
                onPairAgain = app.router::pairAgain,
                online = online,
            )
        }

        composable<SpoolLoadPreviewRoute> { e ->
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            val route = e.toRoute<SpoolLoadPreviewRoute>()
            val vm: LoadPreviewViewModel = viewModel(factory = viewModelFactory {
                initializer {
                    LoadPreviewViewModel(
                        SpoolCache.get(route.id) ?: SpoolSummary(route.id, "", "", "", null, null, null),
                        route.printerId, route.slot, LoadBackend.of(::currentApi), app.loadGate,
                    )
                }
            })
            LoadPreviewScreen(
                vm = vm,
                spool = SpoolCache.get(route.id),
                slot = route.slot,
                onBack = { nav.popBackStack() },
                onFinished = { result ->
                    // the spool screen under the load steps shows the result; it is put into that entry's saved state
                    runCatching { nav.getBackStackEntry<SpoolRoute>() }.getOrNull()?.savedStateHandle
                        ?.set(SpoolViewModel.RESULT_KEY, result.encode())
                    nav.popBackStack<SpoolRoute>(inclusive = false)
                    // a tag that waited for the load opens on top of the spool screen, after the steps have gone
                    openQueued()
                },
                onDone = { nav.popBackStack<SpoolRoute>(inclusive = false) },
                onOpenPrinter = {
                    // the Printers stack goes back to its root first, so Back from the printer lands on the list
                    nav.selectTab(Tab.Printers)
                    nav.popBackStack<PrintersRoute>(inclusive = false)
                    nav.navigate(PrinterRoute(route.printerId))
                },
                onPairAgain = app.router::pairAgain,
                online = online,
            )
        }

        composable<TagRoute> { e ->
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            val uid = e.toRoute<TagRoute>().uid
            val vm: TagViewModel = viewModel(factory = viewModelFactory {
                initializer { TagViewModel(uid, SpoolBackend.of(::currentApi)) }
            })
            TagScreen(
                vm = vm,
                uid = uid,
                // the tag screen is replaced by the spool it is linked to
                onLinked = { spool ->
                    nav.navigate(SpoolRoute(spool.id, tag = uid)) { popUpTo<TagRoute> { inclusive = true } }
                },
                onLink = { nav.navigate(TagLinkRoute(uid)) },
                onAddNew = {
                    nav.popBackStack<TagRoute>(inclusive = true)
                    // without label reading on the Hub the new spool is added by hand
                    // an add already open follows the Back rules before a new one replaces it
                    val opened = nav.openAdd(
                        first = {
                            val id = app.addFlows.start(manual = !labelPhotos, tag = uid)
                            if (labelPhotos) AddPhotosRoute(id) else AddReviewRoute(id)
                        },
                        decide = app.addFlows::replaceRule,
                    )
                    // an add that is writing stays, and the person is told why nothing new opened
                    if (opened == AddOpened.KeptWriting) {
                        val reason = nav.currentBackStackEntry?.addDraftId()?.let(app.addFlows::writingReason)
                        if (reason != null) pairScope.launch { toast.show(context.getString(reason)) }
                    }
                },
                onPairAgain = app.router::pairAgain,
                online = online,
            )
        }

        composable<TagLinkRoute> { e ->
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            val uid = e.toRoute<TagLinkRoute>().uid
            val vm: LinkFindViewModel = viewModel(factory = viewModelFactory {
                initializer { LinkFindViewModel(SpoolBackend.of(::currentApi)) }
            })
            LinkFindScreen(
                vm = vm,
                uid = uid,
                onPick = { spool, gross ->
                    SpoolCache.put(spool)
                    nav.navigate(TagLinkPreviewRoute(uid, spool.id, gross))
                },
                onPairAgain = app.router::pairAgain,
                online = online,
            )
        }

        composable<TagLinkPreviewRoute> { e ->
            if (api == null) {
                HubNoticePage(::pushPairing)
                return@composable
            }
            val route = e.toRoute<TagLinkPreviewRoute>()
            val vm: LinkPreviewViewModel = viewModel(factory = viewModelFactory {
                initializer {
                    LinkPreviewViewModel(route.uid, route.spoolId, route.gross?.let(::parseWeight), SpoolBackend.of(::currentApi), app.loadGate)
                }
            })
            LinkPreviewScreen(
                vm = vm,
                uid = route.uid,
                onBack = { nav.popBackStack() },
                // the tag screens are replaced by the spool, which shows the result
                onDone = { result ->
                    nav.navigate(SpoolRoute(route.spoolId, tag = route.uid, result = result.encode())) {
                        popUpTo<TagRoute> { inclusive = true }
                    }
                    openQueued()
                },
                onPairAgain = app.router::pairAgain,
                online = online,
            )
        }
    }

    var sectionSummaries by remember(api) { mutableStateOf<Map<Tab, String>>(emptyMap()) }
    SwNav(
        selected = tab,
        visible = navVisible,
        onSelect = tabTapped,
        summaries = sectionSummaries,
        settingsUpdate = update.available != null,
    ) {
        val addStep: @Composable (String, AddStep) -> Unit = { id, step ->
            AddStepRoute(
                app.addFlows, nav, id, step,
                onPairAgain = app.router::pairAgain,
                // the Filament Catalog form opens filled from the panel; Back returns here with the draft
                onAddCatalogLine = { brand, line, material ->
                    nav.currentBackStackEntry?.savedStateHandle?.set(CATALOG_PREFILL, arrayListOf(brand, line, material))
                    nav.navigate(AddProfileRoute)
                },
                onOpenRecord = { hid ->
                    nav.closeAdd()
                    nav.selectTab(Tab.Recent)
                    nav.navigate(RecordRoute(hid))
                },
            )
        }
        // a read or an add that ends while the person is elsewhere is answered with a snackbar
        val readDoneText = stringResource(R.string.add_photos_read_done)
        val readDoneAction = stringResource(R.string.common_check)
        val addedText = stringResource(R.string.add_done_title)
        LaunchedEffect(app) {
            launch {
                app.addFlows.readFinished.collect { id ->
                    if (nav.currentBackStackEntry?.addDraftId() == id) return@collect
                    launch {
                        val result = toast.show(readDoneText, readDoneAction)
                        if (result == SnackbarResult.ActionPerformed) nav.openAdd(first = { addRoute(AddStep.Check, id) })
                    }
                }
            }
            launch {
                app.addFlows.addFinished.collect { (id, ok) ->
                    if (nav.currentBackStackEntry?.addDraftId() == id) return@collect
                    launch {
                        if (ok) {
                            toast.show(addedText)
                            app.addFlows.release(id)
                        } else {
                            val flow = app.addFlows.get(id)
                            // whatever did not end cleanly says so: the error, spools that may exist, or the Hub's refusal
                            val st = flow.state.value
                            val why = st.error?.message?.resolve(context) ?: st.addedBefore?.text(context) ?: st.parentError
                                ?: context.getString(R.string.common_hub_answer_unknown)
                            val result = toast.show(why, readDoneAction)
                            if (result == SnackbarResult.ActionPerformed) {
                                nav.openAdd(first = { addRoute(AddStep.Preview, id) })
                            } else if (nav.currentBackStackEntry?.addDraftId() != id) {
                                // told and left: the flow is not kept open until a restart (the draft stays)
                                app.addFlows.dropAfterFailure(id)
                            }
                        }
                    }
                }
            }
        }
        Scaffold(
            modifier = Modifier.nestedScroll(scroll.nestedScrollConnection),
            topBar = {
                // the pills of Palette are a row under the top bar on a tablet and wider; nothing on a phone or in another look
                Column {
                    if (!scanning) SwTopBar(
                        title = if (sectionPage) stringResource(R.string.nav_label) else printerPlaceTitle(destination, entry) ?: alertsPlaceTitle(destination) ?: hubPlaceTitle(destination) ?: voicePlaceTitle(destination) ?: placeTitle(destination, entry, storedCertificate),
                        subtitle = if (destination?.hasRoute(HomeRoute::class) == true && !sectionPage) config?.name?.takeIf { it.isNotBlank() } else null,
                        onBack = if (showBack) ({ backDispatcher?.onBackPressed() }) else null,
                        scrollBehavior = scroll,
                    ) {
                        if (!inPairing && !settingsOverPairing) SwConnectionChip(shown, onClick = { sheetOpen = true })
                        AppearanceMenu(appearance, app::setAppearance)
                        // on the list page only the list's own actions show, not the screen's under it
                        if (!sectionPage) topBarActions.content?.invoke(this)
                    }
                    if (demoNoticeShown(demoOn, config.isPaired(), inPairing || settingsOverPairing)) {
                        DemoNotice(
                            leave = { api?.leaveDemo() ?: throw ApiError.noHubPaired() }, onGone = { demoOn = false },
                            // the full-screen scanner has no top bar: the notice clears the status bar itself
                            modifier = if (scanning) Modifier.statusBarsPadding() else Modifier,
                        )
                    }
                    SwPills(
                        tab, navVisible && !scanning, tabTapped, settingsUpdate = update.available != null,
                        more = paletteMore(
                            tab, stringResource(Tab.Settings.label),
                            settingsGroups(BuildConfig.DEBUG, voiceUi.shown).map { group ->
                                val route = group.route()
                                PillMore(
                                    group.titleText(), group.icon, destination?.hasRoute(route::class) == true,
                                    section = stringResource(Tab.Settings.label),
                                ) {
                                    if (destination?.hasRoute(route::class) != true) {
                                        nav.selectTab(Tab.Settings)
                                        nav.navigate(route) { launchSingleTop = true }
                                    }
                                }
                            },
                            onSettings = { tabTapped(Tab.Settings) },
                        ),
                    )
                }
            },
            snackbarHost = { SwToastHost(toast) },
            containerColor = SpoolwardenTheme.colors.bg,
            contentWindowInsets = if (scanning) {
                WindowInsets(0)
            } else {
                WindowInsets.safeDrawing.only(contentInsetSides(navVisible, phone, LocalNavStyle.current == NavStyle.Pills, listNav))
            },
        ) { padding ->
            NavHost(
                nav, startDestination = if (paired) HomeGraph else PairGraph,
                modifier = Modifier.padding(padding).underSectionList(sectionPage),
            ) {
                navigation<PairGraph>(startDestination = PairRoute) {
                    composable<PairRoute> {
                        PairTopBarOverflow(onSettings = openSettingsOverPairing)
                        val pairVm = pairViewModel(remember(it) { nav.getBackStackEntry<PairGraph>() }, app.settings)
                        val ui by pairVm.state.collectAsStateWithLifecycle()
                        // no NSD browse until the local network permission is granted
                        val servers = remember(localNetwork.granted) { if (localNetwork.granted) app.discovery.servers() else flowOf(emptyList()) }
                        val discovered by servers.collectAsStateWithLifecycle(emptyList())
                        PairStartScreen(
                            ui = ui,
                            discovered = discovered,
                            appVersion = BuildConfig.VERSION_NAME,
                            onScan = { nav.navigate(PairScanRoute) },
                            onPick = { pairVm.connectDiscovered(it.host, it.port) },
                            onEnterAddress = { pairVm.startManual() },
                            unpairedBanner = notice is PairNotice.Unpaired || (config != null && !config.isPaired()),
                            access = localNetwork,
                        )
                    }
                    composable<PairNetworkAccessRoute> {
                        PairTopBarOverflow(onSettings = openSettingsOverPairing)
                        PairNetworkAccessScreen(localNetwork, BuildConfig.VERSION_NAME)
                    }
                    composable<PairScanRoute> {
                        val pairVm = pairViewModel(remember(it) { nav.getBackStackEntry<PairGraph>() }, app.settings)
                        // closing, a result and "enter the address" may arrive twice; only the entry on screen is popped
                        val leave = { nav.currentDestination?.hasRoute(PairScanRoute::class) == true && nav.popBackStack() }
                        QrScanner(
                            onResult = { text -> if (leave()) pairVm.onQrScanned(text) },
                            onClose = { leave() },
                            onEnterAddress = { if (leave()) pairVm.startManual() },
                        )
                    }
                    composable<PairAddressRoute> {
                        PairTopBarOverflow(onSettings = openSettingsOverPairing)
                        val pairVm = pairViewModel(remember(it) { nav.getBackStackEntry<PairGraph>() }, app.settings)
                        val ui by pairVm.state.collectAsStateWithLifecycle()
                        PairAddressScreen(ui, pairVm::submitAddress, pairVm::back, localNetwork)
                    }
                    composable<PairFingerprintRoute> {
                        PairTopBarOverflow(onSettings = openSettingsOverPairing)
                        val pairVm = pairViewModel(remember(it) { nav.getBackStackEntry<PairGraph>() }, app.settings)
                        val ui by pairVm.state.collectAsStateWithLifecycle()
                        PairFingerprintScreen(ui, pairVm::confirmFingerprint, pairVm::rejectFingerprint, pairVm::back)
                    }
                    composable<PairCodeRoute> {
                        PairTopBarOverflow(onSettings = openSettingsOverPairing)
                        val pairVm = pairViewModel(remember(it) { nav.getBackStackEntry<PairGraph>() }, app.settings)
                        val ui by pairVm.state.collectAsStateWithLifecycle()
                        PairCodeScreen(ui, pairVm::submitCode, pairVm::back, localNetwork)
                    }
                    composable<PairCertificateRoute> {
                        PairTopBarOverflow(onSettings = openSettingsOverPairing)
                        val pairVm = pairViewModel(remember(it) { nav.getBackStackEntry<PairGraph>() }, app.settings)
                        val ui by pairVm.state.collectAsStateWithLifecycle()
                        val trustFailed by app.trustFailed.collectAsStateWithLifecycle()
                        val toast = LocalToast.current
                        LaunchedEffect(ui.mismatch) { app.clearTrustFailed() }
                        LaunchedEffect(trustFailed) {
                            if (trustFailed) {
                                toast?.show(context.getString(R.string.pair_cert_trust_failed))
                            }
                        }
                        // gone while the screen leaves: nothing is asked then
                        ui.mismatch?.let { m ->
                            PairCertificateScreen(
                                mismatch = m,
                                canTrust = config.canTrust(m.expected),
                                onTrust = { app.trustCertificate(m.expected, m.actual) { finishPairing(sameHub = true) } },
                                onPairAgain = pairVm::pairAgain,
                                onBack = pairVm::back,
                            )
                        }
                    }
                }

                navigation<HomeGraph>(startDestination = HomeRoute) {
                    composable<HomeRoute> {
                        LaunchedEffect(Unit) { app.refreshDrafts() }
                        val drafts by app.draftList.collectAsStateWithLifecycle()
                        // Read each time Home is shown while online; null (card says "not available") when it cannot be read.
                        var presetsReload by remember { mutableIntStateOf(0) }
                        var buildingPresets by remember { mutableStateOf(false) }
                        var presetsNote by remember { mutableStateOf<String?>(null) }
                        var presetsNoteIsError by remember { mutableStateOf(false) }
                        val homeScope = rememberCoroutineScope()
                        val presets by produceState<ProfileStatus?>(null, api, online, presetsReload) {
                            val a = api
                            value = if (a == null || !online) null else try {
                                a.profileStatus()
                            } catch (e: kotlinx.coroutines.CancellationException) {
                                throw e
                            } catch (_: Exception) {
                                null
                            }
                        }
                        val presetUpdates = api?.let { a ->
                            viewModel(key = "preset-updates-${System.identityHashCode(a)}") {
                                com.thompsonfabco.filamentkit.ui.home.PresetUpdatesViewModel(
                                    com.thompsonfabco.filamentkit.ui.home.PresetUpdatesBackend.of(a),
                                )
                            }
                        }
                        val printersVm: HomePrintersViewModel = viewModel(factory = viewModelFactory {
                            initializer { HomePrintersViewModel(load = { currentApi().printers() }) }
                        })
                        val homePrinters by printersVm.state.collectAsStateWithLifecycle()
                        LaunchedEffect(presets) {
                            presets?.let { sectionSummaries = sectionSummaries + (Tab.Home to com.thompsonfabco.filamentkit.ui.components.presetsSummary(it, context.resources)) }
                        }
                        LaunchedEffect(homePrinters) {
                            homePrinters.printers?.let { sectionSummaries = sectionSummaries + (Tab.Printers to com.thompsonfabco.filamentkit.ui.components.printersSummary(it, context.resources)) }
                        }
                        val showPrinters = info?.printersOn != false
                        // read again with each connection check, while Home is on screen
                        LaunchedEffect(lifecycle, online, showPrinters) {
                            if (!online || !showPrinters) return@LaunchedEffect
                            lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) {
                                while (true) {
                                    printersVm.refresh()
                                    delay(CONNECTION_POLL_MS)
                                }
                            }
                        }
                        // read each time Home is shown while online; an older Hub (404) or a failed read shows no line
                        LaunchedEffect(api, online) { if (online && api != null) hubVm.refresh() }
                        LaunchedEffect(presetsNote, presetsNoteIsError) {
                            if (presetsNote != null && !presetsNoteIsError) {
                                delay(CONNECTION_POLL_MS)
                                presetsNote = null
                                presetsReload++
                            }
                        }
                        HomeScreen(
                            connection = connection,
                            drafts = drafts,
                            update = update,
                            printers = homePrinters,
                            showPrinters = showPrinters,
                            onAddSpools = { nav.openAddOnce { AddPhotosRoute(app.addFlows.start(manual = false)) } },
                            onAddByHand = { nav.openAddOnce { AddReviewRoute(app.addFlows.start(manual = true)) } },
                            labelReaderOff = labelReaderOff(info),
                            onResumeDraft = { id -> nav.navigate(addRoute(app.addFlows.stepOf(id), id)) },
                            onDiscardDraft = app::discardDraft,
                            onOpenPrinter = { id ->
                                // the Printers stack goes back to its root first, so Back from the printer lands on the list
                                nav.selectTab(Tab.Printers)
                                nav.popBackStack<PrintersRoute>(inclusive = false)
                                nav.navigate(PrinterRoute(id))
                            },
                            onOpenPrinters = { tabTapped(Tab.Printers) },
                            alertBanner = bannerState(alertsUi.conditions, alertsUi.events, alertsUi.dismissed, System.currentTimeMillis()),
                            alertActions = AlertBannerActions(
                                onAction = ::openAlertTarget,
                                onDismiss = app.alerts::dismiss,
                                onMore = { openAlertTarget(AlertTarget.AlertsList) },
                            ),
                            lowCount = alertsUi.lowCount ?: 0,
                            onOpenLow = { openAlertTarget(AlertTarget.RunningLow) },
                            gettingStarted = gettingStartedLine(hubUi.hub?.gettingStarted)?.let { hubText(it) },
                            onOpenHub = ::openHubGlance,
                            onRefreshPrinters = printersVm::refresh,
                            onReviewCertificate = app.router::pairAgain,
                            onPairAgain = app.router::pairAgain,
                            onInstallUpdate = { updater.install() },
                            onConfirmInstall = { updater.confirmInstall() },
                            presets = presets,
                            showPresets = api != null,
                            onBuildPresets = {
                                val a = api
                                if (a != null && !buildingPresets) {
                                    buildingPresets = true
                                    presetsNote = null
                                    homeScope.launch {
                                        try {
                                            a.requestBuild()
                                            presetsNote = "A build was asked for. It finishes in a minute or two."
                                            presetsNoteIsError = false
                                        } catch (e: kotlinx.coroutines.CancellationException) {
                                            throw e
                                        } catch (e: Exception) {
                                            presetsNote = (e as? ApiError)?.message ?: "Could not ask the Hub for a build."
                                            presetsNoteIsError = true
                                        } finally {
                                            buildingPresets = false
                                        }
                                    }
                                }
                            },
                            buildingPresets = buildingPresets,
                            presetsNote = presetsNote,
                            presetsNoteIsError = presetsNoteIsError,
                            presetUpdates = presetUpdates,
                            onPresetsChanged = { presetsReload++ },
                            onOpenPresets = { nav.navigate(PresetsRoute) },
                            localNetworkPanel = { LocalNetworkNotice(localNetwork) },
                            extra = { DebugHomeExtra() },
                        )
                    }

                    composable<AddPhotosRoute> { e -> addStep(e.toRoute<AddPhotosRoute>().draftId, AddStep.Photos) }
                    composable<AddReviewRoute> { e -> addStep(e.toRoute<AddReviewRoute>().draftId, AddStep.Check) }
                    composable<AddPreviewRoute> { e -> addStep(e.toRoute<AddPreviewRoute>().draftId, AddStep.Preview) }
                    composable<AddDoneRoute> { e -> addStep(e.toRoute<AddDoneRoute>().draftId, AddStep.Done) }

                    composable<PresetsRoute> {
                        if (api == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        val presetsVm: PresetsViewModel = viewModel(factory = viewModelFactory {
                            initializer { PresetsViewModel(PresetsBackend.of(::currentApi)) }
                        })
                        PresetsScreen(
                            vm = presetsVm,
                            onPairAgain = app.router::pairAgain,
                            onAddCatalogLine = { nav.navigate(AddProfileRoute) },
                            pairing = pairings,
                            updates = api?.let { a ->
                                viewModel(key = "preset-updates-${System.identityHashCode(a)}") {
                                    com.thompsonfabco.filamentkit.ui.home.PresetUpdatesViewModel(
                                        com.thompsonfabco.filamentkit.ui.home.PresetUpdatesBackend.of(a),
                                    )
                                }
                            },
                            onSummary = { sectionSummaries = sectionSummaries + (Tab.Home to it) },
                        )
                    }

                    composable<AddProfileRoute> {
                        val profileVm: AddProfileViewModel = viewModel(factory = viewModelFactory {
                            initializer {
                                // opened from a panel of Add spools: brand, line and material come with it
                                val prefill = nav.previousBackStackEntry?.savedStateHandle?.remove<ArrayList<String>>(CATALOG_PREFILL)
                                val initial = prefill?.takeIf { it.size == 3 }?.let {
                                    mapOf(ProfileField.Vendor to it[0], ProfileField.Line to it[1], ProfileField.Material to it[2])
                                }.orEmpty()
                                AddProfileViewModel(ProfileApi.of(::currentApi), initial)
                            }
                        })
                        val savedText = stringResource(R.string.catalog_saved)
                        AddProfileScreen(
                            vm = profileVm,
                            onBack = { nav.popBackStack() },
                            // back to the screen it came from; the toast outlives this screen, so it runs in the shell's scope
                            onSaved = {
                                nav.popBackStack()
                                pairScope.launch { toast.show(savedText) }
                            },
                            onPairAgain = app.router::pairAgain,
                            // no pairing: the form and its typing stay, the Hub notice sits inline
                            paired = api != null,
                        )
                    }
                    sharedRoutes()
                }

                navigation<SpoolsGraph>(startDestination = SpoolsRoute) {
                    composable<SpoolsScanRoute> {
                        if (api == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        var notice by remember { mutableStateOf<String?>(null) }
                        var rescan by remember { mutableIntStateOf(0) }
                        var scanReads by remember { mutableIntStateOf(0) }
                        val scanScope = rememberCoroutineScope()
                        val leave = { nav.currentDestination?.hasRoute(SpoolsScanRoute::class) == true }
                        QrScanner(
                            onResult = { text ->
                                val id = labelSpoolNumber(text)
                                if (id != null && leave()) scanScope.launch {
                                    val read = ++scanReads
                                    notice = null
                                    when (val found = lookupLabelSpool { currentApi().spoolById(id) }) {
                                        LabelLookup.Found -> if (leave()) nav.navigate(SpoolRoute(id)) {
                                            popUpTo<SpoolsScanRoute> { inclusive = true }
                                        }
                                        else -> {
                                            val shown = when (found) {
                                                is LabelLookup.Failed -> found.text.ifBlank { appContext.getString(R.string.common_hub_answer_unknown) }
                                                LabelLookup.CertificateChanged -> appContext.getString(R.string.common_cert_changed_notice)
                                                else -> appContext.getString(R.string.label_scan_not_found)
                                            }
                                            notice = shown
                                            delay(LabelScan.RESCAN_MS)
                                            rescan++
                                            delay(LabelScan.NOTICE_MS - LabelScan.RESCAN_MS)
                                            // a newer notice of a later read is not cleared early
                                            if (notice == shown && scanReads == read) notice = null
                                        }
                                    }
                                }
                            },
                            onClose = { if (leave()) nav.popBackStack() },
                            label = LabelScan(notice, rescan),
                        )
                    }
                    composable<SpoolsRoute> {
                        val a = api
                        if (a == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        val searchVm: SearchViewModel = viewModel(factory = viewModelFactory {
                            initializer {
                                SearchViewModel(
                                    loadLow = { currentApi().lowSpools().spools },
                                    loadSpoolmanUrl = { currentApi().spools("", null).spoolmanUrl },
                                    exportCsv = { file -> currentApi().exportCsv("spoolman-spools", file) },
                                    loadChecked = { currentApi().spools("", SpoolFilter.CHECKED_OUT) },
                                    returnSpool = { id -> currentApi().returnSpool(id) },
                                    undoFlow = UndoFlow(SpoolBackend.of(::currentApi)),
                                ) { q, sealedOnly ->
                                    currentApi().search(q, sealedOnly)
                                }
                            }
                        })
                        // Running low asked for from Home or an alert: the filter goes on, once per ask
                        LaunchedEffect(lowRequest) {
                            if (lowRequest > app.handledLowRequests) {
                                app.handledLowRequests = lowRequest
                                searchVm.setLowOnly(true)
                            }
                        }
                        SearchScreen(
                            vm = searchVm,
                            onOpenSpool = { spool ->
                                SpoolCache.put(spool)
                                nav.navigate(SpoolRoute(spool.id))
                            },
                            onPairAgain = app.router::pairAgain,
                            online = online,
                            onScanLabel = if (labelRoutes) ({ nav.navigate(SpoolsScanRoute) { launchSingleTop = true } }) else null,
                            lowCount = alertsUi.lowCount,
                            hubKey = a,
                            spoolDetail = { spool, embedded, _ ->
                                val spoolVm: SpoolViewModel = viewModel(
                                    key = "spool-${spool.id}",
                                    factory = viewModelFactory {
                                        initializer {
                                            SpoolViewModel(
                                                spool.id, SpoolBackend.of(::currentApi), spool, null, null, createSavedStateHandle(),
                                            )
                                        }
                                    },
                                )
                                SpoolScreen(
                                    vm = spoolVm,
                                    onLoad = { nav.navigate(SpoolLoadRoute(spool.id)) },
                                    onPairAgain = app.router::pairAgain,
                                    online = online,
                                    printersOn = info?.printersOn != false,
                                    embedded = embedded,
                                    label = if (labelRoutes) LabelSource({ size -> currentApi().labelSvg(spool.id, size) }) else null,
                                )
                            },
                        )
                    }
                    sharedRoutes()
                }

                navigation<PrintersGraph>(startDestination = PrintersRoute) {
                    composable<PrintersRoute> {
                        val a = api
                        if (a == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        PrintersListEntry(::currentApi, onOpen = { nav.navigate(PrinterRoute(it)) },
                            onReplaceCode = { id ->
                                // the printer under its settings, so Back returns to the printer
                                nav.navigate(PrinterRoute(id))
                                nav.navigate(PrinterSettingsRoute(id, replaceCode = true))
                            },
                            onPairAgain = app.router::pairAgain,
                            onMapOffer = { id, mapNow -> nav.navigate(mapOfferRoute(id, mapNow)) },
                            printerDetail = { id, embedded, _ ->
                                PrinterEntry(
                                    a, ::currentApi, id,
                                    onPairAgain = app.router::pairAgain,
                                    onOpenSettings = { nav.navigate(PrinterSettingsRoute(id)) },
                                    onMapByLoading = { nav.navigate(PrinterMapRoute(id)) },
                                    onPickSlot = { nav.navigate(PrinterPickRoute(id, it)) },
                                    onOpenSpool = { sp -> sp.id?.let { nav.navigate(SpoolRoute(it)) } },
                                    embedded = embedded,
                                )
                            },
                            onSummary = { sectionSummaries = sectionSummaries + (Tab.Printers to it) })
                    }

                    composable<PrinterRoute> { e ->
                        val a = api
                        if (a == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        val id = e.toRoute<PrinterRoute>().id
                        PrinterEntry(
                            a, ::currentApi, id,
                            onPairAgain = app.router::pairAgain,
                            onOpenSettings = { nav.navigate(PrinterSettingsRoute(id)) },
                            onMapByLoading = { nav.navigate(PrinterMapRoute(id)) },
                            onPickSlot = { nav.navigate(PrinterPickRoute(id, it)) },
                            onOpenSpool = { sp -> sp.id?.let { nav.navigate(SpoolRoute(it)) } },
                            askMap = e.toRoute<PrinterRoute>().askMap,
                        )
                    }

                    composable<PrinterSettingsRoute> { e ->
                        if (api == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        PrinterSettingsEntry(
                            ::currentApi, e.toRoute<PrinterSettingsRoute>().id, e.toRoute<PrinterSettingsRoute>().replaceCode,
                            onPairAgain = app.router::pairAgain,
                            onForgotten = { name ->
                                nav.popBackStack<PrintersRoute>(inclusive = false)
                                // the toast outlives this screen, so it runs in the shell's scope
                                val said = context.getString(R.string.printer_forget_done, name)
                                pairScope.launch { toast.show(said) }
                            },
                        )
                    }

                    composable<PrinterPickRoute> { e ->
                        if (api == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        val route = e.toRoute<PrinterPickRoute>()
                        PickSpoolEntry(
                            ::currentApi, route.id, route.slot,
                            onLoaded = { name, confirmed, undo ->
                                nav.popBackStack()
                                val said = if (confirmed) context.getString(R.string.spool_result_loaded, name, route.slot)
                                else context.getString(R.string.spool_load_unconfirmed)
                                val kind = if (confirmed) null else NoticeKind.Warn
                                // a load the Hub can undo: Undo in the toast, held 10 s or the phone's recommended time
                                pairScope.launch {
                                    if (undo == null) {
                                        toast.show(said, kind = kind)
                                    } else {
                                        toast.showUndoable(said, context.getString(R.string.common_undo), undo.event, context, undo.run, kind)
                                    }
                                }
                            },
                            onPairAgain = app.router::pairAgain,
                        )
                    }

                    composable<PrinterMapRoute> { e ->
                        if (api == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        ManualMapEntry(::currentApi, e.toRoute<PrinterMapRoute>().id, onBack = { nav.popBackStack() }, onPairAgain = app.router::pairAgain)
                    }
                    sharedRoutes()
                }

                navigation<RecentGraph>(startDestination = RecentRoute) {
                    composable<RecentRoute> { e ->
                        val a = api
                        if (a == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        HistoryListEntry(
                            ::currentApi, a,
                            onOpen = { nav.navigate(RecordRoute(it)) },
                            onOpenCorrections = { nav.navigate(RecentCorrectionsRoute) { launchSingleTop = true } },
                            onPairAgain = app.router::pairAgain,
                            recordDetail = { hid, embedded, onClose ->
                                HistoryRecordEntry(
                                    ::currentApi, a, online, hid, listOwner = e,
                                    onBack = onClose,
                                    onOpenRecord = { nextHid -> nav.navigate(RecordRoute(nextHid)) },
                                    onEdit = { item -> nav.navigate(RecordEditRoute(hid, item)) },
                                    onOpenPhoto = { n -> nav.navigate(RecordPhotoRoute(hid, n)) },
                                    onOpenSpool = { json ->
                                        val spool = json.toSpoolSummary()
                                        SpoolCache.put(spool)
                                        nav.navigate(SpoolRoute(spool.id))
                                    },
                                    onOpenCorrections = { nav.navigate(RecentCorrectionsRoute) { launchSingleTop = true } },
                                    onPairAgain = app.router::pairAgain,
                                    embedded = embedded,
                                )
                            },
                            onSummary = { sectionSummaries = sectionSummaries + (Tab.Recent to it) },
                        )
                    }

                    composable<RecentCorrectionsRoute> {
                        val a = api
                        if (a == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        CorrectionsEntry(
                            ::currentApi, a,
                            onOpenRecord = { hid -> nav.navigate(RecordRoute(hid)) },
                            // the viewer opens over the record, which keeps the photos' owner on the back stack
                            onOpenPhoto = { hid, n ->
                                nav.navigate(RecordRoute(hid))
                                nav.navigate(RecordPhotoRoute(hid, n))
                            },
                            onPairAgain = app.router::pairAgain,
                        )
                    }

                    composable<RecordRoute> { e ->
                        val a = api
                        if (a == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        val list = remember(e) { nav.getBackStackEntry<RecentRoute>() }
                        HistoryRecordEntry(
                            ::currentApi, a, online, e.toRoute<RecordRoute>().hid, listOwner = list,
                            onBack = { if (nav.currentBackStackEntry?.id == e.id) nav.popBackStack() },
                            // Newer and Older record step through the list without going back
                            onOpenRecord = { hid -> nav.navigate(RecordRoute(hid)) { popUpTo<RecordRoute> { inclusive = true } } },
                            onEdit = { item -> nav.navigate(RecordEditRoute(e.toRoute<RecordRoute>().hid, item)) },
                            onOpenPhoto = { n -> nav.navigate(RecordPhotoRoute(e.toRoute<RecordRoute>().hid, n)) },
                            onOpenSpool = { json ->
                                val spool = json.toSpoolSummary()
                                SpoolCache.put(spool)
                                nav.navigate(SpoolRoute(spool.id))
                            },
                            onOpenCorrections = { nav.navigate(RecentCorrectionsRoute) { launchSingleTop = true } },
                            onPairAgain = app.router::pairAgain,
                        )
                    }

                    composable<RecordEditRoute> { e ->
                        val a = api
                        if (a == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        val route = e.toRoute<RecordEditRoute>()
                        val record = remember(e) { nav.getBackStackEntry<RecordRoute>() }
                        HistoryEditEntry(
                            ::currentApi, a, online, route.hid, route.item, recordOwner = record,
                            // a late answer must not pop whatever is showing by then
                            onClose = { if (nav.currentBackStackEntry?.id == e.id) nav.popBackStack() },
                            onPairAgain = app.router::pairAgain,
                        )
                    }

                    composable<RecordPhotoRoute> { e ->
                        val a = api
                        if (a == null) {
                            HubNoticePage(::pushPairing)
                            return@composable
                        }
                        val route = e.toRoute<RecordPhotoRoute>()
                        val list = remember(e) { nav.getBackStackEntry<RecentRoute>() }
                        val record = remember(e) { nav.getBackStackEntry<RecordRoute>() }
                        HistoryPhotoEntry(
                            ::currentApi, route.hid, route.n, recordOwner = record, listOwner = list,
                            onClose = { if (nav.currentBackStackEntry?.id == e.id) nav.popBackStack() },
                        )
                    }

                    sharedRoutes()
                }

                navigation<SettingsGraph>(startDestination = SettingsRoute) {
                    val settingsFacts = SettingsFacts(
                        appearance = appearance,
                        look = look,
                        hub = config?.let { SettingsHub(it.name, hubAddress(connection, it), it.fingerprint, info?.version) },
                        hubState = shown,
                        update = update,
                        appVersion = BuildConfig.VERSION_NAME,
                        developer = BuildConfig.DEBUG,
                        alerts = AlertsFacts(
                            on = alertsOn,
                            available = alertsUi.available,
                            localNetworkGranted = localNetwork.granted,
                            config = alertsConfigUi.config,
                            offline = alertsConfigUi.offline || !online,
                            revision = alertsConfigUi.revision,
                        ),
                        voice = voiceUi,
                    )
                    val settingsActions = SettingsActions(
                        onAppearance = app::setAppearance,
                        onLook = app::setLook,
                        skipFingerprintCheck = skipFingerprintCheck,
                        onSkipFingerprintCheck = app::setSkipFingerprintCheck,
                        onPairAgain = app.router::pairAgain,
                        onForget = {
                            app.forget {
                                nav.clearSavedStacks()
                                nav.navigate(PairGraph) {
                                    popUpTo(nav.graph.id) { inclusive = true }
                                    launchSingleTop = true
                                }
                            }
                        },
                        setupUrl = { HubPage.url(app.session.baseUrl()) },
                        onOpenHubGlance = ::openHubGlance,
                        update = UpdateActions(
                            install = { updater.install() },
                            cancel = { updater.cancel() },
                            openSettings = { updater.openPermissionSettings() },
                            tapToInstall = { updater.confirmInstall() },
                            tryAgain = { updater.checkNow() },
                        ),
                        onCheckForUpdates = { updater.checkNow() },
                        onSimulateTag = TagEvents::emit,
                        alerts = AlertsActions(
                            onSwitch = app::setAlertsOn,
                            onTest = app::sendTestAlert,
                            onRecent = { openAlertTarget(AlertTarget.AlertsList) },
                            requestLocalNetwork = localNetwork.request,
                            onPatchConfig = alertsConfigModel::patch,
                            said = alertsConfigModel.said,
                        ),
                        voice = VoiceActions(onSave = app.voice::save, onTest = app.voice::test, said = app.voice.said),
                    )
                    composable<SettingsRoute> {
                        SettingsScreen(
                            facts = settingsFacts,
                            onOpen = { group ->
                                nav.navigate(group.route())
                            },
                            detail = { group -> SettingsGroupPage(group, settingsFacts, settingsActions) },
                        )
                    }
                    composable<SettingsAppearanceRoute> { SettingsGroupPage(SettingsGroup.Appearance, settingsFacts, settingsActions) }
                    composable<SettingsHubRoute> { SettingsGroupPage(SettingsGroup.Hub, settingsFacts, settingsActions) }
                    composable<SettingsAlertsRoute> { SettingsGroupPage(SettingsGroup.Alerts, settingsFacts, settingsActions) }
                    composable<SettingsVoiceRoute> { SettingsGroupPage(SettingsGroup.Voice, settingsFacts, settingsActions) }
                    composable<SettingsUpdatesRoute> { SettingsGroupPage(SettingsGroup.Updates, settingsFacts, settingsActions) }
                    composable<LicencesRoute> { SettingsGroupPage(SettingsGroup.Licences, settingsFacts, settingsActions) }
                    composable<SettingsDeveloperRoute> { SettingsGroupPage(SettingsGroup.Developer, settingsFacts, settingsActions) }
                    sharedRoutes()
                }
            }
            // composed after the NavHost, so its Back handler goes first; on the list itself Back is left to the system, as at the first screen of the other looks
            SwSectionDrill(
                drill, drillActive, atTabRoot, tab, tabTapped, modifier = Modifier.padding(padding),
                settingsUpdate = update.available != null,
            )
        }
    }

    val loginApi = api
    if (showEnterpriseLogin && loginApi != null) {
        val loginVm: EnterpriseLoginViewModel = viewModel(
            key = "enterprise-login:$hubKey",
            factory = viewModelFactory {
                initializer {
                    EnterpriseLoginViewModel(
                        api = loginApi,
                        session = app.session,
                        settings = app.settings,
                        handle = createSavedStateHandle(),
                        getString = context::getString,
                    )
                }
            },
        )
        LaunchedEffect(pendingAuthCallbackUri) {
            val uri = pendingAuthCallbackUri ?: return@LaunchedEffect
            authCallbackUri.value = null
            loginVm.handleAuthCallback(uri) {
                showEnterpriseLogin = false
            }
        }
        EnterpriseLoginScreen(
            viewModel = loginVm,
            hubBaseUrl = app.session.baseUrl(),
            sessionExpiredNotice = notice is PairNotice.SessionExpired,
            onSignedIn = { showEnterpriseLogin = false },
        )
    }

    if (sheetOpen && !inPairing && !settingsOverPairing) {
        HubSheet(
            state = shown,
            checking = connection is Connection.Checking,
            facts = HubFacts(config?.name.orEmpty(), hubAddress(connection, config), BuildConfig.VERSION_NAME, info?.version),
            showAppSettings = localNetwork.showSettings,
            actions = HubSheetActions(
                tryAgain = app.session::refresh,
                reviewCertificate = {
                    sheetOpen = false
                    app.router.pairAgain()
                },
                pairAgain = {
                    sheetOpen = false
                    app.router.pairAgain()
                },
                allow = localNetwork.request,
                openAppSettings = localNetwork.openSettings,
                hubSettings = {
                    sheetOpen = false
                    tabTapped(Tab.Settings)
                },
                openHubGlance = {
                    sheetOpen = false
                    openHubGlance()
                },
            ),
            onDismiss = { sheetOpen = false },
        )
    }
}

/**
 * "Pair" or "Pair again" from Settings that was opened over a pairing step: that step is still below it, so only the
 * Settings entries go (no second pairing graph, and not the pairing steps). False when no pairing is below.
 */
internal fun NavController.leaveSettingsForPairing(): Boolean {
    if (currentDestination.inPairing() || runCatching { getBackStackEntry<PairGraph>() }.isFailure) return false
    return popBackStack<SettingsGraph>(inclusive = true)
}

/** The place the top bar names (05-android-app 2.2): the screen, not the product. */
@Composable
private fun placeTitle(destination: NavDestination?, entry: NavBackStackEntry?, storedCertificate: Boolean): String {
    // the thing's name: the spool's, or the tag's
    when {
        destination?.hasRoute(SpoolRoute::class) == true -> {
            val id = entry!!.toRoute<SpoolRoute>().id
            return SpoolCache.title(id) ?: stringResource(R.string.spool_title, id.toString())
        }
        entry != null && tagUidOf(entry) != null -> return stringResource(R.string.common_tag, tagUidOf(entry).orEmpty())
    }
    return stringResource(
    when {
        destination?.hasRoute(RecentCorrectionsRoute::class) == true -> R.string.corrections_title
        destination?.hasRoute(SpoolLoadRoute::class) == true || destination?.hasRoute(SpoolLoadSlotRoute::class) == true ||
            destination?.hasRoute(SpoolLoadPreviewRoute::class) == true -> R.string.spool_load
        destination == null -> R.string.nav_home
        storedCertificate -> R.string.pair_cert_top_title
        destination.inPairing() -> R.string.pair_title
        destination.inAdd() -> R.string.home_add_title
        destination.hasRoute(AddProfileRoute::class) -> AddProfileTitle
        destination.hasRoute(PresetsRoute::class) -> R.string.nav_slicer_presets
        destination.hasRoute(LicencesRoute::class) -> R.string.settings_licences_title
        destination.hasRoute(SettingsAppearanceRoute::class) -> R.string.appearance_title
        destination.hasRoute(SettingsHubRoute::class) -> R.string.hub_sheet_title
        destination.hasRoute(SettingsUpdatesRoute::class) -> R.string.settings_updates_title
        destination.hasRoute(SettingsDeveloperRoute::class) -> R.string.settings_developer_title
        destination.tab() == Tab.Recent -> R.string.nav_recently_added
        else -> (destination.tab() ?: Tab.Home).label
    },
    )
}

/**
 * Android draws apps edge to edge (target SDK 35+). The status and navigation bars stay transparent over the app's own
 * background, with icons that follow the app's appearance (System follows the phone).
 */
internal fun ComponentActivity.appEdgeToEdge(appearance: Appearance = Appearance.System) {
    val transparent = AndroidColor.TRANSPARENT
    val style = when (appearance) {
        Appearance.Light -> SystemBarStyle.light(transparent, transparent)
        Appearance.Dark -> SystemBarStyle.dark(transparent)
        Appearance.System -> SystemBarStyle.auto(transparent, transparent)
    }
    enableEdgeToEdge(statusBarStyle = style, navigationBarStyle = style)
}

/**
 * Tells the system the app's night mode, so the next launch's splash and window background use it (Android 12+; older
 * versions have no such call). The activity handles the resulting `uiMode` change itself and is not recreated.
 */
internal fun ComponentActivity.applyNightMode(appearance: Appearance) {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return
    getSystemService(UiModeManager::class.java).setApplicationNightMode(
        when (appearance) {
            Appearance.Light -> UiModeManager.MODE_NIGHT_NO
            Appearance.Dark -> UiModeManager.MODE_NIGHT_YES
            Appearance.System -> UiModeManager.MODE_NIGHT_AUTO
        },
    )
}

/**
 * The app's root: the theme [look] in the chosen appearance, the background fills the whole window, behind the bars
 * too. With [handleInsets] every screen is kept clear of the status bar, navigation bar, cutouts and keyboard, here
 * once; the app's shell passes false, because its top bar, bar or rail and scaffold each keep clear of them.
 */
@Composable
internal fun AppFrame(
    appearance: Appearance = Appearance.System, handleInsets: Boolean = true, look: Look = Look.Console, content: @Composable () -> Unit,
) {
    SpoolwardenTheme(look, appearance) {
        Surface(Modifier.fillMaxSize(), color = SpoolwardenTheme.colors.bg) {
            Box(Modifier.fillMaxSize().then(if (handleInsets) Modifier.safeDrawingPadding() else Modifier)) { content() }
        }
    }
}

/**
 * The app's root with the theme it resolves: the phone's own choice wins; without one, the Hub's default as last seen;
 * without that, Console (S6.3). Both come as flows, so a choice made in Settings recomposes the theme at once. [content]
 * gets the look in use.
 */
@Composable
internal fun LookedAppFrame(
    appearance: Appearance, start: Startup, lookChoice: Flow<Look?>, hubLook: Flow<Look?>,
    built: List<Look> = BUILT_LOOKS, content: @Composable (Look) -> Unit,
) {
    val chosen by lookChoice.collectAsStateWithLifecycle(initialValue = start.look)
    val hub by hubLook.collectAsStateWithLifecycle(initialValue = start.hubLook)
    val look = resolveLook(chosen, hub, built)
    AppFrame(appearance, handleInsets = false, look = look) { content(look) }
}

/** The Hub's default theme ([wire], from `GET api/info`) is kept for the phones that have not chosen (S6.3). */
@Composable
internal fun RememberHubLook(wire: String?, remember: (Look) -> Unit) {
    val hubDefaultLook = lookFromWire(wire)
    LaunchedEffect(hubDefaultLook) { hubDefaultLook?.let(remember) }
}

/** Shown instead of a screen that needs the Hub when no Hub is paired: the Hub notice of 05-android-app 3.4. */
@Composable
private fun HubNoticePage(onPair: () -> Unit) {
    Column(Modifier.fillMaxSize().padding(SpoolwardenTheme.space.s4)) {
        HubNotice(HubNoticeKind.NoLongerPaired, onPair)
    }
}

/** The destination of a Settings group's own page. */
private fun SettingsGroup.route(): Any = when (this) {
    SettingsGroup.Appearance -> SettingsAppearanceRoute
    SettingsGroup.Hub -> SettingsHubRoute
    SettingsGroup.Alerts -> SettingsAlertsRoute
    SettingsGroup.Voice -> SettingsVoiceRoute
    SettingsGroup.Updates -> SettingsUpdatesRoute
    SettingsGroup.Licences -> LicencesRoute
    SettingsGroup.Developer -> SettingsDeveloperRoute
}

/** How often the banners are read again while the app is showing, and every how many reads the running-low count is. */
private const val ALERTS_POLL_MS = 10_000L
private const val LOW_EVERY = 3

/** The saved-state key under which an add's panel hands brand, line and material to the Filament Catalog form. */
private const val CATALOG_PREFILL = "catalog_prefill"
