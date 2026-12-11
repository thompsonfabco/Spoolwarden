package com.thompsonfabco.spoolwarden.ui.history

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.lifecycle.ViewModelStoreOwner
import androidx.lifecycle.compose.LifecycleStartEffect
import androidx.lifecycle.viewmodel.compose.viewModel
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.HistorySummary
import com.thompsonfabco.spoolwarden.ui.components.DetailPresentation
import com.thompsonfabco.spoolwarden.ui.components.HubNotice
import com.thompsonfabco.spoolwarden.ui.components.HubNoticeKind
import com.thompsonfabco.spoolwarden.ui.components.NoticeCard
import com.thompsonfabco.spoolwarden.ui.components.NoticeKind
import com.thompsonfabco.spoolwarden.ui.components.ScreenState
import com.thompsonfabco.spoolwarden.ui.components.ScreenTopBarActions
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwCardDetail
import com.thompsonfabco.spoolwarden.ui.components.SwEmptyState
import com.thompsonfabco.spoolwarden.ui.components.SwIcon
import com.thompsonfabco.spoolwarden.ui.components.SwIconButton
import com.thompsonfabco.spoolwarden.ui.components.SwLazyCollection
import com.thompsonfabco.spoolwarden.ui.components.SwMenu
import com.thompsonfabco.spoolwarden.ui.components.SwMenuItem
import com.thompsonfabco.spoolwarden.ui.components.SwPaneLayout
import com.thompsonfabco.spoolwarden.ui.components.SwSheetDetail
import com.thompsonfabco.spoolwarden.ui.components.SwTile
import com.thompsonfabco.spoolwarden.ui.components.rememberDetailPresentation
import com.thompsonfabco.spoolwarden.ui.components.recentSummary
import com.thompsonfabco.spoolwarden.ui.components.requestDetailFocus
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.delay
import kotlinx.serialization.json.JsonObject

/** Recently added (05-android-app 10.1): the list of intake records. */
@Composable
fun HistoryListEntry(
    current: () -> Api,
    client: Any?,
    onOpen: (String) -> Unit,
    onOpenCorrections: () -> Unit,
    onPairAgain: () -> Unit,
    recordDetail: (@Composable (id: String, embedded: Boolean, onClose: () -> Unit) -> Unit)? = null,
    onSummary: (String) -> Unit = {},
) {
    val list = viewModel { HistoryListViewModel(HistoryBackend.of(current)) }
    HistoryListScreen(list, client, onOpen = onOpen, onPairAgain = onPairAgain, onOpenCorrections = onOpenCorrections, recordDetail = recordDetail, onSummary = onSummary)
}

/**
 * The record behind [id] (10.2). The list's view model belongs to [listOwner] (the list's own back stack entry), so the
 * record shares the list's data and photos and the list refreshes when the person comes back.
 */
@Composable
fun HistoryRecordEntry(
    current: () -> Api,
    client: Any?,
    online: Boolean,
    id: String,
    listOwner: ViewModelStoreOwner,
    onBack: () -> Unit,
    onOpenRecord: (String) -> Unit,
    onEdit: (Int) -> Unit,
    onOpenPhoto: (Int) -> Unit,
    onOpenSpool: (JsonObject) -> Unit,
    onOpenCorrections: () -> Unit,
    onPairAgain: () -> Unit,
    embedded: Boolean = false,
) {
    val list = viewModel(viewModelStoreOwner = listOwner) { HistoryListViewModel(HistoryBackend.of(current)) }
    val vm = viewModel(key = recordKey(id)) { RecordViewModel(HistoryBackend.of(current), id) }
    RecordScreen(
        vm, list, client, online = online, onBack = { list.refresh(); onBack() }, onOpenRecord = onOpenRecord, onEdit = onEdit,
        onOpenPhoto = onOpenPhoto, onOpenSpool = onOpenSpool, onPairAgain = onPairAgain, embedded = embedded, onOpenCorrections = onOpenCorrections,
    )
}

