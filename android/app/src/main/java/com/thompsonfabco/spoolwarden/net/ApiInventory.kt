/**
 * The built-in inventory's calls on [Api]: first run, report and old data (read-only), field definitions, currency,
 * vendor edit, delete of an unused filament or vendor, and the sample data.
 *
 * What lives here:
 * - [Api.inventoryState], [Api.inventoryFields], [Api.saveInventoryField], [Api.inventoryCurrency],
 *   [Api.setInventoryCurrency], [Api.editVendor], [Api.deleteFilament], [Api.deleteVendor], [Api.startDemo].
 * - [apiClients]: the read-only list of tools let in without a password; the console changes it.
 *
 * A Hub older than 0.8.0 has none of these routes: a read answers null, a write answers [InventoryResult.Missing], and
 * the screen is hidden; nothing here throws for a missing route. No call reaches the root helper (D17): the root
 * actions are hand-offs to the console ([ConsoleScreens]).
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.coroutines.CancellationException
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import kotlinx.serialization.json.booleanOrNull
import okhttp3.Request

/** How a write to the inventory ended. */
sealed interface InventoryResult {
    data object Done : InventoryResult

    /** The Hub has no such route (a 0.7.7 Hub): the screen is hidden. */
    data object Missing : InventoryResult

    /** 409 `in_use`: [usedBy] spools still use it. */
    data class InUse(val usedBy: Int?) : InventoryResult

    /** 403: a device token may not do this; the console does it (a hand-off). */
    data object AdminOnly : InventoryResult
    data object PermissionDenied : InventoryResult
    data object StepUp : InventoryResult
    data object StepUpUnavailable : InventoryResult
    data object Reauthenticate : InventoryResult
    data object SavedRefreshFailed : InventoryResult

    /** The Hub answered 200 but did not start the sample data. */
    data object NotStarted : InventoryResult

    /** The Hub refused with its own [text]. */
    data class Refused(val code: String, val text: String) : InventoryResult
}

/** The Hub answered but did not start the sample data (`demo: false`). */
internal class SampleNotStarted : Exception()

/** A 404 or 405 that is not the Hub's own answer is a route the Hub does not have. */
internal fun ApiError.routeMissing(): Boolean = (status == 404 && (notFromHub || isUnroutedHub())) || status == 405

/** What a 0.7.7 Hub sends for a path it does not serve: 404 `not_found` with the bare message "Not Found". */
private fun ApiError.isUnroutedHub(): Boolean = code == "not_found" && message == "Not Found"

/** Runs a read that a 0.7.7 Hub does not have: null for a missing route, anything else rethrown. */
private suspend fun <T> optionalRead(block: suspend () -> T): T? = try {
    block()
} catch (e: ApiError) {
    if (e.status == 404 || e.status == 405) null else throw e
}

/** Runs a write: a missing route, 409 `in_use` and the Hub's own refusals are results; offline and the rest are thrown. */
private suspend fun Api.write(
    request: Request.Builder,
    adminOnly: Boolean = false,
    accept: suspend (JsonElement) -> Unit = {},
): InventoryResult = try {
    accept(call(request))
    InventoryResult.Done
} catch (_: SampleNotStarted) {
    InventoryResult.NotStarted
} catch (e: ApiError) {
    when {
        // a 2xx with no body (204) reads as `bad_response` in [Api.call]: the write went through
        e.status in 200..299 && e.code == ApiError.BAD_RESPONSE -> InventoryResult.Done
        e.routeMissing() -> InventoryResult.Missing
        e.status == 403 && e.code == "step_up_required" ->
            if ((e.extra["options"] as? JsonArray)?.contains(JsonPrimitive("reauthenticate_at_idp")) == true) {
                InventoryResult.Reauthenticate
            } else InventoryResult.StepUp
        e.status == 403 && e.code == "step_up_unavailable" -> InventoryResult.StepUpUnavailable
        e.status == 403 && e.code == "forbidden" -> {
            // Use the credential attached to this request. The active session can change before the reply.
            val auth = request.build().header("Authorization")
            when {
                auth == null -> throw e
                auth.startsWith("Bearer fks_") || auth.startsWith("Bearer fk_") -> InventoryResult.PermissionDenied
                adminOnly -> InventoryResult.AdminOnly
                else -> throw e
            }
        }
        e.status == 409 && e.code == "in_use" -> InventoryResult.InUse(e.extra.long("used_by")?.toInt())
        e.status in 400..499 && e.status != 401 && e.status != 403 -> InventoryResult.Refused(e.code, e.message)
        else -> throw e
    }
}

