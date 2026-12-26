package com.thompsonfabco.spoolwarden.ui.presets

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.BuildRequested
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import com.thompsonfabco.spoolwarden.net.LOCAL_NETWORK_MESSAGE
import com.thompsonfabco.spoolwarden.net.OrcaParentList
import com.thompsonfabco.spoolwarden.net.ParentList
import com.thompsonfabco.spoolwarden.net.ProfileLine
import com.thompsonfabco.spoolwarden.net.ProfileStatus
import com.thompsonfabco.spoolwarden.net.UncoveredFilament
import com.thompsonfabco.spoolwarden.ui.profile.SaveFailure
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull

/** The calls the Slicer presets screen makes; [of] adapts the real [Api] (tests pass a fake). */
interface PresetsBackend {
    suspend fun status(): ProfileStatus
    suspend fun lines(): List<ProfileLine>
    suspend fun uncovered(): List<UncoveredFilament>
    suspend fun parents(material: String): ParentList
    suspend fun orcaParents(material: String): OrcaParentList
    suspend fun setLineParent(lineId: String, parent: String): ProfileLine
    suspend fun addToLine(lineId: String, id: Int): ProfileLine
    suspend fun newLine(name: String, vendor: String, id: Int, template: String, orcaParent: String?): ProfileLine
    suspend fun build(): BuildRequested

    companion object {
        /** Calls go to whatever [current] returns at that moment (see `IntakeApi.of`). */
        fun of(current: () -> Api): PresetsBackend = object : PresetsBackend {
            override suspend fun status() = current().profileStatus()
            override suspend fun lines() = current().profileLines()
            override suspend fun uncovered() = current().uncoveredFilaments()
            override suspend fun parents(material: String) = current().parents(material)
            override suspend fun orcaParents(material: String) = current().orcaParents(material)
            override suspend fun setLineParent(lineId: String, parent: String) = current().setLineParent(lineId, parent)
            override suspend fun addToLine(lineId: String, id: Int) = current().addFilamentsToLine(lineId, listOf(id))
            override suspend fun newLine(name: String, vendor: String, id: Int, template: String, orcaParent: String?) =
                current().createLine(name, vendor, listOf(id), template, orcaParent)
            override suspend fun build() = current().buildPresets()
        }
    }
}

/** A failed Hub call: [kind] says how the screen words it; [message] is the Hub's own (kind Message); [field] the field a 400 names. */
data class Fail(val kind: SaveFailure, val message: String? = null, val field: String? = null)

internal fun failOf(e: Exception): Fail = when {
    e is FingerprintMismatch -> Fail(SaveFailure.CertificateChanged)
    e !is ApiError -> Fail(SaveFailure.Unknown)
    e.code == "offline" -> Fail(SaveFailure.Unreachable)
    e.code == "local_network" -> Fail(SaveFailure.Message, LOCAL_NETWORK_MESSAGE)
    e.code == "unauthorized" -> Fail(SaveFailure.NotPaired)
    else -> Fail(SaveFailure.Message, e.message, (e.extra["field"] as? JsonPrimitive)?.contentOrNull)
}

/** What a card of "Filaments without a preset line" is doing. */
enum class CardBusy { Adding, Creating }

/**
 * One filament's card. [line] is the line chosen to add to (null: the first of the brand's); the new-line form is [newLineOpen]
 * with [name], and [template] chosen from [templates] (null until they are read).
 */
data class FilamentCard(
    val line: String? = null,
    val newLineOpen: Boolean = false,
    val name: String = "",
    val template: String? = null,
    /** What "Find a parent" has typed: narrows [templates] to the names with every word. */
    val find: String = "",
    val templates: ParentList? = null,
    /** The Orca Slicer parents of the filament's material (null while loading; empty: no Orca library uploaded yet). */
    val orcaParents: List<String>? = null,
    /** The Orca Slicer parent chosen; null leaves the choice to the Hub. */
    val orcaParent: String? = null,
    val busy: CardBusy? = null,
    val fail: Fail? = null,
)

