package com.thompsonfabco.spoolwarden.ui.settings

import android.Manifest
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.core.app.NotificationManagerCompat
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.alerts.AlertsConfig
import com.thompsonfabco.spoolwarden.alerts.SwitchStep
import com.thompsonfabco.spoolwarden.alerts.switchStep
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.NeedsHubReason
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.openAppSettings
import com.thompsonfabco.spoolwarden.ui.printers.Say
import com.thompsonfabco.spoolwarden.ui.printers.resolve
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.emptyFlow
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject

/** What the Alerts group does; the app wires each to its owner. */
internal class AlertsActions(
    /** The switch, already allowed to change: turning on starts the watching service, off stops it. */
    val onSwitch: (Boolean) -> Unit = {},
    val onTest: () -> Unit = {},
    val onRecent: () -> Unit = {},
    /** Asks Android for the local network permission (API 37+). */
    val requestLocalNetwork: () -> Unit = {},
    /** Saves a partial `PATCH /api/alerts` body to the Hub. */
    val onPatchConfig: (JsonObject) -> Unit = {},
    /** Feedback sentences for a snackbar: saved or why a save failed. */
    val said: Flow<Say> = emptyFlow(),
)

/** Which help the switch is showing after a refusal. */
private enum class Help { Notifications, LocalNetwork }

/**
 * Alerts: the switch "Alerts on this phone", Send a test alert, and Recent alerts. Turning it on asks
 * for Android's notification permission (API 33+) and the local network permission; when one is refused the switch
 * stays off and the help says what to allow.
 */
@Composable
internal fun AlertsSettings(facts: AlertsFacts, actions: AlertsActions, modifier: Modifier = Modifier) {
    val space = SpoolwardenTheme.space
    val context = LocalContext.current
    val toast = LocalToast.current
    LaunchedEffect(actions.said, toast) { actions.said.collect { toast?.show(it.resolve(context)) } }
    var help by remember { mutableStateOf<Help?>(null) }
    var testSent by remember { mutableStateOf(false) }

    fun notificationsAllowed() = NotificationManagerCompat.from(context).areNotificationsEnabled()

    // The permission answer: allowed goes on to the next step; refused leaves the switch off with the help.
    fun turnOn(afterNotifications: Boolean = false, ask: () -> Unit = {}) {
        when (switchStep(notificationsAllowed(), facts.localNetworkGranted)) {
            SwitchStep.TurnOn -> {
                help = null
                actions.onSwitch(true)
            }
            SwitchStep.AskNotifications -> {
                help = Help.Notifications
                if (!afterNotifications) ask()
            }
            SwitchStep.AskLocalNetwork -> {
                help = Help.LocalNetwork
                actions.requestLocalNetwork()
            }
        }
    }
    val askNotifications = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { turnOn(afterNotifications = true) }
    val ask: () -> Unit = {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) askNotifications.launch(Manifest.permission.POST_NOTIFICATIONS)
    }

    SettingsPage(modifier) {
        if (!facts.available) NoticeCard(NoticeKind.Info, stringResource(R.string.alerts_unavailable))
        SettingsPanel {
            AlertsSwitchRow(
                on = facts.on,
                onChange = { on ->
                    testSent = false
                    if (on) turnOn(ask = ask) else {
                        help = null
                        actions.onSwitch(false)
                    }
                },
            )
            val shown = help
            if (shown != null && !facts.on) {
                when (shown) {
                    Help.Notifications -> NoticeCard(
                        NoticeKind.Warn, stringResource(R.string.settings_alerts_denied_help),
                        actions = listOf(SwAction(stringResource(R.string.common_open_app_settings)) { context.openAppSettings() }),
                    )
                    Help.LocalNetwork -> NoticeCard(NoticeKind.Warn, stringResource(R.string.settings_alerts_local_network_help))
                }
            }
        }
        Column(verticalArrangement = Arrangement.spacedBy(space.s2)) {
            SwButton(
                stringResource(R.string.settings_alerts_test),
                { testSent = true; actions.onTest() },
                Modifier.fillMaxWidth(), enabled = facts.on,
            )
            if (!facts.on) {
                Text(
                    stringResource(R.string.settings_alerts_on),
                    color = SpoolwardenTheme.colors.muted,
                    style = MaterialTheme.typography.bodySmall,
                )
            }
            if (testSent) {
                Text(
                    stringResource(R.string.settings_alerts_sent),
                    Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                    color = SpoolwardenTheme.colors.muted,
                    style = MaterialTheme.typography.bodySmall,
                )
            }
        }
        SwButton(stringResource(R.string.settings_alerts_recent), actions.onRecent, Modifier.fillMaxWidth())
        if (facts.available && facts.config != null) {
            HubAlertRulesSection(
                config = facts.config,
                enabled = !facts.offline,
                revision = facts.revision,
                onPatchConfig = actions.onPatchConfig,
            )
        }
    }
}

