package com.thompsonfabco.spoolwarden.ui.printers

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.lifecycle.compose.LifecycleStartEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.ui.components.DetailPresentation
import com.thompsonfabco.spoolwarden.ui.components.HubNotice
import com.thompsonfabco.spoolwarden.ui.components.HubNoticeKind
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.NeedsHubReason
import com.thompsonfabco.spoolwarden.ui.components.ScreenState
import com.thompsonfabco.spoolwarden.ui.components.ScreenTopBarActions
import com.thompsonfabco.spoolwarden.ui.components.SwAction
import com.thompsonfabco.spoolwarden.ui.components.SwButton
import com.thompsonfabco.spoolwarden.ui.components.SwButtonKind
import com.thompsonfabco.spoolwarden.ui.components.SwCardDetail
import com.thompsonfabco.spoolwarden.ui.components.SwCollection
import com.thompsonfabco.spoolwarden.ui.components.SwEmptyState
import com.thompsonfabco.spoolwarden.ui.components.SwIconButton
import com.thompsonfabco.spoolwarden.ui.components.SwMenu
import com.thompsonfabco.spoolwarden.ui.components.SwMenuItem
import com.thompsonfabco.spoolwarden.ui.components.SwPaneLayout
import com.thompsonfabco.spoolwarden.ui.components.SwSheetDetail
import com.thompsonfabco.spoolwarden.ui.components.printersSummary
import com.thompsonfabco.spoolwarden.ui.inventory.HandOff
import com.thompsonfabco.spoolwarden.ui.components.rememberDetailPresentation
import com.thompsonfabco.spoolwarden.ui.components.requestDetailFocus
import com.thompsonfabco.spoolwarden.ui.printers.components.AddBambuDialog
import com.thompsonfabco.spoolwarden.ui.printers.components.AddKlipperDialog
import com.thompsonfabco.spoolwarden.ui.printers.components.FindSheetContent
import com.thompsonfabco.spoolwarden.ui.printers.components.FoundRow
import com.thompsonfabco.spoolwarden.ui.printers.components.FoundTile
import com.thompsonfabco.spoolwarden.ui.printers.components.GuideSheet
import com.thompsonfabco.spoolwarden.ui.printers.components.MapOfferDialog
import com.thompsonfabco.spoolwarden.ui.printers.components.PrinterRow
import com.thompsonfabco.spoolwarden.ui.printers.components.PrinterTileView
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.launch

private const val MS_PER_S = 1000L

/** The test tag of a printer tile's slot rings. */
internal const val SLOT_RING_TAG = "slot-ring"

/** Protocol and state tokens used by [PrintersScreen] and its extracted components. */
internal object PrintersScreenTokens {
    const val FAMILY_KLIPPER = "klipper"
    const val STATE_WRONG_CODE = "wrong_code"
    const val FIELD_ADDRESS = "address"
    const val FIELD_ACCESS_CODE = "access_code"
    const val FIELD_HOST = "host"
    const val FIELD_PORT = "port"
    const val FIELD_API_KEY = "api_key"
}

/**
 * The printers the Hub knows (05-android-app 9.1): the set-up printers with status, job and slots, the printers it
 * found that are not set up, and the ways to add one. Tapping a set-up printer opens it with [onOpen].
 */
