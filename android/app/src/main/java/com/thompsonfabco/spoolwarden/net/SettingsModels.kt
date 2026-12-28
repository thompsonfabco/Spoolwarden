/**
 * Profiles, slicer sync, spec library, and owner catalog DTOs for the Spoolwarden Hub API.
 *
 * What lives here:
 * - Preset build, PC sync, and library status ([BuildInfo], [BuildAttempt], [InstalledInfo], [UpdatesInfo],
 *   [PcInfo], [PcFailure], [LibraryInfo], [ProfileStatus]).
 * - Preset updates & lines ([PresetUpdate], [PresetUpdates], [AcceptedUpdates], [ProfileLine],
 *   [UncoveredFilament], [BuildRequested], [Proposal], [ParentList], [OrcaParentList]).
 * - Owner's local catalog entries ([LocalEntryResult], [LocalEntry], [LocalLibrary], [EntryProblem]).
 * - The Hub's security settings ([HubSecurityRow], read by [SecurityWire]).
 *
 * How to add a DTO:
 * - Add `@Serializable` profile/sync/library DTOs here in `com.thompsonfabco.spoolwarden.net` using the lenient
 *   serializers from `CommonModels.kt`, and add corresponding `Api` extension methods in `ApiSettings.kt`.
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.KSerializer
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.SerializationException
import kotlinx.serialization.descriptors.SerialDescriptor
import kotlinx.serialization.descriptors.nullable
import kotlinx.serialization.encoding.Decoder
import kotlinx.serialization.encoding.Encoder
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonDecoder
import kotlinx.serialization.json.JsonEncoder
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

/** The newest good build: [presets] preset files, [problems] lines skipped or reported. [created] is a server time. */
@Serializable
data class BuildInfo(
    val stamp: String = "",
    @SerialName("live_hash") val liveHash: String? = null,
    @Serializable(with = LenientText::class) val created: String? = null,
    @Serializable(with = LenientInt::class) val presets: Int = 0,
    @Serializable(with = LenientInt::class) val problems: Int = 0,
)

/** The last build run; [error] says why it failed when [ok] is false. [wait] names the text of a run that only waits for the PC. */
@Serializable
data class BuildAttempt(
    @Serializable(with = LenientText::class) val at: String? = null,
    @Serializable(with = LenientBool::class) val ok: Boolean = false,
    val error: String? = null,
    val wait: String? = null, // the catalogue key of what the Hub waits for, null for any other run
    @SerialName("wait_pc") val waitPc: String? = null, // the sync PC's name, in a wait for a PC that stopped syncing
    @Serializable(with = LenientText::class) @SerialName("wait_since") val waitSince: String? = null, // its last sync
)

/** The build the sync PC last installed into Bambu Studio. */
@Serializable
data class InstalledInfo(val stamp: String = "", @Serializable(with = LenientText::class) val at: String? = null)

/** Changed presets already in the slicers ([count] on [lines] lines, [accepted] of them already accepted). */
@Serializable
data class UpdatesInfo(
    @Serializable(with = LenientInt::class) val count: Int = 0,
    @Serializable(with = LenientInt::class) val lines: Int = 0,
    @Serializable(with = LenientInt::class) val accepted: Int = 0,
)

/** The paired PC that syncs Bambu Studio; [failure] is its last failure, null while there is none. */
@Serializable
data class PcInfo(
    @SerialName("device_id") val deviceId: String = "",
    @Serializable(with = LenientText::class) @SerialName("last_upload") val lastUpload: String? = null,
    @Serializable(with = PcFailureOrNone::class) val failure: PcFailure? = null, // the sync PC's last failure (`pc.failure`); null: none
)

/**
 * A failure of the sync PC's Slicer Sync (`pc.failure`): [kind] its class (`empty_build`, `error_no_studio`, `error_server`,
 * `error_crash` or a newer one), [text] the Hub's sentence to show as is, [at] when the PC reported it; null when the Hub
 * flagged it itself (no time is shown then).
 */
