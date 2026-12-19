package com.thompsonfabco.spoolwarden.ui.spool

import androidx.compose.ui.platform.LocalContext
import com.thompsonfabco.spoolwarden.ui.printers.resolve
import com.thompsonfabco.spoolwarden.ui.storage.LocationRow
import com.thompsonfabco.spoolwarden.ui.storage.holder
import com.thompsonfabco.spoolwarden.ui.storage.rows
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.RadioButtonDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardType
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.ui.ColorSwatch
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.NeedsHubReason
import com.thompsonfabco.spoolwarden.ui.components.ScreenState
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwDialog
import com.thompsonfabco.spoolwarden.ui.components.SwDialogButton
import com.thompsonfabco.spoolwarden.ui.components.SwIcon
import com.thompsonfabco.spoolwarden.ui.components.SwIconButton
import com.thompsonfabco.spoolwarden.ui.components.SwMenu
import com.thompsonfabco.spoolwarden.ui.components.SwMenuItem
import com.thompsonfabco.spoolwarden.ui.components.SwProgress
import com.thompsonfabco.spoolwarden.ui.components.SwSheet
import com.thompsonfabco.spoolwarden.ui.components.SwSkeletonRows
import com.thompsonfabco.spoolwarden.ui.history.ActivityList
import com.thompsonfabco.spoolwarden.ui.history.showUndoable
import com.thompsonfabco.spoolwarden.ui.history.spoolResultToastText
import com.thompsonfabco.spoolwarden.ui.printers.resolve
import com.thompsonfabco.spoolwarden.ui.printers.sayText
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.launch
import kotlin.math.roundToInt

/**
 * The spool screen: who it is, what is left, the last change, the actions and the details. Update weight and
 * Move are sheets over it, Mark empty a dialog. [online] false disables the actions with the reason under the first;
 * [printersOn] false (the Feature is off on the Hub) leaves Load into a printer out.
 */
