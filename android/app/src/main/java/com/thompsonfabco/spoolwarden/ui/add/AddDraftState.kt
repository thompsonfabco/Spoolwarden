package com.thompsonfabco.spoolwarden.ui.add

import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ParentList
import com.thompsonfabco.spoolwarden.net.StorageAnswer
import com.thompsonfabco.spoolwarden.net.FilamentChoice
import com.thompsonfabco.spoolwarden.net.VendorChoice
import com.thompsonfabco.spoolwarden.ui.isValidWeight
import com.thompsonfabco.spoolwarden.ui.storage.Place
import java.io.File
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.longOrNull

/**
 * Photos (Capture, Reading) -> Check the spools (Review) -> Preview (Previewing, Preview, Adding) -> Spools added (Done).
 * Adding by hand ([AddUiState.manual]) starts at Review with no items: the person picks filaments or types new ones in.
 */
enum class Stage { Capture, Reading, Review, Previewing, Preview, Adding, Done }

/**
 * A problem shown to the person (05-android-app 6.2, 3.5). [canRetry] offers "Try again" (repeats the failed step; a
 * failed read is retried from the photos the Hub kept). [canDropTag] offers adding without the tag; [canAddByHand]
 * offers adding by hand instead; [pairAgain] sends the person to pairing, and with [expectedFingerprint] and
 * [actualFingerprint] it is a changed Hub certificate. [olderHub] offers discarding the draft or adding again, for a save
 * that an older Hub cannot finish. [detail] is what the Hub said, shown as given.
 */
data class AddError(
    val message: AddText,
    val detail: String? = null,
    val canRetry: Boolean = false,
    val canDropTag: Boolean = false,
    val canAddByHand: Boolean = false,
    val pairAgain: Boolean = false,
    val expectedFingerprint: String? = null,
    val actualFingerprint: String? = null,
    val olderHub: Boolean = false, // the Hub that answered does not know save ids
)

/**
 * A real add failed after it may have written to Spoolman: [spoolIds] are the spools the Hub reported as created (a
 * partial `spoolman_error`, with its [hubMessage]); empty when the reply was lost and nothing is known.
 */
data class AddedBefore(val spoolIds: List<Long>, val hubMessage: String? = null)

/** Something that happened to the draft that the screen answers with a snackbar (and an "Undo"). */
sealed interface AddEvent {
    data object PhotoRemoved : AddEvent
    data object SpoolRemoved : AddEvent
}

/** One thing the Hub's check refused: [text] as the Hub gave it; [index] and [key] name the field when it does. */
data class PreviewProblem(val text: String, val index: Int? = null, val key: String? = null)

