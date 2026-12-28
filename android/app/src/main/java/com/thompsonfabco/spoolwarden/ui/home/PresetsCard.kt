package com.thompsonfabco.spoolwarden.ui.home

import android.content.res.Resources
import androidx.annotation.DrawableRes
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.BuildAttempt
import com.thompsonfabco.spoolwarden.net.ProfileStatus
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwIcon
import com.thompsonfabco.spoolwarden.ui.components.SwIconSize
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.text.DateFormat
import java.time.OffsetDateTime
import java.time.format.DateTimeParseException
import java.util.Date
import java.util.TimeZone

/** The row of the Slicer presets screen a line belongs to (05-android-app 11.2: Built, Last build, On your PC). */
enum class PresetRow { Built, LastBuild, OnPc }

/** `last_attempt.error` of a Hub no PC has sent anything to yet (profiles/builds.py NO_SYSTEM); it comes without `wait`. */
private const val NO_SYSTEM = "no Bambu Studio system presets yet: install and pair the PC sync"

/** `last_attempt.error` of a Hub 0.8.2 that waits for the PC's next sync (profiles/builds.py WAIT_LIVE); without `wait`. */
private const val NEXT_SYNC = "waiting for the PC's next sync"

/** The Hub page's text for a run that only waits for the PC, null for a real failure. */
private fun waitText(attempt: BuildAttempt, r: Resources): String? {
    if (attempt.wait == "presets_wait_stale") {
        return r.getString(R.string.presets_wait_stale, attempt.waitPc.orEmpty(), formatDay(attempt.waitSince))
    }
    val id = when (attempt.wait) {
        "presets_wait_next_sync" -> R.string.presets_wait_next_sync
        "presets_wait_orca_off" -> R.string.presets_wait_orca_off
        "presets_wait_orca" -> R.string.presets_wait_orca
        "presets_wait_sync" -> R.string.presets_wait_sync
        "presets_wait_pc" -> R.string.presets_wait_pc
        "presets_wait_pc_built" -> R.string.presets_wait_pc_built
        else -> when (attempt.error) {
            NO_SYSTEM -> R.string.presets_wait_pc
            NEXT_SYNC -> R.string.presets_wait_next_sync
            else -> null
        }
    }
    return id?.let(r::getString)
}

/** The shape before "Installed on your PC" and its two other cases (05-android-app 11.1). */
enum class PresetMark(@DrawableRes val shape: Int) {
    Installed(R.drawable.sw_st_filled),
    NotSetUp(R.drawable.sw_st_hollow),
    NotYet(R.drawable.sw_st_triangle),
}

/** One line of the Slicer presets panel; [error] lines are shown in the error colour. */
data class PresetLine(
    val text: String,
    val error: Boolean = false,
    val mark: PresetMark? = null,
    val row: PresetRow = PresetRow.Built,
)

/**
 * The Slicer presets panel text (05-android-app 11.1): the last good build (or "No presets built yet"), the last build's
 * error when it failed (or what it waits for, which is no failure), and where Slicer Sync stands. [time] formats a server time.
 */
