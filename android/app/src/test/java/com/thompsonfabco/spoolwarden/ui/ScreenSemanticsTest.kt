package com.thompsonfabco.spoolwarden.ui

import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.components.SwToastHost
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import androidx.compose.ui.Alignment
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.runtime.key
import kotlinx.coroutines.CompletableDeferred
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.click
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertIsEnabled
import androidx.activity.compose.LocalOnBackPressedDispatcherOwner
import androidx.activity.OnBackPressedDispatcher
import androidx.compose.ui.test.onAllNodesWithText
import com.thompsonfabco.spoolwarden.nav.AddProfileTitle
import com.thompsonfabco.spoolwarden.drafts.DraftStore
import com.thompsonfabco.spoolwarden.net.AddResult
import com.thompsonfabco.spoolwarden.net.FilamentChoice
import com.thompsonfabco.spoolwarden.net.ReadResult
import com.thompsonfabco.spoolwarden.net.VendorChoice
import com.thompsonfabco.spoolwarden.ui.add.AddSpoolsScreen
import com.thompsonfabco.spoolwarden.ui.add.AddStep
import com.thompsonfabco.spoolwarden.ui.add.AddViewModel
import com.thompsonfabco.spoolwarden.ui.add.FakeIntakeApi
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.emptyFlow
import org.robolectric.RuntimeEnvironment
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.LocalEntryResult
import com.thompsonfabco.spoolwarden.net.ParentList
import com.thompsonfabco.spoolwarden.net.ProfileLine
import com.thompsonfabco.spoolwarden.ui.profile.ProfileField
import com.thompsonfabco.spoolwarden.ui.profile.ProfileApi
import com.thompsonfabco.spoolwarden.ui.profile.AddProfileViewModel
import com.thompsonfabco.spoolwarden.ui.profile.AddProfileScreen
import android.os.Build
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.Checkbox
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.hasTestTag
import com.thompsonfabco.spoolwarden.ui.components.MAIN_BUTTON_TAG
import androidx.compose.ui.test.isSelected
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.test.click

import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.isRoot
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.dp
import com.thompsonfabco.spoolwarden.drafts.Draft
import com.thompsonfabco.spoolwarden.net.AmsSlot
import com.thompsonfabco.spoolwarden.net.AmsUnit
import com.thompsonfabco.spoolwarden.net.CommandResult
import com.thompsonfabco.spoolwarden.net.DiscoveredServer
import com.thompsonfabco.spoolwarden.net.KlipperFound
import com.thompsonfabco.spoolwarden.net.MapStatus
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.net.PrinterDetail
import com.thompsonfabco.spoolwarden.net.PrinterReport
import com.thompsonfabco.spoolwarden.net.PrinterStatus
import com.thompsonfabco.spoolwarden.net.PrinterSummary
import com.thompsonfabco.spoolwarden.net.UnloadResult
import com.thompsonfabco.spoolwarden.net.UsageEntry
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.ui.LocalNetworkAccess
import com.thompsonfabco.spoolwarden.ui.components.LocalTopBarActions
import com.thompsonfabco.spoolwarden.ui.components.SwTopBar
import com.thompsonfabco.spoolwarden.ui.components.TopBarActions
import com.thompsonfabco.spoolwarden.ui.components.TOP_BAR_TAG
import com.thompsonfabco.spoolwarden.ui.home.HomePrintersState
import com.thompsonfabco.spoolwarden.ui.home.HomeScreen
import com.thompsonfabco.spoolwarden.ui.pair.Mismatch
import com.thompsonfabco.spoolwarden.ui.pair.MismatchSource
import com.thompsonfabco.spoolwarden.ui.pair.PairAddressScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairCertificateScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairCodeScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairField
import com.thompsonfabco.spoolwarden.ui.pair.PairFingerprintScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairMessage
import com.thompsonfabco.spoolwarden.ui.pair.PairNetworkAccessScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairStartScreen
import com.thompsonfabco.spoolwarden.ui.pair.PairUi
import com.thompsonfabco.spoolwarden.ui.pair.ScanProblem
import com.thompsonfabco.spoolwarden.ui.pair.ScannerFrame
import com.thompsonfabco.spoolwarden.ui.pair.ScannerState
import com.thompsonfabco.spoolwarden.ui.pair.Step
import com.thompsonfabco.spoolwarden.net.LoadSlot
import com.thompsonfabco.spoolwarden.net.ManualChoice
import com.thompsonfabco.spoolwarden.net.ManualMapState
import com.thompsonfabco.spoolwarden.net.ManualOfferAnswer
import com.thompsonfabco.spoolwarden.net.ManualPosition
import com.thompsonfabco.spoolwarden.net.ManualSeen
import com.thompsonfabco.spoolwarden.net.ManualStep
import com.thompsonfabco.spoolwarden.net.ManualStepPosition
import com.thompsonfabco.spoolwarden.net.PrinterEditResult
import com.thompsonfabco.spoolwarden.net.SlotSpool
import com.thompsonfabco.spoolwarden.net.LoadResult
import com.thompsonfabco.spoolwarden.ui.pair.PairTopBarOverflow
import com.thompsonfabco.spoolwarden.ui.printers.PickBackend
import com.thompsonfabco.spoolwarden.ui.printers.PickSpoolScreen
import com.thompsonfabco.spoolwarden.ui.printers.PickSpoolViewModel
import com.thompsonfabco.spoolwarden.ui.spool.SpoolSummary
import com.thompsonfabco.spoolwarden.ui.printers.CameraSource
import com.thompsonfabco.spoolwarden.ui.printers.ManualMapBackend
import com.thompsonfabco.spoolwarden.ui.printers.ManualMapScreen
import com.thompsonfabco.spoolwarden.ui.printers.ManualMapViewModel
import com.thompsonfabco.spoolwarden.ui.printers.PrinterEditBackend
import com.thompsonfabco.spoolwarden.ui.printers.EditField
import com.thompsonfabco.spoolwarden.ui.printers.PrinterEditViewModel
import com.thompsonfabco.spoolwarden.ui.printers.PrinterSettingsScreen
import com.thompsonfabco.spoolwarden.ui.printers.PrinterBackend
import com.thompsonfabco.spoolwarden.ui.printers.PrinterScreen
import com.thompsonfabco.spoolwarden.ui.printers.PrinterToolsBackend
import com.thompsonfabco.spoolwarden.ui.printers.PrinterToolsViewModel
import com.thompsonfabco.spoolwarden.ui.printers.PrinterViewModel
import com.thompsonfabco.spoolwarden.ui.printers.PrintersScreen
import com.thompsonfabco.spoolwarden.ui.printers.PrintersViewModel
import com.thompsonfabco.spoolwarden.ui.search.SearchScreen
import com.thompsonfabco.spoolwarden.ui.search.SearchViewModel
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.ui.settings.LicencesScreen
import com.thompsonfabco.spoolwarden.ui.settings.SettingsActions
import com.thompsonfabco.spoolwarden.ui.settings.SettingsFacts
import com.thompsonfabco.spoolwarden.ui.settings.SettingsGroup
import com.thompsonfabco.spoolwarden.net.HubSecurityRow
import com.thompsonfabco.spoolwarden.ui.settings.HubSecurityRows
import com.thompsonfabco.spoolwarden.ui.settings.HubSecurityStatus
import com.thompsonfabco.spoolwarden.ui.settings.HubSecurityUi
import com.thompsonfabco.spoolwarden.ui.settings.SecuritySettings
import com.thompsonfabco.spoolwarden.ui.settings.SettingsGroupPage
import com.thompsonfabco.spoolwarden.ui.settings.SettingsHub
import com.thompsonfabco.spoolwarden.ui.settings.SettingsScreen
import com.thompsonfabco.spoolwarden.ui.settings.UpdateActions
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import com.thompsonfabco.spoolwarden.update.UpdateFailure
import com.thompsonfabco.spoolwarden.update.UpdateUi
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import java.io.File
import okhttp3.OkHttpClient
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import com.thompsonfabco.spoolwarden.net.HistoryChange
import com.thompsonfabco.spoolwarden.net.HistoryRead
import com.thompsonfabco.spoolwarden.net.HistoryRecord
import com.thompsonfabco.spoolwarden.net.HistoryRevision
import com.thompsonfabco.spoolwarden.net.HistorySaved
import com.thompsonfabco.spoolwarden.net.HistorySpool
import com.thompsonfabco.spoolwarden.net.HistorySummary
import com.thompsonfabco.spoolwarden.net.IntakeHistory
import com.thompsonfabco.spoolwarden.net.RevisionProposal
import com.thompsonfabco.spoolwarden.ui.history.EditScreen
import com.thompsonfabco.spoolwarden.net.CorrectionEntry
import com.thompsonfabco.spoolwarden.net.CorrectionsWaiting
import com.thompsonfabco.spoolwarden.net.NotQueuedCorrection
import com.thompsonfabco.spoolwarden.net.ShareState
import com.thompsonfabco.spoolwarden.ui.history.CorrectionsBackend
import com.thompsonfabco.spoolwarden.ui.history.CorrectionsScreen
import com.thompsonfabco.spoolwarden.ui.history.CorrectionsViewModel
import com.thompsonfabco.spoolwarden.ui.history.HistoryBackend
import com.thompsonfabco.spoolwarden.ui.history.HistoryListScreen
import com.thompsonfabco.spoolwarden.ui.history.HistoryListViewModel
import com.thompsonfabco.spoolwarden.ui.history.RecordScreen
import com.thompsonfabco.spoolwarden.ui.history.RecordViewModel

/**
 * AUT-8 (07-accessibility 15): Home (with the Label Reader on and off, with printers loading, empty and listed), Spools, Printers, Printer and the pairing screens as they are, Add spools as rebuilt (S4.7: every step and its states), Settings as rebuilt (S4.15), drawn under the top bar that
 * names them, in light and dark at font scale 1 and 2. Data is fake (RFC 5737 addresses, `*.example`). Each later
 * screen step adds its screen here.
 */
@OptIn(ExperimentalMaterial3Api::class)
@RunWith(RobolectricTestRunner::class)
// a tall window, so nothing is scrolled out of view and every control has a touch area to measure
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
open class ScreenSemanticsTest {
    @get:Rule val rule = createComposeRule()

