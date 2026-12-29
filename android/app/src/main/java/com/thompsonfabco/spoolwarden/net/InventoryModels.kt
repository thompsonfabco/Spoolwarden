/**
 * The built-in inventory's own screens over the Hub: first run, the import report, old data, the unfinished-update
 * card, field definitions, currency, and the console hand-offs (plan 5.2).
 *
 * What lives here:
 * - [InventoryState] (`GET api/inventory/state`) and its parts, [FieldDef], and [ConsoleScreens].
 * - [InventoryWire] parsers. Every part the Hub leaves out reads as null or empty: a 0.7.7 Hub has none of them.
 *
 * How to add a field: read it in [InventoryWire] with a default, so an older or newer Hub never fails the screen.
 */
package com.thompsonfabco.spoolwarden.net

import com.thompsonfabco.spoolwarden.R
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull

/** The counts of an import report: what was copied into the inventory. */
data class ImportCounts(val vendors: Long?, val filaments: Long?, val spools: Long?)

/** `ImportReport.to_dict()`: what an import did. [notes] and [difference] are the Hub's own words, shown as given. */
data class ImportReportView(
    val kind: String, // which source the import came from
    val finished: String?, // when the import finished (ISO time)
    val counts: ImportCounts, // how many vendors, filaments and spools were copied
    /** The "import anyway" difference the owner accepted; null: none. */
    val difference: String?,
    val notes: List<String>, // the Hub's own notes, shown as given
    /** How many spools the report flags (no initial weight, used over initial, shared NFC tags). */
    val flagged: Int,
)

/** A Klipper printer that still reports to the old address and is not yet moved (`printers_pending`). */
data class PendingPrinter(val printerId: String, val name: String, val server: String?, val reason: String?)

/** An old data store the Hub keeps aside (names only, never contents). */
data class OldData(val name: String, val kind: String?, val date: String?, val size: Long?)

/** The unfinished-update card: the Hub's one sentence and the line that fixes it (the recovery or repair line). */
data class FailClosedView(val case: String, val text: String, val fix: String?)

/** The Klipper listener facts, read-only. */
data class ListenerView(val on: Boolean, val armed: Boolean, val portHolder: String?, val printerEdits: Boolean)

/** The console's deep links, `key -> hash` (`/api/hub` `console.screens`, also in the state). Empty on a 0.7.7 Hub. */
data class ConsoleScreens(val hashes: Map<String, String>) {
    fun hash(key: String): String? = hashes[key]?.takeIf { it.isNotBlank() }

    companion object {
        val NONE = ConsoleScreens(emptyMap()) // a Hub that names no screens (0.7.7)

        /** The keys of INTERFACES section 1, as the Hub names them. */
        const val IMPORT = "import" // import from an address or a file
        const val REPORT = "report" // the import report and printers pending
        const val OLD_DATA = "old_data" // old data list and its removal
        const val RESTORE = "restore" // restore, with import
        const val KLIPPER = "klipper" // the Klipper compatibility switch
        const val FIELDS = "fields" // field definitions
        const val CURRENCY = "currency" // the currency
        const val VENDORS = "vendors" // vendor edit and delete
        const val API_CLIENTS = "api_clients" // the list of tools let in without a password
    }
}

/** One tool the Hub lets in without a password: the [name] the owner gave it and its [role]. The Hub sends no address. */
data class ApiClient(
    val name: String, // the owner's name for it (may be empty in older entries)
    val role: String, // "read" or "read-write"
)

/** `GET api/inventory/api-clients`: the read-only client list and the console screen that changes it. */
data class ApiClientList(
    val clients: List<ApiClient>, // the tools the Hub lets in
    val consolePath: String?, // the console hash of the screen that edits the list (null: the Hub named none)
    val count: Int = clients.size, // how many tools the Hub says it lets in
) {
    /** The console deep links of this answer, so the usual hand-off cell can open its screen. */
    fun console(): ConsoleScreens = consolePath?.takeIf { it.isNotBlank() }?.let { ConsoleScreens(mapOf(ConsoleScreens.API_CLIENTS to it)) } ?: ConsoleScreens.NONE
}

