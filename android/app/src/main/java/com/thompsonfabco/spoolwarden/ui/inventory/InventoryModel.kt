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
import com.thompsonfabco.spoolwarden.net.HubAnswer
import com.thompsonfabco.spoolwarden.net.InventoryResult
import com.thompsonfabco.spoolwarden.net.InventoryState
import com.thompsonfabco.spoolwarden.net.VendorChoice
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
            override suspend fun vendors() = api().vendors()
            override suspend fun filaments() = api().filaments("")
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
    val busy: Boolean = false, // a write is on its way
    val note: InventoryNote? = null, // what the last button press came to
)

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
                    if (_state.value.note != InventoryNote.SavedRefreshFailed) {
                        _state.value = FieldsUi(loaded = true, missing = true)
                    }
                } else {
                    _state.value = FieldsUi(fields = all.mapValues { it.value.orEmpty() }, loaded = true)
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (version != readVersion) return@launch
                _state.update { it.copy(loaded = true, failed = true, message = printersFailure(e).message) }
            }
        }
    }

    /**
     * Adds the field [key] with [fieldType] (the Hub needs one for a new key; [choices] for a choice field) or, with no
     * [fieldType], renames the existing one to [name]. A new field goes last.
     */
    fun save(entity: String, key: String, name: String, fieldType: String? = null, choices: List<String> = emptyList()) {
        val k = key.trim()
        val n = name.trim()
        if (k.isEmpty() || n.isEmpty()) return
        val last = _state.value.fields[entity].orEmpty().maxOfOrNull { it.order } ?: 0
        val change = FieldChange(n, order = if (fieldType != null) last + 1 else null, fieldType = fieldType, choices = choices)
        send(entity, listOf(k to change))
    }

    /**
     * Moves [key] one place up (-1) or down (+1) in [entity]'s list. The whole list is renumbered 1, 2, 3 ... in its new
     * order, one write per field whose number changes, so the order really changes whatever numbers the Hub held before
     * (every new field starts at the same number).
     */
    fun move(entity: String, key: String, by: Int) {
        val list = _state.value.fields[entity] ?: return
        val i = list.indexOfFirst { it.key == key }
        val j = i + by
        if (i < 0 || j !in list.indices) return
        val moved = list.toMutableList().also { it.add(j, it.removeAt(i)) }
        send(entity, moved.mapIndexedNotNull { n, f -> if (f.order != n + 1) f.key to FieldChange(f.name, order = n + 1) else null })
    }

    private fun send(entity: String, steps: List<Pair<String, FieldChange>>) {
        if (steps.isEmpty() || _state.value.busy || _state.value.note == InventoryNote.SavedRefreshFailed) return
        readVersion++
        _state.update { it.copy(busy = true, note = null) }
        viewModelScope.launch {
            try {
                var result: InventoryResult = InventoryResult.Done
                var list: List<FieldDef>? = null
                for ((k, change) in steps) {
                    val (r, l) = backend.saveField(entity, k, change)
                    result = r
                    if (r != InventoryResult.Done) break
                    list = l
                }
                _state.update {
                    it.copy(
                        busy = false, note = noteOf(result, R.string.inventory_field_saved, ConsoleScreens.FIELDS),
                        fields = if (list != null) it.fields + (entity to list) else it.fields,
                    )
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update { it.copy(busy = false, note = InventoryNote.Failed(printersFailure(e).message)) }
            }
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
)

/** Vendor edit and delete of an unused filament or vendor (5.2). A Hub without the routes hides the buttons, never crashes. */
class VendorsViewModel(private val backend: InventoryBackend) : ViewModel() {
    private val _state = MutableStateFlow(VendorsUi()) // the model behind [state]
    val state: StateFlow<VendorsUi> = _state.asStateFlow() // what the screen draws from

    fun refresh() {
        viewModelScope.launch {
            try {
                val vendors = backend.vendors()
                val filaments = backend.filaments()
                _state.update { it.copy(vendors = vendors, filaments = filaments, loaded = true, failed = false, message = null) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update { it.copy(loaded = true, failed = true, message = printersFailure(e).message) }
            }
        }
    }

    fun rename(id: Int, name: String) = run(R.string.inventory_vendor_saved) { backend.renameVendor(id, name.trim()) }

    fun deleteVendor(id: Int) = run(R.string.inventory_deleted) { backend.deleteVendor(id) }

    fun deleteFilament(id: Int) = run(R.string.inventory_deleted) { backend.deleteFilament(id) }

    fun noteShown() = _state.update { it.copy(note = null) }

    private fun run(@StringRes done: Int, call: suspend () -> InventoryResult) {
        if (_state.value.busy) return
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
