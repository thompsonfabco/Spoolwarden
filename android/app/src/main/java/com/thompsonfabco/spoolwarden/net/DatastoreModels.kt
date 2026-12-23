package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject

/**
 * The Hub's `GET api/datastore-status`, format 1 (docs/architecture/datastore-mode.md, "Status for the interfaces").
 * Fields the app does not know are ignored; codes it does not know are kept as the Hub wrote them.
 */
data class DatastoreStatus(
    val mode: String, // the database mode the Hub's record names
    /** False: the short answer for a caller without the right to see the Checks, or while no sign-in can be read. */
    val available: Boolean = true,
    val reason: String = "", // why something is wrong; empty when all is well
    /** The Hub's English sentence for [reason]; used only for a reason the app has no text for. */
    val message: String = "",
    /** The Hub's English action; used only for an action id the app has no text for. */
    val action: String = "",
    val actionId: String = "", // which advice applies
    /** `none`, `available` or `unavailable`. */
    val progress: String = "none", // whether a move's checkpoint is there
    val phase: String = "", // the last checkpoint of a move
    val done: Long? = null, // domains imported
    val total: Long? = null, // domains to import
    val observedAgeS: Long? = null, // seconds since the checkpoint was written
    val backupAgeS: Long? = null, // seconds since the last backup
    /** Component name to `ok`, `failed` or `unchecked`, in the Hub's order. */
    val components: Map<String, String> = emptyMap(),
    /** The inventory service's unit, sent with the one action that names it. */
    val unit: String? = null,
)

object DatastoreWire {
    const val FORMAT = 1L // the only answer format this app reads

    /** null when the answer is of another format or names no mode: nothing in it may then be believed. */
    fun status(root: JsonElement): DatastoreStatus? {
        val o = root as? JsonObject ?: return null
        val mode = o.str("mode")?.takeIf { it.isNotBlank() }
        if (o.long("format") != FORMAT || mode == null) return null
        return DatastoreStatus(
            mode = mode,
            available = o.bool("available") ?: false,
            reason = o.str("reason").orEmpty(),
            message = o.str("message").orEmpty(),
            action = o.str("action").orEmpty(),
            actionId = o.str("action_id").orEmpty(),
            progress = o.str("progress") ?: "none",
            phase = o.str("phase").orEmpty(),
            done = o.long("done"),
            total = o.long("total"),
            observedAgeS = o.long("observed_age_s"),
            backupAgeS = o.long("backup_age_s"),
            components = (o["components"] as? JsonObject)?.let { parts ->
                parts.keys.mapNotNull { key -> parts.str(key)?.let { key to it } }.toMap()
            }.orEmpty(),
            unit = o.str("unit")?.takeIf { it.isNotBlank() },
        )
    }
}
