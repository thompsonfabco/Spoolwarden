package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive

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
    /** A field of the answer is missing, of a wrong type or unknown: it must not be called all well. */
    val unclear: Boolean = false,
)

object DatastoreWire {
    const val FORMAT = 1L // the only answer format this app reads

    /** null when the answer is of another format or names no mode: nothing in it may then be believed. */
    fun status(root: JsonElement): DatastoreStatus? {
        val o = root as? JsonObject ?: return null
        val mode = o.str("mode")?.takeIf { it.isNotBlank() }
        if (o.long("format") != FORMAT || number(o, "format") != FORMAT || mode == null) return null
        val available = o.bool("available").takeIf { (o["available"] as? JsonPrimitive)?.isString == false }
        val progress = o.str("progress")
        val parts = (o["components"] as? JsonObject)?.let { parts ->
            parts.keys.mapNotNull { key -> parts.str(key)?.let { key to it } }.toMap()
        }.orEmpty()
        return DatastoreStatus(
            mode = mode,
            available = available ?: false,
            reason = o.str("reason").orEmpty(),
            message = o.str("message").orEmpty(),
            action = o.str("action").orEmpty(),
            actionId = o.str("action_id").orEmpty(),
            progress = progress ?: "none",
            phase = o.str("phase").orEmpty(),
            done = o.long("done"),
            total = o.long("total"),
            observedAgeS = o.long("observed_age_s"),
            backupAgeS = o.long("backup_age_s"),
            components = parts,
            unit = o.str("unit")?.takeIf { it.isNotBlank() },
            unclear = unclear(o, available, progress, parts),
        )
    }

    /**
     * Whether the Hub's answer [o] leaves something unsaid. The short answer (not [available]) holds the reason and the
     * action only; the full one also the move, the last backup and the components.
     */
    private fun unclear(o: JsonObject, available: Boolean?, progress: String?, parts: Map<String, String>): Boolean {
        if (available == null || listOf("reason", "action", "action_id").any { text(o, it) == null }) return true
        // an action without a reason says something is wrong and not what
        if (text(o, "reason") == "" && SAID_WITH_A_REASON.any { !text(o, it).isNullOrEmpty() }) return true
        if (!available) return "progress" in o && progress !in PROGRESS
        if (text(o, "message") == null || text(o, "progress") !in PROGRESS || !count(o, "backup_age_s")) return true
        if (progress == "available") {
            if (text(o, "phase") == null || listOf("done", "total", "observed_age_s").any { !count(o, it) }) return true
            val done = o.long("done")
            val total = o.long("total")
            if (done != null && total != null && done > total) return true
        }
        val sent = o["components"] as? JsonObject ?: return true
        return sent.isEmpty() || parts.size != sent.size || sent.keys.any { text(sent, it) !in STATES }
    }

    /** [key] is there and holds nothing, or a number of zero or more. */
    private fun count(o: JsonObject, key: String): Boolean =
        key in o && (o[key] is JsonNull || (number(o, key) ?: -1) >= 0)

    /** [key]'s text, or null when it is missing or not a text. */
    private fun text(o: JsonObject, key: String): String? = (o[key] as? JsonPrimitive)?.takeIf { it.isString }?.content

    /** [key]'s number, or null when it is missing or not a number. */
    private fun number(o: JsonObject, key: String): Long? =
        if ((o[key] as? JsonPrimitive)?.isString == false) o.long(key) else null

    private val SAID_WITH_A_REASON = listOf("message", "action", "action_id") // empty when nothing is wrong
    private val PROGRESS = setOf("none", "available", "unavailable") // whether a move's checkpoint is there
    private val STATES = setOf("ok", "failed", "unchecked") // what a component can be
}
