package com.thompsonfabco.filamentkit.ui.app.nav

import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.compose.navigation
import androidx.navigation.toRoute
import com.thompsonfabco.filamentkit.CATALOG_PREFILL
import com.thompsonfabco.filamentkit.PRESETS_BUILD_FAILED_NOTE
import com.thompsonfabco.filamentkit.PRESETS_BUILD_REQUESTED_NOTE
import com.thompsonfabco.filamentkit.R
import com.thompsonfabco.filamentkit.alerts.AlertTarget
import com.thompsonfabco.filamentkit.alerts.bannerState
import com.thompsonfabco.filamentkit.nav.AddDoneRoute
import com.thompsonfabco.filamentkit.nav.AddPhotosRoute
import com.thompsonfabco.filamentkit.nav.AddPreviewRoute
import com.thompsonfabco.filamentkit.nav.AddProfileRoute
import com.thompsonfabco.filamentkit.nav.AddReviewRoute
import com.thompsonfabco.filamentkit.nav.HomeGraph
import com.thompsonfabco.filamentkit.nav.HomeRoute
import com.thompsonfabco.filamentkit.nav.PresetsRoute
import com.thompsonfabco.filamentkit.nav.PrinterRoute
import com.thompsonfabco.filamentkit.nav.PrintersRoute
import com.thompsonfabco.filamentkit.nav.RecordRoute
import com.thompsonfabco.filamentkit.nav.Tab
import com.thompsonfabco.filamentkit.nav.addRoute
import com.thompsonfabco.filamentkit.nav.closeAdd
import com.thompsonfabco.filamentkit.nav.openAddOnce
import com.thompsonfabco.filamentkit.nav.selectTab
import com.thompsonfabco.filamentkit.net.Api
import com.thompsonfabco.filamentkit.net.ApiError
import com.thompsonfabco.filamentkit.net.ProfileStatus
import com.thompsonfabco.filamentkit.presetUpdatesVmKey
import com.thompsonfabco.filamentkit.session.CONNECTION_POLL_MS
import com.thompsonfabco.filamentkit.ui.add.AddStep
import com.thompsonfabco.filamentkit.ui.add.AddStepRoute
import com.thompsonfabco.filamentkit.ui.alerts.AlertBannerActions
import com.thompsonfabco.filamentkit.ui.app.HubNoticePage
import com.thompsonfabco.filamentkit.ui.components.LocalNetworkNotice
import com.thompsonfabco.filamentkit.ui.components.presetsSummary
import com.thompsonfabco.filamentkit.ui.components.printersSummary
import com.thompsonfabco.filamentkit.ui.home.DebugHomeExtra
import com.thompsonfabco.filamentkit.ui.home.HomePrintersViewModel
import com.thompsonfabco.filamentkit.ui.home.HomeScreen
import com.thompsonfabco.filamentkit.ui.home.PresetUpdatesBackend
import com.thompsonfabco.filamentkit.ui.home.PresetUpdatesViewModel
import com.thompsonfabco.filamentkit.ui.home.labelReaderOff
import com.thompsonfabco.filamentkit.ui.hub.gettingStartedLine
import com.thompsonfabco.filamentkit.ui.hub.hubText
import com.thompsonfabco.filamentkit.ui.presets.PresetsBackend
import com.thompsonfabco.filamentkit.ui.presets.PresetsScreen
import com.thompsonfabco.filamentkit.ui.presets.PresetsViewModel
import com.thompsonfabco.filamentkit.ui.profile.AddProfileScreen
import com.thompsonfabco.filamentkit.ui.profile.AddProfileViewModel
import com.thompsonfabco.filamentkit.ui.profile.ProfileApi
import com.thompsonfabco.filamentkit.ui.profile.ProfileField
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

