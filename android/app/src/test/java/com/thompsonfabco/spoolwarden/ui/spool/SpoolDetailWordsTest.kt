package com.thompsonfabco.spoolwarden.ui.spool

import android.os.Build
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.onNodeWithText
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** RTA-X0072, X0229, X0336: what the spool detail and a spool row say when the data is thin or odd. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class SpoolDetailWordsTest {
    /** The compose host of the test. */
    @get:Rule val rule = createComposeRule()

    private fun spool(
        brand: String = "Polymaker", name: String = "PolyTerra Charcoal", location: String? = "Shelf A",
        remaining: Double? = 1000.0, state: SpoolState = SpoolState.Sealed, filamentId: Int? = 12,
    ) = SpoolSummary(
        id = 214, brand = brand, name = name, material = "PLA", colorHex = "2B2B2E", location = location,
        remaining = remaining, total = 1000.0, state = state, filamentId = filamentId,
    )

    @Test fun aSealedSpoolThatWasWeighedShowsTheWeighedGrams() {
        assertNull("an untouched sealed spool has nothing to add", sealedWeighedGrams(spool(remaining = 1000.0)))
        assertNull(sealedWeighedGrams(spool(remaining = null)))
        assertEquals(640.0, sealedWeighedGrams(spool(remaining = 640.0))!!, 0.0)
    }

    @Test fun theFilamentRowNamesTheFilamentAndFallsBackToItsId() {
        assertEquals("Polymaker PolyTerra Charcoal", filamentRowValue(spool()))
        assertEquals("12", filamentRowValue(spool(brand = "", name = "")))
        assertNull(filamentRowValue(spool(filamentId = null)))
    }

    @Test fun aRowWithNoNameShowsTheSpoolNumberAndTalkBackKeepsASpacedPlace() {
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) { SpoolRow(spool(brand = "", name = "", location = " Shelf A")) }
        }
        rule.onNodeWithText("Spool 214").assertExists()
        rule.onNode(hasContentDescription("Shelf A", substring = true)).assertExists()
    }
}
