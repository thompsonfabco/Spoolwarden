package com.thompsonfabco.spoolwarden.ui.inventory

import androidx.compose.foundation.layout.Arrangement
import android.text.format.Formatter
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.FieldDef
import com.thompsonfabco.spoolwarden.net.FieldEntity
import com.thompsonfabco.spoolwarden.net.FieldTypes
import com.thompsonfabco.spoolwarden.net.InventoryState
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.ScreenState
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwDialog
import com.thompsonfabco.spoolwarden.ui.components.SwDialogButton
import com.thompsonfabco.spoolwarden.ui.hub.hubTime
import com.thompsonfabco.spoolwarden.ui.settings.FieldRow
import com.thompsonfabco.spoolwarden.ui.settings.GroupTitle
import com.thompsonfabco.spoolwarden.ui.settings.SettingsPanel
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme

/** The words of an [InventoryNote]; null for [InventoryNote.Said] (that one is a toast). */
@Composable
private fun noteText(note: InventoryNote): String? = when (note) {
    is InventoryNote.Said, is InventoryNote.Console -> null
    is InventoryNote.Words -> stringResource(note.text)
    is InventoryNote.Hub -> note.text
    is InventoryNote.InUse -> note.usedBy?.let { stringResource(R.string.inventory_in_use_count, it) } ?: stringResource(R.string.inventory_in_use)
    InventoryNote.NotOnHub -> stringResource(R.string.inventory_not_on_hub)
    InventoryNote.SavedRefreshFailed -> stringResource(R.string.inventory_saved_refresh_failed)
    is InventoryNote.Failed -> note.message ?: stringResource(R.string.common_offline_text)
}

/** Shows a note: a success is toasted once, any other note stays as a notice under the control. */
@Composable
internal fun NoteView(note: InventoryNote?, onShown: () -> Unit, handOffFor: HandOffFor) {
    if (note == null) return
    val toast = LocalToast.current
    val links = LocalUriHandler.current
    if (note is InventoryNote.Console) {
        // 403: a device token may not do this; the console does (open its page, or name where it is off the home network)
        when (val cell = handOffFor(note.key)) {
            is HandOff.Open -> NoticeCard(
                NoticeKind.Info, stringResource(R.string.inventory_admin_only),
                actions = listOf(SwAction(stringResource(R.string.inventory_console_open)) { runCatching { links.openUri(cell.url) } }),
            )
            is HandOff.OffHome -> NoticeCard(NoticeKind.Info, stringResource(R.string.handoff_off_home, cell.address))
            HandOff.Hidden -> NoticeCard(NoticeKind.Info, stringResource(R.string.inventory_admin_only))
        }
        return
    }
    val said = (note as? InventoryNote.Said)?.let { stringResource(it.text) }
    LaunchedEffect(note) {
        if (said != null) {
            toast?.show(said)
            onShown()
        }
    }
    noteText(note)?.let { NoticeCard(NoticeKind.Bad, it) }
}

@Composable
private fun Page(content: @Composable () -> Unit) {
    val space = SpoolwardenTheme.space
    Box(Modifier.fillMaxSize(), contentAlignment = Alignment.TopCenter) {
        Column(
            Modifier.widthIn(max = SpoolwardenTheme.sizes.columnMax).fillMaxWidth().verticalScroll(rememberScrollState()).padding(space.s4),
            verticalArrangement = Arrangement.spacedBy(space.s3),
        ) { content() }
    }
}

/** The console hand-off of a 403 note: the screen's key (null: the console's start page) to the cell to show. */
internal typealias HandOffFor = (String?) -> HandOff

/** The first-run card: Add your first spool and Try with sample data. */
@Composable
internal fun FirstRunCard(
    ui: InventoryUi,
    onAdd: () -> Unit,
    onSample: () -> Unit,
    modifier: Modifier = Modifier,
    /** Where the card's own notes (a refused sample start) are shown; empty: nowhere (the screen shows them itself). */
    note: @Composable () -> Unit = {},
) {
    val state = ui.state
    if (!firstRunShown(state)) return
    SettingsPanel(modifier) {
        GroupTitle(stringResource(R.string.inventory_first_title))
        Text(stringResource(R.string.inventory_first_text), style = MaterialTheme.typography.bodyMedium)
        SwButton(stringResource(R.string.inventory_first_add), onAdd, Modifier.fillMaxWidth(), kind = SwButtonKind.Main)
        SwButton(stringResource(R.string.inventory_sample), onSample, Modifier.fillMaxWidth(), enabled = !ui.busy, busy = ui.busy)
        note()
    }
}

