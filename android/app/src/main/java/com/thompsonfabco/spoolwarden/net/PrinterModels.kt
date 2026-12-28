/**
 * Printer, AMS/slot, Auto-load, slot mapping, manual mapping, and printer usage DTOs.
 *
 * What lives here:
 * - Printer list/detail/status/edit models ([Printer], [PrinterDetail], [PrinterStatus], [PrinterEditResult],
 *   [KlipperFound], [PrinterCamera], [PrinterSummary], [Temp], [Temps], [HmsAlert]).
 * - AMS & slot models ([AmsUnit], [AmsSlot], [SlotSpool], [SlotPending], [LenientPending], [SayWords]).
 * - Auto-load & slot operations ([AutoWait], [AutoSpool], [LenientAuto], [ApiError.autoText], [AutoReplaces],
 *   [AutoLoadResult], [CommandResult], [LoadSlot], [PresetRef], [LoadResult], [MovedBack], [UnloadResult],
 *   [ClearResult], [UsageEntry]).
 * - Slot mapping & manual mapping ([MapSlot], [MapStatus], [PrinterReport], [ManualPosition], [ManualSeen],
 *   [ManualStepPosition], [ManualStep], [ManualChoice], [ManualMapState], [ManualOfferAnswer]).
 *
 * How to add a DTO:
 * - Add `@Serializable` printer/slot DTOs here in `com.thompsonfabco.spoolwarden.net` using the lenient serializers
 *   from `CommonModels.kt`, and add corresponding `Api` extension methods in `ApiPrinters.kt`.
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
import kotlin.math.roundToInt

/** `camera.kind`: `hls`, `mjpeg`, or null when the app cannot show this model's camera. */
@Serializable
data class PrinterCamera(val kind: String? = null)

/** The list's condensed status. */
@Serializable
data class PrinterSummary(
    @SerialName("gcode_state") val gcodeState: String = "UNKNOWN",
    @Serializable(with = LenientInt::class) val percent: Int = 0,
    @Serializable(with = LenientInt::class) @SerialName("remaining_min") val remainingMin: Int = 0,
    val job: String? = null,
)

/**
 * `PATCH /api/printers/{id}`: the printer as it is now (after a reconnect, the new connection's first state), which
 * keys changed, and the server's one line about a new address (null: nothing to say).
 */
@Serializable
data class PrinterEditResult(
    val printer: Printer,
    val changed: List<String> = emptyList(),
    val note: String? = null,
    /** What the Hub's Klipper listener did about the new address (a note); none otherwise. */
    val listener: String? = null,
    /** The console screen to open when the Hub could not change the listener itself (set when it is a paired device). */
    @SerialName("console_path") val consolePath: String? = null,
)

/** What the Hub's Klipper listener did about a printer change; [handOff]: it could not, and the console's Klipper screen finishes it. */
data class ListenerNote(val text: String, val handOff: Boolean = false)

/**
 * One printer. [state] is `connected`, `offline`, `wrong_code`, `needs_developer_mode`, `cert_changed` (its TLS
 * certificate is not the one first seen; no Access Code is sent to it) or `not_configured`;
 * [id] is the serial. The Access Code is never part of this.
 */
