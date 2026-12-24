package com.thompsonfabco.spoolwarden.ui.app.nav

import android.content.Context
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.createSavedStateHandle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.navigation.NavGraphBuilder
import androidx.navigation.NavHostController
import androidx.navigation.compose.composable
import androidx.navigation.toRoute
import com.thompsonfabco.spoolwarden.alerts.AlertTarget
import com.thompsonfabco.spoolwarden.alerts.AlertsRoute
import com.thompsonfabco.spoolwarden.alerts.AlertsUi
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.nav.AddPhotosRoute
import com.thompsonfabco.spoolwarden.nav.AddReviewRoute
import com.thompsonfabco.spoolwarden.nav.AddOpened
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.nav.PrinterRoute
import com.thompsonfabco.spoolwarden.nav.PrintersRoute
import com.thompsonfabco.spoolwarden.nav.SpoolLoadPreviewRoute
import com.thompsonfabco.spoolwarden.nav.SpoolLoadRoute
import com.thompsonfabco.spoolwarden.nav.SpoolLoadSlotRoute
import com.thompsonfabco.spoolwarden.nav.SpoolRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.nav.TagLinkPreviewRoute
import com.thompsonfabco.spoolwarden.nav.TagLinkRoute
import com.thompsonfabco.spoolwarden.nav.TagRoute
import com.thompsonfabco.spoolwarden.nav.addDraftId
import com.thompsonfabco.spoolwarden.nav.openAdd
import com.thompsonfabco.spoolwarden.nav.openAddOnce
import com.thompsonfabco.spoolwarden.nav.selectTab
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ServerInfo
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.session.PairNotice
import com.thompsonfabco.spoolwarden.ui.LocalNetworkAccess
import com.thompsonfabco.spoolwarden.ui.alerts.AlertsScreen
import com.thompsonfabco.spoolwarden.ui.app.HubNoticePage
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.hub.HealthUi
import com.thompsonfabco.spoolwarden.ui.hub.DatastoreUi
import com.thompsonfabco.spoolwarden.ui.hub.DatastoreViewModel
import com.thompsonfabco.spoolwarden.ui.hub.HealthViewModel
import com.thompsonfabco.spoolwarden.ui.hub.HubGlanceRoute
import com.thompsonfabco.spoolwarden.ui.hub.HubReach
import com.thompsonfabco.spoolwarden.ui.hub.HubScreen
import com.thompsonfabco.spoolwarden.ui.hub.HubUi
import com.thompsonfabco.spoolwarden.ui.hub.HubViewModel
import com.thompsonfabco.spoolwarden.ui.inventory.ApiClientsBackend
import com.thompsonfabco.spoolwarden.ui.inventory.ApiClientsScreen
import com.thompsonfabco.spoolwarden.ui.inventory.ApiClientsViewModel
import com.thompsonfabco.spoolwarden.ui.inventory.FieldsScreen
import com.thompsonfabco.spoolwarden.ui.inventory.FieldsViewModel
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryApiClientsRoute
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryBackend
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryFieldsRoute
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryRoute
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryScreen
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryVendorsRoute
import com.thompsonfabco.spoolwarden.ui.inventory.InventoryViewModel
import com.thompsonfabco.spoolwarden.ui.inventory.VendorsScreen
import com.thompsonfabco.spoolwarden.ui.inventory.VendorsViewModel
import com.thompsonfabco.spoolwarden.ui.inventory.consoleHandOff
import com.thompsonfabco.spoolwarden.ui.inventory.lanConsoleAddress
import androidx.compose.runtime.getValue
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.thompsonfabco.spoolwarden.ui.parseWeight
import com.thompsonfabco.spoolwarden.ui.settings.AlertsConfigModel
import com.thompsonfabco.spoolwarden.ui.settings.AlertsConfigUi
import com.thompsonfabco.spoolwarden.ui.settings.VoiceUi
import com.thompsonfabco.spoolwarden.ui.spool.LabelSource
import com.thompsonfabco.spoolwarden.ui.spool.LinkFindScreen
import com.thompsonfabco.spoolwarden.ui.spool.LinkFindViewModel
import com.thompsonfabco.spoolwarden.ui.spool.LinkPreviewScreen
import com.thompsonfabco.spoolwarden.ui.spool.LinkPreviewViewModel
import com.thompsonfabco.spoolwarden.ui.spool.LoadBackend
import com.thompsonfabco.spoolwarden.ui.spool.LoadPreviewScreen
import com.thompsonfabco.spoolwarden.ui.spool.LoadPreviewViewModel
import com.thompsonfabco.spoolwarden.ui.spool.LoadPrintersScreen
import com.thompsonfabco.spoolwarden.ui.spool.LoadPrintersViewModel
import com.thompsonfabco.spoolwarden.ui.spool.LoadSlotsScreen
import com.thompsonfabco.spoolwarden.ui.spool.LoadSlotsViewModel
import com.thompsonfabco.spoolwarden.ui.spool.SpoolBackend
import com.thompsonfabco.spoolwarden.ui.spool.SpoolCache
import com.thompsonfabco.spoolwarden.ui.spool.SpoolResult
import com.thompsonfabco.spoolwarden.ui.spool.SpoolScreen
import com.thompsonfabco.spoolwarden.ui.spool.SpoolSummary
import com.thompsonfabco.spoolwarden.ui.spool.SpoolViewModel
import com.thompsonfabco.spoolwarden.ui.spool.TagScreen
import com.thompsonfabco.spoolwarden.ui.spool.TagViewModel
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.update.UpdateUi
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch

