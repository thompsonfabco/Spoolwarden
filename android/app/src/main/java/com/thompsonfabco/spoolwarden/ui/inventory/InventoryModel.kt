package com.thompsonfabco.spoolwarden.ui.inventory

import androidx.annotation.StringRes
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ConsoleScreens
import com.thompsonfabco.spoolwarden.net.FieldChange
import com.thompsonfabco.spoolwarden.net.FieldDef
import com.thompsonfabco.spoolwarden.net.FieldEntity
import com.thompsonfabco.spoolwarden.net.FilamentChoice
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import com.thompsonfabco.spoolwarden.net.HubAnswer
import com.thompsonfabco.spoolwarden.net.InventoryResult
import com.thompsonfabco.spoolwarden.net.InventoryState
import com.thompsonfabco.spoolwarden.net.VendorChoice
import com.thompsonfabco.spoolwarden.net.inventoryFilaments
import com.thompsonfabco.spoolwarden.net.inventoryVendors
import com.thompsonfabco.spoolwarden.ui.add.AddErrorCodes
import com.thompsonfabco.spoolwarden.ui.home.printersFailure
import com.thompsonfabco.spoolwarden.ui.search.webLink
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

/** `inventory`: the inventory screen (first run, report, old data, currency, hand-offs), on the stack of the selected tab. */
@Serializable data object InventoryRoute

/** `inventory/fields`: field definitions. */
@Serializable data object InventoryFieldsRoute

/** `inventory/vendors`: vendor edit, delete of an unused vendor or filament. */
@Serializable data object InventoryVendorsRoute

/** What a hand-off cell of plan 5.2 shows. */
sealed interface HandOff {
    /** The Hub console page for this step, opened in the browser: `hub_page` plus the screen's hash. */
    data class Open(val url: String) : HandOff

    /** Off the home network (no `hub_page`): the text `handoff_off_home` with [address]. */
    data class OffHome(val address: String) : HandOff

    /** The Hub names no such console screen (a 0.7.7 Hub): the row is not shown. */
    data object Hidden : HandOff
}

/**
 * The hand-off for the console screen [key]: the Hub's `hub_page` and the hash it names for [key] when it is on the home
 * network; else the off-home text with [lan] (the address this phone paired with) or, with none, the Hub's [hubName].
 * The app never does a root action itself (D17) and never builds a console address of its own.
 */
internal fun handOff(key: String, console: ConsoleScreens, hubPage: String?, lan: String?, hubName: String): HandOff {
    val hash = console.hash(key) ?: return HandOff.Hidden
    val page = webLink(hubPage)
    if (page != null) return HandOff.Open(page.trimEnd('/') + "/" + hash)
    return HandOff.OffHome(lan?.takeIf { it.isNotBlank() } ?: hubName)
}

/** `https://<host the phone paired with>:<port>/setup/`, or null when it has no stored address. */
internal fun lanConsoleAddress(config: ServerConfig?): String? {
    val host = config?.endpoints?.firstOrNull()?.takeIf { it.isNotBlank() } ?: return null
    return "https://${if (':' in host) "[$host]" else host}:${config.port}/setup/"
}

/**
 * The hand-off for a 403 note: the console screen [key] (null: the console's start page, for the sample data) from this
 * Hub's `hub_page` and screen table, [lan] and name as for [handOff]. [HandOff.Hidden] when the Hub names no such screen.
 */
internal fun consoleHandOff(key: String?, hub: HubAnswer?, lan: String?): HandOff {
    val name = hub?.name.orEmpty()
    if (key != null) return handOff(key, hub?.console ?: ConsoleScreens.NONE, hub?.hubPage, lan, name)
    val page = webLink(hub?.hubPage) ?: return if (hub == null) HandOff.Hidden else HandOff.OffHome(lan?.takeIf { it.isNotBlank() } ?: name)
    return HandOff.Open(page)
}

/** The rows of the hand-off panel, in order; two of them open the same import screen. */
internal enum class HandOffRow(val key: String, @StringRes val label: Int) {
    ImportUrl(ConsoleScreens.IMPORT, R.string.inventory_handoff_import_url),
    ImportFile(ConsoleScreens.IMPORT, R.string.inventory_handoff_import_file),
    Restore(ConsoleScreens.RESTORE, R.string.inventory_handoff_restore),
    Klipper(ConsoleScreens.KLIPPER, R.string.inventory_handoff_klipper),
}

