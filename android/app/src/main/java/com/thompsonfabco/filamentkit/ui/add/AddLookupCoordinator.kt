package com.thompsonfabco.filamentkit.ui.add

import com.thompsonfabco.filamentkit.R
import com.thompsonfabco.filamentkit.net.ApiError
import com.thompsonfabco.filamentkit.net.FilamentChoice
import com.thompsonfabco.filamentkit.net.FingerprintMismatch
import com.thompsonfabco.filamentkit.net.LOCAL_NETWORK_MESSAGE
import com.thompsonfabco.filamentkit.net.ReadResult
import com.thompsonfabco.filamentkit.net.VendorChoice
import com.thompsonfabco.filamentkit.ui.isValidWeight
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull

/**
 * Coordinates catalog lookups (storage locations, vendors, filaments), Bambu parent preset caching,
 * debounced line/parent proposals, and OCR label read/retry execution for [AddViewModel].
 */
internal class AddLookupCoordinator(
    private val api: IntakeApi,
    private val scope: CoroutineScope,
    private val state: MutableStateFlow<AddUiState>,
    private val clock: () -> Long,
    private val onHubOk: () -> Unit,
    private val onEditItem: (index: Int, touch: String?, change: (JsonObject) -> JsonObject) -> Unit,
    private val onShowError: (AddError) -> Unit,
    private val onSetRetry: ((() -> Unit)?) -> Unit,
    private val onReadSuccess: (ReadResult) -> Unit,
) {
    /** Read id of the last failed read (photos kept on the server for a retry). */
    var failedReadId: String? = null
        private set

    private val proposalJobs = mutableMapOf<Int, Job>()
    private val parentsLoading = mutableSetOf<String>()
    private val parentsLoadedAt = mutableMapOf<String, Long>()
    private val typingParent = mutableSetOf<Int>()
    private var filamentJob: Job? = null
    private var readJob: Job? = null

    fun loadInitialCatalogs() {
        scope.launch {
            try {
                val found = api.storage()
                state.update { it.copy(locations = found.names, storage = found) }
                onHubOk()
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) { // suggestions only; the location field still takes free text
            }
        }
        scope.launch {
            try {
                val list = api.vendors()
                state.update { it.copy(vendors = list) }
                onHubOk()
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) { // suggestions only; the brand field still takes free text
            }
        }
    }

    fun findFilaments(q: String, wait: Long = 0) {
        filamentJob?.cancel()
        filamentJob = scope.launch {
            if (wait > 0) delay(wait)
            state.update { it.copy(filamentsLoading = true, filamentsError = null) }
            try {
                val page = api.filamentPage(q, AddViewModel.FILAMENTS_SHOWN)
                state.update { it.copy(filaments = page.filaments, filamentsTotal = page.total, filamentsLoading = false) }
                onHubOk()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                state.update {
                    it.copy(filamentsLoading = false, filamentsError = describe(e).message, filaments = emptyList())
                }
            }
        }
    }

    fun buildPickedFilamentItem(f: FilamentChoice): JsonObject {
        val item = buildMap<String, JsonElement> {
            put(AddKeys.VENDOR, JsonPrimitive(f.vendor))
            put(AddKeys.NAME, JsonPrimitive(f.name.orEmpty()))
            put(AddKeys.MATERIAL, JsonPrimitive(f.material.orEmpty()))
            f.density?.let { put(AddKeys.DENSITY, number(it)) }
            f.net?.takeIf(::isValidWeight)?.let { put(AddKeys.NET, number(it)) }
            f.tare?.takeIf(::isValidWeight)?.let { put(AddKeys.TARE, number(it)) }
            f.colorHex?.takeIf { it.isNotBlank() }?.let { put(AddKeys.COLOR_HEX, JsonPrimitive(it.uppercase())) }
            f.nozzle?.let { put(AddKeys.NOZZLE, number(it)) }
            f.bed?.let { put(AddKeys.BED, number(it)) }
            put(AddKeys.COUNT, JsonPrimitive(1))
            put(AddKeys.SEALED, JsonPrimitive(true))
            f.id?.let { put(AddViewModel.FROM_FILAMENT, JsonPrimitive(it)) }
            put(AddViewModel.FROM_SPOOLS, JsonPrimitive(f.spools))
        }
        return JsonObject(item)
    }

    fun buildBlankFilamentItem(): JsonObject = JsonObject(
        mapOf(
            AddKeys.VENDOR to JsonPrimitive(""),
            AddKeys.NAME to JsonPrimitive(""),
            AddKeys.MATERIAL to JsonPrimitive(""),
            AddKeys.COUNT to JsonPrimitive(1),
            AddKeys.SEALED to JsonPrimitive(true),
        ),
    )

    fun applyVendorPick(index: Int, v: VendorChoice) {
        val item = state.value.items.getOrNull(index) ?: return
        var next = item + (AddKeys.VENDOR to JsonPrimitive(v.name))
        val tare = v.tare?.takeIf(::isValidWeight)
        if (tare != null && item.num(AddKeys.TARE) == null) next = next + (AddKeys.TARE to number(tare))
        onEditItem(index, AddKeys.VENDOR) { JsonObject(next) }
        state.update { it.copy(generation = it.generation + 1) }
        scheduleProposal(index)
    }

    fun forgetFailedRead() {
        failedReadId = null
        onSetRetry(null)
        state.update { it.copy(error = null) }
    }

    fun runRead(onRetryByPhotos: () -> Unit, call: suspend () -> ReadResult) {
        state.update { it.copy(stage = Stage.Reading, error = null) }
        readJob = scope.launch {
            try {
                val res = call()
                failedReadId = null
                onHubOk()
                onReadSuccess(res)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                failedReadId = (e as? ApiError)?.extra?.get(AddKeys.READ_ID)?.let { (it as? JsonPrimitive)?.contentOrNull }
                    ?: if ((e as? ApiError)?.code == AddErrorCodes.NOT_FOUND) null else failedReadId
                state.update { it.copy(stage = Stage.Capture) }
                onSetRetry {
                    val id = failedReadId
                    if (id != null) runRead(onRetryByPhotos) { api.retry(id) } else onRetryByPhotos()
                }
                val err = describe(e)
                onShowError(
                    if ((e as? ApiError)?.code == AddErrorCodes.OFFLINE) {
                        err.copy(message = AddText.of(R.string.add_read_offline))
                    } else {
                        err
                    },
                )
            }
        }
    }

    fun cancelRead() {
        if (state.value.stage != Stage.Reading) return
        readJob?.cancel()
        readJob = null
        state.update { it.copy(stage = Stage.Capture) }
    }

    fun setParent(index: Int, value: String) {
        typingParent.remove(index)
        if (value.isBlank()) {
            onEditItem(index, AddKeys.BAMBU_PARENT) { JsonObject(it - AddViewModel.PICKED + (AddKeys.BAMBU_PARENT to JsonNull)) }
            scheduleProposal(index)
            return
        }
        val listed = syncedParents(index)
        if (listed != null && value !in listed) return
        onEditItem(index, AddKeys.BAMBU_PARENT) {
            JsonObject(it + (AddKeys.BAMBU_PARENT to JsonPrimitive(value)) + (AddViewModel.PICKED to JsonPrimitive(true)))
        }
    }

    fun typeParent(index: Int, value: String) {
        if (syncedParents(index) != null) return
        typingParent += index
        onEditItem(index, AddKeys.BAMBU_PARENT) {
            JsonObject(it + (AddKeys.BAMBU_PARENT to (if (value.isEmpty()) JsonNull else JsonPrimitive(value))))
        }
    }

    fun commitParent(index: Int) {
        if (!typingParent.remove(index)) return
        val value = state.value.items.getOrNull(index)?.text(AddKeys.BAMBU_PARENT)?.trim().orEmpty()
        if (value.isEmpty()) {
            onEditItem(index, null) { JsonObject(it - AddViewModel.PICKED + (AddKeys.BAMBU_PARENT to JsonNull)) }
            scheduleProposal(index)
        } else {
            onEditItem(index, null) {
                JsonObject(it + (AddKeys.BAMBU_PARENT to JsonPrimitive(value)) + (AddViewModel.PICKED to JsonPrimitive(true)))
            }
        }
    }

    fun commitTypingParents() {
        typingParent.toList().forEach(::commitParent)
    }

    private fun syncedParents(index: Int): List<String>? {
        val material = state.value.items.getOrNull(index)?.text(AddKeys.MATERIAL) ?: return null
        return state.value.parents[material]?.takeIf { it.synced }?.parents
    }

    fun scheduleProposal(index: Int) {
        proposalJobs.remove(index)?.cancel()
        proposalJobs[index] = scope.launch {
            delay(AddViewModel.PROPOSE_DEBOUNCE_MS)
            val asked = state.value.items.getOrNull(index) ?: return@launch
            val material = asked.text(AddKeys.MATERIAL)
            if (!material.isNullOrBlank()) loadParents(material)
            val vendor = asked.text(AddKeys.VENDOR)
            val line = asked.text(AddKeys.LINE)
            if (vendor.isNullOrBlank() || line.isNullOrBlank() || material.isNullOrBlank()) return@launch
            val p = try {
                api.propose(vendor, line, material)
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                return@launch
            }
            val now = state.value.items.getOrNull(index) ?: return@launch
            if (AddKeys.LINE_KEYS.any { now.text(it) != asked.text(it) }) return@launch
            var next = now + (AddKeys.LINE_EXISTS to JsonPrimitive(p.exists))
            if ((now[AddViewModel.PICKED] as? JsonPrimitive)?.booleanOrNull != true && index !in typingParent) {
                next = next + (AddKeys.BAMBU_PARENT to (p.bambuParent?.let(::JsonPrimitive) ?: JsonNull)) +
                    (AddKeys.PARENT_SOURCE to JsonPrimitive(p.parentSource))
            }
            if (JsonObject(next) != now) onEditItem(index, null) { JsonObject(next) }
        }
    }

    fun loadParentsForItems() {
        state.value.items.mapNotNull { it.text(AddKeys.MATERIAL)?.takeIf(String::isNotBlank) }.distinct().forEach { m ->
            scope.launch { loadParents(m) }
        }
    }

    private suspend fun loadParents(material: String) {
        val at = parentsLoadedAt[material]
        val fresh = material in state.value.parents && at != null && clock() - at <= AddViewModel.PARENTS_MAX_AGE_MS
        if (fresh || !parentsLoading.add(material)) return
        try {
            val list = api.parents(material)
            parentsLoadedAt[material] = clock()
            state.update { it.copy(parents = it.parents + (material to list)) }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
        } finally {
            parentsLoading.remove(material)
        }
    }

    fun cancelProposals() {
        proposalJobs.values.forEach { it.cancel() }
        proposalJobs.clear()
        typingParent.clear()
    }

    fun reset() {
        failedReadId = null
        cancelProposals()
        parentsLoadedAt.clear()
    }
}

