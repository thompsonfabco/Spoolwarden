package com.thompsonfabco.spoolwarden.ui.settings

import androidx.annotation.StringRes
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import com.thompsonfabco.spoolwarden.net.HubSecurityRow
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.intOrNull

/** Where Settings > Security reads the Hub's settings: the paired Hub's client, whether it is reached, and [onProblem]. */
internal class HubSecuritySource(
    val api: StateFlow<Api?>, // the client of the paired Hub; another Hub has another one
    val connection: StateFlow<Connection>, // rows are read and shown only while it is Online
    val onProblem: (Throwable) -> Unit, // a changed certificate and a revoked token go to the pairing screen
)

/** What stands under "On the Hub": the rows, or why there are none. */
internal enum class HubSecurityStatus { Reading, Shown, Unreachable, NotTold, Unreadable }

internal data class HubSecurityUi(
    val status: HubSecurityStatus = HubSecurityStatus.Reading, // whether the rows are there, or why not
    val rows: List<HubSecurityRow> = emptyList(), // filled only with Shown
)

/**
 * The Hub's security settings as read now, for one paired Hub. Nothing is kept: every read and every loss of the Hub
 * empties the rows first and ends the read before it, so no earlier answer is ever shown.
 */
internal class HubSecurityModel(
    private val scope: CoroutineScope, // runs the reads
    private val api: () -> Api?, // the paired Hub's client
    private val onProblem: (Throwable) -> Unit = {}, // takes a failed read to the router
) {
    private val _state = MutableStateFlow(HubSecurityUi()) // what the page draws
    val state: StateFlow<HubSecurityUi> = _state.asStateFlow() // [_state], read-only

    private var reading: Job? = null // the read that may still set [state]

    fun refresh() {
        clear()
        val a = api() ?: return lost()
        reading = scope.launch {
            _state.value = try {
                val rows = a.hubSecurity()
                if (rows == null || shownRows(rows).isEmpty()) HubSecurityUi(HubSecurityStatus.NotTold)
                else HubSecurityUi(HubSecurityStatus.Shown, rows)
            } catch (e: CancellationException) {
                throw e
            } catch (e: ApiError) {
                onProblem(e) // the router acts on a revoked token or an ended sign-in and leaves the rest
                HubSecurityUi(
                    when {
                        e.status == 403 -> HubSecurityStatus.NotTold
                        e.code == ApiError.BAD_RESPONSE -> HubSecurityStatus.Unreadable
                        else -> HubSecurityStatus.Unreachable
                    },
                )
            } catch (e: Exception) {
                onProblem(e) // a changed certificate
                HubSecurityUi(if (e is FingerprintMismatch) HubSecurityStatus.Unreachable else HubSecurityStatus.Unreadable)
            }
        }
    }

    /** The Hub is not reached, or refuses: the rows go. */
    fun lost() {
        clear()
        _state.value = HubSecurityUi(HubSecurityStatus.Unreachable)
    }

    fun clear() {
        reading?.cancel()
        _state.value = HubSecurityUi()
    }
}

/** The wire name of a table row: `AppUpdateGithub` is `app_update_github`. */
internal val SecurityId.wire: String get() = name.replace(Regex("(?<=[a-z])(?=[A-Z])"), "_").lowercase()

private val HUB_KINDS = setOf("bool", "int", "choice", "list", "action", "link") // the row kinds the app knows
private val HUB_STATES = setOf("ok", "unknown", "governed") // the row states the app knows

/** The groups of Hub rows the page draws, with their headings. */
private val HUB_HEADINGS = mapOf(
    SecurityGroup.Changes to R.string.settings_security_changes,
    SecurityGroup.Reach to R.string.settings_security_reach,
    SecurityGroup.Devices to R.string.devices_paired_title,
    SecurityGroup.Web to R.string.settings_security_web,
    SecurityGroup.Updates to R.string.settings_security_backups,
)

/** The rows of [rows] the app knows, in the table's order. */
private fun shownRows(rows: List<HubSecurityRow>): List<Pair<SecurityRow, HubSecurityRow>> {
    val sent = rows.filter { it.kind in HUB_KINDS && it.state in HUB_STATES }.associateBy { it.id }
    return SECURITY_TABLE.filter { !it.app && it.label != 0 && it.group in HUB_HEADINGS }
        .mapNotNull { known -> sent[known.id.wire]?.let { known to it } }
}

private fun JsonElement?.bool(): Boolean? = (this as? JsonPrimitive)?.takeIf { !it.isString }?.booleanOrNull
private fun JsonElement?.number(): Int? = (this as? JsonPrimitive)?.takeIf { !it.isString }?.intOrNull
private fun onOff(on: Boolean) = HubReading.Word(if (on) R.string.status_on else R.string.status_off)

/** What one row reads as: a word of the catalogue, or a number. */
internal sealed interface HubReading {
    data class Word(@param:StringRes val id: Int) : HubReading // the word's catalogue id
    data class Number(val value: Int) : HubReading // the number as the Hub sent it
}

