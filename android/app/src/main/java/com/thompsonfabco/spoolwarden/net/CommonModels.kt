/**
 * Common API models, error types, Hub-at-a-glance DTOs, lenient JSON serializers, and shared wire helpers.
 *
 * What lives here:
 * - [ServerInfo], [ApiError], and Hub status models (`GET /api/hub`: [HubAnswer], [HubCheck], etc.).
 * - Lenient `kotlinx.serialization` serializers ([LenientBool], [LenientInt], [LenientDouble], [LenientText], etc.)
 *   and shared `JsonObject` / `JsonElement` extraction helpers used across `net/`.
 * - [KitWire] cross-domain wire parsers (`clear`, `hub`, `localLibrary`, `spools`).
 *
 * How to add a DTO or serializer:
 * - Add shared cross-domain DTOs or lenient serializers here; domain-specific DTOs belong in their respective
 *   `*Models.kt` file in `com.thompsonfabco.spoolwarden.net`.
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.KSerializer
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.SerializationException
import kotlinx.serialization.descriptors.PrimitiveKind
import kotlinx.serialization.descriptors.PrimitiveSerialDescriptor
import kotlinx.serialization.descriptors.SerialDescriptor
import kotlinx.serialization.descriptors.nullable
import kotlinx.serialization.encoding.Decoder
import kotlinx.serialization.encoding.Encoder
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonDecoder
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonEncoder
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.longOrNull
import kotlin.math.roundToInt
import kotlin.math.roundToLong

/** What the client says for an error reply that carries no `message` of its own ([ApiError.notFromHub] knows it). */
internal fun apiStandIn(status: Int) = "The Hub returned an error ($status)"

/**
 * `GET /api/info`. [apkVersion] is the integer versionCode the server offers, as text; null when no app is installed.
 * [modules] are the modules that are on; null from an older server that does not list them (it always reads labels).
 */
@Serializable
data class ServerInfo(
    val name: String,
    val version: String,
    val api: Int,
    @SerialName("apk_version") val apkVersion: String? = null,
    val modules: List<String>? = null,
    /** The Hub's default theme for devices that have not chosen (`console`, `workbench`, `palette`, `panes`); null from an older Hub. */
    val look: String? = null,
    /** The Hub runs in demo: the app shows the demo notice (05-android-app 3.7); false from an older Hub. */
    @Serializable(with = LenientBool::class) val demo: Boolean = false,
    /** The Hub's own language code (`en`), or null from an older Hub. */
    val language: String? = null,
) {
    /** The label-photo add flow is offered: `ai_intake` is on (or the server is too old to say). */
    val labelReading: Boolean get() = modules == null || AI_INTAKE in modules

    /** The Printers Feature is on (Bambu or Klipper; or the server is too old to say). */
    val printersOn: Boolean get() = modules == null || PRINTERS in modules || KLIPPER in modules

    companion object {
        const val AI_INTAKE = "ai_intake"
        const val PRINTERS = "printers"
        const val KLIPPER = "klipper"
    }
}

/**
 * A failed call: the server's `{error, message, ...}` body, or `status` 0 / code `offline` when it could not be reached.
 * [sentToken] is the bearer token a rejected (401) request carried, so a late 401 for an old token can be told apart
 * from one for the current token; it is never part of the message.
 */
class ApiError(
    val status: Int,
    val code: String,
    override val message: String,
    val extra: JsonObject = JsonObject(emptyMap()),
    val sentToken: String? = null,
    /** The reply carried no `message` of the Hub's: an error page of some other service, so [message] is the app's own. */
    val noHubMessage: Boolean = false,
) : Exception(message) {
    /** The reply was not the Hub speaking: unreadable (`bad_response`) or an error page without the Hub's own `message`. */
    val notFromHub: Boolean get() = code == BAD_RESPONSE || noHubMessage || message.isBlank() || message == apiStandIn(status)

    companion object {
        const val BAD_RESPONSE = "bad_response"

        /** No Hub is paired, so there is no client to ask: the same answer as a Hub that cannot be reached. */
        fun noHubPaired() = ApiError(0, "offline", "No Hub is paired.")
    }
}

/** One row of Status: [state] is how the Hub rates it, [fix] the line that says what to do. */
data class HubCheck(val group: String, val state: HubCheckState, val text: String, val fix: String?)

/** A check's `state`: `ok`, `look` (needs a look), `note`, `off`; anything else reads as a note. */
enum class HubCheckState {
    Ok, Look, Note, Off;

