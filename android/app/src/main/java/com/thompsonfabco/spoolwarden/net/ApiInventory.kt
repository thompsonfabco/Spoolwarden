/**
 * The built-in inventory's calls on [Api]: first run, report and old data (read-only), field definitions, currency,
 * vendor edit, delete of an unused filament or vendor, and the sample data.
 *
 * What lives here:
 * - [Api.inventoryState], [Api.inventoryFields], [Api.saveInventoryField], [Api.inventoryCurrency],
 *   [Api.setInventoryCurrency], [Api.editVendor], [Api.deleteFilament], [Api.deleteVendor], [Api.startDemo].
 *
 * A Hub older than 0.8.0 has none of these routes: a read answers null, a write answers [InventoryResult.Missing], and
 * the screen is hidden; nothing here throws for a missing route. No call reaches the root helper (D17): the root
 * actions are hand-offs to the console ([ConsoleScreens]).
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import kotlinx.serialization.json.booleanOrNull

/** How a write to the inventory ended. */
sealed interface InventoryResult {
    data object Done : InventoryResult

    /** The Hub has no such route (a 0.7.7 Hub): the screen is hidden. */
    data object Missing : InventoryResult

    /** 409 `in_use`: [usedBy] spools still use it. */
    data class InUse(val usedBy: Int?) : InventoryResult

    /** The Hub refused with its own [text]. */
    data class Refused(val code: String, val text: String) : InventoryResult
}

/** A 404 or 405 that is not the Hub's own answer is a route the Hub does not have. */
internal fun ApiError.routeMissing(): Boolean = (status == 404 && notFromHub) || status == 405

/** Runs a read that a 0.7.7 Hub does not have: null for a missing route, anything else rethrown. */
private suspend fun <T> optionalRead(block: suspend () -> T): T? = try {
    block()
} catch (e: ApiError) {
    if (e.status == 404 || e.status == 405) null else throw e
}

/** Runs a write: a missing route, 409 `in_use` and the Hub's own refusals are results; offline and the rest are thrown. */
private suspend fun write(block: suspend () -> Unit): InventoryResult = try {
    block()
    InventoryResult.Done
} catch (e: ApiError) {
    when {
        // a 2xx with no body (204) reads as `bad_response` in [Api.call]: the write went through
        e.status in 200..299 && e.code == ApiError.BAD_RESPONSE -> InventoryResult.Done
        e.routeMissing() -> InventoryResult.Missing
        e.status == 409 && e.code == "in_use" -> InventoryResult.InUse(e.extra.long("used_by")?.toInt())
        e.status in 400..499 && e.status != 401 && e.status != 403 -> InventoryResult.Refused(e.code, e.message)
        else -> throw e
    }
}

/** `GET api/inventory/state`; null on a Hub without it. */
internal suspend fun inventoryState(api: Api): InventoryState? = with(api) {
    optionalRead { InventoryWire.state(call(request(ApiEndpoints.INVENTORY_STATE).get())) }
}

/** `GET api/inventory/fields/{entity}`; null on a Hub without it. 400 `bad_entity` is the Hub's. */
internal suspend fun inventoryFields(api: Api, entity: String): List<FieldDef>? = with(api) {
    optionalRead { InventoryWire.fields(call(request(ApiEndpoints.inventoryFields(entity)).get())) }
}

/**
 * `POST api/inventory/fields/{entity}/{key}`: adds or changes one field definition (name and order; a change of type
 * is refused: 400 `bad_field`). [fields] is the list now in force when the write went through.
 */
internal suspend fun saveInventoryField(api: Api, entity: String, key: String, name: String, order: Int?): Pair<InventoryResult, List<FieldDef>> = with(api) {
    var list = emptyList<FieldDef>()
    val body = buildJsonObject {
        put("name", name)
        order?.let { put("order", it) }
    }
    val result = write { list = InventoryWire.fields(call(request(ApiEndpoints.inventoryField(entity, key)).post(body.toBody()))) }
    result to list
}

/** `GET api/inventory/currency`; null on a Hub without it. */
internal suspend fun inventoryCurrency(api: Api): String? = with(api) {
    optionalRead { InventoryWire.currency(call(request(ApiEndpoints.INVENTORY_CURRENCY).get())) }
}

/** `PUT api/inventory/currency`; 400 `bad_currency` is [InventoryResult.Refused]. */
internal suspend fun setInventoryCurrency(api: Api, currency: String): InventoryResult = with(api) {
    write { call(request(ApiEndpoints.INVENTORY_CURRENCY).put(buildJsonObject { put("currency", currency) }.toBody())) }
}

/** `PATCH api/vendors/{id}`: [changes] are the vendor's fields. 404 `not_found` is the Hub's own refusal. */
internal suspend fun editVendor(api: Api, id: Int, changes: JsonObject): InventoryResult = with(api) {
    write { call(request(ApiEndpoints.vendor(id)).patch(changes.toBody())) }
}

/** `DELETE api/filaments/{id}`: 409 `in_use` while a spool uses it. */
internal suspend fun deleteFilament(api: Api, id: Int): InventoryResult = with(api) {
    write { call(request(ApiEndpoints.filament(id)).delete()) }
}

/** `DELETE api/vendors/{id}`: 409 `in_use` while a filament uses it. */
internal suspend fun deleteVendor(api: Api, id: Int): InventoryResult = with(api) {
    write { call(request(ApiEndpoints.vendor(id)).delete()) }
}

/** `POST api/demo/start`: the Hub starts the sample data. 409 `not_empty` when it has real data (a refusal with its words). */
internal suspend fun startDemo(api: Api): InventoryResult = with(api) {
    write {
        val started = (call(request(ApiEndpoints.DEMO_START).post(JsonObject(emptyMap()).toBody())) as? JsonObject)
            ?.get("demo") as? JsonPrimitive
        if (started?.booleanOrNull == false) throw ApiError(409, "not_started", "The Hub did not start the sample data.")
    }
}