/** The parent choice open for [lineId]: [parents] are the Bambu Studio parents of its material (null while loading). */
data class ParentEdit(
    val lineId: String,
    val line: String,
    val material: String,
    val current: String?,
    val parents: ParentList? = null,
    val query: String = "",
    val picked: String? = null,
    val saving: Boolean = false,
    val fail: Fail? = null,
) {
    /** The parents whose name has every word typed in "Find a parent". */
    val matches: List<String>
        get() = matchParents(parents?.parents.orEmpty(), query)
}

/** The [parents] whose name has every word of [query] (any case); all of them when nothing is typed. */
fun matchParents(parents: List<String>, query: String): List<String> {
    val words = query.lowercase().split(' ').filter { it.isNotEmpty() }
    return parents.filter { p -> words.all { it in p.lowercase() } }
}

/** What happened that the screen tells in a toast, once (the card has left the list). */
data class Done(val created: Boolean, val name: String)

/** The answer to Build now. */
sealed interface BuildNote {
    /** The Hub took the request; [summary] is its own `output` (blank: the screen uses its fixed text). */
    data class Asked(val summary: String = "") : BuildNote
    data class Failed(val fail: Fail) : BuildNote
}

data class PresetsUiState(
    val status: ProfileStatus? = null,
    /** The status read failed or has not come: the rows say it is not available. */
    val statusLoaded: Boolean = false,
    /** Why the status read failed (null: it did not fail); a switched-off module is [statusOff], not an outage. */
    val statusFail: Fail? = null,
    /** The Hub answered 409 `module_off`: slicer presets are switched off there. */
    val statusOff: Boolean = false,
    val lines: List<ProfileLine>? = null,
    val linesFail: Fail? = null,
    /** How many lines are listed (the list is paged at [PAGE]). */
    val shown: Int = PAGE,
    val uncovered: List<UncoveredFilament>? = null,
    val uncoveredFail: Fail? = null,
    val cards: Map<Int, FilamentCard> = emptyMap(),
    val building: Boolean = false,
    val buildNote: BuildNote? = null,
    /** The Hub has no build route (404): no button, the screen says the Hub is too old. */
    val buildMissing: Boolean = false,
    val edit: ParentEdit? = null,
    /** The line whose parent was just saved (its row says so). */
    val savedFor: String? = null,
    val done: Done? = null,
) {
    fun card(id: Int): FilamentCard = cards[id] ?: FilamentCard()

    companion object {
        const val PAGE = 50
    }
}

/** Slicer presets (05-android-app 11.2): build status, filaments without a line, Build now and the Product lines panel. */
class PresetsViewModel(private val api: PresetsBackend) : ViewModel() {
    private val _state = MutableStateFlow(PresetsUiState())
    val state: StateFlow<PresetsUiState> = _state.asStateFlow()

    /** The Bambu Studio parents already read, by material (a card and the sheet ask the same list); only a synced list is kept. */
    private val parentCache = mutableMapOf<String, ParentList>()

    /** The pairing the screen was last shown with (the session's pairing count); null until a paired screen has asked. */
    private var pairing: Any? = null

    /** Counts the status reads started; only the answer to the newest one may change the screen. */
    private var statusRequest = 0L

    /** The same for the reads of the product lines. */
    private var linesRequest = 0L

    /** The lines read that was answered last; another number than [linesRequest] means one is still on its way. */
    private var linesAnswered = 0L

    /** The same as [statusRequest] for the reads of the filaments without a line. */
    private var uncoveredRequest = 0L

    init {
        reload()
    }