@Composable
fun PrintersScreen(
    viewModel: PrintersViewModel,
    onOpen: (id: String) -> Unit,
    onPairAgain: () -> Unit,
    modifier: Modifier = Modifier,
    onReplaceCode: (id: String) -> Unit = onOpen,
    onMapOffer: (id: String, mapNow: Boolean) -> Unit = { id, _ -> onOpen(id) },
    printerDetail: (@Composable (id: String, embedded: Boolean, onClose: () -> Unit) -> Unit)? = null,
    onSummary: (String) -> Unit = {},
    consoleFor: () -> HandOff = { HandOff.Hidden },
) {
    val state by viewModel.state.collectAsStateWithLifecycle()
    val presentation = rememberDetailPresentation()
    val useCardDetail = presentation == DetailPresentation.Card && printerDetail != null
    val useSheetDetail = presentation == DetailPresentation.Sheet && printerDetail != null
    val usePaneDetail = presentation == DetailPresentation.Pane && printerDetail != null
    var expandedIds by rememberSaveable { mutableStateOf(emptyList<String>()) }
    var sheetPrinterId by rememberSaveable { mutableStateOf<String?>(null) }
    val rowFocus = remember { mutableMapOf<String, FocusRequester>() }
    var returnFocusId by remember { mutableStateOf<String?>(null) }

    PrintersScreenEffects(
        viewModel, state, presentation, printerDetail != null,
        sheetPrinterId, expandedIds, rowFocus, returnFocusId,
        onSummary = onSummary,
        onClearReturnFocus = { returnFocusId = null },
        onPromoteToScreen = { activeId -> sheetPrinterId = null; expandedIds = emptyList(); onOpen(activeId) },
        consoleFor = consoleFor,
    )

    val offline = state.problem is Problem.Unreachable
    ScreenTopBarActions { Overflow(!offline, viewModel::refresh, viewModel::openFind, viewModel::openGuide) }

    val listBody: @Composable (Modifier) -> Unit = { listModifier ->
        PrintersListBody(
            state, viewModel, offline, listModifier,
            onOpen, onPairAgain, onReplaceCode, useCardDetail, useSheetDetail || usePaneDetail,
            expandedIds, rowFocus,
            onToggleCard = { id -> expandedIds = if (id in expandedIds) expandedIds - id else expandedIds + id },
            onCloseCard = { id -> expandedIds = expandedIds - id; returnFocusId = id },
            onOpenSheet = { id -> sheetPrinterId = id },
            printerDetail = printerDetail,
        )
    }

    PrintersDetailHost(
        usePaneDetail, useSheetDetail, sheetPrinterId, printerDetail, modifier, listBody,
        onClose = { id -> returnFocusId = id; sheetPrinterId = null },
    )

    state.guide?.let { GuideSheet(it, state.found, onPairAgain, viewModel) }
    state.mapOffer?.let {
        MapOfferDialog(it, viewModel) { id, mapNow -> viewModel.dismissMapOffer(); onMapOffer(id, mapNow) }
    }
    state.dialog?.let { AddBambuDialog(it, onPairAgain, viewModel) }
    state.klipper?.let { AddKlipperDialog(it, onPairAgain, viewModel) }
    state.find?.let { FindSheetContent(it, onPairAgain, viewModel) }
}