@Serializable
data class Printer(
    val id: String,
    val name: String,
    val model: String? = null,
    val serial: String,
    val ip: String? = null,
    val configured: Boolean = false,
    val state: String = "not_configured",
    val camera: PrinterCamera = PrinterCamera(),
    /** Null when the server could not summarise the printer's report; the list then shows the state only. */
    val summary: PrinterSummary? = null,
    /** The model's name ("H2D" for "O1D"); servers before 0.3 send only [model]. */
    @SerialName("model_name") val modelName: String? = null,
    /** `bambu` or `klipper`; servers before 0.4 send none (Bambu only then). */
    val family: String = "bambu",
    /** A certificate is pinned for it (never which); servers before the printer edit routes send none. */
    val pinned: Boolean = false,
    /** A Klipper printer's Moonraker host name or address; none for a Bambu printer. */
    val host: String? = null,
    /** Auto can be chosen for a load here (two or more slots the Hub can watch); servers before it send none, so false. */
    @Serializable(with = LenientBool::class) @SerialName("auto_possible") val autoPossible: Boolean = false,
    /** What the Hub's Klipper listener did about this printer when it was added (a note or an offer); none otherwise. */
    val listener: String? = null,
    /** True when the Hub could not change the listener and hands over to the console's Klipper screen (set by the add call). */
    @kotlinx.serialization.Transient val listenerHandOff: Boolean = false,
) {
    /** What to show for the model: its name, else the code an older server sent, else null. */
    val shownModel: String? get() = modelName?.takeIf { it.isNotBlank() } ?: model?.takeIf { it.isNotBlank() }

    /** The [state] codes the Home panel tells apart; the others all mean "needs a look". */
    companion object {
        const val STATE_CONNECTED = "connected"
        const val STATE_OFFLINE = "offline"
        const val STATE_WRONG_CODE = "wrong_code"
        const val STATE_NOT_CONFIGURED = "not_configured"
    }
}

/** One Moonraker the Hub's scan answered from (`POST /api/printers/scan`); [configured] when it is already a printer. */
@Serializable
data class KlipperFound(
    val id: String = "",
    val host: String,
    @Serializable(with = LenientInt::class) val port: Int = 7125,
    val name: String = "",
    val configured: Boolean = false,
)

@Serializable
data class Temp(
    @Serializable(with = LenientDouble::class) val current: Double? = null,
    @Serializable(with = LenientDouble::class) val target: Double? = null,
)

@Serializable
data class Temps(val nozzle: List<Temp> = emptyList(), val bed: Temp? = null, val chamber: Temp? = null)

@Serializable
data class SlotSpool(
    @Serializable(with = LenientNullableInt::class) val id: Int? = null,
    val name: String = "",
    val material: String = "",
    @SerialName("color_hex") val colorHex: String = "",
    @Serializable(with = LenientDouble::class) @SerialName("remaining_weight") val remainingWeight: Double? = null,
)

/** A spool assigned to an empty slot that waits to load there: [spoolId] is the Hub's spool, null when it sent none. */
@Serializable
data class SlotPending(
    @Serializable(with = LenientNullableInt::class) @SerialName("spool_id") val spoolId: Int? = null,
)

/** `pending`: an object is a waiting spool; absent, null or any other shape is none (older Hubs send none). */
@OptIn(ExperimentalSerializationApi::class)
internal object LenientPending : KSerializer<SlotPending?> {
    override val descriptor: SerialDescriptor = SlotPending.serializer().descriptor.nullable
    override fun deserialize(decoder: Decoder): SlotPending? {
        val d = decoder as? JsonDecoder ?: throw SerializationException("JSON only")
        val obj = d.decodeJsonElement() as? JsonObject ?: return null
        return SlotPending(spoolId = (obj["spool_id"] as? JsonPrimitive)?.takeIf { it !is JsonNull }?.content?.toDoubleOrNull()?.roundToInt())
    }
    override fun serialize(encoder: Encoder, value: SlotPending?) =
        (encoder as JsonEncoder).encodeJsonElement(
            if (value == null) JsonNull else JsonObject(mapOf("spool_id" to (value.spoolId?.let(::JsonPrimitive) ?: JsonNull))),
        )
}

/**
 * [say] is how the slot is spoken (`["external", "left"]`); [present] / [reading] are null when unknown. Older
 * servers send none of the three. [sensorEmpty]: a spool is set and the printer's sensor reads empty. [pending] is a spool waiting to load into this empty slot.
 */