@Composable
fun SpoolScreen(
    vm: SpoolViewModel,
    onLoad: () -> Unit,
    onPairAgain: () -> Unit,
    modifier: Modifier = Modifier,
    online: Boolean = true,
    printersOn: Boolean = true,
    embedded: Boolean = false,
    /** Where the label drawing comes from (Print a label, 7.10); null: the overflow has no such item. */
    label: LabelSource? = null,
) {
    val ui by vm.state.collectAsStateWithLifecycle()
    var printing by rememberSaveable { mutableStateOf(false) }
    val space = SpoolwardenTheme.space
    val toast = LocalToast.current
    val scope = rememberCoroutineScope()
    val offer = ui.undoOffer
    val undo = stringResource(R.string.common_undo)
    val context = LocalContext.current
    val offerText = ui.result?.let { spoolResultToastText(it) }
    // an action the Hub may undo: a toast says what happened, with Undo for 10 seconds; an older Hub has no
    // Undo, so a move keeps its own (back to where it was)
    LaunchedEffect(offer) {
        if (offer == null || offerText == null) return@LaunchedEffect
        val moved = ui.moveToast
        vm.offerShown()
        vm.toastShown()
        scope.launch {
            val event = vm.findUndo(offer)
            if (event != null || moved == null) {
                toast?.showUndoable(offerText, undo, event, context, vm::undoOnHub)
            } else {
                val answer = toast?.show(offerText, if (moved.previous != null) undo else null)
                if (answer == androidx.compose.material3.SnackbarResult.ActionPerformed && moved.previous != null) vm.undoMove(moved.previous)
            }
        }
    }

    // a Return: the toast says where the spool went, with Undo through the activity
    val returned = ui.returnToast
    LaunchedEffect(returned) {
        if (returned == null) return@LaunchedEffect
        vm.returnToastShown()
        toast?.showUndoable(returned.text.resolve(context), undo, returned.event, context, vm::undoOnHub)
    }

    val scrollModifier = if (embedded) {
        modifier.fillMaxWidth().padding(space.s4)
    } else {
        modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(space.s4)
    }
    Column(
        scrollModifier,
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        Column(
            Modifier.widthIn(max = SpoolwardenTheme.sizes.columnMax).fillMaxWidth(),
            verticalArrangement = Arrangement.spacedBy(space.s4),
        ) {
            HubNoticeOf(ui.failure, onPairAgain)
            val spool = ui.spool
            // the states every Hub screen has: the progress line, the error card with Try again, offline
            ScreenState(
                loaded = spool != null,
                loading = ui.loading,
                error = ui.failure?.let { hubFailureText(it) },
                onTryAgain = vm::retry,
                offline = !online,
                loadedSecondsAgo = secondsSince(ui.loadedAt),
            ) {
                if (spool != null) {
                    Header(spool, ui.openedByTag)
                    Remaining(spool)
                    if (CheckedOutRules.offered(spool)) CheckedOutRules.homeLine(spool)?.let { line ->
                        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically) {
                            Text(sayText(line), Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium)
                            if (CheckedOutRules.canChangeHome(spool)) {
                                SwButton(stringResource(R.string.spools_change_home), vm::openHome, kind = SwButtonKind.Quiet, enabled = online && !ui.writing)
                            }
                        }
                    }
                    ui.result?.let { ResultLine(it) }
                    Actions(vm, ui, online, printersOn, onLoad, onPrint = if (label != null) ({ printing = true }) else null)
                    Details(spool)
                    ActivityList(
                        ui.activity, ui.undoing, enabled = online && !ui.writing,
                        onUndo = { event ->
                            toast?.dismiss()
                            scope.launch { vm.undoRow(event).text.resolve(context).takeIf { it.isNotBlank() }?.let { toast?.show(it) } }
                        },
                    )
                }
            }
        }
    }

    val printable = ui.spool
    if (printing && label != null && printable != null) PrintLabelSheet(printable, label) { printing = false }
    ui.weight?.let { WeightSheet(vm, it, ui.spool?.remaining, onPairAgain) }
    ui.move?.let { MoveSheet(vm, it, ui.spool?.location, onPairAgain) }
    ui.home?.let { HomeSheet(vm, it, ui.spool?.home, onPairAgain) }
    if (ui.confirmEmpty) {
        val spool = ui.spool
        SwDialog(
            title = stringResource(R.string.spool_empty_title, spool?.id.toString()),
            onClose = vm::cancelEmpty,
            confirm = SwDialogButton(
                stringResource(R.string.spool_mark_empty), vm::confirmEmpty, kind = SwButtonKind.DestructiveFilled,
                busy = ui.emptying,
            ),
            cancel = SwAction(stringResource(R.string.common_cancel), vm::cancelEmpty),
        ) {
            Text(stringResource(R.string.spool_empty_body, spool?.title.orEmpty(), spool?.id.toString()))
        }
    }
}

private const val SKELETON_ROWS = 4

@Composable
private fun Header(spool: SpoolSummary, tag: String?) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val said = stringResource(
        R.string.a11y_spool_header, spool.title, spool.id.toString(), spool.material, spool.colorHex?.removePrefix("#").orEmpty(),
    )
    Row(
        Modifier.fillMaxWidth().semantics(mergeDescendants = true) { contentDescription = said },
        horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.Top,
    ) {
        ColorSwatch(spool.colorHex, head = true)
        Column(verticalArrangement = Arrangement.spacedBy(space.s1)) {
            if (spool.brand.isNotBlank()) Text(spool.brand, style = MaterialTheme.typography.bodyMedium, color = colors.muted)
            Text(spool.name.ifBlank { spool.title }, style = MaterialTheme.typography.titleLarge)
            val line = listOfNotNull(
                stringResource(R.string.spool_title, spool.id.toString()),
                spool.material.ifBlank { null },
                spool.colorHex?.removePrefix("#")?.uppercase()?.let { "#" + it },
            ).joinToString(DOT)
            Text(monoNumbers(line), style = MaterialTheme.typography.bodySmall, color = colors.muted)
            if (tag != null) {
                Text(stringResource(R.string.spool_opened_by_tag, tag), style = MaterialTheme.typography.bodySmall, color = colors.muted)
            }
        }
    }
}

