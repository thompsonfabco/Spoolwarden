package com.thompsonfabco.spoolwarden.ui.inventory

import com.thompsonfabco.spoolwarden.alerts.FakeHub
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import okhttp3.Request
import okio.Buffer

/** An answer of [FieldsHub]: the status and the body. */
internal typealias Reply = Pair<Int, String>

/**
 * A Hub with the field routes: a body with `field_type` only adds, one without only changes, and what is not sent stays as
 * stored. [old] is a Hub from before that rule. [onRead] and [onWrite] can answer, hold or lose a request instead.
 */
internal class FieldsHub(private val old: Boolean = false) {
    val stored: Map<String, MutableMap<String, JsonObject>> = // the fields by entity and key
        listOf("spool", "filament", "vendor").associateWith { linkedMapOf() }
    val log = CopyOnWriteArrayList<String>() // "GET spool" or "POST spool/key {body}", in the order they came in

    @Volatile var onRead: (entity: String) -> Reply? = { null } // null: the stored list

    /** Gets the key and [apply], which stores the change and gives the Hub's ordinary answer; null: just that. */
    @Volatile var onWrite: (key: String, apply: () -> Reply) -> Reply? = { _, _ -> null }

    /** The server behind the app's client. */
    private val server = FakeHub { request ->
        val parts = request.url.encodedPath.removePrefix("/api/inventory/fields/").split('/')
        val entity = parts.first()
        when {
            entity !in stored -> 404 to "{}"
            request.method == "GET" && parts.size == 1 -> {
                log += "GET $entity"
                onRead(entity) ?: (200 to list(entity))
            }
            request.method == "POST" && parts.size == 2 -> {
                val body = bodyOf(request)
                log += "POST $entity/${parts[1]} $body"
                val apply = { write(entity, parts[1], body) }
                onWrite(parts[1], apply) ?: apply()
            }
            else -> 404 to "{}"
        }
    }
    val api = server.api(token = "tok-paired-test") // the app's client

    fun put(entity: String, key: String, name: String, order: Int, type: String = "text") {
        stored.getValue(entity)[key] = buildJsonObject {
            put("key", key)
            put("name", name)
            put("order", order)
            put("field_type", type)
        }
    }

    /** The stored fields of [entity] as "key=name@order", in the Hub's order. */
    fun rows(entity: String = "spool"): List<String> =
        sorted(entity).map { "${it.text("key")}=${it.text("name")}@${it.text("order")}" }

    fun list(entity: String): String = JsonArray(sorted(entity)).toString()

    private fun sorted(entity: String) =
        stored.getValue(entity).values.sortedWith(compareBy({ it.getValue("order").jsonPrimitive.int }, { it.text("key") }))

    private fun JsonObject.text(field: String) = getValue(field).jsonPrimitive.content

    private fun bodyOf(request: Request): JsonObject {
        val buffer = Buffer()
        requireNotNull(request.body).writeTo(buffer)
        return Json.parseToJsonElement(buffer.readUtf8()).jsonObject
    }

    private fun write(entity: String, key: String, body: JsonObject): Reply {
        val have = stored.getValue(entity)[key]
        val type = body["field_type"]
        return when {
            (old || type != null) && "name" !in body -> refuse(400, "bad_field", "A field needs a name.")
            type == null && have == null -> refuse(400, "bad_field", "No such field.")
            !old && type != null && have != null -> refuse(409, "field_exists", "This key is taken.")
            else -> {
                stored.getValue(entity)[key] = JsonObject(
                    mapOf("key" to JsonPrimitive(key), "order" to JsonPrimitive(0)) + have.orEmpty() + body,
                )
                200 to list(entity)
            }
        }
    }

    companion object {
        fun refuse(status: Int, code: String, message: String): Reply = status to """{"error":"$code","message":"$message"}"""
    }
}
