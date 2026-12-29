/**
 * Spool, NFC tag, label-intake, filament/vendor catalog, location, storage, and spool-label endpoints on [Api].
 *
 * What lives here:
 * - Label intake: [Api.read], [Api.retry], [Api.add].
 * - Tags & spools: [Api.tag], [Api.link], [Api.update], [Api.spoolById], [Api.search], [Api.spools],
 *   [Api.returnSpool], [Api.setHome], [Api.labelRoutes], [Api.labelSvg].
 * - Catalog & locations: [Api.filaments], [Api.filamentPage], [Api.vendors], [Api.locations], [Api.storage],
 *   [Api.locationList].
 *
 * How to add an endpoint:
 * - Add the path segments to [ApiEndpoints], add any DTOs to `SpoolModels.kt`, add the `internal` implementation
 *   here, and expose the 1-line delegating method on [Api].
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import okhttp3.MultipartBody
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.IOException

/** [photos] must already be prepared JPEGs. A read calls Claude, so it gets a long timeout. */
internal suspend fun read(api: Api, photos: List<ByteArray>, hint: String, tag: String?): ReadResult = with(api) {
    val form = MultipartBody.Builder().setType(MultipartBody.FORM)
    photos.forEachIndexed { i, jpeg ->
        form.addFormDataPart("photo", "photo${i + 1}.jpg", jpeg.toRequestBody(ApiEndpoints.JPEG))
    }
    form.addFormDataPart("hint", hint)
    if (tag != null) form.addFormDataPart("tag", tag)
    decode(call(request(ApiEndpoints.INTAKE_READ).post(form.build()), ApiEndpoints.SLOW_READ_S))
}

internal suspend fun retry(api: Api, readId: String): ReadResult = with(api) {
    decode(call(request(ApiEndpoints.intakeRetry(readId)).post(emptyBody()), ApiEndpoints.SLOW_READ_S))
}

/**
 * [items] are sent exactly as given (unknown fields included). [readId]: the label read the items came from, so the
 * server's intake record keeps its photos (null: added by hand).
 */
internal suspend fun add(api: Api, items: JsonArray, dryRun: Boolean, tag: String?, readId: String?): AddResult = with(api) {
    val body = buildJsonObject {
        put("items", items)
        put("dry_run", dryRun)
        tag?.let { put("tag", it) }
        readId?.let { put("read_id", it) }
    }
    decode(call(request(ApiEndpoints.INTAKE_ADD).post(body.toBody())))
}

/** The whole request goes inside `save_replay_v1`: an older Hub finds nothing to add there and refuses it. */
internal suspend fun save(api: Api, request: IntakeSave): AddResult = with(api) {
    decode(call(request(ApiEndpoints.INTAKE_ADD).post(buildJsonObject { put("save_replay_v1", request.body) }.toBody())))
}

/** The spool linked to tag [uid] (format `4:77:90:e`), or null. */
internal suspend fun tag(api: Api, uid: String): JsonObject? = with(api) {
    val spool = call(request(ApiEndpoints.tag(uid)).get()).jsonObject["spool"]
    if (spool == null || spool is JsonNull) null else spool.jsonObject
}

internal suspend fun link(
    api: Api,
    spoolId: Int,
    tag: String,
    force: Boolean,
    dryRun: Boolean,
    gross: Double?,
    location: String?,
): JsonObject = with(api) {
    val body = buildJsonObject {
        put("tag", tag)
        put("force", force)
        put("dry_run", dryRun)
        gross?.let { put("gross", it) }
        location?.let { put("location", it) }
    }
    spool(call(request(ApiEndpoints.spoolLink(spoolId)).post(body.toBody())))
}

