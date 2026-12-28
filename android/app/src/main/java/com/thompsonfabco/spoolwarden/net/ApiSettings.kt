/**
 * Alerts configuration, Weigh Station voice, slicer profiles/sync, Hub status, demo, and local catalog endpoints on [Api].
 *
 * What lives here:
 * - Alerts & low spools: [Api.alertsConfig], [Api.patchAlerts], [Api.sendTestAlert], [Api.lowSpools].
 * - Weigh Station voice: [Api.voice], [Api.patchVoice], [Api.testVoice].
 * - Profiles, slicer sync & spec library: [Api.profileStatus], [Api.requestBuild], [Api.profileLines], [Api.parents],
 *   [Api.orcaParents], [Api.presetUpdates], [Api.acceptPresetUpdates], [Api.restoreDeletedPresets], [Api.propose],
 *   [Api.setLineParent], [Api.uncoveredFilaments], [Api.addFilamentsToLine], [Api.createLine], [Api.buildPresets],
 *   [Api.addLocalProfile], [Api.localLibrary], [Api.addLocalEntryForm], [Api.removeLocalEntry].
 * - Hub status & demo: [Api.hub], [Api.leaveDemo].
 *
 * How to add an endpoint:
 * - Add the path segments to [ApiEndpoints], add any DTOs to `SettingsModels.kt` or `CommonModels.kt`, add the
 *   `internal` implementation here, and expose the 1-line delegating method on [Api].
 */
package com.thompsonfabco.spoolwarden.net

import com.thompsonfabco.spoolwarden.alerts.AlertParsing
import com.thompsonfabco.spoolwarden.alerts.AlertsConfig
import com.thompsonfabco.spoolwarden.alerts.LowSpools
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.put

internal suspend fun alertsConfig(api: Api): AlertsConfig = with(api) {
    AlertParsing.alerts(call(request(ApiEndpoints.ALERTS).get()))
}

/** Saves the given keys of `types`, `last_spool_only`, `running_low_g`, `storage_warn_percent`, `storage_bad_percent` and `humidity_high_pct`. */
internal suspend fun patchAlerts(api: Api, changes: JsonObject): AlertsConfig = with(api) {
    AlertParsing.alerts(call(request(ApiEndpoints.ALERTS).patch(changes.toBody())))
}

/** Stores nothing: the Hub gives this phone one test alert in its next events answer, within 60 seconds. */
internal suspend fun sendTestAlert(api: Api) {
    with(api) { call(request(ApiEndpoints.ALERTS_TEST).post(emptyBody())) }
}

internal suspend fun lowSpools(api: Api): LowSpools = with(api) {
    AlertParsing.lowSpools(call(request(ApiEndpoints.SPOOLS_LOW).get()))
}

/** The Weigh Station's voice; a Hub without it answers 404, and `station: false` means no Weigh Station. */
internal suspend fun voice(api: Api): VoiceSettings = with(api) {
    VoiceParsing.settings(call(request(ApiEndpoints.VOICE).get()))
}

/** Saves the given keys of `speech`, `speaker`, `speed` and `volume`; the answer is the values now in force. */
internal suspend fun patchVoice(api: Api, changes: JsonObject): VoiceSettings = with(api) {
    VoiceParsing.settings(call(request(ApiEndpoints.VOICE).patch(changes.toBody())))
}

/** The Weigh Station says its one test sentence; 409 `busy` and `off` and 502 `no_answer` carry the Hub's sentence. */
internal suspend fun testVoice(api: Api, speaker: Int?, speed: Int?, volume: Int?) {
    with(api) {
        val body = buildJsonObject {
            speaker?.let { put("speaker", it) }
            speed?.let { put("speed", it) }
            volume?.let { put("volume", it) }
        }
        call(request(ApiEndpoints.VOICE_TEST).post(body.toBody()))
    }
}

internal suspend fun profileStatus(api: Api): ProfileStatus = with(api) {
    decode(call(request(ApiEndpoints.PROFILES_STATUS).get()))
}

/**
 * Asks the server for a preset build (`POST /api/sync/rebuild`, 202). The server refuses with 409 `other_pc` while
 * another paired PC is the sync PC; the setup page's Build now has no such rule.
 */
