package com.thompsonfabco.spoolwarden.ui.settings

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.selection.toggleable
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.data.AppSecurityPrefs
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.launch

/** The "This phone" caption that groups the security rows kept on this phone alone, under a Security heading. */
@Composable
internal fun ThisPhoneCaption(modifier: Modifier = Modifier) {
    Text(
        stringResource(R.string.settings_app_security_this_phone), modifier, color = SpoolwardenTheme.colors.muted,
        style = MaterialTheme.typography.bodySmall,
    )
}

/**
 * Settings > Updates, Security, This phone: S-15 "Look for app updates by itself" and S-16 "Use GitHub when the Hub
 * can't answer", each with what off means. Read from and written to [AppSecurityPrefs] directly (this phone only);
 * the updater reads them at its next check.
 */
@Composable
internal fun AppUpdateSecurityRows() {
    val context = LocalContext.current
    val prefs = remember(context) { AppSecurityPrefs.create(context) }
    val scope = rememberCoroutineScope()
    val check by prefs.updateCheck.collectAsStateWithLifecycle(initialValue = AppSecurityPrefs.DEFAULT_UPDATE_CHECK)
    val github by prefs.updateGitHub.collectAsStateWithLifecycle(initialValue = AppSecurityPrefs.DEFAULT_UPDATE_GITHUB)
    GroupTitle(stringResource(R.string.settings_hub_security_title))
    ThisPhoneCaption()
    AppSecuritySwitchRow(
        stringResource(R.string.settings_app_security_update_check), stringResource(R.string.settings_app_security_update_check_help),
        on = check,
    ) { on -> scope.launch { prefs.setUpdateCheck(on) } }
    AppSecuritySwitchRow(
        stringResource(R.string.settings_app_security_update_github), stringResource(R.string.settings_app_security_update_github_help),
        on = github,
    ) { on -> scope.launch { prefs.setUpdateGitHub(on) } }
}

/** The switch row of 02-components 5.6: the label, the switch, the state word; the hint under it at body size. */
@Composable
private fun AppSecuritySwitchRow(label: String, hint: String, on: Boolean, onChange: (Boolean) -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    Column(verticalArrangement = Arrangement.spacedBy(space.s1)) {
        Row(
            Modifier.fillMaxWidth().defaultMinSize(minHeight = SpoolwardenTheme.sizes.row)
                .toggleable(value = on, role = Role.Switch, onValueChange = onChange),
            horizontalArrangement = Arrangement.spacedBy(space.s3),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(label, Modifier.weight(1f), style = MaterialTheme.typography.bodyLarge)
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
        Text(hint, color = colors.muted, style = MaterialTheme.typography.bodyMedium)
    }
}