    /** The look every screen is drawn in; the Workbench run of AUT-8 overrides it. */
    protected open val look: Look = Look.Console

    private var dark by mutableStateOf(false)
    private var fontScale by mutableStateOf(1f)
    private var density = 1f
    private var title: String? = ""
    private val actions = TopBarActions()

    private fun host(title: String, screen: @Composable () -> Unit) {
        this.title = title
        rule.setContent {
            val base = LocalDensity.current
            density = base.density
            CompositionLocalProvider(LocalDensity provides Density(base.density, fontScale)) {
                SpoolwardenTheme(look, if (dark) Appearance.Dark else Appearance.Light) {
                    CompositionLocalProvider(LocalTopBarActions provides actions) {
                        Column(Modifier.fillMaxSize()) {
                            SwTopBar(title = title) { actions.content?.invoke(this) }
                            Box(Modifier.weight(1f)) { screen() }
                        }
                    }
                }
            }
        }
    }

    /** A screen drawn as the shell draws it with no top bar (the scanner). */
    private fun hostNoBar(screen: @Composable () -> Unit) {
        title = null
        rule.setContent {
            val base = LocalDensity.current
            density = base.density
            CompositionLocalProvider(LocalDensity provides Density(base.density, fontScale)) {
                SpoolwardenTheme(look, if (dark) Appearance.Dark else Appearance.Light) { screen() }
            }
        }
    }

    /** The audit's controls rules on every window root besides the screen's own (a dialog, a sheet). */
    private fun auditWindows(): List<String> {
        rule.waitForIdle()
        val merged = rule.onAllNodes(isRoot()).fetchSemanticsNodes()
        val unmerged = rule.onAllNodes(isRoot(), useUnmergedTree = true).fetchSemanticsNodes()
        assertTrue("a window root besides the screen is open", merged.size > 1)
        return merged.indices.drop(1).flatMap { SemanticsAudit.findings(merged[it], unmerged[it], density, title, screenRoot = false) }
    }

    /** Light and dark, font scale 1 and 2, on a dialog or sheet already open over the screen. */
    private fun auditWindowsAllFour(shows: String) {
        rule.waitForIdle()
        rule.onNodeWithText(shows).assertExists()
        for (isDark in listOf(false, true)) {
            for (scale in listOf(1f, 2f)) {
                dark = isDark
                fontScale = scale
                assertEquals("dark=$isDark fontScale=$scale", emptyList<String>(), auditWindows())
            }
        }
    }

    private fun audit(sectionTitles: List<String> = emptyList()): List<String> {
        rule.waitForIdle()
        val merged = rule.onRoot().fetchSemanticsNode()
        val unmerged = rule.onRoot(useUnmergedTree = true).fetchSemanticsNode()
        return SemanticsAudit.findings(merged, unmerged, density, title, sectionTitles)
    }

    /** Light and dark, font scale 1 and 2, on the screen already shown. */
    private fun auditAllFour(shows: String, sectionTitles: List<String> = emptyList(), controls: Boolean = true) {
        rule.waitForIdle()
        rule.onNodeWithText(shows).assertExists()
        if (controls) assertTrue("the screen has controls to audit", SemanticsAudit.clickableCount(rule.onRoot().fetchSemanticsNode()) >= 1)
        for (isDark in listOf(false, true)) {
            for (scale in listOf(1f, 2f)) {
                dark = isDark
                fontScale = scale
                assertEquals("dark=$isDark fontScale=$scale", emptyList<String>(), audit(sectionTitles))
            }
        }
    }

    private fun draft(id: String, photos: Int, hint: String, tag: String?, created: Long) = Draft(
        id = id, photos = List(photos) { File("p$it.jpg") }, hint = hint, tag = tag, weightGrams = null,
        sealed = false, readResult = null, editedItems = null, created = created,
    )

    private fun homePrinter(id: String, name: String, state: String, summary: PrinterSummary? = null) =
        Printer(id = id, name = name, model = "X1C", serial = id, ip = "192.0.2.4", configured = true, state = state, summary = summary)

    private fun showHome(
        labelReaderOff: Boolean = false,
        printers: HomePrintersState = HomePrintersState(
            printers = listOf(
                homePrinter("A1", "Workshop X1", "connected", PrinterSummary("RUNNING", 42, 72, "Benchy")),
                homePrinter("B2", "Garage Voron", "connected"),
                homePrinter("C3", "Study A1 mini", "offline"),
                homePrinter("D4", "Spare P1S", "wrong_code"),
                homePrinter("E5", "Fifth", "connected"),
            ),
        ),
        update: UpdateUi = UpdateUi(available = 3, offeredVersion = "0.5.3"),
    ) = host("Home") {
        HomeScreen(
            connection = Connection.Online("192.0.2.10"),
            drafts = listOf(
                draft("d1", 2, "3 of the grey ones", "04A1", System.currentTimeMillis() - 180_000),
                draft("d2", 1, "", null, 1_700_000_000_000L),
            ),
            update = update, printers = printers, onAddSpools = {}, onAddByHand = {}, onResumeDraft = {},
            onDiscardDraft = {}, onOpenPrinter = {}, onOpenPrinters = {}, onRefreshPrinters = {},
            onReviewCertificate = {}, onPairAgain = {}, onInstallUpdate = {}, onConfirmInstall = {},
            labelReaderOff = labelReaderOff,
        )
    }

    @Test fun home() {
        showHome()
        auditAllFour("Add by hand", listOf("Add spools", "Drafts", "Printers"))
    }

    @Test fun homeWithTheLabelReaderOff() {
        showHome(labelReaderOff = true)
        auditAllFour("Add by hand", listOf("Add spools", "Drafts", "Printers"))
        rule.onNodeWithText("Add from label photos").assertDoesNotExist()
    }

    @Test fun homeWhilePrintersLoadAndWithoutAnUpdate() {
        showHome(printers = HomePrintersState(loading = true), update = UpdateUi())
        auditAllFour("Add by hand", listOf("Add spools", "Drafts", "Printers"))
    }

    @Test fun homeWithNoPrintersAndTheHubNewerThanTheApp() {
        showHome(printers = HomePrintersState(printers = emptyList()), update = UpdateUi(serverTooNew = true))
        auditAllFour("No printers yet.", listOf("Add spools", "Drafts", "Printers"))
    }

    @Test fun spools() {
        val spool = buildJsonObject {
            put("id", 12)
            put("location", "Shelf 2")
            put("remaining_weight", 640.0)
            put("filament", buildJsonObject {
                put("name", "PolyTerra Charcoal")
                put("material", "PLA")
                put("color_hex", "2B2B2E")
                put("vendor", buildJsonObject { put("name", "Example Filaments") })
            })
        }
        val vm = SearchViewModel { _, _ -> listOf(spool) }
        host("Spools") { SearchScreen(vm, onOpenSpool = {}, onPairAgain = {}) }
        vm.setQuery("pla")
        vm.search()
        rule.waitForIdle()
        assertTrue("a result row is on screen", vm.state.value.results.isNotEmpty())
        auditAllFour("Example Filaments PolyTerra Charcoal")
    }

    @Test fun printers() {
        val backend = FakePrinters()
        val vm = PrintersViewModel(backend)
        host("Printers") { PrintersScreen(vm, onOpen = {}, onPairAgain = {}) }
        auditAllFour("Bambu Lab P1S")
        // the set-up printers with their status words and fix lines, the group of found ones, and the Klipper button
        for (shown in listOf("Workshop X1", "Garage Voron", "Study A1 mini", "Found on the network".uppercase(), "Add a printer")) {
            rule.onNodeWithText(shown, substring = true).assertExists()
        }
        rule.onNodeWithText("The printer did not accept the Access Code. Enter the Access Code again.").assertExists()
        // the overflow is in the top bar, and it is audited with it
        rule.onNodeWithContentDescription("More actions").assertExists()
    }

    @Test fun theAddBambuFormOnPhone() {
        val vm = PrintersViewModel(FakePrinters())
        host("Printers") { PrintersScreen(vm, onOpen = {}, onPairAgain = {}) }
        rule.waitForIdle()
        vm.openAdd(vm.state.value.printers.first { !it.configured })
        auditWindowsAllFour("Access Code")
    }

    @Test fun theAddKlipperFormOnPhone() {
        val vm = PrintersViewModel(FakePrinters())
        host("Printers") { PrintersScreen(vm, onOpen = {}, onPairAgain = {}) }
        rule.waitForIdle()
        vm.openAddKlipper("192.0.2.57", 7125)
        auditWindowsAllFour("Moonraker API key (optional)")
    }

    @Test fun theFindSheetOnPhone() {
        val vm = PrintersViewModel(FakePrinters())
        host("Printers") { PrintersScreen(vm, onOpen = {}, onPairAgain = {}) }
        rule.waitForIdle()
        vm.openFind()
        auditWindowsAllFour("Network to search (optional)")
    }

    @Test fun printersEmpty() {
        val vm = PrintersViewModel(FakePrinters(emptyList()))
        host("Printers") { PrintersScreen(vm, onOpen = {}, onPairAgain = {}) }
        auditAllFour("No printers yet")
    }

    private val camera = CameraSource(OkHttpClient(), "https://hub.example/hls", "https://hub.example/mjpeg", emptyMap())

    private fun showPrinter(backend: FakePrinters = FakePrinters()): Triple<PrinterViewModel, PrinterToolsViewModel, FakePrinters> {
        val vm = PrinterViewModel(backend, "ABC123", pollMs = 600_000)
        val tools = PrinterToolsViewModel(FakeTools(), "ABC123", pollMs = 600_000)
        host("Workshop X1") { PrinterScreen(vm, tools, camera, onPairAgain = {}) }
        return Triple(vm, tools, backend)
    }

    private val printerSections = listOf("Camera", "Slots", "Slot mapping", "Filament used (last 7 days)")