@Serializable
data class PcFailure(
    @SerialName("class") val kind: String = "", // the failure class, e.g. `empty_build`
    val text: String = "", // the Hub's sentence for it, shown as is
    @Serializable(with = LenientText::class) val at: String? = null, // ISO time the PC reported it; null: the Hub's own flag
)

/**
 * `pc.failure` read so that a malformed one falls away alone (the rest of the status is still read): anything but an
 * object with a string `text` is no failure; a `class` that is not a string reads as "", an `at` that is not a string or
 * a number as no time.
 */
@OptIn(ExperimentalSerializationApi::class)
internal object PcFailureOrNone : KSerializer<PcFailure?> {
    override val descriptor: SerialDescriptor = PcFailure.serializer().descriptor.nullable // the object shape, null allowed
    override fun deserialize(decoder: Decoder): PcFailure? {
        val o = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement() as? JsonObject ?: return null
        val text = (o["text"] as? JsonPrimitive)?.takeIf { it.isString }?.content ?: return null
        val kind = (o["class"] as? JsonPrimitive)?.takeIf { it.isString }?.content.orEmpty()
        val at = (o["at"] as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content
        return PcFailure(kind, text, at)
    }
    override fun serialize(encoder: Encoder, value: PcFailure?) = (encoder as JsonEncoder).encodeJsonElement(
        if (value == null) JsonNull else buildJsonObject { put("class", value.kind); put("text", value.text); put("at", value.at) },
    )
}

/** The spec library: [source] `bundled` or `updated`; [local] the owner's own additions. */
@Serializable
data class LibraryInfo(
    @Serializable(with = LenientText::class) val version: String? = null,
    val source: String = "bundled",
    @Serializable(with = LenientInt::class) val local: Int = 0,
    @SerialName("last_check") val lastCheck: BuildAttempt? = null,
)

/** One preset in the slicers a newer build would change ([keys]); [accepted]: the PC sync writes it at its next run. */
@Serializable
data class PresetUpdate(
    val name: String = "",
    /** The slicer: "bambu_studio" or "orca". */
    val target: String = "",
    @SerialName("line_id") val lineId: String? = null,
    val keys: List<String> = emptyList(),
    @Serializable(with = LenientBool::class) val accepted: Boolean = false,
)

/** `GET /api/profiles/updates` (FB-041): what a newer build would change, for the build [stamp]. */
@Serializable
data class PresetUpdates(
    val stamp: String? = null,
    @Serializable(with = LenientInt::class) val count: Int = 0,
    @Serializable(with = LenientInt::class) val accepted: Int = 0,
    val updates: List<PresetUpdate> = emptyList(),
    /** Presets never written over: the owner's own preset of that name in Bambu Studio. */
    val yours: List<String> = emptyList(),
) {
    /** What Accept takes: the updates not accepted yet, exactly as shown. */
    val waiting: List<PresetUpdate> get() = updates.filter { !it.accepted }
}

/** `POST /api/profiles/updates/accept`: the presets accepted (one object each). */
@Serializable
data class AcceptedUpdates(val stamp: String? = null, val accepted: List<JsonObject> = emptyList())

/** `GET /api/profiles/status`. [stale]: presets no longer generated, to delete in Bambu Studio. */
@Serializable
data class ProfileStatus(
    @Serializable(with = LenientInt::class) val lines: Int = 0,
    @Serializable(with = LenientInt::class) val presets: Int = 0,
    val build: BuildInfo? = null,
    @SerialName("last_attempt") val lastAttempt: BuildAttempt? = null,
    val installed: InstalledInfo? = null,
    val pc: PcInfo? = null,
    val updates: UpdatesInfo? = null,
    val library: LibraryInfo? = null,
    val stale: List<String> = emptyList(),
    val problems: List<String> = emptyList(),
)

/** One product line (`GET /api/profiles/lines`); [bambuParent] is null when no parent was found. */
@Serializable
data class ProfileLine(
    @SerialName("line_id") val lineId: String,
    val vendor: String = "",
    val product: String = "",
    val material: String = "",
    @SerialName("bambu_parent") val bambuParent: String? = null,
    @SerialName("parent_source") val parentSource: String = "none",
    @SerialName("spoolman_ids") val spoolmanIds: List<Int> = emptyList(),
    @Serializable(with = LenientInt::class) val presets: Int = 0,
)

/** One Spoolman filament no preset line records (`GET /api/profiles/uncovered`); [linesForVendor]: the lines of its brand. */
@Serializable
data class UncoveredFilament(
    @Serializable(with = LenientInt::class) val id: Int = 0,
    @Serializable(with = TextOrEmpty::class) val vendor: String = "",
    @Serializable(with = TextOrEmpty::class) val name: String = "",
    @Serializable(with = TextOrEmpty::class) val material: String = "",
    @SerialName("lines_for_vendor") val linesForVendor: List<String> = emptyList(),
)

/** `POST /api/profiles/build`: [requested] true when the Hub took the request; [output] is the Hub's own text. */
@Serializable
data class BuildRequested(val requested: Boolean = false, val output: String = "")

/** `POST /api/profiles/propose`: the line and parent the server would use; [exists] when the line is known. */
@Serializable
data class Proposal(
    @SerialName("line_id") val lineId: String = "",
    val line: String = "",
    @SerialName("bambu_parent") val bambuParent: String? = null,
    @SerialName("parent_source") val parentSource: String = "none",
    val exists: Boolean = false,
)

/** `GET /api/profiles/parents`; [synced] false while the PC has not uploaded Bambu Studio's system presets. */
@Serializable
data class ParentList(val parents: List<String> = emptyList(), val synced: Boolean = false)

/** `GET /api/profiles/orca-parents`: the Orca Slicer parents of a material; empty until an Orca library is uploaded. */
@Serializable
data class OrcaParentList(@SerialName("orca_parents") val parents: List<String> = emptyList())

/** `POST /api/library/local` (201). */
@Serializable
data class LocalEntryResult(val entry: JsonObject = JsonObject(emptyMap()), @SerialName("line_id") val lineId: String = "")

/**
 * One of the owner's own Filament Catalog entries (`GET /api/library/local`). [added] is a plain date `YYYY-MM-DD` as the
 * Hub gives it; `hubDay` reads that, ISO text and whole seconds since 1970.
 */
data class LocalEntry(val id: String, val brand: String, val name: String, val material: String, val added: String?)

/** `GET /api/library/local`: the entries and the materials the catalog knows ([materials] null: an older Hub sent none). */
data class LocalLibrary(val entries: List<LocalEntry>, val materials: List<String>?)

/** One refused field of the catalog form: 400 `invalid_entry`, `problems: [{field, text}]`. */
data class EntryProblem(val field: String, val text: String)

/**
 * One row of `GET api/security` as the Hub sent it. [value] and [off] stay raw JSON: what they must be depends on the
 * row, and the page reads a value of another type as not known.
 */
data class HubSecurityRow(
    val id: String, // the row's name in the Hub's security table
    val kind: String, // `bool`, `int`, `choice`, `list`, `action` or `link`
    val state: String, // `ok`, `unknown` or `governed`
    val value: JsonElement? = null, // only with `ok`
    val off: JsonElement? = null, // the number that means switched off
    val printersOnly: Boolean = false, // public-address changes: an earlier yes that covered printers only
)

/** Reads the answer of `GET api/security`. */
internal object SecurityWire {
    /** The rows of [root], one that lacks a text name, kind or state left out; null when [root] holds no list of rows. */
    fun rows(root: JsonElement): List<HubSecurityRow>? {
        val list = (root as? JsonObject)?.get("rows") as? JsonArray ?: return null
        return list.mapNotNull { element ->
            val o = element as? JsonObject ?: return@mapNotNull null
            fun text(key: String) = (o[key] as? JsonPrimitive)?.takeIf { it.isString }?.content
            HubSecurityRow(
                text("id") ?: return@mapNotNull null, text("kind") ?: return@mapNotNull null,
                text("state") ?: return@mapNotNull null, o["value"], o["off"],
                (o["printers_only"] as? JsonPrimitive)?.booleanOrNull == true,
            )
        }
    }
}
