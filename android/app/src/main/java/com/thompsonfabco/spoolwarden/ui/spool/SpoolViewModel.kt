package com.thompsonfabco.spoolwarden.ui.spool

import androidx.lifecycle.SavedStateHandle
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.net.ActivityEvent
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.StorageAnswer
import com.thompsonfabco.spoolwarden.ui.history.UndoFlow
import com.thompsonfabco.spoolwarden.ui.history.UndoOffer
import com.thompsonfabco.spoolwarden.ui.history.UndoOutcome
import com.thompsonfabco.spoolwarden.ui.history.undoOfferFor
import com.thompsonfabco.spoolwarden.ui.parseWeight
import com.thompsonfabco.spoolwarden.ui.printers.Say
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive

// The weight sheet and save handler recognize only the Hub's full below-tare sentence.
internal val belowTareMessage = Regex(
    """gross ([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?) g is below the spool tare ([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?) g - check the weight""",
)

/** What the Hub says the spool's remaining weight becomes, from a dry run of the typed weight. */
data class WeightPreview(val becomes: Double?, val now: Double?)

/**
 * The Update weight sheet. [text] is what was typed; [preview] belongs to [previewOf] and is dropped when the
 * text changes. [failedSave] allows a direct retry only for a definite refusal with a valid preview. [leaving] is
 * the "Leave without saving?" question being asked.
 */
data class WeightUi(
    val text: String = "",
    val preview: WeightPreview? = null,
    val previewOf: String? = null,
    val previewing: Boolean = false,
    val saving: Boolean = false,
    val failure: HubFailure? = null,
    val failedSave: Boolean = false,
    val leaving: Boolean = false,
) {
    val grams: Double? get() = parseWeight(text)

    /** Something was typed: leaving asks first. */
    val dirty: Boolean get() = text.isNotBlank()

    /** Typed, but not grams above 0. */
    val invalid: Boolean get() = text.isNotBlank() && grams == null

    /** The weight can be saved: a valid one whose preview is on screen. */
    val canSave: Boolean get() = !saving && grams != null && preview != null && previewOf == text
}

/** The Move sheet: [locations] null while they load; [movingTo] is the row being saved, [lastTry] the one that failed. */
data class MoveUi(
    val locations: List<String>? = null,
    /** The same locations with how full each is; names only from an older Hub. */
    val storage: StorageAnswer? = null,
    val movingTo: String? = null,
    val failure: HubFailure? = null,
    val lastTry: String? = null,
)

/** The Home sheet: the storage locations to choose the spool's home from; [locations] null while they load, [lastTry] the one that failed. */
data class HomeUi(
    val locations: List<String>? = null,
    /** The same locations with how full each is; names only from an older Hub. */
    val storage: StorageAnswer? = null,
    val savingTo: String? = null,
    val failure: HubFailure? = null,
    val lastTry: String? = null,
)

/** The toast of a move, with what Undo moves back to. */
data class MoveToast(val location: String, val previous: String?)

/** What Try again repeats after a failure on the spool screen itself. */
sealed interface Retry {
    data object Refresh : Retry
    data object MarkEmpty : Retry
    data class UndoMove(val to: String) : Retry
}

/**
 * The spool screen. It opens with the summary it was given ([initial]) and, with none (after a restart), asks
 * the Hub for it; after every change it shows the Hub's answer. [openedByTag] is the tag that led here, if one did.
 */
data class SpoolUi(
    val spool: SpoolSummary? = null,
    val openedByTag: String? = null,
    val loading: Boolean = false,
    /** When [spool] was last read from the Hub (epoch millis), for the offline notice. */
    val loadedAt: Long? = null,
    val result: SpoolResult? = null,
    val failure: HubFailure? = null,
    val retry: Retry? = null,
    val weight: WeightUi? = null,
    val move: MoveUi? = null,
    val confirmEmpty: Boolean = false,
    val emptying: Boolean = false,
    val moveToast: MoveToast? = null,
    /** What the last action offers to undo on the Hub; the screen shows its toast and calls [SpoolViewModel.offerShown]. */
    val undoOffer: UndoOffer? = null,
    /** The spool's last events, newest first; empty on an older Hub, which leaves the section out. */
    val activity: List<ActivityEvent> = emptyList(),
    /** The event whose Undo is being asked of the Hub. */
    val undoing: Long? = null,
    /** Checked out: the Home sheet, a Return on its way, and the toast the screen shows once for a finished one. */
    val home: HomeUi? = null,
    val returning: Boolean = false,
    val returnToast: ReturnToast? = null,
) {
    /** A write is in flight: Back, the scrim and Cancel wait for its answer. */
    val writing: Boolean get() = weight?.saving == true || move?.movingTo != null || emptying || returning || home?.savingTo != null
}