internal suspend fun requestBuild(api: Api) {
    with(api) { call(request(ApiEndpoints.SYNC_REBUILD).post(JsonObject(emptyMap()).toBody())) }
}

internal suspend fun profileLines(api: Api): List<ProfileLine> = with(api) {
    call(request(ApiEndpoints.PROFILES_LINES).get()).jsonObject["lines"]?.jsonArray.orEmpty().map { decode(it) }
}

/** Bambu Studio parents for [material]; [ParentList.synced] false before the PC uploaded the system presets. */
internal suspend fun parents(api: Api, material: String): ParentList = with(api) {
    val req = request(ApiEndpoints.PROFILES_PARENTS) { addQueryParameter("material", material) }
    decode(call(req.get()))
}

/** `GET /api/profiles/orca-parents`: the Orca Slicer parents whose name has every word of [material], at most 60. */
internal suspend fun orcaParents(api: Api, material: String): OrcaParentList = with(api) {
    val req = request(ApiEndpoints.PROFILES_ORCA_PARENTS) { addQueryParameter("material", material) }
    decode(call(req.get()))
}

/** `GET /api/profiles/updates`: the presets in the slicers a newer build would change. */
internal suspend fun presetUpdates(api: Api): PresetUpdates = with(api) {
    decode(call(request(ApiEndpoints.PROFILES_UPDATES).get()))
}

/**
 * Accepts exactly [names] from the list of build [stamp] (`POST /api/profiles/updates/accept`); the PC sync writes
 * them at its next run. 409 `updates_changed` when a newer build came after that list: nothing was accepted.
 */
internal suspend fun acceptPresetUpdates(api: Api, stamp: String, names: List<String>): AcceptedUpdates = with(api) {
    val body = buildJsonObject {
        put("stamp", stamp)
        put("names", JsonArray(names.map(::JsonPrimitive)))
    }
    decode(call(request(ApiEndpoints.PROFILES_UPDATES_ACCEPT).post(body.toBody())))
}

/** The next build brings back presets deleted in Bambu Studio, and a build is asked for. */
internal suspend fun restoreDeletedPresets(api: Api) {
    with(api) { call(request(ApiEndpoints.PROFILES_RESTORE_DELETED).post(JsonObject(emptyMap()).toBody())) }
}

/** The line and parent the server would use for these values (nothing is saved). */
internal suspend fun propose(api: Api, vendor: String, line: String, material: String): Proposal = with(api) {
    val body = buildJsonObject {
        put("vendor", vendor)
        put("line", line)
        put("material", material)
    }
    decode(call(request(ApiEndpoints.PROFILES_PROPOSE).post(body.toBody())))
}

/** 400 `unknown_parent` when the PC has synced and Bambu Studio has no such preset; 404 `not_found`. */
internal suspend fun setLineParent(api: Api, lineId: String, parent: String): ProfileLine = with(api) {
    val body = buildJsonObject { put("bambu_parent", parent) }
    val line = call(request(ApiEndpoints.profileLine(lineId)).patch(body.toBody())).jsonObject["line"]
        ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return the line")
    decode(line)
}

/** `GET /api/profiles/uncovered`: the filaments without a preset line. */
internal suspend fun uncoveredFilaments(api: Api): List<UncoveredFilament> = with(api) {
    call(request(ApiEndpoints.PROFILES_UNCOVERED).get()).jsonObject["uncovered_filaments"]?.jsonArray.orEmpty().map { decode(it) }
}

/** `POST /api/profiles/lines/{line}/filaments`: puts [ids] in the line; 400 `bad_request` names the `field` it refused. */
internal suspend fun addFilamentsToLine(api: Api, line: String, ids: List<Int>): ProfileLine = with(api) {
    val body = buildJsonObject { put("ids", JsonArray(ids.map(::JsonPrimitive))) }
    decode(call(request(ApiEndpoints.profileLineFilaments(line)).post(body.toBody())))
}

