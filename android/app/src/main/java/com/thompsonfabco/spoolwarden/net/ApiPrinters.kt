/**
 * Printer management, camera URLs, slot load/unload/clear, Auto-load, slot mapping, manual mapping, and usage
 * endpoints on [Api].
 *
 * What lives here:
 * - Printers & discovery: [Api.printers], [Api.addPrinter], [Api.addKlipperPrinter], [Api.testKlipperPrinter],
 *   [Api.scanKlipper], [Api.printer], [Api.editPrinter], [Api.removePrinter], [Api.command], [Api.cameraHlsUrl],
 *   [Api.cameraMjpegUrl].
 * - Slot mapping & manual mapping: [Api.startMap], [Api.mapStatus], [Api.printerReport], [Api.manualStart],
 *   [Api.manualState], [Api.manualConfirm], [Api.manualSkip], [Api.manualStop], [Api.manualOffer].
 * - Slot operations & usage: [Api.load], [Api.autoLoad], [Api.autoChoose], [Api.autoCancel], [Api.unload],
 *   [Api.clearSlot], [Api.usage], [Api.undoUsage].
 *
 * How to add an endpoint:
 * - Add the path segments to [ApiEndpoints], add any DTOs to `PrinterModels.kt`, add the `internal` implementation
 *   here, and expose the 1-line delegating method on [Api].
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put

internal suspend fun printers(api: Api): List<Printer> = with(api) {
    call(request(ApiEndpoints.PRINTERS).get()).jsonObject["printers"]?.jsonArray.orEmpty().map { decode(it) }
}

/**
 * Sets up (or re-keys) a printer: a found one by its [serial], or one typed by its [address] (then [serial] is
 * optional). [accessCode] goes only into this request body; it is never kept or logged.
 */
internal suspend fun addPrinter(
    api: Api,
    serial: String?,
    accessCode: String,
    name: String?,
    address: String?,
): Printer = with(api) {
    val body = buildJsonObject {
        serial?.takeIf { it.isNotBlank() }?.let { put("serial", it) }
        address?.takeIf { it.isNotBlank() }?.let { put("address", it) }
        put("access_code", accessCode)
        name?.takeIf { it.isNotBlank() }?.let { put("name", it) }
    }
    val printer = call(request(ApiEndpoints.PRINTERS).post(body.toBody())).jsonObject["printer"]
        ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return the printer")
    decode(printer)
}

/** Adds a Klipper printer by the address of its Moonraker; the API key is set afterwards, from the printer's own screen. */
internal suspend fun addKlipperPrinter(
    api: Api,
    host: String,
    port: Int,
    name: String?,
    apiKey: String?,
): Printer = with(api) {
    val body = buildJsonObject {
        put("family", "klipper")
        put("host", host)
        put("port", port)
        name?.takeIf { it.isNotBlank() }?.let { put("name", it) }
        apiKey?.takeIf { it.isNotBlank() }?.let { put("api_key", it) }
    }
    val answer = call(request(ApiEndpoints.PRINTERS).post(body.toBody())).jsonObject
    val printer = answer["printer"]
        ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return the printer")
    // the listener's note sits beside the printer in the answer; it travels with the printer to the screen
    val note = answer.listenerNote()
    decode<Printer>(printer).copy(listener = note?.text, listenerHandOff = note?.handOff == true)
}

/** The Klipper listener's note of an add or forget answer, or null when the Hub sent none (older Hubs). */
private fun JsonObject.listenerNote(): ListenerNote? {
    val text = (this["listener"] as? JsonPrimitive)?.contentOrNull?.takeIf { it.isNotBlank() } ?: return null
    return ListenerNote(text, handOff = !(this["console_path"] as? JsonPrimitive)?.contentOrNull.isNullOrBlank())
}

/**
 * Asks the Hub whether a Klipper printer answers at [host]:[port]; nothing is saved. A refusal (a bad address or
 * port, an API key wanted or refused, the Klipper module off) is an [ApiError] with the Hub's own message. The
 * [apiKey] goes only into this request body.
 */