class SpoolViewModel(
    private val id: Int,
    private val backend: SpoolBackend,
    initial: SpoolSummary? = null,
    openedByTag: String? = null,
    startResult: SpoolResult? = null,
    private val handle: SavedStateHandle = SavedStateHandle(),
    private val previewPauseMs: Long = PREVIEW_PAUSE_MS,
    private val now: () -> Long = System::currentTimeMillis,
) : ViewModel() {
    // a typed weight and the question about leaving it live in the saved state: they survive the process being stopped
    private val restoredWeight = handle.get<String>(WEIGHT_KEY)?.let { WeightUi(it, leaving = handle.get<Boolean>(LEAVING_KEY) == true) }
    private val _state = MutableStateFlow(
        SpoolUi(
            spool = initial, openedByTag = openedByTag, loading = initial == null, result = startResult,
            loadedAt = initial?.let { now() }, weight = restoredWeight,
        ),
    )
    val state: StateFlow<SpoolUi> = _state.asStateFlow()
    private var previewJob: Job? = null
    private var refreshing: Job? = null
    private var refreshGeneration = 0L // counts screen reads; only the newest one may change the screen
    // Return failures also offer Refresh. Track which operation set the screen retry.
    private var failedScreenRead = false
    private val undoFlow = UndoFlow(backend, now)
    private var offers = 0L
    private var activityJob: Job? = null

    init {
        // a result the screen that was open over this one ended with (a load) is put into this entry's saved state
        viewModelScope.launch {
            handle.getStateFlow<String?>(RESULT_KEY, null).collect { text ->
                val result = text?.let(SpoolResult::decode) ?: return@collect
                handle[RESULT_KEY] = null
                // the Hub's answer to that change is in the cache
                _state.update {
                    it.copy(result = result, spool = SpoolCache.get(id) ?: it.spool, loadedAt = now(), failure = it.failure.afterSuccess())
                }
                // a read from before that change may not answer for it
                if (endOlderRead()) refresh()
                offerUndo(result)
            }
        }
        restoredWeight?.let { if (parseWeight(it.text) != null) startPreview(it.text) }
        if (initial == null) refresh() else loadActivity()
        startResult?.let { offerUndo(it) }
    }

    private fun shown(spool: SpoolSummary) = spool.also(SpoolCache::put)

    /** Asks the Hub for this spool again, by its number (`GET api/spools/{id}`): never another spool. */
    fun refresh() {
        if (refreshing?.isActive == true) return
        val generation = ++refreshGeneration
        _state.update { it.copy(loading = true) }
        refreshing = run(onFailure = { f ->
            if (generation == refreshGeneration) {
                failedScreenRead = true
                _state.update { it.copy(loading = false, failure = f, retry = Retry.Refresh) }
            }
        }) {
            val found = backend.spool(id).toSpoolSummary()
            if (generation != refreshGeneration) return@run
            failedScreenRead = false
            _state.update { s ->
                s.copy(loading = false, spool = shown(found), loadedAt = now(), failure = null, retry = null)
            }
            loadActivity()
        }
    }

    /**
     * A write was confirmed. A screen read still on its way began before it and may carry the old values, so neither its
     * answer nor its failure may reach the screen or the cache. True when there was such a read.
     */
    private fun endOlderRead(): Boolean {
        if (refreshing?.isActive != true) return false
        refreshGeneration++
        refreshing?.cancel()
        _state.update { it.copy(loading = false) }
        return true
    }

    /**
     * A write was confirmed: the Hub's answer is newer than a screen read that failed before, so that error and its Try
     * again go. An error of another action stays.
     */
    private fun dropReadError() {
        if (!failedScreenRead) return
        failedScreenRead = false
        _state.update { it.copy(failure = null, retry = null) }
    }

    /** Try again: repeats what failed. */
    fun retry() {
        when (val r = _state.value.retry) {
            Retry.Refresh, null -> refresh()
            Retry.MarkEmpty -> confirmEmpty()
            is Retry.UndoMove -> undoMove(r.to)
        }
    }

    // --- Update weight ---

    fun openWeight() {
        if (_state.value.weight?.saving == true) return
        previewJob?.cancel()
        handle.remove<Boolean>(LEAVING_KEY)
        handle.remove<Boolean>(READ_WEIGHT_KEY)
        handle[WEIGHT_KEY] = ""
        _state.update { it.copy(weight = WeightUi()) }
    }

    /** Typing again drops the preview; 400 ms after a valid weight the Hub is asked what it would become. */
    fun setWeight(text: String) {
        val w = _state.value.weight ?: return
        if (w.saving) return
        previewJob?.cancel()
        handle[WEIGHT_KEY] = text
        _state.update {
            it.copy(weight = w.copy(text = text, preview = null, previewOf = null, previewing = false, failure = null, failedSave = false))
        }
        if (parseWeight(text) != null) startPreview(text)
    }

    // A restored draft may read this spool while the initial screen request is still pending.
    // Only a successful read supersedes that request. A later explicit refresh keeps its turn.
    private fun acceptWeightRead(read: SpoolSummary, generation: Long) {
        check(generation == refreshGeneration)
        refreshGeneration++
        refreshing?.cancel()
        val needsActivity = _state.value.spool == null
        val obsolete = failedScreenRead
        failedScreenRead = false
        _state.update { s ->
            s.copy(
                spool = shown(read), loadedAt = now(), loading = false,
                failure = if (obsolete) null else s.failure,
                retry = if (obsolete) null else s.retry,
            )
        }
        if (needsActivity) loadActivity()
    }

    private fun startPreview(text: String) {
        val grams = parseWeight(text) ?: return
        _state.update { it.copy(weight = it.weight?.copy(previewing = true)) }
        previewJob = viewModelScope.launch {
            delay(previewPauseMs)
            try {
                // A lost reply may hide a committed change. Keep reading first across corrections
                // and failed attempts until both the current weight and the proposal are known.
                val readBack = handle.get<Boolean>(READ_WEIGHT_KEY) == true
                if (readBack) {
                    val generation = refreshGeneration
                    val read = backend.spool(id).toSpoolSummary()
                    ensureActive()
                    // the Hub may not know this spool's weight; the preview then says so
                    check(read.id == id && read.remaining?.isFinite() != false)
                    acceptWeightRead(read, generation)
                }
                val updated = backend.update(id, grams, null, empty = false, dryRun = true).toSpoolSummary()
                ensureActive()
                if (readBack) {
                    check(updated.id == id && updated.remaining?.isFinite() == true)
                    handle.remove<Boolean>(READ_WEIGHT_KEY)
                }
                _state.update { s ->
                    // A cancelled request can still return after the same weight is typed again.
                    ensureActive()
                    s.copy(
                        weight = s.weight?.takeIf { it.text == text }?.copy(
                            previewing = false, preview = WeightPreview(updated.remaining, s.spool?.remaining),
                            previewOf = text,
                        ) ?: s.weight,
                        failure = if (readBack) s.failure else s.failure.afterSuccess(),
                    )
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update { s ->
                    ensureActive()
                    s.copy(weight = s.weight?.takeIf { it.text == text }?.copy(previewing = false, failure = hubFailure(e)) ?: s.weight)
                }
            }
        }
    }

    fun saveWeight() {
        val w = _state.value.weight?.takeIf { it.canSave } ?: return
        val grams = w.grams ?: return
        previewJob?.cancel()
        _state.update { it.copy(weight = w.copy(saving = true, failure = null, failedSave = false)) }
        // Persist the uncertainty with the draft if the process stops during the write.
        handle[READ_WEIGHT_KEY] = true
        run(onFailure = { failure ->
            val uncertain = handle.get<Boolean>(READ_WEIGHT_KEY) == true
            _state.update {
                val failed = w.copy(saving = false, failure = failure, failedSave = !uncertain)
                it.copy(weight = if (uncertain) failed.copy(preview = null, previewOf = null) else failed)
            }
        }) {
            val updated = try {
                backend.update(id, grams, null, empty = false, dryRun = false).toSpoolSummary()
            } catch (e: ApiError) {
                if (e.status !in 400..499 || e.notFromHub) throw e
                handle.remove<Boolean>(READ_WEIGHT_KEY)
                if (e.status != 400 || e.code != "bad_request" || e.extra["field"] != JsonPrimitive("gross") ||
                    !belowTareMessage.matches(e.message)
                ) throw e
                // The tare invalidated this preview. Try again must preview the same input before another save.
                _state.update {
                    it.copy(weight = it.weight?.copy(
                        saving = false, preview = null, previewOf = null, failure = hubFailure(e), failedSave = false,
                    ))
                }
                return@run
            }
            clearWeightKeys()
            endOlderRead()
            dropReadError()
            _state.update {
                it.copy(
                    spool = shown(updated), weight = null, loadedAt = now(), result = SpoolResult.WeightUpdated(updated.remaining),
                    failure = it.failure.afterSuccess(),
                )
            }
            offerUndo(SpoolResult.WeightUpdated(updated.remaining))
        }
    }

    /** Only a definite refusal can retry the write. An uncertain outcome needs a new comparison and explicit Save. */
    fun retryWeight() {
        val w = _state.value.weight ?: return
        if (w.failure == null || w.previewing || w.saving) return
        if (w.failedSave) saveWeight() else setWeight(w.text)
    }

    /** Back, the scrim or Cancel on the sheet: typed text asks first; a save in flight is waited for. */
    fun askLeaveWeight() {
        val w = _state.value.weight ?: return
        if (w.saving) return
        if (w.dirty) {
            handle[LEAVING_KEY] = true
            _state.update { it.copy(weight = w.copy(leaving = true)) }
        } else {
            closeWeight()
        }
    }

    /** "Stay": the question goes, the text stays. */
    fun stayWeight() {
        handle[LEAVING_KEY] = false
        _state.update { it.copy(weight = it.weight?.copy(leaving = false)) }
    }

    /** Closes the sheet and drops what was typed; not while the weight is being saved. */
    fun closeWeight() {
        if (_state.value.weight?.saving == true) return
        previewJob?.cancel()
        clearWeightKeys()
        _state.update { it.copy(weight = null) }
    }

    private fun clearWeightKeys() {
        handle.remove<Boolean>(READ_WEIGHT_KEY)
        handle.remove<String>(WEIGHT_KEY)
        handle.remove<Boolean>(LEAVING_KEY)
    }

    // --- Move ---

    fun openMove() {
        _state.update { it.copy(move = MoveUi()) }
        loadLocations()
    }

    private fun loadLocations() {
        run(onFailure = { f -> _state.update { it.copy(move = it.move?.copy(failure = f)) } }) {
            val found = backend.storage()
            val all = found.names
            _state.update { it.copy(move = it.move?.copy(locations = all, storage = found, failure = null), failure = it.failure.afterSuccess()) }
        }
    }

    /** Try again in the sheet: the list, else the move that failed. */
    fun retryMove() {
        val m = _state.value.move ?: return
        val target = m.lastTry
        if (m.locations == null || target == null) {
            _state.update { it.copy(move = it.move?.copy(failure = null)) }
            loadLocations()
        } else {
            move(target)
        }
    }

    /** Saves a move at once; the current location only closes the sheet. */
    fun move(location: String) {
        val s = _state.value
        val m = s.move ?: return
        if (m.movingTo != null) return
        if (location == s.spool?.location) {
            _state.update { it.copy(move = null) }
            return
        }
        _state.update { it.copy(move = m.copy(movingTo = location, failure = null)) }
        moveTo(location, previous = s.spool?.location, fromSheet = true)
    }

    /** The toast's Undo: the same request back to where it was. */
    fun undoMove(previous: String) {
        moveTo(previous, previous = null, fromSheet = false)
    }

    private fun moveTo(location: String, previous: String?, fromSheet: Boolean) {
        run(
            onFailure = { f ->
                if (!fromSheet) failedScreenRead = false
                _state.update {
                    it.copy(
                        move = it.move?.copy(movingTo = null, failure = f, lastTry = location),
                        failure = if (fromSheet) it.failure else f,
                        retry = if (fromSheet) it.retry else Retry.UndoMove(location),
                    )
                }
            },
        ) {
            val updated = backend.update(id, null, location, empty = false, dryRun = false).toSpoolSummary()
            val ended = endOlderRead()
            dropReadError()
            _state.update {
                it.copy(
                    spool = shown(updated), move = null, loadedAt = now(), result = SpoolResult.Moved(location),
                    moveToast = if (fromSheet) MoveToast(location, previous) else null, failure = it.failure.afterSuccess(),
                )
            }
            // the read that was ended would have loaded the activity
            if (fromSheet) offerUndo(SpoolResult.Moved(location)) else if (ended) loadActivity()
        }
    }

    /** The toast was shown (or replaced); it is not shown again. */
    fun toastShown() {
        _state.update { it.copy(moveToast = null) }
    }

    /** Closes the sheet; not while a move is being saved. */
    fun closeMove() {
        if (_state.value.move?.movingTo != null) return
        _state.update { it.copy(move = null) }
    }

    // --- Checked out: Return and Home ---

    /** "Return to <home>": asks nothing; the toast offers Undo through the activity. A refusal says the Hub's own words. */
    fun returnToHome() {
        val s = _state.value
        val spool = s.spool?.takeIf { CheckedOutRules.canReturn(it) } ?: return
        if (s.writing) return
        _state.update { it.copy(returning = true, failure = null) }
        run(onFailure = { f ->
            failedScreenRead = false
            _state.update { it.copy(returning = false, failure = f, retry = Retry.Refresh) }
        }) {
            val raw = backend.returnSpool(id)
            val updated = raw.toSpoolSummary()
            endOlderRead()
            dropReadError()
            val event = undoFlow.find(UndoOffer(listOf("spool:$id"), setOf(CheckedOutRules.RETURNED_KIND)))
            _state.update {
                it.copy(
                    spool = shown(updated), returning = false, loadedAt = now(), result = null, failure = it.failure.afterSuccess(),
                    returnToast = ReturnToast(CheckedOutSay.returned(updated.location, raw.printerNotifiedFalse()), event),
                )
            }
            loadActivity()
        }
    }

    /** The screen took the toast. */
    fun returnToastShown() {
        _state.update { it.copy(returnToast = null) }
    }

    fun openHome() {
        _state.update { it.copy(home = HomeUi()) }
        loadHomeLocations()
    }

    private fun loadHomeLocations() {
        run(onFailure = { f -> _state.update { it.copy(home = it.home?.copy(failure = f)) } }) {
            val found = backend.storage()
            _state.update { it.copy(home = it.home?.copy(locations = found.names, storage = found, failure = null)) }
        }
    }

    fun retryHome() {
        val h = _state.value.home ?: return
        val target = h.lastTry
        if (h.locations == null || target == null) {
            _state.update { it.copy(home = it.home?.copy(failure = null)) }
            loadHomeLocations()
        } else {
            setHome(target)
        }
    }

    /** Saves the chosen home at once; the current home only closes the sheet. A refusal (409, 400) shows in the sheet. */
    fun setHome(location: String) {
        val s = _state.value
        val h = s.home ?: return
        if (h.savingTo != null) return
        if (location == s.spool?.home) {
            _state.update { it.copy(home = null) }
            return
        }
        _state.update { it.copy(home = h.copy(savingTo = location, failure = null)) }
        run(onFailure = { f -> _state.update { it.copy(home = it.home?.copy(savingTo = null, failure = f, lastTry = location)) } }) {
            val updated = backend.setHome(id, location).toSpoolSummary()
            endOlderRead()
            dropReadError()
            _state.update {
                it.copy(
                    spool = shown(updated), home = null, loadedAt = now(), failure = it.failure.afterSuccess(),
                    returnToast = ReturnToast(CheckedOutSay.homeNow(location), null),
                )
            }
            loadActivity()
        }
    }

    fun closeHome() {
        if (_state.value.home?.savingTo != null) return
        _state.update { it.copy(home = null) }
    }

    // --- Mark empty ---

    fun askMarkEmpty() {
        _state.update { it.copy(confirmEmpty = true) }
    }

    fun cancelEmpty() {
        if (_state.value.emptying) return
        _state.update { it.copy(confirmEmpty = false) }
    }

    fun confirmEmpty() {
        if (_state.value.emptying) return
        _state.update { it.copy(emptying = true, failure = null) }
        run(onFailure = { f ->
            failedScreenRead = false
            _state.update { it.copy(emptying = false, confirmEmpty = false, failure = f, retry = Retry.MarkEmpty) }
        }) {
            val updated = backend.update(id, null, null, empty = true, dryRun = false).toSpoolSummary()
            endOlderRead()
            dropReadError()
            _state.update {
                it.copy(
                    spool = shown(updated), emptying = false, confirmEmpty = false, loadedAt = now(),
                    result = SpoolResult.MarkedEmpty, failure = it.failure.afterSuccess(),
                )
            }
            offerUndo(SpoolResult.MarkedEmpty)
        }
    }

    // --- Undo on the Hub ---

    /** An action that the Hub can undo was written: the screen shows its toast. */
    private fun offerUndo(result: SpoolResult) {
        val offer = undoOfferFor(id, result, ++offers) ?: return
        _state.update { it.copy(undoOffer = offer) }
        loadActivity()
    }

    /** The spool's last ten events; a failed read keeps the list that was shown. */
    private fun loadActivity() {
        activityJob?.cancel()
        activityJob = viewModelScope.launch {
            try {
                val rows = backend.activity("spool:$id", ACTIVITY_LIMIT).take(ACTIVITY_LIMIT)
                _state.update { it.copy(activity = rows) }
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
            }
        }
    }

    /** Undo on a row of the activity list: one at a time; the answer's words are for a toast. */
    suspend fun undoRow(event: ActivityEvent): UndoOutcome {
        if (_state.value.undoing != null) return UndoOutcome.Refused(Say.FromHub(""))
        _state.update { it.copy(undoing = event.id) }
        try {
            return undoOnHub(event)
        } finally {
            _state.update { it.copy(undoing = null) }
        }
    }

    /** The screen took the offer (it shows the toast or has nothing to show). */
    fun offerShown() {
        _state.update { it.copy(undoOffer = null) }
    }

    /** The event the offer's action wrote and the Hub lets be undone; null on an older Hub or when there is none. */
    suspend fun findUndo(offer: UndoOffer): ActivityEvent? = undoFlow.find(offer)

    /** Undo on the Hub; when it is done the spool is read again and the result line, which is no longer true, goes. */
    suspend fun undoOnHub(event: ActivityEvent): UndoOutcome {
        val outcome = undoFlow.undo(event)
        if (outcome is UndoOutcome.Done) {
            _state.update { it.copy(result = null) }
            endOlderRead()
            refresh()
        }
        return outcome
    }

    // --- plumbing ---

    private fun run(onFailure: (HubFailure) -> Unit, block: suspend () -> Unit): Job =
        viewModelScope.launch {
            try {
                block()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                onFailure(hubFailure(e))
            }
        }

    companion object {
        const val PREVIEW_PAUSE_MS = 400L

        /** How many events the spool screen shows. */
        const val ACTIVITY_LIMIT = 10

        /** The saved-state key a finished load puts its [SpoolResult.encode]d result under. */
        const val RESULT_KEY = "result"
        private const val READ_WEIGHT_KEY = "readWeightBeforePreview" // saved state: the draft needs a fresh read first
        private const val WEIGHT_KEY = "weight"
        private const val LEAVING_KEY = "leaving"
    }
}

/** The spool summary a result carries: the spool JSON of a link or a load, when the Hub sent it. */
internal fun JsonObject?.asSummary(): SpoolSummary? = this?.toSpoolSummary()?.takeIf { it.id != 0 }
