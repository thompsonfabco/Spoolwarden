package com.thompsonfabco.spoolwarden.ui.settings

import android.app.NotificationManager
import android.content.Context
import android.os.Build
import androidx.compose.foundation.layout.Column
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performImeAction
import androidx.compose.ui.test.performTextReplacement
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class AlertsSettingsTest {
    @get:Rule val rule = createComposeRule()

    private val calls = mutableListOf<String>()
    private val actions = AlertsActions(
        onSwitch = { calls += "switch $it" }, onTest = { calls += "test" }, onRecent = { calls += "recent" },
        requestLocalNetwork = { calls += "local network" },
    )

    @Composable
    private fun Themed(content: @Composable () -> Unit) = SpoolwardenTheme(Look.Console, Appearance.Light) { content() }

    private fun show(facts: AlertsFacts) {
        rule.setContent { Themed { AlertsSettings(facts, actions) } }
    }

    @Test fun theGroupShowsTheSwitchItsHintTheTestAndRecentAlerts() {
        show(AlertsFacts(on = true))
        rule.onNodeWithText("Alerts on this phone").assertExists()
        rule.onNodeWithText("Android shows a small permanent notification while Spoolwarden watches the Hub.").assertExists()
        rule.onNodeWithText("On").assertExists()
        rule.onNodeWithText("Send a test alert").performClick()
        rule.onNodeWithText("Sent.").assertExists()
        rule.onNodeWithText("Recent alerts").performClick()
        assertEquals(listOf("test", "recent"), calls)
    }

    @Test fun theTestIsOffWhileTheSwitchIsOff() {
        show(AlertsFacts(on = false))
        rule.onNodeWithText("Off").assertExists()
        rule.onNodeWithText("Send a test alert").performClick()
        assertEquals("a disabled button does nothing", emptyList<String>(), calls)
    }

    @Test fun turningOnWithEverythingAllowedTurnsItOn() {
        show(AlertsFacts(on = false))
        rule.onNodeWithText("Alerts on this phone").performClick()
        assertEquals(listOf("switch true"), calls)
    }

    @Test fun turningOffTurnsItOff() {
        show(AlertsFacts(on = true))
        rule.onNodeWithText("Alerts on this phone").performClick()
        assertEquals(listOf("switch false"), calls)
    }

    @Test fun withoutTheLocalNetworkPermissionTheSwitchStaysOffAndTheHelpSaysWhy() {
        show(AlertsFacts(on = false, localNetworkGranted = false))
        rule.onNodeWithText("Alerts on this phone").performClick()
        assertEquals(listOf("local network"), calls)
        rule.onNodeWithText("Spoolwarden needs the Local network permission to watch the Hub. Allow it, then turn this on.").assertExists()
    }

    @Test fun withNotificationsBlockedTheSwitchStaysOffAndTheHelpOffersTheAppSettings() {
        val manager = RuntimeEnvironment.getApplication().getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        shadowOf(manager).setNotificationsEnabled(false)
        show(AlertsFacts(on = false))
        rule.onNodeWithText("Alerts on this phone").performClick()
        assertEquals("nothing is turned on", emptyList<String>(), calls)
        rule.onNodeWithText("Open app settings").assertExists()
    }

    @Test fun anOlderHubSaysItHasNoAlerts() {
        show(AlertsFacts(on = false, available = false))
        rule.onNodeWithText("This Hub does not send alerts yet. Update the Hub to get them.").assertExists()
    }
}

/** RTA-X0274: the first, unfocused composition of a limit field is not a loss of focus. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class ThresholdFieldFirstDrawTest {
    /** The compose host of the test. */
    @get:Rule val rule = createComposeRule()

    /** The values the field committed, in order. */
    private val committed = mutableListOf<Int>()

    @Test fun anEmptyFieldShowsNoErrorBeforeAnyoneTouchesIt() {
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                ThresholdField("Low weight", null, 0, true, 1, 9) { committed += it }
            }
        }
        rule.waitForIdle()
        rule.onNodeWithText("Enter a whole number, 1 to 9.").assertDoesNotExist()
    }
}

/** RTA-X0274: a field that keeps focus after Done is still checked and committed when focus moves away. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class ThresholdFieldBlurAfterDoneTest {
    /** The compose host of the test. */
    @get:Rule val rule = createComposeRule()

    /** The values field A committed, in order. */
    private val committed = mutableListOf<Int>()

    /** Two limit fields; field A's value follows its commits, as the Alerts screen's parent does. */
    private fun show() {
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                var a by remember { mutableStateOf<Int?>(3) }
                Column {
                    ThresholdField("Field A", a, 0, true, 1, 9) { committed += it; a = it }
                    ThresholdField("Field B", 4, 0, true, 1, 9) {}
                }
            }
        }
        rule.waitForIdle()
    }

    /** Focus field A, type [first], press Done, then type [second] while it keeps focus. */
    private fun doneThenEdit(first: String, second: String) {
        rule.onNodeWithText("Field A").performClick()
        rule.onNodeWithText("Field A").performTextReplacement(first)
        rule.onNodeWithText("Field A").performImeAction()
        rule.waitForIdle()
        rule.onNodeWithText("Field A").performTextReplacement(second)
    }

    @Test fun anInvalidEditAfterDoneIsCheckedWhenFocusMoves() {
        show()
        doneThenEdit("5", "99")
        rule.onNodeWithText("Field B").performClick()
        rule.waitForIdle()
        rule.onNodeWithText("Enter a whole number, 1 to 9.").assertExists()
    }

    @Test fun aValidEditAfterDoneIsCommittedWhenFocusMoves() {
        show()
        doneThenEdit("5", "7")
        rule.onNodeWithText("Field B").performClick()
        rule.waitForIdle()
        assertEquals(listOf(5, 7), committed)
    }

    @Test fun aFirstLeaveWithoutDoneCommits() {
        show()
        rule.onNodeWithText("Field A").performClick()
        rule.onNodeWithText("Field A").performTextReplacement("6")
        rule.onNodeWithText("Field B").performClick()
        rule.waitForIdle()
        assertEquals(listOf(6), committed)
    }
}