@Composable
private fun PrintersScreenEffects(
    viewModel: PrintersViewModel,
    state: PrintersUiState,
    presentation: DetailPresentation,
    hasDetail: Boolean,
    sheetPrinterId: String?,
    expandedIds: List<String>,
    rowFocus: Map<String, FocusRequester>,
    returnFocusId: String?,
    onSummary: (String) -> Unit,
    onClearReturnFocus: () -> Unit,
    onPromoteToScreen: (String) -> Unit,
    consoleFor: () -> HandOff,
) {
    val resources = LocalContext.current.resources
    LaunchedEffect(state.loaded, state.printers) {
        if (state.loaded) onSummary(printersSummary(state.printers, resources))
    }
    val view = LocalView.current
    LaunchedEffect(returnFocusId) {
        val id = returnFocusId ?: return@LaunchedEffect
        repeat(2) { withFrameNanos { } }
        rowFocus[id]?.let { requestDetailFocus(it, view) }
        onClearReturnFocus()
    }
    LaunchedEffect(presentation) {
        if (presentation == DetailPresentation.Screen && hasDetail) {
            val activeId = sheetPrinterId ?: expandedIds.lastOrNull()
            if (activeId != null) onPromoteToScreen(activeId)
        }
    }
    LifecycleStartEffect(viewModel) {
        viewModel.refresh()
        onStopOrDispose { }
    }
    val toast = LocalToast.current
    val scope = rememberCoroutineScope()
    val addedText = state.added?.let { stringResource(R.string.printers_added, it) }
    LaunchedEffect(state.added) {
        if (addedText != null) {
            viewModel.addedShown()
            scope.launch { toast?.show(addedText) }
        }
    }
    val showListener = rememberListenerToast(consoleFor)
    LaunchedEffect(state.listenerNote) {
        state.listenerNote?.let { note ->
            val handOff = state.listenerHandOff
            viewModel.listenerNoteShown()
            scope.launch { showListener(note, handOff) }     // what the Hub's Klipper listener did, or the way to the console
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun PrintersListBody(
    state: PrintersUiState,
    viewModel: PrintersViewModel,
    offline: Boolean,
    modifier: Modifier,
    onOpen: (String) -> Unit,
    onPairAgain: () -> Unit,
    onReplaceCode: (String) -> Unit,
    useCardDetail: Boolean,
    useSheetDetail: Boolean,
    expandedIds: List<String>,
    rowFocus: MutableMap<String, FocusRequester>,
    onToggleCard: (String) -> Unit,
    onCloseCard: (String) -> Unit,
    onOpenSheet: (String) -> Unit,
    printerDetail: (@Composable (id: String, embedded: Boolean, onClose: () -> Unit) -> Unit)?,
) {
    val space = SpoolwardenTheme.space
    var refreshing by remember { mutableStateOf(false) }
    LaunchedEffect(state.loading) { if (!state.loading) refreshing = false }
    PullToRefreshBox(
        isRefreshing = refreshing,
        onRefresh = { refreshing = true; viewModel.refresh() },
        modifier = modifier.fillMaxSize(),
    ) {
        Column(
            Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(space.s4),
            verticalArrangement = Arrangement.spacedBy(space.s3),
        ) {
            if (state.mismatch != null) HubNotice(HubNoticeKind.CertificateChanged, onPairAgain)
            if (state.unauthorized) HubNotice(HubNoticeKind.NoLongerPaired, onPairAgain)
            ScreenState(
                loaded = state.loaded,
                loading = state.loading,
                isEmpty = state.printers.isEmpty(),
                empty = {
                    SwEmptyState(
                        icon = R.drawable.sw_ic_printer,
                        title = stringResource(R.string.printers_empty_title),
                        text = stringResource(R.string.printer_list_empty_text),
                        primary = SwAction(stringResource(R.string.common_refresh), viewModel::refresh),
                        secondary = if (offline) null else SwAction(stringResource(R.string.printers_add)) { viewModel.openGuide() },
                    )
                },
                error = state.problem?.takeUnless { offline }?.let { problemText(it) },
                onTryAgain = viewModel::refresh,
                offline = offline,
                loadedSecondsAgo = (System.currentTimeMillis() - state.loadedAt).coerceAtLeast(0) / MS_PER_S,
            ) {
                PrinterLists(
                    state, offline, onOpen, onReplaceCode,
                    onAdd = { viewModel.openAdd(it) }, onAddKlipper = { host, port -> viewModel.openAddKlipper(host, port) },
                    onAddGuided = viewModel::openGuide,
                    useCardDetail = useCardDetail, useSheetDetail = useSheetDetail,
                    expandedIds = expandedIds, rowFocus = rowFocus,
                    onToggleCard = onToggleCard, onCloseCard = onCloseCard,
                    onOpenSheet = onOpenSheet, printerDetail = printerDetail,
                )
            }
        }
    }
}

@Composable
private fun PrintersDetailHost(
    usePaneDetail: Boolean,
    useSheetDetail: Boolean,
    sheetPrinterId: String?,
    printerDetail: (@Composable (id: String, embedded: Boolean, onClose: () -> Unit) -> Unit)?,
    modifier: Modifier,
    listBody: @Composable (Modifier) -> Unit,
    onClose: (String?) -> Unit,
) {
    if (usePaneDetail && printerDetail != null) {
        val close = { onClose(sheetPrinterId) }
        SwPaneLayout(
            hasSelection = sheetPrinterId != null,
            emptyText = stringResource(R.string.detail_pane_empty_printer),
            onClose = close,
            modifier = modifier,
            list = { listBody(Modifier) },
            detail = { sheetPrinterId?.let { printerDetail(it, true, close) } },
        )
    } else {
        listBody(modifier)
        if (useSheetDetail && sheetPrinterId != null && printerDetail != null) {
            val close = { onClose(sheetPrinterId) }
            SwSheetDetail(onClose = close) {
                printerDetail(sheetPrinterId, true, close)
            }
        }
    }
}

@Composable
private fun Overflow(online: Boolean, onRefresh: () -> Unit, onFind: () -> Unit, onAdd: () -> Unit) {
    var open by remember { mutableStateOf(false) }
    Box {
        SwIconButton(R.drawable.sw_ic_more, stringResource(R.string.common_more_actions), { open = true })
        SwMenu(open, { open = false }) {
            SwMenuItem(stringResource(R.string.common_refresh), { open = false; onRefresh() }, icon = R.drawable.sw_ic_refresh)
            SwMenuItem(stringResource(R.string.printers_find), { open = false; onFind() }, icon = R.drawable.sw_ic_search, enabled = online)
            SwMenuItem(stringResource(R.string.printers_add), { open = false; onAdd() }, icon = R.drawable.sw_ic_plus, enabled = online)
        }
    }
}

@Composable
internal fun PrinterTile(p: Printer, slots: List<SlotLook>, modifier: Modifier = Modifier, onClick: () -> Unit) =
    PrinterTileView(p, slots, modifier, onClick)

@Composable
internal fun ColumnScope.PrinterLists(
    state: PrintersUiState,
    offline: Boolean,
    onOpen: (String) -> Unit,
    onReplaceCode: (String) -> Unit,
    onAdd: (Printer) -> Unit,
    onAddKlipper: (host: String, port: Int) -> Unit,
    onAddGuided: () -> Unit = {},
    useCardDetail: Boolean = false,
    useSheetDetail: Boolean = false,
    expandedIds: List<String> = emptyList(),
    rowFocus: MutableMap<String, FocusRequester> = mutableMapOf(),
    onToggleCard: (String) -> Unit = {},
    onCloseCard: (String) -> Unit = {},
    onOpenSheet: (String) -> Unit = {},
    printerDetail: (@Composable (id: String, embedded: Boolean, onClose: () -> Unit) -> Unit)? = null,
) {
    val space = SpoolwardenTheme.space
    val configured = state.configured
    if (configured.isNotEmpty()) {
        val openOrToggle: (Printer) -> Unit = { p ->
            when {
                p.state == PrintersScreenTokens.STATE_WRONG_CODE -> onReplaceCode(p.id)
                useCardDetail && printerDetail != null -> onToggleCard(p.id)
                useSheetDetail && printerDetail != null -> onOpenSheet(p.id)
                else -> onOpen(p.id)
            }
        }
        SwCollection(
            configured,
            tile = { _, p ->
                val requester = rowFocus.getOrPut(p.id) { FocusRequester() }
                PrinterTile(p, state.swatches[p.id].orEmpty(), Modifier.focusRequester(requester)) { openOrToggle(p) }
            },
            isExpanded = if (useCardDetail && printerDetail != null) ({ it.id in expandedIds }) else null,
            detail = if (useCardDetail && printerDetail != null) {
                { _, p ->
                    val close = { onCloseCard(p.id) }
                    SwCardDetail(onClose = close) { printerDetail(p.id, true, close) }
                }
            } else null,
        ) { _, p ->
            val requester = rowFocus.getOrPut(p.id) { FocusRequester() }
            PrinterRow(p, state.swatches[p.id].orEmpty(), Modifier.focusRequester(requester)) { openOrToggle(p) }
        }
    }
    val found = state.found
    if (found.isNotEmpty()) {
        Text(
            stringResource(R.string.printers_found_title).uppercase(),
            Modifier.padding(top = space.s2).semantics { heading() },
            style = MaterialTheme.typography.labelSmall,
            color = SpoolwardenTheme.colors.muted,
        )
        val addFound = { p: Printer ->
            if (p.family == PrintersScreenTokens.FAMILY_KLIPPER) onAddKlipper(p.host ?: p.ip.orEmpty(), PrintersViewModel.DEFAULT_KLIPPER_PORT) else onAdd(p)
        }
        SwCollection(
            found, ground = SpoolwardenTheme.colors.accentSoft,
            tile = { i, p -> FoundTile(p, enabled = !offline, reason = offline && i == 0) { addFound(p) } },
        ) { i, p ->
            FoundRow(p, enabled = !offline, reason = offline && i == 0) { addFound(p) }
        }
    }
    Column {
        SwButton(stringResource(R.string.printers_add), onAddGuided, kind = SwButtonKind.Plain, enabled = !offline)
        if (offline && found.isEmpty()) NeedsHubReason()
    }
}
