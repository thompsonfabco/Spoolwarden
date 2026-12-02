package com.thompsonfabco.filamentkit.ui.app.nav

import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.compose.navigation
import com.thompsonfabco.filamentkit.BuildConfig
import com.thompsonfabco.filamentkit.alerts.AlertTarget
import com.thompsonfabco.filamentkit.alerts.SettingsAlertsRoute
import com.thompsonfabco.filamentkit.nav.LicencesRoute
import com.thompsonfabco.filamentkit.nav.PairGraph
import com.thompsonfabco.filamentkit.nav.SettingsAppearanceRoute
import com.thompsonfabco.filamentkit.nav.SettingsDeveloperRoute
import com.thompsonfabco.filamentkit.nav.SettingsGraph
import com.thompsonfabco.filamentkit.nav.SettingsHubRoute
import com.thompsonfabco.filamentkit.nav.SettingsRoute
import com.thompsonfabco.filamentkit.nav.SettingsUpdatesRoute
import com.thompsonfabco.filamentkit.nav.clearSavedStacks
import com.thompsonfabco.filamentkit.nav.hubAddress
import com.thompsonfabco.filamentkit.tags.TagEvents
import com.thompsonfabco.filamentkit.ui.app.route
import com.thompsonfabco.filamentkit.ui.settings.AlertsActions
import com.thompsonfabco.filamentkit.ui.settings.AlertsFacts
import com.thompsonfabco.filamentkit.ui.settings.HubPage
import com.thompsonfabco.filamentkit.ui.settings.SettingsActions
import com.thompsonfabco.filamentkit.ui.settings.SettingsFacts
import com.thompsonfabco.filamentkit.ui.settings.SettingsGroup
import com.thompsonfabco.filamentkit.ui.settings.SettingsGroupPage
import com.thompsonfabco.filamentkit.ui.settings.SettingsHub
import com.thompsonfabco.filamentkit.ui.settings.SettingsScreen
import com.thompsonfabco.filamentkit.ui.settings.SettingsVoiceRoute
import com.thompsonfabco.filamentkit.ui.settings.UpdateActions
import com.thompsonfabco.filamentkit.ui.settings.VoiceActions

internal fun NavGraphBuilder.settingsNavGraph(
    env: NavGraphEnv,
    shared: NavGraphBuilder.() -> Unit,
) {
    navigation<SettingsGraph>(startDestination = SettingsRoute) {
        val settingsFacts = buildSettingsFacts(env)
        val settingsActions = buildSettingsActions(env)
        composable<SettingsRoute> {
            SettingsScreen(
                facts = settingsFacts,
                onOpen = { group -> env.nav.navigate(group.route()) },
                detail = { group -> SettingsGroupPage(group, settingsFacts, settingsActions) },
            )
        }
        composable<SettingsAppearanceRoute> { SettingsGroupPage(SettingsGroup.Appearance, settingsFacts, settingsActions) }
        composable<SettingsHubRoute> { SettingsGroupPage(SettingsGroup.Hub, settingsFacts, settingsActions) }
        composable<SettingsAlertsRoute> { SettingsGroupPage(SettingsGroup.Alerts, settingsFacts, settingsActions) }
        composable<SettingsVoiceRoute> { SettingsGroupPage(SettingsGroup.Voice, settingsFacts, settingsActions) }
        composable<SettingsUpdatesRoute> { SettingsGroupPage(SettingsGroup.Updates, settingsFacts, settingsActions) }
        composable<LicencesRoute> { SettingsGroupPage(SettingsGroup.Licences, settingsFacts, settingsActions) }
        composable<SettingsDeveloperRoute> { SettingsGroupPage(SettingsGroup.Developer, settingsFacts, settingsActions) }
        shared()
    }
}

private fun buildSettingsFacts(env: NavGraphEnv): SettingsFacts {
    val connection = env.app.session.connection.value
    return SettingsFacts(
        appearance = env.appearance,
        look = env.look,
        hub = env.config?.let { SettingsHub(it.name, hubAddress(connection, it), it.fingerprint, env.info?.version) },
        hubState = env.shown,
        update = env.update,
        appVersion = BuildConfig.VERSION_NAME,
        developer = BuildConfig.DEBUG,
        alerts = AlertsFacts(
            on = env.alertsOn,
            available = env.alertsUi.available,
            localNetworkGranted = env.localNetwork.granted,
            config = env.alertsConfigUi.config,
            offline = env.alertsConfigUi.offline || !env.online,
            revision = env.alertsConfigUi.revision,
        ),
        voice = env.voiceUi,
    )
}

private fun buildSettingsActions(env: NavGraphEnv): SettingsActions = SettingsActions(
    onAppearance = env.app::setAppearance,
    onLook = env.app::setLook,
    skipFingerprintCheck = env.skipFingerprintCheck,
    onSkipFingerprintCheck = env.app::setSkipFingerprintCheck,
    onPairAgain = env.app.router::pairAgain,
    onForget = {
        env.app.forget {
            env.nav.clearSavedStacks()
            env.nav.navigate(PairGraph) {
                popUpTo(env.nav.graph.id) { inclusive = true }
                launchSingleTop = true
            }
        }
    },
    setupUrl = { HubPage.url(env.app.session.baseUrl()) },
    onOpenHubGlance = env.openHubGlance,
    update = UpdateActions(
        install = { env.app.updater.install() },
        cancel = { env.app.updater.cancel() },
        openSettings = { env.app.updater.openPermissionSettings() },
        tapToInstall = { env.app.updater.confirmInstall() },
        tryAgain = { env.app.updater.checkNow() },
    ),
    onCheckForUpdates = { env.app.updater.checkNow() },
    onSimulateTag = TagEvents::emit,
    alerts = AlertsActions(
        onSwitch = env.app::setAlertsOn,
        onTest = env.app::sendTestAlert,
        onRecent = { env.openAlertTarget(AlertTarget.AlertsList) },
        requestLocalNetwork = env.localNetwork.request,
        onPatchConfig = env.alertsConfigModel::patch,
        said = env.alertsConfigModel.said,
    ),
    voice = VoiceActions(onSave = env.app.voice::save, onTest = env.app.voice::test, said = env.app.voice.said),
)
