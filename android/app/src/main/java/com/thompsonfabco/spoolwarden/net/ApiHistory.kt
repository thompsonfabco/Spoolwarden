/**
 * Intake history, share corrections, event polling, activity feed, health, and CSV export endpoints on [Api].
 *
 * What lives here:
 * - Intake history & revisions: [Api.intakeHistory], [Api.intakeRecord], [Api.intakePhoto], [Api.reviseIntake],
 *   [Api.applyProposal], [Api.applyValues], [Api.undoIntake].
 * - Share corrections: [Api.shareCorrections], [Api.corrections], [Api.removeCorrection].
 * - Events, activity, health & export: [Api.events], [Api.activity], [Api.undoEvent], [Api.health],
 *   [Api.usageByMonth], [Api.exportCsv].
 *
 * How to add an endpoint:
 * - Add the path segments to [ApiEndpoints], add any DTOs to `HistoryModels.kt`, add the `internal` implementation
 *   here, and expose the 1-line delegating method on [Api].
 */
package com.thompsonfabco.spoolwarden.net

import com.thompsonfabco.spoolwarden.alerts.AlertParsing
import com.thompsonfabco.spoolwarden.alerts.EventsAnswer
import com.thompsonfabco.spoolwarden.alerts.EventsQuery
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.put
import java.io.File
import java.io.IOException

private fun Api.history(vararg rest: String) = request(ApiEndpoints.intakeHistory(*rest))

internal suspend fun intakeHistory(api: Api): IntakeHistory = with(api) {
    decode(call(history().get()))
}

internal suspend fun intakeRecord(api: Api, id: String): HistoryRecord = with(api) {
    decode(call(history(id).get()))
}

/** Photo [n] (1-based) of record [id], as JPEG bytes; 404 `not_found` when there is none. */
internal suspend fun intakePhoto(api: Api, id: String, n: Int): ByteArray = with(api) {
    withContext(Dispatchers.IO) {
        val request = history(id, "photos", n.toString()).get().build()
        execute(request, null).use { resp ->
            if (!resp.isSuccessful) throw errorFor(resp.code, resp.body.string(), request.header("Authorization"))
            try {
                resp.body.bytes()
            } catch (e: IOException) {
                throw offline("The connection to the Hub was lost: ${e.message}")
            }
        }
    }
}

/** Asks the AI again with the record's photos and [note]; writes nothing. 409 `ai_off`, 429 `daily_cap`. */
internal suspend fun reviseIntake(api: Api, id: String, note: String, item: Int?): RevisionProposal = with(api) {
    val body = buildJsonObject {
        put("note", note)
        item?.let { put("item", it) }
    }
    decode(call(history(id, "revise").post(body.toBody()), ApiEndpoints.SLOW_READ_S))
}

/** Accepts an AI proposal as shown; 409 `stale` when the record changed since. */
internal suspend fun applyProposal(api: Api, id: String, proposal: String): HistoryRecord = with(api) {
    decode(call(history(id, "apply").post(buildJsonObject { put("proposal", proposal) }.toBody())))
}

/** Edits by hand: [values] is any subset of the item's fields; [spoolIds] null = every spool of the item. */
internal suspend fun applyValues(
    api: Api,
    id: String,
    item: Int,
    values: JsonObject,
    spoolIds: List<Int>?,
): HistoryRecord = with(api) {
    val body = buildJsonObject {
        put("item", item)
        put("values", values)
        spoolIds?.let { ids -> put("spool_ids", JsonArray(ids.map { JsonPrimitive(it) })) }
    }
    decode(call(history(id, "apply").post(body.toBody())))
}

/** Undoes [revision], the newest not undone yet; 409 `not_latest` otherwise. */
internal suspend fun undoIntake(api: Api, id: String, revision: Int): HistoryRecord = with(api) {
    decode(call(history(id, "undo").post(buildJsonObject { put("revision", revision) }.toBody())))
}

/** Whether Share corrections is on (`GET api/intake/share-corrections`: the state only, it is switched on the Hub page). */
internal suspend fun shareCorrections(api: Api): ShareState = with(api) {
    decode(call(request(ApiEndpoints.INTAKE_SHARE_CORRECTIONS).get()))
}

/**
 * The corrections waiting on the reader (`GET api/label-reader/corrections`). An entry the app cannot read is left out;
 * [CorrectionsWaiting.count] is the Hub's own count. 503 `unreachable` when the reader does not answer.
 */
internal suspend fun corrections(api: Api): CorrectionsWaiting = with(api) {
    val body = call(request(ApiEndpoints.LABEL_READER_CORRECTIONS).get()).jsonObject
    val entries = body["entries"]?.let { it as? JsonArray }.orEmpty().mapNotNull {
        try {
            decode<CorrectionEntry>(it)
        } catch (_: Exception) {
            null
        }
    }
    val notQueued = body["not_queued"]?.let { it as? JsonArray }.orEmpty().mapNotNull {
        try {
            decode<NotQueuedCorrection>(it)
        } catch (_: Exception) {
            null
        }
    }
    val bytes = (body["bytes"] as? JsonPrimitive)?.contentOrNull?.toDoubleOrNull()?.toLong() ?: 0L
    val count = (body["count"] as? JsonPrimitive)?.contentOrNull?.toDoubleOrNull()?.toInt() ?: entries.size
    CorrectionsWaiting(count, bytes, entries, notQueued)
}