internal suspend fun testKlipperPrinter(api: Api, host: String, port: Int, apiKey: String?): Boolean = with(api) {
    val body = buildJsonObject {
        put("family", "klipper")
        put("host", host)
        put("port", port)
        apiKey?.takeIf { it.isNotBlank() }?.let { put("api_key", it) }
    }
    val reachable = call(request(ApiEndpoints.PRINTERS_TEST).post(body.toBody()), ApiEndpoints.SLOW_READ_S).jsonObject["reachable"]
    (reachable as? JsonPrimitive)?.booleanOrNull
        ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not say whether the printer answered")
}

/**
 * The Hub's scan for Moonraker on [subnet] (its own /24 when null or blank). A refusal (a bad or too large network,
 * a scan already running, the Klipper module off) is an [ApiError] with the Hub's own message.
 */
internal suspend fun scanKlipper(api: Api, subnet: String?): List<KlipperFound> = with(api) {
    val body = buildJsonObject { subnet?.trim()?.takeIf { it.isNotEmpty() }?.let { put("subnet", it) } }
    call(request(ApiEndpoints.PRINTERS_SCAN).post(body.toBody()), ApiEndpoints.SLOW_READ_S)
        .jsonObject["found"]?.jsonArray.orEmpty().map { decode(it) }
}

internal suspend fun printer(api: Api, id: String): PrinterDetail = with(api) {
    decode(call(request(ApiEndpoints.printer(id)).get()))
}

/**
 * Changes a printer: [changes] holds one or more of name, address, port, access_code, api_key, unpin. A secret in
 * it goes only into this request body; it is never kept or logged.
 */
internal suspend fun editPrinter(api: Api, id: String, changes: JsonObject): PrinterEditResult = with(api) {
    decode(call(request(ApiEndpoints.printer(id)).patch(changes.toBody())))
}

/** Forgets a printer (its entry and connection). */
internal suspend fun removePrinter(api: Api, id: String) {
    removePrinterNoted(api, id)
}

/** Forgets a printer and returns what the Hub's Klipper listener did about it (a note), or null. */
internal suspend fun removePrinterNoted(api: Api, id: String): ListenerNote? =
    with(api) { (call(request(ApiEndpoints.printer(id)).delete()) as? JsonObject)?.listenerNote() }

/** [action] is `pause`, `resume`, `stop`, `light_on` or `light_off`. */
internal suspend fun command(api: Api, id: String, action: String): CommandResult = with(api) {
    val body = buildJsonObject { put("action", action) }
    decode(call(request(ApiEndpoints.printerCommand(id)).post(body.toBody())))
}

internal fun cameraHlsUrl(api: Api, id: String): String =
    api.request(ApiEndpoints.printerCameraHls(id)).build().url.toString()

internal fun cameraMjpegUrl(api: Api, id: String): String =
    api.request(ApiEndpoints.printerCameraMjpeg(id)).build().url.toString()

/** Starts the slot test + calibration job; 409 `already_running` while one runs. */
internal suspend fun startMap(api: Api, id: String): String = with(api) {
    call(request(ApiEndpoints.printerMap(id)).post(emptyBody()))
        .jsonObject["job_id"]?.jsonPrimitive?.contentOrNull
        ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return a job")
}

internal suspend fun mapStatus(api: Api, id: String): MapStatus = with(api) {
    decode(call(request(ApiEndpoints.printerMap(id)).get()))
}

/** Builds a printer report now (Bambu printers; refused for a Klipper one); the server keeps a copy too. */
internal suspend fun printerReport(api: Api, id: String): PrinterReport = with(api) {
    decode(call(request(ApiEndpoints.printerReport(id)).post(buildJsonObject { }.toBody())))
}

private fun Api.manual(id: String, vararg rest: String) = request(ApiEndpoints.printerManualMap(id, *rest))

/** Opens the session, or joins the one already open (another device or the setup page). */
internal suspend fun manualStart(api: Api, id: String): ManualMapState = with(api) {
    decode(call(manual(id, "start").post(buildJsonObject { }.toBody())))
}

/** 404 `none` when no session was started for this printer since the server started. */
internal suspend fun manualState(api: Api, id: String): ManualMapState = with(api) {
    decode(call(manual(id).get()))
}

