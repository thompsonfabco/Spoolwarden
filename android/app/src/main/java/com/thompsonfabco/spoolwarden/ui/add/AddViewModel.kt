package com.thompsonfabco.spoolwarden.ui.add

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.drafts.Draft
import com.thompsonfabco.spoolwarden.drafts.DraftStore
import com.thompsonfabco.spoolwarden.imaging.prepareJpeg
import com.thompsonfabco.spoolwarden.net.AddResult
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.FilamentChoice
import com.thompsonfabco.spoolwarden.net.IntakeSave
import com.thompsonfabco.spoolwarden.net.ReadResult
import com.thompsonfabco.spoolwarden.net.VendorChoice
import com.thompsonfabco.spoolwarden.net.apiStandIn
import com.thompsonfabco.spoolwarden.tags.TagEvents
import com.thompsonfabco.spoolwarden.ui.isValidWeight
import com.thompsonfabco.spoolwarden.ui.storage.autoPlacesOf
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.filterNotNull
import kotlinx.coroutines.flow.receiveAsFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.decodeFromJsonElement
import kotlinx.serialization.json.encodeToJsonElement

/**
 * The add-spools flow. A draft (photos + choices + read result + edited items) is created at the first photo, saved
 * after every change and deleted only after a successful real add, so a failure or an app kill loses nothing.
 * Tag taps from [taps] while the flow is open become the new spool's tag. [draftId] reopens a saved draft.
 */
