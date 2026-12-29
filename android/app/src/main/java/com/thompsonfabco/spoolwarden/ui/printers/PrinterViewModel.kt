package com.thompsonfabco.spoolwarden.ui.printers

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.ActivityEvent
import com.thompsonfabco.spoolwarden.net.AmsSlot
import com.thompsonfabco.spoolwarden.net.AmsUnit
import com.thompsonfabco.spoolwarden.net.AutoWait
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ClearResult
import com.thompsonfabco.spoolwarden.net.CommandResult
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import com.thompsonfabco.spoolwarden.net.KlipperFound
import com.thompsonfabco.spoolwarden.net.ListenerNote
import com.thompsonfabco.spoolwarden.net.LoadResult
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.net.PrinterDetail
import com.thompsonfabco.spoolwarden.net.PrinterStatus
import com.thompsonfabco.spoolwarden.net.PrinterSummary
import com.thompsonfabco.spoolwarden.net.SlotSpool
import com.thompsonfabco.spoolwarden.net.UnloadResult
import com.thompsonfabco.spoolwarden.net.UsageMonth
import com.thompsonfabco.spoolwarden.net.autoText
import com.thompsonfabco.spoolwarden.ui.history.ActivityBackend
import com.thompsonfabco.spoolwarden.ui.history.UndoFlow
import com.thompsonfabco.spoolwarden.ui.history.UndoKinds
import com.thompsonfabco.spoolwarden.ui.history.UndoOffer
import com.thompsonfabco.spoolwarden.ui.history.UndoOutcome
import com.thompsonfabco.spoolwarden.ui.spool.LoadTexts
import com.thompsonfabco.spoolwarden.ui.spool.SpoolResult
import com.thompsonfabco.spoolwarden.ui.spool.loadResult
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.io.File
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.put

/** The printer calls the view models need; [ApiPrinterBackend] adapts [Api], tests pass a fake. */
interface PrinterBackend : ActivityBackend {
    suspend fun printers(): List<Printer>
    suspend fun addPrinter(serial: String, accessCode: String, name: String?): Printer
    suspend fun addKlipperPrinter(host: String, port: Int, name: String?): Printer
    suspend fun scanKlipper(subnet: String?): List<KlipperFound>

    /** Adds a Bambu Lab printer by its typed [address] ([serial] optional); a backend without it answers like an older Hub. */
    suspend fun addPrinterByAddress(serial: String?, accessCode: String, name: String?, address: String): Printer =
        throw ApiError(404, "not_found", "not_found")

    /** Adds a Klipper printer with its Moonraker [apiKey] in the same request; a backend without it adds without the key. */
    suspend fun addKlipperPrinter(host: String, port: Int, name: String?, apiKey: String?): Printer =
        addKlipperPrinter(host, port, name)

    /** The Hub's test of a Klipper address, nothing saved: true when a printer answered. A backend without it says yes. */
    suspend fun testKlipperPrinter(host: String, port: Int, apiKey: String?): Boolean = true

    /** Sets a Klipper printer's Moonraker API key (the Hub's add route takes none). */
    suspend fun setApiKey(id: String, key: String)
    suspend fun printer(id: String): PrinterDetail
    suspend fun command(id: String, action: String): CommandResult
    suspend fun unload(id: String, label: String, dryRun: Boolean): UnloadResult

    /** Clear slot; a backend without it answers like an older Hub (404). */
    suspend fun clearSlot(id: String, label: String, dryRun: Boolean): ClearResult =
        throw ApiError(404, "not_found", "not_found")

    /** Stop waiting (A6); false means the Hub said nothing was cancelled. A backend without it answers like an older Hub (404). */
    suspend fun autoCancel(id: String): Boolean = throw ApiError(404, "not_found", "The Hub has no Auto.")

    /** Names the slot for an Auto that asks which one (A6); the answer is a named load's. */
    suspend fun autoChoose(id: String, slot: String): LoadResult = throw ApiError(404, "not_found", "The Hub has no Auto.")
}

class ApiPrinterBackend(private val current: () -> Api) : PrinterBackend, PrinterToolsBackend, PrinterEditBackend {
    constructor(api: Api) : this({ api })

    /** Each call goes to the session's client of that moment, so a screen never holds an old one. */
    private val api: Api get() = current()