internal class NavGraphEnv(
    val nav: NavHostController,
    val app: AppViewModel,
    val api: Api?,
    val online: Boolean,
    val reach: HubReach, // how the app stands with the Hub, for the database panel
    val unreachedAt: Long, // when a look for the Hub last failed, epoch millis
    val config: ServerConfig?,
    val pairings: Int,
    val info: ServerInfo?,
    val labelRoutes: Boolean,
    val labelPhotos: Boolean,
    val appearance: Appearance,
    val look: Look,
    val shown: HubState,
    val update: UpdateUi,
    val alertsUi: AlertsUi,
    val alertsOn: Boolean,
    val alertsConfigUi: AlertsConfigUi,
    val alertsConfigModel: AlertsConfigModel,
    val voiceUi: VoiceUi,
    val skipFingerprintCheck: Boolean,
    val localNetwork: LocalNetworkAccess,
    val toast: SwToastState,
    val pairScope: CoroutineScope,
    val context: Context,
    val appContext: Context,
    val lifecycle: Lifecycle,
    val hubVm: HubViewModel,
    val hubUi: HubUi,
    val healthVm: HealthViewModel,
    val healthUi: HealthUi,
    val datastoreVm: DatastoreViewModel, // reads the database status
    val datastoreUi: DatastoreUi, // what the database panel draws
    val lowRequest: Int,
    val notice: PairNotice?,
    val currentApi: () -> Api,
    val pushPairing: () -> Unit,
    val finishPairing: (sameHub: Boolean) -> Unit,
    val openHubGlance: () -> Unit,
    val openSettingsOverPairing: () -> Unit,
    val tabTapped: (Tab) -> Unit,
    val openAlertTarget: (AlertTarget) -> Unit,
    val openQueued: () -> Unit,
    val onSummary: (Tab, String) -> Unit,
)

/**
 * The Alerts list with its refresh wired: pull-to-refresh and "Try again" read the last [AlertsUi.LIST_DAYS] days again
 * through [refresh] on [scope]; [online] false shows the offline notice.
 */
@Composable
internal fun AlertsRouteContent(
    ui: AlertsUi,
    online: Boolean,
    scope: CoroutineScope,
    onAction: (AlertTarget) -> Unit,
    refresh: suspend (days: Int) -> Unit,
) {
    var loading by remember { mutableStateOf(false) }
    AlertsScreen(
        ui, System.currentTimeMillis(), onAction, loading = loading, offline = !online,
        onRefresh = {
            if (!loading) {
                loading = true
                scope.launch {
                    try {
                        refresh(AlertsUi.LIST_DAYS)
                    } finally {
                        loading = false
                    }
                }
            }
        },
    )
}