/** One hand-off cell: the button that opens the console page, the off-home text, or nothing for a Hub without the screen. */
@Composable
private fun HandOffButton(row: HandOffRow, ui: InventoryUi, lan: String?) {
    val hub = ui.hub
    val console = ui.state?.console?.takeIf { it.hashes.isNotEmpty() } ?: hub?.console ?: return
    val links = LocalUriHandler.current
    when (val cell = handOff(row.key, console, hub?.hubPage, lan, hub?.name.orEmpty())) {
        HandOff.Hidden -> Unit
        is HandOff.Open -> SwButton(
            stringResource(row.label), { runCatching { links.openUri(cell.url) } }, Modifier.fillMaxWidth(),
            kind = SwButtonKind.Plain,
        )
        is HandOff.OffHome -> Column {
            Text(stringResource(row.label), style = MaterialTheme.typography.labelLarge)
            Text(stringResource(R.string.handoff_off_home, cell.address), style = MaterialTheme.typography.bodyMedium, color = SpoolwardenTheme.colors.muted)
        }
    }
}

/**
 * The inventory screen: the first-run card, the unfinished-update card, the import report, printers pending and old
 * data (all read-only), the currency, the links to field definitions and vendors, and the hand-offs to the Hub console.
 * A Hub older than 0.8.0 shows one sentence and nothing else.
 */
@Composable
internal fun InventoryScreen(
    ui: InventoryUi,
    online: Boolean,
    lan: String?,
    onTryAgain: () -> Unit,
    onAddSpool: () -> Unit,
    onSample: () -> Unit,
    onSaveCurrency: (String) -> Unit,
    onNoteShown: () -> Unit,
    onFields: () -> Unit,
    onVendors: () -> Unit,
    handOffFor: HandOffFor,
) {
    Page {
        if (ui.unavailable) {
            Text(stringResource(R.string.inventory_unavailable), style = MaterialTheme.typography.bodyLarge)
            return@Page
        }
        ScreenState(
            loaded = ui.state != null, loading = ui.loading,
            error = if (ui.failed && online) ui.message ?: stringResource(R.string.common_offline_text) else null,
            onTryAgain = onTryAgain, offline = !online,
        ) {
            val state = ui.state ?: return@ScreenState
            FirstRunCard(ui, onAddSpool, onSample)
            state.failClosed?.let { f ->
                SettingsPanel {
                    GroupTitle(stringResource(R.string.inventory_update_title))
                    Text(f.text, style = MaterialTheme.typography.bodyMedium)
                    f.fix?.let { FieldRow(stringResource(R.string.inventory_update_fix), it, mono = true, selectable = true) }
                }
            }
            ReportPanel(state)
            if (state.printersPending.isNotEmpty()) {
                SettingsPanel {
                    GroupTitle(stringResource(R.string.inventory_pending_title))
                    Text(stringResource(R.string.inventory_pending_text), style = MaterialTheme.typography.bodyMedium)
                    state.printersPending.forEach { p ->
                        FieldRow(p.name.ifBlank { p.printerId }, listOfNotNull(p.server, p.reason).joinToString(" · "))
                    }
                }
            }
            if (state.oldData.isNotEmpty()) {
                SettingsPanel {
                    GroupTitle(stringResource(R.string.inventory_old_title))
                    Text(stringResource(R.string.inventory_old_text), style = MaterialTheme.typography.bodyMedium)
                    val context = LocalContext.current
                    state.oldData.forEach { d ->
                        FieldRow(d.name, listOfNotNull(d.kind, d.date?.let { hubTime(it) ?: it }, d.size?.let { Formatter.formatShortFileSize(context, it) }).joinToString(" · "))
                    }
                }
            }
            ui.currency?.let { CurrencyPanel(it, ui.busy, onSaveCurrency) }
            NoteView(ui.note, onNoteShown, handOffFor)
            SwButton(stringResource(R.string.inventory_fields_title), onFields, Modifier.fillMaxWidth())
            SwButton(stringResource(R.string.inventory_vendors_title), onVendors, Modifier.fillMaxWidth())
            HandOffPanel(ui, lan)
        }
    }
}