/** `POST /api/profiles/lines`: makes a line named [name] of [vendor] from [ids], on Bambu Studio parent [bsTemplate]. */
internal suspend fun createLine(
    api: Api,
    name: String,
    vendor: String,
    ids: List<Int>,
    bsTemplate: String,
    orcaParent: String?,
): ProfileLine = with(api) {
    val body = buildJsonObject {
        put("name", name)
        put("vendor", vendor)
        put("ids", JsonArray(ids.map(::JsonPrimitive)))
        put("bs_template", bsTemplate)
        if (!orcaParent.isNullOrBlank()) put("orca_parent", orcaParent)
    }
    decode(call(request(ApiEndpoints.PROFILES_LINES).post(body.toBody())))
}

/** `POST /api/profiles/build`: asks the Hub for a preset build now (no PC sync rule, unlike [requestBuild]). */
internal suspend fun buildPresets(api: Api): BuildRequested = with(api) {
    decode(call(request(ApiEndpoints.PROFILES_BUILD).post(JsonObject(emptyMap()).toBody())))
}

/** Saves one of the owner's own library entries; 400 `invalid_entry` carries `problems` in [ApiError.extra]. */
internal suspend fun addLocalProfile(api: Api, entry: JsonObject): LocalEntryResult = with(api) {
    decode(call(request(ApiEndpoints.LIBRARY_LOCAL).post(entry.toBody())))
}

/** `GET api/hub`; null when the Hub has no such call (an older Hub, 404), so the feature is hidden. */
internal suspend fun hub(api: Api): HubAnswer? = with(api) {
    try {
        KitWire.hub(call(request(ApiEndpoints.HUB).get())).also { it.language?.let { l -> hubLanguage = l } }
    } catch (e: ApiError) {
        if (e.status == 404) null else throw e
    }
}

/** `GET api/datastore-status`: null when the Hub has no such call (an older Hub, 404). */
internal suspend fun datastoreStatus(api: Api): DatastoreStatus? = with(api) {
    val body = try {
        call(request(ApiEndpoints.DATASTORE_STATUS).get())
    } catch (e: ApiError) {
        if (e.status == 404) return null else throw e
    }
    DatastoreWire.status(body) ?: throw ApiError(200, ApiError.BAD_RESPONSE, apiStandIn(200))
}

/** `GET api/security`: the rows of the Hub's security settings; null when the Hub has no such call (an older Hub, 404). */
internal suspend fun hubSecurity(api: Api): List<HubSecurityRow>? = with(api) {
    val body = try {
        call(request(ApiEndpoints.SECURITY).get())
    } catch (e: ApiError) {
        if (e.status == 404) return null else throw e
    }
    SecurityWire.rows(body) ?: throw ApiError(200, ApiError.BAD_RESPONSE, apiStandIn(200))
}

/**
 * `POST api/demo/leave` (any paired phone): leaves the demo and answers whether the Hub is still in it (false).
 * 409 `not_in_demo` when the demo is already off ([ApiError.code]).
 */
internal suspend fun leaveDemo(api: Api): Boolean = with(api) {
    ((call(request(ApiEndpoints.DEMO_LEAVE).post(JsonObject(emptyMap()).toBody())) as? JsonObject)
        ?.get("demo") as? JsonPrimitive)?.booleanOrNull ?: false
}

/** `GET api/library/local`: the owner's own entries; 404 `not_found` from an older Hub. */
internal suspend fun localLibrary(api: Api): LocalLibrary = with(api) {
    KitWire.localLibrary(call(request(ApiEndpoints.LIBRARY_LOCAL).get()))
}

/**
 * `POST api/library/local/form`: the Hub builds the entry from the form's [values] (brand, name, material and the
 * optional ones); the app sends values, never an entry's text. 400 `invalid_entry` carries `problems`
 * ([KitWire.problems]).
 */
internal suspend fun addLocalEntryForm(api: Api, values: JsonObject): LocalEntry = with(api) {
    val entry = call(request(ApiEndpoints.LIBRARY_LOCAL_FORM).post(values.toBody())).jsonObject["entry"]
    KitWire.localEntry(entry ?: JsonNull)
        ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return the entry")
}

/** `DELETE api/library/local/{id}`; 404 `not_found` when the Hub has no such entry. */
internal suspend fun removeLocalEntry(api: Api, id: String) {
    with(api) { call(request(ApiEndpoints.libraryLocal(id)).delete()) }
}
