package com.thompsonfabco.spoolwarden.ui.app.nav

import androidx.compose.runtime.Composable
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.compose.navigation
import com.thompsonfabco.spoolwarden.BuildConfig
import com.thompsonfabco.spoolwarden.alerts.AlertTarget
import com.thompsonfabco.spoolwarden.alerts.SettingsAlertsRoute
import com.thompsonfabco.spoolwarden.nav.LicencesRoute
import com.thompsonfabco.spoolwarden.nav.SettingsAppearanceRoute
import com.thompsonfabco.spoolwarden.nav.SettingsDeveloperRoute
import com.thompsonfabco.spoolwarden.nav.SettingsGraph
import com.thompsonfabco.spoolwarden.nav.SettingsHubRoute
import com.thompsonfabco.spoolwarden.nav.SettingsRoute
import com.thompsonfabco.spoolwarden.nav.SettingsSecurityRoute
import com.thompsonfabco.spoolwarden.nav.SettingsUpdatesRoute
import com.thompsonfabco.spoolwarden.nav.hubAddress
import com.thompsonfabco.spoolwarden.tags.TagEvents
import com.thompsonfabco.spoolwarden.ui.app.route
import com.thompsonfabco.spoolwarden.ui.settings.AlertsActions
import com.thompsonfabco.spoolwarden.ui.settings.AlertsFacts
import com.thompsonfabco.spoolwarden.ui.settings.HubPage
import com.thompsonfabco.spoolwarden.ui.settings.HubSecuritySource
import com.thompsonfabco.spoolwarden.ui.settings.SettingsActions
import com.thompsonfabco.spoolwarden.ui.settings.SettingsFacts
import com.thompsonfabco.spoolwarden.ui.settings.SettingsGroup
import com.thompsonfabco.spoolwarden.ui.settings.SettingsGroupPage
import com.thompsonfabco.spoolwarden.ui.settings.SettingsHub
import com.thompsonfabco.spoolwarden.ui.settings.SettingsScreen
import com.thompsonfabco.spoolwarden.ui.settings.SettingsVoiceRoute
import com.thompsonfabco.spoolwarden.ui.settings.UpdateActions
import com.thompsonfabco.spoolwarden.ui.settings.VoiceActions

internal fun NavGraphBuilder.settingsNavGraph(
    env: NavGraphEnv,
    shared: NavGraphBuilder.() -> Unit,
) {
    navigation<SettingsGraph>(startDestination = SettingsRoute) {
        val settingsFacts = buildSettingsFacts(env)
        val settingsActions = buildSettingsActions(env)
        // for the two places that draw Hub connection: a Forget's state is collected where the page is drawn
        @Composable
        fun hubFacts() = buildSettingsFacts(
            env,
            forgetting = env.app.forgetting.collectAsStateWithLifecycle().value,
            forgetFailed = env.app.forgetFailed.collectAsStateWithLifecycle().value,
        )
        composable<SettingsRoute> {
            val facts = hubFacts()
            SettingsScreen(
                facts = facts,
                onOpen = { group -> env.nav.navigate(group.route()) },
                detail = { group -> SettingsGroupPage(group, facts, settingsActions) },
            )
        }
        composable<SettingsAppearanceRoute> { SettingsGroupPage(SettingsGroup.Appearance, settingsFacts, settingsActions) }
        composable<SettingsHubRoute> { SettingsGroupPage(SettingsGroup.Hub, hubFacts(), settingsActions) }
        composable<SettingsSecurityRoute> { SettingsGroupPage(SettingsGroup.Security, settingsFacts, settingsActions) }
        composable<SettingsAlertsRoute> { SettingsGroupPage(SettingsGroup.Alerts, settingsFacts, settingsActions) }
        composable<SettingsVoiceRoute> { SettingsGroupPage(SettingsGroup.Voice, settingsFacts, settingsActions) }
        composable<SettingsUpdatesRoute> { SettingsGroupPage(SettingsGroup.Updates, settingsFacts, settingsActions) }
        composable<LicencesRoute> { SettingsGroupPage(SettingsGroup.Licences, settingsFacts, settingsActions) }
        composable<SettingsDeveloperRoute> { SettingsGroupPage(SettingsGroup.Developer, settingsFacts, settingsActions) }
        shared()
    }
}

private fun buildSettingsFacts(env: NavGraphEnv, forgetting: Boolean = false, forgetFailed: Boolean = false): SettingsFacts {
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
        skipFingerprintCheck = env.skipFingerprintCheck,
        forgetting = forgetting,
        forgetFailed = forgetFailed,
    )
}

private fun buildSettingsActions(env: NavGraphEnv): SettingsActions = SettingsActions(
    onAppearance = env.app::setAppearance,
    onLook = env.app::setLook,
    skipFingerprintCheck = env.skipFingerprintCheck,
    onSkipFingerprintCheck = env.app::setSkipFingerprintCheck,
    onPairAgain = env.app.router::pairAgain,
    onForget = env.app::forget,
    setupUrl = { HubPage.url(env.app.session.baseUrl()) },
    onOpenHubGlance = env.openHubGlance,
    onOpenSecurity = { env.nav.navigate(SettingsGroup.Security.route()) { launchSingleTop = true } },
    hubSecurity = HubSecuritySource(env.app.session.api, env.app.session.connection, env.app.router::report),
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
