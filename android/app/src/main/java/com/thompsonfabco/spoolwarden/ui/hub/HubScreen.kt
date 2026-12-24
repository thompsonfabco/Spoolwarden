package com.thompsonfabco.spoolwarden.ui.hub

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.navigation.NavDestination
import androidx.navigation.NavDestination.Companion.hasRoute
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.HubCheckState
import com.thompsonfabco.spoolwarden.ui.components.offlineText
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.ScreenState
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.settings.FieldRow
import com.thompsonfabco.spoolwarden.ui.settings.GroupTitle
import com.thompsonfabco.spoolwarden.ui.settings.SettingsPanel
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.launch

/**
 * The Hub at a glance: what the Hub says about itself, read-only, group by group. Each group ends with
 * "Change this on the Hub page.", with one "Open the Hub page" button when the Hub gave an address. [online] false
 * keeps what was read under the offline notice. An older Hub (404) says to update it.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun HubScreen(
    ui: HubUi,
    online: Boolean,
    onTryAgain: () -> Unit,
    modifier: Modifier = Modifier,
    nowMillis: Long = System.currentTimeMillis(),
    /** The check history table, under Status; null leaves it out (a Hub without it, or no Hub). */
    health: HealthUi? = null,
    onHealthDays: (Int) -> Unit = {},
    onHealthTryAgain: () -> Unit = {},
    /** Opens the inventory screen; offered only when the Hub names console screens (0.8.0), never on a 0.7.7 Hub. */
    onOpenInventory: (() -> Unit)? = null,
    /** The state of the Hub's database, above everything else; null leaves it out. */
    datastore: DatastoreUi? = null,
    reach: HubReach = if (online) HubReach.Serving else HubReach.Unreached, // how the app stands with the Hub
    unreachedAt: Long = Long.MAX_VALUE, // when a look for the Hub last failed, epoch millis
) {
    val space = SpoolwardenTheme.space
    val links = LocalUriHandler.current
    val toast = LocalToast.current
    val scope = rememberCoroutineScope()
    val hub = ui.hub
    val browserError = stringResource(R.string.settings_hub_page_error_browser)

    PullToRefreshBox(
        isRefreshing = ui.loading && hub != null,
        onRefresh = onTryAgain,
        modifier = modifier.fillMaxSize(),
    ) {
        Box(Modifier.fillMaxSize(), contentAlignment = Alignment.TopCenter) {
            Column(
                Modifier.widthIn(max = SpoolwardenTheme.sizes.columnMax).fillMaxWidth().verticalScroll(rememberScrollState())
                    .padding(space.s4),
                verticalArrangement = Arrangement.spacedBy(space.s3),
            ) {
                if (datastore != null) datastorePanel(datastore, online, nowMillis, reach, unreachedAt)?.let { DatabasePanel(it) }
                if (ui.unavailable) {
                    Text(stringResource(R.string.app_hub_unavailable), style = MaterialTheme.typography.bodyLarge)
                } else {
                    ScreenState(
                        loaded = hub != null,
                        loading = ui.loading,
                        error = if (ui.failed && online) ui.message ?: offlineText() else null,
                        onTryAgain = onTryAgain,
                        offline = !online,
                        loadedSecondsAgo = ui.loadedAt?.let { ((nowMillis - it) / MS_PER_SECOND).coerceAtLeast(0) } ?: 0,
                    ) {
                        if (hub != null) {
                            var openProblem by remember { mutableStateOf(false) }
                            hubSections(hub).forEach { section ->
                                SettingsPanel {
                                    GroupTitle(stringResource(section.group.title))
                                    section.lines.forEach { LineView(it) }
                                    Text(
                                        stringResource(R.string.hub_change_on_page), color = SpoolwardenTheme.colors.muted,
                                        style = MaterialTheme.typography.bodySmall,
                                    )
                                }
                                if (section.group == HubGroup.Status && health != null) HealthPanel(health, onHealthDays, onHealthTryAgain)
                            }
                            if (onOpenInventory != null && hub.console.hashes.isNotEmpty()) {
                                SwButton(stringResource(R.string.inventory_title), onOpenInventory, Modifier.fillMaxWidth())
                            }
                            hub.hubPage?.let { page ->
                                SwButton(stringResource(R.string.common_open_hub_page), {
                                    val failed = runCatching { links.openUri(page) }.isFailure
                                    openProblem = failed && toast == null
                                    if (failed && toast != null) {
                                        scope.launch { toast.show(browserError, kind = NoticeKind.Bad) }
                                    }
                                }, Modifier.fillMaxWidth())
                            }
                            if (openProblem) NoticeCard(NoticeKind.Bad, browserError)
                        }
                    }
                }
            }
        }
    }
}

