package com.thompsonfabco.spoolwarden.ui.app

import android.content.Context
import android.net.Uri
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.produceState
import androidx.compose.runtime.setValue
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.createSavedStateHandle
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.navigation.NavDestination
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.NavHostController
import com.thompsonfabco.spoolwarden.BuildConfig
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.alerts.AlertsLauncher
import com.thompsonfabco.spoolwarden.alerts.AlertsUi
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.enterpriseLoginVmKey
import com.thompsonfabco.spoolwarden.nav.HomeGraph
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.nav.PairGraph
import com.thompsonfabco.spoolwarden.nav.SpoolLoadPreviewRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.nav.TagLinkPreviewRoute
import com.thompsonfabco.spoolwarden.nav.TagTapped
import com.thompsonfabco.spoolwarden.nav.clearSavedStacks
import com.thompsonfabco.spoolwarden.nav.hubAddress
import com.thompsonfabco.spoolwarden.nav.hubIdentity
import com.thompsonfabco.spoolwarden.nav.hubState
import com.thompsonfabco.spoolwarden.nav.inPairing
import com.thompsonfabco.spoolwarden.nav.isTabRoot
import com.thompsonfabco.spoolwarden.nav.keepLastKnown
import com.thompsonfabco.spoolwarden.nav.popToRootThrough
import com.thompsonfabco.spoolwarden.nav.routeTagTap
import com.thompsonfabco.spoolwarden.nav.selectTab
import com.thompsonfabco.spoolwarden.nav.tab
import com.thompsonfabco.spoolwarden.nav.takesTagTaps
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ServerInfo
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.session.CONNECTION_POLL_MS
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.session.PairNotice
import com.thompsonfabco.spoolwarden.tags.TagEvents
import com.thompsonfabco.spoolwarden.ui.LocalNetworkAccess
import com.thompsonfabco.spoolwarden.ui.auth.EnterpriseLoginScreen
import com.thompsonfabco.spoolwarden.ui.auth.EnterpriseLoginViewModel
import com.thompsonfabco.spoolwarden.ui.components.HubFacts
import com.thompsonfabco.spoolwarden.ui.components.HubSheet
import com.thompsonfabco.spoolwarden.ui.components.HubSheetActions
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.pair.PairRouteSync
import com.thompsonfabco.spoolwarden.ui.pair.pairViewModel
import com.thompsonfabco.spoolwarden.ui.settings.AlertsConfigModel
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch

/** The public answer of the Hub behind [api]; null until it came, and never the answer of the Hub selected before. */
@Composable
internal fun rememberServerInfo(api: Api?, online: Boolean): ServerInfo? = key(api) {
    val info by produceState<ServerInfo?>(null, api, online) {
        val a = api
        value = if (a == null || !online) null else try {
            a.info()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            null
        }
    }
    info
}

@Composable
internal fun rememberLabelRoutes(api: Api?, online: Boolean): Boolean {
    val labelRoutes by produceState(false, api, online) {
        val a = api
        value = if (a == null || !online) value else try {
            a.labelRoutes()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            false
        }
    }
    return labelRoutes
}

@Composable
internal fun AppPollingEffects(
    app: AppViewModel,
    api: Api?,
    online: Boolean,
    inPairing: Boolean,
    onAlertsList: Boolean,
    config: ServerConfig?,
    alertsConfigModel: AlertsConfigModel,
    lifecycle: Lifecycle,
    appContext: Context,
) {
    val updater = app.updater
    LaunchedEffect(api, online) {
        if (online) updater.onOnline()
        if (api != null) updater.check()
    }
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
    LaunchedEffect(lifecycle, config) {
        lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) { AlertsLauncher.startIfNeeded(appContext) }
    }
    LaunchedEffect(api, online) {
        if (!inPairing && api != null && online) app.voice.refresh()
    }
    LaunchedEffect(api, online, inPairing) {
        if (api == null) alertsConfigModel.clear()
        else if (!inPairing && online) alertsConfigModel.refresh()
    }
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
}

/**
 * Reads the paired answer of the Hub ([reread]) whenever the phone reaches it, also again after a break, whatever screen is
 * open: the demo notice follows that answer, and only Home and the Hub screen read it themselves.
 */
@Composable
internal fun PairedAnswerEffect(api: Api?, online: Boolean, inPairing: Boolean, reread: () -> Unit) {
    LaunchedEffect(api, online, inPairing) {
        if (!inPairing && api != null && online) reread()
    }
}

