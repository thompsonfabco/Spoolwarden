package com.thompsonfabco.spoolwarden.ui.app

import android.content.Context
import android.net.Uri
import androidx.activity.compose.LocalOnBackPressedDispatcherOwner
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.isImeVisible
import androidx.compose.material3.SnackbarResult
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.NavGraphBuilder
import androidx.navigation.NavHostController
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.compose.rememberNavController
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.alerts.AlertTarget
import com.thompsonfabco.spoolwarden.alerts.AlertsRoute
import com.thompsonfabco.spoolwarden.alerts.SettingsAlertsRoute
import com.thompsonfabco.spoolwarden.datastoreVmKey
import com.thompsonfabco.spoolwarden.healthVmKey
import com.thompsonfabco.spoolwarden.hubVmKey
import com.thompsonfabco.spoolwarden.nav.HomeGraph
import com.thompsonfabco.spoolwarden.nav.LicencesRoute
import com.thompsonfabco.spoolwarden.nav.PairGraph
import com.thompsonfabco.spoolwarden.nav.SettingsAppearanceRoute
import com.thompsonfabco.spoolwarden.nav.SettingsDeveloperRoute
import com.thompsonfabco.spoolwarden.nav.SettingsGraph
import com.thompsonfabco.spoolwarden.nav.SettingsHubRoute
import com.thompsonfabco.spoolwarden.nav.SettingsSecurityRoute
import com.thompsonfabco.spoolwarden.nav.SettingsUpdatesRoute
import com.thompsonfabco.spoolwarden.nav.SpoolsScanRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.nav.addDraftId
import com.thompsonfabco.spoolwarden.nav.addRoute
import com.thompsonfabco.spoolwarden.nav.hubIdentity
import com.thompsonfabco.spoolwarden.nav.inPairing
import com.thompsonfabco.spoolwarden.nav.openAdd
import com.thompsonfabco.spoolwarden.nav.openTag
import com.thompsonfabco.spoolwarden.nav.settingsOverPairing
import com.thompsonfabco.spoolwarden.nav.tab
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.ui.add.AddStep
import com.thompsonfabco.spoolwarden.ui.add.text
import com.thompsonfabco.spoolwarden.ui.app.nav.NavGraphEnv
import com.thompsonfabco.spoolwarden.ui.app.nav.authNavGraph
import com.thompsonfabco.spoolwarden.ui.app.nav.historyNavGraph
import com.thompsonfabco.spoolwarden.ui.app.nav.homeNavGraph
import com.thompsonfabco.spoolwarden.ui.app.nav.printersNavGraph
import com.thompsonfabco.spoolwarden.ui.app.nav.settingsNavGraph
import com.thompsonfabco.spoolwarden.ui.app.nav.sharedRoutes
import com.thompsonfabco.spoolwarden.ui.app.nav.spoolsNavGraph
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.components.TopBarActions
import com.thompsonfabco.spoolwarden.ui.components.rememberSectionDrill
import com.thompsonfabco.spoolwarden.ui.home.showLabelPhotos
import com.thompsonfabco.spoolwarden.ui.hub.DatastoreViewModel
import com.thompsonfabco.spoolwarden.ui.hub.HealthViewModel
import com.thompsonfabco.spoolwarden.ui.hub.HubGlanceRoute
import com.thompsonfabco.spoolwarden.ui.hub.HubViewModel
import com.thompsonfabco.spoolwarden.ui.hub.HubReach
import com.thompsonfabco.spoolwarden.ui.components.LocalHubBusy
import com.thompsonfabco.spoolwarden.ui.components.LocalHubRefusing
import com.thompsonfabco.spoolwarden.ui.rememberLocalNetworkAccess
import com.thompsonfabco.spoolwarden.ui.settings.AlertsConfigModel
import com.thompsonfabco.spoolwarden.ui.settings.SettingsGroup
import com.thompsonfabco.spoolwarden.ui.settings.SettingsVoiceRoute
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.LocalNavStyle
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.NavStyle
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import com.thompsonfabco.spoolwarden.ui.theme.WindowClass
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch

/**
 * Top-level navigation shell for Spoolwarden.
 *
 * How to add a new screen/route:
 * 1. Declare a `@Serializable` route object/class in `nav/`.
 * 2. Register `composable<YourRoute> { ... }` inside the matching feature graph function in `ui/app/nav/`
 *    ([homeNavGraph], [spoolsNavGraph], [printersNavGraph], [historyNavGraph], [settingsNavGraph], [authNavGraph]),
 *    or inside [sharedRoutes] if it must open on whichever tab is currently selected.
 * 3. Add a top-bar title branch in `AppShell.kt` (`placeTitle`) or the feature's `*PlaceTitle` helper.
 */

