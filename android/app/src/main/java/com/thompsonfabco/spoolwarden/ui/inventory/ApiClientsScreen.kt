package com.thompsonfabco.spoolwarden.ui.inventory

import androidx.annotation.StringRes
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiClient
import com.thompsonfabco.spoolwarden.net.ApiClientList
import com.thompsonfabco.spoolwarden.net.ConsoleScreens
import com.thompsonfabco.spoolwarden.net.HubAnswer
import com.thompsonfabco.spoolwarden.net.apiClients
import com.thompsonfabco.spoolwarden.ui.components.ScreenState
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.home.printersFailure
import com.thompsonfabco.spoolwarden.ui.settings.FieldRow
import com.thompsonfabco.spoolwarden.ui.settings.GroupTitle
import com.thompsonfabco.spoolwarden.ui.settings.SettingsPanel
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.serialization.Serializable

/** `inventory/api-clients`: the read-only list of tools the Hub lets in without a password, on the inventory stack. */
@Serializable data object InventoryApiClientsRoute

/** What the list screen asks of the Hub; one place, so a test can stand in for a Hub with the list or one without. */
fun interface ApiClientsBackend {
    /** The list, or null on a Hub without the route. */
    suspend fun clients(): ApiClientList?

    companion object {
        /** The call of the session's current client, resolved at each call so a re-pair reaches it. */
        fun of(api: () -> Api): ApiClientsBackend = ApiClientsBackend { apiClients(api()) }
    }
}

/** The list screen's data. */
data class ApiClientsUi(
    val list: ApiClientList? = null, // the last answer, kept while a newer read fails
    val loading: Boolean = false, // a read is on its way
    val loaded: Boolean = false, // a read has finished (with an answer, a missing route or a failure)
    val missing: Boolean = false, // the Hub has no such route (older than the list)
    val failed: Boolean = false, // the last read failed
    val message: String? = null, // the Hub's own words for the failure
)

/** Reads the client list. Read-only: there is no write here (D17); the console changes the list. */
class ApiClientsViewModel(private val backend: ApiClientsBackend) : ViewModel() {
    private val _state = MutableStateFlow(ApiClientsUi()) // the model behind [state]
    val state: StateFlow<ApiClientsUi> = _state.asStateFlow() // what the screen draws from

    fun refresh() {
        if (_state.value.loading) return
        _state.update { it.copy(loading = true) }
        viewModelScope.launch {
            try {
                val list = backend.clients()
                _state.update { it.copy(list = list, loading = false, loaded = true, missing = list == null, failed = false, message = null) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update { it.copy(loading = false, loaded = true, failed = true, message = printersFailure(e).message) }
            }
        }
    }
}

/** The catalogue text of a role, or null for a role this app does not know (shown as the Hub gave it). */
@StringRes
internal fun apiRoleText(role: String): Int? = when (role) {
    "read" -> R.string.inventory_api_role_read
    "read-write" -> R.string.inventory_api_role_read_write
    else -> null
}

/** The hand-off to the console screen that changes the list: the same cells as the other hand-offs ([handOff]). */
internal fun apiClientsHandOff(list: ApiClientList, hub: HubAnswer?, lan: String?): HandOff =
    handOff(ConsoleScreens.API_CLIENTS, list.console(), hub?.hubPage, lan, hub?.name.orEmpty())

/** The read-only list of tools let in without a password, with the hand-off to the Hub console that changes it. */
@Composable
internal fun ApiClientsScreen(ui: ApiClientsUi, online: Boolean, hub: HubAnswer?, lan: String?, onTryAgain: () -> Unit) {
    val space = SpoolwardenTheme.space
    Box(Modifier.fillMaxSize(), contentAlignment = Alignment.TopCenter) {
        Column(
            Modifier.widthIn(max = SpoolwardenTheme.sizes.columnMax).fillMaxWidth().verticalScroll(rememberScrollState()).padding(space.s4),
            verticalArrangement = Arrangement.spacedBy(space.s3),
        ) {
            if (ui.missing) {
                Text(stringResource(R.string.inventory_unavailable), style = MaterialTheme.typography.bodyLarge)
                return@Column
            }
            ScreenState(
                loaded = ui.list != null, loading = ui.loading || !ui.loaded,
                error = if (ui.failed && online) ui.message ?: stringResource(R.string.common_offline_text) else null,
                onTryAgain = onTryAgain, offline = !online,
            ) {
                val list = ui.list ?: return@ScreenState
                SettingsPanel {
                    GroupTitle(stringResource(R.string.inventory_api_clients_title) + " (" + list.count + ")")
                    Text(stringResource(R.string.inventory_api_clients_text), style = MaterialTheme.typography.bodyMedium)
                    Text(stringResource(R.string.inventory_api_clients_printers), style = MaterialTheme.typography.bodyMedium)
                    if (list.clients.isEmpty()) {
                        Text(stringResource(R.string.inventory_api_clients_empty), style = MaterialTheme.typography.bodyMedium, color = SpoolwardenTheme.colors.muted)
                    }
                    list.clients.forEach { ClientRow(it) }
                    ConsoleHandOff(apiClientsHandOff(list, hub, lan))
                }
            }
        }
    }
}

@Composable
private fun ClientRow(client: ApiClient) {
    val role = apiRoleText(client.role)?.let { stringResource(it) } ?: client.role
    FieldRow(client.name.ifBlank { "—" }, role)
}

/** The hand-off cell: a wrapping button to the console page, or the off-home sentence; nothing when the Hub names no screen. */
@Composable
private fun ConsoleHandOff(cell: HandOff) {
    val links = LocalUriHandler.current
    when (cell) {
        HandOff.Hidden -> Unit
        is HandOff.Open -> SwButton(
            stringResource(R.string.inventory_console_open), { runCatching { links.openUri(cell.url) } }, Modifier.fillMaxWidth(),
            kind = SwButtonKind.Plain,
        )
        is HandOff.OffHome -> Text(
            stringResource(R.string.handoff_off_home, cell.address), style = MaterialTheme.typography.bodyMedium, color = SpoolwardenTheme.colors.muted,
        )
    }
}