@Composable
private fun HubAlertRulesSection(
    config: AlertsConfig,
    enabled: Boolean,
    revision: Int,
    onPatchConfig: (JsonObject) -> Unit,
) {
    val space = SpoolwardenTheme.space
    GroupTitle(stringResource(R.string.alerts_rules_title))
    Text(stringResource(R.string.alerts_rules_hint), color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodyMedium)
    if (!enabled) NeedsHubReason()
    SettingsPanel {
        for (type in config.types) {
            HubAlertSwitchRow(
                label = type.title.ifBlank { type.key },
                on = type.on,
                enabled = enabled,
            ) { on ->
                onPatchConfig(buildJsonObject { put("types", buildJsonObject { put(type.key, JsonPrimitive(on)) }) })
            }
            if (type.key == "running_low") {
                HubAlertSwitchRow(
                    label = stringResource(R.string.alerts_last_spool_only),
                    on = config.lastSpoolOnly,
                    enabled = enabled,
                    modifier = Modifier.padding(start = space.s4),
                ) { on ->
                    onPatchConfig(buildJsonObject { put("last_spool_only", JsonPrimitive(on)) })
                }
            }
        }
        SettingsDivider()
        ThresholdField(stringResource(R.string.alerts_running_low_g), config.runningLowG, revision, enabled, min = LOW_G_MIN, max = LOW_G_MAX) { n ->
            onPatchConfig(buildJsonObject { put("running_low_g", JsonPrimitive(n)) })
        }
        ThresholdField(stringResource(R.string.alerts_storage_warn_pct), config.storageWarnPercent, revision, enabled, min = PCT_WARN_MIN, max = PCT_WARN_MAX) { n ->
            onPatchConfig(buildJsonObject { put("storage_warn_percent", JsonPrimitive(n)) })
        }
        ThresholdField(stringResource(R.string.alerts_storage_bad_pct), config.storageBadPercent, revision, enabled, min = PCT_BAD_MIN, max = PCT_BAD_MAX) { n ->
            onPatchConfig(buildJsonObject { put("storage_bad_percent", JsonPrimitive(n)) })
        }
        ThresholdField(stringResource(R.string.alerts_humidity_high_pct), config.humidityHighPct, revision, enabled, min = HUMIDITY_MIN, max = HUMIDITY_MAX) { n ->
            onPatchConfig(buildJsonObject { put("humidity_high_pct", JsonPrimitive(n)) })
        }
    }
}

@Composable
private fun HubAlertSwitchRow(
    label: String,
    on: Boolean,
    enabled: Boolean,
    modifier: Modifier = Modifier,
    onChange: (Boolean) -> Unit,
) {
    val colors = SpoolwardenTheme.colors
    Row(
        modifier.fillMaxWidth().defaultMinSize(minHeight = SpoolwardenTheme.sizes.row)
            .toggleable(value = on, enabled = enabled, role = Role.Switch, onValueChange = onChange),
        horizontalArrangement = Arrangement.spacedBy(SpoolwardenTheme.space.s3),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(label, Modifier.weight(1f), style = MaterialTheme.typography.bodyLarge)
        Switch(
            checked = on, onCheckedChange = null, enabled = enabled,
            colors = SwitchDefaults.colors(
                checkedTrackColor = colors.accentText, checkedThumbColor = colors.surface, checkedBorderColor = colors.accentText,
                uncheckedTrackColor = colors.surface3, uncheckedThumbColor = colors.muted, uncheckedBorderColor = colors.borderStrong,
            ),
        )
        Text(
            stringResource(if (on) R.string.settings_hub_check_on else R.string.settings_hub_check_off),
            color = if (on) colors.accentText else colors.muted, style = SpoolwardenTheme.type.dataSmall,
        )
    }
}