    /**
     * The screen tells which pairing it is shown with ([key], the session's pairing count, which grows on every successful
     * pairing even with the same Hub; null while unpaired). Another one than before drops the old notices and reads
     * everything again; the first one only notes it.
     */
    fun pairedWith(key: Any?) {
        if (key == null) return
        val before = pairing
        pairing = key
        if (before == null || before == key) return
        // the parents of the other Hub are not this Hub's
        parentCache.clear()
        _state.update { s ->
            s.copy(
                buildNote = null, cards = s.cards.mapValues { it.value.copy(fail = null) },
                edit = s.edit?.copy(fail = null), linesFail = null, uncoveredFail = null,
            )
        }
        reload()
    }

    /** Reads the status, the lines and the filaments without a line again; a Hub seen without the build route is tried again. */
    fun reload() {
        _state.update { it.copy(buildMissing = false) }
        loadStatus()
        loadLines()
        loadUncovered()
    }

    /** Reads the status again, for a screen that stays open: what the Hub or the sync PC reported since is shown. */
    fun refreshStatus() = loadStatus(keep = true)

    /** [keep]: a read that fails leaves a status already shown as it is, unless the Hub answered that it is not to be shown. */
    private fun loadStatus(keep: Boolean = false) {
        val request = ++statusRequest
        viewModelScope.launch {
            try {
                val status = api.status()
                if (request != statusRequest) return@launch
                _state.update { it.copy(status = status, statusLoaded = true, statusFail = null, statusOff = false) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (request != statusRequest) return@launch
                val off = e is ApiError && e.code == "module_off"
                val fail = failOf(e)
                val passing = fail.kind == SaveFailure.Unreachable || fail.kind == SaveFailure.Message || fail.kind == SaveFailure.Unknown
                if (keep && passing && !off && _state.value.status != null) return@launch
                _state.update { it.copy(status = null, statusLoaded = true, statusFail = fail, statusOff = off) }
            }
        }
    }

    fun loadLines() {
        _state.update { it.copy(lines = null, linesFail = null) }
        refreshLines()
    }

    private fun refreshLines() {
        val request = ++linesRequest
        viewModelScope.launch {
            try {
                val lines = api.lines()
                if (request != linesRequest) return@launch
                linesAnswered = request
                _state.update { it.copy(lines = lines, linesFail = null) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (request != linesRequest) return@launch
                linesAnswered = request
                _state.update { it.copy(lines = it.lines ?: emptyList(), linesFail = failOf(e)) }
            }
        }
    }

    fun showMore() = _state.update { it.copy(shown = it.shown + PresetsUiState.PAGE) }

    fun loadUncovered() {
        _state.update { it.copy(uncovered = null, uncoveredFail = null) }
        val request = ++uncoveredRequest
        viewModelScope.launch {
            try {
                val list = api.uncovered()
                if (request != uncoveredRequest) return@launch
                _state.update { s ->
                    s.copy(
                        uncovered = list, uncoveredFail = null,
                        cards = list.associate { f -> f.id to (s.cards[f.id] ?: FilamentCard(name = suggestedName(f))) },
                    )
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (request != uncoveredRequest) return@launch
                _state.update { it.copy(uncovered = emptyList(), uncoveredFail = failOf(e)) }
            }
        }
    }

    private fun updateCard(id: Int, change: (FilamentCard) -> FilamentCard) =
        _state.update { s -> s.copy(cards = s.cards + (id to change(s.card(id)))) }

    fun chooseLine(id: Int, line: String) = updateCard(id) { it.copy(line = line, fail = null) }

    fun setName(id: Int, name: String) = updateCard(id) { it.copy(name = name, fail = null) }

    fun chooseTemplate(id: Int, template: String) = updateCard(id) { it.copy(template = template, fail = null) }

    fun chooseOrcaParent(id: Int, parent: String?) = updateCard(id) { it.copy(orcaParent = parent, fail = null) }

    fun findTemplate(id: Int, find: String) = updateCard(id) { it.copy(find = find) }

    /** Opens or closes the new-line form of [filament]; opening reads the parents for its material. */
    fun toggleNewLine(filament: UncoveredFilament) {
        val open = !_state.value.card(filament.id).newLineOpen
        updateCard(filament.id) { it.copy(newLineOpen = open) }
        if (open) loadOrcaParents(filament)
        if (open && _state.value.card(filament.id).templates == null) {
            viewModelScope.launch {
                val list = try {
                    parentsFor(filament.material)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    updateCard(filament.id) { it.copy(fail = failOf(e)) }
                    return@launch
                }
                updateCard(filament.id) {
                    it.copy(templates = list, template = it.template ?: defaultTemplate(list, filament.material))
                }
            }
        }
    }

    /** Reads the Orca Slicer parents of [filament]'s material once; a Hub without the route (404) has none, as before an upload. */
    private fun loadOrcaParents(filament: UncoveredFilament) {
        if (_state.value.card(filament.id).orcaParents != null) return
        viewModelScope.launch {
            try {
                val list = api.orcaParents(filament.material).parents
                updateCard(filament.id) { it.copy(orcaParents = list) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                updateCard(filament.id) {
                    it.copy(orcaParents = emptyList(), fail = if (e is ApiError && e.status == 404) it.fail else failOf(e))
                }
            }
        }
    }

    private suspend fun parentsFor(material: String): ParentList =
        parentCache[material] ?: api.parents(material).also { if (it.synced) parentCache[material] = it }

    /**
     * Adds [filament] to the line chosen on its card (the first of its brand's lines when none was chosen). The call names the
     * line by its `line_id` from the line view, never by its name.
     */
    fun addToLine(filament: UncoveredFilament) {
        val card = _state.value.card(filament.id)
        val line = card.line ?: filament.linesForVendor.firstOrNull() ?: return
        if (card.busy != null) return
        updateCard(filament.id) { it.copy(busy = CardBusy.Adding, fail = null) }
        viewModelScope.launch {
            try {
                // the line view in hand, else the Hub's list read now
                val known = _state.value.lines.orEmpty().firstOrNull { lineName(it) == line }
                val lineId = (known ?: api.lines().firstOrNull { lineName(it) == line })?.lineId
                if (lineId == null) {
                    // the Hub's list has no such line any more: nothing is sent
                    updateCard(filament.id) { it.copy(busy = null, fail = Fail(SaveFailure.Unknown)) }
                    return@launch
                }
                api.addToLine(lineId, filament.id)
                left(filament.id, Done(created = false, name = line))
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                updateCard(filament.id) { it.copy(busy = null, fail = failOf(e)) }
            }
        }
    }

    /** Starts a line named on the card from [filament], on the template chosen there. */
    fun createLine(filament: UncoveredFilament) {
        val card = _state.value.card(filament.id)
        val template = card.template ?: return
        val name = card.name.trim()
        if (card.busy != null || name.isEmpty()) return
        updateCard(filament.id) { it.copy(busy = CardBusy.Creating, fail = null) }
        viewModelScope.launch {
            try {
                val made = api.newLine(name, filament.vendor, filament.id, template, card.orcaParent)
                left(filament.id, Done(created = true, name = name), made)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                updateCard(filament.id) { it.copy(busy = null, fail = failOf(e)) }
            }
        }
    }

    /**
     * The filament now has a line: its card goes, the toast is said once, and the lines and the status are read again. A line
     * [made] is listed at once on the other cards of its brand and among the lines.
     */
    private fun left(id: Int, done: Done, made: ProfileLine? = null) {
        _state.update { s ->
            val name = made?.let { lineName(it) }
            s.copy(
                uncovered = s.uncovered?.filter { it.id != id }?.map { f ->
                    if (name != null && f.vendor.equals(made.vendor, ignoreCase = true) && name !in f.linesForVendor) {
                        f.copy(linesForVendor = (f.linesForVendor + name).sorted())
                    } else {
                        f
                    }
                },
                lines = if (made != null && s.lines?.none { it.lineId == made.lineId } == true) s.lines + made else s.lines,
                cards = s.cards - id, done = done,
            )
        }
        // a list still on its way was asked for before this change and may hold the filament again
        if (_state.value.uncovered == null) loadUncovered()
        refreshLines()
        loadStatus()
    }

    /** The screen showed the toast. */
    fun doneShown() = _state.update { it.copy(done = null) }

    /** Asks the Hub for a build now. */
    fun build() {
        if (_state.value.building) return
        _state.update { it.copy(building = true, buildNote = null) }
        viewModelScope.launch {
            try {
                val asked = api.build()
                val note = if (asked.requested) BuildNote.Asked(asked.output.trim()) else BuildNote.Failed(Fail(SaveFailure.Message, asked.output))
                _state.update { it.copy(building = false, buildNote = note) }
                loadStatus()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update {
                    if (e is ApiError && e.status == 404) it.copy(building = false, buildMissing = true)
                    else it.copy(building = false, buildNote = BuildNote.Failed(failOf(e)))
                }
            }
        }
    }

    /** Opens the parent sheet for [line], with the parents for its material. */
    fun editParent(line: ProfileLine) {
        val edit = ParentEdit(
            line.lineId, "${line.vendor} ${line.product}", line.material, line.bambuParent, picked = line.bambuParent,
        )
        _state.update { it.copy(edit = edit, savedFor = null) }
        viewModelScope.launch {
            try {
                val list = parentsFor(line.material)
                _state.update { s -> s.copy(edit = s.edit?.takeIf { it.lineId == line.lineId }?.copy(parents = list)) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update { s -> s.copy(edit = s.edit?.takeIf { it.lineId == line.lineId }?.copy(fail = failOf(e))) }
            }
        }
    }

    fun findParent(query: String) = _state.update { it.copy(edit = it.edit?.copy(query = query, fail = null)) }

    fun pickParent(parent: String) = _state.update { it.copy(edit = it.edit?.copy(picked = parent, fail = null)) }

    fun closeParent() = _state.update { if (it.edit?.saving == true) it else it.copy(edit = null) }

    /** Saves the picked parent. The Hub's refusal stays in the sheet as given; a save closes it and the row says so. */
    fun saveParent() {
        val edit = _state.value.edit ?: return
        val parent = edit.picked?.takeIf { it.isNotBlank() && it != edit.current } ?: return
        // the Hub refuses a parent it has not reported, so nothing is sent before Slicer Sync has
        if (edit.saving || edit.parents?.synced != true) return
        _state.update { it.copy(edit = it.edit?.copy(saving = true, fail = null)) }
        viewModelScope.launch {
            try {
                val updated = api.setLineParent(edit.lineId, parent)
                _state.update { s ->
                    s.copy(
                        lines = s.lines?.map { if (it.lineId == edit.lineId) updated.copy(presets = it.presets) else it },
                        edit = null, savedFor = edit.lineId,
                    )
                }
                // lines still on their way were asked for before this change and may hold the old parent
                if (linesAnswered != linesRequest) refreshLines()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _state.update { it.copy(edit = it.edit?.copy(saving = false, fail = failOf(e))) }
            }
        }
    }

    companion object {
        /** A line as the Hub names it in the lists of a brand's lines: "<brand> <line>", stripped at both ends as the Hub does. */
        fun lineName(line: ProfileLine): String = "${line.vendor} ${line.product}".trim()

        /** "<Brand> <name without its last word>" (the web app's suggestion), the whole name when it has one word. */
        fun suggestedName(f: UncoveredFilament): String {
            val head = f.name.split(" ").dropLast(1).joinToString(" ")
            return "${f.vendor} ${head.ifEmpty { f.name }}"
        }

        /** "Generic <material>" when the Hub has it, else the first parent; null when it has none. */
        fun defaultTemplate(list: ParentList, material: String): String? =
            list.parents.firstOrNull { it == "Generic $material" } ?: list.parents.firstOrNull()
    }
}