internal fun NavGraphBuilder.homeNavGraph(
    env: NavGraphEnv,
    shared: NavGraphBuilder.() -> Unit,
) {
    navigation<HomeGraph>(startDestination = HomeRoute) {
        val addStep: @Composable (String, AddStep) -> Unit = { id, step ->
            AddStepRoute(
                env.app.addFlows, env.nav, id, step,
                onPairAgain = env.app.router::pairAgain,
                onAddCatalogLine = { brand, line, material ->
                    env.nav.currentBackStackEntry?.savedStateHandle?.set(CATALOG_PREFILL, arrayListOf(brand, line, material))
                    env.nav.navigate(AddProfileRoute)
                },
                onOpenRecord = { hid ->
                    env.nav.closeAdd()
                    env.nav.selectTab(Tab.Recent)
                    env.nav.navigate(RecordRoute(hid))
                },
            )
        }
        composable<HomeRoute> { HomeRouteContent(env) }
        composable<AddPhotosRoute> { e -> addStep(e.toRoute<AddPhotosRoute>().draftId, AddStep.Photos) }
        composable<AddReviewRoute> { e -> addStep(e.toRoute<AddReviewRoute>().draftId, AddStep.Check) }
        composable<AddPreviewRoute> { e -> addStep(e.toRoute<AddPreviewRoute>().draftId, AddStep.Preview) }
        composable<AddDoneRoute> { e -> addStep(e.toRoute<AddDoneRoute>().draftId, AddStep.Done) }
        presetsAndProfileRoutes(env)
        shared()
    }
}

@Composable
private fun HomeRouteContent(env: NavGraphEnv) {
    LaunchedEffect(Unit) { env.app.refreshDrafts() }
    val drafts by env.app.draftList.collectAsStateWithLifecycle()
    var presetsReload by remember { mutableIntStateOf(0) }
    var buildingPresets by remember { mutableStateOf(false) }
    var presetsNote by remember { mutableStateOf<String?>(null) }
    var presetsNoteIsError by remember { mutableStateOf(false) }
    val homeScope = rememberCoroutineScope()
    val presets by produceState<ProfileStatus?>(null, env.api, env.online, presetsReload) {
        val a = env.api
        value = if (a == null || !env.online) null else runCatching { a.profileStatus() }.getOrElse {
            if (it is CancellationException) throw it else null
        }
    }
    val presetUpdates = env.api?.let { a ->
        viewModel(key = presetUpdatesVmKey(a)) { PresetUpdatesViewModel(PresetUpdatesBackend.of(a)) }
    }
    val printersVm: HomePrintersViewModel = viewModel(factory = viewModelFactory {
        initializer { HomePrintersViewModel(load = { env.currentApi().printers() }) }
    })
    val homePrinters by printersVm.state.collectAsStateWithLifecycle()
    val showPrinters = env.info?.printersOn != false
    HomeRouteEffects(env, presets, homePrinters.printers, printersVm, showPrinters, presetsNote, presetsNoteIsError) {
        presetsNote = null
        presetsReload++
    }
    HomeScreen(
        connection = env.app.session.connection.collectAsStateWithLifecycle().value,
        drafts = drafts,
        update = env.update,
        printers = homePrinters,
        showPrinters = showPrinters,
        onAddSpools = { env.nav.openAddOnce { AddPhotosRoute(env.app.addFlows.start(manual = false)) } },
        onAddByHand = { env.nav.openAddOnce { AddReviewRoute(env.app.addFlows.start(manual = true)) } },
        labelReaderOff = labelReaderOff(env.info),
        onResumeDraft = { id -> env.nav.navigate(addRoute(env.app.addFlows.stepOf(id), id)) },
        onDiscardDraft = env.app::discardDraft,
        onOpenPrinter = { id ->
            env.nav.selectTab(Tab.Printers)
            env.nav.popBackStack<PrintersRoute>(inclusive = false)
            env.nav.navigate(PrinterRoute(id))
        },
        onOpenPrinters = { env.tabTapped(Tab.Printers) },
        alertBanner = bannerState(env.alertsUi.conditions, env.alertsUi.events, env.alertsUi.dismissed, System.currentTimeMillis()),
        alertActions = AlertBannerActions(env.openAlertTarget, env.app.alerts::dismiss) { env.openAlertTarget(AlertTarget.AlertsList) },
        lowCount = env.alertsUi.lowCount ?: 0,
        onOpenLow = { env.openAlertTarget(AlertTarget.RunningLow) },
        gettingStarted = gettingStartedLine(env.hubUi.hub?.gettingStarted)?.let { hubText(it) },
        onOpenHub = env.openHubGlance,
        onRefreshPrinters = printersVm::refresh,
        onReviewCertificate = env.app.router::pairAgain,
        onPairAgain = env.app.router::pairAgain,
        onInstallUpdate = { env.app.updater.install() },
        onConfirmInstall = { env.app.updater.confirmInstall() },
        presets = presets,
        showPresets = env.api != null,
        onBuildPresets = {
            val a = env.api
            if (a != null && !buildingPresets) {
                buildingPresets = true
                presetsNote = null
                launchBuildPresets(homeScope, a) { note, isErr ->
                    presetsNote = note
                    presetsNoteIsError = isErr
                    buildingPresets = false
                }
            }
        },
        buildingPresets = buildingPresets,
        presetsNote = presetsNote,
        presetsNoteIsError = presetsNoteIsError,
        presetUpdates = presetUpdates,
        onPresetsChanged = { presetsReload++ },
        onOpenPresets = { env.nav.navigate(PresetsRoute) },
        localNetworkPanel = { LocalNetworkNotice(env.localNetwork) },
        extra = { DebugHomeExtra() },
    )
}