    @Test fun printer() {
        showPrinter()
        auditAllFour("Pause", printerSections)
        // the panels of 9.4 to 9.10 and the last row
        for (shown in listOf("Printing · benchy.3mf", "Stop print", "Turn the light off", "Hide", "AMS A", "Map slots again",
            "Map by loading filament", "Collect a report", "12.4 g · benchy.3mf · A2", "Printer settings")) {
            rule.onNodeWithText(shown, substring = true).assertExists()
        }
        rule.onNodeWithText("The nozzle temperature is abnormal.").assertExists()
        rule.onNodeWithContentDescription("More actions").assertExists()
    }

    @Test fun printerWithOneFilledButton() {
        showPrinter()
        rule.waitForIdle()
        // Pause is the main button while a print runs: no other main button is on the screen (F1.2)
        rule.onAllNodes(hasTestTag(MAIN_BUTTON_TAG)).assertCountEquals(1)
        rule.onNodeWithText("Pause").assertIsEnabled()
    }

    @Test fun printerNotConnected() {
        val backend = FakePrinters(state = "offline")
        val vm = PrinterViewModel(backend, "ABC123", pollMs = 600_000)
        val tools = PrinterToolsViewModel(FakeTools(), "ABC123", pollMs = 600_000)
        host("Workshop X1") { PrinterScreen(vm, tools, camera, onPairAgain = {}) }
        auditAllFour("Slot mapping", printerSections)
                // under the controls and under the slot mapping buttons
        rule.onAllNodesWithText("Available when the printer is connected.").assertCountEquals(2)
    }

    @Test fun printerWithTheHubNotice() {
        val backend = FakePrinters()
        val vm = PrinterViewModel(backend, "ABC123", pollMs = 600_000)
        val tools = PrinterToolsViewModel(FakeTools(ApiError(401, "unauthorized", "no")), "ABC123", pollMs = 600_000)
        backend.failWith = ApiError(401, "unauthorized", "no")
        host("Workshop X1") { PrinterScreen(vm, tools, camera, onPairAgain = {}) }
        rule.waitForIdle()
        rule.onNodeWithText("This phone is no longer paired with the Hub.").assertExists()
        auditAllFour("This phone is no longer paired with the Hub.")
    }

    @Test fun theStopDialog() {
        val (vm) = showPrinter()
        rule.waitForIdle()
        vm.askStop()
        auditWindowsAllFour("Stop the print?")
        rule.onNodeWithText("Stop benchy.3mf on Workshop X1? It cannot be resumed.").assertExists()
    }

    @Test fun theStopDialogOfAPrinterWithNoJobName() {
        val (vm) = showPrinter(FakePrinters(job = ""))
        rule.waitForIdle()
        vm.askStop()
        auditWindowsAllFour("Stop the print?")
        rule.onNodeWithText("Stop the print on Workshop X1? It cannot be resumed.").assertExists()
    }

    @Test fun theMapSlotsDialog() {
        val (_, tools) = showPrinter()
        rule.waitForIdle()
        tools.askMap()
        auditWindowsAllFour("Map the slots of Workshop X1?")
    }

    @Test fun thePutItBackDialog() {
        val (_, tools) = showPrinter()
        rule.waitForIdle()
        tools.askUndo(tools.state.value.usage.first { it.spoolId != null })
        auditWindowsAllFour("Put it back on the spool?")
    }

    @Test fun theSlotSheetOfAnInventorySpool() {
        showPrinter()
        rule.waitForIdle()
        rule.onNodeWithText("PLA · PolyTerra Charcoal Black").performClick()
        auditWindowsAllFour("Open spool")
        rule.onNodeWithText("Unload").assertExists()
    }

    @Test fun theSlotSheetOfAnEmptySlot() {
        showPrinter()
        rule.waitForIdle()
        rule.onNodeWithText("Empty").performClick()
        auditWindowsAllFour("This slot is empty.")
        rule.onNodeWithText("Load a spool").assertExists()
    }

    @Test fun theUnloadDialog() {
        val (vm) = showPrinter()
        rule.waitForIdle()
        vm.askUnload(vm.state.value.status!!.ams.first().slots.first { it.spool != null })
        rule.waitForIdle()
        auditWindowsAllFour("Unload from A1?")
    }

    @Test fun theUnloadDialogOfASpoolWithNoPreviousPlace() {
        val (vm) = showPrinter(FakePrinters(unloadPlace = ""))
        rule.waitForIdle()
        vm.askUnload(vm.state.value.status!!.ams.first().slots.first { it.spool != null })
        rule.waitForIdle()
        auditWindowsAllFour("Unload from A1?")
        rule.onNodeWithText("It goes back to its previous place.", substring = true).assertExists()
    }

    private fun showSettings(family: String = "bambu", openAccessCode: Boolean = false): PrinterEditViewModel {
        val backend = FakePrinters()
        val vm = PrinterViewModel(backend, "ABC123", pollMs = 600_000)
        val edit = PrinterEditViewModel(FakeEdit(), "ABC123", family)
        host("Printer settings") {
            PrinterSettingsScreen(vm, edit, onPairAgain = {}, onForgotten = {}, openAccessCode = openAccessCode)
        }
        return edit
    }

    @Test fun aRefusedAccessCodeOpensSettingsWithReplaceAccessCodeAlreadyOpen() {
        showSettings(openAccessCode = true)
        auditWindowsAllFour("Replace Access Code: Workshop X1")
    }

    @Test fun replaceAccessCodeOpensOnceAndNotAgainAfterItIsClosed() {
        var ask by mutableStateOf(true)
        val edit = PrinterEditViewModel(FakeEdit(), "ABC123", "bambu")
        val vm = PrinterViewModel(FakePrinters(), "ABC123", pollMs = 600_000)
        host("Printer settings") {
            PrinterSettingsScreen(vm, edit, onPairAgain = {}, onForgotten = {}, openAccessCode = ask)
        }
        rule.waitForIdle()
        assertNotNull("opened on arrival", edit.state.value.dialog)
        edit.close()
        rule.waitForIdle()
        // the screen is asked again (the route's argument changes and returns): the dialog stays closed
        rule.runOnUiThread { ask = false }
        rule.waitForIdle()
        rule.runOnUiThread { ask = true }
        rule.waitForIdle()
        assertNull("not opened a second time", edit.state.value.dialog)
    }

    @Test fun aReplacedAccessCodeSaysSoInWords() {
        val printer = Printer(id = "ABC123", name = "Workshop X1", serial = "ABC123", configured = true, state = "connected")
        val backend = object : PrinterEditBackend {
            override suspend fun editPrinter(id: String, changes: JsonObject) = PrinterEditResult(printer, changes.keys.toList(), null)
            override suspend fun removePrinter(id: String) = Unit
        }
        val edit = PrinterEditViewModel(backend, "ABC123", "bambu")
        val vm = PrinterViewModel(FakePrinters(), "ABC123", pollMs = 600_000)
        host("Printer settings") { PrinterSettingsScreen(vm, edit, onPairAgain = {}, onForgotten = {}) }
        rule.waitForIdle()
        rule.runOnUiThread { edit.open(EditField.ACCESS_CODE); edit.submit("12345678") }
        rule.waitForIdle()
        rule.onNodeWithText("Access Code replaced.").assertExists()
    }

    @Test fun aWrongCodeRowOpensItsPrinterToReplaceTheCode() {
        var replaced: String? = null
        var opened: String? = null
        val vm = PrintersViewModel(FakePrinters())
        host("Printers") { PrintersScreen(vm, onOpen = { opened = it }, onPairAgain = {}, onReplaceCode = { replaced = it }) }
        rule.waitForIdle()
        rule.onNodeWithText("Study A1 mini").performClick()
        assertEquals("GHI789", replaced)
        assertNull(opened)
        rule.onNodeWithText("Workshop X1").performClick()
        assertEquals("ABC123", opened)
    }

    private class FakePick(private val writeError: Exception? = null) : PickBackend {
        override suspend fun tag(uid: String): JsonObject? = null
        override suspend fun search(query: String, sealedOnly: Boolean) = listOf(
            buildJsonObject {
                put("id", 214)
                put("filament", buildJsonObject {
                    put("name", "PolyTerra Charcoal")
                    put("material", "PLA")
                    put("color_hex", "2B2B2E")
                    put("vendor", buildJsonObject { put("name", "Example Filaments") })
                })
                put("remaining_weight", 620.0)
            },
        )
        override suspend fun load(printerId: String, label: String, spoolId: Int, dryRun: Boolean): LoadResult {
            if (!dryRun) writeError?.let { throw it }
            return LoadResult(slot = com.thompsonfabco.spoolwarden.net.LoadSlot(label, 0, 0), nozzleMm = 0.4)
        }
    }

    private fun showPick(writeError: Exception? = null): PickSpoolViewModel {
        val vm = PickSpoolViewModel(FakePick(writeError), "ABC123", "A4")
        host("Printers") { PickSpoolScreen(vm, "Workshop X1", "A4", onLoaded = {}, onPairAgain = {}) }
        return vm
    }

    @Test fun pickASpoolForASlotBeforeASearch() {
        showPick()
        auditAllFour("Or hold the spool's tag to the back of the phone.")
        rule.onNodeWithText("Load into Workshop X1, slot A4").assertExists()
    }

    @Test fun pickASpoolForASlotWithResults() {
        val vm = showPick()
        rule.waitForIdle()
        vm.setQuery("poly")
        vm.search()
        rule.waitForIdle()
        auditAllFour("Example Filaments PolyTerra Charcoal")
    }

    @Test fun aTagLinkedToNoSpoolOnPickASpool() {
        val vm = showPick()
        rule.waitForIdle()
        vm.onTag("4:77:90:f")
        rule.waitForIdle()
        auditAllFour("This tag is not linked to a spool yet. Search for the spool instead.")
    }

    @Test fun thePreviewAfterALostAnswerOffersTheOpenPrinterAndDone() {
        val vm = showPick(ApiError(0, "offline", "x"))
        rule.waitForIdle()
        val spool = SpoolSummary(214, "Example Filaments", "PolyTerra Charcoal", "PLA", "2B2B2E", null, 620.0)
        vm.pick(spool)
        rule.waitForIdle()
        vm.confirm()
        rule.waitForIdle()
        auditWindowsAllFour(androidx.test.core.app.ApplicationProvider.getApplicationContext<android.content.Context>().getString(R.string.spool_load_dropped))
        rule.onNodeWithText("Open the printer").assertExists()
        rule.onNodeWithText("Done").assertExists()
        rule.onNodeWithText("Load").assertIsNotEnabled()
    }

