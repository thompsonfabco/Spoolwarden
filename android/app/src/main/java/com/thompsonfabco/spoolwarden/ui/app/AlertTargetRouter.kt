package com.thompsonfabco.spoolwarden.ui.app

import androidx.navigation.NavController
import androidx.navigation.NavHostController
import com.thompsonfabco.spoolwarden.alerts.AlertTarget
import com.thompsonfabco.spoolwarden.alerts.AlertsRoute
import com.thompsonfabco.spoolwarden.nav.PairGraph
import com.thompsonfabco.spoolwarden.nav.PrinterRoute
import com.thompsonfabco.spoolwarden.nav.PrintersRoute
import com.thompsonfabco.spoolwarden.nav.RecentRoute
import com.thompsonfabco.spoolwarden.nav.RecordRoute
import com.thompsonfabco.spoolwarden.nav.SettingsGraph
import com.thompsonfabco.spoolwarden.nav.SpoolRoute
import com.thompsonfabco.spoolwarden.nav.SpoolsRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.nav.inPairing
import com.thompsonfabco.spoolwarden.nav.selectTab

/**
 * Routing helpers for alert notification/banner actions and leaving Settings-over-pairing.
 *
 * To support a new [AlertTarget] that opens a detail screen inside a tab, add its mapping to
 * [tabDetailRoute] so its tab is selected, its stack is popped to its root, and Back returns to the list.
 */

private data class TabDetailRoute(
    val tab: Tab,
    val popToRoot: (NavHostController) -> Unit,
    val destination: Any,
)

private fun tabDetailRoute(target: AlertTarget): TabDetailRoute? = when (target) {
    is AlertTarget.Printer -> TabDetailRoute(
        tab = Tab.Printers,
        popToRoot = { it.popBackStack<PrintersRoute>(inclusive = false) },
        destination = PrinterRoute(target.id),
    )
    is AlertTarget.Spool -> TabDetailRoute(
        tab = Tab.Spools,
        popToRoot = { it.popBackStack<SpoolsRoute>(inclusive = false) },
        destination = SpoolRoute(target.id),
    )
    is AlertTarget.Record -> TabDetailRoute(
        tab = Tab.Recent,
        popToRoot = { it.popBackStack<RecentRoute>(inclusive = false) },
        destination = RecordRoute(target.hid),
    )
    AlertTarget.RunningLow, AlertTarget.AlertsList -> null
}

/**
 * Navigates to the destination for an alert action or tapped notification:
 * a tab-rooted detail screen, the Running low filter on Spools, or the Alerts list.
 */
internal fun openAlertTarget(
    target: AlertTarget,
    nav: NavHostController,
    onSelectTab: (Tab) -> Unit,
    onRunningLow: () -> Unit,
) {
    val detail = tabDetailRoute(target)
    if (detail != null) {
        // Each tab detail builds its stack from the tab root, so Back behaves as if navigated from the list.
        nav.selectTab(detail.tab)
        detail.popToRoot(nav)
        nav.navigate(detail.destination)
        return
    }
    when (target) {
        AlertTarget.RunningLow -> {
            onRunningLow()
            onSelectTab(Tab.Spools)
        }
        AlertTarget.AlertsList -> nav.navigate(AlertsRoute) { launchSingleTop = true }
        is AlertTarget.Printer, is AlertTarget.Spool, is AlertTarget.Record -> Unit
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