@Serializable
data class AmsSlot(
    @Serializable(with = LenientInt::class) val slot: Int,
    val label: String = "",
    val type: String = "",
    @SerialName("color_hex") val colorHex: String = "",
    val active: Boolean = false,
    val spool: SlotSpool? = null,
    @Serializable(with = SayWords::class) val say: List<String> = emptyList(),
    @Serializable(with = LenientNullableBool::class) val present: Boolean? = null,
    @Serializable(with = LenientNullableBool::class) val reading: Boolean? = null,
    @SerialName("sensor_empty") @Serializable(with = LenientBool::class) val sensorEmpty: Boolean = false, // the slot's filament sensor reads empty
    @Serializable(with = LenientPending::class) val pending: SlotPending? = null,
    /** The Hub can see a spool go into this slot, so Auto may choose it; older servers send none (false). */
    @Serializable(with = LenientBool::class) val watchable: Boolean = false,
)

/**
 * [kind] is an AMS type key (`ams`, `ams_ht`, `ams_2pro`, ...) or `ext`: an external spool holder, one slot labelled
 * `Ext`, `Ext-L` or `Ext-R`. [typeName] is the type for people (`AMS 2 Pro`); blank from older servers.
 */
@Serializable
data class AmsUnit(
    @Serializable(with = LenientInt::class) val unit: Int,
    val label: String = "",
    val kind: String = "ams",
    val slots: List<AmsSlot> = emptyList(),
    @SerialName("type_name") val typeName: String = "",
    @Serializable(with = SayWords::class) val say: List<String> = emptyList(),
)

/** `say`: a list of words, or one text (split at spaces); anything else is no words. */
internal object SayWords : KSerializer<List<String>> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor("SayWords", PrimitiveKind.STRING)
    override fun deserialize(decoder: Decoder): List<String> {
        val el = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement()
        val words = when (el) {
            is JsonArray -> el.mapNotNull { (it as? JsonPrimitive)?.takeIf { p -> p !is JsonNull }?.content }
            is JsonPrimitive -> if (el is JsonNull) emptyList() else listOf(el.content)
            else -> emptyList()
        }
        return words.flatMap { it.split(' ') }.filter { it.isNotBlank() }
    }
    override fun serialize(encoder: Encoder, value: List<String>) =
        (encoder as JsonEncoder).encodeJsonElement(JsonArray(value.map(::JsonPrimitive)))
}

@Serializable
data class HmsAlert(val code: String, val text: String = "")

/** `GET /api/printers/{id}` `status`. [eta] is ISO-8601 to the minute or null; [light] `on`/`off`/null. */
@Serializable
data class PrinterStatus(
    @SerialName("gcode_state") val gcodeState: String = "UNKNOWN",
    val stage: String = "",
    val job: String = "",
    @Serializable(with = LenientInt::class) val percent: Int = 0,
    @Serializable(with = LenientNullableInt::class) val layer: Int? = null,
    @Serializable(with = LenientNullableInt::class) @SerialName("total_layers") val totalLayers: Int? = null,
    @Serializable(with = LenientInt::class) @SerialName("remaining_min") val remainingMin: Int = 0,
    val eta: String? = null,
    val temps: Temps = Temps(),
    val ams: List<AmsUnit> = emptyList(),
    val hms: List<HmsAlert> = emptyList(),
    val reused: List<String> = emptyList(),  // slots whose spool number another spool had before, in the Hub's words
    val light: String? = null,
    @Serializable(with = LenientNullableLong::class) val updated: Long? = null,
)

/** [status] is null while the server has no connection to the printer. [auto] is the Auto assignment waiting here, if any. */
@Serializable
data class PrinterDetail(
    val printer: Printer,
    val status: PrinterStatus? = null,
    @Serializable(with = LenientAuto::class) val auto: AutoWait? = null,
)

/** The spool an Auto assignment waits for. */
data class AutoSpool(val id: Int?, val name: String, val material: String, val colorHex: String)

/**
 * An Auto assignment on a printer (`auto` of `GET api/printers/{id}`): [state] `waiting`, or `choose` when two slots
 * were loaded and [slots] (labels) are to be chosen from. [text] is the Hub's own sentence for it; [expiresAt] is as sent.
 */
