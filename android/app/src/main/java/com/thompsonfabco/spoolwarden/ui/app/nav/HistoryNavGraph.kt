package com.thompsonfabco.spoolwarden.ui.app.nav

import androidx.compose.runtime.remember
import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.compose.navigation
import androidx.navigation.toRoute
import com.thompsonfabco.spoolwarden.nav.RecentCorrectionsRoute
import com.thompsonfabco.spoolwarden.nav.RecentGraph
import com.thompsonfabco.spoolwarden.nav.RecentRoute
import com.thompsonfabco.spoolwarden.nav.RecordEditRoute
import com.thompsonfabco.spoolwarden.nav.RecordPhotoRoute
import com.thompsonfabco.spoolwarden.nav.RecordRoute
import com.thompsonfabco.spoolwarden.nav.SpoolRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.ui.app.HubNoticePage
import com.thompsonfabco.spoolwarden.ui.history.CorrectionsEntry
import com.thompsonfabco.spoolwarden.ui.history.HistoryEditEntry
import com.thompsonfabco.spoolwarden.ui.history.HistoryListEntry
import com.thompsonfabco.spoolwarden.ui.history.HistoryPhotoEntry
import com.thompsonfabco.spoolwarden.ui.history.HistoryRecordEntry
import com.thompsonfabco.spoolwarden.ui.spool.SpoolCache
import com.thompsonfabco.spoolwarden.ui.spool.toSpoolSummary

internal fun NavGraphBuilder.historyNavGraph(
    env: NavGraphEnv,
    shared: NavGraphBuilder.() -> Unit,
) {
    navigation<RecentGraph>(startDestination = RecentRoute) {
        recentListRoute(env)
        recordRoutes(env)
        shared()
    }
}

private fun NavGraphBuilder.recentListRoute(env: NavGraphEnv) {
    composable<RecentRoute> { e ->
        val a = env.api
        if (a == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        HistoryListEntry(
            env.currentApi, a,
            onOpen = { env.nav.navigate(RecordRoute(it)) },
            onOpenCorrections = { env.nav.navigate(RecentCorrectionsRoute) { launchSingleTop = true } },
            onPairAgain = env.app.router::pairAgain,
            recordDetail = { hid, embedded, onClose ->
                HistoryRecordEntry(
                    env.currentApi, a, env.online, hid, listOwner = e,
                    onBack = onClose,
                    onOpenRecord = { nextHid -> env.nav.navigate(RecordRoute(nextHid)) },
                    onEdit = { item -> env.nav.navigate(RecordEditRoute(hid, item)) },
                    onOpenPhoto = { n -> env.nav.navigate(RecordPhotoRoute(hid, n)) },
                    onOpenSpool = { json ->
                        val spool = json.toSpoolSummary()
                        SpoolCache.put(spool)
                        env.nav.navigate(SpoolRoute(spool.id))
                    },
                    onOpenCorrections = { env.nav.navigate(RecentCorrectionsRoute) { launchSingleTop = true } },
                    onPairAgain = env.app.router::pairAgain,
                    embedded = embedded,
                )
            },
            onSummary = { env.onSummary(Tab.Recent, it) },
        )
    }
    composable<RecentCorrectionsRoute> {
        val a = env.api
        if (a == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        CorrectionsEntry(
            env.currentApi, a,
            onOpenRecord = { hid -> env.nav.navigate(RecordRoute(hid)) },
            onOpenPhoto = { hid, n ->
                env.nav.navigate(RecordRoute(hid))
                env.nav.navigate(RecordPhotoRoute(hid, n))
            },
            onPairAgain = env.app.router::pairAgain,
        )
    }
}

private fun NavGraphBuilder.recordRoutes(env: NavGraphEnv) {
    composable<RecordRoute> { e ->
        val a = env.api
        if (a == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val list = remember(e) { env.nav.getBackStackEntry<RecentRoute>() }
        HistoryRecordEntry(
            env.currentApi, a, env.online, e.toRoute<RecordRoute>().hid, listOwner = list,
            onBack = { if (env.nav.currentBackStackEntry?.id == e.id) env.nav.popBackStack() },
            onOpenRecord = { hid -> env.nav.navigate(RecordRoute(hid)) { popUpTo<RecordRoute> { inclusive = true } } },
            onEdit = { item -> env.nav.navigate(RecordEditRoute(e.toRoute<RecordRoute>().hid, item)) },
            onOpenPhoto = { n -> env.nav.navigate(RecordPhotoRoute(e.toRoute<RecordRoute>().hid, n)) },
            onOpenSpool = { json ->
                val spool = json.toSpoolSummary()
                SpoolCache.put(spool)
                env.nav.navigate(SpoolRoute(spool.id))
            },
            onOpenCorrections = { env.nav.navigate(RecentCorrectionsRoute) { launchSingleTop = true } },
            onPairAgain = env.app.router::pairAgain,
        )
    }
    composable<RecordEditRoute> { e ->
        val a = env.api
        if (a == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val route = e.toRoute<RecordEditRoute>()
        val record = remember(e) { env.nav.getBackStackEntry<RecordRoute>() }
        HistoryEditEntry(
            env.currentApi, a, env.online, route.hid, route.item, recordOwner = record,
            onClose = { if (env.nav.currentBackStackEntry?.id == e.id) env.nav.popBackStack() },
            onPairAgain = env.app.router::pairAgain,
        )
    }
    composable<RecordPhotoRoute> { e ->
        val a = env.api
        if (a == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val route = e.toRoute<RecordPhotoRoute>()
        val list = remember(e) { env.nav.getBackStackEntry<RecentRoute>() }
        val record = remember(e) { env.nav.getBackStackEntry<RecordRoute>() }
        HistoryPhotoEntry(
            env.currentApi, route.hid, route.n, recordOwner = record, listOwner = list,
            onClose = { if (env.nav.currentBackStackEntry?.id == e.id) env.nav.popBackStack() },
        )
    }
}