    override suspend fun printers() = api.printers()
    override suspend fun addPrinter(serial: String, accessCode: String, name: String?) = api.addPrinter(serial, accessCode, name)
    override suspend fun addKlipperPrinter(host: String, port: Int, name: String?) = api.addKlipperPrinter(host, port, name)
    override suspend fun addPrinterByAddress(serial: String?, accessCode: String, name: String?, address: String) =
        api.addPrinter(serial, accessCode, name, address)
    override suspend fun addKlipperPrinter(host: String, port: Int, name: String?, apiKey: String?) =
        api.addKlipperPrinter(host, port, name, apiKey)
    override suspend fun testKlipperPrinter(host: String, port: Int, apiKey: String?) = api.testKlipperPrinter(host, port, apiKey)
    override suspend fun scanKlipper(subnet: String?) = api.scanKlipper(subnet)
    override suspend fun setApiKey(id: String, key: String) {
        api.editPrinter(id, buildJsonObject { put("api_key", key) })
    }
    override suspend fun printer(id: String) = api.printer(id)
    override suspend fun command(id: String, action: String) = api.command(id, action)
    override suspend fun unload(id: String, label: String, dryRun: Boolean) = api.unload(id, label, dryRun)
    override suspend fun clearSlot(id: String, label: String, dryRun: Boolean) = api.clearSlot(id, label, dryRun)
    override suspend fun autoCancel(id: String) = api.autoCancel(id)
    override suspend fun autoChoose(id: String, slot: String) = api.autoChoose(id, slot)
    override suspend fun activity(subject: String, limit: Int) = api.activity(subject, limit)
    override suspend fun undoEvent(id: Long) = api.undoEvent(id)
    override suspend fun usageByMonth(printerId: String) = api.usageByMonth(printerId)
    override suspend fun exportCsv(set: String, to: java.io.File, days: Int?, printer: String?) = api.exportCsv(set, to, days, printer)
    override suspend fun startMap(id: String) = api.startMap(id)
    override suspend fun mapStatus(id: String) = api.mapStatus(id)
    override suspend fun report(id: String) = api.printerReport(id)
    override suspend fun usage(id: String, days: Int) = api.usage(id, days)
    override suspend fun undoUsage(entryId: String) = api.undoUsage(entryId)
    override suspend fun editPrinter(id: String, changes: kotlinx.serialization.json.JsonObject) = api.editPrinter(id, changes)
    override suspend fun removePrinter(id: String) = api.removePrinter(id)
    override suspend fun removePrinterNoted(id: String): ListenerNote? = api.removePrinterNoted(id)
}

/** Plain-English texts for printer states and errors. */
object PrinterHelp {
    const val CAMERA_WAITING = "Waiting for the camera picture…"

    const val ACCESS_CODE_HELP = "On the printer: Settings → Network/LAN → Access Code"

    /** The printer says nothing is there, or does not say and holds no setting and no spool of the inventory. */
    fun slotEmpty(slot: AmsSlot): Boolean = slot.present == false || (slot.present == null && slot.type.isBlank() && slot.spool == null)

    /** Filament is there, and neither the printer nor the inventory says which. */
    fun slotUnidentified(slot: AmsSlot): Boolean = slot.present == true && slot.type.isBlank() && slot.spool == null

    private fun blankSlot(slot: AmsSlot): Boolean = slot.type.isBlank() && slot.spool == null    // nothing names what is in it

    /** The printer does not say whether anything is there and nothing is recorded: not known, not empty. */
    fun slotUnknown(slot: AmsSlot): Boolean = slot.present == null && slot.type.isBlank() && slot.spool == null

    /** The printer is still reading what is in the slot: nothing names it yet, and it is not said to be empty. */
    fun slotReading(slot: AmsSlot): Boolean = slot.reading == true && slot.present != false && blankSlot(slot)

    /** The colour a slot is drawn with: its own, else its spool's; none for a slot that is not known. */
    fun slotHex(slot: AmsSlot): String = if (slotUnknown(slot)) "" else slot.colorHex.ifBlank { slot.spool?.colorHex.orEmpty() }

    /** A slot with no filament known, with a spool assigned that waits to load: not an ordinary empty slot. */
    fun slotWaiting(slot: AmsSlot): Boolean = slot.pending != null && (slotEmpty(slot) || slotUnidentified(slot))

    fun stateLabel(state: String): String = when (state) {
        "connected" -> "Connected"
        "offline" -> "Offline"
        "wrong_code" -> "Wrong Access Code"
        "needs_developer_mode" -> "Needs Developer Mode"
        "cert_changed" -> "Certificate changed"
        "not_configured" -> "Not set up"
        else -> state
    }