    companion object {
        fun of(wire: String?): HubCheckState = when (wire) {
            "ok" -> Ok
            "look" -> Look
            "off" -> Off
            else -> Note
        }
    }
}

/** The Getting started counts of `GET /api/hub`. */
data class GettingStarted(val done: Int, val total: Int, val hidden: Boolean, val finished: Boolean)

data class HubFeature(val id: String, val name: String, val on: Boolean)

/** A device by name only (no addresses); [kind] is `phone`, `pc`, `station`, `web`, `reader` or `builtin`. */
data class HubDevice(
    val name: String,
    val kind: String,
    val version: String?,
    val lastSeen: String?,
    val outOfDate: Boolean,
    /** The device that asked. */
    val thisOne: Boolean,
)

data class HubNewest(val version: String, val checkedAt: String?)

data class HubCatalogFacts(val version: String?, val checkedAt: String?)

data class HubBackupFacts(val lastAt: String?, val nightly: Boolean)

/** The Label Reader: its engine, and whether a key is set (the key itself is never sent). */
data class HubReaderFacts(val engine: String, val keySet: Boolean)

/** `GET /api/hub`. The optional groups are null when the Hub left them out; [hubPage] and [spoolmanUrl] when unreachable. */
data class HubAnswer(
    val name: String,
    val version: String,
    val newest: HubNewest?,
    val updateAvailable: Boolean,
    val checks: List<HubCheck>,
    val gettingStarted: GettingStarted?,
    val features: List<HubFeature>,
    val catalog: HubCatalogFacts?,
    val backup: HubBackupFacts?,
    val reader: HubReaderFacts?,
    val devices: List<HubDevice>,
    val recordsKept: Long?,
    val spoolmanUrl: String?,
    val hubPage: String?,
    /** The Hub runs in demo (05-android-app 3.7). */
    val demo: Boolean = false,
    /** The Hub's own language code, or null when it sent none. */
    val language: String? = null,
)

object KitWire {
    fun clear(root: JsonElement): ClearResult {
        val o = root as? JsonObject ?: JsonObject(emptyMap())
        return ClearResult(
            slot = o.str("slot").orEmpty(),
            spool = o["spool"] as? JsonObject,
            movedBack = o.str("moved_back")?.takeIf { it.isNotBlank() },
            waitingEnded = o.bool("waiting_ended") ?: false,
            printerCleared = o.bool("printer_cleared") ?: false,
            dryRun = o.bool("dry_run") ?: true,
            text = o.str("text")?.takeIf { it.isNotBlank() },
        )
    }

    fun hub(root: JsonElement): HubAnswer {
        val o = root as? JsonObject ?: JsonObject(emptyMap())
        return HubAnswer(
            name = o.str("name").orEmpty(),
            version = o.str("version").orEmpty(),
            newest = (o["newest"] as? JsonObject)?.let { n ->
                n.str("version")?.takeIf { it.isNotBlank() }?.let { HubNewest(it, n.str("checked_at")) }
            },
            updateAvailable = o.bool("update_available") ?: false,
            checks = o.objects("checks").map { c ->
                HubCheck(c.str("group").orEmpty(), HubCheckState.of(c.str("state")), c.str("text").orEmpty(), c.str("fix")?.takeIf { it.isNotBlank() })
            },
            gettingStarted = (o["getting_started"] as? JsonObject)?.let { g ->
                GettingStarted(
                    done = g.long("done")?.toInt() ?: 0,
                    total = g.long("total")?.toInt() ?: 0,
                    hidden = g.bool("hidden") ?: false,
                    finished = g.bool("finished") ?: false,
                )
            },
            features = o.objects("features").map { HubFeature(it.str("id").orEmpty(), it.str("name").orEmpty(), it.bool("on") ?: false) },
            catalog = (o["catalog"] as? JsonObject)?.let { HubCatalogFacts(it.str("version"), it.str("checked_at")) },
            backup = (o["backup"] as? JsonObject)?.let { HubBackupFacts(it.str("last_at"), it.bool("nightly") ?: false) },
            reader = (o["reader"] as? JsonObject)?.let { HubReaderFacts(it.str("engine").orEmpty(), it.bool("key_set") ?: false) },
            devices = o.objects("devices").map { d ->
                HubDevice(
                    name = d.str("name").orEmpty(),
                    kind = d.str("kind").orEmpty(),
                    version = d.str("version"),
                    lastSeen = d.str("last_seen"),
                    outOfDate = d.bool("out_of_date") ?: false,
                    thisOne = d.bool("this") ?: false,
                )
            },
            recordsKept = o.long("records_kept"),
            spoolmanUrl = o.str("spoolman_url")?.takeIf { it.isNotBlank() },
            hubPage = o.str("hub_page")?.takeIf { it.isNotBlank() },
            demo = o.bool("demo") ?: false,
            language = o.str("language")?.takeIf { it.isNotBlank() },
        )
    }

