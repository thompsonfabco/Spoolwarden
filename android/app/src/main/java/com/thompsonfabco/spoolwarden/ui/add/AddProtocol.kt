package com.thompsonfabco.spoolwarden.ui.add

import com.thompsonfabco.spoolwarden.net.AddResult
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.FilamentChoice
import com.thompsonfabco.spoolwarden.net.FilamentPage
import com.thompsonfabco.spoolwarden.net.IntakeSave
import com.thompsonfabco.spoolwarden.net.ParentList
import com.thompsonfabco.spoolwarden.net.Proposal
import com.thompsonfabco.spoolwarden.net.ReadResult
import com.thompsonfabco.spoolwarden.net.ShareState
import com.thompsonfabco.spoolwarden.net.StorageAnswer
import com.thompsonfabco.spoolwarden.net.VendorChoice
import com.thompsonfabco.spoolwarden.ui.history.shareStateOrNull
import kotlinx.serialization.json.JsonArray

/** Wire keys and density defaults used by the add flow (kept here with the Hub protocol constants). */
internal object AddKeys {
    const val APP_PREFIX = "app_"
    const val VENDOR = "vendor"
    const val NAME = "name"
    const val MATERIAL = "material"
    const val NET = "net"
    const val TARE = "tare"
    const val DENSITY = "density"
    const val COUNT = "count"
    const val GROSS = "gross"
    const val LOCATION = "location"
    const val COLOR_HEX = "color_hex"
    const val LINE = "line"
    const val LINE_EXISTS = "line_exists"
    const val BAMBU_PARENT = "bambu_parent"
    const val PARENT_SOURCE = "parent_source"
    const val NOZZLE = "nozzle"
    const val BED = "bed"
    const val LOT = "lot"
    const val NOTE = "note"
    const val SEALED = "sealed"
    const val ESTIMATES = "estimates"
    const val READ_ID = "read_id"
    const val PARTIAL_SPOOL_IDS = "partial_spool_ids"
    const val MISSING = "missing"

    val LINE_KEYS = listOf(VENDOR, LINE, MATERIAL)
    val REQUIRED_TEXT = setOf(VENDOR, NAME, MATERIAL)
    val FIELD_KEYS = setOf(
        VENDOR, NAME, MATERIAL, NET, TARE, DENSITY, COUNT, GROSS, LOCATION, COLOR_HEX, LINE,
        BAMBU_PARENT, NOZZLE, BED, LOT, NOTE,
    )
    val DEFAULT_DENSITIES = mapOf("PLA" to 1.24, "PETG" to 1.27, "ABS" to 1.04, "ASA" to 1.07, "TPU" to 1.21)
}

/** Hub API error codes handled by the add flow. */
internal object AddErrorCodes {
    const val LOCAL_PREFIX = "local_"
    const val LOCAL_BUSY = "local_busy"
    const val LOCAL_NETWORK = "local_network"
    const val OFFLINE = "offline"
    const val UNAUTHORIZED = "unauthorized"
    const val DAILY_CAP = "daily_cap"
    const val BAD_KEY = "bad_key"
    const val RATE_LIMITED = "rate_limited"
    const val UNREACHABLE = "unreachable"
    const val REFUSED = "refused"
    const val TRUNCATED = "truncated"
    const val API_ERROR = "api_error"
    const val NOT_FOUND = "not_found"
    const val SPOOLMAN_UNREACHABLE = "spoolman_unreachable"
    const val SPOOLMAN_ERROR = "spoolman_error"
    const val BAD_PHOTO = "bad_photo"
    const val TAG_CONFLICT = "tag_conflict"
    const val MODULE_OFF = "module_off"
    const val BAD_REQUEST = "bad_request"
    const val UNKNOWN_PARENT = "unknown_parent"
}

