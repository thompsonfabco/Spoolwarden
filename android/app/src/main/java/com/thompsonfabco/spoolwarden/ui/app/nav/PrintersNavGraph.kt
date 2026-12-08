package com.thompsonfabco.spoolwarden.ui.app.nav

import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.compose.navigation
import androidx.navigation.toRoute
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.nav.PrinterMapRoute
import com.thompsonfabco.spoolwarden.nav.PrinterPickRoute
import com.thompsonfabco.spoolwarden.nav.PrinterRoute
import com.thompsonfabco.spoolwarden.nav.PrinterSettingsRoute
import com.thompsonfabco.spoolwarden.nav.PrintersGraph
import com.thompsonfabco.spoolwarden.nav.PrintersRoute
import com.thompsonfabco.spoolwarden.nav.SpoolRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.nav.mapOfferRoute
import com.thompsonfabco.spoolwarden.net.ConsoleScreens
import com.thompsonfabco.spoolwarden.ui.app.HubNoticePage
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.history.showUndoable
import com.thompsonfabco.spoolwarden.ui.inventory.consoleHandOff
import com.thompsonfabco.spoolwarden.ui.inventory.lanConsoleAddress
import com.thompsonfabco.spoolwarden.ui.printers.ManualMapEntry
import com.thompsonfabco.spoolwarden.ui.printers.PickSpoolEntry
import com.thompsonfabco.spoolwarden.ui.printers.PrinterEntry
import com.thompsonfabco.spoolwarden.ui.printers.PrinterSettingsEntry
import com.thompsonfabco.spoolwarden.ui.printers.PrintersListEntry
import kotlinx.coroutines.launch

internal fun NavGraphBuilder.printersNavGraph(
    env: NavGraphEnv,
    shared: NavGraphBuilder.() -> Unit,
) {
    navigation<PrintersGraph>(startDestination = PrintersRoute) {
        printersListRoute(env)
        printerDetailRoutes(env)
        shared()
    }
}

private fun NavGraphBuilder.printersListRoute(env: NavGraphEnv) {
    composable<PrintersRoute> {
        val a = env.api
        if (a == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        PrintersListEntry(
            env.currentApi,
            onOpen = { env.nav.navigate(PrinterRoute(it)) },
            onReplaceCode = { id ->
                env.nav.navigate(PrinterRoute(id))
                env.nav.navigate(PrinterSettingsRoute(id, replaceCode = true))
            },
            onPairAgain = env.app.router::pairAgain,
            consoleFor = { consoleHandOff(ConsoleScreens.KLIPPER, env.hubUi.hub, lanConsoleAddress(env.config)) },
            onMapOffer = { id, mapNow -> env.nav.navigate(mapOfferRoute(id, mapNow)) },
            printerDetail = { id, embedded, _ ->
                PrinterEntry(
                    a, env.currentApi, id,
                    onPairAgain = env.app.router::pairAgain,
                    onOpenSettings = { env.nav.navigate(PrinterSettingsRoute(id)) },
                    onMapByLoading = { env.nav.navigate(PrinterMapRoute(id)) },
                    onPickSlot = { env.nav.navigate(PrinterPickRoute(id, it)) },
                    onOpenSpool = { sp -> sp.id?.let { env.nav.navigate(SpoolRoute(it)) } },
                    embedded = embedded,
                )
            },
            onSummary = { env.onSummary(Tab.Printers, it) },
        )
    }
}

private fun NavGraphBuilder.printerDetailRoutes(env: NavGraphEnv) {
    composable<PrinterRoute> { e ->
        val a = env.api
        if (a == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val id = e.toRoute<PrinterRoute>().id
        PrinterEntry(
            a, env.currentApi, id,
            onPairAgain = env.app.router::pairAgain,
            onOpenSettings = { env.nav.navigate(PrinterSettingsRoute(id)) },
            onMapByLoading = { env.nav.navigate(PrinterMapRoute(id)) },
            onPickSlot = { env.nav.navigate(PrinterPickRoute(id, it)) },
            onOpenSpool = { sp -> sp.id?.let { env.nav.navigate(SpoolRoute(it)) } },
            askMap = e.toRoute<PrinterRoute>().askMap,
        )
    }
    composable<PrinterSettingsRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        PrinterSettingsEntry(
            env.currentApi, e.toRoute<PrinterSettingsRoute>().id, e.toRoute<PrinterSettingsRoute>().replaceCode,
            onPairAgain = env.app.router::pairAgain,
            consoleFor = { consoleHandOff(ConsoleScreens.KLIPPER, env.hubUi.hub, lanConsoleAddress(env.config)) },
            onForgotten = { name ->
                env.nav.popBackStack<PrintersRoute>(inclusive = false)
                val said = env.context.getString(R.string.printer_forget_done, name)
                env.pairScope.launch { env.toast.show(said) }
            },
        )
    }
    composable<PrinterPickRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val route = e.toRoute<PrinterPickRoute>()
        PickSpoolEntry(
            env.currentApi, route.id, route.slot,
            onLoaded = { name, confirmed, undo ->
                env.nav.popBackStack()
                val said = if (confirmed) env.context.getString(R.string.spool_result_loaded, name, route.slot)
                else env.context.getString(R.string.spool_load_unconfirmed)
                val kind = if (confirmed) null else NoticeKind.Warn
                env.pairScope.launch {
                    if (undo == null) {
                        env.toast.show(said, kind = kind)
                    } else {
                        env.toast.showUndoable(said, env.context.getString(R.string.common_undo), undo.event, env.context, undo.run, kind)
                    }
                }
            },
            onPairAgain = env.app.router::pairAgain,
        )
    }
    composable<PrinterMapRoute> { e ->
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        ManualMapEntry(
            env.currentApi, e.toRoute<PrinterMapRoute>().id,
            onBack = { env.nav.popBackStack() },
            onPairAgain = env.app.router::pairAgain,
        )
    }
}
