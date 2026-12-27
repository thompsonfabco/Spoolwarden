package com.thompsonfabco.spoolwarden.ui.hub

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.DatastoreStatus
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

/** Why the last read gave no status. */
enum class DatastoreFailure { OldHub, Unreached, Refused, NoWord, NotRead, WrongCertificate, NoPermission }

/** How the app stands with the Hub when the panel is drawn. */
enum class HubReach { Serving, Refusing, Busy, Unreached, WrongCertificate, NoPermission }

/** What the Database panel draws from: [answer] is the last status read, at [loadedAt] (epoch millis). */
data class DatastoreUi(
    val answer: DatastoreStatus? = null, // the last status read
    val loadedAt: Long = 0, // when it was read, epoch millis
    val loading: Boolean = false, // a read is on its way
    val failure: DatastoreFailure? = null, // why the last read gave none
)

/**
 * The Hub's `GET api/datastore-status`, read when the Hub screen is read and at no other time. [load] returns null for
 * an older Hub (404). A Hub that is not reached keeps the last answer, which the panel then shows as old.
 */
class DatastoreViewModel(
    private val load: suspend () -> DatastoreStatus?, // the Hub's answer, null from an older Hub
    private val now: () -> Long = System::currentTimeMillis, // the clock, epoch millis
) : ViewModel() {
    private val _state = MutableStateFlow(DatastoreUi()) // what the panel draws from
    val state: StateFlow<DatastoreUi> = _state.asStateFlow() // read-only view of it

    fun refresh() {
        if (_state.value.loading) return
        _state.update { it.copy(loading = true) }
        viewModelScope.launch {
            try {
                val answer = load()
                _state.value = if (answer == null) {
                    DatastoreUi(failure = DatastoreFailure.OldHub)
                } else {
                    DatastoreUi(answer, now())
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                val failure = datastoreFailure(e)
                val keep = failure !in setOf(DatastoreFailure.OldHub, DatastoreFailure.Refused, DatastoreFailure.NotRead)
                _state.update { DatastoreUi(it.answer.takeIf { _ -> keep }, it.loadedAt, failure = failure) }
            }
        }
    }
}

internal fun datastoreFailure(e: Exception): DatastoreFailure = when {
    e is FingerprintMismatch -> DatastoreFailure.WrongCertificate
    e is ApiError && e.code == LOCAL_NETWORK -> DatastoreFailure.NoPermission
    e !is ApiError || e.status == 0 -> DatastoreFailure.Unreached
    e.code == ApiError.BAD_RESPONSE -> DatastoreFailure.NotRead
    e.status == HTTP_FORBIDDEN -> DatastoreFailure.Refused
    else -> DatastoreFailure.NoWord
}

/** The panel: one [quiet] line when there is nothing to do, else [lines] under the title "Database". */
data class DatastorePanel(val quiet: HubText? = null, val lines: List<HubLine> = emptyList())

internal val DATASTORE_MODES: Map<String, Int> = mapOf( // the record's mode -> its words
    "HOME" to R.string.datastore_mode_home,
    "LEGACY_SPLIT" to R.string.datastore_mode_legacy_split,
    "MIGRATING" to R.string.datastore_mode_migrating,
    "ENTERPRISE_PG" to R.string.datastore_mode_enterprise_pg,
    "RECOVERY_REQUIRED" to R.string.datastore_mode_recovery_required,
)

internal val DATASTORE_REASONS: Map<String, Int> = mapOf( // reason code -> its sentence
    "record_missing" to R.string.datastore_status_reason_record_missing,
    "record_unreadable" to R.string.datastore_status_reason_record_unreadable,
    "identity_mismatch" to R.string.datastore_status_reason_identity_mismatch,
    "stale_dataset" to R.string.datastore_status_reason_stale_dataset,
    "sealed_source" to R.string.datastore_status_reason_sealed_source,
    "cutover_row" to R.string.datastore_status_reason_cutover_row,
    "migrating" to R.string.datastore_status_reason_migrating,
    "recovery_required" to R.string.datastore_status_reason_recovery_required,
    "cutover_unreadable" to R.string.datastore_status_reason_cutover_unreadable,
    "migration_interrupted" to R.string.datastore_status_reason_migration_interrupted,
    "restore_interrupted" to R.string.datastore_status_reason_restore_interrupted,
    "enterprise_starting" to R.string.datastore_status_reason_enterprise_starting,
    "enterprise_unfinished" to R.string.datastore_status_reason_enterprise_unfinished,
    "database_unreachable" to R.string.datastore_status_reason_database_unreachable,
    "database_binding_mismatch" to R.string.datastore_status_reason_database_binding_mismatch,
    "schema_mismatch" to R.string.datastore_status_reason_schema_mismatch,
    "privilege_missing" to R.string.datastore_status_reason_privilege_missing,
    "restore_pending" to R.string.datastore_status_reason_restore_pending,
    "write_unavailable" to R.string.datastore_status_reason_write_unavailable,
    "listener_pending" to R.string.datastore_status_reason_listener_pending,
    "inventory_unavailable" to R.string.datastore_status_reason_inventory_unavailable,
    "hub_unanswered" to R.string.ent_db_busy,
    "conversion_stopped" to R.string.datastore_status_reason_conversion_stopped,
)

internal val DATASTORE_ACTIONS: Map<String, Int> = mapOf( // action id -> what to do
    "record_missing" to R.string.datastore_status_action_record_missing,
    "record_unreadable" to R.string.datastore_status_action_record_unreadable,
    "identity_mismatch" to R.string.datastore_status_action_identity_mismatch,
    "stale_dataset" to R.string.datastore_status_action_stale_dataset,
    "sealed_source" to R.string.datastore_status_action_sealed_source,
    "cutover_row" to R.string.datastore_status_action_cutover_row,
    "migrating" to R.string.datastore_status_action_migrating,
    "recovery_required" to R.string.datastore_status_action_recovery_required,
    "cutover_unreadable" to R.string.datastore_status_action_cutover_unreadable,
    "migration_interrupted" to R.string.datastore_status_action_migration_interrupted,
    "migration_interrupted.resume" to R.string.datastore_status_action_migration_interrupted_resume,
    "migration_interrupted.abandon" to R.string.datastore_status_action_migration_interrupted_abandon,
    "migration_interrupted.database" to R.string.datastore_status_action_migration_interrupted_database,
    "restore_interrupted" to R.string.datastore_app_action_restore_interrupted,
    "enterprise_starting" to R.string.datastore_status_action_enterprise_starting,
    "enterprise_unfinished" to R.string.datastore_status_action_enterprise_unfinished,
    "record.sealed_source" to R.string.datastore_status_action_record_sealed_source,
    "record.stale_dataset" to R.string.datastore_status_action_record_stale_dataset,
    "database_unreachable" to R.string.datastore_status_action_database_unreachable,
    "database_unreachable.local" to R.string.datastore_status_action_database_unreachable_local,
    "database_binding_mismatch" to R.string.datastore_status_action_database_binding_mismatch,
    "schema_mismatch" to R.string.datastore_status_action_schema_mismatch,
    "privilege_missing" to R.string.datastore_status_action_privilege_missing,
    "restore_pending" to R.string.datastore_status_action_restore_pending,
    "write_unavailable" to R.string.datastore_status_action_write_unavailable,
    "listener_pending" to R.string.datastore_status_action_listener_pending,
    "inventory_unavailable" to R.string.datastore_status_action_inventory_unavailable,
    "hub_unanswered" to R.string.datastore_app_action_busy,
    "conversion_stopped" to R.string.datastore_status_action_conversion_stopped,
    "conversion_stopped.resume" to R.string.datastore_status_action_conversion_stopped_resume,
    "conversion_stopped.abandon" to R.string.datastore_status_action_conversion_stopped_abandon,
)

internal val DATASTORE_PHASES: Map<String, Int> = mapOf( // checkpoint of a move -> its words
    "freeze" to R.string.datastore_status_phase_freeze,
    "snapshot" to R.string.datastore_status_phase_snapshot,
    "import" to R.string.datastore_status_phase_import,
    "check" to R.string.datastore_status_phase_check,
    "seal" to R.string.datastore_status_phase_seal,
    "activate" to R.string.datastore_status_phase_activate,
    "archive" to R.string.datastore_status_phase_archive,
    "finished" to R.string.datastore_status_phase_finished,
    "abandoning" to R.string.datastore_status_phase_abandoning,
    "abandoned" to R.string.datastore_status_phase_abandoned,
)

internal val DATASTORE_PARTS: Map<String, Int> = mapOf( // component behind the Hub's readiness -> its name
    "inventory" to R.string.datastore_part_inventory,
    "listener" to R.string.datastore_part_listener,
    "schema" to R.string.datastore_part_schema,
    "privileges" to R.string.datastore_part_privileges,
)

internal val DATASTORE_STATES: Map<String, Int> = mapOf( // component state -> its word
    "ok" to R.string.status_ok,
    "failed" to R.string.status_failed,
    "unchecked" to R.string.datastore_unchecked,
)

private val SETTLED_MODES = setOf("HOME", "LEGACY_SPLIT", "ENTERPRISE_PG") // modes that can be all well
private val ENDED_PHASES = setOf("", "finished", "abandoned") // phases with no move under way
private val MOVING_REASONS = setOf("", "migrating", "listener_pending", "inventory_unavailable") // reasons a move may run under
private const val OLD_AFTER_S = 300L // an answer on screen this long says when it was read
private const val SECONDS_PER_MINUTE = 60L // for the age words
private const val SECONDS_PER_HOUR = 3600L // for the age words
private const val SECONDS_PER_DAY = 86_400L // for the age words
private const val DAYS_FROM_S = 2 * SECONDS_PER_DAY // an older age is told in days
private const val EXPECTED_UNDER_S = SECONDS_PER_HOUR // a running move explains a silent Hub no longer than this
private const val LOCAL_NETWORK = "local_network" // the app's code for a missing local network permission
private const val HTTP_FORBIDDEN = 403 // the Hub's refusal of a caller without the right

private fun note(id: Int, vararg args: Any) = HubLine.Note(HubText.Words(id, args.toList()))

private fun field(label: Int, value: HubText) = HubLine.Field(HubText.Words(label), value)

private fun age(seconds: Long): HubText {
    val s = seconds.coerceAtLeast(0)
    return when {
        s < SECONDS_PER_MINUTE -> HubText.Words(R.string.common_age_seconds, listOf(s))
        s < SECONDS_PER_HOUR -> HubText.Words(R.string.common_age_minutes, listOf(s / SECONDS_PER_MINUTE))
        s < DAYS_FROM_S -> HubText.Words(R.string.common_age_hours, listOf(s / SECONDS_PER_HOUR))
        else -> HubText.Words(R.string.datastore_age_days, listOf(s / SECONDS_PER_DAY))
    }
}

private fun coded(known: Map<String, Int>, code: String): HubText = known[code]?.let { HubText.Words(it) } ?: HubText.FromHub(code)

private fun reasonText(a: DatastoreStatus): HubText = DATASTORE_REASONS[a.reason]?.let { HubText.Words(it) }
    ?: if (a.message.isNotBlank()) HubText.FromHub(a.message) else HubText.Words(R.string.datastore_unknown_reason, listOf(a.reason))

private fun actionText(a: DatastoreStatus): HubText {
    val id = DATASTORE_ACTIONS[a.actionId]
    val named = a.actionId == "inventory_unavailable" // the one text with a blank to fill
    return when {
        id != null && !named -> HubText.Words(id)
        id != null && a.unit != null -> HubText.Words(id, listOf(a.unit))
        a.action.isNotBlank() -> HubText.FromHub(a.action)
        else -> HubText.Words(R.string.datastore_unknown_action)
    }
}

/** The one line of a Hub with nothing to do, or null when [a] has something to tell. */
private fun quietLine(a: DatastoreStatus): HubText? {
    if (a.unclear || a.reason.isNotEmpty() || a.mode !in SETTLED_MODES || a.progress == "unavailable") return null
    if (a.components.values.any { it == "failed" }) return null
    val mode = coded(DATASTORE_MODES, a.mode)
    if (!a.available) return HubText.Words(R.string.datastore_public_ok, listOf(mode))
    return when {
        a.progress == "available" && a.phase !in ENDED_PHASES -> null
        a.progress == "available" && a.phase == "abandoned" -> HubText.Joined(
            listOf(HubText.Words(R.string.datastore_ok, listOf(mode)), HubText.Words(R.string.datastore_status_phase_abandoned)),
        )
        else -> HubText.Words(R.string.datastore_ok, listOf(mode))
    }
}

/** A move that goes on: the Hub says it is moving, or the run's own phase does, and the answer was read lately. */
private fun running(a: DatastoreStatus, read: Long): Boolean =
    !a.unclear && a.mode != "RECOVERY_REQUIRED" && a.reason in MOVING_REASONS && read < EXPECTED_UNDER_S &&
        (a.reason == "migrating" || (a.progress == "available" && a.phase !in ENDED_PHASES))

/** [read] seconds ago is when [a] was read; the ages the Hub gave have grown by that much since. */
private fun answerLines(a: DatastoreStatus, read: Long): List<HubLine> = buildList {
    add(field(R.string.datastore_mode_label, coded(DATASTORE_MODES, a.mode)))
    if (a.reason.isNotEmpty()) {
        add(HubLine.Note(reasonText(a)))
        // while the move runs there is nothing to do, and the Hub's command for a stopped one must not be used
        add(
            if (running(a, read)) note(R.string.datastore_web_wait)
            else note(R.string.datastore_todo, HubText.NoTicks(actionText(a))),
        )
    }
    if (a.progress == "unavailable") add(field(R.string.datastore_move, HubText.Words(R.string.datastore_status_unavailable)))
    if (a.progress == "available" && a.phase.isNotEmpty()) {
        val step = DATASTORE_PHASES[a.phase]?.let { HubText.Words(it) }
            ?: HubText.Words(R.string.datastore_unknown_step, listOf(a.phase))
        add(field(R.string.datastore_step, step))
        if (a.done != null && a.total != null && a.done >= 0 && a.done <= a.total) {
            add(field(R.string.datastore_imported, HubText.Words(R.string.datastore_count, listOf(a.done, a.total))))
        }
        a.observedAgeS?.let { add(field(R.string.datastore_reported, age(it + read))) }
    }
    a.backupAgeS?.let { add(field(R.string.hub_last_backup, age(it + read))) }
    if (a.components.values.any { it != "unchecked" }) {
        a.components.forEach { (part, state) ->
            val word = if (part == "listener" && a.reason == "listener_pending") {
                HubText.Words(R.string.datastore_web_waiting) // it waits for the move: not a failure
            } else {
                coded(DATASTORE_STATES, state)
            }
            add(HubLine.Field(coded(DATASTORE_PARTS, part), word))
        }
    }
    if (!a.available) add(note(R.string.datastore_public))
}

/**
 * What the Database panel shows; null before the first answer. Without a serving Hub ([reach]) a kept answer is an old
 * one, unless it was read after the last failed look for the Hub ([unreachedAt]). A Hub that is not reached is never
 * called a database that is down.
 */
fun datastorePanel(
    ui: DatastoreUi,
    online: Boolean,
    nowMillis: Long,
    reach: HubReach = if (online) HubReach.Serving else HubReach.Unreached,
    unreachedAt: Long = Long.MAX_VALUE,
): DatastorePanel? {
    val newer = ui.answer != null && ui.loadedAt > unreachedAt
    val failure = ui.failure ?: when (reach) {
        HubReach.Serving, HubReach.Refusing, HubReach.Busy -> null
        HubReach.Unreached -> DatastoreFailure.Unreached.takeIf { !newer }
        HubReach.WrongCertificate -> DatastoreFailure.WrongCertificate
        HubReach.NoPermission -> DatastoreFailure.NoPermission
    }
    if (failure == DatastoreFailure.OldHub) return DatastorePanel(HubText.Words(R.string.datastore_old_hub))
    if (failure == DatastoreFailure.Refused) return DatastorePanel(HubText.Words(R.string.datastore_refused))
    if (failure == DatastoreFailure.NotRead) {
        return DatastorePanel(lines = listOf(note(R.string.datastore_status_unavailable), note(R.string.datastore_not_read)))
    }
    val answer = ui.answer
    if (answer == null) {
        val word = when (failure) {
            DatastoreFailure.Unreached -> R.string.datastore_unreached
            DatastoreFailure.NoWord -> if (reach == HubReach.Busy) R.string.ent_db_busy else R.string.datastore_no_word
            DatastoreFailure.WrongCertificate -> R.string.datastore_certificate
            DatastoreFailure.NoPermission -> R.string.datastore_permission
            else -> return null
        }
        return DatastorePanel(lines = listOf(note(word)))
    }
    val read = ((nowMillis - ui.loadedAt) / 1000).coerceAtLeast(0)
    if (failure == null) {
        val refusing = reach == HubReach.Refusing || reach == HubReach.Busy
        val quiet = quietLine(answer).takeIf { !refusing }
        if (quiet != null) {
            if (read < OLD_AFTER_S) return DatastorePanel(quiet)
            return DatastorePanel(HubText.Joined(listOf(quiet, HubText.Words(R.string.datastore_read, listOf(age(read))))))
        }
        val head = buildList {
            if (reach == HubReach.Refusing) add(note(R.string.hub_refusing_now))
            // the answer's own reason says it when the status is the busy one
            if (reach == HubReach.Busy && answer.reason != "hub_unanswered") add(note(R.string.ent_db_busy))
            if (answer.unclear || answer.mode !in DATASTORE_MODES) add(note(R.string.datastore_no_word))
            if (read >= OLD_AFTER_S) add(note(R.string.datastore_old_read, age(read)))
        }
        return DatastorePanel(lines = head + answerLines(answer, read))
    }
    val why = when (failure) {
        DatastoreFailure.NoWord -> if (reach == HubReach.Busy) R.string.ent_db_busy else R.string.datastore_no_word
        DatastoreFailure.WrongCertificate -> R.string.datastore_certificate
        DatastoreFailure.NoPermission -> R.string.datastore_permission
        else -> R.string.datastore_unreached_now
    }
    // only a move that was running without a stop reason, and was read lately, explains a Hub that is silent
    val moving = running(answer, read)
    val head = buildList {
        add(note(why))
        if (moving && failure == DatastoreFailure.Unreached) add(note(R.string.datastore_expected))
        add(note(R.string.datastore_said, age(read)))
    }
    return DatastorePanel(lines = head + answerLines(answer, read))
}