/** A whole-number field of the alert limits; it is checked when it loses focus (not when it is first drawn, unfocused). */
@Composable
internal fun ThresholdField(
    label: String,
    value: Int?,
    revision: Int,
    enabled: Boolean,
    min: Int,
    max: Int,
    onCommit: (Int) -> Unit,
) {
    val context = LocalContext.current
    var text by remember(value, revision) { mutableStateOf(value?.toString().orEmpty()) }
    var error by remember(value, revision) { mutableStateOf<String?>(null) }
    // the focus callback also runs for the first, unfocused composition; only a field that had focus is committed on leaving it.
    // Not keyed on value: Done commits and changes value while the field keeps focus, and no new focus event follows.
    var hadFocus by remember { mutableStateOf(false) }
    fun commit(showError: Boolean = true) {
        val parsed = text.trim().toIntOrNull()
        if (parsed == null || parsed !in min..max) {
            if (showError) error = context.getString(R.string.alerts_error_whole, min.toString(), max.toString())
        } else {
            error = null
            if (parsed != value) onCommit(parsed)
        }
    }
    val latestCommit by rememberUpdatedState { commit(showError = false) }
    DisposableEffect(value, revision) {
        onDispose { latestCommit() }
    }
    OutlinedTextField(
        value = text,
        onValueChange = {
            text = it.filter(Char::isDigit)
            error = null
        },
        label = { Text(label) },
        isError = error != null,
        supportingText = error?.let { msg -> { Text(msg) } },
        singleLine = true,
        enabled = enabled,
        textStyle = SpoolwardenTheme.type.input,
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number, imeAction = ImeAction.Done),
        keyboardActions = KeyboardActions(onDone = { commit() }),
        modifier = Modifier.fillMaxWidth().onFocusChanged {
            if (it.isFocused) hadFocus = true else if (hadFocus) { hadFocus = false; commit() }
        },
    )
}

/** The switch row of 02-components 5.6: the label, the switch, the state word; the hint under it at body size. */
@Composable
private fun AlertsSwitchRow(on: Boolean, onChange: (Boolean) -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    Column(verticalArrangement = Arrangement.spacedBy(space.s1)) {
        Row(
            Modifier.fillMaxWidth().defaultMinSize(minHeight = SpoolwardenTheme.sizes.row)
                .toggleable(value = on, role = Role.Switch, onValueChange = onChange),
            horizontalArrangement = Arrangement.spacedBy(space.s3),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(stringResource(R.string.settings_alerts_switch), Modifier.weight(1f), style = MaterialTheme.typography.bodyLarge)
            Switch(
                checked = on, onCheckedChange = null,
                colors = SwitchDefaults.colors(
                    checkedTrackColor = colors.accentText, checkedThumbColor = colors.surface, checkedBorderColor = colors.accentText,
                    uncheckedTrackColor = colors.surface3, uncheckedThumbColor = colors.muted, uncheckedBorderColor = colors.borderStrong,
                ),
            )
            Text(
                stringResource(if (on) R.string.settings_hub_check_on else R.string.settings_hub_check_off),
                color = if (on) colors.accentText else colors.muted, style = SpoolwardenTheme.type.dataSmall,
            )
        }
        Text(stringResource(R.string.settings_alerts_phone_hint), color = colors.muted, style = MaterialTheme.typography.bodyMedium)
    }
}

private const val LOW_G_MIN = 10
private const val LOW_G_MAX = 2000
private const val PCT_WARN_MIN = 1
private const val PCT_WARN_MAX = 99
private const val PCT_BAD_MIN = 2
private const val PCT_BAD_MAX = 100
private const val HUMIDITY_MIN = 10
private const val HUMIDITY_MAX = 95