@Composable
internal fun AppPairingSyncEffects(
    app: AppViewModel,
    nav: NavHostController,
    inPairing: Boolean,
    localNetworkGranted: Boolean,
    notice: PairNotice?,
    pushPairing: () -> Unit,
    finishPairing: (Boolean) -> Unit,
) {
    val pairAgainRequests by app.router.pairAgainRequests.collectAsStateWithLifecycle()
    LaunchedEffect(pairAgainRequests) {
        if (pairAgainRequests > app.handledPairRequests) {
            app.handledPairRequests = pairAgainRequests
            if (!nav.currentDestination.inPairing()) pushPairing()
        }
    }
    // a Forget that ended: whichever screen is showing now opens pairing, with nothing of the old Hub behind it
    val forgets by app.forgets.collectAsStateWithLifecycle()
    LaunchedEffect(forgets) {
        if (forgets > app.handledForgets) {
            app.handledForgets = forgets
            nav.clearSavedStacks()
            nav.navigate(PairGraph) {
                popUpTo(nav.graph.id) { inclusive = true }
                launchSingleTop = true
            }
        }
    }
    if (inPairing) {
        runCatching { nav.getBackStackEntry<PairGraph>() }.getOrNull()?.let {
            PairRouteSync(nav, pairViewModel(it, app.settings), localNetworkGranted, notice, onPaired = { finishPairing(false) })
        }
    }
}

internal fun finishPairingNavigation(
    app: AppViewModel,
    nav: NavHostController,
    toast: SwToastState,
    context: Context,
    scope: CoroutineScope,
    hubBefore: String?,
    sameHub: Boolean,
) {
    app.router.clear()
    app.clearForgetFailed()
    scope.launch {
        val saved = try { app.settings.server.first() } catch (_: java.io.IOException) { null }
        val hubNow = if (saved != null) hubIdentity(saved) else hubBefore
        val said = if (sameHub) context.getString(R.string.pair_cert_stored_trusted) else context.getString(R.string.pair_done, saved?.name.orEmpty())
        if (nav.previousBackStackEntry == null || (!sameHub && hubNow != hubBefore)) {
            nav.clearSavedStacks()
            nav.navigate(HomeGraph) { popUpTo(nav.graph.id) { inclusive = true }; launchSingleTop = true }
        } else {
            nav.popBackStack<PairGraph>(inclusive = true)
        }
        launch { toast.show(said) }
    }
}

@Composable
internal fun AppTagTapEffects(
    app: AppViewModel,
    nav: NavHostController,
    destination: NavDestination?,
    inPairing: Boolean,
    settingsOverPairing: Boolean,
    lifecycle: Lifecycle,
    scope: CoroutineScope,
    toast: SwToastState,
    queuedTag: String?,
    onQueuedTag: (String?) -> Unit,
    openQueued: () -> Unit,
) {
    val tapsOn = destination != null && !inPairing && !settingsOverPairing && !destination.takesTagTaps()
    val loadWriting by app.loadGate.writing.collectAsStateWithLifecycle()
    val tagWaits = stringResource(R.string.tag_read_wait)
    val tagWaitsLink = stringResource(R.string.tag_read_wait_link)
    val onWriteStep = destination?.hasRoute(SpoolLoadPreviewRoute::class) == true || destination?.hasRoute(TagLinkPreviewRoute::class) == true
    LaunchedEffect(tapsOn, lifecycle) {
        if (!tapsOn) return@LaunchedEffect
        lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) {
            TagEvents.taps.collect { uid ->
                val routed = nav.routeTagTap(uid, app.loadGate.writing.value, queuedTag)
                onQueuedTag(routed.queued)
                if (routed.what == TagTapped.Waits) {
                    scope.launch { toast.show(if (app.loadGate.forLink) tagWaitsLink else tagWaits) }
                }
            }
        }
    }
    LaunchedEffect(loadWriting, tapsOn, onWriteStep) {
        if (!loadWriting && tapsOn && !onWriteStep) openQueued()
    }
}

@Composable
internal fun rememberShownHubState(
    connection: Connection,
    notice: PairNotice?,
    config: ServerConfig?,
): HubState {
    val live = hubState(connection, notice, config)
    var shown by androidx.compose.runtime.remember(config?.name, config?.token, config?.fingerprint) {
        androidx.compose.runtime.mutableStateOf(live)
    }
    LaunchedEffect(live) { shown = keepLastKnown(shown, live) }
    return shown
}

@Composable
internal fun rememberTabTappedHandler(
    nav: NavHostController,
    drillActive: Boolean,
    drill: com.thompsonfabco.spoolwarden.ui.components.SectionDrill,
    onBack: () -> Unit,
): (Tab) -> Unit = { tapped ->
    if (drillActive) drill.enter()
    val here = nav.currentDestination
    when (com.thompsonfabco.spoolwarden.nav.tabTap(here.tab(), tapped, here.isTabRoot())) {
        com.thompsonfabco.spoolwarden.nav.TabTap.Switch -> nav.selectTab(tapped)
        com.thompsonfabco.spoolwarden.nav.TabTap.PopToRoot -> nav.popToRootThrough(onBack)
        com.thompsonfabco.spoolwarden.nav.TabTap.Stay -> Unit
    }
}

