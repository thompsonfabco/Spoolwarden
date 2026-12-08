package com.thompsonfabco.spoolwarden.ui.printers

import androidx.compose.material3.SnackbarResult
import androidx.compose.runtime.Composable
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalUriHandler
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.inventory.HandOff

/**
 * The Hub's Klipper listener note as a toast. When the Hub could not change the listener itself (`handOff`: a paired
 * device has no right to) the toast carries "Open in the Hub console" to the console's Klipper screen (`consoleFor`),
 * or, off the home network, says where it is done. The note is the Hub's own sentence, which also names the command line.
 */
@Composable
internal fun rememberListenerToast(consoleFor: () -> HandOff): suspend (note: String, handOff: Boolean) -> Unit {
    val toast = LocalToast.current
    val links = LocalUriHandler.current
    val context = LocalContext.current
    return { note, handOff ->
        val said = context.getString(R.string.printers_listener_note, note)
        when (val cell = if (handOff) consoleFor() else HandOff.Hidden) {
            is HandOff.Open ->
                if (toast?.show(said, actionLabel = context.getString(R.string.inventory_console_open)) == SnackbarResult.ActionPerformed) {
                    runCatching { links.openUri(cell.url) }
                }
            is HandOff.OffHome -> toast?.show(said + " " + context.getString(R.string.handoff_off_home, cell.address))
            HandOff.Hidden -> toast?.show(said)
        }
    }
}
