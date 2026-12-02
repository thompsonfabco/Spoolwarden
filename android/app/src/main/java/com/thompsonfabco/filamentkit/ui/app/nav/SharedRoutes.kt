package com.thompsonfabco.filamentkit.ui.app.nav

import android.content.Context
import androidx.compose.runtime.LaunchedEffect
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.createSavedStateHandle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.navigation.NavGraphBuilder
import androidx.navigation.NavHostController
import androidx.navigation.compose.composable
import androidx.navigation.toRoute
import com.thompsonfabco.filamentkit.alerts.AlertTarget
import com.thompsonfabco.filamentkit.alerts.AlertsRoute
import com.thompsonfabco.filamentkit.alerts.AlertsUi
import com.thompsonfabco.filamentkit.data.ServerConfig
import com.thompsonfabco.filamentkit.nav.AddPhotosRoute
import com.thompsonfabco.filamentkit.nav.AddReviewRoute
import com.thompsonfabco.filamentkit.nav.AddOpened
import com.thompsonfabco.filamentkit.nav.HubState
import com.thompsonfabco.filamentkit.nav.PrinterRoute
import com.thompsonfabco.filamentkit.nav.PrintersRoute
import com.thompsonfabco.filamentkit.nav.SpoolLoadPreviewRoute
import com.thompsonfabco.filamentkit.nav.SpoolLoadRoute
import com.thompsonfabco.filamentkit.nav.SpoolLoadSlotRoute
import com.thompsonfabco.filamentkit.nav.SpoolRoute
import com.thompsonfabco.filamentkit.nav.Tab
import com.thompsonfabco.filamentkit.nav.TagLinkPreviewRoute
import com.thompsonfabco.filamentkit.nav.TagLinkRoute
import com.thompsonfabco.filamentkit.nav.TagRoute
import com.thompsonfabco.filamentkit.nav.addDraftId
import com.thompsonfabco.filamentkit.nav.openAdd
import com.thompsonfabco.filamentkit.nav.selectTab
import com.thompsonfabco.filamentkit.net.Api
import com.thompsonfabco.filamentkit.net.ServerInfo
import com.thompsonfabco.filamentkit.session.AppViewModel
import com.thompsonfabco.filamentkit.session.PairNotice
import com.thompsonfabco.filamentkit.ui.LocalNetworkAccess
import com.thompsonfabco.filamentkit.ui.alerts.AlertsScreen
import com.thompsonfabco.filamentkit.ui.app.HubNoticePage
import com.thompsonfabco.filamentkit.ui.components.SwToastState
import com.thompsonfabco.filamentkit.ui.hub.HealthUi
import com.thompsonfabco.filamentkit.ui.hub.HealthViewModel
import com.thompsonfabco.filamentkit.ui.hub.HubGlanceRoute
import com.thompsonfabco.filamentkit.ui.hub.HubScreen
import com.thompsonfabco.filamentkit.ui.hub.HubUi
import com.thompsonfabco.filamentkit.ui.hub.HubViewModel
import com.thompsonfabco.filamentkit.ui.parseWeight
import com.thompsonfabco.filamentkit.ui.settings.AlertsConfigModel
import com.thompsonfabco.filamentkit.ui.settings.AlertsConfigUi
import com.thompsonfabco.filamentkit.ui.settings.VoiceUi
import com.thompsonfabco.filamentkit.ui.spool.LabelSource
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
import com.thompsonfabco.filamentkit.ui.spool.SpoolCache
import com.thompsonfabco.filamentkit.ui.spool.SpoolResult
import com.thompsonfabco.filamentkit.ui.spool.SpoolScreen
import com.thompsonfabco.filamentkit.ui.spool.SpoolSummary
import com.thompsonfabco.filamentkit.ui.spool.SpoolViewModel
import com.thompsonfabco.filamentkit.ui.spool.TagScreen
import com.thompsonfabco.filamentkit.ui.spool.TagViewModel
import com.thompsonfabco.filamentkit.ui.theme.Appearance
import com.thompsonfabco.filamentkit.ui.theme.Look
import com.thompsonfabco.filamentkit.update.UpdateUi
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch

internal class NavGraphEnv(
    val nav: NavHostController,
    val app: AppViewModel,
    val api: Api?,
    val online: Boolean,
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
        AlertsScreen(env.alertsUi, System.currentTimeMillis(), onAction = env.openAlertTarget)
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
        HubScreen(
            env.hubUi, env.online,
            onTryAgain = env.hubVm::refresh,
            health = env.healthUi,
            onHealthDays = env.healthVm::setDays,
            onHealthTryAgain = env.healthVm::refresh,
        )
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