internal fun NavGraphBuilder.sharedRoutes(env: NavGraphEnv) {
    hubSharedRoutes(env)
    spoolDetailRoutes(env)
    spoolLoadRoutes(env)
    tagScanRoute(env)
    tagLinkRoutes(env)
}

private fun NavGraphBuilder.hubSharedRoutes(env: NavGraphEnv) {
    composable<AlertsRoute> {
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        AlertsRouteContent(env.alertsUi, env.online, env.pairScope, env.openAlertTarget) { env.app.alerts.refresh(it) }
    }

    composable<HubGlanceRoute> {
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        LaunchedEffect(env.api, env.online) {
            if (env.online) {
                env.hubVm.refresh()
                env.healthVm.refresh()
            }
        }
        DatastoreReread(env.api, env.reach, env.datastoreVm::refresh)
        HubScreen(
            env.hubUi, env.online,
            onTryAgain = { env.hubVm.refresh(); env.datastoreVm.refresh() },
            datastore = env.datastoreUi,
            reach = env.reach,
            unreachedAt = env.unreachedAt,
            health = env.healthUi,
            onHealthDays = env.healthVm::setDays,
            onHealthTryAgain = env.healthVm::refresh,
            onOpenInventory = { env.nav.navigate(InventoryRoute) { launchSingleTop = true } },
        )
    }
    inventoryRoutes(env)
}

/**
 * Reads the database status when the screen opens, when the Hub is reached again or starts or stops refusing, and when
 * the app comes back to the screen (the phone may have slept for hours). Never on a timer.
 */
@Composable
internal fun DatastoreReread(api: Any?, reach: HubReach, read: () -> Unit) {
    val owner = LocalLifecycleOwner.current
    val refusing = reach == HubReach.Refusing || reach == HubReach.Busy
    val answering = reach == HubReach.Serving || refusing
    LaunchedEffect(api, answering, refusing, owner) {
        if (answering) owner.lifecycle.repeatOnLifecycle(Lifecycle.State.RESUMED) { read() }
    }
}

private fun NavGraphBuilder.inventoryRoutes(env: NavGraphEnv) {
    composable<InventoryRoute> {
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val vm: InventoryViewModel = viewModel(factory = viewModelFactory {
            initializer { InventoryViewModel(InventoryBackend.of(env.currentApi)) }
        })
        val ui by vm.state.collectAsStateWithLifecycle()
        LaunchedEffect(env.api, env.online) { if (env.online) vm.refresh() }
        // the entry to the read-only client list sits under the screen: the screen itself lists only what it reads
        Column(Modifier.fillMaxSize()) {
            Box(Modifier.weight(1f)) {
                InventoryScreen(
                    ui, env.online, lanConsoleAddress(env.config),
                    onTryAgain = vm::refresh,
                    onAddSpool = { env.nav.openAddOnce { AddPhotosRoute(env.app.addFlows.start(manual = false)) } },
                    onSample = { vm.startSample { env.hubVm.refresh() } },
                    onSaveCurrency = vm::saveCurrency,
                    onNoteShown = vm::noteShown,
                    onFields = { env.nav.navigate(InventoryFieldsRoute) },
                    onVendors = { env.nav.navigate(InventoryVendorsRoute) },
                    handOffFor = { key -> consoleHandOff(key, env.hubUi.hub ?: ui.hub, lanConsoleAddress(env.config)) },
                )
            }
            if (ui.state != null && !ui.unavailable) {
                SwButton(
                    stringResource(R.string.inventory_api_clients_open), { env.nav.navigate(InventoryApiClientsRoute) },
                    Modifier.fillMaxWidth().padding(horizontal = SpoolwardenTheme.space.s4, vertical = SpoolwardenTheme.space.s2),
                )
            }
        }
    }
    composable<InventoryApiClientsRoute> {
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val vm: ApiClientsViewModel = viewModel(factory = viewModelFactory {
            initializer { ApiClientsViewModel(ApiClientsBackend.of(env.currentApi)) }
        })
        val ui by vm.state.collectAsStateWithLifecycle()
        LaunchedEffect(env.api, env.online) { if (env.online) vm.refresh() }
        ApiClientsScreen(ui, env.online, env.hubUi.hub, lanConsoleAddress(env.config), onTryAgain = vm::refresh)
    }
    composable<InventoryFieldsRoute> {
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val vm: FieldsViewModel = viewModel(factory = viewModelFactory {
            initializer { FieldsViewModel(InventoryBackend.of(env.currentApi)) }
        })
        val ui by vm.state.collectAsStateWithLifecycle()
        LaunchedEffect(env.api, env.online) { if (env.online) vm.refresh() }
        FieldsScreen(ui, vm::refresh, vm::save, vm::move, onNoteShown = {}) { key -> consoleHandOff(key, env.hubUi.hub, lanConsoleAddress(env.config)) }
    }
    composable<InventoryVendorsRoute> {
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val vm: VendorsViewModel = viewModel(factory = viewModelFactory {
            initializer { VendorsViewModel(InventoryBackend.of(env.currentApi)) }
        })
        val ui by vm.state.collectAsStateWithLifecycle()
        LaunchedEffect(env.api, env.online) { if (env.online) vm.refresh() }
        VendorsScreen(ui, vm::refresh, vm::rename, vm::deleteVendor, vm::deleteFilament, vm::noteShown) { key -> consoleHandOff(key, env.hubUi.hub, lanConsoleAddress(env.config)) }
    }
}