@OptIn(ExperimentalLayoutApi::class)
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
    val localNetwork = rememberLocalNetworkAccess(autoRequest = true, onGranted = app.session::refresh)
    val nav = rememberNavController()
    val entry by nav.currentBackStackEntryAsState()
    val destination = entry?.destination
    val inPairing = destination.inPairing()
    val tab = destination.tab()
    val settingsOverPairing = settingsOverPairing(inPairing, tab, runCatching { nav.getBackStackEntry<PairGraph>() }.isSuccess)

    val api by app.session.api.collectAsStateWithLifecycle()
    val config by app.session.config.collectAsStateWithLifecycle()
    val pairings by app.session.pairings.collectAsStateWithLifecycle()
    val skipFingerprintCheck by app.settings.skipFingerprintCheck.collectAsStateWithLifecycle(initialValue = false)
    val connection by app.session.connection.collectAsStateWithLifecycle()
    val notice by app.router.notice.collectAsStateWithLifecycle()
    val alertsUi by app.alerts.state.collectAsStateWithLifecycle()
    val alertsOn by app.alertsStore.on.collectAsStateWithLifecycle(initialValue = false)
    val alertsRulesScope = rememberCoroutineScope()
    val alertsConfigModel = remember(alertsRulesScope) { AlertsConfigModel(alertsRulesScope, { app.session.api.value }, app.router::report) }
    val alertsConfigUi by alertsConfigModel.state.collectAsStateWithLifecycle()
    val voiceUi by app.voice.state.collectAsStateWithLifecycle()
    var lowRequest by rememberSaveable { mutableIntStateOf(0) }

    val online = connection is Connection.Online
    val unreachedAt by app.session.unreachedAt.collectAsStateWithLifecycle()
    val reach = hubReach(connection)
    val info = rememberServerInfo(api, online)
    RememberHubLook(info?.look, app::rememberHubLook)
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    val appContext = LocalContext.current.applicationContext
    AppPollingEffects(app, api, online, inPairing, destination?.hasRoute(AlertsRoute::class) == true, config, alertsConfigModel, lifecycle, appContext)

    var hubBefore by rememberSaveable { mutableStateOf<String?>(null) }
    fun currentApi(): Api = app.session.api.value ?: throw ApiError.noHubPaired()
    val hubKey = "${config?.fingerprint.orEmpty()}:${System.identityHashCode(api)}"
    val hubVm: HubViewModel = viewModel(key = hubVmKey(hubKey), factory = viewModelFactory { initializer { HubViewModel(load = { currentApi().hub() }) } })
    val healthVm: HealthViewModel = viewModel(key = healthVmKey(hubKey), factory = viewModelFactory { initializer { HealthViewModel { days -> currentApi().health(days) } } })
    val datastoreVm: DatastoreViewModel = viewModel(key = datastoreVmKey(hubKey), factory = viewModelFactory { initializer { DatastoreViewModel({ currentApi().datastoreStatus() }) } })
    PairedAnswerEffect(api, online, inPairing, hubVm::reread)
    val hubUi by hubVm.state.collectAsStateWithLifecycle()
    val healthUi by healthVm.state.collectAsStateWithLifecycle()
    val datastoreUi by datastoreVm.state.collectAsStateWithLifecycle()
    val pairScope = rememberCoroutineScope()
    val context = LocalContext.current
    fun pushPairing() { if (!nav.leaveSettingsForPairing()) { hubBefore = hubIdentity(config); nav.navigate(PairGraph) { launchSingleTop = true } } }
    fun finishPairing(sameHub: Boolean) = finishPairingNavigation(app, nav, toast, context, pairScope, hubBefore, sameHub)
    AppPairingSyncEffects(app, nav, inPairing, localNetwork.granted, notice, ::pushPairing, ::finishPairing)

    var queuedTag by rememberSaveable { mutableStateOf<String?>(null) }
    fun openQueued() { queuedTag?.let { uid -> queuedTag = null; nav.openTag(uid) } }
    AppTagTapEffects(app, nav, destination, inPairing, settingsOverPairing, lifecycle, pairScope, toast, queuedTag, { queuedTag = it }, ::openQueued)

    val shown = rememberShownHubState(connection, notice, config)
    var sheetOpen by rememberSaveable { mutableStateOf(false) }
    val update by app.updater.state.collectAsStateWithLifecycle()
    val backDispatcher = LocalOnBackPressedDispatcherOwner.current?.onBackPressedDispatcher
    val listNav = LocalNavStyle.current == NavStyle.List
    val drill = rememberSectionDrill()
    val navVisible = !inPairing && !settingsOverPairing && destination != null &&
        !(SpoolwardenTheme.window == WindowClass.Phone && WindowInsets.isImeVisible) && destination.hasRoute(SpoolsScanRoute::class) != true
    val drillActive = listNav && SpoolwardenTheme.window == WindowClass.Phone && navVisible
    val tabTapped = rememberTabTappedHandler(nav, drillActive, drill) { backDispatcher?.onBackPressed() }
    val routeAlertTarget: (AlertTarget) -> Unit = { openAlertTarget(it, nav, tabTapped) { lowRequest++ } }
    AppAlertTapEffect(app, inPairing, destination != null, routeAlertTarget)

    var sectionSummaries by remember(api) { mutableStateOf<Map<Tab, String>>(emptyMap()) }
    val env = NavGraphEnv(
        nav, app, api, online, reach, unreachedAt, config, pairings, info, rememberLabelRoutes(api, online), showLabelPhotos(info),
        appearance, look, shown, update, alertsUi, alertsOn, alertsConfigUi, alertsConfigModel, voiceUi,
        skipFingerprintCheck, localNetwork, toast, pairScope, context, appContext, lifecycle,
        hubVm, hubUi, healthVm, healthUi, datastoreVm, datastoreUi, lowRequest, notice,
        ::currentApi, ::pushPairing, ::finishPairing, { nav.navigate(HubGlanceRoute) { launchSingleTop = true } },
        { nav.navigate(SettingsGraph) { launchSingleTop = true } }, tabTapped, routeAlertTarget, ::openQueued,
    ) { summaryTab, text -> sectionSummaries = sectionSummaries + (summaryTab to text) }

    // every "offline" text below says instead that the Hub refuses, while that is so
    CompositionLocalProvider(
        LocalHubRefusing provides (connection is Connection.Refusing),
        LocalHubBusy provides ((connection as? Connection.Refusing)?.busy == true),
    ) {
        AppScaffoldShell(
            env, paired, entry, destination, tab ?: Tab.Home, inPairing, settingsOverPairing, navVisible,
            drill, drillActive, listNav, sectionSummaries, topBarActions, { backDispatcher?.onBackPressed() }, { sheetOpen = true },
        ) { modifier -> AppNavHost(env = env, paired = paired, modifier = modifier) }

        AppEnterpriseLoginHost(app, nav, api, hubKey, context, notice, authCallbackUri)
        if (sheetOpen && !inPairing && !settingsOverPairing) {
            HubConnectionSheet(app, shown, connection, config, info, localNetwork, { sheetOpen = false }, tabTapped, env.openHubGlance)
        }
    }
}

