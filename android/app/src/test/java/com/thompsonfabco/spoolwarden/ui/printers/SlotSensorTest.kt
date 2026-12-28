package com.thompsonfabco.spoolwarden.ui.printers

import android.os.Build
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import com.thompsonfabco.spoolwarden.net.AmsSlot
import com.thompsonfabco.spoolwarden.net.AmsUnit
import com.thompsonfabco.spoolwarden.net.Printer
import com.thompsonfabco.spoolwarden.net.PrinterStatus
import com.thompsonfabco.spoolwarden.net.SlotPending
import com.thompsonfabco.spoolwarden.net.SlotSpool
import com.thompsonfabco.spoolwarden.ui.printers.components.SlotSheet
import com.thompsonfabco.spoolwarden.ui.printers.components.SlotsPanel
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.serialization.json.Json
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** The one slot of a one-extruder Klipper printer, as its filament sensor makes it: filled, empty or not known. */
@OptIn(ExperimentalMaterial3Api::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h2000dp")
class SlotSensorTest {
    @get:Rule val rule = createComposeRule() // draws the slot rows and the sheet

    private val printer = Printer(id = "k1", name = "SV08 MAX", serial = "k1", configured = true, state = "connected", family = "klipper") // a one-extruder Klipper printer
    private fun slot(present: Boolean?, spool: SlotSpool? = null, pending: SlotPending? = null) =
        AmsSlot(slot = 0, label = "T0", present = present, spool = spool, pending = pending)

    @Test fun theThreeStatesAreToldApart() {
        val filled = slot(true)
        assertTrue(PrinterHelp.slotUnidentified(filled))
        assertFalse(PrinterHelp.slotEmpty(filled))
        assertFalse(PrinterHelp.slotUnknown(filled))
        assertTrue(PrinterHelp.slotEmpty(slot(false)))
        assertFalse(PrinterHelp.slotUnidentified(slot(false)))
        assertTrue(PrinterHelp.slotUnknown(slot(null)))
        assertFalse(PrinterHelp.slotUnidentified(slot(null)))
    }

    @Test fun aWaitingSlotWithFilamentNotIdentifiedStillWaits() {
        assertTrue(PrinterHelp.slotWaiting(slot(true, pending = SlotPending(7))))
        assertTrue(PrinterHelp.slotWaiting(slot(false, pending = SlotPending(7))))
        assertFalse(PrinterHelp.slotWaiting(slot(true)))
    }

    private fun rows(slot: AmsSlot, shows: String) {
        val state = PrinterUiState(printer = printer, status = PrinterStatus(ams = listOf(AmsUnit(unit = 0, label = "T0", slots = listOf(slot)))))
        rule.setContent { SpoolwardenTheme(Look.Console, Appearance.Light) { SlotsPanel(state) {} } }
        rule.onNodeWithText(shows).assertExists()
    }

    @Test fun theRowOfAFilledSlot() = rows(slot(true), "Filament not identified")

    @Test fun theRowOfAnEmptySlot() = rows(slot(false), "Empty")

    @Test fun theRowOfASlotNobodyKnows() = rows(slot(null), "Not known")

    @Test fun anEmptySlotWithARecordedSpoolCanStillBeUnloadedAndCleared() {
        val recorded = slot(false, spool = SlotSpool(id = 7, name = "Blue PLA"))
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                SlotSheet(recorded, printer, PrinterUiState(printer = printer), {}, {}, {}, {}, {})
            }
        }
        rule.onNodeWithText("Unload").assertExists()
        rule.onNodeWithText("Clear slot").assertExists()
    }

    private fun answer(json: String) = Json { ignoreUnknownKeys = true }.decodeFromString<AmsSlot>(json) // the Hub's words for a slot
    private val seenEmpty = """{"slot":0,"label":"T0","present":null,"sensor_empty":true,"spool":{"id":7,"name":"Blue PLA","remaining_weight":612}}""" // spool set, sensor empty

    @Test fun aSpoolWhoseSensorReadsEmptyShowsItsNameGramsAndTheSensor() {
        rows(answer(seenEmpty), "Sensor reads empty")
        rule.onNodeWithText("Blue PLA", substring = true).assertExists()
        rule.onNodeWithText("612", substring = true).assertExists()
    }

    @Test fun aHubWithoutTheFieldSaysNothingAboutTheSensor() {
        val old = answer(seenEmpty.replace("\"sensor_empty\":true,", ""))
        rows(old, "612 g left")
        rule.onNodeWithText("Sensor reads empty").assertDoesNotExist()
    }
}