/** Give at most one of [gross], [remaining] or [empty]; the server rejects a mix. */
internal suspend fun update(
    api: Api,
    spoolId: Int,
    gross: Double?,
    remaining: Double?,
    location: String?,
    empty: Boolean,
    dryRun: Boolean,
): JsonObject = with(api) {
    val body = buildJsonObject {
        gross?.let { put("gross", it) }
        remaining?.let { put("remaining", it) }
        location?.let { put("location", it) }
        if (empty) put("empty", true)
        put("dry_run", dryRun)
    }
    spool(call(request(ApiEndpoints.spool(spoolId)).patch(body.toBody())))
}

/** One spool by its number (`GET api/spools/{id}`); 404 `not_found` when the Hub has none. */
internal suspend fun spoolById(api: Api, id: Int): JsonObject = with(api) {
    spool(call(request(ApiEndpoints.spool(id)).get()))
}

/** The spool of a number-only label: the Hub answers 404 for a number that another spool had before. */
internal suspend fun spoolByLabelNumber(api: Api, id: Int): JsonObject = with(api) {
    spool(call(request(ApiEndpoints.spool(id)) { addQueryParameter("label", "number") }.get()))
}

internal suspend fun search(api: Api, q: String, sealedOnly: Boolean): List<JsonObject> = with(api) {
    val req = request(ApiEndpoints.SPOOLS) {
        addQueryParameter("q", q)
        if (sealedOnly) addQueryParameter("sealed", "1")
    }
    call(req.get()).jsonObject["spools"]?.jsonArray.orEmpty().map { it.jsonObject }
}

/** Spoolman's filaments (also ones without spools) whose vendor, name or material hold every word of [q]. */
internal suspend fun filaments(api: Api, q: String): List<FilamentChoice> = with(api) {
    val req = request(ApiEndpoints.FILAMENTS) { if (q.isNotBlank()) addQueryParameter("q", q.trim()) }
    call(req.get()).jsonObject["filaments"]?.jsonArray.orEmpty().map { decode(it) }
}

/** The first [limit] filaments for [q] and the number that match in all (the picker says how many more there are). */
internal suspend fun filamentPage(api: Api, q: String, limit: Int): FilamentPage = with(api) {
    val req = request(ApiEndpoints.FILAMENTS) {
        if (q.isNotBlank()) addQueryParameter("q", q.trim())
        addQueryParameter("limit", limit.toString())
    }
    val body = call(req.get()).jsonObject
    val rows = body["filaments"]?.jsonArray.orEmpty().map { decode<FilamentChoice>(it) }
    FilamentPage(rows, body["total"]?.jsonPrimitive?.intOrNull ?: rows.size)
}

internal suspend fun vendors(api: Api): List<VendorChoice> = with(api) {
    call(request(ApiEndpoints.VENDORS).get()).jsonObject["vendors"]?.jsonArray.orEmpty().map { decode(it) }
}

/** The Vendors editor needs both lists before it can resume editing after a denied read. */
internal suspend fun Api.inventoryVendors(): List<VendorChoice> = inventoryList(ApiEndpoints.VENDORS, "vendors")

internal suspend fun Api.inventoryFilaments(): List<FilamentChoice> = inventoryList(ApiEndpoints.FILAMENTS, "filaments")

private suspend inline fun <reified T> Api.inventoryList(path: List<String>, key: String): List<T> {
    val rows = (call(request(path).get()) as? JsonObject)?.get(key) as? JsonArray
        ?: throw ApiError(200, ApiError.BAD_RESPONSE, apiStandIn(200))
    return try {
        rows.map { decode<T>(it) }
    } catch (_: IllegalArgumentException) {
        throw ApiError(200, ApiError.BAD_RESPONSE, apiStandIn(200))
    }
}

internal suspend fun locations(api: Api): List<String> = with(api) {
    call(request(ApiEndpoints.LOCATIONS).get()).jsonObject["locations"]?.jsonArray.orEmpty()
        .map { it.jsonPrimitive.content }
}