    /**
     * Says when re-adding is right (a reset or a new mainboard) and when it is not: re-adding while something else
     * answers at the printer's address would trust that certificate instead.
     */
    const val CERT_CHANGED = "The printer's certificate changed. If you reset the printer or its mainboard was " +
        "replaced, add it again with its Access Code. If not, something else may be answering at the printer's " +
        "address — check the printer's IP before re-adding."

    /** What the user should do about [state], or null when nothing is wrong. */
    fun fix(state: String): String? = when (state) {
        "wrong_code" -> "The printer did not accept the Access Code. On the printer open Settings → Network/LAN → " +
            "Access Code, then tap the printer in the Printers list and enter that code again."
        "needs_developer_mode" -> "The printer refuses remote control. On the printer open Settings → Network/LAN, " +
            "turn on LAN Only mode and then Developer Mode, then try again."
        "offline" -> "The Hub cannot reach the printer. Check that the printer is turned on and connected to " +
            "the same network."
        "not_configured" -> "This printer is not set up yet. Tap it and enter its Access Code."
        "cert_changed" -> CERT_CHANGED
        else -> null
    }

    fun cameraFix(code: String): String = when (code) {
        "camera_unavailable" -> "The camera did not start. Check that the printer is on and that LAN Mode Liveview " +
            "is turned on in the printer's network settings (Settings → Network/LAN)."
        "not_configured" -> "Set up this printer first: enter its Access Code on the Printers screen."
        "not_found" -> "The Hub has no camera view for this printer."
        "unauthorized" -> "This phone is no longer paired with the Hub."
        "cert_changed" -> CERT_CHANGED
        else -> "The camera could not be shown right now. Leave this screen and come back to try again."
    }

    fun message(e: ApiError): String = when (e.code) {
        "offline" -> "Could not reach the Hub. Check that you are on the same network."
        "printer_offline" -> "The printer is offline. Check that it is turned on and on the network."
        "no_reply" -> "The printer did not answer in time. Try again."
        "not_found" -> "The Hub does not know this printer."
        "exists" -> "This printer is already set up."
        "printer_busy" -> "The printer is printing. Try again when it's idle."
        "slot_in_use" -> "This slot feeds the print that is running. Set it when the print is done, or pick another slot."
        "cert_changed" -> CERT_CHANGED
        "needs_developer_mode" -> fix("needs_developer_mode")!!
        // the Hub knows why (an Orca-only PC never builds one); the app's words stand only when it gave none
        "no_preset" -> if (!e.noHubMessage) e.message else
            "No preset for this filament on this printer yet, so nothing was changed. See Slicer presets on the home screen."
        "write_refused" -> "The printer refused the change"
        "already_running" -> "Slot mapping or a load is in progress on this printer. Try again in a moment."
        "too_old" -> "Older than 7 days, can't undo"
        "already_undone" -> "This one was already undone."
        "nothing_to_undo" -> "Nothing was taken off a spool for this one"
        else -> e.message
    }

    /** Errors of a slot or usage action: a 404 names what is missing (printer, slot, spool or entry) in its own words. */
    fun actionMessage(e: ApiError): String = if (e.code == "not_found") e.message else message(e)

    /** Errors of "Add printer": a 404 means the server has not seen that printer on the network yet (its own words). */
    fun addMessage(e: ApiError): String = if (e.code == "not_found") e.message else message(e)

    const val UNEXPECTED = "Unexpected response from the Hub"

    /** gcode_state values during which a print is under way (the server's `status.ACTIVE`). */
    private val PRINTING = setOf("RUNNING", "PAUSE", "PREPARE", "SLICING")

    fun isPrinting(gcodeState: String): Boolean = gcodeState in PRINTING

    fun isConnected(state: String?): Boolean = state == "connected" || state == "unknown_model"

    /** The list line while printing: "job · percent · time left" (", paused" when paused); null when idle. */
    fun jobLine(s: PrinterSummary?): String? {
        if (s == null) return null
        if (!isPrinting(s.gcodeState)) return null
        return listOfNotNull(
            s.job?.ifBlank { null },
            "${s.percent}%",
            if (s.remainingMin > 0) "${formatMinutes(s.remainingMin)} left" else null,
            if (s.gcodeState == "PAUSE") "paused" else null,
        ).joinToString(" · ")
    }

    fun formatMinutes(min: Int): String = if (min >= 60) "${min / 60} h ${min % 60} min" else "$min min"

    /** The single external spool holder's slot label; two-holder printers use `Ext-L` / `Ext-R`. */
    const val EXT = "Ext"

    /** The unit kind of an external spool holder. */
    const val EXT_KIND = "ext"