/** The server calls the add flow uses; [of] adapts the real [Api] (tests pass a fake). */
interface IntakeApi {
    suspend fun read(photos: List<ByteArray>, hint: String, tag: String?): ReadResult
    suspend fun retry(readId: String): ReadResult
    /** [readId]: the label read the items came from (the server's intake record keeps its photos); null by hand. */
    suspend fun add(items: JsonArray, dryRun: Boolean, tag: String?, readId: String?): AddResult
    /** A persisted real write. Local intake implementations can handle it through their ordinary add. */
    suspend fun save(request: IntakeSave): AddResult = add(request.items, false, request.tag, request.readId)
    suspend fun locations(): List<String>

    /** The locations with how full each is (`GET api/storage`); the default is the names alone, so older fakes compile. */
    suspend fun storage(): StorageAnswer = StorageAnswer.ofNames(locations())

    /** The line and Bambu parent the server would use; the defaults keep older fakes compiling (no proposal). */
    suspend fun propose(vendor: String, line: String, material: String): Proposal =
        throw ApiError(0, "not_supported", "No proposals")

    suspend fun parents(material: String): ParentList = ParentList()

    /** Filaments for the manual add's picker (`GET /api/filaments`); the defaults keep older fakes compiling. */
    suspend fun filaments(q: String): List<FilamentChoice> = emptyList()

    suspend fun vendors(): List<VendorChoice> = emptyList()

    /** Whether Share corrections is on (05-android-app 10.6); null from a Hub that has none. The default keeps older fakes compiling. */
    suspend fun shareCorrections(): ShareState? = null

    /** The picker's page: [limit] rows and the total (the default asks for them all, older fakes keep compiling). */
    suspend fun filamentPage(q: String, limit: Int): FilamentPage = filaments(q).let { FilamentPage(it, it.size) }

    companion object {
        /** Calls go to whatever [current] returns at that moment, so a new client (trusted certificate, re-pair) is used at once. */
        fun of(current: () -> Api): IntakeApi = object : IntakeApi {
            private fun api() = current()
            override suspend fun read(photos: List<ByteArray>, hint: String, tag: String?) = api().read(photos, hint, tag)
            override suspend fun retry(readId: String) = api().retry(readId)
            override suspend fun add(items: JsonArray, dryRun: Boolean, tag: String?, readId: String?) =
                api().add(items, dryRun, tag, readId)
            override suspend fun save(request: IntakeSave) =
                api().add(request.items, false, request.tag, request.readId, request.wireSaveId)
            override suspend fun locations() = api().locations()
            override suspend fun storage() = api().locationList()
            override suspend fun propose(vendor: String, line: String, material: String) = api().propose(vendor, line, material)
            override suspend fun parents(material: String) = api().parents(material)
            override suspend fun filaments(q: String) = api().filaments(q)
            override suspend fun vendors() = api().vendors()
            override suspend fun filamentPage(q: String, limit: Int) = api().filamentPage(q, limit)
            override suspend fun shareCorrections() = api().shareStateOrNull()
        }

        fun of(api: Api): IntakeApi = object : IntakeApi {
            override suspend fun read(photos: List<ByteArray>, hint: String, tag: String?) = api.read(photos, hint, tag)
            override suspend fun retry(readId: String) = api.retry(readId)
            override suspend fun add(items: JsonArray, dryRun: Boolean, tag: String?, readId: String?) =
                api.add(items, dryRun, tag, readId)
            override suspend fun save(request: IntakeSave) =
                api.add(request.items, false, request.tag, request.readId, request.wireSaveId)
            override suspend fun locations() = api.locations()
            override suspend fun storage() = api.locationList()
            override suspend fun propose(vendor: String, line: String, material: String) = api.propose(vendor, line, material)
            override suspend fun parents(material: String) = api.parents(material)
            override suspend fun filaments(q: String) = api.filaments(q)
            override suspend fun vendors() = api.vendors()
            override suspend fun filamentPage(q: String, limit: Int) = api.filamentPage(q, limit)
            override suspend fun shareCorrections() = api.shareStateOrNull()
        }
    }
}
