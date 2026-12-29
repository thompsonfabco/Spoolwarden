package com.thompsonfabco.spoolwarden.ui.app

import android.app.UiModeManager
import android.graphics.Color as AndroidColor
import android.os.Build
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.material3.Surface
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.navigation.NavBackStackEntry
import androidx.navigation.NavDestination
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.toRoute
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.nav.AddProfileRoute
import com.thompsonfabco.spoolwarden.nav.AddProfileTitle
import com.thompsonfabco.spoolwarden.nav.LicencesRoute
import com.thompsonfabco.spoolwarden.nav.PresetsRoute
import com.thompsonfabco.spoolwarden.nav.RecentCorrectionsRoute
import com.thompsonfabco.spoolwarden.nav.SettingsAppearanceRoute
import com.thompsonfabco.spoolwarden.nav.SettingsDeveloperRoute
import com.thompsonfabco.spoolwarden.nav.SettingsHubRoute
import com.thompsonfabco.spoolwarden.nav.SettingsSecurityRoute
import com.thompsonfabco.spoolwarden.nav.SettingsUpdatesRoute
import com.thompsonfabco.spoolwarden.nav.SpoolLoadPreviewRoute
import com.thompsonfabco.spoolwarden.nav.SpoolLoadRoute
import com.thompsonfabco.spoolwarden.nav.SpoolLoadSlotRoute
import com.thompsonfabco.spoolwarden.nav.SpoolRoute
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.nav.inAdd
import com.thompsonfabco.spoolwarden.nav.inPairing
import com.thompsonfabco.spoolwarden.nav.tab
import com.thompsonfabco.spoolwarden.nav.tagUidOf
import com.thompsonfabco.spoolwarden.session.Startup
import com.thompsonfabco.spoolwarden.ui.components.HubNotice
import com.thompsonfabco.spoolwarden.ui.components.HubNoticeKind
import com.thompsonfabco.spoolwarden.ui.spool.SpoolCache
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.BUILT_LOOKS
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import com.thompsonfabco.spoolwarden.ui.theme.lookFromWire
import com.thompsonfabco.spoolwarden.ui.theme.resolveLook
import kotlinx.coroutines.flow.Flow

/**
 * Window-level shell chrome: edge-to-edge system bars, night mode, root [AppFrame] / [LookedAppFrame]
 * theme wiring, [HubNoticePage] fallback for unpaired states, and top-bar [placeTitle] resolution.
 */

/**
 * Android draws apps edge to edge (target SDK 35+). The status and navigation bars stay transparent over the app's own
 * background, with icons that follow the app's appearance (System follows the phone).
 */
internal fun ComponentActivity.appEdgeToEdge(appearance: Appearance = Appearance.System) {
    val transparent = AndroidColor.TRANSPARENT
    val style = when (appearance) {
        Appearance.Light -> SystemBarStyle.light(transparent, transparent)
        Appearance.Dark -> SystemBarStyle.dark(transparent)
        Appearance.System -> SystemBarStyle.auto(transparent, transparent)
    }
    enableEdgeToEdge(statusBarStyle = style, navigationBarStyle = style)
}

/**
 * Tells the system the app's night mode, so the next launch's splash and window background use it (Android 12+; older
 * versions have no such call). The activity handles the resulting `uiMode` change itself and is not recreated.
 */
internal fun ComponentActivity.applyNightMode(appearance: Appearance) {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return
    getSystemService(UiModeManager::class.java).setApplicationNightMode(
        when (appearance) {
            Appearance.Light -> UiModeManager.MODE_NIGHT_NO
            Appearance.Dark -> UiModeManager.MODE_NIGHT_YES
            Appearance.System -> UiModeManager.MODE_NIGHT_AUTO
        },
    )
}

/**
 * The app's root: the theme [look] in the chosen appearance, the background fills the whole window, behind the bars
 * too. With [handleInsets] every screen is kept clear of the status bar, navigation bar, cutouts and keyboard, here
 * once; the app's shell passes false, because its top bar, bar or rail and scaffold each keep clear of them.
 */
