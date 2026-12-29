package com.thompsonfabco.spoolwarden.ui.printers

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import com.thompsonfabco.spoolwarden.net.KlipperFound
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.ui.swatchColor
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonPrimitive

/**
 * Why a request of the Printers screen failed. The screen turns each into the catalogue's words (05-android-app 3.5);
 * [HubSaid] carries the Hub's own message, shown as given.
 */
sealed interface Problem {
    data object Unreachable : Problem
    data object Unexpected : Problem
    /** [field] is the form field the Hub names (`address`, `port`, `api_key`, ...), highlighted by the form. */
    data class HubSaid(val text: String, val field: String? = null) : Problem

    /** The Hub's [module] (`klipper` or `bambu`) is switched off. */
    data class FeatureOff(val module: String) : Problem

    /** The printer was added but is in [state] (`wrong_code`, ...): the screen says what to do about it. */
    data class PrinterState(val state: String) : Problem

    /** The Hub no longer knows this phone, or its certificate changed: the screen shows the Hub notice (05-android-app 3.4). */
    data object NoLongerPaired : Problem
    data object CertificateChanged : Problem

    /** An Auto load the Hub refused with no sentence of its own: the default words. */
    data object AutoRefused : Problem
}

/** The two Hub notices; a screen shows them as the notice, not as a text of its own. */
internal val Problem.isHubNotice: Boolean get() = this == Problem.NoLongerPaired || this == Problem.CertificateChanged

internal fun problemOf(e: ApiError): Problem = when (e.code) {
    "offline", "local_network" -> Problem.Unreachable
    "bad_response" -> Problem.Unexpected
    "module_off" -> Problem.FeatureOff(e.extra["module"]?.jsonPrimitive?.contentOrNull.orEmpty())
    else -> Problem.HubSaid(e.message, e.extra["field"]?.jsonPrimitive?.contentOrNull)
}

/**
 * One slot of a printer as the list's swatch row draws it. A [waiting] slot has a spool assigned that has not loaded yet.
 * It shows the spool's colour when it is known, with the dashed ring.
 */
data class SlotLook(
    val hex: String, // the swatch colour as the Hub gives it; blank or unreadable when not known
    val empty: Boolean, val waiting: Boolean = false, // shown as empty; an assignment is still on its way
    val unknown: Boolean = false, // the printer does not say whether anything is there
    val unidentified: Boolean = false, // filament is there, and nothing says which
    val reading: Boolean = false, // the printer is still reading what is in it
) {
    /** True when the swatch is the dashed ring of a free slot: empty, and not a waiting one whose colour is known. */
    val drawnEmpty: Boolean get() = empty && !(waiting && swatchColor(hex) != null)
}

/**
 * "Add Bambu Lab <model>": the form for a printer the Hub found, or (blank [serial]) one added by its typed address.
 * [guided]: opened from the guide, so Back returns to it.
 */
data class AddDialog(
    /** Blank when the printer was not found and is added by its [address]. */
    val serial: String,
    /** The model's name; null when the Hub does not know it. */
    val model: String?,
    val name: String,
    val busy: Boolean = false,
    val codeMissing: Boolean = false,
    /** The address the form starts with: the found row's, or blank. */
    val address: String = "",
    val addressMissing: Boolean = false,
    val problem: Problem? = null,
    val guided: Boolean = false,
)

/** The "Add a Klipper printer" form; the typed fields live in the form, only the outcome is kept here. */
data class KlipperDialog(
    val host: String = "",
    val port: Int = PrintersViewModel.DEFAULT_KLIPPER_PORT,
    val busy: Boolean = false,
    val addressMissing: Boolean = false,
    val portInvalid: Boolean = false,
    val problem: Problem? = null,
    /** The Hub's test found no printer at this address (`host:port`): the notice offers Try again and Add anyway. */
    val notReached: String? = null,
    /** The printer is added but a Hub that does not take the key on the add refused it afterwards: the form stays for the key only. */
    val createdId: String? = null,
    val createdName: String = "",
    val keyProblem: Problem? = null,
    val guided: Boolean = false,
)