/** The weight a sealed spool was weighed at, when it differs from its full weight; null for an untouched one. */
internal fun sealedWeighedGrams(spool: SpoolSummary): Double? {
    val left = spool.remaining ?: return null
    val total = spool.total ?: return left.takeIf { it > 0 }
    return left.takeIf { kotlin.math.abs(it - total) >= WEIGHED_EPSILON }
}

/** Grams of difference under which a sealed spool's weight counts as its full weight (scale noise). */
private const val WEIGHED_EPSILON = 0.5

/** The Details row "Filament": its name (brand and name), or the id when the Hub sent no name; null when it sent no filament. */
internal fun filamentRowValue(spool: SpoolSummary): String? = spool.filamentId?.let { spool.title.ifBlank { it.toString() } }

/** What is left: the weight and the level bar; "Sealed · 1000 g" and no bar for a sealed spool; "Empty" for a used up one. */
@Composable
private fun Remaining(spool: SpoolSummary) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    when (spool.state) {
        SpoolState.Empty -> Row(horizontalArrangement = Arrangement.spacedBy(space.s2), verticalAlignment = Alignment.CenterVertically) {
            SwIcon(R.drawable.sw_st_hollow, null, tint = colors.muted)
            Text(stringResource(R.string.common_empty), style = MaterialTheme.typography.titleMedium)
        }
        SpoolState.Sealed -> Column(verticalArrangement = Arrangement.spacedBy(space.s1)) {
            Text(
                spool.total?.let { stringResource(R.string.spool_sealed_total, formatGrams(it)) } ?: stringResource(R.string.common_sealed),
                style = SpoolwardenTheme.type.number,
            )
            // the Hub keeps a weighed spool sealed: the weight it was weighed at still shows
            sealedWeighedGrams(spool)?.let {
                Text(stringResource(R.string.spool_left_grams, formatGrams(it)), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
            }
        }
        SpoolState.Opened -> {
            val left = spool.remaining ?: return
            val total = spool.total
            val percent = spool.percent
            val said = if (total != null && percent != null) {
                pluralStringResource(R.plurals.a11y_level_bar, left.roundToInt(), left.roundToInt(), formatGrams(total), percent.toString())
            } else {
                stringResource(R.string.spool_left_grams, formatGrams(left))
            }
            Column(
                Modifier.fillMaxWidth().semantics(mergeDescendants = true) { contentDescription = said },
                verticalArrangement = Arrangement.spacedBy(space.s2),
            ) {
                Row(horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.Bottom) {
                    Text(stringResource(R.string.spool_left_grams, formatGrams(left)), style = SpoolwardenTheme.type.number)
                    if (total != null) {
                        Text(
                            stringResource(R.string.spool_of_total, formatGrams(total)), style = SpoolwardenTheme.type.data,
                            color = colors.muted, modifier = Modifier.padding(bottom = space.s1),
                        )
                    }
                }
                if (percent != null) {
                    Row(horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically) {
                        Box(Modifier.weight(1f)) { SwProgress(percent / PERCENT_FULL) }
                        Text(
                            stringResource(R.string.spool_left_percent, percent.toString()), style = SpoolwardenTheme.type.dataSmall,
                            color = colors.muted,
                        )
                    }
                }
            }
        }
    }
}