data class AutoWait(
    val spoolId: Int?,
    val spool: AutoSpool?,
    val state: String,
    val slots: List<String>,
    val text: String,
    val expiresAt: String?,
) {
    val choosing: Boolean get() = state == STATE_CHOOSE

    companion object {
        const val STATE_WAITING = "waiting"
        const val STATE_CHOOSE = "choose"
    }
}

/** `auto`: an object is an assignment; absent, null or any other shape is none (a Hub without Auto sends none). */
@OptIn(ExperimentalSerializationApi::class)
internal object LenientAuto : KSerializer<AutoWait?> {
    override val descriptor: SerialDescriptor = PrimitiveSerialDescriptor("LenientAuto", PrimitiveKind.STRING).nullable
    override fun deserialize(decoder: Decoder): AutoWait? {
        val obj = (decoder as? JsonDecoder ?: throw SerializationException("JSON only")).decodeJsonElement() as? JsonObject
            ?: return null
        val spool = (obj["spool"] as? JsonObject)?.let {
            AutoSpool(
                it["id"].primitiveInt(), it["name"].primitiveText().orEmpty(), it["material"].primitiveText().orEmpty(),
                it["color_hex"].primitiveText().orEmpty(),
            )
        }
        return AutoWait(
            spoolId = obj["spool_id"].primitiveInt() ?: spool?.id,
            spool = spool,
            // anything but "choose" is a plain wait
            state = if (obj["state"].primitiveText() == AutoWait.STATE_CHOOSE) AutoWait.STATE_CHOOSE else AutoWait.STATE_WAITING,
            slots = obj["slots"].labels(),
            text = obj["text"].primitiveText().orEmpty(),
            expiresAt = obj["expires_at"].primitiveText(),
        )
    }
    override fun serialize(encoder: Encoder, value: AutoWait?) = (encoder as JsonEncoder).encodeJsonElement(JsonNull)
}

/** The Hub's own sentence of a refusal (`message`, as on every kit route). Null when the reply was not the Hub speaking. */
val ApiError.autoText: String? get() = message.takeUnless { notFromHub }

/** The spool an Auto load replaces: the one that was waiting. */
data class AutoReplaces(val spoolId: Int?, val name: String)

/**
 * `POST api/printers/{id}/slots/auto/load`. A dry run answers [watching] (the slot labels the Hub will watch) and, when
 * another spool was waiting, [replaces]; the real call answers [pending] true and [message]. Read leniently by [parse].
 */
data class AutoLoadResult(
    val watching: List<String> = emptyList(),
    val replaces: AutoReplaces? = null,
    val dryRun: Boolean = false,
    val pending: Boolean = false,
    val expiresIn: Int? = null,
    val message: String = "",
) {
    companion object {
        fun parse(body: JsonElement): AutoLoadResult {
            val obj = body as? JsonObject ?: return AutoLoadResult()
            val replaces = (obj["replaces"] as? JsonObject)?.let {
                AutoReplaces(it["spool_id"].primitiveInt(), it["name"].primitiveText().orEmpty())
            }
            return AutoLoadResult(
                watching = obj["watching"].labels(),
                replaces = replaces,
                dryRun = obj["dry_run"].primitiveText() == "true",
                pending = obj["pending"].primitiveText() == "true",
                expiresIn = obj["expires_in"].primitiveInt(),
                message = obj["message"].primitiveText().orEmpty(),
            )
        }
    }
}

/** `POST /api/printers/{id}/command`; [reply] is the server's `{ok, reply}` result for the printer's answer. */
@Serializable
data class CommandResult(val ok: Boolean = false, val reply: JsonElement? = null)

@Serializable
data class MapSlot(
    val label: String,
    @Serializable(with = LenientNullableInt::class) @SerialName("ams_id") val amsId: Int? = null,
    @Serializable(with = LenientNullableInt::class) @SerialName("tray_id") val trayId: Int? = null,
    @Serializable(with = LenientNullableInt::class) val global: Int? = null,
)

