package com.thompsonfabco.spoolwarden.ui.printers.components

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.net.PrinterSummary
import com.thompsonfabco.spoolwarden.ui.ColorSwatch
import com.thompsonfabco.spoolwarden.ui.components.NeedsHubReason
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.RingSize
import com.thompsonfabco.spoolwarden.ui.components.SpoolRing
import com.thompsonfabco.spoolwarden.ui.components.StatusKind
import com.thompsonfabco.spoolwarden.ui.components.StatusLabel
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwIcon
import com.thompsonfabco.spoolwarden.ui.components.SwTile
import com.thompsonfabco.spoolwarden.ui.components.TileField
import com.thompsonfabco.spoolwarden.ui.printers.JobWord
import com.thompsonfabco.spoolwarden.ui.printers.PrinterHelp
import com.thompsonfabco.spoolwarden.ui.printers.PrintersScreenTokens
import com.thompsonfabco.spoolwarden.ui.printers.SLOT_RING_TAG
import com.thompsonfabco.spoolwarden.ui.printers.SlotLook
import com.thompsonfabco.spoolwarden.ui.printers.fixLine
import com.thompsonfabco.spoolwarden.ui.printers.hoursAndMinutes
import com.thompsonfabco.spoolwarden.ui.printers.jobWord
import com.thompsonfabco.spoolwarden.ui.printers.shownSlots
import com.thompsonfabco.spoolwarden.ui.printers.statusKind
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme

/** A panel (05-android-app 3.1): [ground], 1 dp `border`, `r` corners, no shadow; rows sit in it separated by dividers. */
@Composable
internal fun ListPanel(ground: Color = SpoolwardenTheme.colors.surface, content: @Composable ColumnScope.() -> Unit) {
    val shape = SpoolwardenTheme.shapes.r
    Column(
        Modifier.fillMaxWidth().clip(shape).background(ground, shape)
            .border(SpoolwardenTheme.sizes.hairline, SpoolwardenTheme.colors.border, shape),
        content = content,
    )
}

@Composable
internal fun ListDivider() {
    HorizontalDivider(thickness = SpoolwardenTheme.sizes.hairline, color = SpoolwardenTheme.colors.border)
}

/** "Bambu Lab X1 Carbon", "Voron 2.4 (Klipper)": what the printer is, in the model's own name. */
@Composable
internal fun modelLine(p: Printer): String {
    val model = p.shownModel
    return if (p.family == PrintersScreenTokens.FAMILY_KLIPPER) {
        if (model == null) stringResource(R.string.common_klipper) else stringResource(R.string.printer_list_model_klipper, model)
    } else {
        if (model == null) stringResource(R.string.common_bambu_lab) else stringResource(R.string.printer_list_model_bambu, model)
    }
}

@Composable
internal fun PrinterRow(p: Printer, slots: List<SlotLook>, modifier: Modifier = Modifier, onClick: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val open = stringResource(R.string.a11y_action_open)
    Row(
        modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).clickable(onClickLabel = open, onClick = onClick)
            .padding(space.s3),
        horizontalArrangement = Arrangement.spacedBy(space.s3),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(space.s1)) {
            Text(p.name, style = MaterialTheme.typography.titleSmall)
            Text(modelLine(p), style = MaterialTheme.typography.bodySmall, color = colors.muted)
            Row(horizontalArrangement = Arrangement.spacedBy(space.s2), verticalAlignment = Alignment.CenterVertically) {
                StatusLabel(statusKind(p.state), small = true)
                jobWord(p.summary?.gcodeState.orEmpty()).takeIf { PrinterHelp.isConnected(p.state) }?.let { word ->
                    Text("·", style = MaterialTheme.typography.bodySmall, color = colors.muted)
                    Text(jobText(word, p.summary), style = MaterialTheme.typography.bodySmall)
                }
            }
            if (slots.isNotEmpty()) Swatches(slots)
            fixLine(p.state)?.let { fix ->
                Row(horizontalArrangement = Arrangement.spacedBy(space.s1)) {
                    Icon(
                        painterResource(NoticeKind.Warn.shape), contentDescription = null,
                        modifier = Modifier.padding(top = space.s1 / 2).size(NoticeKind.Warn.side(space)), tint = colors.warn,
                    )
                    Text(stringResource(fix), style = MaterialTheme.typography.bodySmall)
                }
            }
        }
        SwIcon(R.drawable.sw_ic_chevron, null, tint = colors.muted)
    }
}

/**
 * A printer as a tile (02-components 6.1, 7.4) for `CollectionStyle.Tiles`: its name with the model under it and its
 * status, the priority 1 field Slots with one small spool ring per slot, and "Open" the full width at the foot.
 */