private const val PERCENT_FULL = 100f

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun Actions(
    vm: SpoolViewModel, ui: SpoolUi, online: Boolean, printersOn: Boolean, onLoad: () -> Unit, onPrint: (() -> Unit)? = null,
) {
    val space = SpoolwardenTheme.space
    val enabled = online && !ui.writing
    val notEmpty = ui.spool?.state != SpoolState.Empty
    var menu by remember { mutableStateOf(false) }
    Column(verticalArrangement = Arrangement.spacedBy(space.s2)) {
        SwButton(
            stringResource(R.string.spool_update_weight), vm::openWeight, Modifier.fillMaxWidth(),
            kind = SwButtonKind.Main, enabled = enabled && notEmpty,
        )
        if (!online) NeedsHubReason()
        FlowRow(horizontalArrangement = Arrangement.spacedBy(space.s2), verticalArrangement = Arrangement.spacedBy(space.s2)) {
            if (printersOn) SwButton(stringResource(R.string.spool_load), onLoad, enabled = enabled && notEmpty)
            SwButton(stringResource(R.string.spool_move), vm::openMove, enabled = enabled)
            // checked out: back to its home, asking nothing; Home can be changed
            ui.spool?.takeIf { CheckedOutRules.offered(it) && CheckedOutRules.canReturn(it) }?.let {
                val returnLabel = it.home?.takeIf { h -> h.isNotBlank() }?.let { h -> stringResource(R.string.spools_return_to, h) }
                    ?: stringResource(R.string.spools_return)
                SwButton(returnLabel, vm::returnToHome, enabled = enabled, busy = ui.returning)
            }
            Box {
                SwIconButton(R.drawable.sw_ic_more, stringResource(R.string.common_more_actions), { menu = true })
                SwMenu(menu, { menu = false }) {
                    if (onPrint != null) SwMenuItem(stringResource(R.string.spools_print_label), { menu = false; onPrint() }, enabled = online)
                    SwMenuItem(
                        stringResource(R.string.spool_mark_empty), { menu = false; vm.askMarkEmpty() },
                        enabled = enabled && ui.spool?.state != SpoolState.Empty,
                    )
                    SwMenuItem(stringResource(R.string.common_refresh), { menu = false; vm.refresh() }, enabled = online)
                }
            }
        }
    }
}

/** The Details panel: a field row for every value the Hub sent; a missing one is left out. */
@Composable
private fun Details(spool: SpoolSummary) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val rows = buildList {
        spool.location?.let { add(stringResource(R.string.common_field_location) to it) }
        add(stringResource(R.string.spool_field_tag) to (spool.tag ?: stringResource(R.string.common_none)))
        add(
            stringResource(R.string.common_field_state) to stringResource(
                when (spool.state) {
                    SpoolState.Sealed -> R.string.common_sealed
                    SpoolState.Opened -> R.string.spool_state_opened
                    SpoolState.Empty -> R.string.common_empty
                },
            ),
        )
        filamentRowValue(spool)?.let { add(stringResource(R.string.recent_col_filament) to it) }
        spool.emptyWeight?.let { add(stringResource(R.string.common_field_empty_spool_weight) to stringResource(R.string.common_grams, formatGrams(it))) }
        spool.lot?.let { add(stringResource(R.string.common_field_lot) to it) }
    }
    Column(verticalArrangement = Arrangement.spacedBy(space.s2)) {
        Text(
            stringResource(R.string.common_details), Modifier.semantics { heading() },
            style = MaterialTheme.typography.titleSmall, color = colors.muted,
        )
        SpoolPanel {
            rows.forEachIndexed { i, (label, value) ->
                if (i > 0) HorizontalDivider(color = colors.border, thickness = SpoolwardenTheme.sizes.hairline)
                Row(
                    Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).semantics(mergeDescendants = true) {},
                    horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text(label, Modifier.widthIn(min = SpoolwardenTheme.sizes.labelCol), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
                    Text(monoNumbers(value), Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium)
                }
            }
        }
    }
}

// The Hub uses bad_request for several weight errors. Translate only its full below-tare sentence.
private val belowTareMessage = Regex(
    """gross ([0-9]+(?:\.[0-9]+)?) g is below the spool tare ([0-9]+(?:\.[0-9]+)?) g - check the weight""",
)

