/**
 * Intake history, label-reader corrections, activity events, undo, health, and monthly usage DTOs.
 *
 * What lives here:
 * - Intake history & revision models ([HistorySpool], [HistorySummary], [IntakeHistory], [HistoryRead],
 *   [HistorySaved], [HistoryChange], [HistoryFilaments], [HistoryRevision], [HistoryRecord], [RecordShare],
 *   [RevisionProposal]).
 * - Share-corrections models ([ShareState], [CorrectionEntry], [NotQueuedCorrection], [CorrectionsWaiting]).
 * - Activity feed, undo, health, and monthly usage models ([UndoWhyNot], [UndoState], [ActivityEvent],
 *   [UndoAnswer], [HealthCheck], [HealthChange], [HealthAnswer], [UsageMonth], and [HistoryWire]).
 *
 * How to add a DTO:
 * - Add `@Serializable` or `HistoryWire`-parsed history/analytics DTOs here in `com.thompsonfabco.filamentkit.net`,
 *   and add corresponding `Api` extension methods in `ApiHistory.kt`.
 */
package com.thompsonfabco.filamentkit.net

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.longOrNull

/** One spool of an intake record, as it is now. */
@Serializable
data class HistorySpool(
    @Serializable(with = LenientNullableInt::class) @SerialName("spool_id") val spoolId: Int? = null,
    @Serializable(with = LenientNullableInt::class) @SerialName("filament_id") val filamentId: Int? = null,
    val vendor: String? = null,
    val name: String? = null,
    val material: String? = null,
    @SerialName("color_hex") val colorHex: String? = null,
)

/**
 * A record of `GET /api/intake/history` (the summary). [state]: `detected` (as first saved), `revised_ai`, `edited`.
 * [source]: `phone`, `web`, `station` or `cli`. [photos]: how many photos it keeps (0: saved by hand).
 */
@Serializable
data class HistorySummary(
    val id: String,
    val at: String = "",
    val source: String = "",
    val state: String = "detected",
    @Serializable(with = LenientInt::class) val photos: Int = 0,
    val undoable: Boolean = false,
    val spools: List<HistorySpool> = emptyList(),
)

/** `GET /api/intake/history`. [ai]: label reading is on (the note box works). [photoBytes]: the photos' disk use. */
@Serializable
data class IntakeHistory(
    @Serializable(with = LenientInt::class) val keep: Int = 0,
    @Serializable(with = LenientInt::class) val count: Int = 0,
    @Serializable(with = LenientNullableLong::class) @SerialName("photo_bytes") val photoBytes: Long? = null,
    val ai: Boolean = false,
    val records: List<HistorySummary> = emptyList(),
)

/** What the read returned; null in a record saved by hand. */
@Serializable
data class HistoryRead(val items: List<JsonObject> = emptyList(), val hint: String? = null)

/** One item as saved: [values] are the add's item fields (vendor, name, material, nozzle, ...). */
@Serializable
data class HistorySaved(
    @Serializable(with = LenientInt::class) val item: Int = 0,
    @SerialName("spool_ids") val spoolIds: List<Int> = emptyList(),
    val values: JsonObject = JsonObject(emptyMap()),
)

@Serializable
data class HistoryChange(
    @Serializable(with = LenientNullableInt::class) @SerialName("spool_id") val spoolId: Int? = null,
    val field: String = "",
    val old: JsonElement? = null,
    val new: JsonElement? = null,
)

/** A re-link: the spools moved from filament [from] to [to]; [orphaned] filaments are left with no spools. */
@Serializable
data class HistoryFilaments(
    @Serializable(with = LenientNullableInt::class) val from: Int? = null,
    @Serializable(with = LenientNullableInt::class) val to: Int? = null,
    val created: Boolean = false,
    val orphaned: List<Int> = emptyList(),
    /** After an undo: the copy of the filament the spools went to, and the filaments the undo left without spools. */
    @Serializable(with = LenientNullableInt::class) @SerialName("undo_to") val undoTo: Int? = null,
    @SerialName("orphaned_by_undo") val orphanedByUndo: List<Int> = emptyList(),
)

/** [by]: `ai` or `hand`. */
@Serializable
data class HistoryRevision(
    @Serializable(with = LenientInt::class) val n: Int = 0,
    val at: String = "",
    val by: String = "",
    val device: String? = null,
    val note: String? = null,
    val changes: List<HistoryChange> = emptyList(),
    val filaments: HistoryFilaments? = null,
    val undone: Boolean = false,
)

/** `GET /api/intake/history/{id}` and the reply of apply / undo: the summary plus the details. */
@Serializable
data class HistoryRecord(
    val id: String,
    val at: String = "",
    val source: String = "",
    val state: String = "detected",
    @Serializable(with = LenientInt::class) val photos: Int = 0,
    val undoable: Boolean = false,
    val spools: List<HistorySpool> = emptyList(),
    val read: HistoryRead? = null,
    val saved: List<HistorySaved> = emptyList(),
    @Serializable(with = LenientDouble::class) val weight: Double? = null,
    val tag: String? = null,
    val revisions: List<HistoryRevision> = emptyList(),
    /** Where the record's correction stands for Share corrections (null: an older Hub that has none). */
    val share: RecordShare? = null,
)

