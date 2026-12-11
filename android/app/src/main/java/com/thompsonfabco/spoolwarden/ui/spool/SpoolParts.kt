package com.thompsonfabco.spoolwarden.ui.spool

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedCard
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.withStyle
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.ui.ColorSwatch
import com.thompsonfabco.spoolwarden.ui.components.HubNotice
import com.thompsonfabco.spoolwarden.ui.components.HubNoticeKind
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.RingSize
import com.thompsonfabco.spoolwarden.ui.components.SpoolRing
import com.thompsonfabco.spoolwarden.ui.components.SwIcon
import com.thompsonfabco.spoolwarden.ui.components.SwTile
import com.thompsonfabco.spoolwarden.ui.components.TileField
import com.thompsonfabco.spoolwarden.ui.printers.sayText
import com.thompsonfabco.spoolwarden.ui.swatchColor
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlin.math.roundToInt

/** The dot between the parts of a line. */
internal const val DOT = " · "

/** A panel (05-android-app 3.1): `surface` with a hairline `border`; [content] sits at `s4` from its edges. */
@Composable
internal fun SpoolPanel(modifier: Modifier = Modifier, content: @Composable ColumnScope.() -> Unit) {
    val colors = SpoolwardenTheme.colors
    OutlinedCard(
        modifier.fillMaxWidth(),
        shape = SpoolwardenTheme.shapes.r,
        colors = CardDefaults.outlinedCardColors(containerColor = colors.surface, contentColor = colors.text),
        border = BorderStroke(SpoolwardenTheme.sizes.hairline, colors.border),
    ) {
        Column(Modifier.padding(horizontal = SpoolwardenTheme.space.s4), content = content)
    }
}

private val NUMBER = Regex("[0-9][0-9.,]*")

/** [text] with its numbers in the mono face (the design, Android app: "numbers `--mono`"). */
@Composable
internal fun monoNumbers(text: String): AnnotatedString {
    val mono = SpoolwardenTheme.type.data.fontFamily ?: FontFamily.Monospace
    return remember(text, mono) {
        buildAnnotatedString {
            var at = 0
            NUMBER.findAll(text).forEach { m ->
                append(text.substring(at, m.range.first))
                withStyle(SpanStyle(fontFamily = mono)) { append(m.value) }
                at = m.range.last + 1
            }
            append(text.substring(at))
        }
    }
}

/** "Spool 214 · PLA · Workshop X1 A1 · 620 g left", sealed and tagged added when true; a part the Hub did not send is left out. */
@Composable
internal fun spoolLine(s: SpoolSummary): String = listOfNotNull(
    stringResource(R.string.spool_title, s.id.toString()),
    s.material.ifBlank { null },
    s.location,
    s.remaining?.let { stringResource(R.string.spool_left_grams, formatGrams(it)) },
    stringResource(R.string.spools_result_sealed).takeIf { s.state == SpoolState.Sealed },
    stringResource(R.string.spools_result_tagged).takeIf { s.tag != null },
).joinToString(DOT)

/** What TalkBack says of a spool in a list: its name, id, material, place and grams left; no grams part for an unknown weight. */
@Composable
internal fun spoolSaid(spool: SpoolSummary): String = pluralStringResource(
    R.plurals.a11y_spool_result, spool.remaining?.roundToInt() ?: 0,
    spool.title, spool.id.toString(), spool.material, spool.location.orEmpty(),
    spool.remaining?.roundToInt() ?: 0,
).split(", ").let { if (spool.remaining == null) it.dropLast(1) else it }
    .map { it.trim() }.filter { it.isNotEmpty() }.joinToString(", ")

/**
 * A spool as a tile (02-components 6.1, 7.4) for `CollectionStyle.Tiles`: the large spool ring with "62 %" and "620 g
 * left" under it, "Brand Name" with "Spool 214", the priority 1 fields Material and Location with their names, and
 * "Open" the full width at the foot. [onClick] opens the spool; [enabled] false dims it.
 */
@Composable
internal fun SpoolTile(spool: SpoolSummary, modifier: Modifier = Modifier, enabled: Boolean = true, onClick: () -> Unit) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val percent = spool.percent
    // a colour that is no colour (02-components 7.4): the ring is muted and the tile says so
    val noColour = swatchColor(spool.colorHex) == null
    val noColourText = stringResource(R.string.common_no_colour)
    SwTile(
        title = spool.title.ifBlank { stringResource(R.string.spool_title, spool.id.toString()) },
        description = listOfNotNull(spoolSaid(spool), noColourText.takeIf { noColour }).joinToString(", "),
        actionLabel = stringResource(R.string.a11y_action_open),
        onAction = onClick,
        modifier = modifier,
        subtitle = stringResource(R.string.spool_title, spool.id.toString()).takeIf { spool.title.isNotBlank() },
        enabled = enabled,
        visual = {
            Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(space.s1)) {
                SpoolRing(spool.colorHex, percent?.let { it / PERCENT_ALL }, RingSize.Large, Modifier.testTag(SPOOL_RING_TAG))
                Text(
                    percent?.let { stringResource(R.string.spool_ring_percent, it) } ?: stringResource(R.string.common_unknown),
                    style = SpoolwardenTheme.type.number, color = if (enabled) colors.text else colors.muted,
                )
                spool.remaining?.let {
                    Text(
                        monoNumbers(stringResource(R.string.spool_left_grams, formatGrams(it))),
                        style = MaterialTheme.typography.bodySmall, color = colors.muted,
                    )
                }
                if (noColour) Text(noColourText, style = MaterialTheme.typography.bodySmall, color = colors.muted)
            }
        },
    ) {
        if (spool.material.isNotBlank()) TileField(stringResource(R.string.common_field_material), spool.material)
        spool.location?.takeIf { it.isNotBlank() }?.let { TileField(stringResource(R.string.common_field_location), it) }
    }
}