/** How [row] reads; anything not of the type of the table's row [known] is "Not known", never "Off". */
internal fun hubReading(known: SecurityRow, row: HubSecurityRow): HubReading {
    if (row.state == "governed") return HubReading.Word(R.string.settings_security_governed)
    if (row.printersOnly && row.state == "ok") return HubReading.Word(R.string.settings_security_public_printers_only)
    val value = row.value.takeIf { row.state == "ok" }
    val fields = value as? JsonObject
    val read: HubReading? = when {
        known.id == SecurityId.Passphrase ->
            fields?.get("set").bool()?.let { HubReading.Word(if (it) R.string.status_set else R.string.status_not_set) }
        known.kind == SecurityKind.Bool || known.kind == SecurityKind.Link -> value.bool()?.let { onOff(it) }
        known.kind == SecurityKind.Int -> value.number()?.let {
            if (it == row.off.number()) onOff(false) else HubReading.Number(it)
        }
        known.kind == SecurityKind.Choice -> when ((value as? JsonPrimitive)?.takeIf { it.isString }?.content) {
            "daily" -> HubReading.Word(R.string.settings_security_update_schedule_daily)
            "weekly" -> HubReading.Word(R.string.settings_security_update_schedule_weekly)
            else -> null
        }
        known.kind == SecurityKind.List -> fields?.get("count").number()?.takeIf { it >= 0 }?.let { HubReading.Number(it) }
        else -> null
    }
    return read ?: HubReading.Word(R.string.hub_not_known)
}

@Composable
private fun HubReading.text(): String = when (this) {
    is HubReading.Word -> stringResource(id)
    is HubReading.Number -> value.toString()
}

/** The "On the Hub" part of Settings > Security: reads while the page is in front and the Hub is reached. */
@Composable
internal fun HubSecuritySection(source: HubSecuritySource?, paired: Boolean, setupUrl: () -> String?) {
    var ui = HubSecurityUi()
    if (source != null) {
        val api by source.api.collectAsStateWithLifecycle()
        val connection by source.connection.collectAsStateWithLifecycle()
        val scope = rememberCoroutineScope()
        val model = remember(api) { HubSecurityModel(scope, { api }, source.onProblem) } // another Hub: nothing carried over
        val online = connection is Connection.Online
        val checking = connection is Connection.Checking // not yet known: no rows, and not called unreachable
        LifecycleResumeEffect(model, online, checking) {
            if (online) model.refresh() else if (checking) model.clear() else model.lost()
            onPauseOrDispose { model.clear() }
        }
        val read by model.state.collectAsStateWithLifecycle()
        ui = read
    }
    HubSecurityRows(ui, paired, setupUrl)
}

/** The rows of [ui] read-only, or one line that says why there are none, and the way to the Hub page. */
@Composable
internal fun HubSecurityRows(ui: HubSecurityUi, paired: Boolean, setupUrl: () -> String?) {
    var openProblem by remember { mutableStateOf<Int?>(null) }
    val links = LocalUriHandler.current
    SettingsDivider()
    Text(
        stringResource(R.string.settings_app_security_on_hub), Modifier.semantics { heading() },
        color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodySmall,
    )
    val line = when {
        !paired -> R.string.settings_hub_none
        else -> when (ui.status) {
            HubSecurityStatus.Shown -> null
            HubSecurityStatus.Reading -> R.string.common_checking
            HubSecurityStatus.Unreachable -> R.string.settings_app_security_hub_unreachable
            HubSecurityStatus.NotTold -> R.string.settings_app_security_hub_not_told
            HubSecurityStatus.Unreadable -> R.string.settings_app_security_hub_unreadable
        }
    }
    if (line != null) {
        Text(stringResource(line), style = MaterialTheme.typography.bodyMedium)
    } else {
        var group: SecurityGroup? = null
        shownRows(ui.rows).forEach { (known, row) ->
            if (known.group != group) {
                group = known.group
                GroupTitle(stringResource(HUB_HEADINGS.getValue(known.group)))
            }
            // the table's words for the names of the Hub page ("this page") are wrong on a phone
            val label = if (known.id == SecurityId.Hosts) R.string.settings_app_security_hub_names else known.label
            FieldRow(stringResource(label), hubReading(known, row).text())
            if (row.printersOnly) {
                Text(stringResource(R.string.settings_security_public_printers_only_explain), style = MaterialTheme.typography.bodySmall)
            }
        }
    }
    if (!paired) return
    SwButton(stringResource(R.string.common_open_hub_page), {
        val url = setupUrl()?.let { "$it#settings/security" }
        openProblem = when {
            url == null -> R.string.settings_hub_page_error_address
            runCatching { links.openUri(url) }.isSuccess -> null
            else -> R.string.settings_hub_page_error_browser
        }
    }, Modifier.fillMaxWidth())
    openProblem?.let { NoticeCard(NoticeKind.Bad, stringResource(it)) }
}
