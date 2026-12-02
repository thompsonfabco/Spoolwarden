package com.thompsonfabco.filamentkit.ui.app.nav

import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.compose.navigation
import com.thompsonfabco.filamentkit.BuildConfig
import com.thompsonfabco.filamentkit.R
import com.thompsonfabco.filamentkit.nav.PairAddressRoute
import com.thompsonfabco.filamentkit.nav.PairCertificateRoute
import com.thompsonfabco.filamentkit.nav.PairCodeRoute
import com.thompsonfabco.filamentkit.nav.PairFingerprintRoute
import com.thompsonfabco.filamentkit.nav.PairGraph
import com.thompsonfabco.filamentkit.nav.PairNetworkAccessRoute
import com.thompsonfabco.filamentkit.nav.PairRoute
import com.thompsonfabco.filamentkit.nav.PairScanRoute
import com.thompsonfabco.filamentkit.session.PairNotice
import com.thompsonfabco.filamentkit.session.canTrust
import com.thompsonfabco.filamentkit.session.isPaired
import com.thompsonfabco.filamentkit.ui.components.LocalToast
import com.thompsonfabco.filamentkit.ui.pair.PairAddressScreen
import com.thompsonfabco.filamentkit.ui.pair.PairCertificateScreen
import com.thompsonfabco.filamentkit.ui.pair.PairCodeScreen
import com.thompsonfabco.filamentkit.ui.pair.PairFingerprintScreen
import com.thompsonfabco.filamentkit.ui.pair.PairNetworkAccessScreen
import com.thompsonfabco.filamentkit.ui.pair.PairStartScreen
import com.thompsonfabco.filamentkit.ui.pair.PairTopBarOverflow
import com.thompsonfabco.filamentkit.ui.pair.QrScanner
import com.thompsonfabco.filamentkit.ui.pair.pairViewModel
import kotlinx.coroutines.flow.flowOf

internal fun NavGraphBuilder.authNavGraph(env: NavGraphEnv) {
    navigation<PairGraph>(startDestination = PairRoute) {
        composable<PairRoute> {
            PairTopBarOverflow(onSettings = env.openSettingsOverPairing)
            val pairVm = pairViewModel(remember(it) { env.nav.getBackStackEntry<PairGraph>() }, env.app.settings)
            val ui by pairVm.state.collectAsStateWithLifecycle()
            val servers = remember(env.localNetwork.granted) {
                if (env.localNetwork.granted) env.app.discovery.servers() else flowOf(emptyList())
            }
            val discovered by servers.collectAsStateWithLifecycle(emptyList())
            PairStartScreen(
                ui = ui,
                discovered = discovered,
                appVersion = BuildConfig.VERSION_NAME,
                onScan = { env.nav.navigate(PairScanRoute) },
                onPick = { pairVm.connectDiscovered(it.host, it.port) },
                onEnterAddress = { pairVm.startManual() },
                unpairedBanner = env.notice is PairNotice.Unpaired || (env.config != null && !env.config.isPaired()),
                access = env.localNetwork,
            )
        }
        composable<PairNetworkAccessRoute> {
            PairTopBarOverflow(onSettings = env.openSettingsOverPairing)
            PairNetworkAccessScreen(env.localNetwork, BuildConfig.VERSION_NAME)
        }
        composable<PairScanRoute> {
            val pairVm = pairViewModel(remember(it) { env.nav.getBackStackEntry<PairGraph>() }, env.app.settings)
            val leave = { env.nav.currentDestination?.hasRoute(PairScanRoute::class) == true && env.nav.popBackStack() }
            QrScanner(
                onResult = { text -> if (leave()) pairVm.onQrScanned(text) },
                onClose = { leave() },
                onEnterAddress = { if (leave()) pairVm.startManual() },
            )
        }
        composable<PairAddressRoute> {
            PairTopBarOverflow(onSettings = env.openSettingsOverPairing)
            val pairVm = pairViewModel(remember(it) { env.nav.getBackStackEntry<PairGraph>() }, env.app.settings)
            val ui by pairVm.state.collectAsStateWithLifecycle()
            PairAddressScreen(ui, pairVm::submitAddress, pairVm::back, env.localNetwork)
        }
        composable<PairFingerprintRoute> {
            PairTopBarOverflow(onSettings = env.openSettingsOverPairing)
            val pairVm = pairViewModel(remember(it) { env.nav.getBackStackEntry<PairGraph>() }, env.app.settings)
            val ui by pairVm.state.collectAsStateWithLifecycle()
            PairFingerprintScreen(ui, pairVm::confirmFingerprint, pairVm::rejectFingerprint, pairVm::back)
        }
        composable<PairCodeRoute> {
            PairTopBarOverflow(onSettings = env.openSettingsOverPairing)
            val pairVm = pairViewModel(remember(it) { env.nav.getBackStackEntry<PairGraph>() }, env.app.settings)
            val ui by pairVm.state.collectAsStateWithLifecycle()
            PairCodeScreen(ui, pairVm::submitCode, pairVm::back, env.localNetwork)
        }
        pairCertificateRoute(env)
    }
}

private fun NavGraphBuilder.pairCertificateRoute(env: NavGraphEnv) {
    composable<PairCertificateRoute> {
        PairTopBarOverflow(onSettings = env.openSettingsOverPairing)
        val pairVm = pairViewModel(remember(it) { env.nav.getBackStackEntry<PairGraph>() }, env.app.settings)
        val ui by pairVm.state.collectAsStateWithLifecycle()
        val trustFailed by env.app.trustFailed.collectAsStateWithLifecycle()
        val toast = LocalToast.current
        LaunchedEffect(ui.mismatch) { env.app.clearTrustFailed() }
        LaunchedEffect(trustFailed) {
            if (trustFailed) {
                toast?.show(env.context.getString(R.string.pair_cert_trust_failed))
            }
        }
        ui.mismatch?.let { m ->
            PairCertificateScreen(
                mismatch = m,
                canTrust = env.config.canTrust(m.expected),
                onTrust = { env.app.trustCertificate(m.expected, m.actual) { env.finishPairing(true) } },
                onPairAgain = pairVm::pairAgain,
                onBack = pairVm::back,
            )
        }
    }
}