/** The first-run card is offered while the Hub has no inventory and is not already in the demo. */
internal fun firstRunShown(state: InventoryState?): Boolean = state != null && state.empty && !state.demo

/** The name of a report's source: its catalogue text, or the Hub's word as given for a kind this app does not know. */
@StringRes
internal fun reportKindText(kind: String): Int? = when (kind) {
    "managed" -> R.string.inventory_kind_managed
    "url" -> R.string.inventory_kind_url
    "file" -> R.string.inventory_kind_file
    "archive" -> R.string.inventory_kind_archive
    else -> null
}

/** What the screens ask of the Hub; one place, so a test can stand in for a 0.8.0 Hub or a 0.7.7 Hub. */
interface InventoryBackend {
    suspend fun hub(): HubAnswer?
    suspend fun state(): InventoryState?
    suspend fun currency(): String?
    suspend fun setCurrency(code: String): InventoryResult
    suspend fun startDemo(): InventoryResult
    suspend fun fields(entity: String): List<FieldDef>?
    suspend fun saveField(entity: String, key: String, change: FieldChange): Pair<InventoryResult, List<FieldDef>>
    suspend fun vendors(): List<VendorChoice>
    suspend fun filaments(): List<FilamentChoice>
    suspend fun renameVendor(id: Int, name: String): InventoryResult
    suspend fun deleteFilament(id: Int): InventoryResult
    suspend fun deleteVendor(id: Int): InventoryResult

    companion object {
        /** The calls of the session's current client, resolved at each call so a re-pair reaches them. */
        fun of(api: () -> Api): InventoryBackend = object : InventoryBackend {
            override suspend fun hub() = api().hub()
            override suspend fun state() = api().inventoryState()
            override suspend fun currency() = api().inventoryCurrency()
            override suspend fun setCurrency(code: String) = api().setInventoryCurrency(code)
            override suspend fun startDemo() = api().startDemo()
            override suspend fun fields(entity: String) = api().inventoryFields(entity)
            override suspend fun saveField(entity: String, key: String, change: FieldChange) =
                api().saveInventoryField(entity, key, change)
            override suspend fun vendors() = api().inventoryVendors()
            override suspend fun filaments() = api().inventoryFilaments()
            override suspend fun renameVendor(id: Int, name: String) = api().editVendor(id, buildJsonObject { put("name", name) })
            override suspend fun deleteFilament(id: Int) = api().deleteFilament(id)
            override suspend fun deleteVendor(id: Int) = api().deleteVendor(id)
        }
    }
}

/** What a button press came to, for the screen to say: a toast for [Said], a notice under the control for the rest. */
sealed interface InventoryNote {
    /** The write went through; [text] is the catalogue text to toast. */
    data class Said(@StringRes val text: Int) : InventoryNote

    /** 403: a device token may not do this. The console does it: [key] is its screen (null: the console's start page). */
    data class Console(val key: String?) : InventoryNote

    /** A catalogue text of the app's own (the Hub gave no words). */
    data class Words(@StringRes val text: Int) : InventoryNote

    /** The Hub's own refusal, as given. */
    data class Hub(val text: String) : InventoryNote

    /** 409 `in_use`: [usedBy] others still use it (null: no count). */
    data class InUse(val usedBy: Int?) : InventoryNote

    /** The Hub has no such route: older than 0.8.0. */
    data object NotOnHub : InventoryNote
    data object SavedRefreshFailed : InventoryNote

    /** No route to the Hub, or an answer not understood. */
    data class Failed(val message: String?) : InventoryNote
}

/** Turns a write's result into the note to show; [done] is the text for success. */
internal fun noteOf(result: InventoryResult, @StringRes done: Int, console: String? = null): InventoryNote = when (result) {
    InventoryResult.AdminOnly -> InventoryNote.Console(console)
    InventoryResult.PermissionDenied -> InventoryNote.Words(R.string.inventory_role_denied)
    InventoryResult.StepUp -> InventoryNote.Words(R.string.ent_auth_step_up_text)
    InventoryResult.StepUpUnavailable -> InventoryNote.Words(R.string.inventory_verification_unavailable)
    InventoryResult.Reauthenticate -> InventoryNote.Words(R.string.ent_auth_step_up_reauth_text)
    InventoryResult.SavedRefreshFailed -> InventoryNote.SavedRefreshFailed
    InventoryResult.Done -> InventoryNote.Said(done)
    InventoryResult.Missing -> InventoryNote.NotOnHub
    is InventoryResult.InUse -> InventoryNote.InUse(result.usedBy)
    InventoryResult.NotStarted -> InventoryNote.Words(R.string.inventory_sample_not_started)
    is InventoryResult.Refused -> InventoryNote.Hub(result.text)
}

