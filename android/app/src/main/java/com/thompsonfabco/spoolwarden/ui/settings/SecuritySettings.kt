package com.thompsonfabco.spoolwarden.ui.settings

import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.data.AppSecurityPrefs
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwDialog
import com.thompsonfabco.spoolwarden.ui.components.SwDialogButton
import kotlinx.coroutines.launch

/**
 * Settings > Security: this phone's switches, one for each row of [SECURITY_TABLE] the app holds, with the table's words.
 * The fingerprint check is stored as "skip", so it comes from the caller and asks before it is switched off; the two
 * update switches are read from and written to [prefs], which the updater reads at its next check. [hubPart] is what
 * stands below them: the Hub's settings ([HubSecuritySection]).
 */
@Composable
internal fun SecuritySettings(
    skipFingerprintCheck: Boolean,
    onSkipFingerprintCheck: (Boolean) -> Unit,
    modifier: Modifier = Modifier,
    prefs: AppSecurityPrefs = LocalContext.current.let { context -> remember(context) { AppSecurityPrefs.create(context) } },
    hubPart: @Composable ColumnScope.() -> Unit = {},
) {
    val scope = rememberCoroutineScope()
    val check by prefs.updateCheck.collectAsStateWithLifecycle(initialValue = AppSecurityPrefs.DEFAULT_UPDATE_CHECK)
    val github by prefs.updateGitHub.collectAsStateWithLifecycle(initialValue = AppSecurityPrefs.DEFAULT_UPDATE_GITHUB)
    var confirmSkip by remember { mutableStateOf(false) }
    val skipSwitch = remember { FocusRequester() }
    SettingsPage(modifier) {
        ThisPhoneCaption()
        SECURITY_TABLE.filter { it.app }.forEach { row ->
            val label = stringResource(row.label)
            val hint = stringResource(row.explain)
            when (row.id) {
                SecurityId.AppFingerprint -> SecuritySwitchRow(
                    label, hint, on = fingerprintCheckOn(skipFingerprintCheck),
                    modifier = Modifier.focusRequester(skipSwitch), needsLook = true,
                ) { on -> if (needsSkipConfirmation(on)) confirmSkip = true else onSkipFingerprintCheck(false) }
                SecurityId.AppUpdateCheck -> SecuritySwitchRow(label, hint, on = check) { on -> scope.launch { prefs.setUpdateCheck(on) } }
                SecurityId.AppUpdateGithub -> SecuritySwitchRow(label, hint, on = github) { on -> scope.launch { prefs.setUpdateGitHub(on) } }
                else -> Unit // SecuritySettingsTest fails for an app row that has no switch here
            }
        }
        hubPart()
    }
    if (confirmSkip) {
        val warn = SECURITY_TABLE.first { it.id == SecurityId.AppFingerprint }.warn
        SwDialog(
            title = stringResource(R.string.settings_hub_skip_title),
            onClose = { confirmSkip = false },
            confirm = SwDialogButton(
                stringResource(R.string.settings_hub_skip_confirm), { confirmSkip = false; onSkipFingerprintCheck(true) },
                kind = SwButtonKind.DestructiveFilled,
            ),
            cancel = SwAction(stringResource(R.string.common_cancel)) { confirmSkip = false },
            returnFocusTo = skipSwitch,
        ) { Text(stringResource(warn), style = MaterialTheme.typography.bodyMedium) }
    }
}
