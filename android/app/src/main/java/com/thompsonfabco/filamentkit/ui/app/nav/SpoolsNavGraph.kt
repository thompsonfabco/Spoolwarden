package com.thompsonfabco.filamentkit.ui.app.nav

import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.ui.res.stringResource
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.lifecycle.createSavedStateHandle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.compose.navigation
import com.thompsonfabco.filamentkit.EXPORT_SPOOLS_SET
import com.thompsonfabco.filamentkit.R
import com.thompsonfabco.filamentkit.nav.SpoolLoadRoute
import com.thompsonfabco.filamentkit.nav.SpoolRoute
import com.thompsonfabco.filamentkit.nav.SpoolsGraph
import com.thompsonfabco.filamentkit.nav.SpoolsRoute
import com.thompsonfabco.filamentkit.nav.SpoolsScanRoute
import com.thompsonfabco.filamentkit.net.SpoolFilter
import com.thompsonfabco.filamentkit.spoolVmKey
import com.thompsonfabco.filamentkit.ui.app.HubNoticePage
import com.thompsonfabco.filamentkit.ui.history.UndoFlow
import com.thompsonfabco.filamentkit.ui.pair.LabelLookup
import com.thompsonfabco.filamentkit.ui.pair.LabelScan
import com.thompsonfabco.filamentkit.ui.pair.QrScanner
import com.thompsonfabco.filamentkit.ui.pair.inventoryLabelRef
import com.thompsonfabco.filamentkit.ui.pair.labelSpoolNumber
import com.thompsonfabco.filamentkit.ui.pair.lookupLabelSpool
import com.thompsonfabco.filamentkit.ui.search.SearchScreen
import com.thompsonfabco.filamentkit.ui.search.SearchViewModel
import com.thompsonfabco.filamentkit.ui.spool.LabelSource
import com.thompsonfabco.filamentkit.ui.spool.SpoolBackend
import com.thompsonfabco.filamentkit.ui.spool.SpoolCache
import com.thompsonfabco.filamentkit.ui.spool.SpoolScreen
import com.thompsonfabco.filamentkit.ui.spool.SpoolViewModel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

internal fun NavGraphBuilder.spoolsNavGraph(
    env: NavGraphEnv,
    shared: NavGraphBuilder.() -> Unit,
) {
    navigation<SpoolsGraph>(startDestination = SpoolsRoute) {
        spoolsScanRoute(env)
        spoolsListRoute(env)
        shared()
    }
}

private fun NavGraphBuilder.spoolsScanRoute(env: NavGraphEnv) {
    composable<SpoolsScanRoute> {
        if (env.api == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        var notice by remember { mutableStateOf<String?>(null) }
        var rescan by remember { mutableIntStateOf(0) }
        var scanReads by remember { mutableIntStateOf(0) }
        val scanScope = rememberCoroutineScope()
        val leave = { env.nav.currentDestination?.hasRoute(SpoolsScanRoute::class) == true }
        var scannedFacts by remember { mutableStateOf<String?>(null) }
        val facts = scannedFacts
        if (facts != null) {
            val close = { scannedFacts = null; rescan++; Unit }
            AlertDialog(onDismissRequest = close, text = { Text(facts) },
                confirmButton = { TextButton(onClick = close) { Text(stringResource(R.string.common_close)) } })
            return@composable
        }
        QrScanner(
            onResult = { text ->
                val id = labelSpoolNumber(text)
                val ref = inventoryLabelRef(text)
                if ((id != null || ref != null) && leave()) scanScope.launch {
                    val read = ++scanReads
                    notice = null
                    var verified: String? = null
                    val found = lookupLabelSpool {
                        if (ref != null) {
                            val record = env.currentApi().lookupInventoryLabel(ref)
                            verified = listOfNotNull(record.id.content, record.name, record.material, record.location).joinToString(" · ")
                        } else {
                            env.currentApi().spoolById(requireNotNull(id))
                        }
                    }
                    when (found) {
                        LabelLookup.Found -> if (leave()) {
                            if (ref != null) scannedFacts = verified
                            else env.nav.navigate(SpoolRoute(requireNotNull(id))) {
                                popUpTo<SpoolsScanRoute> { inclusive = true }
                            }
                        }
                        else -> {
                            val shown = when (found) {
                                is LabelLookup.Failed -> found.text.ifBlank { env.appContext.getString(R.string.common_hub_answer_unknown) }
                                LabelLookup.CertificateChanged -> env.appContext.getString(R.string.common_cert_changed_notice)
                                else -> env.appContext.getString(R.string.label_scan_not_found)
                            }
                            notice = shown
                            delay(LabelScan.RESCAN_MS)
                            rescan++
                            delay(LabelScan.NOTICE_MS - LabelScan.RESCAN_MS)
                            if (notice == shown && scanReads == read) notice = null
                        }
                    }
                }
            },
            onClose = { if (leave()) env.nav.popBackStack() },
            label = LabelScan(notice, rescan),
        )
    }
}

private fun NavGraphBuilder.spoolsListRoute(env: NavGraphEnv) {
    composable<SpoolsRoute> {
        val a = env.api
        if (a == null) {
            HubNoticePage(env.pushPairing)
            return@composable
        }
        val searchVm: SearchViewModel = viewModel(factory = viewModelFactory {
            initializer {
                SearchViewModel(
                    loadLow = { env.currentApi().lowSpools().spools },
                    loadSpoolmanUrl = { env.currentApi().spools("", null).spoolmanUrl },
                    exportCsv = { file -> env.currentApi().exportCsv(EXPORT_SPOOLS_SET, file) },
                    loadChecked = { env.currentApi().spools("", SpoolFilter.CHECKED_OUT) },
                    returnSpool = { id -> env.currentApi().returnSpool(id) },
                    undoFlow = UndoFlow(SpoolBackend.of(env.currentApi)),
                ) { q, sealedOnly ->
                    env.currentApi().search(q, sealedOnly)
                }
            }
        })
        LaunchedEffect(env.lowRequest) {
            if (env.lowRequest > env.app.handledLowRequests) {
                env.app.handledLowRequests = env.lowRequest
                searchVm.setLowOnly(true)
            }
        }
        SearchScreen(
            vm = searchVm,
            onOpenSpool = { spool ->
                SpoolCache.put(spool)
                env.nav.navigate(SpoolRoute(spool.id))
            },
            onPairAgain = env.app.router::pairAgain,
            online = env.online,
            onScanLabel = if (env.labelRoutes) ({ env.nav.navigate(SpoolsScanRoute) { launchSingleTop = true } }) else null,
            lowCount = env.alertsUi.lowCount,
            hubKey = a,
            spoolDetail = { spool, embedded, _ ->
                val spoolVm: SpoolViewModel = viewModel(
                    key = spoolVmKey(spool.id),
                    factory = viewModelFactory {
                        initializer {
                            SpoolViewModel(
                                spool.id, SpoolBackend.of(env.currentApi), spool, null, null, createSavedStateHandle(),
                            )
                        }
                    },
                )
                SpoolScreen(
                    vm = spoolVm,
                    onLoad = { env.nav.navigate(SpoolLoadRoute(spool.id)) },
                    onPairAgain = env.app.router::pairAgain,
                    online = env.online,
                    printersOn = env.info?.printersOn != false,
                    embedded = embedded,
                    label = if (env.labelRoutes) LabelSource({ size -> env.currentApi().labelSvg(spool.id, size) }) else null,
                )
            },
        )
    }
}