    @Test fun thePreviewOfALoadIntoTheSlot() {
        val vm = showPick()
        rule.waitForIdle()
        vm.pick(SpoolSummary(214, "Example Filaments", "PolyTerra Charcoal", "PLA", "2B2B2E", null, 620.0))
        rule.waitForIdle()
        auditWindowsAllFour("Load into Workshop X1, slot A4?")
    }

    @Test fun thePairingOverflowOffersSettings() {
        var opened = false
        host("Pair with your Hub") { PairTopBarOverflow { opened = true } }
        rule.waitForIdle()
        rule.onNodeWithContentDescription("More actions").performClick()
        rule.waitForIdle()
        rule.onNodeWithText("Settings").performClick()
        assertTrue(opened)
    }

    @Test fun printerSettings() {
        showSettings()
        auditAllFour("Name")
        for (shown in listOf("Workshop X1", "Address", "192.0.2.40", "Access Code", "Set", "Certificate", "Pinned", "Forget printer")) {
            rule.onNodeWithText(shown, substring = true).assertExists()
        }
    }

    @Test fun printerSettingsDialogs() {
        val edit = showSettings()
        rule.waitForIdle()
        for ((field, shown) in listOf(
            EditField.NAME to "Rename printer",
            EditField.ADDRESS to "Change address: Workshop X1",
            EditField.ACCESS_CODE to "Replace Access Code: Workshop X1",
            EditField.TRUST_CERT to "Forget the certificate of Workshop X1?",
        )) {
            edit.open(field)
            auditWindowsAllFour(shown)
            edit.close()
            rule.waitForIdle()
        }
    }

    @Test fun printerSettingsFieldError() {
        val edit = showSettings()
        rule.waitForIdle()
        edit.open(EditField.NAME)
        edit.submit("  ")
        auditWindowsAllFour("Enter a name.")
    }

    @Test fun forgetPrinterDialog() {
        val edit = showSettings()
        rule.waitForIdle()
        edit.askForget()
        auditWindowsAllFour("Forget Workshop X1?")
    }

    @Test fun mapByLoadingFilament() {
        val vm = ManualMapViewModel(FakeManual(), "ABC123", pollMs = 600_000)
        host("Map by loading filament") { ManualMapScreen(vm, "Workshop X1", onBack = {}, onPairAgain = {}) }
        auditAllFour("Load any filament into slot 1 of AMS A.", listOf("Slots"))
        for (shown in listOf("Did you load slot 1?", "Yes", "No, I loaded another one", "Skip slot A1", "Stop", "A1: not answered yet")) {
            rule.onNodeWithText(shown, substring = true).assertExists()
        }
    }

    @Test fun mapByLoadingFilamentStopQuestion() {
        val vm = ManualMapViewModel(FakeManual(), "ABC123", pollMs = 600_000)
        host("Map by loading filament") { ManualMapScreen(vm, "Workshop X1", onBack = {}, onPairAgain = {}) }
        rule.waitForIdle()
        vm.askStop()
        auditWindowsAllFour("Stop mapping Workshop X1?")
    }

    @Test fun mapByLoadingFilamentWhichOne() {
        val vm = ManualMapViewModel(FakeManual(), "ABC123", pollMs = 600_000)
        host("Map by loading filament") { ManualMapScreen(vm, "Workshop X1", onBack = {}, onPairAgain = {}) }
        rule.waitForIdle()
        vm.openOther()
        auditWindowsAllFour("Which one did you load?")
    }

    private val hub = SettingsHub("Workshop Hub", "192.0.2.10:8443", "AB12".repeat(16), "0.5.3")
    private fun facts(update: UpdateUi = UpdateUi(), paired: Boolean = true) = SettingsFacts(
        appearance = Appearance.System, hub = hub.takeIf { paired }, hubState = HubState.Connected, update = update,
        appVersion = "0.5.2", developer = true,
    )
    private fun actions(skip: Boolean = false) = SettingsActions(
        onAppearance = {}, skipFingerprintCheck = skip, onSkipFingerprintCheck = {}, onPairAgain = {}, onForget = {},
        setupUrl = { "https://192.0.2.10:8443/setup" },
        update = UpdateActions(install = {}, cancel = {}, openSettings = {}, tapToInstall = {}, tryAgain = {}),
        onCheckForUpdates = {}, onSimulateTag = {},
    )
    private fun group(title: String, group: SettingsGroup, facts: SettingsFacts = facts()) =
        host(title) { SettingsGroupPage(group, facts, actions()) }

    /** The title the app's top bar shows on the catalog route: the shell reads the same resource. */
    private fun catalogTitle() = RuntimeEnvironment.getApplication().getString(AddProfileTitle)

    @Test fun catalogLine() {
        val vm = AddProfileViewModel(FakeCatalog(refuse = false))
        host(catalogTitle()) { AddProfileScreen(vm, onBack = {}, onSaved = {}, onPairAgain = {}) }
        rule.waitForIdle()
        // the lines and "Change parent" moved to the Slicer presets screen (S4.14)
        rule.onNodeWithText("Existing lines").assertDoesNotExist()
        rule.onNodeWithText("Change parent").assertDoesNotExist()
        auditAllFour("Add", CATALOG_SECTIONS)
    }

    @Test fun catalogLineWhileSavingBlocksBack() {
        val gate = CompletableDeferred<Unit>()
        val vm = AddProfileViewModel(FakeCatalog(refuse = false, gate = gate))
        val toast = SwToastState()
        var left = 0
        var saved = 0
        var dispatcher: OnBackPressedDispatcher? = null
        host(catalogTitle()) {
            dispatcher = LocalOnBackPressedDispatcherOwner.current?.onBackPressedDispatcher
            CompositionLocalProvider(LocalToast provides toast) {
                Box {
                    AddProfileScreen(vm, onBack = { left++ }, onSaved = { saved++ }, onPairAgain = {})
                    SwToastHost(toast, Modifier.align(Alignment.BottomCenter))
                }
            }
        }
        fillCatalog(vm)
        vm.save() // the Hub does not answer until the gate opens
        rule.waitForIdle()
        rule.runOnUiThread { dispatcher!!.onBackPressed() }
        rule.waitForIdle()
        rule.onNodeWithText("Leave without saving?").assertDoesNotExist()
        rule.onNodeWithText("Saving to the catalog… wait for the Hub's answer.").assertExists()
        assertEquals("Back does not leave while saving", 0, left)
        assertEquals(0, saved)
        gate.complete(Unit)
        rule.waitForIdle()
        assertEquals(1, saved)
    }

    @Test fun catalogLineKeepsItsFailureWhenTheScreenComesBackUnchanged() {
        val vm = AddProfileViewModel(FakeCatalog(refuse = false, failure = FingerprintMismatch("aa", "bb")))
        var round by mutableStateOf(0)
        host(catalogTitle()) {
            // a new composition of the screen over the same view model, as after "Review the certificate"
            key(round) { AddProfileScreen(vm, onBack = {}, onSaved = {}, onPairAgain = {}, paired = true) }
        }
        fillCatalog(vm)
        vm.save()
        rule.waitForIdle()
        rule.onNodeWithText("certificate has changed", substring = true).assertExists()
        round++
        rule.waitForIdle()
        rule.onNodeWithText("certificate has changed", substring = true).assertExists()
    }

    @Test fun catalogLineClearsAFailureWhenThePhoneBecomesPaired() {
        val vm = AddProfileViewModel(FakeCatalog(refuse = false, failure = ApiError(401, "unauthorized", "x")))
        var paired by mutableStateOf(false)
        host(catalogTitle()) { AddProfileScreen(vm, onBack = {}, onSaved = {}, onPairAgain = {}, paired = paired) }
        fillCatalog(vm)
        vm.save()
        rule.waitForIdle()
        rule.onAllNodesWithText("This phone is no longer paired with the Hub.").assertCountEquals(2)
        paired = true
        rule.waitForIdle()
        rule.onNodeWithText("This phone is no longer paired with the Hub.").assertDoesNotExist()
    }

    @Test fun catalogLineWithoutAPairingKeepsTheFormAndShowsTheHubNotice() {
        val vm = AddProfileViewModel(FakeCatalog(refuse = false))
        host(catalogTitle()) { AddProfileScreen(vm, onBack = {}, onSaved = {}, onPairAgain = {}, paired = false) }
        fillCatalog(vm)
        rule.waitForIdle()
        rule.onNodeWithText("This phone is no longer paired with the Hub.").assertExists()
        rule.onNodeWithText("Add").assertIsNotEnabled()
        rule.onNodeWithText("Example Filaments").assertExists()
        auditAllFour("Add", CATALOG_SECTIONS)
    }

    private fun fillCatalog(vm: AddProfileViewModel) {
        vm.set(ProfileField.Vendor, "Example Filaments")
        vm.set(ProfileField.Line, "PolyTerra")
        vm.set(ProfileField.Material, "PLA")
    }

    @Test fun catalogLineRefused() {
        val vm = AddProfileViewModel(FakeCatalog(refuse = true))
        host(catalogTitle()) { AddProfileScreen(vm, onBack = {}, onSaved = {}, onPairAgain = {}) }
        fillCatalog(vm)
        vm.set(ProfileField.Density, "9")
        vm.save()
        rule.waitForIdle()
        rule.onNodeWithText("The Hub could not use these values:").assertExists()
        // the notice lists the problem and the Density field carries it again under itself
        assertEquals(2, rule.onAllNodesWithText(DENSITY_PROBLEM, substring = true).fetchSemanticsNodes().size)
        auditAllFour("Add", CATALOG_SECTIONS)
    }

    // ---- Add spools (S4.7): every step and its states, drawn under the top bar "Add spools" ----

    private val addApi = FakeIntakeApi()

    private fun addVm(manual: Boolean = false): AddViewModel {
        val dir = kotlin.io.path.createTempDirectory("add-drafts").toFile().also { it.deleteOnExit() }
        return AddViewModel(
            addApi, DraftStore(dir), taps = emptyFlow(), prepare = { it }, io = Dispatchers.Unconfined, manual = manual,
        )
    }