/** `GET api/inventory/state`; null on a Hub without it. */
internal suspend fun inventoryState(api: Api): InventoryState? = with(api) {
    optionalRead { InventoryWire.state(call(request(ApiEndpoints.INVENTORY_STATE).get())) }
}

/** The route of the read-only client list (a Hub older than the list has none). */
private val API_CLIENTS_PATH = listOf("api", "inventory", "api-clients")

/** `GET api/inventory/api-clients`; null on a Hub without it. */
internal suspend fun apiClients(api: Api): ApiClientList? = with(api) {
    optionalRead { InventoryWire.apiClients(call(request(API_CLIENTS_PATH).get())) }
}

/** `GET api/inventory/fields/{entity}`; null on a Hub without it. 400 `bad_entity` is the Hub's. */
internal suspend fun inventoryFields(api: Api, entity: String): List<FieldDef>? = with(api) {
    optionalRead {
        InventoryWire.fieldsOrNull(call(request(ApiEndpoints.inventoryFields(entity)).get()))
            ?: throw ApiError(200, ApiError.BAD_RESPONSE, apiStandIn(200))
    }
}

/**
 * `POST api/inventory/fields/{entity}/{key}`: adds a field (the body has its `field_type`; a stored key is refused: 409
 * `field_exists`) or changes one (only the parts in [change]). The list now in force comes back with the write; an answer
 * that is not a list (one field) makes the app read the list again.
 */
internal suspend fun saveInventoryField(api: Api, entity: String, key: String, change: FieldChange): Pair<InventoryResult, List<FieldDef>> = with(api) {
    var list: List<FieldDef>? = null
    val body = buildJsonObject {
        change.name?.let { put("name", it) }
        change.order?.let { put("order", it) }
        change.fieldType?.let { put("field_type", it) }
        if (change.choices.isNotEmpty()) put("choices", JsonArray(change.choices.map { JsonPrimitive(it) }))
    }
    val req = request(ApiEndpoints.inventoryField(entity, key)).post(body.toBody())
    val result = write(req, adminOnly = true) { answer ->
        list = InventoryWire.fieldsOrNull(answer)
    }
    if (result != InventoryResult.Done || list != null) return@with result to list.orEmpty()

    // A single-field reply confirms the write. The follow-up read can use a different session or find another certificate:
    // whatever it ends with, the field is stored. The client's SessionWatcher has seen a 401 or a changed certificate.
    val refreshed = try {
        InventoryWire.fieldsOrNull(call(request(ApiEndpoints.inventoryFields(entity)).get()))
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        null
    }
    if (refreshed == null) InventoryResult.SavedRefreshFailed to emptyList()
    else InventoryResult.Done to refreshed
}

/** `GET api/inventory/currency`; null on a Hub without it. */
internal suspend fun inventoryCurrency(api: Api): String? = with(api) {
    optionalRead { InventoryWire.currency(call(request(ApiEndpoints.INVENTORY_CURRENCY).get())) }
}

/** `PUT api/inventory/currency`; 400 `bad_currency` is [InventoryResult.Refused]. */
internal suspend fun setInventoryCurrency(api: Api, currency: String): InventoryResult = with(api) {
    write(request(ApiEndpoints.INVENTORY_CURRENCY).put(buildJsonObject { put("currency", currency) }.toBody()), adminOnly = true)
}

/** `PATCH api/vendors/{id}`: [changes] are the vendor's fields. 404 `not_found` is the Hub's own refusal. */
internal suspend fun editVendor(api: Api, id: Int, changes: JsonObject): InventoryResult = with(api) {
    write(request(ApiEndpoints.vendor(id)).patch(changes.toBody()))
}

/** `DELETE api/filaments/{id}`: 409 `in_use` while a spool uses it. */
internal suspend fun deleteFilament(api: Api, id: Int): InventoryResult = with(api) {
    write(request(ApiEndpoints.filament(id)).delete(), adminOnly = true)
}

/** `DELETE api/vendors/{id}`: 409 `in_use` while a filament uses it. */
internal suspend fun deleteVendor(api: Api, id: Int): InventoryResult = with(api) {
    write(request(ApiEndpoints.vendor(id)).delete(), adminOnly = true)
}

/** `POST api/demo/start`: the Hub starts the sample data. 409 `not_empty` when it has real data (a refusal with its words). */
internal suspend fun startDemo(api: Api): InventoryResult = with(api) {
    write(request(ApiEndpoints.DEMO_START).post(JsonObject(emptyMap()).toBody()), adminOnly = true) { answer ->
        val started = (answer as? JsonObject)
            ?.get("demo") as? JsonPrimitive
        if (started?.booleanOrNull == false) throw SampleNotStarted()
    }
}