/** The words for a failure (05-android-app 3.5, 6.2): from the real [ApiError] shapes and the Hub's own message. */
internal fun describe(e: Exception): AddError = when (e) {
    is FingerprintMismatch -> AddError(
        AddText.of(R.string.common_cert_changed_notice),
        pairAgain = true, expectedFingerprint = e.expected, actualFingerprint = e.actual,
    )
    is ApiError -> describeApi(e)
    else -> AddError(AddText.of(R.string.common_hub_answer_unknown))
}

private fun describeApi(e: ApiError): AddError {
    val again = { text: AddText, byHand: Boolean -> AddError(text, canRetry = true, canAddByHand = byHand) }
    val unreadable = AddText.of(R.string.add_read_unreadable)
    if (e.code == AddErrorCodes.LOCAL_BUSY) return again(AddText.of(R.string.add_read_busy), false)
    if (e.code.startsWith(AddErrorCodes.LOCAL_PREFIX)) return again(unreadable, true)
    return when {
        e.code == AddErrorCodes.OFFLINE && e.status == 0 -> again(AddText.of(R.string.common_hub_unreachable), false)
        e.code == AddErrorCodes.LOCAL_NETWORK -> AddError(AddText.hub(LOCAL_NETWORK_MESSAGE), canRetry = true)
        e.code == AddErrorCodes.UNAUTHORIZED -> AddError(AddText.of(R.string.common_not_paired_notice), pairAgain = true)
        e.code == ApiError.BAD_RESPONSE || e.notFromHub -> AddError(AddText.of(R.string.common_hub_answer_unknown), canRetry = true)
        e.code == AddErrorCodes.DAILY_CAP -> AddError(AddText.of(R.string.add_read_limit), canAddByHand = true)
        e.code == AddErrorCodes.BAD_KEY -> again(AddText.of(R.string.add_read_key_refused), false)
        e.code == AddErrorCodes.RATE_LIMITED -> again(AddText.of(R.string.add_read_busy), false)
        e.code == AddErrorCodes.UNREACHABLE -> again(AddText.of(R.string.add_read_cloud), false)
        e.code == AddErrorCodes.REFUSED || e.code == AddErrorCodes.TRUNCATED || e.code == AddErrorCodes.API_ERROR -> again(unreadable, true)
        e.code == AddErrorCodes.NOT_FOUND -> again(AddText.of(R.string.add_read_photos_gone), false)
        e.code == AddErrorCodes.SPOOLMAN_UNREACHABLE -> again(AddText.of(R.string.common_spoolman_unreachable), false)
        e.code == AddErrorCodes.BAD_PHOTO -> AddError(AddText.of(R.string.add_read_photo_unusable))
        e.code == AddErrorCodes.TAG_CONFLICT -> AddError(AddText.of(R.string.add_read_tag_linked), canDropTag = true)
        e.code == AddErrorCodes.MODULE_OFF -> AddError(AddText.of(R.string.home_label_reader_off), canAddByHand = true)
        else -> AddError(AddText.hub(e.message), canRetry = e.code != AddErrorCodes.BAD_REQUEST && e.code != AddErrorCodes.UNKNOWN_PARENT)
    }
}