    private fun addItem(name: String = "PolyTerra PLA Charcoal Black", material: String = "PLA", estimated: Boolean = false, count: Int = 1) =
        buildJsonObject {
            put("vendor", "Example Filaments")
            put("name", name)
            put("material", material)
            put("color_hex", "2B2B2E")
            put("net", 1000)
            put("tare", 250)
            put("count", count)
            put("sealed", true)
            put("sealed_reason", "in a vacuum bag")
            put("existing_filament_id", 41)
            put("estimates", JsonArray(if (estimated) listOf(JsonPrimitive("tare")) else emptyList()))
        }

    /** The step the add's destination shows: the stack follows the draft, as the app's does. */
    private var addStep by mutableStateOf(AddStep.Photos)

    private fun addHost(vm: AddViewModel, camera: @Composable (Int, (ByteArray) -> Unit) -> Unit = { _, _ -> Text("camera") }) {
        addStep = AddStep.Photos
        host(RuntimeEnvironment.getApplication().getString(R.string.home_add_title)) {
            AddSpoolsScreen(
                vm, addStep, onStep = { addStep = it }, onPop = { }, onClose = {}, onDone = {}, onAddMore = {}, onPairAgain = {},
                onAddByHand = {}, onAddCatalogLine = { _, _, _ -> }, onOpenRecord = {}, camera = camera,
            )
        }
    }

    /** Takes [photos] photos and reads [items]: the view model ends on Check the spools. */
    private fun AddViewModel.readItems(vararg items: JsonObject, photos: Int = 1) {
        addApi.readResults += ReadResult(JsonArray(items.toList()), listOf("Is the grey one PLA or PETG?"), null, null, "r1")
        repeat(photos) { addPhoto(byteArrayOf(1, 2, 3)) }
        rule.waitForIdle()
        read()
        rule.waitForIdle()
    }

    @Test fun addPhotosBeforeTheFirstPhoto() {
        val vm = addVm()
        addHost(vm)
        rule.waitForIdle()
        rule.onNodeWithText("Take at least one photo first.").assertExists()
        auditAllFour("Take at least one photo first.", listOf("Photos"))
    }

    @Test fun addPhotosWithoutTheCameraPermissionOffersToAllowIt() {
        val vm = addVm()
        addStep = AddStep.Photos
        host(RuntimeEnvironment.getApplication().getString(R.string.home_add_title)) {
            AddSpoolsScreen(
                vm, addStep, onStep = { addStep = it }, onPop = { }, onClose = {}, onDone = {}, onAddMore = {}, onPairAgain = {},
                onAddByHand = {}, onAddCatalogLine = { _, _, _ -> }, onOpenRecord = {},
            )
        }
        rule.waitForIdle()
        rule.onNodeWithText("The camera is needed to photograph labels.").assertExists()
        auditAllFour("Allow camera", listOf("Photos"))
    }

    @Test fun addPhotosWithPhotosAndATag() {
        val vm = addVm()
        addHost(vm)
        vm.addPhoto(byteArrayOf(1))
        vm.addPhoto(byteArrayOf(2))
        vm.onTag("04A1B2")
        rule.waitForIdle()
        vm.setSealed(false)
        rule.waitForIdle()
        rule.onNodeWithText("Read labels (2 photos)").assertExists()
        auditAllFour("Remove", listOf("Photos"))
    }

    @Test fun addPhotoViewer() {
        val vm = addVm()
        vm.addPhoto(byteArrayOf(1))
        vm.addPhoto(byteArrayOf(2))
        addHost(vm)
        rule.waitForIdle()
        rule.onNodeWithContentDescription("Photo 2").performTouchInput { click(Offset(width * 0.75f, height * 0.75f)) }
        rule.waitForIdle()
        auditWindowsAllFour("Photo 2 of 2")
    }

    @Test fun addPhotosWhileTheHubReads() {
        val vm = addVm()
        addHost(vm)
        vm.addPhoto(byteArrayOf(1))
        rule.waitForIdle()
        addApi.gate = CompletableDeferred()
        vm.read()
        rule.waitForIdle()
        rule.onNodeWithText("Cancel reading").assertExists()
        auditAllFour("Cancel reading", listOf("Photos"))
        addApi.gate?.complete(Unit)
        addApi.gate = null
    }

    @Test fun addPhotosAfterAReadThatFailed() {
        val vm = addVm()
        addHost(vm)
        vm.addPhoto(byteArrayOf(1))
        rule.waitForIdle()
        addApi.readFailures += ApiError(429, "rate_limited", "x")
        vm.read()
        rule.waitForIdle()
        rule.onNodeWithText("The Label Reader is busy. Wait a minute, then try again.").assertExists()
        auditAllFour("Your photos and edits are kept.", listOf("Photos"))
    }

    @Test fun addCheckTheSpools() {
        val vm = addVm()
        addHost(vm)
        vm.readItems(addItem(estimated = true), addItem(name = "", material = "", count = 2), addItem(name = "PolyLite"), photos = 2)
        rule.onNodeWithText("The Label Reader asks:").assertExists()
        rule.onNodeWithText("3 spools · 1 value estimated · 1 spool needs fields").assertExists()
        auditAllFour("Back to photos", listOf("Check the spools"))
    }

    @Test fun addCheckWithAPanelOpenOnTheHandPath() {
        addApi.filamentList = { listOf(FilamentChoice(41, "Example Filaments", "PolyTerra Charcoal", "PLA", colorHex = "2B2B2E", spools = 3)) }
        addApi.vendorList = listOf(VendorChoice(1, "Example Filaments", 250.0))
        val vm = addVm(manual = true)
        addHost(vm)
        rule.waitForIdle()
        rule.onNodeWithText("Example Filaments PolyTerra Charcoal").performClick()
        rule.waitForIdle()
        rule.onNodeWithText("Add another filament").assertExists()
        auditAllFour("Add another filament", listOf("Check the spools"))
    }

    @Test fun addCheckOnTheHandPathBeforeAnyPick() {
        addApi.filamentList = { emptyList() }
        val vm = addVm(manual = true)
        addHost(vm)
        rule.waitForIdle()
        rule.onNodeWithText("No filament matches. Use New filament.").assertExists()
        auditAllFour("Find the filament", listOf("Check the spools", "Find the filament"))
    }

    @Test fun addCheckWhenNothingWasFound() {
        val vm = addVm()
        addHost(vm)
        vm.readItems()
        rule.onNodeWithText("No spools found in these photos").assertExists()
        auditAllFour("No spools found in these photos", listOf("Check the spools"))
    }

    @Test fun addCheckWithTheHubsWarningThatTheSpoolsWereAddedBefore() {
        val vm = addVm()
        addHost(vm)
        vm.readItems(addItem())
        vm.preview()
        rule.waitForIdle()
        addApi.addFailures += ApiError(0, "offline", "x")
        vm.confirm()
        rule.waitForIdle()
        rule.onNodeWithText("These spools may have been added already: the connection was lost before the Hub answered. Check the inventory before adding them again.").assertExists()
        auditAllFour("Back to photos", listOf("Check the spools"))
    }

    @Test fun addPreview() {
        val vm = addVm()
        addHost(vm)
        vm.readItems(addItem(count = 2), addItem(name = "PolyLite"))
        addApi.addResults += AddResult(emptyList(), listOf("2 spools of Example Filaments PolyTerra into Shelf 2"), true)
        vm.preview()
        rule.waitForIdle()
        rule.onNodeWithText("Add 3 spools").assertExists()
        auditAllFour("Nothing is saved yet.", listOf("Preview", "What the Hub will do"))
    }

    @Test fun addPreviewWhileTheHubChecks() {
        val vm = addVm()
        addHost(vm)
        vm.readItems(addItem())
        addApi.gate = CompletableDeferred()
        vm.preview()
        rule.waitForIdle()
        rule.onNodeWithText("Checking with the Hub…").assertExists()
        auditAllFour("Checking with the Hub…", listOf("Preview"))
        addApi.gate?.complete(Unit)
        addApi.gate = null
    }

    @Test fun addPreviewWithAProblemFromTheHub() {
        val vm = addVm()
        addHost(vm)
        vm.readItems(addItem())
        addApi.addFailures += ApiError(400, "bad_request", "Example Filaments PolyTerra PLA Charcoal Black: net must be a positive number")
        vm.preview()
        rule.waitForIdle()
        rule.onNodeWithText("Fix").assertExists()
        auditAllFour("Fix", listOf("Preview"))
    }

    @Test fun addPreviewWhileTheAddRuns() {
        val vm = addVm()
        addHost(vm)
        vm.readItems(addItem())
        vm.preview()
        rule.waitForIdle()
        addApi.gate = CompletableDeferred()
        vm.confirm()
        rule.waitForIdle()
        rule.onNodeWithText("Adding to the inventory…").assertExists()
        auditAllFour("Adding to the inventory…", listOf("Preview"))
        addApi.gate?.complete(Unit)
        addApi.gate = null
    }

    @Test fun addPreviewAsksBeforeAddingAgain() {
        val vm = addVm()
        addHost(vm)
        vm.readItems(addItem())
        vm.preview()
        rule.waitForIdle()
        addApi.addFailures += ApiError(0, "offline", "x")
        vm.confirm()
        rule.waitForIdle()
        vm.preview()
        rule.waitForIdle()
        vm.confirm()
        rule.waitForIdle()
        // a phone shows the dialog as a sheet: its words and buttons, light and dark at font scale 1 and 2
        for (isDark in listOf(false, true)) for (scale in listOf(1f, 2f)) {
            dark = isDark
            fontScale = scale
            rule.waitForIdle()
            for (text in listOf("Add these spools again?", "Cancel", "Add again")) rule.onNodeWithText(text).assertExists()
            rule.onNodeWithText("Add again").assertHeightIsAtLeast(44.dp)
        }
    }

    @Test fun addSpoolsAdded() {
        val vm = addVm()
        addHost(vm)
        vm.onTag("04A1B2")
        vm.readItems(addItem())
        vm.preview()
        rule.waitForIdle()
        addApi.addResults += AddResult(listOf(212), listOf("Added 1 spool"), false, "h-9")
        vm.confirm()
        rule.waitForIdle()
        rule.onNodeWithText("Open in Recently added").assertExists()
        auditAllFour("Open in Recently added", listOf("Spools added"))
    }