/** 409 `stale` when the session moved on (another device answered, or the load no longer shows). */
internal suspend fun manualConfirm(
    api: Api,
    id: String,
    session: String,
    position: String,
    reported: JsonObject,
    nozzle: String?,
    byHand: Boolean,
): ManualMapState = with(api) {
    val body = buildJsonObject {
        put("session", session)
        put("position", position)
        put("reported", reported)
        if (nozzle != null) put("nozzle", nozzle) else put("nozzle", JsonNull)
        if (byHand) put("by_hand", true)
    }
    decode(call(manual(id, "confirm").post(body.toBody())))
}

internal suspend fun manualSkip(api: Api, id: String, session: String, position: String): ManualMapState = with(api) {
    decode(
        call(manual(id, "skip").post(buildJsonObject { put("session", session); put("position", position) }.toBody())),
    )
}

internal suspend fun manualStop(api: Api, id: String, session: String): ManualMapState = with(api) {
    decode(call(manual(id, "stop").post(buildJsonObject { put("session", session) }.toBody())))
}

internal suspend fun manualOffer(api: Api, id: String, share: Boolean): ManualOfferAnswer = with(api) {
    decode(call(manual(id, "offer").post(buildJsonObject { put("share", share) }.toBody())))
}

internal suspend fun load(api: Api, id: String, label: String, spoolId: Int, dryRun: Boolean): LoadResult = with(api) {
    val body = buildJsonObject {
        put("spool_id", spoolId)
        put("dry_run", dryRun)
    }
    decode(call(request(ApiEndpoints.printerSlotLoad(id, label)).post(body.toBody())))
}

/**
 * Auto: the spool goes to whichever slot of the printer gets one (A6). [dryRun] says which slots would be watched and
 * what it replaces; 409 `auto_not_possible` when the printer has no slots the Hub can watch.
 */
internal suspend fun autoLoad(api: Api, printerId: String, spoolId: Int, dryRun: Boolean): AutoLoadResult = with(api) {
    val body = buildJsonObject {
        put("spool_id", spoolId)
        put("dry_run", dryRun)
    }
    AutoLoadResult.parse(call(request(ApiEndpoints.printerAutoLoad(printerId)).post(body.toBody())))
}

/** Names the slot for an Auto in the state `choose`; the answer is a named load's. 409 `nothing_to_choose`. */
internal suspend fun autoChoose(api: Api, printerId: String, slot: String): LoadResult = with(api) {
    val body = buildJsonObject { put("slot", slot) }
    decode(call(request(ApiEndpoints.printerAutoChoose(printerId)).post(body.toBody())))
}

/** Stop waiting: ends the printer's Auto. True when it was cancelled; 409 `not_waiting` when none was waiting. */
internal suspend fun autoCancel(api: Api, printerId: String): Boolean = with(api) {
    (call(request(ApiEndpoints.printerAutoCancel(printerId)).post(emptyBody())) as? JsonObject)
        ?.get("cancelled")?.jsonPrimitive?.booleanOrNull == true
}

internal suspend fun unload(api: Api, id: String, label: String, dryRun: Boolean): UnloadResult = with(api) {
    val body = buildJsonObject { put("dry_run", dryRun) }
    decode(call(request(ApiEndpoints.printerSlotUnload(id, label)).post(body.toBody())))
}

/**
 * Clears a slot: the Hub forgets which spool is in it. [dryRun] says what would happen and changes
 * nothing. Offered on every slot, whether a spool is recorded there or not.
 */
internal suspend fun clearSlot(api: Api, printerId: String, label: String, dryRun: Boolean): ClearResult = with(api) {
    val body = buildJsonObject { put("dry_run", dryRun) }
    KitWire.clear(call(request(ApiEndpoints.printerSlotClear(printerId, label)).post(body.toBody())))
}

/** Newest first (the server's order). */
internal suspend fun usage(api: Api, id: String, days: Int): List<UsageEntry> = with(api) {
    val req = request(ApiEndpoints.printerUsage(id)) { addQueryParameter("days", days.toString()) }
    call(req.get()).jsonObject["entries"]?.jsonArray.orEmpty().map { decode(it) }
}

internal suspend fun undoUsage(api: Api, entryId: String): UsageEntry = with(api) {
    val entry = call(request(ApiEndpoints.undoUsage(entryId)).post(emptyBody()))
        .jsonObject["entry"] ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return the entry")
    decode(entry)
}
