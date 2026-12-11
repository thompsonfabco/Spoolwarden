package com.thompsonfabco.spoolwarden.ui.alerts

import android.os.Build
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import com.thompsonfabco.spoolwarden.alerts.AlertsUi
import com.thompsonfabco.spoolwarden.ui.app.nav.AlertsRouteContent
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** RTA-X0112: the Alerts route passed no offline, loading or refresh, so "Try again" did nothing. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class AlertsRouteRefreshTest {
    /** The compose host of the test. */
    @get:Rule val rule = createComposeRule()

    /** The day counts the route asked the feed to read. */
    private val asked = mutableListOf<Int>()

    @Test fun tryAgainOnTheOfflineListReadsTheSevenDaysAgain() {
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                AlertsRouteContent(AlertsUi(loaded = false), online = false, scope = CoroutineScope(Dispatchers.Unconfined), onAction = {}) { asked += it }
            }
        }
        rule.onNodeWithText("Try again").performClick()
        rule.waitForIdle()
        assertEquals(listOf(AlertsUi.LIST_DAYS), asked)
    }
}