    @Test fun settings() {
        host("Settings") { SettingsScreen(facts(UpdateUi(available = 7, offeredVersion = "0.5.3")), onOpen = {}) }
        auditAllFour("Hub connection")
    }

    @Test @Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w1000dp-h8000dp")
    fun settingsInTwoPanes() {
        val facts = facts()
        host("Settings") { SettingsScreen(facts, onOpen = {}, detail = { SettingsGroupPage(it, facts, actions()) }) }
        auditAllFour("These choices are kept on this phone only.")
        rule.onNode(hasText("Appearance") and hasClickAction() and isSelected()).assertExists()
    }

    @Test fun settingsAppearance() {
        group("Appearance", SettingsGroup.Appearance)
        auditAllFour("These choices are kept on this phone only.")
    }

    @Test fun settingsHub() {
        group("Hub connection", SettingsGroup.Hub)
        auditAllFour("Forget this Hub")
    }

    @Test fun settingsHubNotPaired() {
        group("Hub connection", SettingsGroup.Hub, facts(paired = false))
        auditAllFour("No Hub is paired.")
    }

    @Test fun settingsUpdatesOffered() {
        group("App updates", SettingsGroup.Updates, facts(UpdateUi(available = 7, offeredVersion = "0.5.3", checked = true)))
        auditAllFour("Install update")
    }

    @Test fun settingsUpdatesUpToDate() {
        group("App updates", SettingsGroup.Updates, facts(UpdateUi(checked = true)))
        auditAllFour("This app is up to date.")
    }

    @Test fun settingsUpdatesDownloading() {
        group("App updates", SettingsGroup.Updates, facts(UpdateUi(available = 7, busy = true, progress = 42)))
        auditAllFour("Downloading… 42 %")
    }

    @Test fun settingsUpdatesWaiting() {
        group("App updates", SettingsGroup.Updates, facts(UpdateUi(available = 7, confirmPending = true)))
        auditAllFour("Tap to install")
    }

    @Test fun settingsUpdatesSignatureRefused() {
        group(
            "App updates", SettingsGroup.Updates,
            facts(UpdateUi(available = 7, failure = UpdateFailure.Signature, error = "refused")),
        )
        auditAllFour("What this means")
    }

    @Test fun settingsUpdatesFailed() {
        group("App updates", SettingsGroup.Updates, facts(UpdateUi(available = 7, failure = UpdateFailure.Storage, error = "storage")))
        auditAllFour("Try again")
    }

    @Test fun settingsUpdatesNeedsPermission() {
        group("App updates", SettingsGroup.Updates, facts(UpdateUi(available = 7, needsPermission = true)))
        auditAllFour("Open settings")
    }

    @Test fun settingsUpdatesInstalling() {
        group("App updates", SettingsGroup.Updates, facts(UpdateUi(available = 7, installing = true, confirmPending = true)))
        auditAllFour("Tap Install in the window Android shows.")
    }

    @Test fun settingsUpdatesHubNewer() {
        group(
            "App updates", SettingsGroup.Updates,
            facts(UpdateUi(available = 7, serverTooNew = true, checked = true, offeredVersion = "0.5.3")),
        )
        auditAllFour("Install update")
    }

    @Test fun settingsUpdatesWritingCannotBeCancelled() {
        group("App updates", SettingsGroup.Updates, facts(UpdateUi(available = 7, busy = true, writing = true)))
        auditAllFour("Handing the update to Android. This can't be cancelled.")
    }

    @Test fun settingsUpdatesNotPaired() {
        group("App updates", SettingsGroup.Updates, facts(paired = false))
        auditAllFour("Check for updates")
    }

    @Test fun settingsHubWithTheFingerprintCheckOff() {
        host("Security") { SettingsGroupPage(SettingsGroup.Security, facts(), actions(skip = true)) }
        auditAllFour("Needs a look")
    }

    @Test fun settingsSecurity() {
        group("Security", SettingsGroup.Security)
        auditAllFour("Look for app updates by itself")
    }

    @Test fun settingsSecurityWithNoHub() {
        group("Security", SettingsGroup.Security, facts(paired = false))
        auditAllFour("Check the fingerprint when pairing by address")
    }

    @Test fun settingsSecurityWithHubRows() {
        val rows = listOf(
            HubSecurityRow("trusted", "bool", "ok", JsonPrimitive(true)),
            HubSecurityRow("lan", "list", "unknown"),
            HubSecurityRow("push", "bool", "governed"),
        )
        host("Security") {
            SecuritySettings(skipFingerprintCheck = false, onSkipFingerprintCheck = {}) {
                HubSecurityRows(HubSecurityUi(HubSecurityStatus.Shown, rows), paired = true, setupUrl = { null })
            }
        }
        auditAllFour("Set by Enterprise policy")
    }

    /** A dialog opened from a Settings page, in light and dark at font scale 1 and 2: its words and buttons are there and reachable. */
    private fun dialogShows(open: String, vararg shown: String) {
        rule.waitForIdle()
        rule.onNodeWithText(open).performClick()
        rule.waitForIdle()
        for (isDark in listOf(false, true)) for (scale in listOf(1f, 2f)) {
            dark = isDark
            fontScale = scale
            rule.waitForIdle()
            for (text in shown) rule.onNodeWithText(text).assertExists()
            for (button in shown.takeLast(2).filter { it.length < 24 }) rule.onNodeWithText(button).assertHeightIsAtLeast(44.dp) // Material grows the touch slot to 48
        }
    }

    @Test fun skipTheFingerprintCheckDialog() {
        group("Security", SettingsGroup.Security)
        dialogShows("Check the fingerprint when pairing by address", "Skip the fingerprint check?", "Only do this on a network you trust.", "Cancel", "Skip the check")
    }

    @Test fun forgetTheHubDialog() {
        group("Hub connection", SettingsGroup.Hub)
        dialogShows("Forget this Hub", "Forget Workshop Hub?", "Cancel", "Forget")
    }

    @Test fun whatThisMeansDialog() {
        group(
            "App updates", SettingsGroup.Updates,
            facts(UpdateUi(available = 7, failure = UpdateFailure.Signature, error = "refused")),
        )
        dialogShows("What this means", "An update signed with a different key", "Close")
    }

    @Test fun settingsLicences() {
        host("Licences") { LicencesScreen() }
        rule.waitUntil(timeoutMillis = WAIT_MS) {
            rule.onAllNodesWithText("The Android app").fetchSemanticsNodes().isNotEmpty()
        }
        auditAllFour("Show the GPL-3.0 text")
    }

    @Test fun settingsDeveloper() {
        group("Developer", SettingsGroup.Developer)
        auditAllFour("Simulate a tag tap")
    }

    private val fp = "0123456789abcdef".repeat(4)

    @Test fun pairNetworkAccess() {
        host("Pair with your Hub") { PairNetworkAccessScreen(LocalNetworkAccess(false, false, {}, {}), "0.5.2") }
        auditAllFour("Allow")
    }

    @Test fun pairStart() {
        val hub = DiscoveredServer("Workshop Hub", "192.0.2.10", 8710)
        host("Pair with your Hub") {
            PairStartScreen(PairUi(), listOf(hub), "0.5.2", onScan = {}, onPick = {}, onEnterAddress = {}, unpairedBanner = true)
        }
        auditAllFour("Scan QR code")
    }

    @Test fun pairStartSearchingWithAFailure() {
        host("Pair with your Hub") {
            PairStartScreen(
                PairUi(error = PairMessage.Res(R.string.pair_error_not_code)), emptyList(), "0.5.2",
                onScan = {}, onPick = {}, onEnterAddress = {},
            )
        }
        auditAllFour("Scan QR code")
    }

    @Test fun pairStartConnecting() {
        host("Pair with your Hub") {
            PairStartScreen(PairUi(busy = true), emptyList(), "0.5.2", onScan = {}, onPick = {}, onEnterAddress = {})
        }
        auditAllFour("Connecting…")
    }

    @Test fun pairAddress() {
        host("Pair with your Hub") {
            PairAddressScreen(
                PairUi(step = Step.Address, host = "192.0.2.10", error = PairMessage.Res(R.string.pair_address_error_port), errorField = PairField.Port),
                onSubmit = { _, _ -> }, onBack = {},
            )
        }
        auditAllFour("Enter the Hub's address")
    }

    @Test fun pairAddressWithAConnectionFailure() {
        host("Pair with your Hub") {
            PairAddressScreen(
                PairUi(step = Step.Address, host = "hub.example", error = PairMessage.Res(R.string.common_hub_unreachable)),
                onSubmit = { _, _ -> }, onBack = {},
            )
        }
        auditAllFour("Enter the Hub's address")
    }

    @Test fun pairFingerprint() {
        host("Pair with your Hub") {
            PairFingerprintScreen(PairUi(step = Step.Confirm, host = "hub.example", fingerprint = fp), {}, {}, {})
        }
        auditAllFour("Check the Hub's fingerprint")
    }

    @Test fun pairCode() {
        host("Pair with your Hub") {
            PairCodeScreen(PairUi(step = Step.Code, error = PairMessage.Res(R.string.pair_error_refused)), {}, {})
        }
        auditAllFour("Enter the pairing code")
    }

    @Test fun pairCertificateOfASavedPairing() {
        host("Hub certificate") {
            PairCertificateScreen(Mismatch(fp, "f".repeat(64), MismatchSource.STORED), canTrust = true, {}, {}, {})
        }
        auditAllFour("The Hub's certificate has changed")
    }

    @Test fun pairCertificateOfASavedPairingThatCannotBeKept() {
        host("Hub certificate") {
            PairCertificateScreen(Mismatch(fp, "f".repeat(64), MismatchSource.STORED), canTrust = false, {}, {}, {})
        }
        auditAllFour("The Hub's certificate has changed")
    }

    @Test fun pairCertificateOfAScannedCode() {
        host("Pair with your Hub") {
            PairCertificateScreen(Mismatch(fp, "f".repeat(64), MismatchSource.QR), canTrust = false, {}, {}, {})
        }
        auditAllFour("This pairing code doesn't match the Hub")
    }