/**
 * `GET /api/printers/{id}/map`. [state] is `none`, `running`, `done` or `failed`; [observe]: usage is logged only.
 * [notes]: what a good result does not settle yet (not problems). [problemsOld]: the problems are from a job an earlier
 * server run finished (at [finished], epoch seconds), so they say what happened then, not what is wrong now.
 * [stale]: the printer's layout changed since the map was made. [suspect]: two prints in a row disagreed with the map.
 * [schemeUnsettled]: the loaded slots fit more than one numbering scheme (null: a server that does not say).
 * [outcome] and [reason] (v0.5.0 servers): the server's one reading of the flags and why a job stopped short of a
 * confirmed map; [outcomeText] and [nextStep] are its sentences for them. Null on an older server.
 * [reportWanted]: why a printer report would help (a code; null when it wouldn't), [reportWhy] the server's sentence.
 */
@Serializable
data class MapStatus(
    val state: String = "none",
    val step: String = "",
    val slots: List<MapSlot> = emptyList(),
    val calibrated: Boolean = false,
    val observe: Boolean = false,
    val problems: List<String> = emptyList(),
    val notes: List<String> = emptyList(),
    @SerialName("problems_old") val problemsOld: Boolean = false,
    val finished: Double? = null,
    val stale: Boolean = false,
    val suspect: Boolean = false,
    @SerialName("scheme_unsettled") val schemeUnsettled: Boolean? = null,
    val outcome: String? = null,
    val reason: String? = null,
    @SerialName("outcome_text") val outcomeText: String? = null,
    @SerialName("next_step") val nextStep: String? = null,
    @SerialName("report_wanted") val reportWanted: String? = null,
    @SerialName("report_why") val reportWhy: String? = null,
)

/** `POST /api/printers/{id}/report`: the printer report as XML text and the file name the server gave it. */
@Serializable
data class PrinterReport(val name: String, val xml: String)

@Serializable
data class LoadSlot(
    val label: String,
    @Serializable(with = LenientNullableInt::class) @SerialName("ams_id") val amsId: Int? = null,
    @Serializable(with = LenientNullableInt::class) @SerialName("tray_id") val trayId: Int? = null,
)

/** The owner's own Bambu Studio preset the slot is set to. */
@Serializable
data class PresetRef(@SerialName("filament_id") val filamentId: String = "", val name: String = "")

/**
 * `POST /api/printers/{id}/slots/{label}/load`. A dry run says what would happen ([confirmed] false, no [problems]);
 * after a real load [confirmed] is false while the printer has not reported the new setting yet.
 */
@Serializable
data class LoadResult(
    val spool: JsonObject? = null,
    val slot: LoadSlot,
    val preset: PresetRef? = null,
    @Serializable(with = LenientDouble::class) @SerialName("nozzle_mm") val nozzleMm: Double? = null,
    @SerialName("nozzle_assumed") val nozzleAssumed: Boolean = false,
    /** A dry run may send null here; read as false. */
    @Serializable(with = LenientBool::class) val confirmed: Boolean = false,
    val problems: List<String> = emptyList(),
    /** Spools now in that slot that go back to their previous place (not in the contract; shown when sent). */
    @SerialName("moved_back") val movedBack: List<MovedBack> = emptyList(),
    /** A Bambu Lab load that has not happened yet: the spool is assigned to the slot and waits for it (phase 3). */
    @Serializable(with = LenientBool::class) val pending: Boolean = false,
)

@Serializable
data class MovedBack(@Serializable(with = LenientNullableInt::class) val id: Int? = null, val location: String = "")

/**
 * `POST /api/printers/{id}/slots/{label}/unload`; [location] is where the spool goes back to. [movedBack] lists every
 * spool that was at that slot's location and where each goes (usually just the one).
 */
@Serializable
data class UnloadResult(
    val spool: JsonObject? = null,
    val slot: LoadSlot,
    val location: String = "",
    @SerialName("moved_back") val movedBack: List<MovedBack> = emptyList(),
    /** A spool that was waiting for this slot is waiting no more (phase 3); false from an older Hub. */
    @Serializable(with = LenientBool::class) @SerialName("waiting_ended") val waitingEnded: Boolean = false,
)