/** Update weight: type what the scale shows, see what the Hub makes of it, then save. */
@Composable
private fun WeightSheet(vm: SpoolViewModel, w: WeightUi, now: Double?, onPairAgain: () -> Unit) {
    val space = SpoolwardenTheme.space
    val focus = remember { FocusRequester() }
    LaunchedEffect(Unit) { runCatching { focus.requestFocus() } }
    SwSheet(
        onDismiss = vm::closeWeight,
        // a save in flight is waited for; typed weight: Back, the scrim and a swipe ask first (2.5 rule 1)
        gesturesEnabled = !w.saving,
        onBlockedDismiss = if (w.dirty) vm::askLeaveWeight else null,
    ) {
        Column(Modifier.fillMaxWidth().padding(horizontal = space.s4).padding(bottom = space.s4), verticalArrangement = Arrangement.spacedBy(space.s3)) {
            Text(stringResource(R.string.spool_update_weight), Modifier.semantics { heading() }, style = MaterialTheme.typography.titleMedium)
            OutlinedTextField(
                value = w.text,
                onValueChange = vm::setWeight,
                enabled = !w.saving,
                label = { Text(stringResource(R.string.common_field_weight_with_spool)) },
                isError = w.invalid,
                supportingText = {
                    Text(stringResource(if (w.invalid) R.string.common_error_grams else R.string.spool_weight_hint))
                },
                singleLine = true,
                textStyle = SpoolwardenTheme.type.data,
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal),
                modifier = Modifier.fillMaxWidth().focusRequester(focus),
            )
            if (w.previewing) SwProgress(null)
            w.preview?.takeIf { w.previewOf == w.text }?.let { p ->
                Text(
                    monoNumbers(
                        stringResource(
                            R.string.spool_weight_preview, p.becomes?.let { formatGrams(it) } ?: stringResource(R.string.common_unknown),
                            (p.now ?: now)?.let { formatGrams(it) } ?: stringResource(R.string.common_unknown),
                        ),
                    ),
                    Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = MaterialTheme.typography.bodyMedium,
                )
            }
            w.failure?.let { failure ->
                val weights = (failure as? HubFailure.Message)?.let { belowTareMessage.matchEntire(it.text) }
                val notice = if (weights == null) failure else HubFailure.Message(
                    stringResource(R.string.spool_weight_below_tare, weights.groupValues[1], weights.groupValues[2]),
                )
                HubFailureNotice(notice, onPairAgain, onTryAgain = vm::retryWeight)
            }
            if (!w.canSave && !w.saving && !w.invalid && w.failure == null) {
                Text(stringResource(R.string.spool_weight_need_preview), style = MaterialTheme.typography.bodySmall, color = SpoolwardenTheme.colors.muted)
            }
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(space.s2, Alignment.End)) {
                SwButton(
                    stringResource(R.string.common_cancel), vm::askLeaveWeight,
                    kind = SwButtonKind.Quiet, enabled = !w.saving,
                )
                SwButton(
                    stringResource(if (w.saving) R.string.common_saving else R.string.spool_weight_save), vm::saveWeight,
                    kind = SwButtonKind.Main, enabled = w.canSave, busy = w.saving,
                )
            }
        }
    }
    if (w.leaving) {
        SwDialog(
            title = stringResource(R.string.common_leave_title),
            onClose = vm::stayWeight,
            confirm = SwDialogButton(
                stringResource(R.string.common_leave_without_saving),
                onClick = vm::closeWeight,
                kind = SwButtonKind.DestructiveFilled,
                enabled = !w.saving,
            ),
            cancel = SwAction(stringResource(R.string.common_stay), vm::stayWeight),
        ) {
            Text(stringResource(R.string.common_leave_body, stringResource(R.string.spool_weight_thing)))
        }
    }
}