@Composable
private fun HomeRouteEffects(
    env: NavGraphEnv,
    presets: ProfileStatus?,
    printers: List<com.thompsonfabco.filamentkit.net.Printer>?,
    printersVm: HomePrintersViewModel,
    showPrinters: Boolean,
    presetsNote: String?,
    presetsNoteIsError: Boolean,
    onClearPresetsNote: () -> Unit,
) {
    LaunchedEffect(presets) {
        presets?.let { env.onSummary(Tab.Home, presetsSummary(it, env.context.resources)) }
    }
    LaunchedEffect(printers) {
        printers?.let { env.onSummary(Tab.Printers, printersSummary(it, env.context.resources)) }
    }
    LaunchedEffect(env.lifecycle, env.online, showPrinters) {
        if (!env.online || !showPrinters) return@LaunchedEffect
        env.lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) {
            while (true) {
                printersVm.refresh()
                delay(CONNECTION_POLL_MS)
            }
        }
    }
    LaunchedEffect(env.api, env.online) { if (env.online && env.api != null) env.hubVm.refresh() }
    LaunchedEffect(presetsNote, presetsNoteIsError) {
        if (presetsNote != null && !presetsNoteIsError) {
            delay(CONNECTION_POLL_MS)
            onClearPresetsNote()
        }
    }
}

private fun launchBuildPresets(
    scope: CoroutineScope,
    api: Api,
    onDone: (note: String, isError: Boolean) -> Unit,
) {
    scope.launch {
        try {
            api.requestBuild()
            onDone(PRESETS_BUILD_REQUESTED_NOTE, false)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            onDone((e as? ApiError)?.message ?: PRESETS_BUILD_FAILED_NOTE, true)
        }
    }
}

private fun NavGraphBuilder.presetsAndProfileRoutes(env: NavGraphEnv) {
    composable<PresetsRoute> {
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val presetsVm: PresetsViewModel = viewModel(factory = viewModelFactory {
            initializer { PresetsViewModel(PresetsBackend.of(env.currentApi)) }
        })
        PresetsScreen(
            vm = presetsVm,
            onPairAgain = env.app.router::pairAgain,
            onAddCatalogLine = { env.nav.navigate(AddProfileRoute) },
            pairing = env.pairings,
            updates = env.api.let { a ->
                viewModel(key = presetUpdatesVmKey(a)) {
                    PresetUpdatesViewModel(PresetUpdatesBackend.of(a))
                }
            },
            onSummary = { env.onSummary(Tab.Home, it) },
        )
    }
    composable<AddProfileRoute> {
        val profileVm: AddProfileViewModel = viewModel(factory = viewModelFactory {
            initializer {
                val prefill = env.nav.previousBackStackEntry?.savedStateHandle?.remove<ArrayList<String>>(CATALOG_PREFILL)
                val initial = prefill?.takeIf { it.size == 3 }?.let {
                    mapOf(ProfileField.Vendor to it[0], ProfileField.Line to it[1], ProfileField.Material to it[2])
                }.orEmpty()
                AddProfileViewModel(ProfileApi.of(env.currentApi), initial)
            }
        })
        val savedText = stringResource(R.string.catalog_saved)
        AddProfileScreen(
            vm = profileVm,
            onBack = { env.nav.popBackStack() },
            onSaved = {
                env.nav.popBackStack()
                env.pairScope.launch { env.toast.show(savedText) }
            },
            onPairAgain = env.app.router::pairAgain,
            paired = env.api != null,
        )
    }
}