@Composable
internal fun AppFrame(
    appearance: Appearance = Appearance.System,
    handleInsets: Boolean = true,
    look: Look = Look.Console,
    content: @Composable () -> Unit,
) {
    SpoolwardenTheme(look, appearance) {
        Surface(Modifier.fillMaxSize(), color = SpoolwardenTheme.colors.bg) {
            Box(Modifier.fillMaxSize().then(if (handleInsets) Modifier.safeDrawingPadding() else Modifier)) { content() }
        }
    }
}

/**
 * The app's root with the theme it resolves: the phone's own choice wins; without one, the Hub's default as last seen;
 * without that, Console. Both come as flows, so a choice made in Settings recomposes the theme at once. [content]
 * gets the look in use.
 */
@Composable
internal fun LookedAppFrame(
    appearance: Appearance,
    start: Startup,
    lookChoice: Flow<Look?>,
    hubLook: Flow<Look?>,
    built: List<Look> = BUILT_LOOKS,
    content: @Composable (Look) -> Unit,
) {
    val chosen by lookChoice.collectAsStateWithLifecycle(initialValue = start.look)
    val hub by hubLook.collectAsStateWithLifecycle(initialValue = start.hubLook)
    val look = resolveLook(chosen, hub, built)
    AppFrame(appearance, handleInsets = false, look = look) { content(look) }
}

/** The Hub's default theme ([wire], from `GET api/info`) is kept for the phones that have not chosen. */
@Composable
internal fun RememberHubLook(wire: String?, remember: (Look) -> Unit) {
    val hubDefaultLook = lookFromWire(wire)
    LaunchedEffect(hubDefaultLook) { hubDefaultLook?.let(remember) }
}

/** Shown instead of a screen that needs the Hub when no Hub is paired. */
@Composable
internal fun HubNoticePage(onPair: () -> Unit) {
    Column(Modifier.fillMaxSize().padding(SpoolwardenTheme.space.s4)) {
        HubNotice(HubNoticeKind.NoLongerPaired, onPair)
    }
}

/** The place the top bar names: the screen, not the product. */
@Composable
internal fun placeTitle(destination: NavDestination?, entry: NavBackStackEntry?, storedCertificate: Boolean): String {
    // the thing's name: the spool's, or the tag's
    when {
        destination?.hasRoute(SpoolRoute::class) == true -> {
            val id = entry!!.toRoute<SpoolRoute>().id
            return SpoolCache.title(id) ?: stringResource(R.string.spool_title, id.toString())
        }
        entry != null && tagUidOf(entry) != null -> return stringResource(R.string.common_tag, tagUidOf(entry).orEmpty())
    }
    return stringResource(
        when {
            destination?.hasRoute(RecentCorrectionsRoute::class) == true -> R.string.corrections_title
            destination?.hasRoute(SpoolLoadRoute::class) == true || destination?.hasRoute(SpoolLoadSlotRoute::class) == true ||
                destination?.hasRoute(SpoolLoadPreviewRoute::class) == true -> R.string.spool_load
            destination == null -> R.string.nav_home
            storedCertificate -> R.string.pair_cert_top_title
            destination.inPairing() -> R.string.pair_title
            destination.inAdd() -> R.string.home_add_title
            destination.hasRoute(AddProfileRoute::class) -> AddProfileTitle
            destination.hasRoute(PresetsRoute::class) -> R.string.nav_slicer_presets
            destination.hasRoute(LicencesRoute::class) -> R.string.settings_licences_title
            destination.hasRoute(SettingsAppearanceRoute::class) -> R.string.appearance_title
            destination.hasRoute(SettingsHubRoute::class) -> R.string.hub_sheet_title
            destination.hasRoute(SettingsSecurityRoute::class) -> R.string.settings_group_security
            destination.hasRoute(SettingsUpdatesRoute::class) -> R.string.settings_updates_title
            destination.hasRoute(SettingsDeveloperRoute::class) -> R.string.settings_developer_title
            destination.tab() == Tab.Recent -> R.string.nav_recently_added
            else -> (destination.tab() ?: Tab.Home).label
        },
    )
}