/** Takes correction [id] out of the reader's queue; the record it came from is unchanged. 404 `not_found` when it is gone. */
internal suspend fun removeCorrection(api: Api, id: String) {
    with(api) { call(request(ApiEndpoints.removeCorrection(id)).post(emptyBody())) }
}

/**
 * `GET api/events`: waits up to `q.waitS` seconds (at most 55) for an event after the cursor, so the call's timeout is
 * longer than the wait. 404 `not_found` is a Hub without alerts; 401 is a revoked token.
 */
internal suspend fun events(api: Api, q: EventsQuery): EventsAnswer = with(api) {
    val req = request(ApiEndpoints.EVENTS) {
        q.since?.let { addQueryParameter("since", it.toString()) }
        q.sinceAt?.let { addQueryParameter("since_at", it) }
        addQueryParameter("wait", q.waitS.toString())
        if (q.alertOnly) addQueryParameter("alert", "1")
        q.limit?.let { addQueryParameter("limit", it.toString()) }
    }
    AlertParsing.events(call(req.get(), if (q.waitS > 0) q.waitS + ApiEndpoints.EVENTS_EXTRA_S else null))
}

/**
 * `GET api/events?activity=1`: what was done, newest first, with each event's `undo`. [subject] is `spool:<id>`;
 * [limit] at most that many, the NEWEST ones (`newest`; an older Hub ignores it and answers its first [limit] by `limit`).
 * Only the events that name [subject] are kept, because an older Hub ignores the filter.
 */
internal suspend fun activity(api: Api, subject: String?, limit: Int): List<ActivityEvent> = with(api) {
    val req = request(ApiEndpoints.EVENTS) {
        addQueryParameter("activity", "1")
        subject?.let { addQueryParameter("subject", it) }
        addQueryParameter("newest", limit.coerceIn(1, 1000).toString())
        addQueryParameter("limit", limit.toString())
    }
    HistoryWire.events(call(req.get()), subject)
}

/**
 * `POST api/events/{id}/undo`. 409 `changed_since`, `too_old`, `already_undone` or `not_undoable` is an [ApiError]
 * whose `message` is the Hub's sentence; 404 `not_found` is an older Hub (or an event the Hub no longer has).
 */
internal suspend fun undoEvent(api: Api, id: Long): UndoAnswer = with(api) {
    HistoryWire.undo(call(request(ApiEndpoints.undoEvent(id)).post(emptyBody())))
}

/** `GET api/health`: [days] is 7 or 30; null when the Hub has no such call (an older Hub, 404), so the table is hidden. */
internal suspend fun health(api: Api, days: Int): HealthAnswer? = with(api) {
    try {
        HistoryWire.health(call(request(ApiEndpoints.HEALTH) { addQueryParameter("days", days.toString()) }.get()))
    } catch (e: ApiError) {
        if (e.status == 404) null else throw e
    }
}

/** `GET api/printers/{id}/usage?by=month`; null when the Hub has no such view (an older Hub: no `months`). */
internal suspend fun usageByMonth(api: Api, id: String): List<UsageMonth>? = with(api) {
    val req = request(ApiEndpoints.printerUsage(id)) { addQueryParameter("by", "month") }
    val answer = call(req.get())
    if ((answer as? JsonObject)?.get("months") is JsonArray) HistoryWire.months(answer) else null
}

/**
 * `GET api/export/{set}.csv` into [to] (`usage` takes [days] and [printer]; `recent` and `inventory-spools` take
 * neither): the file is written beside it and only then put in place, so a cut download leaves nothing. 404 is an
 * older Hub; for `inventory-spools` the 0.7.x name `spoolman-spools` is asked then, so a 0.7.7 Hub still exports.
 */
internal suspend fun exportCsv(api: Api, set: String, to: File, days: Int?, printer: String?) {
    try {
        exportCsvSet(api, set, to, days, printer)
    } catch (e: ApiError) {
        if (set != ApiEndpoints.SPOOLS_CSV || e.status != 404) throw e
        exportCsvSet(api, ApiEndpoints.SPOOLS_CSV_LEGACY, to, days, printer)
    }
}

private suspend fun exportCsvSet(api: Api, set: String, to: File, days: Int?, printer: String?) {
    with(api) {
        val part = File(to.parentFile, to.name + ".part")
        try {
            withContext(Dispatchers.IO) {
                val req = request(ApiEndpoints.exportCsv(set)) {
                    days?.let { addQueryParameter("days", it.toString()) }
                    printer?.let { addQueryParameter("printer", it) }
                }.get().build()
                execute(req, ApiEndpoints.DOWNLOAD_S).use { resp ->
                    if (!resp.isSuccessful) throw errorFor(resp.code, resp.body.string(), req.header("Authorization"))
                    resp.body.byteStream().use { src -> copyToDisk(src, part, check = { ensureActive() }) { } }
                }
                to.delete()
                if (!part.renameTo(to)) throw storageError("Could not write ${to.name}")
            }
        } finally {
            part.delete()
        }
    }
}