/**
 * The first step of the guided add: which printer. The found list is the printers the Hub sees that are
 * not set up plus what the Klipper search answered; [searching] is the "Looking…" while that search runs ([scanned] is
 * null until it has answered).
 */
data class AddGuide(
    val searching: Boolean = true,
    val scanned: List<KlipperFound>? = null,
    val problem: Problem? = null,
)

/** The question after an add: map the new printer's slots now? */
data class MapOffer(val id: String, val name: String)

/** One row of the guide's found list. */
sealed interface GuideRow {
    data class Known(val printer: Printer) : GuideRow
    data class Scanned(val found: KlipperFound) : GuideRow
}

/** The found list of the guide: the printers the Hub sees first, then search answers that are not already among them. */
fun guideRows(found: List<Printer>, scanned: List<KlipperFound>?): List<GuideRow> {
    val known = found.map { GuideRow.Known(it) }
    val seen = found.filter { it.family == "klipper" }.mapNotNull { (it.host ?: it.ip)?.takeIf { h -> h.isNotBlank() } }.toSet()
    return known + scanned.orEmpty().filter { it.host !in seen }.map { GuideRow.Scanned(it) }
}

/** The "Find Klipper printers" sheet: [results] is null until a search has answered. */
data class FindSheet(
    val searching: Boolean = false,
    val results: List<KlipperFound>? = null,
    /** The network the results are for as typed; blank is the Hub's own. */
    val network: String = "",
    val problem: Problem? = null,
)

data class PrintersUiState(
    val printers: List<Printer> = emptyList(),
    val loaded: Boolean = false,
    val loading: Boolean = false,
    /** When the list on screen was loaded (epoch ms), for the offline notice. */
    val loadedAt: Long = 0,
    val problem: Problem? = null,
    val swatches: Map<String, List<SlotLook>> = emptyMap(),
    val dialog: AddDialog? = null,
    val klipper: KlipperDialog? = null,
    val find: FindSheet? = null,
    val guide: AddGuide? = null,
    /** A printer was just added: "Map its slots now?" is asked once. */
    val mapOffer: MapOffer? = null,
    /** The name of a printer just added: the screen says so once. */
    val added: String? = null,
    /** What the Hub's Klipper listener did about a printer just added: the screen says so once. */
    val listenerNote: String? = null,
    /** The Hub could not change the listener itself: the note comes with a way into the console's Klipper screen. */
    val listenerHandOff: Boolean = false,
    val unauthorized: Boolean = false,
    val mismatch: Pair<String, String>? = null,
) {
    /** Set up printers, in the Hub's order. */
    val configured: List<Printer> get() = printers.filter { it.configured }

    /** Printers the Hub sees that are not set up. */
    val found: List<Printer> get() = printers.filterNot { it.configured }
}