    /** An external holder's label (`Ext`, `Ext-L`, `Ext-R`, `Ext-<id>`), for when the unit is not known. */
    fun isExtLabel(label: String): Boolean =
        label.equals(EXT, ignoreCase = true) || label.startsWith("$EXT-", ignoreCase = true)

    /** The unit and slot labelled [label] in [units], or null. */
    private fun find(label: String, units: List<AmsUnit>): Pair<AmsUnit, AmsSlot>? =
        units.firstNotNullOfOrNull { u -> u.slots.firstOrNull { it.label == label }?.let { u to it } }

    /**
     * "external left spool holder" from the server's `say` words; "external spool holder" without them (plus the
     * label when it is not plain `Ext`, so two holders stay apart).
     */
    private fun holder(label: String, say: List<String>): String = when {
        say.isNotEmpty() -> say.joinToString(" ").let { if (it.startsWith("external")) it else "external $it" } +
            " spool holder"
        label.equals(EXT, ignoreCase = true) -> "external spool holder"
        else -> "external spool holder $label"
    }

    /** "AMS A", "AMS HT HT-A", "AMS 2 Pro B" (the server's type name), "External left spool holder". */
    fun unitTitle(u: AmsUnit): String = when {
        u.kind == EXT_KIND -> holder(u.label, u.say.ifEmpty { u.slots.singleOrNull()?.say.orEmpty() })
            .replaceFirstChar { it.uppercase() }
        u.typeName.isNotBlank() -> "${u.typeName} ${u.label}"
        u.kind == "ams_ht" -> "AMS HT ${u.label}"
        else -> "AMS ${u.label}"
    }

    /**
     * "slot A1", or "the external left spool holder" for an external holder: a slot of a unit of kind `ext` in
     * [units] (the printer's status when known; its `say` gives the words), else a label like `Ext` / `Ext-L`.
     */
    fun slotName(label: String, units: List<AmsUnit> = emptyList()): String {
        val found = find(label, units)
        val external = found?.first?.kind == EXT_KIND || (found == null && isExtLabel(label))
        if (!external) return "slot $label"
        return "the " + holder(label, found?.second?.say.orEmpty().ifEmpty { found?.first?.say.orEmpty() })
    }

    /** A slot in a list: "A1", or "Ext-L (external left spool holder)". */
    fun slotLabel(s: AmsSlot, units: List<AmsUnit> = emptyList()): String {
        val unit = find(s.label, units)?.first
        val external = unit?.kind == EXT_KIND || (unit == null && isExtLabel(s.label))
        return if (external) "${s.label} (${holder(s.label, s.say.ifEmpty { unit?.say.orEmpty() })})" else s.label
    }

    /** A slot's spool as the user knows it: its name, else "Spool id", else "the spool". */
    fun spoolName(s: SlotSpool): String = s.name.ifBlank { s.id?.let { "Spool $it" } ?: "the spool" }

    /** "Moved back: Acme Basic Black → Shelf 2" ([name] null: "Spool 3", no id: "the spool"). */
    fun movedBackLine(name: String?, id: Int?, location: String): String =
        "Moved back: ${name?.ifBlank { null } ?: id?.let { "Spool $it" } ?: "the spool"} → ${location.ifBlank { "its previous place" }}"
}

/**
 * The question before an unload, asked after its dry run said where the spool goes: [label] is the slot's label
 * ("A1"), [spool] the spool as the dialog names it, [location] where it goes back to.
 */
data class UnloadAsk(val label: String, val spool: String, val spoolId: Int?, val location: String)

/**
 * The question before Clear slot, asked after its dry run said what would happen: [spool] is the recorded spool as the
 * question names it (null: none is recorded) and [place] where it goes back to.
 */
data class ClearAsk(val label: String, val spool: Say?, val place: String?, val note: Say? = null)

/** A result line: what it says and whether it is good news. */
data class Note(val say: Say, val ok: Boolean = true)