@Composable
internal fun PrinterTileView(p: Printer, slots: List<SlotLook>, modifier: Modifier = Modifier, onClick: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val model = modelLine(p)
    val kind = statusKind(p.state)
    val (shown, more) = shownSlots(slots)
    val empty = stringResource(R.string.a11y_swatch_empty)
    val unknown = stringResource(R.string.slot_unknown)
    val job = jobWord(p.summary?.gcodeState.orEmpty()).takeIf { PrinterHelp.isConnected(p.state) }?.let { jobText(it, p.summary) }
    val said = listOfNotNull(
        p.name, model, stringResource(kind.word), job,
        if (shown.isEmpty()) null else stringResource(R.string.common_field_label, stringResource(R.string.printers_col_slots)),
    ).plus(shown.map { slotWords(it, empty, unknown) })
        .plus(listOfNotNull(if (more > 0) stringResource(R.string.printers_slots_more, more) else null, fixLine(p.state)?.let { stringResource(it) }))
        .joinToString(", ")
    SwTile(
        title = p.name, description = said, actionLabel = stringResource(R.string.a11y_action_open),
        onAction = onClick, modifier = modifier, subtitle = model,
        status = { StatusLabel(kind, small = true) },
    ) {
        if (job != null) Text(job, style = MaterialTheme.typography.bodySmall)
        if (slots.isNotEmpty()) {
            Text(stringResource(R.string.common_field_label, stringResource(R.string.printers_col_slots)), style = MaterialTheme.typography.bodyMedium, color = colors.muted)
            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(space.s1), verticalArrangement = Arrangement.spacedBy(space.s1),
                itemVerticalAlignment = Alignment.CenterVertically,
            ) {
                shown.forEach { slot ->
                    SpoolRing(slot.hex, 1f, RingSize.Small, Modifier.testTag(SLOT_RING_TAG), empty = slot.drawnEmpty, waiting = slot.waiting)
                }
                if (more > 0) Text(stringResource(R.string.printers_slots_more, more), style = MaterialTheme.typography.bodySmall)
            }
        }
        fixLine(p.state)?.let { fix -> Text(stringResource(fix), style = MaterialTheme.typography.bodySmall, color = colors.muted) }
    }
}

/** "Printing · 42 % · 1 h 12 min left", or just "Idle" for a state with no progress. */
@Composable
private fun jobText(word: JobWord, summary: PrinterSummary?): String {
    val state = stringResource(word.word)
    if (!word.progress || summary == null) return state
    if (summary.remainingMin <= 0) return stringResource(R.string.printer_list_job_percent, state, summary.percent)
    val (hours, minutes) = hoursAndMinutes(summary.remainingMin)
    val left = if (hours > 0) {
        stringResource(R.string.printer_time_hours, hours, minutes)
    } else {
        stringResource(R.string.printer_time_minutes, minutes)
    }
    return stringResource(R.string.printers_job_line, state, summary.percent, left)
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun Swatches(slots: List<SlotLook>) {
    val space = SpoolwardenTheme.space
    val (shown, more) = shownSlots(slots)
    FlowRow(
        horizontalArrangement = Arrangement.spacedBy(space.s1), verticalArrangement = Arrangement.spacedBy(space.s1),
        itemVerticalAlignment = Alignment.CenterVertically,
    ) {
        shown.forEach { slot ->
            val words = slotWords(slot, stringResource(R.string.a11y_swatch_empty), stringResource(R.string.slot_unknown))
            ColorSwatch(slot.hex, Modifier.semantics { contentDescription = words }, empty = slot.drawnEmpty, waiting = slot.waiting)
        }
        if (more > 0) {
            Text(stringResource(R.string.printers_slots_more, more), style = MaterialTheme.typography.bodySmall)
        }
    }
}

/** What a slot's swatch says to a screen reader. A waiting slot says so, with its colour when it is known. */
@Composable
private fun slotWords(slot: SlotLook, emptyWords: String, unknownWords: String): String {
    val noColour = slot.drawnEmpty || (slot.unidentified && slot.hex.isBlank())
    val colour = if (noColour) null else stringResource(R.string.a11y_swatch, slot.hex.removePrefix("#").uppercase())
    return when {
        slot.waiting -> listOfNotNull(colour, stringResource(R.string.slot_waiting)).joinToString(", ")
        slot.empty -> emptyWords
        slot.reading -> stringResource(R.string.common_reading)
        slot.unknown -> unknownWords
        slot.unidentified -> listOfNotNull(colour, stringResource(R.string.printer_slot_unknown)).joinToString(", ")
        slot.hex.isBlank() -> stringResource(R.string.printer_slot_unknown)
        else -> colour.orEmpty()
    }
}

@Composable
internal fun FoundTile(p: Printer, enabled: Boolean, reason: Boolean, onAdd: () -> Unit) {
    val address = (if (p.family == PrintersScreenTokens.FAMILY_KLIPPER) p.host else null) ?: p.ip
    val model = modelLine(p)
    val kind = StatusKind.NotConfigured
    Column(Modifier.fillMaxHeight()) {
        SwTile(
            title = model,
            description = listOfNotNull(model, stringResource(kind.word), address?.takeIf { it.isNotBlank() }).joinToString(", "),
            actionLabel = stringResource(R.string.common_add),
            onAction = onAdd,
            modifier = Modifier.weight(1f),
            status = { StatusLabel(kind, small = true) },
            enabled = enabled,
            detail = address?.takeIf { it.isNotBlank() },
        ) {
            if (!address.isNullOrBlank()) TileField(stringResource(R.string.printers_field_address), address)
        }
        if (reason) NeedsHubReason()
    }
}

@Composable
internal fun FoundRow(p: Printer, enabled: Boolean, reason: Boolean, onAdd: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val address = (if (p.family == PrintersScreenTokens.FAMILY_KLIPPER) p.host else null) ?: p.ip
    val model = modelLine(p)
    Row(
        Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).semantics(mergeDescendants = true) { }
            .padding(space.s3),
        horizontalArrangement = Arrangement.spacedBy(space.s3),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(space.s1)) {
            Text(model, style = MaterialTheme.typography.titleSmall)
            Row(horizontalArrangement = Arrangement.spacedBy(space.s2), verticalAlignment = Alignment.CenterVertically) {
                StatusLabel(StatusKind.NotConfigured, small = true)
                if (!address.isNullOrBlank()) {
                    Text("·", style = MaterialTheme.typography.bodySmall, color = colors.muted)
                    Text(address, style = SpoolwardenTheme.type.dataSmall)
                }
            }
        }
        Column {
            SwButton(stringResource(R.string.common_add), onAdd, kind = SwButtonKind.Plain, enabled = enabled)
            if (reason) NeedsHubReason()
        }
    }
}