/** `GET api/storage`: the locations with how full each is; null when the Hub has no such call (an older Hub, 404). */
internal suspend fun storage(api: Api): StorageAnswer? = with(api) {
    try {
        StorageWire.parse(call(request(ApiEndpoints.STORAGE).get()))
    } catch (e: ApiError) {
        if (e.status == 404) null else throw e
    }
}

/** The storage answer, or for an older Hub the names of `GET api/locations` alone. */
internal suspend fun locationList(api: Api): StorageAnswer = with(api) {
    storage() ?: StorageAnswer.ofNames(locations())
}

/**
 * Whether the Hub has the label routes (`GET api/spools/{id}/label.svg`, `GET /s/{id}`): Scan a label and Print a label
 * are absent until it has (05-android-app 16). Asked once per [Api] with a spool number no Hub has: a Hub that has the
 * route refuses it with its own `message`; one without it answers a 404 that is not the Hub's (INFERENCE, no Hub
 * with the route exists yet). A 5xx that carries the Hub's own `message` (a native Hub whose inventory refuses spool 0
 * answers 502 `spoolman_unreachable`) also proves the route took the request. A call that cannot tell (offline, a 5xx
 * that is not the Hub's) throws and nothing is remembered.
 */
internal suspend fun labelRoutes(api: Api): Boolean = with(api) {
    labelRoutesKnown?.let { return@with it }
    try {
        labelSvg(0, "62x29")
        true
    } catch (e: ApiError) {
        if (e.status == 404 && e.notFromHub) false
        else if (e.status in 400..499) true
        else if (e.status in 500..599 && !e.notFromHub) true
        else throw e
    }.also { labelRoutesKnown = it }
}

/** The label of spool [id] at [size] (`62x29`, `50x30`, `a4-63x34`, `a4-70x37` or `letter-66x25`) as the Hub draws it: SVG text. 404 `not_found`. */
internal suspend fun labelSvg(api: Api, id: Int, size: String): ByteArray = with(api) {
    withContext(Dispatchers.IO) {
        val request = request(ApiEndpoints.spoolLabelSvg(id)) { addQueryParameter("size", size) }.get().build()
        execute(request, null).use { resp ->
            if (!resp.isSuccessful) {
                val error = errorFor(resp.code, resp.body.string(), request.header("Authorization"))
                // a 404 that is not the Hub's own, for a spool that may well exist: the Hub has no label routes
                if (error.status == 404 && error.notFromHub && id > 0) labelRoutesKnown = false
                throw error
            }
            try {
                resp.body.bytes()
            } catch (e: IOException) {
                throw offline("The connection to the Hub was lost: ${e.message}")
            }
        }
    }
}

/** `GET api/spools`: [filter] is one of [SpoolFilter] (null: every spool that is not empty). */
internal suspend fun spools(api: Api, q: String, filter: String?): SpoolsAnswer = with(api) {
    val req = request(ApiEndpoints.SPOOLS) {
        if (q.isNotBlank()) addQueryParameter("q", q.trim())
        filter?.let { addQueryParameter("filter", it) }
    }
    KitWire.spools(call(req.get()))
}

/**
 * `POST api/spools/{id}/return`: sends a checked-out spool to its home. 409 `not_checked_out` and the
 * other refusals are an [ApiError] whose message is the Hub's; 404 is a Hub without the route.
 */
internal suspend fun returnSpool(api: Api, spoolId: Int): JsonObject = with(api) {
    spool(call(request(ApiEndpoints.spoolReturn(spoolId)).post(emptyBody())))
}

/** `PATCH api/spools/{id}` with `home`; 409 `not_checked_out`, 400 an unknown location. */
internal suspend fun setHome(api: Api, spoolId: Int, home: String): JsonObject = with(api) {
    spool(call(request(ApiEndpoints.spool(spoolId)).patch(buildJsonObject { put("home", home) }.toBody())))
}

internal suspend fun lookupInventoryLabel(api: Api, ref: String): InventoryLabelSnapshot = with(api) {
    decode(call(request(ApiEndpoints.SPOOL_LABELS + ref).get()))
}