/**
 * A record's correction for Share corrections (`share` of a history record): [state] `waiting` (kept on the reader),
 * `not_queued` (the reader did not take it; [reason] says why) or `none`; [entries]: how many items wait.
 */
@Serializable
data class RecordShare(
    val state: String = "none",
    val reason: String? = null,
    @Serializable(with = LenientInt::class) val entries: Int = 0,
)

/**
 * `GET /api/intake/share-corrections` (Hub stage V1.2): the Hub's setting ([saved]), the reader's own ([actual], null when
 * it does not say), whether they differ and how many corrections wait ([count], null when unknown). [reason] is why the
 * setting cannot work now: `off`, `not_installed`, `too_old` or `no_answer`.
 */
@Serializable
data class ShareState(
    val saved: Boolean = false,
    val actual: Boolean? = null,
    val differs: Boolean = false,
    @Serializable(with = LenientNullableInt::class) val count: Int? = null,
    val reason: String? = null,
) {
    /**
     * Corrections are being kept: the reader's own answer ([actual]) when it gave one; otherwise the Hub's setting with
     * nothing but a silent reader stopping it (a silent one shows as "not queued").
     */
    val on: Boolean get() = actual ?: (saved && (reason == null || reason == "no_answer"))
}

/** One correction waiting on the reader (`entries` of `GET /api/label-reader/corrections`; the reader's own summary). */
@Serializable
data class CorrectionEntry(
    @Serializable(with = TextId::class) val id: String,
    @SerialName("created_at") val createdAt: String = "",
    val predicted: JsonObject = JsonObject(emptyMap()),
    val corrected: JsonObject = JsonObject(emptyMap()),
    @Serializable(with = LenientText::class) val note: String? = null,
    @Serializable(with = LenientInt::class) val photos: Int = 0,
    /** The Hub's record (or `<record>.<n>` for a later item of it). */
    @Serializable(with = LenientText::class) val record: String? = null,
    /** Which reader's reading was corrected: `local` or `cloud` (null: the reader did not say). */
    @Serializable(with = LenientText::class) val source: String? = null,
    @Serializable(with = LenientText::class) @SerialName("thumbnail_b64") val thumbnail: String? = null,
)

/** A record whose correction the reader did not take (not counted, not sent): [name], [at], and why. */
@Serializable
data class NotQueuedCorrection(
    val record: String = "",
    @Serializable(with = LenientText::class) val at: String? = null,
    @Serializable(with = LenientText::class) val name: String? = null,
    val reason: String = "",
)

/** `GET /api/label-reader/corrections`: what waits on the reader, its size in [bytes] and the records it did not take. */
data class CorrectionsWaiting(
    val count: Int,
    val bytes: Long,
    val entries: List<CorrectionEntry>,
    val notQueued: List<NotQueuedCorrection>,
)

/** `POST .../revise`: the AI's proposal for [item], nothing written yet. [changes] are the fields that differ. */
@Serializable
data class RevisionProposal(
    val proposal: String,
    @Serializable(with = LenientInt::class) val item: Int = 0,
    val before: JsonObject = JsonObject(emptyMap()),
    val after: JsonObject = JsonObject(emptyMap()),
    val changes: List<String> = emptyList(),
    @SerialName("no_photo") val noPhoto: Boolean = false,
    /** Who read again: "local" or "cloud" (null: an older server), how sure (local), and the server's note. */
    val reader: String? = null,
    @Serializable(with = LenientDouble::class) val confidence: Double? = null,
    val note: String? = null,
)

/** Why the Hub refuses an undo (`why_not`, also the `error` of a 409 `POST api/events/{id}/undo`). */
object UndoWhyNot {
    const val CHANGED_SINCE = "changed_since"
    const val TOO_OLD = "too_old"
    const val ALREADY_UNDONE = "already_undone"
    const val NOT_UNDOABLE = "not_undoable"
}

/** An event's `undo`: [possible] with the time the Hub allows it until, or the [whyNot] it cannot be undone. */
data class UndoState(val possible: Boolean, val until: String?, val whyNot: String?)

/**
 * One event of `GET api/events?activity=1`. [who] is the actor's name (its type when it has none), [text] the Hub's
 * sentence for it. [undo] is null when the Hub sent none (an older Hub: nothing can be undone from the app).
 */
data class ActivityEvent(
    val id: Long,
    val at: String,
    val atMillis: Long?,
    val kind: String,
    val who: String,
    val text: String,
    val subject: String?,
    val undo: UndoState?,
    val undone: Boolean,
    val undoOf: Long?,
) {
    /** The row keeps Undo while the Hub allows it. */
    val canUndo: Boolean get() = undo?.possible == true && !undone
}

