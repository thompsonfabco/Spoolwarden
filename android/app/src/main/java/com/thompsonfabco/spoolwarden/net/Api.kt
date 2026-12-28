/**
 * Core HTTP client, JSON serialization, error handling, and auth headers for the Spoolwarden Hub API.
 *
 * What lives here:
 * - [Api] class holding the pinned [OkHttpClient], dynamic [baseUrl] / [token] providers, shared [json] decoder,
 *   and internal HTTP/stream/error plumbing (`request`, `call`, `execute`, `errorFor`, `offline`, `copyToDisk`,
 *   `decode`, `toBody`, `spool`).
 * - Domain endpoints are exposed on [Api] as 1-line delegating methods backed by `internal` implementations in
 *   `ApiAuth.kt`, `ApiSpools.kt`, `ApiPrinters.kt`, `ApiHistory.kt`, and `ApiSettings.kt`, using paths from
 *   [ApiEndpoints].
 *
 * How to add an endpoint:
 * - Add its path segments to `ApiEndpoints.kt`, add the DTO to the matching `*Models.kt`, add the `internal`
 *   implementation to the matching `Api*.kt` file, and add a 1-line delegating method on [Api].
 */
package com.thompsonfabco.spoolwarden.net

import com.thompsonfabco.spoolwarden.BuildConfig
import com.thompsonfabco.spoolwarden.alerts.AlertsConfig
import com.thompsonfabco.spoolwarden.alerts.EventsAnswer
import com.thompsonfabco.spoolwarden.alerts.EventsQuery
import com.thompsonfabco.spoolwarden.alerts.LowSpools
import com.thompsonfabco.spoolwarden.ui.settings.acceptLanguage
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.decodeFromJsonElement
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.util.Locale
import java.util.concurrent.TimeUnit

/**
 * The Spoolwarden server's JSON API.
 *
 * [client] is ONE pinned client (from [pinnedClient]) built once per paired fingerprint by the caller and reused for
 * every request; never build a client per call. [baseUrl] (e.g. `https://kit.local:8443`) and [token] are read on
 * each call so a re-discovered address or a re-pair takes effect without a new [Api].
 *
 * Failures: [ApiError] for every server error (a 401 is always code `unauthorized`) and `ApiError(0, "offline")` when
 * the server cannot be reached — or `ApiError(0, "local_network")` when it could not be reached because the app lacks
 * the API 37 local network permission ([localNetworkMissing]). A failed write of the downloaded APK is
 * `ApiError(0, "storage")`. A [FingerprintMismatch] propagates unchanged so the UI can ask for a re-pair.
 */