private const val PERCENT_ALL = 100f

/** The test tag of a spool tile's large ring. */
internal const val SPOOL_RING_TAG = "spool-ring"

/** A spool as a row: the swatch, "Brand Name", and its line; with [onClick] it is a list row with a chevron. */
@Composable
internal fun SpoolRow(spool: SpoolSummary, modifier: Modifier = Modifier, onClick: (() -> Unit)? = null, enabled: Boolean = true) {
    val colors = SpoolwardenTheme.colors
    val space = SpoolwardenTheme.space
    val said = spoolSaid(spool)
    val click = if (onClick != null) Modifier.clickable(enabled = enabled, onClick = onClick) else Modifier
    Row(
        modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).semantics(mergeDescendants = true) {
            contentDescription = said
        }.then(click),
        horizontalArrangement = Arrangement.spacedBy(space.s3), verticalAlignment = Alignment.CenterVertically,
    ) {
        ColorSwatch(spool.colorHex)
        Column(Modifier.weight(1f).padding(vertical = space.s2)) {
            Text(
                spool.title.ifBlank { stringResource(R.string.spool_title, spool.id.toString()) }, style = MaterialTheme.typography.bodyLarge,
                color = if (enabled) colors.text else colors.muted,
            )
            Text(monoNumbers(spoolLine(spool)), style = MaterialTheme.typography.bodySmall, color = colors.muted)
        }
        if (onClick != null) SwIcon(R.drawable.sw_ic_chevron, null, tint = colors.muted)
    }
}

/** A failed Hub call as its notice; [onTryAgain] adds the button to the ones that are about reaching the Hub. */
@Composable
internal fun HubFailureNotice(
    failure: HubFailure,
    onPairAgain: () -> Unit,
    modifier: Modifier = Modifier,
    onTryAgain: (() -> Unit)? = null,
) {
    val again = onTryAgain?.let { listOf(SwAction(stringResource(R.string.common_try_again), it)) }.orEmpty()
    when (failure) {
        HubFailure.CertificateChanged -> HubNotice(HubNoticeKind.CertificateChanged, onPairAgain, modifier)
        HubFailure.NotPaired -> HubNotice(HubNoticeKind.NoLongerPaired, onPairAgain, modifier)
        HubFailure.Unreachable -> NoticeCard(NoticeKind.Bad, stringResource(R.string.common_hub_unreachable), modifier, actions = again)
        HubFailure.Unexpected -> NoticeCard(NoticeKind.Bad, stringResource(R.string.common_hub_answer_unknown), modifier, actions = again)
        HubFailure.SpoolmanDown -> NoticeCard(NoticeKind.Bad, stringResource(R.string.common_spoolman_unreachable), modifier, actions = again)
        HubFailure.AutoRefused -> NoticeCard(NoticeKind.Bad, stringResource(R.string.spool_load_auto_refused), modifier, actions = again)
        is HubFailure.Message -> NoticeCard(NoticeKind.Bad, failure.text, modifier, actions = again)
    }
}

/**
 * A failure as the words of the design, Android app, for the shared error card of 3.2 (with its Try again); null for the two Hub notices,
 * which have their own card ([HubFailureNotice]).
 */
@Composable
internal fun hubFailureText(failure: HubFailure): String? = when (failure) {
    HubFailure.CertificateChanged, HubFailure.NotPaired -> null
    HubFailure.Unreachable -> stringResource(R.string.common_hub_unreachable)
    HubFailure.Unexpected -> stringResource(R.string.common_hub_answer_unknown)
    HubFailure.SpoolmanDown -> stringResource(R.string.common_spoolman_unreachable)
    HubFailure.AutoRefused -> stringResource(R.string.spool_load_auto_refused)
    is HubFailure.Message -> failure.text
}

/** The Hub notice of a failure that is one; nothing for the other failures. */
@Composable
internal fun HubNoticeOf(failure: HubFailure?, onPairAgain: () -> Unit) {
    if (failure != null && failure.isNotice) HubFailureNotice(failure, onPairAgain)
}

/** Seconds since [loadedAt] (epoch millis), for the offline notice's age; 0 when nothing was loaded. */
internal fun secondsSince(loadedAt: Long?): Long = loadedAt?.let { ((System.currentTimeMillis() - it) / MILLIS).coerceAtLeast(0) } ?: 0

private const val MILLIS = 1000L

/** The last change, as the notice line of 7.2: announced politely when it appears. */
@Composable
internal fun ResultLine(result: SpoolResult, modifier: Modifier = Modifier) {
    val text = when (result) {
        is SpoolResult.WeightUpdated ->
            stringResource(R.string.spool_result_weight, result.left?.let { formatGrams(it) } ?: stringResource(R.string.common_unknown))
        is SpoolResult.Moved -> stringResource(R.string.spool_result_moved, result.location)
        SpoolResult.MarkedEmpty -> stringResource(R.string.spool_result_empty)
        SpoolResult.TagLinked -> stringResource(R.string.spool_result_tag_linked)
        SpoolResult.TagMoved -> stringResource(R.string.spool_result_tag_moved)
        is SpoolResult.Loaded -> stringResource(R.string.spool_result_loaded, result.printer, result.slot)
        is SpoolResult.LoadedUnconfirmed -> stringResource(R.string.spool_load_unconfirmed)
        is SpoolResult.Waiting -> sayText(LoadTexts.waiting(result))
    }
    NoticeCard(
        if (result is SpoolResult.LoadedUnconfirmed) NoticeKind.Warn else NoticeKind.Ok, text,
        modifier.semantics { liveRegion = LiveRegionMode.Polite },
    )
}
