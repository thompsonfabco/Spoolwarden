package com.thompsonfabco.filamentkit.ui.app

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
import com.thompsonfabco.filamentkit.BuildConfig
import com.thompsonfabco.filamentkit.DemoNoticeBanner
import com.thompsonfabco.filamentkit.R
import com.thompsonfabco.filamentkit.data.ServerConfig
import com.thompsonfabco.filamentkit.nav.HomeRoute
import com.thompsonfabco.filamentkit.nav.HubState
import com.thompsonfabco.filamentkit.nav.PairCertificateRoute
import com.thompsonfabco.filamentkit.nav.PairNetworkAccessRoute
import com.thompsonfabco.filamentkit.nav.PairRoute
import com.thompsonfabco.filamentkit.nav.PairScanRoute
import com.thompsonfabco.filamentkit.nav.SpoolsScanRoute
import com.thompsonfabco.filamentkit.nav.Tab
import com.thompsonfabco.filamentkit.nav.isTabRoot
import com.thompsonfabco.filamentkit.nav.selectTab
import com.thompsonfabco.filamentkit.nav.showsBackArrow
import com.thompsonfabco.filamentkit.net.Api
import com.thompsonfabco.filamentkit.net.HubAnswer
import com.thompsonfabco.filamentkit.net.ServerInfo
import com.thompsonfabco.filamentkit.session.AppViewModel
import com.thompsonfabco.filamentkit.ui.alerts.alertsPlaceTitle
import com.thompsonfabco.filamentkit.ui.app.nav.NavGraphEnv
import com.thompsonfabco.filamentkit.ui.components.AppearanceMenu
import com.thompsonfabco.filamentkit.ui.components.PillMore
import com.thompsonfabco.filamentkit.ui.components.SectionDrill
import com.thompsonfabco.filamentkit.ui.components.SwConnectionChip
import com.thompsonfabco.filamentkit.ui.components.SwNav
import com.thompsonfabco.filamentkit.ui.components.SwPills
import com.thompsonfabco.filamentkit.ui.components.SwSectionDrill
import com.thompsonfabco.filamentkit.ui.components.SwToastHost
import com.thompsonfabco.filamentkit.ui.components.SwTopBar
import com.thompsonfabco.filamentkit.ui.components.TopBarActions
import com.thompsonfabco.filamentkit.ui.components.contentInsetSides
import com.thompsonfabco.filamentkit.ui.components.paletteMore
import com.thompsonfabco.filamentkit.ui.components.underSectionList
import com.thompsonfabco.filamentkit.ui.hub.hubPlaceTitle
import com.thompsonfabco.filamentkit.ui.pair.MismatchSource
import com.thompsonfabco.filamentkit.ui.pair.routeSource
import com.thompsonfabco.filamentkit.ui.printers.printerPlaceTitle
import com.thompsonfabco.filamentkit.ui.settings.VoiceUi
import com.thompsonfabco.filamentkit.ui.settings.icon
import com.thompsonfabco.filamentkit.ui.settings.settingsGroups
import com.thompsonfabco.filamentkit.ui.settings.titleText
import com.thompsonfabco.filamentkit.ui.settings.voicePlaceTitle
import com.thompsonfabco.filamentkit.ui.theme.Appearance
import com.thompsonfabco.filamentkit.ui.theme.LocalNavStyle
import com.thompsonfabco.filamentkit.ui.theme.NavStyle
import com.thompsonfabco.filamentkit.ui.theme.SpoolwardenTheme
import com.thompsonfabco.filamentkit.ui.theme.WindowClass
import com.thompsonfabco.filamentkit.update.UpdateUi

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