/** The database: one quiet line when all is well, else the mode, the reason, what to do and the move's progress. */
@Composable
private fun DatabasePanel(panel: DatastorePanel) {
    val quiet = panel.quiet
    if (quiet != null) {
        Text(hubText(quiet), color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodySmall)
        return
    }
    SettingsPanel {
        GroupTitle(stringResource(R.string.datastore_title))
        panel.lines.forEach { LineView(it) }
    }
}

/**
 * The check history: when each check changed, from and to as words (never colour alone), newest first, for 7 days
 * and 30 on request, with "No history before <date>." when the Hub's record starts later. Left out on an older Hub.
 */
@Composable
private fun HealthPanel(health: HealthUi, onDays: (Int) -> Unit, onTryAgain: () -> Unit) {
    if (health.unavailable) return
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val answer = health.answer
    SettingsPanel {
        GroupTitle(stringResource(R.string.hub_health_title))
        if (health.failed) {
            NoticeCard(
                NoticeKind.Bad, health.message ?: offlineText(),
                actions = listOf(SwAction(stringResource(R.string.common_try_again), onTryAgain)),
            )
        }
        when {
            health.failed && answer == null -> Unit
            answer == null -> Text(stringResource(R.string.common_working), color = colors.muted, style = MaterialTheme.typography.bodyMedium)
            else -> {
                val words = HealthWords(
                    stringResource(R.string.status_ok), stringResource(R.string.status_needs_look), stringResource(R.string.hub_health_state_bad),
                )
                val rows = HealthTable.rows(answer, words)
                if (rows.isEmpty()) Text(stringResource(R.string.hub_health_no_changes), style = MaterialTheme.typography.bodyMedium)
                rows.forEach { row ->
                    val spoken = hubText(row.spoken)
                    Column(Modifier.fillMaxWidth().semantics(mergeDescendants = true) { contentDescription = spoken }, verticalArrangement = Arrangement.spacedBy(space.s1)) {
                        Text(row.time, color = colors.muted, style = MaterialTheme.typography.bodySmall)
                        Text(row.check, style = MaterialTheme.typography.bodyMedium)
                        Text("${row.from} → ${row.to}", style = MaterialTheme.typography.labelLarge)
                    }
                }
                HealthTable.footnote(answer)?.let { Text(hubText(it), color = colors.muted, style = MaterialTheme.typography.bodySmall) }
            }
        }
        val long = health.days == HealthUi.LONG_DAYS
        SwButton(
            stringResource(if (long) R.string.hub_health_show_7 else R.string.hub_health_show_30),
            { onDays(if (long) HealthUi.DEFAULT_DAYS else HealthUi.LONG_DAYS) },
            Modifier.fillMaxWidth(), enabled = !health.loading, busy = health.loading,
        )
    }
}

@Composable
private fun LineView(line: HubLine) {
    when (line) {
        is HubLine.Field -> FieldRow(hubText(line.label), hubText(line.value))
        is HubLine.Note -> Text(hubText(line.text), style = MaterialTheme.typography.bodyMedium)
        is HubLine.Check -> CheckRow(line)
    }
}

/** A check: the state as shape and word (never colour alone), the Hub's text, and its fix line. */
@Composable
private fun CheckRow(check: HubLine.Check) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val (shape, word, colour) = when (check.state) {
        HubCheckState.Ok -> Triple(R.drawable.sw_st_filled, R.string.status_ok, colors.ok)
        HubCheckState.Look -> Triple(R.drawable.sw_st_triangle, R.string.status_needs_look, colors.warn)
        HubCheckState.Note -> Triple(R.drawable.sw_ic_info, R.string.status_note, colors.muted)
        HubCheckState.Off -> Triple(R.drawable.sw_st_hollow, R.string.status_off, colors.muted)
    }
    Column(Modifier.fillMaxWidth().semantics(mergeDescendants = true) { }, verticalArrangement = Arrangement.spacedBy(space.s1)) {
        Row(horizontalArrangement = Arrangement.spacedBy(space.s1), verticalAlignment = Alignment.CenterVertically) {
            StateShape(shape, colour)
            Text(stringResource(word), color = colour, maxLines = 1, style = MaterialTheme.typography.labelLarge)
        }
        Text(check.text, style = MaterialTheme.typography.bodyMedium)
        check.fix?.let { Text(it, color = colors.muted, style = MaterialTheme.typography.bodySmall) }
    }
}

@Composable
private fun StateShape(shape: Int, colour: Color) {
    Icon(painterResource(shape), contentDescription = null, modifier = Modifier.size(SpoolwardenTheme.space.s2 + SpoolwardenTheme.space.s1 / 2), tint = colour)
}

/** The top bar's title on the Hub screen; null on any other screen. */
@Composable
internal fun hubPlaceTitle(destination: NavDestination?): String? =
    if (destination != null && destination.hasRoute(HubGlanceRoute::class)) stringResource(R.string.hub_glance_title) else null

private const val MS_PER_SECOND = 1000L