@Composable
private fun ReportPanel(state: InventoryState) {
    val report = state.report ?: return
    SettingsPanel {
        GroupTitle(stringResource(R.string.inventory_report_title))
        val kind = reportKindText(report.kind)?.let { stringResource(it) } ?: report.kind
        if (kind.isNotBlank()) FieldRow(stringResource(R.string.inventory_report_source), kind)
        report.finished?.let { FieldRow(stringResource(R.string.inventory_report_finished), hubTime(it) ?: it) }
        report.counts.vendors?.let { FieldRow(stringResource(R.string.inventory_report_vendors), it.toString()) }
        report.counts.filaments?.let { FieldRow(stringResource(R.string.inventory_report_filaments), it.toString()) }
        report.counts.spools?.let { FieldRow(stringResource(R.string.inventory_report_spools), it.toString()) }
        report.difference?.let { FieldRow(stringResource(R.string.inventory_report_difference), it) }
        if (report.flagged > 0) Text(stringResource(R.string.inventory_report_flagged, report.flagged), style = MaterialTheme.typography.bodyMedium)
        report.notes.forEach { Text(it, style = MaterialTheme.typography.bodySmall, color = SpoolwardenTheme.colors.muted) }
    }
}

@Composable
private fun CurrencyPanel(current: String, busy: Boolean, onSave: (String) -> Unit) {
    var code by rememberSaveable(current) { mutableStateOf(current) }
    SettingsPanel {
        GroupTitle(stringResource(R.string.inventory_currency_title))
        OutlinedTextField(
            value = code, onValueChange = { code = it.take(MAX_CURRENCY) }, singleLine = true, enabled = !busy,
            label = { Text(stringResource(R.string.inventory_currency_label)) },
            supportingText = { Text(stringResource(R.string.inventory_currency_help)) },
            modifier = Modifier.fillMaxWidth(),
        )
        SwButton(
            stringResource(R.string.inventory_currency_save), { onSave(code) }, Modifier.fillMaxWidth(),
            enabled = code.isNotBlank() && code.trim().uppercase() != current, busy = busy,
        )
    }
}

@Composable
private fun HandOffPanel(ui: InventoryUi, lan: String?) {
    val hub = ui.hub
    val console = ui.state?.console?.takeIf { it.hashes.isNotEmpty() } ?: hub?.console ?: return
    // rows whose screen the Hub does not name are left out; no row at all leaves no panel
    val shown = HandOffRow.entries.filter { handOff(it.key, console, hub?.hubPage, lan, hub?.name.orEmpty()) != HandOff.Hidden }
    if (shown.isEmpty()) return
    SettingsPanel {
        GroupTitle(stringResource(R.string.inventory_handoff_title))
        Text(stringResource(R.string.inventory_handoff_text), style = MaterialTheme.typography.bodyMedium)
        shown.forEach { HandOffButton(it, ui, lan) }
    }
}

/** Field definitions of spools, filaments and vendors: list, add, rename, reorder. A type change is the Hub's refusal. */
@Composable
internal fun FieldsScreen(ui: FieldsUi, onTryAgain: () -> Unit, onSave: FieldSave, onMove: (String, String, Int) -> Unit, onNoteShown: () -> Unit, handOffFor: HandOffFor) {
    Page {
        if (ui.missing) {
            Text(stringResource(R.string.inventory_unavailable), style = MaterialTheme.typography.bodyLarge)
            return@Page
        }
        ScreenState(
            loaded = ui.loaded, loading = !ui.loaded && !ui.failed,
            error = if (ui.failed) ui.message ?: stringResource(R.string.common_offline_text) else null, onTryAgain = onTryAgain,
        ) {
            if (ui.note == InventoryNote.SavedRefreshFailed) {
                NoticeCard(
                    NoticeKind.Info, stringResource(R.string.inventory_saved_refresh_failed),
                    actions = listOf(SwAction(stringResource(R.string.common_refresh)) { onTryAgain() }),
                )
            } else FieldEntity.ALL.forEach { entity ->
                val title = when (entity) {
                    FieldEntity.SPOOL -> R.string.inventory_field_spool
                    FieldEntity.FILAMENT -> R.string.inventory_field_filament
                    else -> R.string.inventory_field_vendor
                }
                val list = ui.fields[entity].orEmpty()
                SettingsPanel {
                    GroupTitle(stringResource(title))
                    if (list.isEmpty()) Text(stringResource(R.string.inventory_fields_empty), style = MaterialTheme.typography.bodyMedium)
                    list.forEachIndexed { i, f -> FieldLine(entity, f, i, list.size, ui.busy, onSave, onMove) }
                    AddField(entity, ui.busy, onSave)
                }
            }
            if (ui.note != InventoryNote.SavedRefreshFailed) NoteView(ui.note, onNoteShown, handOffFor)
        }
    }
}