@Composable
internal fun AppAlertTapEffect(
    app: AppViewModel,
    inPairing: Boolean,
    hasDestination: Boolean,
    routeAlertTarget: (com.thompsonfabco.spoolwarden.alerts.AlertTarget) -> Unit,
) {
    val alertTap by app.alertTap.collectAsStateWithLifecycle()
    LaunchedEffect(alertTap, inPairing, hasDestination) {
        val target = alertTap ?: return@LaunchedEffect
        if (!inPairing && hasDestination) {
            app.consumeAlertTap()
            routeAlertTarget(target)
        }
    }
}

@Composable
internal fun AppEnterpriseLoginHost(
    app: AppViewModel,
    nav: NavHostController,
    api: Api?,
    hubKey: String,
    context: Context,
    notice: PairNotice?,
    authCallbackUri: MutableStateFlow<Uri?>,
) {
    var showEnterpriseLogin by androidx.compose.runtime.saveable.rememberSaveable { androidx.compose.runtime.mutableStateOf(false) }
    var handledLoginRequests by androidx.compose.runtime.saveable.rememberSaveable { androidx.compose.runtime.mutableIntStateOf(0) }
    val loginRequests by app.router.loginRequests.collectAsStateWithLifecycle()
    LaunchedEffect(loginRequests) {
        val (handled, ask) = loginRequestStep(loginRequests, handledLoginRequests)
        handledLoginRequests = handled
        if (ask && !nav.currentDestination.inPairing()) showEnterpriseLogin = true
    }
    val pendingAuthCallbackUri by authCallbackUri.collectAsStateWithLifecycle()
    LaunchedEffect(pendingAuthCallbackUri) {
        if (pendingAuthCallbackUri != null && api != null) showEnterpriseLogin = true
    }
    if (showEnterpriseLogin && api != null) {
        EnterpriseLoginOverlay(app, api, hubKey, context, notice, authCallbackUri, pendingAuthCallbackUri) {
            showEnterpriseLogin = false
        }
    }
}

@Composable
private fun EnterpriseLoginOverlay(
    app: AppViewModel,
    loginApi: Api,
    hubKey: String,
    context: Context,
    notice: PairNotice?,
    authCallbackUri: MutableStateFlow<Uri?>,
    pendingAuthCallbackUri: Uri?,
    onDismiss: () -> Unit,
) {
    val loginVm: EnterpriseLoginViewModel = viewModel(
        key = enterpriseLoginVmKey(hubKey),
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
        loginVm.handleAuthCallback(uri) { onDismiss() }
    }
    EnterpriseLoginScreen(
        viewModel = loginVm,
        hubBaseUrl = app.session.baseUrl(),
        sessionExpiredNotice = notice is PairNotice.SessionExpired,
        onSignedIn = onDismiss,
    )
}

@Composable
internal fun HubConnectionSheet(
    app: AppViewModel,
    shown: HubState,
    connection: Connection,
    config: ServerConfig?,
    info: ServerInfo?,
    localNetwork: LocalNetworkAccess,
    onDismiss: () -> Unit,
    onTabTapped: (Tab) -> Unit,
    onOpenHubGlance: () -> Unit,
) {
    HubSheet(
        state = shown,
        checking = connection is Connection.Checking,
        facts = HubFacts(config?.name.orEmpty(), hubAddress(connection, config), BuildConfig.VERSION_NAME, info?.version),
        showAppSettings = localNetwork.showSettings,
        actions = HubSheetActions(
            tryAgain = app.session::refresh,
            reviewCertificate = {
                onDismiss()
                app.router.pairAgain()
            },
            pairAgain = {
                onDismiss()
                app.router.pairAgain()
            },
            allow = localNetwork.request,
            openAppSettings = localNetwork.openSettings,
            hubSettings = {
                onDismiss()
                onTabTapped(Tab.Settings)
            },
            openHubGlance = {
                onDismiss()
                onOpenHubGlance()
            },
        ),
        onDismiss = onDismiss,
    )
}

private const val ALERTS_POLL_MS = 10_000L
private const val LOW_EVERY = 3

/**
 * What a change of the router's login-request counter means: the new "handled" number and whether to ask for the sign-in.
 * The counter lives in memory and starts again at 0 after the process died, while [handled] is saved with the screen: a
 * counter below [handled] is such a restart, and [handled] follows it down, or the next request would never be seen.
 */
internal fun loginRequestStep(requests: Int, handled: Int): Pair<Int, Boolean> = when {
    requests < handled -> requests to false
    requests > handled -> requests to true
    else -> handled to false
}
