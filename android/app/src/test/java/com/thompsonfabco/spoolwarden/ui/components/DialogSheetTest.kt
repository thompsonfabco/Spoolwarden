package com.thompsonfabco.spoolwarden.ui.components

import android.os.Build
import androidx.compose.material3.Text
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performScrollTo
import com.thompsonfabco.spoolwarden.ui.printers.FormField
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

/** A dialog taller than half a phone opens with its buttons on the screen, above the gesture bar. */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w360dp-h800dp")
class DialogSheetTest {
    @get:Rule val rule = createComposeRule()  // hosts the dialog

    /** The form of "Add printer": the serial line, three fields, a hint and two buttons. */
    private fun open() = rule.setContent {
        SpoolwardenTheme(Look.Console, Appearance.Light) {
            SwDialog(
                title = "Add Bambu Lab P1S", onClose = {},
                confirm = SwDialogButton("Add printer", {}), cancel = SwAction("Cancel") {},
            ) {
                Text("Bambu Lab P1S - serial 01P00A511500003")
                FormField("10.77.3.2", {}, "IP address or name")
                FormField("", {}, "Access Code", hint = "On the printer: Settings > Network/LAN > Access Code.")
                FormField("", {}, "Name (optional)")
            }
        }
    }

    private fun assertOnScreen(words: String) {
        val node = rule.onNodeWithText(words).fetchSemanticsNode()
        val bottom = node.positionInWindow.y + node.size.height
        val screen = RuntimeEnvironment.getApplication().resources.displayMetrics.heightPixels
        assertTrue("$words ends at $bottom on a screen of $screen", bottom <= screen)
    }

    @Test fun theConfirmButtonIsOnTheScreenWhenTheDialogOpens() {
        open()
        rule.waitForIdle()
        assertOnScreen("Add printer")
    }

    @Config(sdk = [Build.VERSION_CODES.S], fontScale = 2.0f, qualifiers = "w360dp-h800dp")
    @Test fun theConfirmButtonCanBeScrolledOntoTheScreenAtFontScaleTwo() {
        open()
        rule.waitForIdle()
        rule.onNodeWithText("Add printer").performScrollTo()
        rule.waitForIdle()
        assertOnScreen("Add printer")
    }
}