/** `GET api/inventory/state`. Null parts: the Hub could not read them (or is a 0.7.7 Hub, which has no such call at all). */
data class InventoryState(
    val empty: Boolean, // the Hub has no inventory yet
    val demo: Boolean, // the Hub runs the sample data
    val report: ImportReportView?, // the last import report, if any
    val printersPending: List<PendingPrinter>, // Klipper printers not yet moved
    val oldData: List<OldData>, // old stores kept aside
    val failClosed: FailClosedView?, // the unfinished-update card, if any
    val listener: ListenerView?, // Klipper listener facts, read-only
    val console: ConsoleScreens, // the console deep links the Hub names
)

/** One field definition of a spool, filament or vendor (the Spoolman `field` shape the Hub keeps). */
data class FieldDef(
    val key: String, // the field key
    val name: String, // the field name shown
    val order: Int, // the place in the list
    val fieldType: String, // the field's type (never changed by the app)
    val unit: String?, // the unit, if any
    val defaultValue: String?, // the default value, if any
    val choices: List<String>, // the choices of a choice field
    val multiChoice: Boolean, // more than one choice may be picked
)

/**
 * What a field write sends. With [fieldType] it adds a field and never changes a stored one; without, it changes one and
 * sends only what changed (null: leave it as stored), so a move cannot undo a rename made elsewhere.
 */
data class FieldChange(
    val name: String? = null, // the field's shown name; a new field needs one
    val order: Int? = null, // the place in the list; the app renumbers the whole list to move a field
    val fieldType: String? = null, // required by the Hub for a new key, never sent for an existing one
    val choices: List<String> = emptyList(), // the options of a choice field
)

/** The field types a person can pick for a new field (the Hub's names), in the order the screen lists them. */
object FieldTypes {
    /** The Hub's name of each type and the catalogue text that says it, in the order the screen lists them. */
    val LABELS = linkedMapOf(
        "text" to R.string.inventory_type_text, "integer" to R.string.inventory_type_integer,
        "float" to R.string.inventory_type_float, "boolean" to R.string.inventory_type_boolean,
        "datetime" to R.string.inventory_type_datetime, "choice" to R.string.inventory_type_choice,
    )
    val ALL = LABELS.keys.toList() // the Hub's names, in screen order
    const val CHOICE = "choice" // the type that needs choices
}

/** The entities that carry field definitions, as the routes spell them. */
object FieldEntity {
    const val SPOOL = "spool" // spool fields
    const val FILAMENT = "filament" // filament fields
    const val VENDOR = "vendor" // vendor fields
    val ALL = listOf(SPOOL, FILAMENT, VENDOR) // the order the screen lists them
}

object InventoryWire {
    fun state(root: JsonElement): InventoryState {
        val o = root as? JsonObject ?: JsonObject(emptyMap())
        return InventoryState(
            empty = o.bool("empty") ?: false,
            demo = o.bool("demo") ?: false,
            report = (o["report"] as? JsonObject)?.let(::report),
            printersPending = o.objects("printers_pending").map(::pending),
            oldData = o.objects("old_data").map { d ->
                OldData(d.str("name").orEmpty(), d.str("kind"), d.str("date"), d.long("size"))
            }.filter { it.name.isNotBlank() },
            failClosed = (o["fail_closed"] as? JsonObject)?.let { f ->
                val text = f.str("text")?.takeIf { it.isNotBlank() } ?: return@let null
                FailClosedView(f.str("case").orEmpty(), text, f.str("fix")?.takeIf { it.isNotBlank() })
            },
            listener = (o["listener"] as? JsonObject)?.let { l ->
                ListenerView(
                    on = l.bool("on") ?: false, armed = l.bool("armed") ?: false,
                    portHolder = l.str("port_holder")?.takeIf { it.isNotBlank() }, printerEdits = l.bool("printer_edits") ?: false,
                )
            },
            console = console(o["console"]),
        )
    }

