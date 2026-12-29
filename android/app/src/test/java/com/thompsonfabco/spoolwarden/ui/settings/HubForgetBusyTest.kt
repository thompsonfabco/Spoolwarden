package com.thompsonfabco.spoolwarden.ui.settings

import android.os.Build
import android.os.Looper
import androidx.activity.ComponentActivity
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.StateRestorationTester
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.SpoolwardenApp
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.data.Settings
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.net.fingerprint
import com.thompsonfabco.spoolwarden.net.serverCert
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.LocalTopBarActions
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.components.TopBarActions
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.io.File
import java.io.IOException
import java.net.InetAddress
import java.time.Duration
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import okhttp3.tls.HandshakeCertificates
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * Forget waits for the Hub: from the confirm on, the Forget button is busy and "Pair again" is off, also on a screen made
 * anew; the screen showing when it ends opens pairing, once; a pairing that cannot be cleared stays and is said so.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class HubForgetBusyTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>() // the activity the screens are drawn in

    private val hub = SettingsHub("Workshop Hub", "192.0.2.10:8443", "AB12".repeat(16), "0.5.3")

    private val cert = serverCert() // the certificate the pairing pins
    private val hubMayAnswer = CountDownLatch(1) // holds the Hub's answer to Forget back
    private val server = MockWebServer().apply { // the Hub: it answers the revoke when let, 404 to everything else
        useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                if (request.method != "DELETE" || request.url.encodedPath != "/api/pair") return MockResponse(code = 404)
                hubMayAnswer.await(WAIT_MS, TimeUnit.MILLISECONDS)
                return MockResponse(code = 200)
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val dir = kotlin.io.path.createTempDirectory("forget").toFile() // the pairing's store
    private val io = CoroutineScope(SupervisorJob() + Dispatchers.IO) // the store's own scope

    @Volatile private var full = false // the phone's storage takes no more writes

    private val real = PreferenceDataStoreFactory.create(scope = io) { File(dir, "s.preferences_pb") } // the store behind it
    private val settings = Settings(object : DataStore<Preferences> { // the app's settings, over a store that can fail
        override val data = real.data
        override suspend fun updateData(transform: suspend (Preferences) -> Preferences): Preferences {
            if (full) throw IOException("No space left on device")
            return real.updateData(transform)
        }
    })
    private val app by lazy { AppViewModel(RuntimeEnvironment.getApplication(), settings) } // outlives every screen

    @After fun finish() {
        hubMayAnswer.countDown()
        server.close()
        io.cancel()
        dir.deleteRecursively()
    }

    private fun settle(condition: () -> Boolean) {
        rule.waitUntil(WAIT_MS) {
            shadowOf(Looper.getMainLooper()).idleFor(Duration.ofMillis(250))
            condition()
        }
        rule.waitForIdle()
    }

    private fun shows(text: String) = rule.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()

    /** The whole app, paired, on Settings > Hub connection; the result can make the screen anew, as a rotation does. */
    private fun hubPage(): StateRestorationTester {
        runBlocking {
            // no update check: it could ask a server outside this test
            app.appSecurity.setUpdateCheck(false)
            app.appSecurity.setUpdateGitHub(false)
            settings.save(ServerConfig(listOf("127.0.0.1"), server.port, cert.fingerprint(), "fixture-token", "Workshop"))
        }
        val toast = SwToastState()
        val actions = TopBarActions()
        val screen = StateRestorationTester(rule)
        screen.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                CompositionLocalProvider(LocalToast provides toast, LocalTopBarActions provides actions) {
                    SpoolwardenApp(app, true, Appearance.Light, Look.Console, toast, actions)
                }
            }
        }
        settle { app.session.api.value != null }
        val tab = RuntimeEnvironment.getApplication().getString(Tab.Settings.label)
        rule.onNode(hasText(tab) and SemanticsMatcher.expectValue(SemanticsProperties.Role, Role.Tab)).performClick()
        rule.waitForIdle()
        rule.onNodeWithText("Hub connection").performClick()
        rule.waitForIdle()
        return screen
    }

    private fun confirmForget() {
        rule.onNodeWithText("Forget this Hub").performClick()
        rule.onNodeWithText("Forget").performClick()
        rule.waitForIdle()
    }

    @Test fun aForgetThatEndsAfterTheScreenWasMadeAnewOpensPairingOnce() {
        val screen = hubPage()
        confirmForget()
        screen.emulateSavedInstanceStateRestore()
        rule.waitForIdle()
        rule.onNodeWithText("Forget this Hub").assertIsNotEnabled()
        rule.onNodeWithText("Pair again").assertIsNotEnabled()

        hubMayAnswer.countDown()
        settle { shows("Scan QR code") }
        assertNull(runBlocking { settings.server.first() })

        // a step further into pairing: a second screen made anew stays there
        rule.onNodeWithText("Enter the address instead").performClick()
        settle { !shows("Scan QR code") }
        screen.emulateSavedInstanceStateRestore()
        rule.waitForIdle()
        rule.onNodeWithText("Scan QR code").assertDoesNotExist()
    }

    @Test fun aForgetThatCannotClearThePairingKeepsItAndSaysSo() {
        val sentence = RuntimeEnvironment.getApplication().getString(R.string.settings_hub_forget_failed)
        runBlocking { app.alertsStore.setOn(true) }
        try {
            hubPage()
            val stored = runBlocking { settings.server.first() }
            full = true
            hubMayAnswer.countDown()
            confirmForget()
            settle { shows(sentence) }
            assertNotNull(stored)
            assertEquals(stored, runBlocking { settings.server.first() })
            assertTrue("the alerts switch is as before", runBlocking { app.alertsStore.on.first() })
            rule.onNodeWithText("Forget this Hub").assertIsEnabled()
            rule.onNodeWithText("Pair again").assertIsEnabled()

            full = false
            confirmForget()
            settle { shows("Scan QR code") }
            assertNull(runBlocking { settings.server.first() })
        } finally {
            runBlocking { app.alertsStore.setOn(false) }
        }
    }

    @Test fun aScreenDrawnAnewWhileAForgetRunsIsBusyUntilItEnds() {
        var drawn by mutableStateOf(0)
        var forgetting by mutableStateOf(false)
        var forgets = 0
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                key(drawn) {
                    HubSettings(
                        hub = hub, state = HubState.Connected, onOpenSecurity = {}, onPairAgain = {},
                        onForget = { forgets++; forgetting = true }, setupUrl = { null }, forgetting = forgetting,
                    )
                }
            }
        }
        rule.onNodeWithText("Forget this Hub").assertIsEnabled().performClick()
        rule.onNodeWithText("Forget Workshop Hub?").assertExists()
        rule.onNodeWithText("Forget").performClick()
        rule.onNodeWithText("Forget Workshop Hub?").assertDoesNotExist()
        drawn++
        rule.onNodeWithText("Forget this Hub").assertIsNotEnabled().performClick()
        rule.onNodeWithText("Forget Workshop Hub?").assertDoesNotExist()
        rule.onNodeWithText("Pair again").assertIsNotEnabled()
        assertEquals("the Hub is asked once", 1, forgets)
        forgetting = false
        rule.onNodeWithText("Forget this Hub").assertIsEnabled()
        rule.onNodeWithText("Pair again").assertIsEnabled()
    }
}
