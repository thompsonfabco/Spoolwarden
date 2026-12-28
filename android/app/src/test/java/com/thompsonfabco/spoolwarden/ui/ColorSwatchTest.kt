package com.thompsonfabco.spoolwarden.ui

import androidx.compose.ui.graphics.Color
import com.thompsonfabco.spoolwarden.net.AmsSlot
import com.thompsonfabco.spoolwarden.net.SlotSpool
import com.thompsonfabco.spoolwarden.ui.printers.PrinterHelp
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ColorSwatchTest {
    @Test fun readsSixDigitsWithOrWithoutHashAndIgnoresAlpha() {
        assertEquals(Color(0xFFFFFFFF), swatchColor("FFFFFF"))
        assertEquals(Color(0xFFFF0000), swatchColor("ff0000"))
        assertEquals(Color(0xFF808080), swatchColor(" #808080 "))
        assertEquals(Color(0xFF00FF00), swatchColor("00FF00FF"))
    }

    @Test fun anythingElseIsNoColour() {
        for (bad in listOf(null, "", " ", "FFF", "12345", "1234567", "GGGGGG", "-12345", "+12345", "123456789")) {
            assertNull(bad, swatchColor(bad))
        }
    }

    @Test fun aColourIsFilledAndAnUnknownColourIsHollow() {
        assertEquals(SwatchLook.Filled(Color(0xFFFFFFFF)), swatchLook("FFFFFF"))
        assertEquals(SwatchLook.NoColour, swatchLook(""))
        assertEquals(SwatchLook.NoColour, swatchLook(null))
    }

    @Test fun anEmptySlotIsEmptyWhateverColourTheReportStillHolds() {
        assertEquals(SwatchLook.Empty, swatchLook("000000", empty = true))
        assertEquals(SwatchLook.Empty, swatchLook("", empty = true))
    }

    @Test fun aWaitingSlotKeepsItsColourWithTheDashedRing() {
        assertEquals(SwatchLook.Waiting(Color(0xFFFF0000)), swatchLook("FF0000", waiting = true))
        assertEquals(SwatchLook.NoColour, swatchLook("", waiting = true))
        assertEquals(SwatchLook.Empty, swatchLook("FF0000", empty = true, waiting = true))
    }

    @Test fun whiteAndBlackFilamentAreLoadedNotEmpty() {
        assertFalse(PrinterHelp.slotEmpty(slot(type = "PLA", hex = "FFFFFF")))
        assertFalse(PrinterHelp.slotEmpty(slot(type = "PLA", hex = "000000", present = true)))
    }

    @Test fun aSlotIsEmptyWhenThePrinterSaysSoOrNothingIsKnownToBeInIt() {
        assertTrue(PrinterHelp.slotEmpty(slot(type = "", hex = "000000")))
        assertFalse(PrinterHelp.slotEmpty(slot(type = "", hex = "", present = true)))
        assertTrue(PrinterHelp.slotEmpty(slot(type = "PLA", hex = "FFFFFF", present = false)))
        assertTrue(PrinterHelp.slotEmpty(slot(type = "", hex = "", present = false, spool = SlotSpool(id = 7))))
    }

    @Test fun filamentThePrinterSeesButCannotIdentifyIsNotEmpty() {
        assertFalse(PrinterHelp.slotEmpty(slot(type = "", hex = "", present = true)))
    }

    @Test fun aSlotThePrinterSaysNothingAboutIsNotKnown() {
        assertTrue(PrinterHelp.slotUnknown(slot(type = "", hex = "")))
        assertFalse(PrinterHelp.slotUnknown(slot(type = "", hex = "", present = false)))
        assertFalse(PrinterHelp.slotUnknown(slot(type = "", hex = "", present = true)))
        assertFalse(PrinterHelp.slotUnknown(slot(type = "", hex = "", spool = SlotSpool(id = 7))))
    }

    @Test fun anInventorySpoolInASlotWithNoSettingIsLoaded() {
        assertFalse(PrinterHelp.slotEmpty(slot(type = "", hex = "", spool = SlotSpool(id = 7))))
    }

    private fun slot(type: String, hex: String, present: Boolean? = null, spool: SlotSpool? = null) =
        AmsSlot(slot = 0, label = "A1", type = type, colorHex = hex, present = present, spool = spool)
}