fun presetLines(s: ProfileStatus, r: Resources, time: (String?) -> String): List<PresetLine> {
    val out = mutableListOf<PresetLine>()
    val build = s.build
    if (build != null) {
        val presets = r.getQuantityString(R.plurals.presets_built_presets, s.presets, s.presets)
        val lines = r.getQuantityString(R.plurals.presets_built_lines, s.lines, s.lines)
        // no time from the Hub: a whole text of its own, never "built unknown time"
        out += PresetLine(
            if (build.created.isNullOrBlank()) r.getString(R.string.presets_built_no_time, presets, lines)
            else r.getString(R.string.presets_built, presets, lines, time(build.created)),
        )
    }
    val attempt = s.lastAttempt
    val wait = attempt?.takeIf { !it.ok }?.let { waitText(it, r) }
    if (wait != null) {
        if (build == null) out += PresetLine(r.getString(R.string.presets_never_built))
        out += PresetLine(wait, row = PresetRow.LastBuild)
    } else if (attempt != null && !attempt.ok) {
        val why = attempt.error?.takeIf { it.isNotBlank() }
        out += PresetLine(
            if (why != null) r.getString(R.string.presets_build_failed, why) else r.getString(R.string.presets_build_failed_plain),
            error = true, row = PresetRow.LastBuild,
        )
    } else if (build == null) {
        out += PresetLine(r.getString(R.string.presets_never_built))
    }
    out += when {
        s.installed != null ->
            PresetLine(
                // no time from the Hub: a whole text of its own, never "Installed on your PC " with an empty slot
                if (s.installed.at.isNullOrBlank()) r.getString(R.string.presets_installed_no_time)
                else r.getString(R.string.presets_installed, time(s.installed.at)),
                mark = PresetMark.Installed, row = PresetRow.OnPc)
        s.pc == null -> PresetLine(r.getString(R.string.presets_sync_not_set_up), mark = PresetMark.NotSetUp, row = PresetRow.OnPc)
        else -> PresetLine(r.getString(R.string.presets_not_installed), mark = PresetMark.NotYet, row = PresetRow.OnPc)
    }
    // the sync PC's failure (RTA-X0158): with the time it reported it; the Hub's own flag has no time
    s.pc?.failure?.takeIf { it.text.isNotBlank() }?.let { f ->
        out += PresetLine(
            if (f.at.isNullOrBlank()) r.getString(R.string.presets_pc_failure, f.text)
            else r.getString(R.string.presets_pc_failure_at, time(f.at), f.text),
            error = true, row = PresetRow.OnPc,
        )
    }
    return out
}

/**
 * What the panel offers beyond the status. [canBuild]: the phone may ask for a build here, which the Hub refuses while
 * another paired PC is the sync PC (`other_pc`), so it is offered only while no Slicer Sync is set up (the Slicer presets
 * screen's Build now has no such rule). [hints] say where to do the rest. [waiting]: updates not accepted yet; the
 * panel's Updates button opens the list (accept, restore deleted).
 */
data class PresetActions(val canBuild: Boolean, val hints: List<String>, val waiting: Int = 0)

fun presetActions(s: ProfileStatus, r: Resources): PresetActions {
    val hints = mutableListOf<String>()
    val waiting = (s.updates?.let { it.count - it.accepted } ?: 0).coerceAtLeast(0)
    if (waiting > 0) hints += r.getQuantityString(R.plurals.presets_updates_waiting, waiting, waiting)
    return PresetActions(s.pc == null, hints, waiting)
}

/** The panel's button that opens the Updates dialog. */
fun updatesButton(a: PresetActions, r: Resources): String =
    if (a.waiting > 0) r.getQuantityString(R.plurals.presets_updates_review, a.waiting, a.waiting) else r.getString(R.string.presets_updates_title)

/** A server time as the catalogue's age ("40 s ago", "3 h ago"), or the phone's date after two days; unreadable text as sent. */
fun presetAge(r: Resources, raw: String?, nowMillis: Long): String {
    val ms = stampMillis(raw) ?: return raw?.trim().orEmpty()
    val seconds = ((nowMillis - ms) / MS_PER_SECOND).coerceAtLeast(0)
    return when {
        seconds < SECONDS_PER_MINUTE -> r.getString(R.string.common_age_seconds, seconds)
        seconds < SECONDS_PER_HOUR -> r.getString(R.string.common_age_minutes, seconds / SECONDS_PER_MINUTE)
        seconds < SECONDS_PER_TWO_DAYS -> r.getString(R.string.common_age_hours, seconds / SECONDS_PER_HOUR)
        else -> formatStamp(raw)
    }
}

private const val MS_PER_SECOND = 1000L
private const val SECONDS_PER_MINUTE = 60L
private const val SECONDS_PER_HOUR = 3600L
private const val SECONDS_PER_TWO_DAYS = 172_800L