data class AddUiState(
    val stage: Stage = Stage.Capture,
    val draftId: String? = null,
    val photos: List<File> = emptyList(),
    val hint: String = "",
    val tag: String? = null,
    val weight: Double? = null,
    val weightInvalid: Boolean = false,
    val sealed: Boolean = true,
    val questions: List<String> = emptyList(),
    /** The read's items as the server sent them, plus the user's edits; sent back to `add` as-is. */
    val items: List<JsonObject> = emptyList(),
    /** Notices of the read (the Hub's own words) and the app's note on a weight it could not use. */
    val notices: List<AddText> = emptyList(),
    val previewLines: List<String> = emptyList(),
    /** What the Hub says each item does (its dry run, per item); empty from an older Hub: the rows use the app's own items. */
    val previewItems: List<JsonObject> = emptyList(),
    /** The spool panels that are open on the Check step (null: not touched yet, the first one is open); kept across the Preview step. */
    val openPanels: Set<Int>? = null,
    /** The Hub's check came back with problems or failed: the preview is not usable and Add stays off. */
    val previewFailed: Boolean = false,
    /** The last preview's offer: the Hub takes a save with an id, and this `save_sender` goes with it. */
    val saveReplayV1: Boolean = false,
    val saveSender: String? = null, // whose ids these are, as the Hub said
    /** An add was sent and has no final answer: it stays on the Preview step, unchanged, until it is sent again and answered. */
    val waiting: Boolean = false,
    /** What the Hub refused, one entry each (the Hub's words); each has a "Fix" back to the field. */
    val problems: List<PreviewProblem> = emptyList(),
    /** The Hub's record of the add (`history_id`), for "Open in Recently added". */
    val historyId: String? = null,
    /** The tag that was sent with the add that finished (the Done step says it is linked). */
    val doneTag: String? = null,
    /** The Hub still writes the history of the spools just added (the Done step says so). */
    val finishing: Boolean = false,
    /** The field a "Fix" or "Show" asks the Check step to open and focus (item index, item key); cleared once done. */
    val focus: Pair<Int, String>? = null,
    /** A spool just added or put back: the Check step opens its panel (item index); cleared once done. */
    val reveal: Int? = null,
    val spoolIds: List<Int> = emptyList(),
    val resultLines: List<String> = emptyList(),
    val locations: List<String> = emptyList(),
    /** The locations with how full each is; names only from an older Hub. */
    val storage: StorageAnswer = StorageAnswer(),
    /** Per item index: where "Automatic" put the spools in the last preview, and why; dropped by any edit. */
    val autoPlaces: Map<Int, List<Place>> = emptyMap(),
    val error: AddError? = null,
    /** Bumped when items or fields are replaced wholesale (read, restore, remove), so screens reset their text. */
    val generation: Int = 0,
    /** A real add may already have written spools; the next real add needs [AddViewModel.addAgain]. */
    val addedBefore: AddedBefore? = null,
    /** The "Add these spools again?" dialog is open (Add was tapped while [addedBefore] is set). */
    val askAddAgain: Boolean = false,
    /** Bambu Studio parents per material (for the parent dropdown); a material missing here is not loaded yet. */
    val parents: Map<String, ParentList> = emptyMap(),
    /** The server refused a picked Bambu parent (`unknown_parent`); shown at the picked parent fields until an edit. */
    val parentError: String? = null,
    /** Adding by hand: no photos, items come from the filament picker or "New filament". */
    val manual: Boolean = false,
    /** The picker's search text and the filaments it found (manual add). */
    val filamentQuery: String = "",
    val filaments: List<FilamentChoice> = emptyList(),
    val filamentsLoading: Boolean = false,
    /** How many filaments match in all (the Hub pages the picker); more than listed means "N more: type more". */
    val filamentsTotal: Int = 0,
    val filamentsError: AddText? = null,
    /** Vendor suggestions for a new filament (manual add). */
    val vendors: List<VendorChoice> = emptyList(),
    /** The server's complaint about one field (item index -> item key -> text), shown at that field until an edit. */
    val fieldErrors: Map<Int, Map<String, String>> = emptyMap(),
    /** Share corrections is on at the Hub: the Check step says fields changed there will wait to be shared (null/false: no line). */
    val shareOn: Boolean = false,
) {
    /** What each item still needs before Preview (item keys); empty lists when complete. */
    val missing: List<List<String>>
        get() = items.map { missingFields(it, needDensity = manual) }

    /** Every item has what the Hub needs (a read's density is the Hub's to ask for, so the photo path leaves it out). */
    val complete: Boolean
        get() = missing.all { it.isEmpty() }

    /** Every item has a whole spool count of at least 1 (Preview is blocked otherwise). */
    val countsValid: Boolean
        get() = items.all { ((it[AddKeys.COUNT] as? JsonPrimitive)?.intOrNull ?: 0) >= 1 }

    /** No item has an empty-spool weight (tare) of 0 g or less, e.g. from a read (blank = unknown is allowed). */
    val taresValid: Boolean
        get() = items.all { item ->
            val tare = (item[AddKeys.TARE] as? JsonPrimitive)?.takeIf { !it.isString }?.contentOrNull?.toDoubleOrNull()
            tare == null || isValidWeight(tare)
        }
}

/**
 * Declarative validation rule for one draft item field.
 * [check] returns true when the field's value in the item satisfies the requirement.
 */
internal data class FieldRule(
    val key: String,
    val onlyWhenNeedDensity: Boolean = false,
    val check: (JsonObject) -> Boolean,
)

internal val DRAFT_FIELD_RULES: List<FieldRule> = listOf(
    FieldRule(AddKeys.VENDOR) { !it.text(AddKeys.VENDOR).isNullOrBlank() },
    FieldRule(AddKeys.NAME) { !it.text(AddKeys.NAME).isNullOrBlank() },
    FieldRule(AddKeys.MATERIAL) { !it.text(AddKeys.MATERIAL).isNullOrBlank() },
    FieldRule(AddKeys.NET) { it.num(AddKeys.NET)?.let(::isValidWeight) == true },
    FieldRule(AddKeys.TARE) { it.num(AddKeys.TARE)?.let(::isValidWeight) == true },
    FieldRule(AddKeys.DENSITY, onlyWhenNeedDensity = true) {
        it.num(AddKeys.DENSITY)?.let(::isValidWeight) == true || defaultDensity(it.text(AddKeys.MATERIAL)) != null
    },
    FieldRule(AddKeys.COUNT) { ((it[AddKeys.COUNT] as? JsonPrimitive)?.intOrNull ?: 0) >= 1 },
)

/**
 * What a manual add item still needs (item keys): vendor, name, material, net, tare and density (unless the
 * material has a usual one), and a spool count. Empty when complete.
 */
internal fun missingFields(item: JsonObject, needDensity: Boolean = true): List<String> =
    DRAFT_FIELD_RULES.filter { (!it.onlyWhenNeedDensity || needDensity) && !it.check(item) }.map { it.key }

/**
 * Any edit makes a preview and a pending retry stale: back to Review (a new preview is needed before Add) and the
 * error is cleared (callers also drop retryAction).
 */
internal fun AddUiState.invalidated(): AddUiState =
    (if (stage == Stage.Preview) copy(stage = Stage.Review, previewLines = emptyList(), previewItems = emptyList()) else this)
        .copy(
            error = null, parentError = null, fieldErrors = emptyMap(), previewFailed = false, problems = emptyList(),
            autoPlaces = emptyMap(),
        )

/**
 * Applies the capture screen's choices to freshly read items: "Sealed" marks every item sealed; a weight becomes
 * `gross` on a single opened spool (one item, count 1) and is otherwise reported as unused.
 */
