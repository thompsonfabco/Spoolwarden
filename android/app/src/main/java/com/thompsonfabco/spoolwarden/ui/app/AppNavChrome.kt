package com.thompsonfabco.spoolwarden.ui.app

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.only
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Scaffold
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.TopAppBarScrollBehavior
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.nestedscroll.nestedScroll
import androidx.compose.ui.res.stringResource
import androidx.navigation.NavBackStackEntry
import androidx.navigation.NavDestination
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.NavHostController
import androidx.navigation.toRoute
import com.thompsonfabco.spoolwarden.BuildConfig
import com.thompsonfabco.spoolwarden.DemoNoticeBanner
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.nav.HomeRoute
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.nav.PairCertificateRoute
import com.thompsonfabco.spoolwarden.nav.PairNetworkAccessRoute
import com.thompsonfabco.spoolwarden.nav.PairRoute
import com.thompsonfabco.spoolwarden.nav.PairScanRoute
import com.thompsonfabco.spoolwarden.nav.SpoolsScanRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.nav.isTabRoot
import com.thompsonfabco.spoolwarden.nav.selectTab
import com.thompsonfabco.spoolwarden.nav.showsBackArrow
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.HubAnswer
import com.thompsonfabco.spoolwarden.net.ServerInfo
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.ui.alerts.alertsPlaceTitle
import com.thompsonfabco.spoolwarden.ui.app.nav.NavGraphEnv
import com.thompsonfabco.spoolwarden.ui.components.AppearanceMenu
import com.thompsonfabco.spoolwarden.ui.components.PillMore
import com.thompsonfabco.spoolwarden.ui.components.SectionDrill
import com.thompsonfabco.spoolwarden.ui.components.SwConnectionChip
import com.thompsonfabco.spoolwarden.ui.components.SwNav
import com.thompsonfabco.spoolwarden.ui.components.SwPills
import com.thompsonfabco.spoolwarden.ui.components.SwSectionDrill
import com.thompsonfabco.spoolwarden.ui.components.SwToastHost
import com.thompsonfabco.spoolwarden.ui.components.SwTopBar
import com.thompsonfabco.spoolwarden.ui.components.TopBarActions
import com.thompsonfabco.spoolwarden.ui.components.contentInsetSides
import com.thompsonfabco.spoolwarden.ui.components.paletteMore
import com.thompsonfabco.spoolwarden.ui.components.underSectionList
import com.thompsonfabco.spoolwarden.ui.hub.hubPlaceTitle
import com.thompsonfabco.spoolwarden.ui.pair.MismatchSource
import com.thompsonfabco.spoolwarden.ui.pair.routeSource
import com.thompsonfabco.spoolwarden.ui.printers.printerPlaceTitle
import com.thompsonfabco.spoolwarden.ui.settings.VoiceUi
import com.thompsonfabco.spoolwarden.ui.settings.icon
import com.thompsonfabco.spoolwarden.ui.settings.settingsGroups
import com.thompsonfabco.spoolwarden.ui.settings.titleText
import com.thompsonfabco.spoolwarden.ui.settings.voicePlaceTitle
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.LocalNavStyle
import com.thompsonfabco.spoolwarden.ui.theme.NavStyle
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import com.thompsonfabco.spoolwarden.ui.theme.WindowClass
import com.thompsonfabco.spoolwarden.update.UpdateUi

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
internal fun AppScaffoldShell(
    env: NavGraphEnv,
    paired: Boolean,
    entry: NavBackStackEntry?,
    destination: NavDestination?,
    tab: Tab,
    inPairing: Boolean,
    settingsOverPairing: Boolean,
    navVisible: Boolean,
    drill: SectionDrill,
    drillActive: Boolean,
    listNav: Boolean,
    sectionSummaries: Map<Tab, String>,
    topBarActions: TopBarActions,
    onBack: () -> Unit,
    onOpenSheet: () -> Unit,
    navHost: @Composable (Modifier) -> Unit,
) {
    val phone = SpoolwardenTheme.window == WindowClass.Phone
    val atTabRoot = destination.isTabRoot()
    val sectionPage = drill.showsPage(drillActive, atTabRoot)
    val drilledIn = drill.drilledIn(drillActive, atTabRoot)
    val scroll = TopAppBarDefaults.pinnedScrollBehavior()
    val pairingOverMain = remember(entry) { env.nav.previousBackStackEntry != null }
    val atPairStart = destination?.hasRoute(PairRoute::class) == true || destination?.hasRoute(PairNetworkAccessRoute::class) == true
    val showBack = showsBackArrow(atTabRoot, inPairing, pairingOverMain, atPairStart) || settingsOverPairing || drilledIn
    val scanning = destination?.hasRoute(PairScanRoute::class) == true || destination?.hasRoute(SpoolsScanRoute::class) == true
    val storedCertificate = destination?.hasRoute(PairCertificateRoute::class) == true &&
        entry?.toRoute<PairCertificateRoute>()?.source == MismatchSource.STORED.routeSource()

    SwNav(selected = tab, visible = navVisible, onSelect = env.tabTapped, summaries = sectionSummaries, settingsUpdate = env.update.available != null) {
        AddFlowToastEffects(env.app, env.nav, env.toast, env.context)
        Scaffold(
            modifier = Modifier.nestedScroll(scroll.nestedScrollConnection),
            topBar = {
                AppTopBarChrome(
                    env.nav, env.app, destination, entry, tab, scanning, sectionPage, showBack, inPairing, settingsOverPairing,
                    navVisible, storedCertificate, env.config, env.shown, env.appearance, env.info, env.hubUi.hub, env.api,
                    env.update, env.voiceUi, scroll, topBarActions, onBack, onOpenSheet, env.tabTapped,
                )
            },
            snackbarHost = { SwToastHost(env.toast) },
            containerColor = SpoolwardenTheme.colors.bg,
            contentWindowInsets = if (scanning) WindowInsets(0) else WindowInsets.safeDrawing.only(contentInsetSides(navVisible, phone, LocalNavStyle.current == NavStyle.Pills, listNav)),
        ) { padding ->
            navHost(Modifier.padding(padding).underSectionList(sectionPage))
            SwSectionDrill(drill, drillActive, atTabRoot, tab, env.tabTapped, modifier = Modifier.padding(padding), settingsUpdate = env.update.available != null)
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun AppTopBarChrome(
    nav: NavHostController,
    app: AppViewModel,
    destination: NavDestination?,
    entry: NavBackStackEntry?,
    tab: Tab,
    scanning: Boolean,
    sectionPage: Boolean,
    showBack: Boolean,
    inPairing: Boolean,
    settingsOverPairing: Boolean,
    navVisible: Boolean,
    storedCertificate: Boolean,
    config: ServerConfig?,
    shown: HubState,
    appearance: Appearance,
    info: ServerInfo?,
    hub: HubAnswer?,
    api: Api?,
    update: UpdateUi,
    voiceUi: VoiceUi,
    scroll: TopAppBarScrollBehavior,
    topBarActions: TopBarActions,
    onBack: () -> Unit,
    onOpenSheet: () -> Unit,
    onTabTapped: (Tab) -> Unit,
) {
    Column {
        if (!scanning) SwTopBar(
            title = if (sectionPage) stringResource(R.string.nav_label)
            else printerPlaceTitle(destination, entry) ?: alertsPlaceTitle(destination) ?: hubPlaceTitle(destination)
                ?: voicePlaceTitle(destination) ?: placeTitle(destination, entry, storedCertificate),
            subtitle = if (destination?.hasRoute(HomeRoute::class) == true && !sectionPage) {
                config?.name?.takeIf { it.isNotBlank() }
            } else null,
            onBack = if (showBack) onBack else null,
            scrollBehavior = scroll,
        ) {
            if (!inPairing && !settingsOverPairing) SwConnectionChip(shown, onClick = onOpenSheet)
            AppearanceMenu(appearance, app::setAppearance)
            if (!sectionPage) topBarActions.content?.invoke(this)
        }
        DemoNoticeBanner(info, hub, config, inPairing, settingsOverPairing, scanning, api)
        SwPills(
            tab, navVisible && !scanning, onTabTapped, settingsUpdate = update.available != null,
            more = paletteMore(
                tab, stringResource(Tab.Settings.label),
                settingsGroups(BuildConfig.DEBUG, voiceUi.shown).map { group ->
                    val route = group.route()
                    PillMore(
                        group.titleText(), group.icon, destination?.hasRoute(route::class) == true,
                        section = stringResource(Tab.Settings.label),
                    ) {
                        if (destination?.hasRoute(route::class) != true) {
                            nav.selectTab(Tab.Settings)
                            nav.navigate(route) { launchSingleTop = true }
                        }
                    }
                },
                onSettings = { onTabTapped(Tab.Settings) },
            ),
        )
    }
}
