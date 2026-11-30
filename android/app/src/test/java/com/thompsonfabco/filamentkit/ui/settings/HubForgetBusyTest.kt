package com.thompsonfabco.filamentkit.ui.settings

import android.os.Build
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import com.thompsonfabco.filamentkit.nav.HubState
import com.thompsonfabco.filamentkit.ui.theme.Appearance
import com.thompsonfabco.filamentkit.ui.theme.Look
import com.thompsonfabco.filamentkit.ui.theme.SpoolwardenTheme
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** Forget waits for the Hub: from the confirm on, the Forget button is busy and a second tap does nothing. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class HubForgetBusyTest {
    @get:Rule val rule = createComposeRule()

    private val hub = SettingsHub("Workshop Hub", "192.0.2.10:8443", "AB12".repeat(16), "0.5.3")

    @Test fun afterTheConfirmTheForgetButtonIsBusyAndASecondTapDoesNothing() {
        var forgets = 0
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                HubSettings(
                    hub = hub, state = HubState.Connected, skipFingerprintCheck = false, onSkipFingerprintCheck = {},
                    onPairAgain = {}, onForget = { forgets++ }, setupUrl = { null },
                )
            }
        }
        rule.onNodeWithText("Forget this Hub").assertIsEnabled().performClick()
        rule.onNodeWithText("Forget Workshop Hub?").assertExists()
        rule.onNodeWithText("Forget").performClick()
        rule.onNodeWithText("Forget Workshop Hub?").assertDoesNotExist()
        assertEquals(1, forgets)
        rule.onNodeWithText("Forget this Hub").assertIsNotEnabled().performClick()
        rule.onNodeWithText("Forget Workshop Hub?").assertDoesNotExist()
        assertEquals("the Hub is asked once", 1, forgets)
    }
}