private fun NavGraphBuilder.spoolDetailRoutes(env: NavGraphEnv) {
    composable<SpoolRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val route = e.toRoute<SpoolRoute>()
        val spoolVm: SpoolViewModel = viewModel(factory = viewModelFactory {
            initializer {
                SpoolViewModel(
                    route.id, SpoolBackend.of(env.currentApi), SpoolCache.get(route.id), route.tag,
                    route.result?.let(SpoolResult::decode), createSavedStateHandle(),
                )
            }
        })
        SpoolScreen(
            vm = spoolVm,
            onLoad = { env.nav.navigate(SpoolLoadRoute(route.id)) },
            onPairAgain = env.app.router::pairAgain,
            online = env.online,
            printersOn = env.info?.printersOn != false,
            label = if (env.labelRoutes) LabelSource({ size -> env.currentApi().labelSvg(route.id, size) }) else null,
        )
    }
}

private fun NavGraphBuilder.spoolLoadRoutes(env: NavGraphEnv) {
    composable<SpoolLoadRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val route = e.toRoute<SpoolLoadRoute>()
        val vm: LoadPrintersViewModel = viewModel(factory = viewModelFactory {
            initializer { LoadPrintersViewModel(LoadBackend.of(env.currentApi)) }
        })
        LoadPrintersScreen(
            vm = vm,
            spool = SpoolCache.get(route.id),
            onPick = { printer, skipped ->
                env.nav.navigate(SpoolLoadSlotRoute(route.id, printer.id, skipped)) {
                    if (skipped) popUpTo<SpoolLoadRoute> { inclusive = true }
                }
            },
            onOpenPrinters = { env.tabTapped(Tab.Printers) },
            onPairAgain = env.app.router::pairAgain,
            online = env.online,
        )
    }

    composable<SpoolLoadSlotRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val route = e.toRoute<SpoolLoadSlotRoute>()
        val vm: LoadSlotsViewModel = viewModel(factory = viewModelFactory {
            initializer { LoadSlotsViewModel(route.printerId, LoadBackend.of(env.currentApi)) }
        })
        LoadSlotsScreen(
            vm = vm,
            spool = SpoolCache.get(route.id),
            skipped = route.skipped,
            onPick = { label -> env.nav.navigate(SpoolLoadPreviewRoute(route.id, route.printerId, label)) },
            onPairAgain = env.app.router::pairAgain,
            online = env.online,
        )
    }

    composable<SpoolLoadPreviewRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val route = e.toRoute<SpoolLoadPreviewRoute>()
        val vm: LoadPreviewViewModel = viewModel(factory = viewModelFactory {
            initializer {
                LoadPreviewViewModel(
                    SpoolCache.get(route.id) ?: SpoolSummary(route.id, "", "", "", null, null, null),
                    route.printerId, route.slot, LoadBackend.of(env.currentApi), env.app.loadGate,
                )
            }
        })
        LoadPreviewScreen(
            vm = vm,
            spool = SpoolCache.get(route.id),
            slot = route.slot,
            onBack = { env.nav.popBackStack() },
            onFinished = { result ->
                runCatching { env.nav.getBackStackEntry<SpoolRoute>() }.getOrNull()?.savedStateHandle
                    ?.set(SpoolViewModel.RESULT_KEY, result.encode())
                env.nav.popBackStack<SpoolRoute>(inclusive = false)
                env.openQueued()
            },
            onDone = { env.nav.popBackStack<SpoolRoute>(inclusive = false) },
            onOpenPrinter = {
                env.nav.selectTab(Tab.Printers)
                env.nav.popBackStack<PrintersRoute>(inclusive = false)
                env.nav.navigate(PrinterRoute(route.printerId))
            },
            onPairAgain = env.app.router::pairAgain,
            online = env.online,
        )
    }
}