@OptIn(ExperimentalMaterial3Api::class, ExperimentalLayoutApi::class)
@Composable
internal fun HistoryListScreen(
    vm: HistoryListViewModel,
    client: Any?,
    onOpen: (String) -> Unit,
    onPairAgain: () -> Unit,
    recordDetail: (@Composable (id: String, embedded: Boolean, onClose: () -> Unit) -> Unit)? = null,
    onSummary: (String) -> Unit = {},
    onOpenCorrections: () -> Unit = {},
) {
    val s by vm.state.collectAsState()
    val context = androidx.compose.ui.platform.LocalContext.current
    val resources = context.resources
    LaunchedEffect(s.history) {
        s.history?.let { onSummary(recentSummary(it, resources)) }
    }
    // Download as CSV: in the screen's menu once the list is here; the file goes to the system share sheet
    val csv = s.csvFile
    val csvSubject = stringResource(R.string.nav_recently_added)
    LaunchedEffect(csv) {
        if (csv != null) {
            vm.csvShown(
                when (shareCsv(context, csv, csvSubject)) {
                    CsvOutcome.Opened -> null
                    CsvOutcome.NoApp -> RecentFailure.Hub(context.getString(R.string.printer_report_no_app))
                },
            )
        }
    }
    if (s.history != null) {
        ScreenTopBarActions {
            var open by remember { mutableStateOf(false) }
            Box {
                SwIconButton(R.drawable.sw_ic_more, stringResource(R.string.common_more_actions), { open = true })
                SwMenu(open, { open = false }) {
                    SwMenuItem(
                        stringResource(if (s.csvBusy) R.string.history_downloading else R.string.common_download_csv),
                        {
                            open = false
                            csvTarget(context, csvFileName("recent", null))?.let(vm::downloadCsv)
                                ?: vm.csvShown(RecentFailure.CsvNotSaved)
                        },
                        enabled = !s.csvBusy,
                    )
                }
            }
        }
    }
    val presentation = rememberDetailPresentation()
    val useCardDetail = presentation == DetailPresentation.Card && recordDetail != null
    val useSheetDetail = presentation == DetailPresentation.Sheet && recordDetail != null
    val usePaneDetail = presentation == DetailPresentation.Pane && recordDetail != null
    var expandedIds by rememberSaveable { mutableStateOf(emptyList<String>()) }
    var sheetRecordId by rememberSaveable { mutableStateOf<String?>(null) }
    val rowFocus = remember { mutableMapOf<String, FocusRequester>() }
    var returnFocusId by remember { mutableStateOf<String?>(null) }
    val view = LocalView.current
    LaunchedEffect(returnFocusId) {
        val id = returnFocusId ?: return@LaunchedEffect
        repeat(2) { withFrameNanos { } }
        rowFocus[id]?.let { requestDetailFocus(it, view) }
        returnFocusId = null
    }
    LaunchedEffect(presentation) {
        if (presentation == DetailPresentation.Screen && recordDetail != null) {
            val activeId = sheetRecordId ?: expandedIds.lastOrNull()
            if (activeId != null) {
                sheetRecordId = null
                expandedIds = emptyList()
                onOpen(activeId)
            }
        }
    }
    LifecycleStartEffect(vm) {
        vm.refresh()
        onStopOrDispose { }
    }
    ReloadOnNewClient(client, vm::clientSeen)
    val space = SpoolwardenTheme.space
    val h = s.history
    val failure = s.error
    // out of reach: keep trying, the data on screen stays (05-android-app 3.2)
    LaunchedEffect(s.offline) {
        while (s.offline) {
            delay(RETRY_MS)
            vm.refresh()
        }
    }
    val listBody: @Composable () -> Unit = {
        PullToRefreshBox(isRefreshing = s.loading && h != null, onRefresh = vm::refresh, modifier = Modifier.fillMaxSize()) {
            Column(Modifier.fillMaxSize().padding(space.s4), verticalArrangement = Arrangement.spacedBy(space.s3)) {
                when {
                    s.mismatch != null -> HubNotice(HubNoticeKind.CertificateChanged, onPairAgain)
                    s.unauthorized -> HubNotice(HubNoticeKind.NoLongerPaired, onPairAgain)
                }
                s.csvProblem?.let { NoticeCard(NoticeKind.Bad, failureText(it)) }
                val offline = failure == RecentFailure.Offline
                val ago = remember(s.loadedAt, s.error) { s.loadedAt?.let { (System.currentTimeMillis() - it) / MS_PER_S } ?: 0L }
                ScreenState(
                    loaded = h != null,
                    loading = s.loading,
                    modifier = Modifier.weight(1f),
                    error = if (failure != null && !offline) failureText(failure) else null,
                    onTryAgain = vm::refresh,
                    offline = offline,
                    loadedSecondsAgo = ago,
                ) {
                    if (h != null) {
                        if (h.keep > 0) {
                            Text(
                                pluralStringResource(R.plurals.recent_facts, h.keep, h.keep, RecentValues.megabytes(h.photoBytes ?: 0L)),
                                style = MaterialTheme.typography.bodyMedium,
                            )
                        }
                        if (!h.ai) ReaderOffLine()
                        s.share?.takeIf { it.on || (it.count ?: 0) > 0 }?.let { ShareOnButton(it.count, onOpenCorrections) }
                        if (h.records.isEmpty()) {
                            SwEmptyState(
                                icon = R.drawable.sw_ic_clock,
                                title = stringResource(R.string.recent_empty_title),
                                text = stringResource(if (h.keep == 0) R.string.recent_keep_none else R.string.recent_empty_text),
                            )
                        } else {
                            var query by rememberSaveable { mutableStateOf("") }
                            var sourceFilter by rememberSaveable { mutableStateOf<String?>(null) }
                            OutlinedTextField(
                                value = query,
                                onValueChange = { query = it },
                                label = { Text(stringResource(R.string.common_search)) },
                                leadingIcon = { SwIcon(R.drawable.sw_ic_search, null, tint = SpoolwardenTheme.colors.muted) },
                                trailingIcon = if (query.isNotEmpty()) {
                                    { SwIconButton(R.drawable.sw_ic_close, stringResource(R.string.common_clear_search), { query = "" }) }
                                } else {
                                    null
                                },
                                singleLine = true,
                                modifier = Modifier.fillMaxWidth(),
                            )
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(space.s2)) {
                                val chipMod = Modifier.defaultMinSize(minWidth = SpoolwardenTheme.sizes.row, minHeight = SpoolwardenTheme.sizes.row)
                                FilterChip(
                                    selected = sourceFilter == null,
                                    onClick = { sourceFilter = null },
                                    label = { Text(stringResource(R.string.features_filter_all)) },
                                    modifier = chipMod,
                                )
                                FilterChip(
                                    selected = sourceFilter == "phone",
                                    onClick = { sourceFilter = if (sourceFilter == "phone") null else "phone" },
                                    label = { Text(stringResource(R.string.recent_source_phone)) },
                                    modifier = chipMod,
                                )
                                FilterChip(
                                    selected = sourceFilter == "station",
                                    onClick = { sourceFilter = if (sourceFilter == "station") null else "station" },
                                    label = { Text(stringResource(R.string.recent_source_station)) },
                                    modifier = chipMod,
                                )
                                FilterChip(
                                    selected = sourceFilter == "hand",
                                    onClick = { sourceFilter = if (sourceFilter == "hand") null else "hand" },
                                    label = { Text(stringResource(R.string.recent_source_hand)) },
                                    modifier = chipMod,
                                )
                            }
                            val q = query.trim().lowercase()
                            val filtered = h.records.filter { r ->
                                val sourceOk = when (sourceFilter) {
                                    null -> true
                                    "hand" -> r.photos == 0
                                    "phone" -> r.photos > 0 && (r.source == "phone" || r.source == "web")
                                    else -> r.photos > 0 && r.source == sourceFilter
                                }
                                val qOk = q.isEmpty() ||
                                    (RecentValues.filaments(r.spools)?.lowercase()?.contains(q) == true) ||
                                    r.spools.any { it.spoolId?.toString()?.contains(q) == true } ||
                                    r.state.lowercase().contains(q)
                                sourceOk && qOk
                            }
                            if (filtered.isEmpty()) {
                                SwEmptyState(
                                    icon = R.drawable.sw_ic_clock,
                                    title = stringResource(recentEmptyTitle(h.records.isNotEmpty())),
                                    text = recentEmptyText(h.records.isNotEmpty())?.let { stringResource(it) }.orEmpty(),
                                )
                            } else {
                                val openOrToggle: (HistorySummary) -> Unit = { r ->
                                    when {
                                        useCardDetail -> expandedIds = if (r.id in expandedIds) expandedIds - r.id else expandedIds + r.id
                                        useSheetDetail || usePaneDetail -> sheetRecordId = r.id
                                        else -> onOpen(r.id)
                                    }
                                }
                                SwLazyCollection(
                                    filtered, key = { it.id }, modifier = Modifier.weight(1f, fill = false),
                                    visual = SpoolwardenTheme.sizes.thumbS + SpoolwardenTheme.space.s3,
                                    tile = { r ->
                                        val requester = rowFocus.getOrPut(r.id) { FocusRequester() }
                                        RecordTile(r, vm, Modifier.focusRequester(requester)) { openOrToggle(r) }
                                    },
                                    isExpanded = if (useCardDetail) ({ it.id in expandedIds }) else null,
                                    detail = if (useCardDetail) {
                                        { r ->
                                            val close = {
                                                expandedIds = expandedIds - r.id
                                                returnFocusId = r.id
                                            }
                                            SwCardDetail(onClose = close) {
                                                recordDetail(r.id, true, close)
                                            }
                                        }
                                    } else {
                                        null
                                    },
                                ) { r ->
                                    val requester = rowFocus.getOrPut(r.id) { FocusRequester() }
                                    RecordRow(r, vm, Modifier.focusRequester(requester)) { openOrToggle(r) }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    if (usePaneDetail && recordDetail != null) {
        val openId = sheetRecordId
        val close = {
            returnFocusId = openId
            sheetRecordId = null
        }
        SwPaneLayout(
            hasSelection = openId != null,
            emptyText = stringResource(R.string.detail_pane_empty_record),
            onClose = close,
            list = listBody,
            detail = { openId?.let { recordDetail(it, true, close) } },
        )
    } else {
        listBody()
        if (useSheetDetail) {
            val openId = sheetRecordId
            if (openId != null && recordDetail != null) {
                val close = {
                    returnFocusId = openId
                    sheetRecordId = null
                }
                SwSheetDetail(onClose = close) {
                    recordDetail(openId, true, close)
                }
            }
        }
    }
}

private const val MS_PER_S = 1000L
internal const val RETRY_MS = 10_000L

/** The hollow circle and "The Label Reader is switched off. ..." (10.1, 10.4). */
@Composable
internal fun ReaderOffLine(modifier: Modifier = Modifier) {
    RecentStatusLine(
        R.drawable.sw_st_hollow, stringResource(R.string.recent_reader_off), SpoolwardenTheme.colors.muted, modifier,
    )
}

/** One record (10.1): thumbnail with its photo count, the filaments, when and which spools, the state and the source. */
@Composable
private fun RecordRow(r: HistorySummary, vm: HistoryListViewModel, modifier: Modifier = Modifier, onClick: () -> Unit) {
    val space = SpoolwardenTheme.space
    val colors = SpoolwardenTheme.colors
    val ids = RecentValues.spoolIds(r.spools)
    val spools = if (ids.isEmpty()) {
        stringResource(R.string.recent_no_spools)
    } else {
        pluralStringResource(R.plurals.recent_spool_label, ids.size, RecentValues.idList(ids))
    }
    Row(
        modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).clickable(role = Role.Button, onClick = onClick)
            .padding(space.s3),
        horizontalArrangement = Arrangement.spacedBy(space.s3),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Thumb(vm, r)
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(space.s1)) {
            Row(horizontalArrangement = Arrangement.spacedBy(space.s2), verticalAlignment = Alignment.CenterVertically) {
                Text(
                    RecentValues.filaments(r.spools) ?: spools, Modifier.weight(1f, fill = false),
                    style = MaterialTheme.typography.titleSmall, maxLines = 2, overflow = TextOverflow.Ellipsis,
                )
                if (ids.size > 1) {
                    Text(stringResource(R.string.recent_times, ids.size), color = colors.muted, style = SpoolwardenTheme.type.dataSmall)
                }
            }
            Text(
                stringResource(R.string.recent_row_meta, RecentValues.time(r.at), spools),
                color = colors.muted, style = SpoolwardenTheme.type.dataSmall,
            )
            IntakeStateLabel(r.state)
            Text(sourceText(r.source, r.photos), color = colors.muted, style = MaterialTheme.typography.bodySmall)
        }
        SwIcon(R.drawable.sw_ic_chevron, null, tint = colors.muted)
    }
}

/**
 * One record as a tile (02-components 6.1) for `CollectionStyle.Tiles`: the photo as the visual, the filaments with the
 * time and spools under them and the state beside, the source as its field, and "Open" the full width at the foot.
 */
@Composable
private fun RecordTile(r: HistorySummary, vm: HistoryListViewModel, modifier: Modifier = Modifier, onClick: () -> Unit) {
    val ids = RecentValues.spoolIds(r.spools)
    val spools = if (ids.isEmpty()) {
        stringResource(R.string.recent_no_spools)
    } else {
        pluralStringResource(R.plurals.recent_spool_label, ids.size, RecentValues.idList(ids))
    }
    val title = RecentValues.filaments(r.spools) ?: spools
    val meta = stringResource(R.string.recent_row_meta, RecentValues.time(r.at), spools)
    val source = sourceText(r.source, r.photos)
    val state = IntakeState.of(r.state)?.let { stringResource(it.word) } ?: r.state
    SwTile(
        title = title,
        description = listOf(title, meta, state, source).joinToString(", "),
        actionLabel = stringResource(R.string.a11y_action_open),
        onAction = onClick,
        modifier = modifier,
        subtitle = meta,
        status = { IntakeStateLabel(r.state) },
        visual = { Thumb(vm, r, SpoolwardenTheme.space.s7 * 2) },
        detail = RecentValues.time(r.at),
    ) {
        Text(source, color = SpoolwardenTheme.colors.muted, style = MaterialTheme.typography.bodySmall)
    }
}

/** The first photo with the photo count in a small badge, or a dashed box standing for "No photo". */
@Composable
private fun Thumb(vm: HistoryListViewModel, r: HistorySummary, side: Dp = SpoolwardenTheme.sizes.thumbS) {
    val colors = SpoolwardenTheme.colors
    val shape = SpoolwardenTheme.shapes.rS
    if (r.photos == 0) {
        val none = stringResource(R.string.photo_none)
        Box(
            Modifier.size(side).dashedOutline(colors.borderStrong, shape, SpoolwardenTheme.space.s1, SpoolwardenTheme.sizes.hairline)
                .semantics { contentDescription = none },
        )
        return
    }
    Box(Modifier.size(side)) {
        RecentPhoto(vm, r.id, 1, Modifier.size(side).clip(shape), description = null)
        Text(
            r.photos.toString(),
            Modifier.align(Alignment.BottomEnd).background(colors.surface, shape).padding(horizontal = SpoolwardenTheme.space.s1)
                .clearAndSetSemantics {},
            color = colors.text, style = SpoolwardenTheme.type.dataSmall,
        )
    }
}

/** The title of an empty Recent list: a filter or search that matches nothing in a list that has records, else "Nothing added yet". */
internal fun recentEmptyTitle(anyRecords: Boolean): Int = if (anyRecords) R.string.activity_empty_filtered else R.string.recent_empty_title

/** The sentence under it: only the never-added case explains where additions appear (null: none). */
internal fun recentEmptyText(anyRecords: Boolean): Int? = if (anyRecords) null else R.string.recent_empty_text