/** `POST api/events/{id}/undo` 200: [event] is the new event's id, [note] what the Hub adds (a load or unload). */
data class UndoAnswer(val undone: Boolean, val eventId: Long?, val note: String?)

/** One check of `GET api/health`: [now] is `ok`, `look` or `bad`. */
data class HealthCheck(val key: String, val group: String, val text: String, val now: String)

/** One change of state of a check: [from] and [to] are `ok`, `look` or `bad`. */
data class HealthChange(val at: String, val atMillis: Long?, val key: String, val text: String, val from: String, val to: String)

/** `GET api/health`: [since] is when history starts, when the Hub says (the days before it are empty). */
data class HealthAnswer(
    val from: String?,
    val to: String?,
    val since: String?,
    val checks: List<HealthCheck>,
    val changes: List<HealthChange>,
)

/** One month of `GET api/printers/{id}/usage?by=month`. */
data class UsageMonth(
    /** `2026-11`. */
    val month: String,
    val grams: Double,
    val prints: Int,
    val unfinishedPrints: Int,
    val topMaterial: String?,
)

object HistoryWire {
    fun event(element: JsonElement): ActivityEvent? {
        val o = element as? JsonObject ?: return null
        val id = o.long("id") ?: return null
        val actor = o["actor"] as? JsonObject
        val subject = o["subject"] as? JsonObject
        val subjectType = subject?.str("type")?.takeIf { it.isNotBlank() }
        val at = o.str("at").orEmpty()
        return ActivityEvent(
            id = id,
            at = at,
            atMillis = runCatching { java.time.Instant.parse(at).toEpochMilli() }.getOrNull(),
            kind = o.str("kind").orEmpty(),
            who = actor?.str("name")?.takeIf { it.isNotBlank() } ?: actor?.str("type").orEmpty(),
            text = o.str("text")?.takeIf { it.isNotBlank() } ?: o.str("title").orEmpty(),
            subject = subjectType?.let { t -> "$t:${subject.str("id").orEmpty()}" },
            undo = (o["undo"] as? JsonObject)?.let { u ->
                UndoState(u.bool("possible") ?: false, u.str("until")?.takeIf { it.isNotBlank() }, u.str("why_not")?.takeIf { it.isNotBlank() })
            },
            undone = o.bool("undone") ?: false,
            undoOf = o.long("undo_of"),
        )
    }

    /**
     * The events of an answer, newest first. An older Hub ignores `subject` and sends every event, so when [subject] is
     * given only the events that name it are kept.
     */
    fun events(root: JsonElement, subject: String? = null): List<ActivityEvent> =
        ((root as? JsonObject)?.get("events") as? JsonArray).orEmpty().mapNotNull(::event)
            .filter { subject == null || it.subject == subject }
            .sortedByDescending { it.id }

    fun undo(root: JsonElement): UndoAnswer {
        val o = root as? JsonObject ?: JsonObject(emptyMap())
        val ev = o["event"]
        return UndoAnswer(
            undone = o.bool("undone") ?: true,
            eventId = (ev as? JsonObject)?.long("id") ?: (ev as? JsonPrimitive)?.longOrNull,
            note = o.str("note")?.takeIf { it.isNotBlank() },
        )
    }

    fun health(root: JsonElement): HealthAnswer {
        val o = root as? JsonObject ?: JsonObject(emptyMap())
        return HealthAnswer(
            from = o.str("from"),
            to = o.str("to"),
            since = o.str("since")?.takeIf { it.isNotBlank() },
            checks = o.objects("checks").mapNotNull { c ->
                val key = c.str("key") ?: return@mapNotNull null
                HealthCheck(key, c.str("group").orEmpty(), c.str("text").orEmpty(), c.str("now") ?: "ok")
            },
            changes = o.objects("changes").mapNotNull { c ->
                val key = c.str("key") ?: return@mapNotNull null
                val at = c.str("at").orEmpty()
                HealthChange(
                    at, runCatching { java.time.Instant.parse(at).toEpochMilli() }.getOrNull(),
                    key, c.str("text").orEmpty(), c.str("from") ?: "ok", c.str("to") ?: "ok",
                )
            },
        )
    }

    /** The months of `usage?by=month`, newest first; a row without a month is dropped. */
    fun months(root: JsonElement): List<UsageMonth> =
        (root as? JsonObject)?.objects("months").orEmpty().mapNotNull { m ->
            val month = m.str("month")?.takeIf { it.isNotBlank() } ?: return@mapNotNull null
            UsageMonth(
                month = month,
                grams = (m["grams"] as? JsonPrimitive)?.doubleOrNull ?: 0.0,
                prints = m.long("prints")?.toInt() ?: 0,
                unfinishedPrints = m.long("unfinished_prints")?.toInt() ?: 0,
                topMaterial = m.str("top_material")?.takeIf { it.isNotBlank() },
            )
        }.sortedByDescending { it.month }
}