    fun localEntries(root: JsonElement): List<LocalEntry> =
        ((root as? JsonObject)?.get("entries") as? JsonArray).orEmpty().mapNotNull { localEntry(it) }

    /** The entries and, when the answer has a `materials` list, its non-blank names (an empty list stays empty). */
    fun localLibrary(root: JsonElement): LocalLibrary {
        val materials = ((root as? JsonObject)?.get("materials") as? JsonArray)?.mapNotNull {
            (it as? JsonPrimitive)?.takeIf { p -> p.isString }?.contentOrNull?.trim()?.takeIf { s -> s.isNotEmpty() }
        }
        return LocalLibrary(localEntries(root), materials)
    }

    /** Null for an element without an id (it could not be removed). */
    fun localEntry(element: JsonElement): LocalEntry? {
        val o = element as? JsonObject ?: return null
        val id = o.str("id")?.takeIf { it.isNotBlank() } ?: return null
        return LocalEntry(id, o.str("brand").orEmpty(), o.str("name").orEmpty(), o.str("material").orEmpty(), o.str("added"))
    }

    /** The refused fields of a 400 `invalid_entry`; empty for any other error. */
    fun problems(e: ApiError): List<EntryProblem> =
        if (e.code != "invalid_entry") emptyList()
        else (e.extra["problems"] as? JsonArray).orEmpty().mapNotNull { p ->
            val o = p as? JsonObject ?: return@mapNotNull null
            EntryProblem(o.str("field").orEmpty(), o.str("text").orEmpty())
        }

    fun spools(root: JsonElement): SpoolsAnswer {
        val o = root as? JsonObject ?: JsonObject(emptyMap())
        return SpoolsAnswer(
            spools = (o["spools"] as? JsonArray).orEmpty().mapNotNull { it as? JsonObject },
            spoolmanUrl = o.str("spoolman_url")?.takeIf { it.isNotBlank() },
            filters = (o["filters"] as? JsonArray)?.mapNotNull { (it as? JsonPrimitive)?.contentOrNull },
            total = (o["total"] as? JsonPrimitive)?.intOrNull,
        )
    }

    /** The spool view of a row of `GET /api/spools`: its `view` object when it has one, else the row itself. */
    fun spoolView(row: JsonObject): JsonObject = row["view"] as? JsonObject ?: row

    /** The view's `loaded` (null when the spool is in no slot or the Hub is older). */
    fun spoolLoaded(row: JsonObject): SpoolLoaded? {
        val l = spoolView(row)["loaded"] as? JsonObject ?: return null
        val slot = l.str("slot")?.takeIf { it.isNotBlank() } ?: return null
        return SpoolLoaded(l.str("printer_id").orEmpty(), l.str("printer").orEmpty(), slot)
    }

    /** The view's `low`: running low. */
    fun spoolLow(row: JsonObject): Boolean = spoolView(row).bool("low") ?: false
}

// ---- shared lenient serializers & JSON extraction helpers ------------------------------------------------

/** true / false; null or anything else reads as false. */
internal object LenientBool : KSerializer<Boolean> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor("LenientBool", PrimitiveKind.BOOLEAN)
    override fun deserialize(decoder: Decoder): Boolean {
        val el = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement()
        return (el as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content == "true"
    }
    override fun serialize(encoder: Encoder, value: Boolean) = encoder.encodeBoolean(value)
}

