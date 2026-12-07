package com.thompsonfabco.spoolwarden.ui.app.nav

import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.compose.navigation
import com.thompsonfabco.spoolwarden.BuildConfig
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.nav.PairAddressRoute
import com.thompsonfabco.spoolwarden.nav.PairCertificateRoute
import com.thompsonfabco.spoolwarden.nav.PairCodeRoute
import com.thompsonfabco.spoolwarden.nav.PairFingerprintRoute
import com.thompsonfabco.spoolwarden.nav.PairGraph
import com.thompsonfabco.spoolwarden.nav.PairNetworkAccessRoute
import com.thompsonfabco.spoolwarden.nav.PairRoute
import com.thompsonfabco.spoolwarden.nav.PairScanRoute
import com.thompsonfabco.spoolwarden.session.PairNotice
import com.thompsonfabco.spoolwarden.session.canTrust
import com.thompsonfabco.spoolwarden.session.isPaired
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.pair.PairAddressScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairCertificateScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairCodeScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairFingerprintScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairNetworkAccessScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairStartScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairTopBarOverflow
import com.thompsonfabco.spoolwarden.ui.pair.QrScanner
import com.thompsonfabco.spoolwarden.ui.pair.pairViewModel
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