class AddViewModel(
    private val api: IntakeApi,
    private val store: DraftStore,
    taps: Flow<String> = TagEvents.taps,
    draftId: String? = null,
    initialTag: String? = null,
    private val prepare: (ByteArray) -> ByteArray = { prepareJpeg(it) },
    private val io: CoroutineDispatcher = Dispatchers.IO,
    /** Wall clock in ms, for the age of the parent lists. */
    private val clock: () -> Long = System::currentTimeMillis,
    /** Add by hand (no photos, no draft): starts at Review with the filament picker. */
    private val manual: Boolean = false,
    /** Where the flow's work runs; the app's [AddFlows] pass theirs, so a read or an add outlives the screen. */
    private val ownScope: CoroutineScope? = null,
    private val onDraftSaveError: (Exception) -> Unit = { runCatching { android.util.Log.w("AddViewModel", "Failed to save draft: ${it.javaClass.simpleName}") } }, // told when the draft could not be written; logs its kind only
) : ViewModel() {
    private val scope: CoroutineScope get() = ownScope ?: viewModelScope

    private val _state = MutableStateFlow(
        if (manual) AddUiState(stage = Stage.Review, tag = initialTag, manual = true, filamentsLoading = true)
        else AddUiState(tag = initialTag),
    )
    val state: StateFlow<AddUiState> = _state.asStateFlow()

    private val json = Json { ignoreUnknownKeys = true }
    private var draft: Draft? = null
    private var readResult: JsonObject? = null
    private var retryAction: (() -> Unit)? = null
    /** Nothing may change now: a call is running, or an add waits for its answer. */
    private val locked: Boolean get() = _state.value.let { it.stage in BUSY || it.waiting }
    private val saves = MutableStateFlow<Draft?>(null)
    private val photoLock = Mutex()
    private var addJob: Job? = null
    private val _events = Channel<AddEvent>(Channel.BUFFERED)

    /** What the screen answers with a snackbar: a removed photo or spool, each with its "Undo". */
    val events: Flow<AddEvent> = _events.receiveAsFlow()
    private val _readDone = MutableSharedFlow<Unit>(extraBufferCapacity = 4)

    /** A read ended with items: the shell says so (with "Check") when the person is not on the Photos step. */
    val readDone: SharedFlow<Unit> = _readDone
    private val _finished = MutableSharedFlow<Boolean>(extraBufferCapacity = 4)

    /** A real add ended: true when the spools were added, false when it failed. */
    val finished: SharedFlow<Boolean> = _finished
    private var removedPhoto: ByteArray? = null
    private var removedItem: Pair<Int, JsonObject>? = null

    private val lookup = AddLookupCoordinator(
        api = api,
        scope = scope,
        state = _state,
        clock = clock,
        onHubOk = ::hubOk,
        onEditItem = ::editItem,
        onShowError = ::showError,
        onSetRetry = { retryAction = it },
        onReadSuccess = ::onRead,
    )

    init {
        scope.launch(io) {
            saves.filterNotNull().collect { d ->
                try {
                    store.update(d)
                } catch (e: CancellationException) {
                    throw e
                } catch (_: IllegalArgumentException) {
                    // Draft was deleted after a successful add.
                } catch (e: Exception) {
                    onDraftSaveError(e)
                }
            }
        }
        scope.launch { taps.collect { setTag(it) } }
        lookup.loadInitialCatalogs()
        if (draftId != null) {
            store.get(draftId)?.let(::applyDraft)
            if (initialTag != null) save()
        }
        if (manual) lookup.findFilaments("")
    }

    // ---------- manual add: filament picker ----------

    /** The picker's search text; the list follows after a short pause (each word must match). */
    fun setFilamentQuery(q: String) {
        if (q == _state.value.filamentQuery) return
        _state.update { it.copy(filamentQuery = q) }
        lookup.findFilaments(q, FILAMENT_DEBOUNCE_MS)
    }

    fun retryFilaments() = lookup.findFilaments(_state.value.filamentQuery)

    /** Adds a spool of a filament Spoolman already has (same vendor + name: the server reuses that filament). */
    fun pickFilament(f: FilamentChoice) {
        if (locked) return
        addItem(lookup.buildPickedFilamentItem(f))
    }

    /** Adds an empty item for a filament Spoolman does not have yet. */
    fun newFilament() {
        if (locked) return
        addItem(lookup.buildBlankFilamentItem())
    }

    private fun addItem(item: JsonObject) {
        _state.update { s ->
            s.copy(items = s.items + item, generation = s.generation + 1, reveal = s.items.size).invalidated()
        }
        retryAction = null
        save()
    }

    /** A vendor picked from the suggestions; its empty spool weight fills a blank `tare`. */
    fun pickVendor(index: Int, v: VendorChoice) {
        if (locked) return
        lookup.applyVendorPick(index, v)
    }

    // ---------- capture ----------

    fun addPhoto(raw: ByteArray) {
        scope.launch {
            photoLock.withLock {
                if (_state.value.photos.size >= MAX_PHOTOS) {
                    showError(AddError(AddText.plural(R.plurals.field_file_error_photo_limit, MAX_PHOTOS, MAX_PHOTOS)))
                    return@withLock
                }
                try {
                    val existing = draft
                    val (d, photos) = withContext(io) {
                        val jpeg = prepare(raw)
                        val d = existing ?: store.create()
                        store.addPhoto(d.id, jpeg)
                        d to store.get(d.id)?.photos.orEmpty()
                    }
                    if (draft == null) draft = d
                    lookup.forgetFailedRead()
                    _state.update { it.copy(photos = photos, draftId = d.id) }
                    save()
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    showError(AddError(AddText.of(R.string.add_photos_photo_failed), detail = e.message))
                }
            }
        }
    }

    /** Removes a photo; [AddEvent.PhotoRemoved] offers "Undo" ([undoPhoto]) for the latest one. */
    fun removePhoto(index: Int) {
        val file = _state.value.photos.getOrNull(index) ?: return
        scope.launch {
            val photos = photoLock.withLock {
                withContext(io) {
                    removedPhoto = runCatching { file.readBytes() }.getOrNull()
                    file.delete()
                    draft?.let { store.get(it.id)?.photos }.orEmpty()
                }
            }
            lookup.forgetFailedRead()
            _state.update { it.copy(photos = photos) }
            if (removedPhoto != null) _events.trySend(AddEvent.PhotoRemoved)
        }
    }

    /** Puts the photo removed last back (at the end of the strip). */
    fun undoPhoto() {
        val bytes = removedPhoto ?: return
        removedPhoto = null
        scope.launch {
            photoLock.withLock {
                val d = draft ?: return@withLock
                try {
                    val photos = withContext(io) {
                        store.addPhoto(d.id, bytes)
                        store.get(d.id)?.photos.orEmpty()
                    }
                    lookup.forgetFailedRead()
                    _state.update { it.copy(photos = photos) }
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    showError(AddError(AddText.of(R.string.add_photos_photo_failed), detail = e.message))
                }
            }
        }
    }

    fun setHint(text: String) {
        if (text == _state.value.hint) return
        lookup.forgetFailedRead()
        edit { it.copy(hint = text) }
    }

    /** Grams on the scale, spool included; only used for one opened spool. */
    fun setWeight(grams: Double?, invalid: Boolean = false) {
        val g = grams?.takeIf(::isValidWeight)
        edit { it.copy(weight = g, weightInvalid = invalid, sealed = if (g != null) false else it.sealed) }
    }

    fun setSealed(sealed: Boolean) = edit {
        it.copy(sealed = sealed, weight = if (sealed) null else it.weight, weightInvalid = if (sealed) false else it.weightInvalid)
    }

    fun clearTag() = changeTag(null)

    /** A tag tapped while this flow's screen is showing (the screen passes it; see [taps] for tests). */
    fun onTag(uid: String) = setTag(uid)

    /** Taps while a call is running are ignored, so the tag sent is the tag the user saw. */
    private fun setTag(uid: String) {
        if (locked) return
        changeTag(uid)
    }

    /** A different tag changes what Read and Add do: a pending retry and any preview are no longer valid. */
    private fun changeTag(uid: String?) {
        if (uid == _state.value.tag || _state.value.waiting) return
        lookup.forgetFailedRead()
        _state.update { it.copy(tag = uid).invalidated() }
        save()
    }

    fun read() {
        val s = _state.value
        if (s.photos.isEmpty() || s.stage == Stage.Reading) return
        lookup.runRead(::read) { api.read(withContext(io) { s.photos.map { it.readBytes() } }, s.hint, s.tag) }
    }

    /** "Cancel reading": the draft and its photos stay; the answer, if it still comes, is not used. */
    fun cancelRead() = lookup.cancelRead()

    private fun onRead(res: ReadResult) {
        val s = _state.value
        val (items, ours) = applyCaptureChoices(res.items.mapNotNull { it as? JsonObject }, s.weight, s.sealed)
        val notices = listOfNotNull(res.note?.takeIf { it.isNotBlank() }?.let(AddText::hub)) + ours
        readResult = json.encodeToJsonElement(res) as JsonObject
        _state.update {
            it.copy(
                stage = Stage.Review, items = items, questions = res.questions, notices = notices,
                previewLines = emptyList(), error = null, generation = it.generation + 1,
            )
        }
        save()
        lookup.loadParentsForItems()
        _readDone.tryEmit(Unit)
    }

    /** Not in a manual add (it has no photos; the screen offers Cancel instead). */
    fun backToPhotos() = _state.update {
        if (it.manual) it else it.copy(stage = Stage.Capture, previewLines = emptyList(), error = null)
    }

    /** From the photos back to the items already read (no new read). */
    fun showReview() = _state.update { if (it.items.isEmpty() || it.stage != Stage.Capture) it else it.copy(stage = Stage.Review, error = null) }

    // ---------- review ----------

    /** Text fields (vendor, name, material, color_hex, lot, note, ...). A blank optional value becomes null. */
    fun setText(index: Int, key: String, value: String) {
        val v = if (key == AddKeys.COLOR_HEX) value.trim().removePrefix("#").uppercase() else value
        val el: JsonElement = if (v.isBlank() && key !in AddKeys.REQUIRED_TEXT) JsonNull else JsonPrimitive(v)
        editItem(index, key) { JsonObject(it + (key to el)) }
        if (key in AddKeys.LINE_KEYS) lookup.scheduleProposal(index)
    }

    fun setParent(index: Int, value: String) = lookup.setParent(index, value)

    /** Free-text typing of the parent (only while not synced). Not a pick until [commitParent] (blur, Done, Preview). */
    fun typeParent(index: Int, value: String) = lookup.typeParent(index, value)

    /** Ends typing: non-blank text becomes a pick; blank lets the server propose again. */
    fun commitParent(index: Int) = lookup.commitParent(index)

    /** Weights (`net`, `tare`, `gross`); a value that is not finite and above 0 is ignored. */
    fun setNumber(index: Int, key: String, value: Double?) {
        if (value != null && !isValidWeight(value)) return
        editItem(index, key) { JsonObject(it + (key to (value?.let(::number) ?: JsonNull))) }
    }

    /** `gross` only applies to a single spool, so any other count drops it. */
    fun setCount(index: Int, count: Int?) = editItem(index, AddKeys.COUNT) {
        val o = it + (AddKeys.COUNT to (count?.let { c -> JsonPrimitive(c) } ?: JsonNull))
        JsonObject(if (count != 1) o - AddKeys.GROSS else o)
    }

    /** Blank leaves the location to the server's placement rules. */
    fun setLocation(index: Int, location: String) = editItem(index, AddKeys.LOCATION) {
        if (location.isBlank()) JsonObject(it - AddKeys.LOCATION) else JsonObject(it + (AddKeys.LOCATION to JsonPrimitive(location.trim())))
    }

    /** A sealed spool has no gross weight. */
    fun setItemSealed(index: Int, sealed: Boolean) = editItem(index, AddKeys.GROSS) {
        val o = it + (AddKeys.SEALED to JsonPrimitive(sealed))
        JsonObject(if (sealed) o - AddKeys.GROSS else o)
    }

    /** Removes a spool; [AddEvent.SpoolRemoved] offers "Undo" ([undoRemoveItem]) for the latest one. */
    fun removeItem(index: Int) {
        val gone = _state.value.items.getOrNull(index) ?: return
        if (locked) return
        lookup.cancelProposals()
        removedItem = index to gone
        _state.update { s ->
            s.copy(items = s.items.filterIndexed { i, _ -> i != index }, generation = s.generation + 1).invalidated()
        }
        retryAction = null
        save()
        _events.trySend(AddEvent.SpoolRemoved)
    }

    /** Puts the spool removed last back where it was. */
    fun undoRemoveItem() {
        val (index, item) = removedItem ?: return
        removedItem = null
        if (locked) return
        lookup.cancelProposals()
        _state.update { s ->
            val at = index.coerceIn(0, s.items.size)
            s.copy(items = s.items.take(at) + item + s.items.drop(at), generation = s.generation + 1, reveal = at).invalidated()
        }
        retryAction = null
        save()
    }

    private fun editItem(index: Int, touch: String? = null, change: (JsonObject) -> JsonObject) {
        if (index !in _state.value.items.indices || locked) return
        _state.update { s ->
            s.copy(items = s.items.mapIndexed { i, o -> if (i == index) change(o).touched(touch) else o }).invalidated()
        }
        retryAction = null
        save()
    }

    /** "Preview": the Hub's check (`dry_run`) runs on entry to the Preview step. */
    fun preview() {
        val s = _state.value
        val again = s.stage == Stage.Preview && s.previewFailed
        if (s.items.isEmpty() || !s.countsValid || !s.taresValid || (s.stage != Stage.Review && !again)) return
        lookup.commitTypingParents()
        fillDensities()
        if (!_state.value.complete) return
        runAdd(dryRun = true)
    }

    /** "Back to the check": from the Preview step to Check the spools. Not while the Hub is writing. */
    fun backToCheck() {
        if (_state.value.stage !in setOf(Stage.Preview, Stage.Previewing) || _state.value.waiting) return
        addJob?.cancel()
        retryAction = null
        _state.update {
            it.copy(
                stage = Stage.Review, previewLines = emptyList(), previewItems = emptyList(), previewFailed = false,
                problems = emptyList(), error = null,
            )
        }
    }

    /** "Fix" and "Show": the Check step opens the spool and focuses the field ([AddUiState.focus]). */
    fun fixField(index: Int, key: String) {
        backToCheck()
        if (_state.value.stage == Stage.Review) _state.update { it.copy(focus = index to key) }
    }

    /** Which spool panels are open (the screen's choice; kept while the person is on the Preview step). */
    fun setOpenPanels(open: Set<Int>) = _state.update { it.copy(openPanels = open) }

    fun focusDone() = _state.update { it.copy(focus = null) }

    /** Asks the Hub whether Share corrections is on, for the line on the Check step; a Hub without it, or no answer, is "not on". */
    fun loadShare() {
        scope.launch {
            val on = try {
                api.shareCorrections()?.on == true
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                false
            }
            _state.update { it.copy(shareOn = on) }
        }
    }

    fun revealDone() = _state.update { it.copy(reveal = null) }

    private fun fillDensities() {
        val s = _state.value
        val filled = s.items.map { item ->
            val d = item.num(AddKeys.DENSITY)?.takeIf(::isValidWeight)
            val guess = if (d == null) defaultDensity(item.text(AddKeys.MATERIAL)) else null
            if (guess != null) JsonObject(item + (AddKeys.DENSITY to number(guess))) else item
        }
        if (filled == s.items) return
        _state.update { it.copy(items = filled, generation = it.generation + 1) }
        save()
    }

    /** The real add. After an add that may already have written spools, this only opens the "add again?" warning. */
    fun confirm() {
        val s = _state.value
        if (s.stage != Stage.Preview || s.previewFailed) return
        if (s.addedBefore != null && !s.waiting) {
            _state.update { it.copy(askAddAgain = true) }
            return
        }
        runAdd(dryRun = false)
    }

    /** "Add again" in the warning: the real add, once. */
    fun addAgain() {
        val s = _state.value
        if (!s.askAddAgain) return
        _state.update { it.copy(askAddAgain = false) }
        if (s.stage == Stage.Preview) runAdd(dryRun = false)
    }

    fun cancelAddAgain() = _state.update { it.copy(askAddAgain = false) }

    /**
     * "Add again" at an older Hub: the person gives the waiting save up, and the spools go through the check as a new
     * Add, which asks once more because they may be there already.
     */
    fun addAgainOnOlderHub() {
        if (_state.value.error?.olderHub != true) return
        val sent = draft?.pendingSave ?: return
        val id = draft?.id ?: return
        draft = draft?.copy(pendingSave = null)
        val warning = _state.value.addedBefore?.spoolIds.orEmpty()
        _state.update {
            it.copy(stage = Stage.Review, error = null, previewLines = emptyList(), saveReplayV1 = false, addedBefore = AddedBefore(warning))
        }
        scope.launch {
            withContext(io) { runCatching { store.endSave(id, sent.saveId, warning) } }
            _state.update { it.copy(waiting = false) }
            save()
            preview()
        }
    }

    private fun runAdd(dryRun: Boolean) {
        val s = _state.value
        prepareAddState(dryRun)
        addJob = scope.launch {
            try {
                val res = executeAddCall(s, dryRun)
                hubOk()
                handleAddSuccess(res, dryRun)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                val sent = draft?.pendingSave
                if (!dryRun && sent != null) handleSaveFailure(e, s, sent) else handleAddFailure(e, s, dryRun)
            }
        }
    }

    private fun prepareAddState(dryRun: Boolean) {
        _state.update {
            it.copy(
                stage = if (dryRun) Stage.Previewing else Stage.Adding,
                error = null, previewFailed = false, problems = emptyList(),
            )
        }
    }

    private suspend fun executeAddCall(s: AddUiState, dryRun: Boolean): AddResult {
        val readId = if (s.manual) null else (readResult?.get(AddKeys.READ_ID) as? JsonPrimitive)?.contentOrNull
        val items = JsonArray(s.items.map(::forAdd))
        if (dryRun || (draft?.pendingSave == null && !s.saveReplayV1)) return api.add(items, dryRun, s.tag, readId)
        val request = draft?.pendingSave ?: keepSave(IntakeSave.of(items, s.tag, readId, s.saveSender))
        val res = api.save(request)
        if (res.spoolIds.isEmpty()) throw ApiError(200, ApiError.BAD_RESPONSE, apiStandIn(200))
        return res
    }

    /** The save goes to the disk with its draft before it goes to the Hub. */
    private suspend fun keepSave(save: IntakeSave): IntakeSave {
        try {
            draft = withContext(io) { store.startSave(snapshot(draft ?: store.create(manual)), save) }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            onDraftSaveError(e)
            throw SaveNotKept()
        }
        _state.update { it.copy(draftId = draft?.id) }
        return save
    }

    /**
     * A save with an id did not end in spools. Only the Hub ends it: `save_state` "none" (nothing was saved) or "over" (it
     * must not be sent again). Any other answer leaves it as it is for the next try; after an older Hub's (400 or 404
     * with no `save_state`) there is no next try, and the person chooses: discard, or [addAgainOnOlderHub].
     */
    private suspend fun handleSaveFailure(e: Exception, s: AddUiState, sent: IntakeSave) {
        val failure = e as? ApiError
        val said = (failure?.extra?.get("save_state") as? JsonPrimitive)?.contentOrNull
        if (failure == null || (said != "none" && said != "over")) {
            val older = failure != null && said == null && failure.status in OLDER_HUB_STATUS && failure.code != ApiError.BAD_RESPONSE
            val err = describe(e).takeIf { it.pairAgain }
                ?: if (older) AddError(AddText.of(R.string.add_save_older_hub), olderHub = true)
                else AddError(if (said == "open") AddText.hub(failure?.message.orEmpty()) else AddText.of(R.string.add_open_save), canRetry = true)
            _state.update { it.copy(stage = Stage.Preview, previewFailed = false, waiting = true) }
            retryAction = if (err.olderHub) null else ::confirm
            showError(err)
            _finished.tryEmit(false)
            return
        }
        draft = draft?.copy(pendingSave = null)
        draft?.let { d -> withContext(io) { runCatching { store.endSave(d.id, sent.saveId) } } }
        _state.update { it.copy(waiting = false) }
        if (said == "none") {
            handleAddFailure(e, s, dryRun = false, nothingSaved = true)
            return
        }
        _state.update {
            val known = it.addedBefore?.spoolIds.orEmpty() + partialIds(failure)
            it.copy(stage = Stage.Review, previewLines = emptyList(), addedBefore = AddedBefore(known.distinct(), hubMessage = failure.message))
        }
        save()
        retryAction = ::preview
        _finished.tryEmit(false)
    }

    private suspend fun handleAddSuccess(res: AddResult, dryRun: Boolean) {
        if (dryRun) {
            val hubItems = res.items.mapNotNull { it as? JsonObject }
            _state.update {
                it.copy(
                    stage = Stage.Preview, previewLines = res.lines, previewItems = hubItems,
                    saveReplayV1 = res.saveReplayV1, saveSender = res.saveSender,
                    autoPlaces = autoPlacesOf(it.items, hubItems),
                )
            }
            return
        }
        val id = draft?.id
        draft = null
        if (id != null) withContext(io) { store.delete(id) }
        _state.update {
            it.copy(
                stage = Stage.Done, spoolIds = res.spoolIds, resultLines = res.lines + listOfNotNull(res.tagText), draftId = null,
                historyId = res.historyId, doneTag = it.tag.takeIf { res.tagText == null }, addedBefore = null,
                waiting = false, finishing = res.finishing,
            )
        }
        _finished.tryEmit(true)
    }

    private fun handleAddFailure(e: Exception, s: AddUiState, dryRun: Boolean, nothingSaved: Boolean = false) {
        val failure = e as? ApiError
        val code = failure?.code
        var err = describe(e)
        if (e is SaveNotKept) err = AddError(AddText.of(R.string.add_save_not_kept), canRetry = true)
        if (nothingSaved && failure?.status == 409 && s.tag != null) err = err.copy(canDropTag = true)
        val mayHaveWritten = !dryRun && !nothingSaved && (code == AddErrorCodes.SPOOLMAN_ERROR || code == AddErrorCodes.OFFLINE)
        if (!dryRun && code == AddErrorCodes.OFFLINE) err = err.copy(message = AddText.of(R.string.add_preview_reply_lost))
        val badParent = code == AddErrorCodes.UNKNOWN_PARENT
        val stage = if (mayHaveWritten || badParent) Stage.Review else Stage.Preview
        val created = failure?.let(::partialIds).orEmpty()
        val warn = !dryRun && !nothingSaved && (code == AddErrorCodes.OFFLINE || (code == AddErrorCodes.SPOOLMAN_ERROR && created.isNotEmpty()))
        val field = if (code == AddErrorCodes.BAD_REQUEST) fieldError(e.message.orEmpty(), s.items) else null
        val problem = if (dryRun && code == AddErrorCodes.BAD_REQUEST) {
            listOf(PreviewProblem(e.message.orEmpty(), field?.index, field?.key))
        } else emptyList()
        _state.update {
            it.copy(
                stage = stage,
                previewLines = if (stage == Stage.Review) emptyList() else it.previewLines,
                previewFailed = dryRun && stage == Stage.Preview,
                problems = problem,
                parentError = if (badParent) e.message else null,
                fieldErrors = field?.let { f -> mapOf(f.index to mapOf(f.key to f.text)) }.orEmpty(),
                addedBefore = if (warn) {
                    AddedBefore(
                        (it.addedBefore?.spoolIds.orEmpty() + created).distinct(),
                        hubMessage = if (created.isNotEmpty()) failure.message else null,
                    )
                } else it.addedBefore,
            )
        }
        if (warn) save()
        retryAction = if (dryRun || mayHaveWritten) ::preview else ::confirm
        if (problem.isEmpty() && !badParent && !(warn && created.isNotEmpty())) showError(err)
        if (!dryRun) _finished.tryEmit(false)
    }

    // ---------- errors ----------

    fun retry() {
        val action = retryAction ?: return
        if (_state.value.error?.canRetry != true) return
        retryAction = null
        _state.update { it.copy(error = null) }
        action()
    }

    /** After a tag conflict: forget the tag and try again without it (a tag change always needs a new preview). */
    fun dropTagAndRetry() {
        if (_state.value.error?.canDropTag != true) return
        retryAction = null
        _state.update { it.copy(tag = null).invalidated() }
        save()
        if (_state.value.items.isNotEmpty()) preview() else read()
    }

    fun dismissError() {
        retryAction = null
        _state.update { it.copy(error = null) }
    }

    /** A call was answered: a "no longer paired" or "certificate changed" notice from before is no longer true. */
    private fun hubOk() = _state.update { if (it.error?.pairAgain == true) it.copy(error = null) else it }

    /** After Done: start a fresh flow (no draft until the next photo). */
    fun startOver() {
        draft = null
        readResult = null
        retryAction = null
        lookup.reset()
        _state.update {
            if (it.manual) {
                AddUiState(
                    stage = Stage.Review, manual = true, locations = it.locations, storage = it.storage, vendors = it.vendors,
                    filamentQuery = it.filamentQuery, generation = it.generation + 1,
                )
            } else AddUiState(locations = it.locations, storage = it.storage, generation = it.generation + 1)
        }
        if (manual) lookup.findFilaments(_state.value.filamentQuery)
    }

    private fun showError(e: AddError) = _state.update { it.copy(error = e) }

    // ---------- draft ----------

    private fun edit(change: (AddUiState) -> AddUiState) {
        _state.update(change)
        save()
    }

    private fun snapshot(d: Draft): Draft {
        val s = _state.value
        return d.copy(
            hint = s.hint, tag = s.tag, weightGrams = s.weight, sealed = s.sealed, readResult = readResult,
            editedItems = if (s.items.isEmpty() && readResult == null) null else JsonArray(s.items),
            addedBefore = s.addedBefore?.spoolIds,
        )
    }

    private fun save() {
        val next = snapshot(draft ?: return)
        draft = next
        saves.value = next
    }

    /** The saved draft: its photos, choices, read result and edited items come back as they were. */
    private fun applyDraft(d: Draft) {
        draft = d
        readResult = d.readResult
        val res = d.readResult?.let {
            try {
                json.decodeFromJsonElement<ReadResult>(it)
            } catch (_: Exception) {
                null
            }
        }
        val items = (d.editedItems ?: res?.items)?.mapNotNull { it as? JsonObject }
        _state.update {
            it.copy(
                stage = if (d.pendingSave != null) Stage.Preview else if (manual || items != null) Stage.Review else Stage.Capture,
                draftId = d.id, photos = d.photos, hint = d.hint, tag = d.tag ?: it.tag, weight = d.weightGrams,
                sealed = d.sealed, questions = res?.questions.orEmpty(), items = items.orEmpty(),
                addedBefore = d.addedBefore?.let { ids -> AddedBefore(ids) },
                generation = it.generation + 1, waiting = d.pendingSave != null,
            )
        }
        if (d.pendingSave != null) {
            retryAction = ::confirm
            showError(AddError(AddText.of(R.string.add_open_save), canRetry = true))
        }
        lookup.loadParentsForItems()
    }

    /** The phone could not store the save, so it was not sent. */
    private class SaveNotKept : Exception()

    companion object {
        const val MAX_PHOTOS = 8

        /** The most filaments the picker lists (05-android-app 6.4). */
        const val FILAMENTS_SHOWN = 20
        internal const val PROPOSE_DEBOUNCE_MS = 500L
        internal const val PARENTS_MAX_AGE_MS = 5 * 60_000L
        /** App-only item key (kept in the draft, never sent): the user picked this item's Bambu parent. */
        internal const val PICKED = "app_parent_picked"
        /** App-only item keys (never sent): the Spoolman filament a manual pick came from, and its spool count. */
        internal const val FROM_FILAMENT = "app_filament_id"
        internal const val FROM_SPOOLS = "app_filament_spools"
        internal const val FILAMENT_DEBOUNCE_MS = 300L
        private val OLDER_HUB_STATUS = setOf(400, 404) // what a Hub without save ids answers a save with
        private val BUSY = setOf(Stage.Reading, Stage.Previewing, Stage.Adding)
        /** App-only item key (never sent): the fields the person has edited (their confidence mark is gone). */
        internal const val TOUCHED = "app_touched"
    }
}
