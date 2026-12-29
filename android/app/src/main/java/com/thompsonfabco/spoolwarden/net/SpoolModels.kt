/**
 * Spool, filament, vendor, and label-intake DTOs for the Spoolwarden Hub API.
 *
 * What lives here:
 * - Catalog choices ([FilamentChoice], [FilamentPage], [VendorChoice]).
 * - Label-intake read/add responses ([ReadResult], [AddResult], [ReadTag]).
 * - Spool list, filter, and loaded-slot views ([SpoolsAnswer], [SpoolLoaded], [SpoolFilter]).
 *
 * How to add a DTO:
 * - Add `@Serializable` spool/filament/intake DTOs here in `com.thompsonfabco.spoolwarden.net` using the lenient
 *   serializers from `CommonModels.kt`, and add corresponding calls in `ApiSpools.kt`.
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
import kotlinx.serialization.json.JsonEncoder
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import java.util.UUID

/** One of `GET /api/filaments`; the field names are an add item's, so a pick copies them into a new item. */
@Serializable
data class FilamentChoice(
    @Serializable(with = LenientNullableInt::class) val id: Int? = null,
    val vendor: String = "",
    val name: String? = null,
    val material: String? = null,
    @Serializable(with = LenientDouble::class) val density: Double? = null,
    @Serializable(with = LenientDouble::class) val net: Double? = null,
    @Serializable(with = LenientDouble::class) val tare: Double? = null,
    @SerialName("color_hex") val colorHex: String? = null,
    @Serializable(with = LenientDouble::class) val nozzle: Double? = null,
    @Serializable(with = LenientDouble::class) val bed: Double? = null,
    @Serializable(with = LenientInt::class) val spools: Int = 0,
)

/** One of `GET /api/vendors`; [tare] is the vendor's empty spool weight (a new filament's default). */
@Serializable
data class VendorChoice(
    @Serializable(with = LenientNullableInt::class) val id: Int? = null,
    val name: String = "",
    @Serializable(with = LenientDouble::class) val tare: Double? = null,
)

/**
 * `POST /api/intake/read` and `/retry`. [items] stays a [JsonArray] so fields the app does not know about (or the user
 * edited) go back to `add` exactly as received. [usage] is informational.
 */
@Serializable
data class ReadResult(
    val items: JsonArray = JsonArray(emptyList()),
    val questions: List<String> = emptyList(),
    @Serializable(with = ReadTag::class) val tag: String? = null,
    val usage: JsonObject? = null,
    @SerialName("read_id") val readId: String? = null,
    /** Which reader answered: "local" or "cloud" (null: a server from before the local reader). */
    val reader: String? = null,
    /** The local reader's confidence 0..1 (its least sure item); null for Claude. */
    @Serializable(with = LenientDouble::class) val confidence: Double? = null,
    @Serializable(with = LenientBool::class) val unsure: Boolean = false,
    /** The local reader's tier ("cpu" or "gpu"). */
    val tier: String? = null,
    /** The local reader went on from its CPU tier to its GPU tier. */
    @Serializable(with = LenientBool::class) val escalated: Boolean = false,
    /** Why another reader answered, or an unsure answer was kept (e.g. "local reader: ..."). */
    val note: String? = null,
)

/**
 * A real add as it is sent, kept until the Hub says how it ended: a repeat sends exactly [body] again. [saveId] is in the
 * body too; the Hub answers the same id with the same spools.
 */
@Serializable
data class IntakeSave(val saveId: String, val body: JsonObject) {
    companion object {
        /** [sender]: the `save_sender` of the preview, so a save from before a new pairing is never taken for a new one. */
        fun of(items: JsonArray, tag: String?, readId: String?, sender: String?): IntakeSave {
            val id = UUID.randomUUID().toString()
            return IntakeSave(id, buildJsonObject {
                put("items", items)
                put("dry_run", false)
                tag?.let { put("tag", it) }
                readId?.let { put("read_id", it) }
                put("save_id", id)
                sender?.let { put("save_sender", it) }
            })
        }
    }
}

/**
 * `POST /api/intake/add`. [dry] is true for a preview (nothing written). [historyId]: the intake record the save made
 * (null for a preview, with retention 0, or from an older server).
 */
@Serializable
data class AddResult(
    @SerialName("spool_ids") val spoolIds: List<Int> = emptyList(),
    val lines: List<String> = emptyList(),
    val dry: Boolean = true,
    @SerialName("history_id") val historyId: String? = null,
    /** What the add does per item (index, new or existing filament, where the spools go, problems); older Hubs send none. */
    val items: JsonArray = JsonArray(emptyList()),
    /** The Hub takes a save with an id ([IntakeSave]); in a preview only. An older Hub says nothing. */
    @SerialName("save_replay_v1") val saveReplayV1: Boolean = false,
    /** Goes back to the Hub in the save ([IntakeSave.of]). */
    @SerialName("save_sender") val saveSender: String? = null,
    /** The spools are saved; the Hub still writes their history. */
    val finishing: Boolean = false,
    /** The spool is saved without its tag: the Hub's sentence for it. */
    @SerialName("tag_text") val tagText: String? = null,
)

/** One page of `GET /api/filaments`: the rows and how many filaments match in all. */
data class FilamentPage(val filaments: List<FilamentChoice>, val total: Int)

/**
 * The tag a read was made with. The server echoes it as `{"nfc_id": uid}`; a bare string (older drafts) is accepted
 * too. Written back as the bare uid.
 */
@OptIn(ExperimentalSerializationApi::class)
internal object ReadTag : KSerializer<String?> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor("ReadTag", PrimitiveKind.STRING).nullable
    override fun deserialize(decoder: Decoder): String? {
        val el = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement()
        val value = (el as? JsonObject)?.get("nfc_id") ?: el
        return (value as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content
    }
    override fun serialize(encoder: Encoder, value: String?) =
        (encoder as JsonEncoder).encodeJsonElement(if (value == null) JsonNull else JsonPrimitive(value))
}

/**
 * `GET /api/spools`. A 0.7.7 Hub also sent a `spoolman_url`; it is ignored (the app has no Open Spoolman).
 * [filters] is the top-level `filters` list (the filter names this Hub applies); null when absent, which is an older Hub.
 */
data class SpoolsAnswer(val spools: List<JsonObject>, val filters: List<String>? = null, val total: Int? = null)

/** Where a spool is loaded: the `loaded` field of the spool view. */
data class SpoolLoaded(val printerId: String, val printer: String, val slot: String)

/** The `filter` values of `GET /api/spools`; one at a time, none = every spool that is not empty. */
object SpoolFilter {
    const val SEALED = "sealed"
    const val OPENED = "opened"
    const val LOADED = "loaded"
    const val LOW = "low"
    const val CHECKED_OUT = "checked_out"
}

@Serializable
data class InventoryLabelSnapshot(
    val id: JsonPrimitive, // Numeric spool ID or stable storage ID.
    val name: String, // Verified spool or storage name.
    val material: String? = null, // Recorded filament material on spool labels.
    val location: String? = null, // Last recorded location on spool labels.
)