    @Test fun pairCertificateChangedWhilePairing() {
        host("Pair with your Hub") {
            PairCertificateScreen(Mismatch(fp, "f".repeat(64), MismatchSource.MANUAL), canTrust = false, {}, {}, {})
        }
        auditAllFour("The Hub's certificate changed while pairing")
    }

    // The scanner route as drawn: no top bar; close button, hint chip and viewfinder over a stubbed camera.
    @Test fun theScannerWithTheCamera() {
        hostNoBar {
            ScannerFrame(ScannerState.Scanning, onClose = {}, onTryAgain = {}, onEnterAddress = {}) { Box(Modifier.fillMaxSize()) }
        }
        auditAllFour("Point the camera at the QR code")
        rule.onNodeWithContentDescription("Close the scanner").assertExists()
        rule.onNodeWithContentDescription("Camera viewfinder. Point it at the QR code.").assertExists()
    }

    @Test fun theScannerRouteWithoutTheCamera() {
        hostNoBar { ScannerFrame(ScannerState.Denied, onClose = {}, onTryAgain = {}, onEnterAddress = {}) {} }
        auditAllFour("Try again")
    }

    @Test fun theScannerRouteWhoseCameraFailed() {
        hostNoBar { ScannerFrame(ScannerState.CameraFailed, onClose = {}, onTryAgain = {}, onEnterAddress = {}) {} }
        auditAllFour("Enter the address instead")
    }

    @Test fun aMissingLocalNetworkPermissionShowsThePanelOfTheAccessStep() {
        host("Pair with your Hub") {
            PairAddressScreen(
                PairUi(step = Step.Address, error = PairMessage.LocalNetwork), { _, _ -> }, {},
                access = LocalNetworkAccess(false, false, {}, {}),
            )
        }
        auditAllFour("Allow local network access")
    }

    @Test fun theScannerWithoutTheCamera() {
        host("Pair with your Hub") { ScanProblem(denied = true, onPrimary = {}, onEnterAddress = {}) }
        auditAllFour("Try again")
    }

    @Test fun theScannerWhoseCameraFailed() {
        host("Pair with your Hub") { ScanProblem(denied = false, onPrimary = {}, onEnterAddress = {}) }
        auditAllFour("Enter the address instead")
    }

    @Test fun recentList() {
        val history = FakeHistory()
        val vm = HistoryListViewModel(history)
        host("Recently added") { HistoryListScreen(vm, null, onOpen = {}, onPairAgain = {}) }
        auditAllFour("Polymaker PolyTerra PLA Charcoal Black")
    }

    @Test fun recentListWhenEmptyAndTheReaderIsOff() {
        val history = FakeHistory(records = emptyList(), ai = false)
        val vm = HistoryListViewModel(history)
        host("Recently added") { HistoryListScreen(vm, null, onOpen = {}, onPairAgain = {}) }
        rule.waitForIdle()
        rule.onNodeWithText("Nothing added yet").assertExists()
        rule.onNodeWithText("The Label Reader is switched off. Correct by hand, or switch it on in Features on the Hub page.").assertExists()
        assertEquals(emptyList<String>(), audit())
    }

    @Test fun recentRecord() {
        val history = FakeHistory()
        val list = HistoryListViewModel(history)
        val vm = RecordViewModel(history, "a1")
        host("Recently added") {
            RecordScreen(vm, list, null, onBack = {}, onOpenRecord = {}, onEdit = {}, onOpenPhoto = {}, onOpenSpool = {}, onPairAgain = {})
        }
        auditAllFour("Fields")
    }

    @Test fun recentRecordWithAProposalToAccept() {
        val history = FakeHistory()
        val list = HistoryListViewModel(history)
        val vm = RecordViewModel(history, "a1")
        host("Recently added") {
            RecordScreen(vm, list, null, onBack = {}, onOpenRecord = {}, onEdit = {}, onOpenPhoto = {}, onOpenSpool = {}, onPairAgain = {})
        }
        rule.waitForIdle()
        vm.ask("brand is Polymaker")
        rule.waitForIdle()
        rule.onNodeWithText("Proposal: 1 change").assertExists()
        auditAllFour("Accept")
    }

    @Test fun recentListWithTheShareCorrectionsLine() {
        val vm = HistoryListViewModel(FakeHistory(share = ShareState(saved = true, count = 3)))
        host("Recently added") { HistoryListScreen(vm, null, onOpen = {}, onPairAgain = {}, onOpenCorrections = {}) }
        rule.waitForIdle()
        rule.onNodeWithText("Share corrections is on · 3 waiting").assertExists()
        auditAllFour("Polymaker PolyTerra PLA Charcoal Black")
    }

    @Test fun recentEditWithTheShareCorrectionsLine() {
        val vm = RecordViewModel(FakeHistory(share = ShareState(saved = true)), "a1")
        host("Recently added") { EditScreen(vm, item = 0, onClose = {}, onPairAgain = {}) }
        rule.waitForIdle()
        rule.onNodeWithText("Share corrections is on: this correction will wait on the Hub to be shared.").assertExists()
        auditAllFour("Save changes")
    }

    @Test fun recentCorrections() {
        val vm = CorrectionsViewModel(FakeCorrections())
        host("Corrections waiting") { CorrectionsScreen(vm, null, onOpenRecord = {}, onOpenPhoto = { _, _ -> }, onPairAgain = {}) }
        rule.waitForIdle()
        rule.onNodeWithText("1 waiting · 3.4 MB").assertExists()
        auditAllFour("Remove")
    }

    @Test fun recentCorrectionsWithARecordTheReaderDidNotTake() {
        val vm = CorrectionsViewModel(
            FakeCorrections(
                CorrectionsWaiting(
                    0, 0, emptyList(),
                    listOf(NotQueuedCorrection("r9", "2026-11-15T11:00:00+00:00", "SUNLU PLA+ Grey", "the Label Reader did not answer: down")),
                ),
            ),
        )
        host("Corrections waiting") { CorrectionsScreen(vm, null, onOpenRecord = {}, onOpenPhoto = { _, _ -> }, onPairAgain = {}) }
        auditAllFour("SUNLU PLA+ Grey")
    }

    @Test fun recentCorrectionsWhenEmpty() {
        val vm = CorrectionsViewModel(FakeCorrections(CorrectionsWaiting(0, 0, emptyList(), emptyList())))
        host("Corrections waiting") { CorrectionsScreen(vm, null, onOpenRecord = {}, onOpenPhoto = { _, _ -> }, onPairAgain = {}) }
        auditAllFour("No corrections waiting", controls = false)
    }

    @Test fun recentCorrectionsWhenTheReaderDoesNotAnswer() {
        val vm = CorrectionsViewModel(FakeCorrections(error = ApiError(503, "unreachable", "The reader does not answer.")))
        host("Corrections waiting") { CorrectionsScreen(vm, null, onOpenRecord = {}, onOpenPhoto = { _, _ -> }, onPairAgain = {}) }
        auditAllFour("The reader does not answer, so the corrections waiting cannot be shown. They are kept.")
    }

    @Test fun recentEdit() {
        val history = FakeHistory()
        val vm = RecordViewModel(history, "a1")
        host("Recently added") { EditScreen(vm, item = 0, onClose = {}, onPairAgain = {}) }
        auditAllFour("Save changes")
    }

    // The audit itself: each rule fails on a planted violation.

    @Test fun anUnnamedClickableFails() {
        host("Planted") { Box(Modifier.size(64.dp).clickable { }) }
        assertTrue(audit().any { "without text or content description" in it })
    }

    @Test fun aSmallClickableFails() {
        host("Planted") { Box(Modifier.size(20.dp).clickable { }) { Text("x") } }
        val found = audit()
        assertTrue(found.toString(), found.any { "under 48 x 48" in it })
    }

    @Test fun aClickableWithOuterPaddingAroundItFails() {
        // the box around it is 48 dp, the clickable inside is 20 dp
        host("Planted") { Box(Modifier.padding(14.dp).size(20.dp).clickable { }) { Text("x") } }
        val found = audit()
        assertTrue(found.toString(), found.any { "under 48 x 48" in it })
    }

    @Test fun aTopBarWithoutItsHeadingFails() {
        rule.setContent { Box(Modifier.testTag(TOP_BAR_TAG)) { Text("Planted") } }
        title = "Planted"
        assertTrue(audit().any { "found 0" in it })
    }

    @Test fun twoHeadingsInTheTopBarFail() {
        rule.setContent {
            Box(Modifier.testTag(TOP_BAR_TAG)) {
                Column {
                    Text("Planted", Modifier.semantics { heading() })
                    Text("Second", Modifier.semantics { heading() })
                }
            }
        }
        title = "Planted"
        assertTrue(audit().any { "found 2" in it })
    }

    @Test fun aTopBarHeadingThatIsNotTheTitleFails() {
        host("Planted") { }
        title = "Something else"
        assertTrue(audit().any { "not the title" in it })
    }

    @Test fun aListedSectionTitleMustBeAHeadingButOtherHeadingsAreFine() {
        host("Planted") {
            Column {
                Text("Server")
                Text("Another section", Modifier.semantics { heading() })
            }
        }
        assertTrue(audit(listOf("Server")).any { "section title \"Server\"" in it })
        assertEquals(emptyList<String>(), audit(listOf("Another section")))
    }

    @Test fun aCheckboxWithItsOwnClickBesideTextFails() {
        host("Planted") {
            Row { Checkbox(checked = false, onCheckedChange = {}); Text("Sealed spools only") }
        }
        assertTrue(audit().any { "own click" in it })
    }

    private class FakeCorrections(
        val list: CorrectionsWaiting = CorrectionsWaiting(
            1, 3_565_000,
            listOf(
                CorrectionEntry(
                    "fb-1", "2026-11-12T14:09:00+00:00",
                    buildJsonObject { put("vendor", "Polymakr"); put("name", "PolyTerra PLA"); put("color_hex", "2B2B2E") },
                    buildJsonObject { put("vendor", "Polymaker"); put("name", "PolyTerra PLA"); put("color_hex", "1F1F22") },
                    "brand is Polymaker", 2, "r1", "local", null,
                ),
            ),
            emptyList(),
        ),
        val error: Exception? = null,
    ) : CorrectionsBackend {
        override suspend fun waiting(): CorrectionsWaiting = error?.let { throw it } ?: list
        override suspend fun remove(id: String) = Unit
        override suspend fun share() = ShareState(saved = true, count = list.count)
    }