/** The inventory screen's data. [hub] and [state] are the last answers, kept while a newer read fails. */
data class InventoryUi(
    val hub: HubAnswer? = null, // the last Hub answer, kept while a newer read fails
    val state: InventoryState? = null, // what the screen draws from
    val currency: String? = null, // the currency code now in force
    val loading: Boolean = false, // a read is on its way
    /** A read has finished (with an answer, a missing route or a failure). */
    val loaded: Boolean = false,
    /** The Hub has no `GET api/inventory/state`: a 0.7.7 Hub; the screens are hidden. */
    val unavailable: Boolean = false,
    val failed: Boolean = false, // the last read failed
    val message: String? = null, // the Hub's own words for the failure
    /** A write is on its way (sample data, currency). */
    val busy: Boolean = false,
    val note: InventoryNote? = null, // what the last button press came to
)

/**
 * Inventory state for the inventory screen and Home's first-run card. [backend] asks the session's current client each
 * time; a failed read keeps what is shown. Every route may be missing (a 0.7.7 Hub): that hides the screens, never fails.
 */
class InventoryViewModel(private val backend: InventoryBackend) : ViewModel() {
    private val _state = MutableStateFlow(InventoryUi()) // the model behind [state]
    val state: StateFlow<InventoryUi> = _state.asStateFlow() // what the screen draws from

    fun refresh() {
        if (_state.value.loading) return
        _state.update { it.copy(loading = true) }
        viewModelScope.launch {
            try {
                val hub = backend.hub()
                val state = backend.state()
                if (state == null) {
                    _state.update { it.copy(hub = hub, state = null, loading = false, loaded = true, unavailable = true, failed = false, message = null) }
                } else {
                    // the currency is optional too: a Hub with the state but not the currency route still shows the rest
                    val currency = try { backend.currency() } catch (e: ApiError) { null }
                    _state.update {
                        it.copy(hub = hub, state = state, currency = currency, loading = false, loaded = true, unavailable = false, failed = false, message = null)
                    }
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                val failure = printersFailure(e)
                _state.update { it.copy(loading = false, loaded = true, failed = true, message = failure.message) }
            }
        }
    }

    /** The "Try with sample data" button: the Hub starts the demo, then the state is read again (the demo notice follows). */
    fun startSample(onStarted: () -> Unit = {}) = write(R.string.inventory_sample_started, null, { backend.startDemo() }) {
        refresh()
        onStarted()
    }

    /** Saves [code] (trimmed, upper case) as the currency; the Hub refuses a code it does not know with its own words. */
    fun saveCurrency(code: String) {
        val wanted = code.trim().uppercase()
        if (wanted.isEmpty()) return
        write(R.string.inventory_currency_saved, ConsoleScreens.CURRENCY, { backend.setCurrency(wanted) }) {
            _state.update { it.copy(currency = wanted) }
        }
    }

    fun noteShown() = _state.update { it.copy(note = null) }

    private fun write(@StringRes done: Int, console: String?, call: suspend () -> InventoryResult, after: () -> Unit) {
        if (_state.value.busy) return
        _state.update { it.copy(busy = true, note = null) }
        viewModelScope.launch {
            try {
                val result = call()
                _state.update { it.copy(busy = false, note = noteOf(result, done, console)) }
                if (result == InventoryResult.Done) after()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update { it.copy(busy = false, note = InventoryNote.Failed(printersFailure(e).message)) }
            }
        }
    }
}

/** The field definitions of one entity: [fields] null until read, [missing] for a Hub without the route. */
data class FieldsUi(
    val fields: Map<String, List<FieldDef>> = emptyMap(), // field definitions by entity
    val loaded: Boolean = false, // a read has finished
    val missing: Boolean = false, // the Hub lacks the route (older than 0.8.0)
    val failed: Boolean = false, // the last read failed
    val message: String? = null, // the Hub's own words for the failure
    @StringRes val readError: Int? = null, // the app's own words for the failure, when the Hub gave none
    val readOnly: Boolean = false, // a denied read locks edits until a complete refresh
    /** The list shown may not be what the Hub holds and could not be read again: edits stay locked until a complete refresh. */
    val needsRead: Boolean = false,
    val added: Map<String, Int> = emptyMap(), // confirmed adds by entity; a higher count empties that Add form
    val busy: Boolean = false, // a write is on its way
    val note: InventoryNote? = null, // what the last button press came to
) {
    /** No field may be written now. */
    val locked: Boolean get() = busy || readOnly || needsRead || note == InventoryNote.SavedRefreshFailed
}

/** Why a write of a field is not known to be stored: its answer was lost, or the Hub itself could not tell. */
private val FIELD_UNCERTAIN = InventoryNote.Words(R.string.inventory_field_uncertain)

/** The key of a new field is taken; nothing was changed. */
private val FIELD_EXISTS = InventoryNote.Words(R.string.inventory_field_exists)

/** The Hub's codes for a write it could not pass on: nothing was stored. */
private val NOT_STORED_CODES = setOf(AddErrorCodes.SPOOLMAN_UNREACHABLE, AddErrorCodes.SPOOLMAN_ERROR, AddErrorCodes.LOCAL_NETWORK)

/** True when [e], the answer to a field write, proves that nothing was stored. Anything else leaves it open. */
private fun notStored(e: Exception): Boolean =
    e is FingerprintMismatch || (e is ApiError && (e.status in 400..499 || e.code in NOT_STORED_CODES))

/** One press of a button on the fields of [entity]: its steps, and what the Hub has said so far. */
private class FieldWrite(private val backend: InventoryBackend, private val entity: String) {
    var list: List<FieldDef>? = null // the newest list the Hub gave, if any
        private set
    var confirmed = 0 // how many steps the Hub confirmed
        private set
    var pending = false // a step was sent and its answer has not come
        private set
    var fresh = false // [list] was read after the last step was sent
        private set