internal fun applyCaptureChoices(
    items: List<JsonObject>,
    weight: Double?,
    sealed: Boolean,
): Pair<List<JsonObject>, List<AddText>> {
    if (sealed) return items.map { JsonObject(it + (AddKeys.SEALED to JsonPrimitive(true)) - AddKeys.GROSS) } to emptyList()
    if (weight == null) return items to emptyList()
    val one = items.singleOrNull()
    val opened = one != null && one[AddKeys.COUNT]?.jsonPrimitive?.intOrNull == 1 &&
        one[AddKeys.SEALED]?.jsonPrimitive?.booleanOrNull == false
    return if (opened) {
        listOf(JsonObject(one + (AddKeys.GROSS to number(weight)))) to emptyList()
    } else {
        items to listOf(AddText.of(R.string.add_review_weight_unused, grams(weight)))
    }
}

/**
 * An item as sent to `add`: without the app's marker, and with `bambu_parent` only when the user picked it (a parent
 * the server proposed is its own choice already; sending it back would pin it as the user's).
 */
internal fun forAdd(item: JsonObject): JsonObject {
    val picked = (item[AddViewModel.PICKED] as? JsonPrimitive)?.booleanOrNull == true
    val sent = item.filterKeys { !it.startsWith(AddKeys.APP_PREFIX) }
    return JsonObject(if (picked) sent else sent - AddKeys.BAMBU_PARENT)
}

/** The usual density (g/cm3) for a material's family (`PLA+` and `PLA-CF` count as PLA); null when unknown. */
fun defaultDensity(material: String?): Double? =
    AddKeys.DEFAULT_DENSITIES[material.orEmpty().trim().uppercase().takeWhile { it.isLetter() }]

/** A 400 from `add` that names one item's field: [index] into the items, [key] the field, [text] what is wrong. */
internal data class FieldError(val index: Int, val key: String, val text: String)

/**
 * Reads the server's `"<vendor> <name>: <field> must be ..."` (or `missing <field>`) message. The item is the one
 * with that vendor and name (or the only item); null when the message names no known field.
 */
internal fun fieldError(message: String, items: List<JsonObject>): FieldError? {
    val split = message.indexOf(": ")
    if (split < 0) return null
    val label = message.substring(0, split)
    val text = message.substring(split + 2).trim()
    val words = text.split(' ')
    val key = (if (words.firstOrNull() == AddKeys.MISSING) words.getOrNull(1) else words.firstOrNull()) ?: return null
    if (key !in AddKeys.FIELD_KEYS) return null
    val index = items.indexOfFirst { "${it.text(AddKeys.VENDOR)} ${it.text(AddKeys.NAME)}" == label }
        .takeIf { it >= 0 } ?: if (items.size == 1) 0 else return null
    return FieldError(index, key, text.replaceFirstChar { it.uppercase() })
}

/** The Hub's rule for intake `line` and `bambu_parent` text (at most 100 characters, no `@`). */
sealed interface TextProblem {
    data object TooLong : TextProblem
    data object HasAt : TextProblem
}

fun intakeTextProblem(value: String): TextProblem? = when {
    value.length > 100 -> TextProblem.TooLong
    '@' in value -> TextProblem.HasAt
    else -> null
}

/** A text value of an item (null when missing, JSON null or not a string). */
internal fun JsonObject.text(key: String): String? = (this[key] as? JsonPrimitive)?.takeIf { it.isString }?.content

/**
 * [key] was edited by the person: its confidence mark is gone (it leaves the read's `estimates` and joins the
 * app-only [AddViewModel.TOUCHED] list, which is never sent).
 */
internal fun JsonObject.touched(key: String?): JsonObject {
    if (key == null) return this
    val keys = (this[AddViewModel.TOUCHED] as? JsonArray).orEmpty()
    val estimates = this[AddKeys.ESTIMATES] as? JsonArray
    var o = this
    if (keys.none { (it as? JsonPrimitive)?.contentOrNull == key }) {
        o = JsonObject(o + (AddViewModel.TOUCHED to JsonArray(keys + JsonPrimitive(key))))
    }
    if (estimates != null && estimates.any { (it as? JsonPrimitive)?.contentOrNull == key }) {
        o = JsonObject(o + (AddKeys.ESTIMATES to JsonArray(estimates.filterNot { (it as? JsonPrimitive)?.contentOrNull == key })))
    }
    return o
}

/** Whole numbers stay integers in the JSON (and on screen). */
internal fun number(v: Double): JsonPrimitive =
    if (v == Math.floor(v) && !v.isInfinite() && kotlin.math.abs(v) < 1e15) JsonPrimitive(v.toLong()) else JsonPrimitive(v)

internal fun grams(v: Double): String = number(v).content

/** The ids of spools a failed `spoolman_error` add had already created. */
internal fun partialIds(e: ApiError): List<Long> = (e.extra[AddKeys.PARTIAL_SPOOL_IDS] as? JsonArray).orEmpty()
    .mapNotNull { (it as? JsonPrimitive)?.longOrNull }
