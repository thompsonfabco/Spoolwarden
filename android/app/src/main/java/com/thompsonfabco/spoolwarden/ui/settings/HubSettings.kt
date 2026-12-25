package com.thompsonfabco.spoolwarden.ui.settings

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.res.stringResource
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.StatusLabel
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwDialog
import com.thompsonfabco.spoolwarden.ui.components.SwDialogButton
import com.thompsonfabco.spoolwarden.ui.pair.groupFingerprint
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme

/**
 * Hub connection (05-android-app 12.3): the connection state, the Hub's fields, the Hub page, pairing again, the
 * way to the fingerprint check in Settings > Security and forgetting the Hub. [setupUrl] gives the Hub page's address at the moment it is opened (the
 * host the app reaches it on now). [onPairAgain] opens pairing; [onForget] clears the pairing, and opening it then is the navigation host's. Forget
 * waits for the Hub (up to `UNPAIR_TIMEOUT_S`): from the confirm on, its button is busy and does nothing.
 */
@Composable
internal fun HubSettings(
    hub: SettingsHub?,
    state: HubState,
    onOpenSecurity: () -> Unit,
    onPairAgain: () -> Unit,
    onForget: () -> Unit,
    setupUrl: () -> String?,
    modifier: Modifier = Modifier,
    /** Opens the Hub at a glance screen; null hides the button. */
    onOpenGlance: (() -> Unit)? = null,
    /** A Forget is running (the view model's state, so a screen made anew shows it too). */
    forgetting: Boolean = false,
    /** The last Forget could not clear the stored pairing: the Hub is still paired. */
    forgetFailed: Boolean = false,
) {
    val space = SpoolwardenTheme.space
    var confirmForget by remember { mutableStateOf(false) }
    var openProblem by remember { mutableStateOf<Int?>(null) }
    val links = LocalUriHandler.current
    val forgetButton = remember { FocusRequester() }
    SettingsPage(modifier) {
        SettingsPanel {
            if (hub == null) {
                Text(stringResource(R.string.settings_hub_none), style = MaterialTheme.typography.bodyMedium)
                SwButton(stringResource(R.string.settings_hub_pair), onPairAgain, Modifier.fillMaxWidth(), kind = SwButtonKind.Main)
            } else {
                val badge = state.badge
                if (badge != null) StatusLabel(badge) else Text(stringResource(R.string.common_checking))
                FieldRow(stringResource(R.string.settings_hub_field_hub), hub.name)
                FieldRow(stringResource(R.string.settings_hub_field_address), hub.address, mono = true)
                FieldRow(
                    stringResource(R.string.settings_hub_field_fingerprint), groupFingerprint(hub.fingerprint),
                    mono = true, selectable = true,
                )
                hub.version?.let { FieldRow(stringResource(R.string.settings_hub_field_version), it, mono = true) }
            }
        }
        if (hub != null) {
            Column(verticalArrangement = Arrangement.spacedBy(space.s2)) {
                SwButton(stringResource(R.string.common_open_hub_page), {
                    val url = setupUrl()
                    openProblem = when {
                        url == null -> R.string.settings_hub_page_error_address
                        runCatching { links.openUri(url) }.isSuccess -> null
                        else -> R.string.settings_hub_page_error_browser
                    }
                }, Modifier.fillMaxWidth())
                Text(
                    stringResource(R.string.settings_hub_page_line), color = SpoolwardenTheme.colors.muted,
                    style = MaterialTheme.typography.bodySmall,
                )
                openProblem?.let { NoticeCard(NoticeKind.Bad, stringResource(it)) }
            }
            if (onOpenGlance != null) SwButton(stringResource(R.string.hub_glance_open), onOpenGlance, Modifier.fillMaxWidth())
            // off during a Forget: a pairing made in that wait would be cleared
            SwButton(stringResource(R.string.common_pair_again), onPairAgain, Modifier.fillMaxWidth(), enabled = !forgetting)
        }
        SecurityPointer(stringResource(R.string.settings_app_security_moved_check), onOpenSecurity)
        if (hub != null) {
            SettingsDivider()
            SwButton(
                stringResource(R.string.settings_hub_forget), { confirmForget = true },
                Modifier.fillMaxWidth().focusRequester(forgetButton), kind = SwButtonKind.Destructive, busy = forgetting,
            )
            if (forgetFailed) NoticeCard(NoticeKind.Bad, stringResource(R.string.settings_hub_forget_failed))
        }
    }
    if (confirmForget && hub != null) {
        SwDialog(
            title = stringResource(R.string.settings_hub_forget_title, hub.name),
            onClose = { confirmForget = false },
            confirm = SwDialogButton(
                stringResource(R.string.common_forget), { confirmForget = false; onForget() }, kind = SwButtonKind.DestructiveFilled,
            ),
            cancel = SwAction(stringResource(R.string.common_cancel)) { confirmForget = false },
            returnFocusTo = forgetButton,
        ) { Text(stringResource(R.string.settings_hub_forget_body), style = MaterialTheme.typography.bodyMedium) }
    }
}