class Api(
    /** Also used directly for the camera streams (Task 16), so they go through the same pinned TLS. */
    internal val client: OkHttpClient,
    private val baseUrl: () -> String,
    internal val token: () -> String?,
    private val localNetworkMissing: () -> Boolean = { LocalNetwork.missing() },
    /** The app's version, sent on every call as `X-Spoolwarden-Client: android/<version>` so the Hub can list it in Devices. */
    private val clientVersion: String = BuildConfig.VERSION_NAME,
    /** The language in use, sent on every call as `Accept-Language` so the texts the Hub writes come in it (05-android-app 12.2). */
    private val language: (() -> String)? = null,
) {
    /** The Hub's own language from its latest `api/info` or `api/hub`: what Automatic falls back to ([acceptLanguage]). */
    @Volatile internal var hubLanguage: String? = null
    @Volatile var enterprise: EnterpriseCapabilities = EnterpriseCapabilities()
        internal set
    @Volatile internal var labelRoutesKnown: Boolean? = null

    @PublishedApi
    internal val json = Json { ignoreUnknownKeys = true }

    /** The Bearer header for requests the app builds itself (camera streams). */
    fun authHeaders(): Map<String, String> = token()?.let { mapOf("Authorization" to "Bearer $it") }.orEmpty()

    // --- auth, info & updates (ApiAuth.kt) ---

    suspend fun info(): ServerInfo = info(this)
    suspend fun enterpriseCapabilities(): EnterpriseCapabilities = enterpriseCapabilities(this)
    suspend fun login(username: String, password: String): AuthSessionResult = login(this, username, password)
    suspend fun exchangePkce(code: String, verifier: String, redirectUri: String? = null): AuthSessionResult =
        exchangePkce(this, code, verifier, redirectUri)
    suspend fun verifyMfa(mfaToken: String, code: String): AuthSessionResult = verifyMfa(this, mfaToken, code)
    suspend fun changePassword(sessionToken: String, current: String, new: String) =
        changePassword(this, sessionToken, current, new)
    suspend fun logout(sessionToken: String) = logout(this, sessionToken)
    suspend fun pair(code: String): String = pair(this, code)
    suspend fun downloadApk(to: File, onProgress: (Long, Long) -> Unit = { _, _ -> }) =
        downloadApk(this, to, onProgress)

    // --- spools, tags, intake & catalog (ApiSpools.kt) ---

    suspend fun read(photos: List<ByteArray>, hint: String, tag: String?): ReadResult = read(this, photos, hint, tag)
    suspend fun retry(readId: String): ReadResult = retry(this, readId)
    suspend fun add(items: JsonArray, dryRun: Boolean, tag: String?, readId: String? = null): AddResult =
        add(this, items, dryRun, tag, readId)
    suspend fun save(request: IntakeSave): AddResult = save(this, request)
    suspend fun tag(uid: String): JsonObject? = tag(this, uid)
    suspend fun link(spoolId: Int, tag: String, force: Boolean, dryRun: Boolean, gross: Double?, location: String?): JsonObject =
        link(this, spoolId, tag, force, dryRun, gross, location)
    suspend fun update(spoolId: Int, gross: Double?, remaining: Double?, location: String?, empty: Boolean, dryRun: Boolean): JsonObject =
        update(this, spoolId, gross, remaining, location, empty, dryRun)
    suspend fun lookupInventoryLabel(ref: String): InventoryLabelSnapshot = lookupInventoryLabel(this, ref)

    suspend fun spoolById(id: Int): JsonObject = spoolById(this, id)
    suspend fun spoolByLabelNumber(id: Int): JsonObject = spoolByLabelNumber(this, id)
    suspend fun search(q: String, sealedOnly: Boolean): List<JsonObject> = search(this, q, sealedOnly)
    suspend fun filaments(q: String): List<FilamentChoice> = filaments(this, q)
    suspend fun filamentPage(q: String, limit: Int): FilamentPage = filamentPage(this, q, limit)
    suspend fun vendors(): List<VendorChoice> = vendors(this)
    suspend fun locations(): List<String> = locations(this)
    suspend fun storage(): StorageAnswer? = storage(this)
    suspend fun locationList(): StorageAnswer = locationList(this)
    suspend fun labelRoutes(): Boolean = labelRoutes(this)
    suspend fun labelSvg(id: Int, size: String): ByteArray = labelSvg(this, id, size)
    suspend fun spools(q: String, filter: String?): SpoolsAnswer = spools(this, q, filter)
    suspend fun returnSpool(spoolId: Int): JsonObject = returnSpool(this, spoolId)
    suspend fun setHome(spoolId: Int, home: String): JsonObject = setHome(this, spoolId, home)

    // --- printers, slots & mapping (ApiPrinters.kt) ---

    suspend fun printers(): List<Printer> = printers(this)
    suspend fun addPrinter(serial: String?, accessCode: String, name: String?, address: String? = null): Printer =
        addPrinter(this, serial, accessCode, name, address)
    suspend fun addKlipperPrinter(host: String, port: Int, name: String?, apiKey: String? = null): Printer =
        addKlipperPrinter(this, host, port, name, apiKey)
    suspend fun testKlipperPrinter(host: String, port: Int, apiKey: String?): Boolean =
        testKlipperPrinter(this, host, port, apiKey)
    suspend fun scanKlipper(subnet: String?): List<KlipperFound> = scanKlipper(this, subnet)
    suspend fun printer(id: String): PrinterDetail = printer(this, id)
    suspend fun editPrinter(id: String, changes: JsonObject): PrinterEditResult = editPrinter(this, id, changes)
    suspend fun removePrinter(id: String) = removePrinter(this, id)
    suspend fun removePrinterNoted(id: String): ListenerNote? = removePrinterNoted(this, id)
    suspend fun command(id: String, action: String): CommandResult = command(this, id, action)
    fun cameraHlsUrl(id: String): String = cameraHlsUrl(this, id)
    fun cameraMjpegUrl(id: String): String = cameraMjpegUrl(this, id)
    suspend fun startMap(id: String): String = startMap(this, id)
    suspend fun mapStatus(id: String): MapStatus = mapStatus(this, id)
    suspend fun printerReport(id: String): PrinterReport = printerReport(this, id)
    suspend fun manualStart(id: String): ManualMapState = manualStart(this, id)
    suspend fun manualState(id: String): ManualMapState = manualState(this, id)
    suspend fun manualConfirm(
        id: String,
        session: String,
        position: String,
        reported: JsonObject,
        nozzle: String?,
        byHand: Boolean,
    ): ManualMapState = manualConfirm(this, id, session, position, reported, nozzle, byHand)
    suspend fun manualSkip(id: String, session: String, position: String): ManualMapState =
        manualSkip(this, id, session, position)
    suspend fun manualStop(id: String, session: String): ManualMapState = manualStop(this, id, session)
    suspend fun manualOffer(id: String, share: Boolean): ManualOfferAnswer = manualOffer(this, id, share)
    suspend fun load(id: String, label: String, spoolId: Int, dryRun: Boolean): LoadResult =
        load(this, id, label, spoolId, dryRun)
    suspend fun autoLoad(printerId: String, spoolId: Int, dryRun: Boolean): AutoLoadResult =
        autoLoad(this, printerId, spoolId, dryRun)
    suspend fun autoChoose(printerId: String, slot: String): LoadResult = autoChoose(this, printerId, slot)
    suspend fun autoCancel(printerId: String): Boolean = autoCancel(this, printerId)
    suspend fun unload(id: String, label: String, dryRun: Boolean): UnloadResult = unload(this, id, label, dryRun)
    suspend fun clearSlot(printerId: String, label: String, dryRun: Boolean): ClearResult =
        clearSlot(this, printerId, label, dryRun)
    suspend fun usage(id: String, days: Int = 7): List<UsageEntry> = usage(this, id, days)
    suspend fun undoUsage(entryId: String): UsageEntry = undoUsage(this, entryId)

    // --- alerts, voice, presets & hub (ApiSettings.kt) ---

    suspend fun alertsConfig(): AlertsConfig = alertsConfig(this)
    suspend fun patchAlerts(changes: JsonObject): AlertsConfig = patchAlerts(this, changes)
    suspend fun sendTestAlert() = sendTestAlert(this)
    suspend fun lowSpools(): LowSpools = lowSpools(this)
    suspend fun voice(): VoiceSettings = voice(this)
    suspend fun hubSecurity(): List<HubSecurityRow>? = hubSecurity(this)
    suspend fun patchVoice(changes: JsonObject): VoiceSettings = patchVoice(this, changes)
    suspend fun testVoice(speaker: Int?, speed: Int?, volume: Int?) = testVoice(this, speaker, speed, volume)
    suspend fun profileStatus(): ProfileStatus = profileStatus(this)
    suspend fun requestBuild() = requestBuild(this)

    // --- built-in inventory (ApiInventory.kt) ---

    suspend fun inventoryState(): InventoryState? = inventoryState(this)
    suspend fun inventoryFields(entity: String): List<FieldDef>? = inventoryFields(this, entity)
    suspend fun saveInventoryField(entity: String, key: String, change: FieldChange): Pair<InventoryResult, List<FieldDef>> =
        saveInventoryField(this, entity, key, change)
    suspend fun inventoryCurrency(): String? = inventoryCurrency(this)
    suspend fun setInventoryCurrency(currency: String): InventoryResult = setInventoryCurrency(this, currency)
    suspend fun editVendor(id: Int, changes: JsonObject): InventoryResult = editVendor(this, id, changes)
    suspend fun deleteFilament(id: Int): InventoryResult = deleteFilament(this, id)
    suspend fun deleteVendor(id: Int): InventoryResult = deleteVendor(this, id)
    suspend fun startDemo(): InventoryResult = startDemo(this)
    suspend fun profileLines(): List<ProfileLine> = profileLines(this)
    suspend fun parents(material: String): ParentList = parents(this, material)
    suspend fun orcaParents(material: String): OrcaParentList = orcaParents(this, material)
    suspend fun presetUpdates(): PresetUpdates = presetUpdates(this)
    suspend fun acceptPresetUpdates(stamp: String, names: List<String>): AcceptedUpdates =
        acceptPresetUpdates(this, stamp, names)
    suspend fun restoreDeletedPresets() = restoreDeletedPresets(this)
    suspend fun propose(vendor: String, line: String, material: String): Proposal = propose(this, vendor, line, material)
    suspend fun setLineParent(lineId: String, parent: String): ProfileLine = setLineParent(this, lineId, parent)
    suspend fun uncoveredFilaments(): List<UncoveredFilament> = uncoveredFilaments(this)
    suspend fun addFilamentsToLine(line: String, ids: List<Int>): ProfileLine = addFilamentsToLine(this, line, ids)
    suspend fun createLine(name: String, vendor: String, ids: List<Int>, bsTemplate: String, orcaParent: String? = null): ProfileLine =
        createLine(this, name, vendor, ids, bsTemplate, orcaParent)
    suspend fun buildPresets(): BuildRequested = buildPresets(this)
    suspend fun addLocalProfile(entry: JsonObject): LocalEntryResult = addLocalProfile(this, entry)
    suspend fun hub(): HubAnswer? = hub(this)
    suspend fun datastoreStatus(): DatastoreStatus? = datastoreStatus(this)
    suspend fun leaveDemo(): Boolean = leaveDemo(this)
    suspend fun localLibrary(): LocalLibrary = localLibrary(this)
    suspend fun addLocalEntryForm(values: JsonObject): LocalEntry = addLocalEntryForm(this, values)
    suspend fun removeLocalEntry(id: String) = removeLocalEntry(this, id)

    // --- history, corrections, events, health & export (ApiHistory.kt) ---

    suspend fun intakeHistory(): IntakeHistory = intakeHistory(this)
    suspend fun intakeRecord(id: String): HistoryRecord = intakeRecord(this, id)
    suspend fun intakePhoto(id: String, n: Int): ByteArray = intakePhoto(this, id, n)
    suspend fun reviseIntake(id: String, note: String, item: Int?): RevisionProposal = reviseIntake(this, id, note, item)
    suspend fun applyProposal(id: String, proposal: String): HistoryRecord = applyProposal(this, id, proposal)
    suspend fun applyValues(id: String, item: Int, values: JsonObject, spoolIds: List<Int>? = null): HistoryRecord =
        applyValues(this, id, item, values, spoolIds)
    suspend fun undoIntake(id: String, revision: Int): HistoryRecord = undoIntake(this, id, revision)
    suspend fun shareCorrections(): ShareState = shareCorrections(this)
    suspend fun corrections(): CorrectionsWaiting = corrections(this)
    suspend fun removeCorrection(id: String) = removeCorrection(this, id)
    suspend fun events(q: EventsQuery): EventsAnswer = events(this, q)
    suspend fun activity(subject: String?, limit: Int): List<ActivityEvent> = activity(this, subject, limit)
    suspend fun undoEvent(id: Long): UndoAnswer = undoEvent(this, id)
    suspend fun health(days: Int): HealthAnswer? = health(this, days)
    suspend fun usageByMonth(id: String): List<UsageMonth>? = usageByMonth(this, id)
    suspend fun exportCsv(set: String, to: File, days: Int? = null, printer: String? = null) =
        exportCsv(this, set, to, days, printer)

    // --- plumbing ---

    internal fun request(
        segments: List<String>,
        auth: Boolean = true,
        query: (HttpUrl.Builder.() -> Unit)? = null,
    ): Request.Builder {
        val url = baseUrl().toHttpUrl().newBuilder().apply {
            segments.forEach { addPathSegment(it) }
            query?.invoke(this)
        }.build()
        val b = Request.Builder().url(url).header(ApiEndpoints.CLIENT_HEADER, "android/$clientVersion")
            .header("Accept-Language", language?.invoke() ?: acceptLanguage(Locale.getDefault().toLanguageTag(), hubLanguage))
        if (auth) token()?.let { b.header("Authorization", "Bearer $it") }
        return b
    }

    internal suspend fun call(req: Request.Builder, timeoutS: Long? = null): JsonElement = withContext(Dispatchers.IO) {
        val request = req.build()
        execute(request, timeoutS).use { resp ->
            val text = try {
                resp.body.string()
            } catch (e: IOException) {
                throw offline("The connection to the Hub was lost: ${e.message}")
            }
            if (!resp.isSuccessful) throw errorFor(resp.code, text, request.header("Authorization"))
            try {
                json.parseToJsonElement(text)
            } catch (_: Exception) {
                throw ApiError(resp.code, ApiError.BAD_RESPONSE, "The Hub sent a reply the app could not read")
            }
        }
    }

    /** Runs the call; connection failures become `offline`, a [FingerprintMismatch] is rethrown as-is. */
    internal fun execute(req: Request, timeoutS: Long?): Response {
        val c = if (timeoutS == null) client else client.newBuilder()
            .readTimeout(timeoutS, TimeUnit.SECONDS)
            .callTimeout(timeoutS, TimeUnit.SECONDS)
            .build()
        try {
            return c.newCall(req).execute()
        } catch (e: FingerprintMismatch) {
            throw e
        } catch (e: IOException) {
            throw offline("Could not reach the Hub: ${e.message ?: e.javaClass.simpleName}")
        }
    }

    /** A connection failure: `local_network` when the permission is missing (that is the real cause), else `offline`. */
    internal fun offline(message: String): ApiError =
        if (localNetworkMissing()) ApiError(0, "local_network", LOCAL_NETWORK_MESSAGE) else ApiError(0, "offline", message)

    /**
     * Network read errors are `offline`; errors writing [part] (disk full, no folder) are `storage`. [check] runs before
     * each chunk and throws when the caller has cancelled, so a cancelled download stops at the next chunk.
     */
    internal fun copyToDisk(src: InputStream, part: File, check: () -> Unit = {}, onWritten: (Long) -> Unit) {
        try {
            part.outputStream().use { out ->
                val buf = ByteArray(64 * 1024)
                var done = 0L
                while (true) {
                    check()
                    val n = try {
                        src.read(buf)
                    } catch (e: IOException) {
                        throw offline("The connection to the Hub was lost: ${e.message}")
                    }
                    if (n < 0) break
                    out.write(buf, 0, n)
                    done += n
                    onWritten(done)
                }
            }
        } catch (e: IOException) {
            throw storageError(e.message ?: e.javaClass.simpleName)
        }
    }

    internal fun storageError(detail: String) =
        ApiError(0, "storage", "The update could not be saved on this phone (is there enough free space?): $detail")

    /** [auth] is the request's Authorization header; a 401 keeps its token in [ApiError.sentToken]. */
    internal fun errorFor(status: Int, text: String, auth: String? = null): ApiError {
        val obj = try {
            json.parseToJsonElement(text) as? JsonObject
        } catch (_: Exception) {
            null
        }
        val rawCode = obj?.get("code")?.jsonPrimitive?.contentOrNull
            ?: obj?.get("error")?.jsonPrimitive?.contentOrNull
        val code = when (status) {
            401 -> if (rawCode == "session_expired") "session_expired" else "unauthorized"
            403 -> rawCode ?: "forbidden"
            else -> rawCode ?: genericCode(status)
        }
        val message = obj?.get("message")?.jsonPrimitive?.contentOrNull ?: apiStandIn(status)
        val extra = JsonObject(obj.orEmpty().filterKeys { it != "error" && it != "message" })
        val sent = if (status == 401) auth?.removePrefix("Bearer ")?.trim()?.ifBlank { null } else null
        return ApiError(status, code, message, extra, sent, noHubMessage = obj?.get("message") == null)
    }

    private fun genericCode(status: Int) = when {
        status == 400 -> "bad_request"
        status == 404 -> "not_found"
        status >= 500 -> "internal"
        else -> "http_$status"
    }

    /** The answer's `spool`, with its phone-shaped `view` and `printer_notified` kept beside it when present. */
    internal fun spool(body: JsonElement): JsonObject {
        val spool = body.jsonObject["spool"]?.jsonObject ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return a spool")
        val extras = buildMap<String, JsonElement> {
            (body.jsonObject["view"] as? JsonObject)?.takeIf { !spool.containsKey("view") }?.let { put("view", it) }
            body.jsonObject["printer_notified"]?.takeIf { !spool.containsKey("printer_notified") }?.let { put("printer_notified", it) }
        }
        return if (extras.isEmpty()) spool else JsonObject(spool + extras)
    }

    internal inline fun <reified T> decode(body: JsonElement): T = json.decodeFromJsonElement(body)

    internal fun JsonObject.toBody(): RequestBody = toString().toRequestBody(ApiEndpoints.JSON)

    internal fun emptyBody(): RequestBody = ByteArray(0).toRequestBody(null)
}