data class PrinterUiState(
    val printer: Printer? = null,
    val status: PrinterStatus? = null,
    /** The Auto assignment waiting on this printer, as the Hub's last answer had it (A4); null when none. */
    val auto: AutoWait? = null,
    /** Stop waiting or a choice is being sent: the notice's buttons wait. */
    val autoBusy: Boolean = false,
    /** A problem fetching the status (polling continues). */
    val problem: Problem? = null,
    val commandBusy: Boolean = false,
    /** The printer's reply to the last command, or why it failed. */
    val commandNote: Note? = null,
    /** The "Stop the print?" question is open. */
    val confirmStop: Boolean = false,
    val unauthorized: Boolean = false,
    val mismatch: Pair<String, String>? = null,
    /** The slot whose unload or clear is being checked (the dry run). */
    val slotBusy: String? = null,
    val slotBusyAction: String? = null,
    val unloadAsk: UnloadAsk? = null,
    /** The unload itself is being written: the question stays open and cannot be left. */
    val unloading: Boolean = false,
    /** The last unload's or clear's result, or why it failed. */
    val slotNote: Note? = null,
    /** A second sentence of the result in [slotNote]: the waiting spool that is waiting no more. */
    val slotAlso: Say? = null,
    val clearAsk: ClearAsk? = null,
    /** The clear itself is being written: the question stays open and cannot be left. */
    val clearing: Boolean = false,
    /** What the last unload or clear offers to undo on the Hub; the screen shows its toast and calls [PrinterViewModel.offerShown]. */
    val undoOffer: UndoOffer? = null,
    /** "Filament used" shows its months instead of the last 7 days. */
    val monthsOn: Boolean = false,
    /** The months the Hub sent, newest first; null until they are read, or when the Hub has no such view ([monthsOlderHub]). */
    val months: List<UsageMonth>? = null,
    val monthsBusy: Boolean = false,
    val monthsOlderHub: Boolean = false,
    /** Why the months could not be read. */
    val monthsProblem: Say? = null,
    /** "Download as CSV" is being fetched. */
    val csvBusy: Boolean = false,
    /** The downloaded file, waiting for the screen to open the share sheet ([PrinterViewModel.csvShown]). */
    val csvFile: File? = null,
    /** The download failed, or no app could take the file. */
    val csvProblem: Say? = null,
) {
    val loaded: Boolean get() = printer != null
    val paused: Boolean get() = status?.gcodeState == "PAUSE"
    val running: Boolean get() = status?.gcodeState == "RUNNING"
    val printing: Boolean get() = status?.let { PrinterHelp.isPrinting(it.gcodeState) } == true
    val lightOn: Boolean get() = status?.light == "on"

    /** Commands are offered only to a connected printer, one at a time. */
    val controlsEnabled: Boolean get() = PrinterHelp.isConnected(printer?.state) && !commandBusy
}

/**
 * One printer's live status and controls. Polls every [pollMs] between [start] and [stop] (the screen calls them
 * when it becomes visible / leaves), so nothing runs in the background. Every request goes to the session's client of
 * that moment through [backend]; a Hub notice is cleared by the next request that succeeds ([onHubOk] tells the
 * screen's other view models).
 */