/** How the database panel is to take [connection]. */
internal fun hubReach(connection: Connection): HubReach = when (connection) {
    is Connection.Online -> HubReach.Serving
    is Connection.Refusing -> if (connection.busy) HubReach.Busy else HubReach.Refusing
    is Connection.CertChanged -> HubReach.WrongCertificate
    Connection.NeedsLocalNetwork -> HubReach.NoPermission
    Connection.Offline, Connection.Checking, Connection.Unpaired -> HubReach.Unreached
}

@Composable
internal fun AddFlowToastEffects(
    app: AppViewModel,
    nav: NavHostController,
    toast: SwToastState,
    context: Context,
) {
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
                        val st = app.addFlows.get(id).state.value
                        val why = st.error?.message?.resolve(context) ?: st.addedBefore?.text(context) ?: st.parentError
                            ?: context.getString(R.string.common_hub_answer_unknown)
                        val result = toast.show(why, readDoneAction)
                        if (result == SnackbarResult.ActionPerformed) nav.openAdd(first = { addRoute(AddStep.Preview, id) })
                        else if (nav.currentBackStackEntry?.addDraftId() != id) app.addFlows.dropAfterFailure(id)
                    }
                }
            }
        }
    }
}

@Composable
private fun AppNavHost(
    env: NavGraphEnv,
    paired: Boolean,
    modifier: Modifier = Modifier,
) {
    val shared: NavGraphBuilder.() -> Unit = { sharedRoutes(env) }
    NavHost(env.nav, startDestination = if (paired) HomeGraph else PairGraph, modifier = modifier) {
        authNavGraph(env)
        homeNavGraph(env, shared)
        spoolsNavGraph(env, shared)
        printersNavGraph(env, shared)
        historyNavGraph(env, shared)
        settingsNavGraph(env, shared)
    }
}

/** The destination of a Settings group's own page. */
internal fun SettingsGroup.route(): Any = when (this) {
    SettingsGroup.Appearance -> SettingsAppearanceRoute
    SettingsGroup.Hub -> SettingsHubRoute
    SettingsGroup.Security -> SettingsSecurityRoute
    SettingsGroup.Alerts -> SettingsAlertsRoute
    SettingsGroup.Voice -> SettingsVoiceRoute
    SettingsGroup.Updates -> SettingsUpdatesRoute
    SettingsGroup.Licences -> LicencesRoute
    SettingsGroup.Developer -> SettingsDeveloperRoute
}