private fun NavGraphBuilder.tagScanRoute(env: NavGraphEnv) {
    composable<TagRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val uid = e.toRoute<TagRoute>().uid
        val vm: TagViewModel = viewModel(factory = viewModelFactory {
            initializer { TagViewModel(uid, SpoolBackend.of(env.currentApi)) }
        })
        TagScreen(
            vm = vm,
            uid = uid,
            onLinked = { spool ->
                env.nav.navigate(SpoolRoute(spool.id, tag = uid)) { popUpTo<TagRoute> { inclusive = true } }
            },
            onLink = { env.nav.navigate(TagLinkRoute(uid)) },
            onAddNew = {
                env.nav.popBackStack<TagRoute>(inclusive = true)
                val opened = env.nav.openAdd(
                    first = {
                        val id = env.app.addFlows.start(manual = !env.labelPhotos, tag = uid)
                        if (env.labelPhotos) AddPhotosRoute(id) else AddReviewRoute(id)
                    },
                    decide = env.app.addFlows::replaceRule,
                )
                if (opened == AddOpened.KeptWriting) {
                    val reason = env.nav.currentBackStackEntry?.addDraftId()?.let(env.app.addFlows::writingReason)
                    if (reason != null) env.pairScope.launch { env.toast.show(env.context.getString(reason)) }
                }
            },
            onPairAgain = env.app.router::pairAgain,
            online = env.online,
        )
    }
}

private fun NavGraphBuilder.tagLinkRoutes(env: NavGraphEnv) {
    composable<TagLinkRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val uid = e.toRoute<TagLinkRoute>().uid
        val vm: LinkFindViewModel = viewModel(factory = viewModelFactory {
            initializer { LinkFindViewModel(SpoolBackend.of(env.currentApi)) }
        })
        LinkFindScreen(
            vm = vm,
            uid = uid,
            onPick = { spool, gross ->
                SpoolCache.put(spool)
                env.nav.navigate(TagLinkPreviewRoute(uid, spool.id, gross))
            },
            onPairAgain = env.app.router::pairAgain,
            online = env.online,
        )
    }

    composable<TagLinkPreviewRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val route = e.toRoute<TagLinkPreviewRoute>()
        val vm: LinkPreviewViewModel = viewModel(factory = viewModelFactory {
            initializer {
                LinkPreviewViewModel(
                    route.uid, route.spoolId, route.gross?.let(::parseWeight),
                    SpoolBackend.of(env.currentApi), env.app.loadGate,
                )
            }
        })
        LinkPreviewScreen(
            vm = vm,
            uid = route.uid,
            onBack = { env.nav.popBackStack() },
            onDone = { result ->
                env.nav.navigate(SpoolRoute(route.spoolId, tag = route.uid, result = result.encode())) {
                    popUpTo<TagRoute> { inclusive = true }
                }
                env.openQueued()
            },
            onPairAgain = env.app.router::pairAgain,
            online = env.online,
        )
    }
}