/**
 * One line of `GET /api/printers/{id}/usage`. [id] may be sent as a number or a string; it is kept as text.
 * [observe]: only logged, nothing was taken off a spool. [error] is a code when the deduction could not be made.
 * [attempt] is there when the error is `deduction_uncertain` and the owner can say what happened; [why] with it when
 * nothing was sent yet, for example `other_spool`.
 */
@Serializable
data class UsageEntry(
    @Serializable(with = TextId::class) val id: String,
    val at: String = "",
    val job: String? = null,
    @Serializable(with = LenientDouble::class) val grams: Double? = null,
    @Serializable(with = LenientNullableInt::class) @SerialName("spool_id") val spoolId: Int? = null,
    val slot: String? = null,
    val observe: Boolean = false,
    val undone: Boolean = false,
    val error: String? = null,
    @Serializable(with = LenientNullableInt::class) val attempt: Int? = null,   // the number an answer names
    val why: String? = null,   // what the Hub does not know, as a code
)

/** A position the owner can load from; [id] is its slot label. [status]: `pending`, `confirmed`, `by_hand`, `skipped`. */
@Serializable
data class ManualPosition(
    val id: String,
    val label: String,
    val status: String = "pending",
    @SerialName("reported_label") val reportedLabel: String? = null,
    val nozzle: String? = null,
)

/** What the printer now reports loaded; [reported] is opaque and goes back unchanged in a confirm. */
@Serializable
data class ManualSeen(
    val reported: JsonObject = JsonObject(emptyMap()),
    @SerialName("reported_label") val reportedLabel: String = "",
    val nozzle: String? = null,
    @SerialName("nozzle_reported") val nozzleReported: Boolean = false,
    val settled: Boolean = false,
)

@Serializable
data class ManualStepPosition(val id: String, val label: String)

/** The position asked now: [say] is the instruction, [ask] the question once a load has settled (null before). */
@Serializable
data class ManualStep(
    val position: ManualStepPosition,
    val say: String = "",
    val seen: ManualSeen? = null,
    val ask: String? = null,
)

/** A slot the owner can pick by hand when the printer reports no loads. */
@Serializable
data class ManualChoice(val reported: JsonObject = JsonObject(emptyMap()), val label: String)

/**
 * `GET /api/printers/{id}/manual-map`: one session per printer, shared with the setup page. [step] is null once every
 * position has an answer or the session is closed; [choices] comes with [reportsLoads] false; [offerReport]: the
 * one-time question whether to share the map in a printer report, after a closed session that confirmed something.
 */
@Serializable
data class ManualMapState(
    val session: String = "",
    val open: Boolean = false,
    @SerialName("dual_nozzle") val dualNozzle: Boolean = false,
    @SerialName("reports_loads") val reportsLoads: Boolean = true,
    val step: ManualStep? = null,
    val positions: List<ManualPosition> = emptyList(),
    val summary: String = "",
    @SerialName("offer_report") val offerReport: Boolean = false,
    val choices: List<ManualChoice> = emptyList(),
)

/** `POST .../manual-map/offer`: the server's sentence for the owner's answer. */
@Serializable
data class ManualOfferAnswer(val share: Boolean = false, val message: String = "")

/** `POST /api/printers/{id}/slots/{label}/clear`. A dry run only says what would happen ([dryRun] true). */
data class ClearResult(
    val slot: String,
    /** The spool that was recorded in the slot (its view), or null when none was. */
    val spool: JsonObject?,
    /** Where that spool goes back to. */
    val movedBack: String?,
    /** A spool that was waiting for this slot is waiting no more. */
    val waitingEnded: Boolean,
    /** The slot's setting on the printer was cleared too (Klipper, printer online). */
    val printerCleared: Boolean,
    val dryRun: Boolean,
    /** The Hub's own sentence about what the printer still shows (Bambu Lab); absent on older answers. */
    val text: String? = null,
)
