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
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.ui.components.StatusKind
import com.thompsonfabco.spoolwarden.ui.components.StatusLabel
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme

/** The "This phone" caption that groups the security rows kept on this phone alone, under a Security heading. */
@Composable
internal fun ThisPhoneCaption(modifier: Modifier = Modifier) {
    Text(
        stringResource(R.string.settings_app_security_this_phone), modifier, color = SpoolwardenTheme.colors.muted,
        style = MaterialTheme.typography.bodySmall,
    )
}

/** The one line and button a page keeps where a security switch used to be: they open Settings > Security. */
@Composable
internal fun SecurityPointer(line: String, onOpen: () -> Unit) {
    Column(verticalArrangement = Arrangement.spacedBy(SpoolwardenTheme.space.s2)) {
        Text(line, color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodySmall)
        SwButton(stringResource(R.string.settings_app_security_open), onOpen, Modifier.fillMaxWidth())
    }
}

/**
 * The switch row of 02-components 5.6 for a toggle that guards security: the label, the switch, the state word after it
 * ("On" is the safe position) and, with [needsLook] while it is off, the Needs a look badge; the hint under it at body size.
 */
@Composable
internal fun SecuritySwitchRow(
    label: String,
    hint: String,
    on: Boolean,
    modifier: Modifier = Modifier,
    needsLook: Boolean = false,
    onChange: (Boolean) -> Unit,
) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    Column(verticalArrangement = Arrangement.spacedBy(space.s1)) {
        Row(
            modifier.fillMaxWidth().defaultMinSize(minHeight = SpoolwardenTheme.sizes.row)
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
            if (needsLook && !on) StatusLabel(StatusKind.NeedsLook, small = true)
        }
        Text(hint, color = colors.muted, style = MaterialTheme.typography.bodyMedium)
    }
}
