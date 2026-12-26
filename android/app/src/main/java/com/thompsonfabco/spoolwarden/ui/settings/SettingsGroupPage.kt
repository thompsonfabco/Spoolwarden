package com.thompsonfabco.spoolwarden.ui.settings

import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look

/** What the groups of Settings can do; the app wires each to its owner (05-android-app 12). */
internal class SettingsActions(
    val onAppearance: (Appearance) -> Unit,
    val skipFingerprintCheck: Boolean,
    val onSkipFingerprintCheck: (Boolean) -> Unit,
    val onPairAgain: () -> Unit,
    val onForget: () -> Unit,
    val setupUrl: () -> String?,
    val update: UpdateActions,
    val onCheckForUpdates: () -> Unit,
    val onSimulateTag: (String) -> Unit,
    val onLook: (Look) -> Unit = {},
    val alerts: AlertsActions = AlertsActions(),
    val voice: VoiceActions = VoiceActions(),
    /** Opens the Hub at a glance screen. */
    val onOpenHubGlance: () -> Unit = {},
    /** Opens Settings > Security, from the two pages that used to hold its switches. */
    val onOpenSecurity: () -> Unit = {},
    /** Where Settings > Security reads the Hub's settings; null reads nothing. */
    val hubSecurity: HubSecuritySource? = null,
)

/** The page of one group: the route of a narrow window, and the right pane of a wide one. */
@Composable
internal fun SettingsGroupPage(group: SettingsGroup, facts: SettingsFacts, actions: SettingsActions, modifier: Modifier = Modifier) {
    when (group) {
        SettingsGroup.Appearance -> AppearanceSettings(facts.appearance, actions.onAppearance, facts.look, actions.onLook, modifier)
        SettingsGroup.Hub -> HubSettings(
            hub = facts.hub,
            state = facts.hubState,
            onOpenSecurity = actions.onOpenSecurity,
            onPairAgain = actions.onPairAgain,
            onForget = actions.onForget,
            forgetting = facts.forgetting,
            forgetFailed = facts.forgetFailed,
            setupUrl = actions.setupUrl,
            onOpenGlance = actions.onOpenHubGlance,
            modifier = modifier,
        )
        SettingsGroup.Security -> SecuritySettings(actions.skipFingerprintCheck, actions.onSkipFingerprintCheck, modifier) {
            HubSecuritySection(actions.hubSecurity, paired = facts.hub != null, setupUrl = actions.setupUrl)
        }
        SettingsGroup.Alerts -> AlertsSettings(facts.alerts, actions.alerts, modifier)
        SettingsGroup.Voice -> VoiceSettingsPage(facts.voice, actions.voice, modifier)
        SettingsGroup.Updates -> UpdatesSettings(
            appVersion = facts.appVersion,
            hubVersion = facts.hub?.version,
            update = facts.update,
            actions = actions.update,
            onCheck = actions.onCheckForUpdates,
            paired = facts.hub != null,
            onOpenSecurity = actions.onOpenSecurity,
            modifier = modifier,
        )
        SettingsGroup.Licences -> LicencesScreen(modifier)
        SettingsGroup.Developer -> if (facts.developer) DeveloperSettings(actions.onSimulateTag, modifier)
    }
}