    private class FakeHistory(
        val share: ShareState? = null,
        val records: List<HistorySummary> = listOf(
            HistorySummary(
                "a1", "2026-11-12T14:05:00+00:00", "phone", "detected", photos = 2, undoable = true,
                spools = listOf(HistorySpool(214, 41, "Polymaker", "PolyTerra PLA Charcoal Black", "PLA", "2B2B2E")),
            ),
            HistorySummary(
                "a2", "2026-11-12T09:41:00+00:00", "station", "revised_ai", photos = 1,
                spools = listOf(
                    HistorySpool(212, 40, "Bambu Lab", "PETG HF Orange", "PETG", "F2701D"),
                    HistorySpool(213, 40, "Bambu Lab", "PETG HF Orange", "PETG", "F2701D"),
                ),
            ),
            HistorySummary(
                "a3", "2026-11-11T18:20:00+00:00", "web", "edited", photos = 0,
                spools = listOf(HistorySpool(210, 39, "Example Filaments", "Silk Blue", "PLA", "1E50A0")),
            ),
        ),
        val ai: Boolean = true,
    ) : HistoryBackend {
        private val values = buildJsonObject {
            put("vendor", "Polymaker"); put("name", "PolyTerra PLA Charcoal Black"); put("material", "PLA")
            put("color_hex", "2B2B2E"); put("tare", 140); put("density", 1.24)
            put("nozzle_range", JsonArray(listOf(JsonPrimitive(190), JsonPrimitive(230))))
        }
        private val record = HistoryRecord(
            id = "a1", at = "2026-11-12T14:05:00+00:00", source = "phone", state = "edited", photos = 2, undoable = true,
            spools = listOf(HistorySpool(214, 41, "Polymaker", "PolyTerra PLA Charcoal Black", "PLA", "2B2B2E")),
            read = HistoryRead(listOf(buildJsonObject {
                put("vendor", "Polymaker"); put("name", "PolyTerra PLA Charcoal Black"); put("material", "PLA")
                put("density", 1.24); put("estimates", JsonArray(listOf(JsonPrimitive("density"))))
            })),
            saved = listOf(HistorySaved(0, listOf(214), values)),
            revisions = listOf(
                HistoryRevision(
                    1, "2026-11-12T14:09:00+00:00", "hand",
                    changes = listOf(HistoryChange(214, "tare", JsonPrimitive(150), JsonPrimitive(140))),
                ),
            ),
        )

        override suspend fun list() = IntakeHistory(20, records.size, 14_900_000L, ai, records)
        override suspend fun record(id: String) = record
        override suspend fun photo(id: String, n: Int) = ByteArray(0)
        override suspend fun revise(id: String, note: String, item: Int?) = RevisionProposal(
            "p-1", 0, buildJsonObject { put("vendor", "Polymaker") }, buildJsonObject { put("vendor", "Polymaker Ltd") }, listOf("vendor"),
        )
        override suspend fun applyProposal(id: String, proposal: String) = record
        override suspend fun applyValues(id: String, item: Int, values: JsonObject) = record
        override suspend fun undo(id: String, revision: Int) = record
        override suspend fun share() = share
    }

    private class FakePrinters(
        private val list: List<Printer>? = null, state: String = "connected", job: String = "benchy.3mf",
        private val unloadPlace: String = "Shelf A",
    ) : PrinterBackend {
        var failWith: Exception? = null
        private val online = Printer(
            id = "ABC123", name = "Workshop X1", model = "X1C", serial = "ABC123", ip = "192.0.2.40", configured = true,
            state = state, summary = PrinterSummary("RUNNING", 42, 31, "Benchy"), pinned = true,
            camera = com.thompsonfabco.spoolwarden.net.PrinterCamera("hls"),
        )
        private val unset = Printer(id = "DEF456", name = "Spare P1S", model = "P1S", serial = "DEF456", ip = "192.0.2.41")
        private val klipper = Printer(
            id = "klipper-1", name = "Garage Voron", model = "Voron 2.4", serial = "klipper-1", configured = true,
            state = "connected", family = "klipper", host = "voron.example", summary = PrinterSummary("IDLE", 0, 0),
        )
        private val wrongCode = Printer(
            id = "GHI789", name = "Study A1 mini", model = "A1 mini", serial = "GHI789", ip = "192.0.2.42",
            configured = true, state = "wrong_code",
        )
        private val status = PrinterStatus(
            gcodeState = "RUNNING", job = job, percent = 42, layer = 120, totalLayers = 284, remainingMin = 72,
            eta = "2026-11-12T15:40:00Z", light = "on",
            temps = com.thompsonfabco.spoolwarden.net.Temps(
                nozzle = listOf(com.thompsonfabco.spoolwarden.net.Temp(215.0, 215.0)),
                bed = com.thompsonfabco.spoolwarden.net.Temp(60.0, 60.0),
                chamber = com.thompsonfabco.spoolwarden.net.Temp(31.0, null),
            ),
            hms = listOf(com.thompsonfabco.spoolwarden.net.HmsAlert("0300_0100", "The nozzle temperature is abnormal.")),
            ams = listOf(
                AmsUnit(
                    unit = 0, label = "A", kind = "ams",
                    slots = listOf(
                        AmsSlot(
                            slot = 0, label = "A1", type = "PLA", colorHex = "2B2B2E", active = true,
                            spool = SlotSpool(214, "PolyTerra Charcoal Black", "PLA", "2B2B2E", 620.0),
                        ),
                        AmsSlot(
                            slot = 1, label = "A2", type = "PETG", colorHex = "E8731A",
                            spool = SlotSpool(212, "PETG HF Orange", "PETG", "E8731A", 880.0),
                        ),
                        AmsSlot(slot = 3, label = "A4", present = false),
                    ),
                ),
            ),
        )

        override suspend fun printers() = list ?: listOf(online, klipper, wrongCode, unset)
        override suspend fun addPrinter(serial: String, accessCode: String, name: String?) = online
        override suspend fun addKlipperPrinter(host: String, port: Int, name: String?) = online
        override suspend fun scanKlipper(subnet: String?) = emptyList<KlipperFound>()
        override suspend fun setApiKey(id: String, key: String) = Unit
        override suspend fun printer(id: String): PrinterDetail {
            failWith?.let { throw it }
            return PrinterDetail(online, status)
        }
        override suspend fun command(id: String, action: String) = CommandResult(ok = true)
        override suspend fun unload(id: String, label: String, dryRun: Boolean) =
            UnloadResult(slot = LoadSlot(label, 0, 0), location = unloadPlace)
    }

    private class FakeCatalog(
        private val refuse: Boolean,
        private val gate: CompletableDeferred<Unit>? = null,
        private val failure: Exception? = null,
    ) : ProfileApi {
        override suspend fun parents(material: String) = ParentList(listOf("Generic PLA", "Example PLA Basic"), synced = true)
        override suspend fun addLocalProfile(entry: JsonObject): LocalEntryResult {
            gate?.await()
            failure?.let { throw it }
            if (refuse) {
                throw ApiError(
                    400, "invalid_entry", "not valid",
                    JsonObject(mapOf("problems" to JsonArray(listOf(JsonPrimitive(DENSITY_PROBLEM))))),
                )
            }
            return LocalEntryResult(entry, "example--polyterra")
        }
    }

    private class FakeTools(private val failWith: Exception? = null) : PrinterToolsBackend {
        override suspend fun startMap(id: String): String = "j-1"
        override suspend fun mapStatus(id: String): MapStatus =
            failWith?.let { throw it } ?: MapStatus(state = "done", calibrated = true, slots = listOf("A1", "A2", "A3", "A4").map { com.thompsonfabco.spoolwarden.net.MapSlot(label = it) })
        override suspend fun report(id: String): PrinterReport = PrinterReport("report-X1C.xml", "<printer-report/>")
        override suspend fun usage(id: String, days: Int): List<UsageEntry> = failWith?.let { throw it } ?: listOf(
            UsageEntry(id = "u1", at = "2026-11-12T14:05:00Z", job = "benchy.3mf", grams = 12.4, spoolId = 214, slot = "A2"),
            UsageEntry(id = "u2", at = "2026-11-11T09:30:00Z", job = "clip.3mf", grams = 3.1, spoolId = null, slot = "A3", observe = true),
        )
        override suspend fun undoUsage(entryId: String): UsageEntry = error("not used")
    }

    private class FakeEdit : PrinterEditBackend {
        override suspend fun editPrinter(id: String, changes: JsonObject): PrinterEditResult = error("not used")
        override suspend fun removePrinter(id: String) = Unit
    }

    private class FakeManual : ManualMapBackend {
        private val a1 = JsonObject(mapOf("ams_id" to JsonPrimitive(0), "tray_id" to JsonPrimitive(0)))
        private val open = ManualMapState(
            session = "s1", open = true, dualNozzle = false, reportsLoads = true,
            step = ManualStep(
                ManualStepPosition("A1", "A1"), "Load any filament into slot 1 of AMS A.",
                ManualSeen(a1, "A1", settled = true), "Did you load slot 1?",
            ),
            positions = listOf("A1", "A2").map { ManualPosition(it, it) }, summary = "0 of 2 positions confirmed.",
        )
        override suspend fun start(id: String) = open
        override suspend fun state(id: String) = open
        override suspend fun confirm(id: String, session: String, position: String, reported: JsonObject, nozzle: String?, byHand: Boolean) = open
        override suspend fun skip(id: String, session: String, position: String) = open
        override suspend fun stop(id: String, session: String) = open
        override suspend fun offer(id: String, share: Boolean) = ManualOfferAnswer(share, "Noted")
    }

    private companion object {
        const val DENSITY_PROBLEM = "fields.filament_density '9' is outside 0.5-3.0 g/cm3"
        val CATALOG_SECTIONS = listOf("Line") // the other groups sit under the closed "More (optional)"
    }
}