    suspend fun send(key: String, change: FieldChange): InventoryResult {
        fresh = false
        pending = true
        val (result, fields) = backend.saveField(entity, key, change)
        pending = false
        if (result == InventoryResult.Done) {
            confirmed++
            list = fields
        }
        return result
    }

    suspend fun read(): List<FieldDef>? = backend.fields(entity)?.also {
        list = it
        fresh = true
    }
}

/** Field definitions (list, add, rename, reorder) of the three entities. A change of type is the Hub's refusal, never the app's. */
class FieldsViewModel(private val backend: InventoryBackend) : ViewModel() {
    private val _state = MutableStateFlow(FieldsUi()) // the model behind [state]
    val state: StateFlow<FieldsUi> = _state.asStateFlow() // what the screen draws from

    // Only a complete read started after the last edit can reopen the editor.
    private var readVersion = 0L

    fun refresh() {
        if (_state.value.busy) return
        val version = ++readVersion
        viewModelScope.launch {
            try {
                val all = FieldEntity.ALL.associateWith { backend.fields(it) }
                if (version != readVersion) return@launch
                if (all.values.any { it == null }) {
                    if (_state.value.readOnly || _state.value.needsRead) {
                        _state.update { it.copy(failed = true, message = null, readError = R.string.inventory_unavailable) }
                    } else if (_state.value.note != InventoryNote.SavedRefreshFailed) {
                        _state.value = FieldsUi(loaded = true, missing = true)
                    }
                } else {
                    _state.update { FieldsUi(fields = all.mapValues { e -> e.value.orEmpty() }, loaded = true, added = it.added) }
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (version != readVersion) return@launch
                val forbidden = e is ApiError && e.status == 403 && e.code == "forbidden"
                // A message-only 403 also arrives as forbidden. This is display guidance only.
                val role = e is ApiError && e.status == 403 &&
                    (e.code == "insufficient_role" || (forbidden && !e.notFromHub))
                val denied = role || forbidden
                val message = if (denied) null else printersFailure(e).message
                val error = when {
                    role -> R.string.inventory_role_denied
                    message != null -> null
                    e is ApiError && e.status > 0 -> R.string.common_list_load_failed
                    else -> R.string.common_offline_text
                }
                _state.update {
                    it.copy(
                        loaded = true, missing = false, failed = true, message = message, readError = error,
                        readOnly = it.readOnly || denied,
                        note = if (denied && it.note != InventoryNote.SavedRefreshFailed) null else it.note,
                    )
                }
            }
        }
    }

    /**
     * Adds the field [key] with [fieldType] (the Hub needs one for a new key; [choices] for a choice field) or, with no
     * [fieldType], renames the existing one to [name]. A new field goes last. The list is read before an add, because a Hub
     * older than this rule would replace a stored field of the same key.
     */
    fun save(entity: String, key: String, name: String, fieldType: String? = null, choices: List<String> = emptyList()) {
        val k = key.trim()
        val n = name.trim()
        if (k.isEmpty() || n.isEmpty()) return
        write(entity, adds = fieldType != null) {
            if (fieldType == null) return@write fieldNote(send(k, FieldChange(n)))
            val known = read() ?: return@write InventoryNote.NotOnHub
            if (known.any { it.key == k }) return@write FIELD_EXISTS
            val last = known.maxOfOrNull { it.order } ?: 0
            fieldNote(send(k, FieldChange(n, order = last + 1, fieldType = fieldType, choices = choices)))
        }
    }

    /**
     * Moves [key] one place up (-1) or down (+1) in [entity]'s list. The whole list is renumbered 1, 2, 3 ... in its new
     * order, one write per field whose number changes, so the order really changes whatever numbers the Hub held before
     * (every new field starts at the same number). The first write that is not confirmed ends the move.
     */
    fun move(entity: String, key: String, by: Int) {
        val list = _state.value.fields[entity] ?: return
        val i = list.indexOfFirst { it.key == key }
        val j = i + by
        if (i < 0 || j !in list.indices) return
        val moved = list.toMutableList().also { it.add(j, it.removeAt(i)) }
        val steps = moved.mapIndexedNotNull { n, f -> if (f.order != n + 1) f.key to n + 1 else null }
        if (steps.isNotEmpty()) write(entity) { renumber(steps) }
    }

    /**
     * Sends the new numbers of [steps], each alone. A Hub older than this rule refuses a number without a name (400
     * `bad_field`) before anything is stored: it gets the name the list, read again, gives. When the list cannot be read
     * after a step that is not the last, the order the Hub now holds is not known: the move is not "saved".
     */
    private suspend fun FieldWrite.renumber(steps: List<Pair<String, Int>>): InventoryNote {
        var names = false // the Hub wants the name with the number
        for ((step, change) in steps.withIndex()) {
            val (key, order) = change
            var result = send(key, FieldChange(name = if (names) nameOf(key) else null, order = order))
            if (!names && confirmed == 0 && result is InventoryResult.Refused && result.code == "bad_field") {
                read()
                val name = nameOf(key) ?: return fieldNote(result) // the field is gone
                names = true
                result = send(key, FieldChange(name, order))
            }
            if (result == InventoryResult.SavedRefreshFailed && step < steps.lastIndex) return FIELD_UNCERTAIN
            if (result != InventoryResult.Done) return fieldNote(result)
        }
        return fieldNote(InventoryResult.Done)
    }

    private fun FieldWrite.nameOf(key: String): String? = list?.firstOrNull { it.key == key }?.name

    private fun fieldNote(result: InventoryResult): InventoryNote =
        if (result is InventoryResult.Refused && result.code == "field_exists") FIELD_EXISTS
        else noteOf(result, R.string.inventory_field_saved, ConsoleScreens.FIELDS)

    /**
     * Runs [steps] unless edits are locked. Whenever the list on the screen may no longer be what the Hub holds, it is read
     * again at once; nothing is ever sent twice. If that read fails, edits stay locked until [refresh] succeeds.
     */
    private fun write(entity: String, adds: Boolean = false, steps: suspend FieldWrite.() -> InventoryNote) {
        if (_state.value.locked) return
        readVersion++
        _state.update { it.copy(busy = true, note = null) }
        viewModelScope.launch {
            val write = FieldWrite(backend, entity)
            var signedOut = false
            val note = try {
                write.steps()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                signedOut = e is ApiError && e.status == 401
                if (write.pending && !notStored(e)) FIELD_UNCERTAIN else InventoryNote.Failed(printersFailure(e).message)
            }
            val saved = note is InventoryNote.Said || note == InventoryNote.SavedRefreshFailed
            val listOld = note == FIELD_UNCERTAIN || note == FIELD_EXISTS || (!saved && write.confirmed > 0)
            if (!write.fresh && !signedOut && (listOld || note is InventoryNote.Hub)) readAgain(write)
            _state.update {
                it.copy(
                    busy = false, note = note, needsRead = listOld && !write.fresh,
                    fields = write.list?.let { list -> it.fields + (entity to list) } ?: it.fields,
                    added = if (adds && saved) it.added + (entity to (it.added[entity] ?: 0) + 1) else it.added,
                )
            }
        }
    }

    /** Reads the list after a write that did not end well; a failure leaves [FieldWrite.fresh] false. */
    private suspend fun readAgain(write: FieldWrite) {
        try {
            write.read()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            // the caller locks the edits when the list matters
        }
    }
}

/** Vendors and filaments for edit and delete. */
data class VendorsUi(
    val vendors: List<VendorChoice> = emptyList(), // the vendors, as the Hub lists them
    val filaments: List<FilamentChoice> = emptyList(), // the filaments, as the Hub lists them
    val loaded: Boolean = false, // a read has finished
    val failed: Boolean = false, // the last read failed
    val message: String? = null, // the Hub's own words for the failure
    val busy: Boolean = false, // a write is on its way
    val note: InventoryNote? = null, // what the last button press came to
    /** A route the Hub lacks answered 404/405: the edit and delete buttons are hidden. */
    val missing: Boolean = false,
    @StringRes val readError: Int? = null, // the app's own words for the failure, when the Hub gave none
    val readOnly: Boolean = false, // a denied read locks edits until a complete refresh
    // Invalidate open confirmations even if a fast recovery is collected in the same frame.
    val denialVersion: Long = 0,
)

/** Vendor edit and delete of an unused filament or vendor (5.2). A Hub without the routes hides the buttons, never crashes. */
class VendorsViewModel(private val backend: InventoryBackend) : ViewModel() {
    private val _state = MutableStateFlow(VendorsUi()) // the model behind [state]
    val state: StateFlow<VendorsUi> = _state.asStateFlow() // what the screen draws from