@Composable
private fun FieldLine(entity: String, f: FieldDef, index: Int, size: Int, busy: Boolean, onSave: FieldSave, onMove: (String, String, Int) -> Unit) {
    var name by rememberSaveable(entity, f.key, f.name) { mutableStateOf(f.name) }
    val up = stringResource(R.string.inventory_field_up, f.name)
    val down = stringResource(R.string.inventory_field_down, f.name)
    Column(verticalArrangement = Arrangement.spacedBy(SpoolwardenTheme.space.s1)) {
        OutlinedTextField(
            value = name, onValueChange = { name = it }, singleLine = true, enabled = !busy, modifier = Modifier.fillMaxWidth(),
            label = { Text(stringResource(R.string.inventory_field_name)) },
            supportingText = { Text(stringResource(R.string.inventory_field_type, fieldTypeText(f.fieldType)) + " · " + f.key) },
        )
        androidx.compose.foundation.layout.Row(horizontalArrangement = Arrangement.spacedBy(SpoolwardenTheme.space.s2)) {
            SwButton(stringResource(R.string.inventory_field_save), { onSave(entity, f.key, name, null, emptyList()) }, enabled = !busy && name.isNotBlank() && name != f.name)
            SwButton("↑", { onMove(entity, f.key, -1) }, Modifier.semantics { contentDescription = up }, kind = SwButtonKind.Quiet, enabled = !busy && index > 0)
            SwButton("↓", { onMove(entity, f.key, 1) }, Modifier.semantics { contentDescription = down }, kind = SwButtonKind.Quiet, enabled = !busy && index < size - 1)
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun AddField(entity: String, busy: Boolean, onSave: FieldSave) {
    var key by rememberSaveable(entity) { mutableStateOf("") }
    var name by rememberSaveable(entity, 1) { mutableStateOf("") }
    var type by rememberSaveable(entity, 2) { mutableStateOf(FieldTypes.ALL.first()) }
    var choices by rememberSaveable(entity, 3) { mutableStateOf("") }
    GroupTitle(stringResource(R.string.inventory_field_add))
    OutlinedTextField(
        value = key, onValueChange = { key = it }, singleLine = true, enabled = !busy, modifier = Modifier.fillMaxWidth(),
        label = { Text(stringResource(R.string.inventory_field_key)) },
    )
    OutlinedTextField(
        value = name, onValueChange = { name = it }, singleLine = true, enabled = !busy, modifier = Modifier.fillMaxWidth(),
        label = { Text(stringResource(R.string.inventory_field_name)) },
    )
    Text(stringResource(R.string.inventory_field_type_label), style = MaterialTheme.typography.labelLarge)
    FlowRow(horizontalArrangement = Arrangement.spacedBy(SpoolwardenTheme.space.s2)) {
        FieldTypes.ALL.forEach { t ->
            SwButton(
                fieldTypeText(t), { type = t }, kind = if (t == type) SwButtonKind.Main else SwButtonKind.Plain, enabled = !busy,
            )
        }
    }
    if (type == FieldTypes.CHOICE) {
        OutlinedTextField(
            value = choices, onValueChange = { choices = it }, enabled = !busy, modifier = Modifier.fillMaxWidth(),
            label = { Text(stringResource(R.string.inventory_field_choices)) },
        )
    }
    val options = choices.split(',').map { it.trim() }.filter { it.isNotEmpty() }
    SwButton(
        stringResource(R.string.inventory_field_save), { onSave(entity, key, name, type, options); key = ""; name = ""; choices = "" },
        Modifier.fillMaxWidth(), enabled = !busy && key.isNotBlank() && name.isNotBlank() && (type != FieldTypes.CHOICE || options.isNotEmpty()),
    )
}

/** Vendors (rename, delete when unused) and filaments (delete when unused). The Hub says "in use"; the app never guesses. */
@Composable
internal fun VendorsScreen(
    ui: VendorsUi,
    onTryAgain: () -> Unit,
    onRename: (Int, String) -> Unit,
    onDeleteVendor: (Int) -> Unit,
    onDeleteFilament: (Int) -> Unit,
    onNoteShown: () -> Unit,
    handOffFor: HandOffFor,
) {
    var askVendor by remember { mutableStateOf<Pair<Int, String>?>(null) }
    var askFilament by remember { mutableStateOf<Pair<Int, String>?>(null) }
    Page {
        ScreenState(
            loaded = ui.loaded, loading = !ui.loaded && !ui.failed,
            error = if (ui.failed) ui.message ?: stringResource(R.string.common_offline_text) else null, onTryAgain = onTryAgain,
        ) {
            if (ui.missing) NoticeCard(NoticeKind.Info, stringResource(R.string.inventory_not_on_hub))
            SettingsPanel {
                GroupTitle(stringResource(R.string.inventory_vendors_section))
                if (ui.vendors.isEmpty()) Text(stringResource(R.string.inventory_vendors_empty), style = MaterialTheme.typography.bodyMedium)
                ui.vendors.forEach { v ->
                    val id = v.id ?: return@forEach
                    var name by rememberSaveable(id, v.name) { mutableStateOf(v.name) }
                    OutlinedTextField(
                        value = name, onValueChange = { name = it }, singleLine = true, enabled = !ui.busy && !ui.missing,
                        label = { Text(stringResource(R.string.inventory_vendor_name)) }, modifier = Modifier.fillMaxWidth(),
                    )
                    if (!ui.missing) androidx.compose.foundation.layout.Row(horizontalArrangement = Arrangement.spacedBy(SpoolwardenTheme.space.s2)) {
                        SwButton(stringResource(R.string.inventory_vendor_save), { onRename(id, name) }, enabled = !ui.busy && name.isNotBlank() && name != v.name)
                        SwButton(stringResource(R.string.inventory_delete), { askVendor = id to v.name }, kind = SwButtonKind.Destructive, enabled = !ui.busy)
                    }
                }
            }
            SettingsPanel {
                GroupTitle(stringResource(R.string.inventory_filaments_section))
                if (ui.filaments.isEmpty()) Text(stringResource(R.string.inventory_vendors_empty), style = MaterialTheme.typography.bodyMedium)
                ui.filaments.forEach { f ->
                    val id = f.id ?: return@forEach
                    val label = listOfNotNull(f.vendor.ifBlank { null }, f.name, f.material).joinToString(" ")
                    FieldRow(label, "")
                    if (!ui.missing) SwButton(stringResource(R.string.inventory_delete), { askFilament = id to label }, kind = SwButtonKind.Destructive, enabled = !ui.busy)
                }
            }
            NoteView(ui.note, onNoteShown, handOffFor)
        }
    }
    askVendor?.let { (id, name) ->
        DeleteDialog(R.string.inventory_delete_vendor_title, name, { askVendor = null }) { onDeleteVendor(id); askVendor = null }
    }
    askFilament?.let { (id, name) ->
        DeleteDialog(R.string.inventory_delete_filament_title, name, { askFilament = null }) { onDeleteFilament(id); askFilament = null }
    }
}

@Composable
private fun DeleteDialog(title: Int, name: String, onClose: () -> Unit, onConfirm: () -> Unit) {
    SwDialog(
        title = stringResource(title), onClose = onClose,
        confirm = SwDialogButton(stringResource(R.string.inventory_delete), onConfirm, kind = SwButtonKind.DestructiveFilled),
        cancel = SwAction(stringResource(R.string.common_cancel), onClose),
    ) {
        Text(name, style = MaterialTheme.typography.titleSmall)
        Text(stringResource(R.string.inventory_delete_body), style = MaterialTheme.typography.bodyMedium)
    }
}

/** What the add and rename calls of the fields screen take: entity, key, name, type (null: rename), choices. */
internal typealias FieldSave = (String, String, String, String?, List<String>) -> Unit

/** The catalogue text of a field type, or the Hub's own word for a type this app does not know. */
@Composable
private fun fieldTypeText(type: String): String = FieldTypes.LABELS[type]?.let { stringResource(it) } ?: type

private const val MAX_CURRENCY = 8 // longest currency code the box takes