/** Move to: the Hub's locations as radio rows; a tap saves at once. */
@Composable
private fun MoveSheet(vm: SpoolViewModel, m: MoveUi, current: String?, onPairAgain: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    SwSheet(onDismiss = vm::closeMove, gesturesEnabled = m.movingTo == null) {
        Column(Modifier.fillMaxWidth().padding(horizontal = space.s4).padding(bottom = space.s4), verticalArrangement = Arrangement.spacedBy(space.s2)) {
            Text(stringResource(R.string.spool_move_title), Modifier.semantics { heading() }, style = MaterialTheme.typography.titleMedium)
            if (m.movingTo != null) SwProgress(null)
            m.failure?.let { HubFailureNotice(it, onPairAgain, onTryAgain = vm::retryMove) }
            val locations = m.locations
            when {
                locations == null -> if (m.failure == null) SwSkeletonRows(SKELETON_ROWS)
                locations.isEmpty() -> Text(stringResource(R.string.spool_move_none), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
                else -> Column(Modifier.weight(1f, fill = false).verticalScroll(rememberScrollState())) {
                    val rows = m.storage?.rows() ?: locations.map { LocationRow(it, null, false) }
                    val holder = rows.holder(current)
                    rows.forEach { row ->
                        val name = row.name
                        val here = row === holder
                        Row(
                            Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row)
                                .selectable(selected = here, enabled = m.movingTo == null, role = Role.RadioButton) { vm.move(if (here && current != null) current else name) },
                            horizontalArrangement = Arrangement.spacedBy(space.s2), verticalAlignment = Alignment.CenterVertically,
                        ) {
                            RadioButton(
                                selected = here, onClick = null,
                                colors = RadioButtonDefaults.colors(selectedColor = colors.accentText, unselectedColor = colors.borderStrong),
                            )
                            Column(Modifier.weight(1f).padding(vertical = space.s2)) {
                                Text(name, style = MaterialTheme.typography.bodyLarge)
                                val lines = row.moveLines(here, moving = m.movingTo == name)
                                if (lines.isNotEmpty()) {
                                    val context = LocalContext.current
                                    Text(lines.joinToString(" · ") { it.resolve(context) }, style = MaterialTheme.typography.bodySmall, color = colors.muted)
                                }
                            }
                        }
                    }
                }
            }
            SwButton(stringResource(R.string.common_cancel), vm::closeMove, Modifier.fillMaxWidth(), kind = SwButtonKind.Quiet, enabled = m.movingTo == null)
        }
    }
}

/** Home: the storage locations as radio rows; a tap saves at once, and a refusal shows in its own words. */
@Composable
private fun HomeSheet(vm: SpoolViewModel, h: HomeUi, current: String?, onPairAgain: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    SwSheet(onDismiss = vm::closeHome, gesturesEnabled = h.savingTo == null) {
        Column(Modifier.fillMaxWidth().padding(horizontal = space.s4).padding(bottom = space.s4), verticalArrangement = Arrangement.spacedBy(space.s2)) {
            Text(stringResource(R.string.spools_home_title), Modifier.semantics { heading() }, style = MaterialTheme.typography.titleMedium)
            if (h.savingTo != null) SwProgress(null)
            h.failure?.let { HubFailureNotice(it, onPairAgain, onTryAgain = vm::retryHome) }
            val locations = h.locations
            when {
                locations == null -> if (h.failure == null) SwSkeletonRows(SKELETON_ROWS)
                locations.isEmpty() -> Text(stringResource(R.string.spool_move_none), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
                else -> Column(Modifier.weight(1f, fill = false).verticalScroll(rememberScrollState())) {
                    val rows = h.storage?.rows() ?: locations.map { LocationRow(it, null, false) }
                    rows.forEach { row ->
                        val name = row.name
                        Row(
                            Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row)
                                .selectable(selected = name == current, enabled = h.savingTo == null, role = Role.RadioButton) { vm.setHome(name) },
                            horizontalArrangement = Arrangement.spacedBy(space.s2), verticalAlignment = Alignment.CenterVertically,
                        ) {
                            RadioButton(
                                selected = name == current, onClick = null,
                                colors = RadioButtonDefaults.colors(selectedColor = colors.accentText, unselectedColor = colors.borderStrong),
                            )
                            Column(Modifier.weight(1f).padding(vertical = space.s2)) {
                                Text(name, style = MaterialTheme.typography.bodyLarge)
                                val lines = row.moveLines(name == current, moving = h.savingTo == name)
                                if (lines.isNotEmpty()) {
                                    val context = LocalContext.current
                                    Text(lines.joinToString(" · ") { it.resolve(context) }, style = MaterialTheme.typography.bodySmall, color = colors.muted)
                                }
                            }
                        }
                    }
                }
            }
            SwButton(stringResource(R.string.common_cancel), vm::closeHome, Modifier.fillMaxWidth(), kind = SwButtonKind.Quiet, enabled = h.savingTo == null)
        }
    }
}