    /** `console: {screens: {key: hash}}`; anything else (no `console`, a 0.7.7 Hub) is [ConsoleScreens.NONE]. */
    fun console(element: JsonElement?): ConsoleScreens {
        val screens = ((element as? JsonObject)?.get("screens") as? JsonObject) ?: return ConsoleScreens.NONE
        return ConsoleScreens(screens.mapNotNull { (k, v) -> (v as? JsonPrimitive)?.takeIf { it.isString }?.contentOrNull?.let { k to it } }.toMap())
    }

    fun report(o: JsonObject): ImportReportView {
        val counts = o["counts"] as? JsonObject
        val anomalies = o["anomalies"] as? JsonObject
        val flagged = anomalies?.values?.sumOf { (it as? JsonArray)?.size ?: 0 } ?: 0
        return ImportReportView(
            kind = o.str("kind").orEmpty(),
            finished = o.str("finished")?.takeIf { it.isNotBlank() },
            counts = ImportCounts(counts?.long("vendors"), counts?.long("filaments"), counts?.long("spools")),
            difference = o.str("difference")?.takeIf { it.isNotBlank() },
            notes = (o["notes"] as? JsonArray).orEmpty().mapNotNull { (it as? JsonPrimitive)?.contentOrNull?.takeIf { s -> s.isNotBlank() } },
            flagged = flagged,
        )
    }

    private fun pending(p: JsonObject) =
        PendingPrinter(p.str("printer_id").orEmpty(), p.str("name").orEmpty(), p.str("server"), p.str("reason"))

    /** The field list of an answer: a list, or an object with `fields`; null for anything else (one field object). */
    fun fieldsOrNull(root: JsonElement): List<FieldDef>? =
        if (root is JsonArray || (root as? JsonObject)?.get("fields") is JsonArray) fields(root) else null

    fun fields(root: JsonElement): List<FieldDef> =
        ((root as? JsonArray) ?: ((root as? JsonObject)?.get("fields") as? JsonArray)).orEmpty().mapNotNull { e ->
            val f = e as? JsonObject ?: return@mapNotNull null
            val key = f.str("key")?.takeIf { it.isNotBlank() } ?: return@mapNotNull null
            FieldDef(
                key = key, name = f.str("name").orEmpty(), order = f.long("order")?.toInt() ?: 0,
                fieldType = f.str("field_type").orEmpty(), unit = f.str("unit")?.takeIf { it.isNotBlank() },
                defaultValue = f.str("default_value")?.takeIf { it.isNotBlank() },
                choices = (f["choices"] as? JsonArray).orEmpty().mapNotNull { (it as? JsonPrimitive)?.contentOrNull },
                multiChoice = f.bool("multi_choice") ?: false,
            )
        }.sortedBy { it.order }

    /** `{clients: [{name, role}], count, console_path}`; an entry with an unknown or missing role is dropped, anything else reads as empty. */
    fun apiClients(root: JsonElement): ApiClientList {
        val o = root as? JsonObject ?: JsonObject(emptyMap())
        val clients = o.objects("clients").mapNotNull { c ->
            val role = c.str("role")?.takeIf { it == "read" || it == "read-write" } ?: return@mapNotNull null
            ApiClient(c.str("name").orEmpty(), role)
        }
        return ApiClientList(
            clients = clients,
            consolePath = o.str("console_path")?.takeIf { it.isNotBlank() },
            count = o.long("count")?.toInt() ?: clients.size,
        )
    }

    /** `{currency: "EUR"}`; null when the answer has no currency. */
    fun currency(root: JsonElement): String? = (root as? JsonObject)?.str("currency")?.trim()?.takeIf { it.isNotEmpty() }
}