/** A server time as epoch millis: ISO-8601 with an offset, or epoch seconds (the PC sync's `at`). Null if unreadable. */
internal fun stampMillis(raw: String?): Long? {
    if (raw.isNullOrBlank()) return null
    raw.toDoubleOrNull()?.takeIf { it.isFinite() && it > 0 }?.let { return (it * 1000).toLong() }
    return try {
        OffsetDateTime.parse(raw.replace(" ", "T")).toInstant().toEpochMilli()
    } catch (_: DateTimeParseException) {
        null
    }
}

/** A server time's date in the phone's format; unreadable text is shown as sent. */
internal fun formatDay(raw: String?, zone: TimeZone = TimeZone.getDefault()): String {
    val ms = stampMillis(raw) ?: return raw?.takeIf { it.isNotBlank() }.orEmpty()
    val f = DateFormat.getDateInstance(DateFormat.MEDIUM)
    f.timeZone = zone
    return f.format(Date(ms))
}

/** A server time in the phone's format; unreadable text is shown as sent (no time: empty, callers use a whole text). */
internal fun formatStamp(raw: String?, zone: TimeZone = TimeZone.getDefault()): String {
    val ms = stampMillis(raw) ?: return raw?.takeIf { it.isNotBlank() }.orEmpty()
    val f = DateFormat.getDateTimeInstance(DateFormat.MEDIUM, DateFormat.SHORT)
    f.timeZone = zone
    return f.format(Date(ms))
}

/**
 * The Slicer presets panel on the home screen (05-android-app 11.1); [status] null while unknown (not loaded or not
 * reachable). The whole header opens the Slicer presets screen ([onOpen]). [onBuild] asks for a build; [buildNote] is
 * its outcome (an error when [buildFailed]), [building] while it runs.
 */
/** The words for a panel with no status: the module is switched off on the Hub, or the status is not available. */
internal fun presetsUnavailableText(off: Boolean): Int =
    if (off) R.string.preset_updates_module_off else R.string.presets_status_unavailable

@Composable
internal fun PresetsCard(
    status: ProfileStatus?,
    resources: Resources,
    nowMillis: Long,
    modifier: Modifier = Modifier,
    onOpen: (() -> Unit)? = null,
    onBuild: () -> Unit = {},
    building: Boolean = false,
    buildNote: String? = null,
    buildFailed: Boolean = false,
    /** Opens the Updates dialog (accept updates, restore deleted presets); null: not offered. */
    onUpdates: (() -> Unit)? = null,
    /** The Hub answered that slicer presets are switched off (not an outage). */
    off: Boolean = false,
) {
    val colors = SpoolwardenTheme.colors
    HomePanel(stringResource(R.string.nav_slicer_presets), modifier, onHeaderClick = onOpen) {
        if (status == null) {
            Text(stringResource(presetsUnavailableText(off)), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
            return@HomePanel
        }
        presetLines(status, resources) { presetAge(resources, it, nowMillis) }.forEach { line ->
            Row(horizontalArrangement = Arrangement.spacedBy(SpoolwardenTheme.space.s2), verticalAlignment = Alignment.CenterVertically) {
                line.mark?.let { mark ->
                    SwIcon(
                        mark.shape, null, size = SwIconSize.Small,
                        tint = when (mark) {
                            PresetMark.NotYet -> colors.warn
                            PresetMark.Installed -> colors.ok
                            PresetMark.NotSetUp -> colors.muted
                        },
                    )
                }
                Text(line.text, style = MaterialTheme.typography.bodyMedium, color = if (line.error) colors.bad else colors.text)
            }
        }
        val actions = presetActions(status, resources)
        actions.hints.forEach { Text(it, style = MaterialTheme.typography.bodySmall, color = colors.muted) }
        if (actions.canBuild) {
            SwButton(stringResource(R.string.presets_build_now), onBuild, busy = building)
        }
        onUpdates?.let { SwButton(updatesButton(actions, resources), it) }
        buildNote?.let {
            Text(it, color = if (buildFailed) colors.bad else colors.text, style = MaterialTheme.typography.bodySmall)
        }
    }
}