    private var readVersion = 0L // counts reads and writes; only the newest read may change the screen

    fun refresh() {
        if (_state.value.busy) return
        val version = ++readVersion
        viewModelScope.launch {
            try {
                val vendors = backend.vendors()
                val filaments = backend.filaments()
                if (version != readVersion) return@launch
                _state.update {
                    it.copy(
                        vendors = vendors, filaments = filaments, loaded = true, failed = false,
                        message = null, readError = null, readOnly = false,
                    )
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (version != readVersion) return@launch
                val forbidden = e is ApiError && e.status == 403 && e.code == "forbidden"
                // A message-only 403 also arrives as forbidden. This is display guidance only.
                val role = e is ApiError && e.status == 403 &&
                    (e.code == "insufficient_role" || (forbidden && !e.notFromHub))
                val denied = role || forbidden
                val message = if (denied) null else printersFailure(e).message
                val error = when {
                    role -> R.string.inventory_role_denied
                    message != null -> null
                    e is ApiError && e.status > 0 -> R.string.common_list_load_failed
                    else -> R.string.common_offline_text
                }
                _state.update {
                    it.copy(
                        loaded = true, failed = true, message = message, readError = error,
                        readOnly = it.readOnly || denied,
                        denialVersion = if (denied) it.denialVersion + 1 else it.denialVersion,
                    )
                }
            }
        }
    }

    fun rename(id: Int, name: String) = run(R.string.inventory_vendor_saved) { backend.renameVendor(id, name.trim()) }

    fun deleteVendor(id: Int) = run(R.string.inventory_deleted) { backend.deleteVendor(id) }

    fun deleteFilament(id: Int) = run(R.string.inventory_deleted) { backend.deleteFilament(id) }

    fun noteShown() = _state.update { it.copy(note = null) }

    private fun run(@StringRes done: Int, call: suspend () -> InventoryResult) {
        if (_state.value.busy || _state.value.readOnly || _state.value.missing) return
        readVersion++
        _state.update { it.copy(busy = true, note = null) }
        viewModelScope.launch {
            try {
                val result = call()
                _state.update { it.copy(busy = false, note = noteOf(result, done, ConsoleScreens.VENDORS), missing = result == InventoryResult.Missing || it.missing) }
                if (result == InventoryResult.Done) refresh()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update { it.copy(busy = false, note = InventoryNote.Failed(printersFailure(e).message)) }
            }
        }
    }
}