/** true / false; null or anything else reads as null (unknown). */
@OptIn(ExperimentalSerializationApi::class)
internal object LenientNullableBool : KSerializer<Boolean?> {
    override val descriptor: SerialDescriptor =
        PrimitiveSerialDescriptor("LenientNullableBool", PrimitiveKind.BOOLEAN).nullable
    override fun deserialize(decoder: Decoder): Boolean? {
        val el = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement()
        return when ((el as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content) {
            "true" -> true
            "false" -> false
            else -> null
        }
    }
    override fun serialize(encoder: Encoder, value: Boolean?) =
        (encoder as JsonEncoder).encodeJsonElement(if (value == null) JsonNull else JsonPrimitive(value))
}

/*
 * Printer numbers pass through from Bambu reports, which mix integers, decimals (`64.0`, `25.5`) and numeric strings
 * (`"28.5"`). These serializers accept any of them (and null); integer fields are rounded. An unreadable value
 * becomes null (or 0 for a non-null field) instead of failing the whole status.
 */
private fun JsonElement.jsonNumber(): Double? =
    (this as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content?.toDoubleOrNull()?.takeIf { it.isFinite() }

private fun Decoder.jsonNumber(): Double? =
    (this as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement().jsonNumber()

@OptIn(ExperimentalSerializationApi::class)
internal abstract class LenientNullable<T : Number>(name: String, kind: PrimitiveKind, private val convert: (Double) -> T) :
    KSerializer<T?> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor(name, kind).nullable
    override fun deserialize(decoder: Decoder): T? = decoder.jsonNumber()?.let(convert)
    override fun serialize(encoder: Encoder, value: T?) =
        (encoder as JsonEncoder).encodeJsonElement(if (value == null) JsonNull else JsonPrimitive(value))
}

internal object LenientDouble : LenientNullable<Double>("LenientDouble", PrimitiveKind.DOUBLE, { it })
internal object LenientNullableInt : LenientNullable<Int>("LenientNullableInt", PrimitiveKind.INT, { it.roundToInt() })
internal object LenientNullableLong : LenientNullable<Long>("LenientNullableLong", PrimitiveKind.LONG, { it.roundToLong() })

internal object LenientInt : KSerializer<Int> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor("LenientInt", PrimitiveKind.INT)
    override fun deserialize(decoder: Decoder): Int = decoder.jsonNumber()?.roundToInt() ?: 0
    override fun serialize(encoder: Encoder, value: Int) = encoder.encodeInt(value)
}

/** A JSON string or number, read as text. */
internal object TextId : KSerializer<String> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor("TextId", PrimitiveKind.STRING)
    override fun deserialize(decoder: Decoder): String {
        val el = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement()
        return (el as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content ?: throw SerializationException("id missing")
    }
    override fun serialize(encoder: Encoder, value: String) = encoder.encodeString(value)
}

/** Text where the Hub may send null (a Spoolman field left empty): null reads as "". */
internal object TextOrEmpty : KSerializer<String> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor("TextOrEmpty", PrimitiveKind.STRING)
    override fun deserialize(decoder: Decoder): String {
        val el = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement()
        return (el as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content.orEmpty()
    }
    override fun serialize(encoder: Encoder, value: String) = encoder.encodeString(value)
}

/** A string or a number (times may be ISO text or epoch seconds), read as text; null stays null. */
@OptIn(ExperimentalSerializationApi::class)
internal object LenientText : KSerializer<String?> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor("LenientText", PrimitiveKind.STRING).nullable
    override fun deserialize(decoder: Decoder): String? {
        val el = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement()
        return (el as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content
    }
    override fun serialize(encoder: Encoder, value: String?) =
        (encoder as JsonEncoder).encodeJsonElement(if (value == null) JsonNull else JsonPrimitive(value))
}

internal fun JsonElement?.primitiveText(): String? = (this as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content
internal fun JsonElement?.primitiveInt(): Int? = primitiveText()?.toDoubleOrNull()?.roundToInt()

/** A list of labels: the strings and numbers in an array; anything else is none. */
internal fun JsonElement?.labels(): List<String> =
    (this as? JsonArray).orEmpty().mapNotNull { it.primitiveText()?.takeIf { s -> s.isNotBlank() } }

internal fun JsonObject.str(key: String): String? = (this[key] as? JsonPrimitive)?.takeIf { it !is JsonNull }?.contentOrNull
internal fun JsonObject.long(key: String): Long? = (this[key] as? JsonPrimitive)?.let { it.longOrNull ?: it.doubleOrNull?.toLong() }
internal fun JsonObject.bool(key: String): Boolean? = (this[key] as? JsonPrimitive)?.booleanOrNull
internal fun JsonObject.objects(key: String): List<JsonObject> = (this[key] as? JsonArray).orEmpty().mapNotNull { it as? JsonObject }