/** The printers list, the "Add" forms and the Klipper search. The Access Code and API key are only passed through. */
class PrintersViewModel(
    private val backend: PrinterBackend,
    private val now: () -> Long = System::currentTimeMillis,
) : ViewModel() {
    private val _state = MutableStateFlow(PrintersUiState())
    private var findJob: Job? = null
    private var settleJob: Job? = null

    /** Counts the list reads started; an answer that is not from the latest one is dropped (reads finish out of order). */
    private var loadTicket = 0
    val state: StateFlow<PrintersUiState> = _state.asStateFlow()

    fun refresh() {
        _state.update { it.copy(loading = true) }
        viewModelScope.launch { load() }
    }

    private suspend fun load() {
        val ticket = ++loadTicket
        guard(onError = { p -> if (ticket == loadTicket && !p.isHubNotice) _state.update { it.copy(problem = p) } }) {
            val list = backend.printers()
            if (ticket != loadTicket) return@guard
            _state.update {
                it.copy(printers = list, problem = null, loaded = true, loadedAt = now(), unauthorized = false, mismatch = null,
                    dialog = it.dialog?.let { d -> if (d.problem?.isHubNotice == true) d.copy(problem = null) else d },
                    klipper = it.klipper?.let { k -> if (k.problem?.isHubNotice == true) k.copy(problem = null) else k },
                    find = it.find?.let { f -> if (f.problem?.isHubNotice == true) f.copy(problem = null) else f },
                )
            }
            _state.update { it.copy(loading = false) }
            val looks = slotLooks(list)
            if (ticket == loadTicket) _state.update { it.copy(swatches = looks) }
        }
        if (ticket == loadTicket) _state.update { it.copy(loading = false) }
    }

    /** The slots of every connected printer, from each one's own screen data; a printer that does not answer has none. */
    private suspend fun slotLooks(list: List<Printer>): Map<String, List<SlotLook>> = coroutineScope {
        val gate = Semaphore(SLOT_LOOK_CONCURRENCY)
        list.filter { it.configured && it.state == "connected" }.map { p ->
            async {
                gate.withPermit {
                    try {
                        val slots = backend.printer(p.id).status?.ams.orEmpty().flatMap { it.slots }
                        p.id to slots.map { SlotLook(PrinterHelp.slotHex(it), PrinterHelp.slotEmpty(it) && !PrinterHelp.slotUnknown(it), PrinterHelp.slotWaiting(it), PrinterHelp.slotUnknown(it), PrinterHelp.slotUnidentified(it), PrinterHelp.slotReading(it)) }
                    } catch (e: CancellationException) {
                        throw e
                    } catch (e: FingerprintMismatch) {
                        p.id to emptyList()
                    } catch (e: Exception) {
                        p.id to emptyList()
                    }
                }
            }
        }.awaitAll().filter { it.second.isNotEmpty() }.toMap()
    }

    fun openAdd(p: Printer, guided: Boolean = false) = _state.update {
        it.copy(
            dialog = AddDialog(
                serial = p.serial, model = p.shownModel,
                name = if (p.name == p.serial) "" else p.name,
                address = p.ip.orEmpty(),
                guided = guided,
            ),
            guide = null,
        )
    }

    /** Closes the form and reloads, since the printer's state may have changed meanwhile. */
    fun cancelAdd() {
        // an add that is running cannot be taken back: the Hub is connecting to the printer (05-android-app 2.5, rule 2)
        val d = _state.value.dialog
        if (d?.busy == true) return
        _state.update { it.copy(dialog = null) }
        if (d?.guided == true) openGuide() else refresh()
    }

    /** The form for a Bambu Lab printer that was not found: its address is typed. */
    fun openAddByAddress(guided: Boolean = false) = _state.update {
        it.copy(dialog = AddDialog(serial = "", model = null, name = "", guided = guided), guide = null)
    }

    /**
     * Adds the printer. A found printer goes by its serial, as before; one with no serial, or whose [address] was typed
     * over the found one, goes by that address (the serial, when there is one, goes along).
     */
    fun submitAdd(accessCode: String, name: String, address: String = "") {
        val d = _state.value.dialog ?: return
        if (d.busy) return
        val code = accessCode.trim()
        val typed = address.trim()
        val byAddress = d.serial.isBlank() || (typed.isNotEmpty() && typed != d.address)
        val addressMissing = byAddress && typed.isEmpty()
        if (code.isEmpty() || addressMissing) {
            _state.update { it.copy(dialog = d.copy(codeMissing = code.isEmpty(), addressMissing = addressMissing, problem = null)) }
            return
        }
        _state.update { it.copy(dialog = d.copy(name = name, busy = true, codeMissing = false, addressMissing = false, problem = null)) }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { s -> s.copy(dialog = s.dialog?.copy(busy = false, problem = p)) } }) {
                val label = name.trim().ifBlank { null }
                val p = if (byAddress) {
                    backend.addPrinterByAddress(d.serial.ifBlank { null }, code, label, typed)
                } else {
                    backend.addPrinter(d.serial, code, label)
                }
                settleLater()
                if (p.state == "connected") {
                    _state.update { it.copy(dialog = null, added = p.name, mapOffer = MapOffer(p.id, p.name)) }
                    load()
                } else {
                    _state.update { s -> s.copy(dialog = s.dialog?.copy(busy = false, problem = Problem.PrinterState(p.state))) }
                }
            }
        }
    }

    /** Opens the Klipper form; [host] and [port] are filled in when it comes from a search result or a found row. */
    fun openAddKlipper(host: String = "", port: Int = DEFAULT_KLIPPER_PORT, guided: Boolean = false) = _state.update {
        it.copy(klipper = KlipperDialog(host = host, port = port, guided = guided), find = null, guide = null)
    }

    fun cancelAddKlipper() {
        val k = _state.value.klipper
        if (k?.busy == true) return
        _state.update { it.copy(klipper = null) }
        // a printer that is already added cannot be taken back to the guide: the list is read again instead
        if (k?.guided == true && k.createdId == null) openGuide() else if (k?.createdId != null) refresh()
    }

    /**
     * "Add printer" on the Klipper form: the Hub tests the address first (nothing saved) and the printer is added only
     * when one answers. [port] is the form's text, blank meaning the default 7125. A test that finds nothing leaves
     * [KlipperDialog.notReached] for the form's Try again and Add anyway.
     */
    fun submitAddKlipper(host: String, port: String, name: String, apiKey: String = "") = startAddKlipper(host, port, name, apiKey, test = true)

    /** "Add anyway": the add itself, without the test. */
    fun addKlipperAnyway(host: String, port: String, name: String, apiKey: String = "") = startAddKlipper(host, port, name, apiKey, test = false)

    private fun startAddKlipper(host: String, port: String, name: String, apiKey: String, test: Boolean) {
        val d = _state.value.klipper ?: return
        if (d.busy) return
        val key = apiKey.trim().ifEmpty { null }
        val address = host.trim()
        val portNumber = port.trim().ifEmpty { DEFAULT_KLIPPER_PORT.toString() }.toIntOrNull()?.takeIf { it in 1..65535 }
        // once the printer is added only its key is left to set, so the address and port are no longer checked
        if (d.createdId == null && (address.isEmpty() || portNumber == null)) {
            _state.update {
                it.copy(klipper = d.copy(addressMissing = address.isEmpty(), portInvalid = portNumber == null, problem = null, notReached = null))
            }
            return
        }
        _state.update {
            it.copy(klipper = d.copy(busy = true, addressMissing = false, portInvalid = false, problem = null, notReached = null, keyProblem = null))
        }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { s -> s.copy(klipper = s.klipper?.copy(busy = false, problem = p)) } }) {
                val id: String
                val shown: String
                // true only when the Hub's test route answered: that Hub takes the key on the add
                var keyOnAdd = false
                // what the Hub's Klipper listener did about the new printer (a note or an offer), shown once
                var listener: String? = null
                var listenerHandOff = false
                if (d.createdId != null) {
                    id = d.createdId
                    shown = d.createdName
                } else {
                    if (test) {
                        val answer = reached(address, portNumber!!, key)
                        if (answer == false) {
                            _state.update { it.copy(klipper = it.klipper?.copy(busy = false, notReached = "$address:$portNumber")) }
                            return@guard
                        }
                        keyOnAdd = answer == true
                    }
                    val p = backend.addKlipperPrinter(address, portNumber!!, name.trim().ifBlank { null }, key)
                    id = p.id
                    shown = p.name
                    listener = p.listener
                    listenerHandOff = p.listenerHandOff
                    settleLater()
                    _state.update { it.copy(klipper = it.klipper?.copy(createdId = p.id, createdName = p.name)) }
                }
                // a Hub without the test route, or an add without the test, may ignore api_key on the add: set it as before
                if (key != null && !keyOnAdd) {
                    try {
                        backend.setApiKey(id, key)
                    } catch (e: ApiError) {
                        if (e.code == "unauthorized") throw e
                        // the printer exists now: the form stays for the key, with the Hub's reason under it
                        _state.update { it.copy(klipper = it.klipper?.copy(busy = false, keyProblem = problemOf(e))) }
                        load()
                        return@guard
                    }
                }
                _state.update { it.copy(klipper = null, added = shown, listenerNote = listener, listenerHandOff = listenerHandOff, mapOffer = MapOffer(id, shown)) }
                load()
            }
        }
    }

    /** The Hub's test: true answers, false finds nothing, null when the Hub has no such route (404, an older Hub). */
    private suspend fun reached(address: String, port: Int, key: String?): Boolean? = try {
        backend.testKlipperPrinter(address, port, key)
    } catch (e: ApiError) {
        if (e.code == "not_found") null else throw e
    }

    /** The Hub's first connection to a new printer takes a moment: the list is read again once it has settled. */
    private fun settleLater() {
        settleJob?.cancel()
        settleJob = viewModelScope.launch {
            delay(SETTLE_MS)
            load()
        }
    }

    // --- the guided add: which printer, its details, test then add, map its slots ---

    private var guideJob: Job? = null

    /** Step 1: opens the guide and looks for Klipper printers while the Hub's own found list is read again. */
    fun openGuide() {
        guideJob?.cancel()
        _state.update { it.copy(guide = AddGuide(), find = null) }
        guideJob = viewModelScope.launch {
            launch { load() }
            guard(onError = { p -> _state.update { s -> s.copy(guide = s.guide?.copy(searching = false, scanned = emptyList(), problem = p.takeUnless { it is Problem.FeatureOff })) } }) {
                val found = backend.scanKlipper(null).filterNot { it.configured }
                _state.update { it.copy(guide = it.guide?.copy(searching = false, scanned = found, problem = null)) }
            }
        }
    }

    fun closeGuide() {
        guideJob?.cancel()
        _state.update { it.copy(guide = null) }
    }

    /** "Use this" on a row of the found list: step 2 with its address, or its serial, filled in. */
    fun useGuideRow(row: GuideRow) {
        guideJob?.cancel()
        when (row) {
            is GuideRow.Known ->
                if (row.printer.family == "klipper") {
                    openAddKlipper(row.printer.host ?: row.printer.ip.orEmpty(), DEFAULT_KLIPPER_PORT, guided = true)
                } else {
                    openAdd(row.printer, guided = true)
                }
            is GuideRow.Scanned -> openAddKlipper(row.found.host, row.found.port, guided = true)
        }
    }

    /** "None found" or not on the list: step 2 with an empty address. */
    fun addByAddress() {
        guideJob?.cancel()
        openAddKlipper(guided = true)
    }

    /** "Type a Bambu Lab printer's address": step 2 of the guide with an empty address, for a printer that was not found. */
    fun addBambuByAddress() {
        guideJob?.cancel()
        openAddByAddress(guided = true)
    }

    /** The map question was answered. */
    fun dismissMapOffer() = _state.update { it.copy(mapOffer = null) }

    fun openFind() = _state.update { it.copy(find = FindSheet()) }

    fun closeFind() {
        findJob?.cancel()
        _state.update { it.copy(find = null) }
    }

    /** Searches [network] (blank: the Hub's own) for Moonraker. */
    fun search(network: String) {
        val f = _state.value.find ?: return
        if (f.searching) return
        val typed = network.trim()
        _state.update { it.copy(find = f.copy(searching = true, problem = null)) }
        findJob = viewModelScope.launch {
            guard(onError = { p -> _state.update { s -> s.copy(find = s.find?.copy(searching = false, problem = p)) } }) {
                val found = backend.scanKlipper(typed.ifEmpty { null }).filterNot { it.configured }
                _state.update { it.copy(find = it.find?.copy(searching = false, results = found, network = typed)) }
                // the scan records what it found, so the list may have a new row
                load()
            }
        }
    }

    /** The screen showed the "Added" message. */
    fun addedShown() = _state.update { it.copy(added = null) }

    fun listenerNoteShown() = _state.update { it.copy(listenerNote = null, listenerHandOff = false) }

    private suspend fun guard(onError: (Problem) -> Unit, block: suspend () -> Unit) {
        try {
            block()
        } catch (e: CancellationException) {
            throw e
        } catch (e: FingerprintMismatch) {
            _state.update { it.copy(mismatch = e.expected to e.actual) }
            onError(Problem.CertificateChanged)
        } catch (e: ApiError) {
            if (e.code == "unauthorized") {
                _state.update { it.copy(unauthorized = true) }
                onError(Problem.NoLongerPaired)
            } else {
                onError(problemOf(e))
            }
        } catch (e: Exception) {
            onError(Problem.Unexpected)
        }
    }

    companion object {
        const val DEFAULT_KLIPPER_PORT = 7125

        /** How long after an add the list is read again. */
        const val SETTLE_MS = 10_000L

        private const val SLOT_LOOK_CONCURRENCY = 4
    }
}
