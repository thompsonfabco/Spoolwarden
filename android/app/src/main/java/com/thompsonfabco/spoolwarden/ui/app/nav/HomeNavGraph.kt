package com.thompsonfabco.spoolwarden.ui.app.nav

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
import com.thompsonfabco.spoolwarden.CATALOG_PREFILL
import com.thompsonfabco.spoolwarden.PRESETS_BUILD_FAILED_NOTE
import com.thompsonfabco.spoolwarden.PRESETS_BUILD_REQUESTED_NOTE
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.alerts.AlertTarget
import com.thompsonfabco.spoolwarden.alerts.bannerState
import com.thompsonfabco.spoolwarden.nav.AddDoneRoute
import com.thompsonfabco.spoolwarden.nav.AddPhotosRoute
import com.thompsonfabco.spoolwarden.nav.AddPreviewRoute
import com.thompsonfabco.spoolwarden.nav.AddProfileRoute
import com.thompsonfabco.spoolwarden.nav.AddReviewRoute
import com.thompsonfabco.spoolwarden.nav.HomeGraph
import com.thompsonfabco.spoolwarden.nav.HomeRoute
import com.thompsonfabco.spoolwarden.nav.PresetsRoute
import com.thompsonfabco.spoolwarden.nav.PrinterRoute
import com.thompsonfabco.spoolwarden.nav.PrintersRoute
import com.thompsonfabco.spoolwarden.nav.RecordRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.nav.addRoute
import com.thompsonfabco.spoolwarden.nav.closeAdd
import com.thompsonfabco.spoolwarden.nav.openAddOnce
import com.thompsonfabco.spoolwarden.ui.inventory.FirstRunCard
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryBackend
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryViewModel
import com.thompsonfabco.spoolwarden.ui.inventory.NoteView
import com.thompsonfabco.spoolwarden.ui.inventory.consoleHandOff
import com.thompsonfabco.spoolwarden.ui.inventory.lanConsoleAddress
import com.thompsonfabco.spoolwarden.nav.selectTab
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ProfileStatus
import com.thompsonfabco.spoolwarden.presetUpdatesVmKey
import com.thompsonfabco.spoolwarden.session.CONNECTION_POLL_MS
import com.thompsonfabco.spoolwarden.ui.add.AddStep
import com.thompsonfabco.spoolwarden.ui.add.AddStepRoute
import com.thompsonfabco.spoolwarden.ui.alerts.AlertBannerActions
import com.thompsonfabco.spoolwarden.ui.app.HubNoticePage
import com.thompsonfabco.spoolwarden.ui.components.LocalNetworkNotice
import com.thompsonfabco.spoolwarden.ui.components.presetsSummary
import com.thompsonfabco.spoolwarden.ui.components.printersSummary
import com.thompsonfabco.spoolwarden.ui.home.DebugHomeExtra
import com.thompsonfabco.spoolwarden.ui.home.HomePrintersViewModel
import com.thompsonfabco.spoolwarden.ui.home.HomeScreen
import com.thompsonfabco.spoolwarden.ui.home.PresetUpdatesBackend
import com.thompsonfabco.spoolwarden.ui.home.PresetUpdatesViewModel
import com.thompsonfabco.spoolwarden.ui.home.labelReaderOff
import com.thompsonfabco.spoolwarden.ui.hub.gettingStartedLine
import com.thompsonfabco.spoolwarden.ui.hub.hubText
import com.thompsonfabco.spoolwarden.ui.presets.PresetsBackend
import com.thompsonfabco.spoolwarden.ui.presets.PresetsScreen
import com.thompsonfabco.spoolwarden.ui.presets.PresetsViewModel
import com.thompsonfabco.spoolwarden.ui.profile.AddProfileScreen
import com.thompsonfabco.spoolwarden.ui.profile.AddProfileViewModel
import com.thompsonfabco.spoolwarden.ui.profile.ProfileApi
import com.thompsonfabco.spoolwarden.ui.profile.ProfileField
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
    // the Hub said slicer presets are switched off (409 module_off): the panel says so, not "not available"
    var presetsOff by remember { mutableStateOf(false) }
    val presets by produceState<ProfileStatus?>(null, env.api, env.online, presetsReload) {
        val a = env.api
        presetsOff = false
        value = if (a == null || !env.online) null else runCatching { a.profileStatus() }.getOrElse {
            if (it is CancellationException) throw it
            presetsOff = it is ApiError && it.code == "module_off"
            null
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
    val inventoryVm: InventoryViewModel = viewModel(factory = viewModelFactory {
        initializer { InventoryViewModel(InventoryBackend.of(env.currentApi)) }
    })
    val inventory by inventoryVm.state.collectAsStateWithLifecycle()
    LaunchedEffect(env.api, env.online) { if (env.online && env.api != null) inventoryVm.refresh() }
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
        firstRun = {
            FirstRunCard(
                inventory, onAdd = { env.nav.openAddOnce { AddPhotosRoute(env.app.addFlows.start(manual = false)) } },
                onSample = { inventoryVm.startSample { env.hubVm.refresh() } },
                note = {
                    NoteView(inventory.note, inventoryVm::noteShown) { key -> consoleHandOff(key, env.hubUi.hub, lanConsoleAddress(env.config)) }
                },
            )
        },
        onRefreshPrinters = printersVm::refresh,
        onReviewCertificate = env.app.router::pairAgain,
        onPairAgain = env.app.router::pairAgain,
        onInstallUpdate = { env.app.updater.install() },
        onConfirmInstall = { env.app.updater.confirmInstall() },
        presets = presets,
        presetsOff = presetsOff,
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
    printers: List<com.thompsonfabco.spoolwarden.net.Printer>?,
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
