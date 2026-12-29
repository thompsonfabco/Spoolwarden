package com.thompsonfabco.spoolwarden.ui.printers

import android.os.Build
import androidx.compose.runtime.Composable
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import com.thompsonfabco.spoolwarden.net.AmsSlot
import com.thompsonfabco.spoolwarden.net.AmsUnit
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.net.PrinterStatus
import com.thompsonfabco.spoolwarden.ui.printers.components.PrinterRow
import com.thompsonfabco.spoolwarden.ui.printers.components.PrinterTileView
import com.thompsonfabco.spoolwarden.ui.printers.components.SlotSheet
import com.thompsonfabco.spoolwarden.ui.printers.components.SlotsPanel
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** What the printer screens say for a slot with filament the printer cannot name, or is still reading. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h2000dp")
class SlotWordsTest {
    @get:Rule val rule = createComposeRule() // the screen under test

    private val x1 = Printer(id = "X1", name = "Workshop X1", serial = "X1", configured = true, state = "connected") // any printer
    private val untyped = AmsSlot(0, "A1", present = true) // filament is there, the printer names nothing
    private val reading = AmsSlot(0, "A1", present = true, reading = true) // the printer is reading it
    private val silentReading = AmsSlot(0, "A1", reading = true) // being read, nothing said about presence

    private fun show(content: @Composable () -> Unit) = rule.setContent { SpoolwardenTheme(Look.Console, Appearance.Light) { content() } }

    private fun says(words: String): Boolean {
        rule.waitForIdle()
        return rule.onAllNodesWithText(words, substring = true, useUnmergedTree = true).fetchSemanticsNodes().isNotEmpty() ||
            rule.onAllNodesWithContentDescription(words, substring = true, useUnmergedTree = true).fetchSemanticsNodes().isNotEmpty()
    }

    private fun panel(slot: AmsSlot) = show {
        SlotsPanel(PrinterUiState(printer = x1, status = PrinterStatus(ams = listOf(AmsUnit(0, "A", "ams", listOf(slot))))), {})
    }

    private fun sheet(slot: AmsSlot) = show { SlotSheet(slot, x1, PrinterUiState(printer = x1), {}, {}, {}, {}, {}) }

    private fun look(slot: AmsSlot) = SlotLook(
        PrinterHelp.slotHex(slot), PrinterHelp.slotEmpty(slot) && !PrinterHelp.slotUnknown(slot),
        PrinterHelp.slotWaiting(slot), PrinterHelp.slotUnknown(slot), PrinterHelp.slotUnidentified(slot),
        PrinterHelp.slotReading(slot),
    )

    @Test fun theSlotRowSaysNotIdentified() { panel(untyped); assertTrue(says("Filament not identified")) }

    @Test fun theSlotSheetSaysNotIdentified() { sheet(untyped); assertTrue(says("Filament not identified")) }

    @Test fun theListRowSaysNotIdentified() {
        show { PrinterRow(x1, listOf(look(untyped))) {} }
        assertTrue(says("Filament not identified"))
    }

    @Test fun theTileSaysNotIdentified() {
        show { PrinterTileView(x1, listOf(look(untyped))) {} }
        assertTrue(says("Filament not identified"))
    }

    @Test fun theSlotRowSaysReading() { panel(reading); assertTrue(says("Reading")) }

    @Test fun theSlotSheetSaysReading() { sheet(silentReading); assertTrue(says("Reading")) }

    @Test fun theListRowSaysReading() {
        show { PrinterRow(x1, listOf(look(silentReading))) {} }
        assertTrue(says("Reading"))
    }
}