class PrinterViewModel(
    private val backend: PrinterBackend,
    private val id: String,
    private val pollMs: Long = 2000,
) : ViewModel() {
    private val _state = MutableStateFlow(PrinterUiState())
    val state: StateFlow<PrinterUiState> = _state.asStateFlow()

    /** Runs after any request succeeded, so the screen's other view models drop their Hub notice too. */
    var onHubOk: () -> Unit = {}

    /** The printer this screen is about. */
    val printerId: String get() = id

    private var poll: Job? = null
    private val undoFlow = UndoFlow(backend)
    private var offers = 0L

    fun start() {
        if (poll?.isActive == true) return
        poll = viewModelScope.launch {
            var failures = 0
            while (isActive) {
                when (refresh()) {
                    PollOutcome.Ok -> {
                        failures = 0
                        delay(pollMs)
                    }
                    PollOutcome.Retry -> {
                        failures++
                        delay(minOf(pollMs shl minOf(failures - 1, 10), MAX_BACKOFF_MS))
                    }
                    PollOutcome.Stop -> break
                }
            }
        }
    }

    fun stop() {
        poll?.cancel()
        poll = null
    }

    /** One more fetch now ("Try again", "Refresh"); polling is not started by it. */
    fun retry() {
        viewModelScope.launch { refresh() }
    }

    /** One fetch; returns [PollOutcome.Stop] when polling must stop (unpaired or certificate changed). */
    private suspend fun refresh(): PollOutcome = guardOutcome(onError = { p -> _state.update { it.copy(problem = p) } }) {
        val d = backend.printer(id)
        _state.update { it.copy(printer = d.printer, status = d.status, auto = d.auto, problem = null) }
    }

    /** The printer as an edit's reply gave it, shown until the next poll. */
    fun showPrinter(p: Printer) = _state.update { it.copy(printer = p) }

    /** The Hub notice goes away; the next request puts it back if the problem is still there. */
    fun clearHubNotice() = _state.update { it.copy(unauthorized = false, mismatch = null) }

    fun pauseOrResume() = send(if (_state.value.paused) "resume" else "pause")

    fun toggleLight() = send(if (_state.value.lightOn) "light_off" else "light_on")

    fun askStop() = _state.update { it.copy(confirmStop = true) }

    fun cancelStop() = _state.update { it.copy(confirmStop = false) }

    /** The one question before Stop print (05-android-app 9.4); confirming sends `stop`. */
    fun confirmStop() {
        if (!_state.value.confirmStop) return
        _state.update { it.copy(confirmStop = false) }
        send("stop")
    }

    fun dismissCommandMessage() = _state.update { it.copy(commandNote = null) }

    // --- unload (Spoolman only: the printer's slot setting is left as it is) ---

    /** Asks where [slot]'s spool would go (dry run), then opens the question. */
    fun askUnload(slot: AmsSlot) {
        val spool = slot.spool ?: return
        if (_state.value.slotBusy != null || _state.value.unloading) return
        _state.update { it.copy(slotBusy = slot.label, slotBusyAction = "unload", slotNote = null, slotAlso = null, unloadAsk = null) }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { it.copy(slotNote = Note(p.say(), ok = false)) } }) {
                val r = backend.unload(id, slot.label, dryRun = true)
                val where = r.location.ifBlank { r.movedBack.firstOrNull()?.location.orEmpty() }
                _state.update {
                    it.copy(unloadAsk = UnloadAsk(slot.label, PrinterHelp.spoolName(spool), spool.id, where))
                }
            }
            _state.update { it.copy(slotBusy = null, slotBusyAction = null) }
        }
    }

    /** Leaving the question is refused while the unload is being written. */
    fun cancelUnload() = _state.update { if (it.unloading) it else it.copy(unloadAsk = null) }

    fun confirmUnload() {
        val ask = _state.value.unloadAsk ?: return
        if (_state.value.unloading) return
        _state.update { it.copy(unloading = true) }
        viewModelScope.launch {
            var done = false
            guard(onError = { p -> _state.update { it.copy(slotNote = Note(p.say(), ok = false)) } }) {
                val r = backend.unload(id, ask.label, dryRun = false)
                val where = r.location.ifBlank { r.movedBack.firstOrNull()?.location.orEmpty() }.ifBlank { ask.location }
                _state.update {
                    it.copy(
                        slotNote = Note(Say.Words(R.string.printer_unload_done, listOf(ask.label, ask.spoolId ?: "?", where))),
                        slotAlso = PrinterTexts.UNLOAD_WAITING_ENDED.takeIf { r.waitingEnded },
                    )
                }
                done = true
                offerUndo(listOfNotNull(ask.spoolId?.let { "spool:$it" }), UndoKinds.UNLOADED)
            }
            _state.update { it.copy(unloading = false, unloadAsk = null) }
            if (done) refresh() // the slot now shows no spool
        }
    }

    // --- clear slot: on every slot; the Hub forgets the spool recorded there ---

    /** Asks what clearing [slot] would do (dry run), then opens the question. An older Hub (404) is told to update. */
    fun askClear(slot: AmsSlot) {
        if (_state.value.slotBusy != null || _state.value.unloading || _state.value.clearing) return
        _state.update { it.copy(slotBusy = slot.label, slotBusyAction = "clear", slotNote = null, slotAlso = null, clearAsk = null) }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { it.copy(slotNote = Note(p.say(), ok = false)) } }) {
                try {
                    val r = backend.clearSlot(id, slot.label, dryRun = true)
                    val spool = r.spool?.let(PrinterTexts::spoolName)
                    val note = PrinterTexts.clearNote(r.text, bambu = isBambu())
                    _state.update { it.copy(clearAsk = ClearAsk(slot.label, spool, r.movedBack, note)) }
                } catch (e: ApiError) {
                    if (e.status != NOT_FOUND) throw e
                    _state.update { it.copy(slotNote = Note(PrinterTexts.CLEAR_UPDATE_HUB, ok = false)) }
                }
            }
            _state.update { it.copy(slotBusy = null, slotBusyAction = null) }
        }
    }

    /** The printer on screen is a Bambu Lab one (its family, not the slot label); unknown until the printer is loaded. */
    private fun isBambu(): Boolean = _state.value.printer?.family == "bambu"

    /** Leaving the question is refused while the clear is being written. */
    fun cancelClear() = _state.update { if (it.clearing) it else it.copy(clearAsk = null) }

    fun confirmClear() {
        val ask = _state.value.clearAsk ?: return
        if (_state.value.clearing) return
        _state.update { it.copy(clearing = true) }
        viewModelScope.launch {
            var done = false
            guard(onError = { p -> _state.update { it.copy(slotNote = Note(p.say(), ok = false)) } }) {
                val r = backend.clearSlot(id, ask.label, dryRun = false)
                val note = PrinterTexts.clearNote(r.text, bambu = isBambu())
                val text = PrinterTexts.clearDone(ask.label, ask.spool, r.movedBack ?: ask.place, r.waitingEnded, r.printerCleared, note)
                _state.update { it.copy(slotNote = Note(text)) }
                done = true
                // the event may name the spool or the printer: both are looked in
                offerUndo(listOfNotNull(r.spool?.get("id")?.let { (it as? JsonPrimitive)?.contentOrNull }?.let { "spool:$it" }, "printer:$id"), UndoKinds.SLOT_CLEARED)
            }
            _state.update { it.copy(clearing = false, clearAsk = null) }
            if (done) refresh() // the slot now shows no spool
        }
    }

    // --- Auto (A4): Stop waiting, and the choice when two slots were loaded ---

    /** Stop waiting. A 409 `not_waiting` means it already ended: the printer is only read again. */
    fun stopWaiting() {
        if (_state.value.autoBusy || _state.value.auto == null) return
        _state.update { it.copy(autoBusy = true) }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { it.copy(slotNote = Note(p.say(), ok = false)) } }) {
                try {
                    backend.autoCancel(id)
                } catch (e: ApiError) {
                    if (e.code != NOT_WAITING) throw e
                }
            }
            _state.update { it.copy(autoBusy = false) }
            refresh() // the notice goes, or shows what the Hub has now
        }
    }

    /** The slot that got the spool, chosen at "Two slots were loaded". A 409 `nothing_to_choose` means it moved on: read again. */
    fun chooseAutoSlot(label: String) {
        if (_state.value.autoBusy || _state.value.auto?.choosing != true) return
        _state.update { it.copy(autoBusy = true, slotNote = null, slotAlso = null) }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { it.copy(slotNote = Note(p.say(), ok = false)) } }) {
                try {
                    val r = backend.autoChoose(id, label)
                    val name = _state.value.printer?.name.orEmpty()
                    _state.update { it.copy(slotNote = Note(chooseResult(r, name, label))) }
                } catch (e: ApiError) {
                    if (e.code != NOTHING_TO_CHOOSE) throw e
                }
            }
            _state.update { it.copy(autoBusy = false) }
            refresh()
        }
    }

    // --- Undo on the Hub ---

    private fun offerUndo(subjects: List<String>, kind: String) {
        if (subjects.isEmpty()) return
        _state.update { it.copy(undoOffer = UndoOffer(subjects, setOf(kind), ++offers)) }
    }

    /** The screen took the offer (it shows the toast or has nothing to show). */
    fun offerShown() = _state.update { it.copy(undoOffer = null) }

    /** The event the offer's action wrote and the Hub lets be undone; null on an older Hub or when there is none. */
    suspend fun findUndo(offer: UndoOffer): ActivityEvent? = undoFlow.find(offer)

    /** Undo on the Hub; when it is done the printer is read again (its slots changed back). */
    suspend fun undoOnHub(event: ActivityEvent): UndoOutcome {
        val outcome = undoFlow.undo(event)
        if (outcome is UndoOutcome.Done) {
            _state.update { it.copy(slotNote = null, slotAlso = null) }
            refresh()
        }
        return outcome
    }

    // --- Filament used: by month and as CSV ---

    /** Switches "Filament used" between the last 7 days and the months; the months are read the first time. */
    fun showMonths(on: Boolean) {
        _state.update { it.copy(monthsOn = on) }
        if (on && _state.value.months == null && !_state.value.monthsBusy) loadMonths()
    }

    /** Reads the months again (Try again). */
    fun loadMonths() {
        if (_state.value.monthsBusy) return
        _state.update { it.copy(monthsBusy = true, monthsProblem = null) }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { it.copy(monthsProblem = p.say()) } }) {
                val rows = backend.usageByMonth(id)
                _state.update { it.copy(months = rows, monthsOlderHub = rows == null) }
            }
            _state.update { it.copy(monthsBusy = false) }
        }
    }

    /** Downloads this printer's filament used as CSV into [target]; the screen then opens the share sheet on [csvFile]. */
    fun downloadUsageCsv(target: File) {
        if (_state.value.csvBusy) return
        _state.update { it.copy(csvBusy = true, csvProblem = null, csvFile = null) }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { it.copy(csvProblem = p.say()) } }) {
                try {
                    backend.exportCsv("usage", target, printer = id)
                    _state.update { it.copy(csvFile = target) }
                } catch (e: ApiError) {
                    when {
                        e.status == NOT_FOUND -> _state.update { it.copy(csvProblem = Say.Words(R.string.history_csv_update_hub)) }
                        e.code == "storage" -> _state.update { it.copy(csvProblem = Say.Words(R.string.history_csv_not_saved)) }
                        else -> throw e
                    }
                }
            }
            _state.update { it.copy(csvBusy = false) }
        }
    }

    /** The screen opened the share sheet (or could not): the file is not offered again; [problem] says why not, if it did not open. */
    fun csvShown(problem: Say?) = _state.update { it.copy(csvFile = null, csvProblem = problem) }

    private fun send(action: String) {
        if (_state.value.commandBusy) return
        _state.update { it.copy(commandBusy = true, commandNote = null) }
        viewModelScope.launch {
            guard(onError = { p -> _state.update { it.copy(commandNote = Note(p.say(), ok = false)) } }) {
                val r = backend.command(id, action)
                _state.update { it.copy(commandNote = describe(action, r)) }
            }
            _state.update { it.copy(commandBusy = false) }
        }
    }

    private enum class PollOutcome { Ok, Retry, Stop }

    private suspend fun guard(onError: (Problem) -> Unit, block: suspend () -> Unit): Boolean =
        guardOutcome(onError, block) != PollOutcome.Stop

    private suspend fun guardOutcome(onError: (Problem) -> Unit, block: suspend () -> Unit): PollOutcome {
        try {
            block()
            if (_state.value.unauthorized || _state.value.mismatch != null) clearHubNotice()
            onHubOk()
            return PollOutcome.Ok
        } catch (e: CancellationException) {
            throw e
        } catch (e: FingerprintMismatch) {
            _state.update { it.copy(mismatch = e.expected to e.actual) }
            stop()
            return PollOutcome.Stop
        } catch (e: ApiError) {
            if (e.code == "unauthorized") {
                _state.update { it.copy(unauthorized = true) }
                stop()
                return PollOutcome.Stop
            }
            onError(printerProblem(e))
            return PollOutcome.Retry
        } catch (e: Exception) {
            onError(UNREADABLE)
            return PollOutcome.Retry
        }
    }

    companion object {
        private const val MAX_BACKOFF_MS = 30_000L
        private const val NOT_FOUND = 404
        private const val NOT_WAITING = "not_waiting"
        private const val NOTHING_TO_CHOOSE = "nothing_to_choose"
        private const val AUTO_NOT_POSSIBLE = "auto_not_possible"

        /** The answer of a named load into [label], as the line the printer's screen shows (the load screen's words). */
        internal fun chooseResult(r: LoadResult, printer: String, label: String): Say = when (val result = loadResult(r, printer, label)) {
            is SpoolResult.Loaded -> Say.Words(R.string.spool_result_loaded, listOf(result.printer, result.slot))
            is SpoolResult.LoadedUnconfirmed -> Say.Words(R.string.spool_load_unconfirmed)
            else -> LoadTexts.waitingIn(label)
        }

        /**
         * The server's command reply is `{ok, reply: {ok, reply: <printer's answer>}}`. A good one says what was done;
         * a refusal says what the Hub's `message` says, as sent, and until the Hub sends one "The printer said no:
         * <error>." (05-android-app 9.4); never the raw reply.
         */
        fun describe(action: String, r: CommandResult): Note {
            val outer = r.reply as? JsonObject
            val ok = (outer?.get("ok") as? JsonPrimitive)?.booleanOrNull ?: r.ok
            val answer = outer?.get("reply") as? JsonObject ?: outer
            fun text(key: String) = ((answer?.get(key) ?: outer?.get(key)) as? JsonPrimitive)?.contentOrNull?.ifBlank { null }
            if (ok) {
                val done = when (action) {
                    "pause" -> R.string.printer_result_paused
                    "resume" -> R.string.printer_result_resumed
                    "stop" -> R.string.printer_result_stopped
                    "light_on" -> R.string.printer_result_light_on
                    "light_off" -> R.string.printer_result_light_off
                    else -> R.string.status_ok
                }
                return Note(Say.Words(done))
            }
            text("message")?.let { return Note(Say.FromHub(it), ok = false) }
            val why = text("error") ?: text("reason") ?: text("result")
            return Note(
                if (why != null) Say.Words(R.string.printer_error_said_no, listOf(why)) else Say.Words(R.string.common_hub_answer_unknown),
                ok = false,
            )
        }
    }
}
