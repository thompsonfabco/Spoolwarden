package com.thompsonfabco.spoolwarden.ui.demo

import android.os.Looper
import androidx.activity.ComponentActivity
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.performClick
import com.thompsonfabco.spoolwarden.SpoolwardenApp
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.net.fingerprint
import com.thompsonfabco.spoolwarden.net.serverCert
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.LocalTopBarActions
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.components.TopBarActions
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.net.InetAddress
import java.time.Duration
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.coroutines.runBlocking
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import okhttp3.tls.HandshakeCertificates
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * The whole app paired with a Hub, on a screen other than Home: the demo starts or ends while the phone is away from the
 * Hub, and after the reconnect the notice follows the Hub's paired answer.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34], qualifiers = "w411dp-h1100dp")
class DemoNoticeReconnectTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>() // the activity the app is drawn in

    private val paths = CopyOnWriteArrayList<String>() // the paths the Hub was asked for, in order

    @Volatile private var demo = false // whether the Hub runs in demo

    @Volatile private var away = false // the Hub refuses every request
    private val cert = serverCert() // the certificate the pairing pins

    /** The Hub: its name and demo on both answers, 404 for everything else. */
    private val server = MockWebServer().apply {
        useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.url.encodedPath
                paths += path
                return when {
                    away -> MockResponse(code = 503)
                    path == INFO || path == HUB ->
                        MockResponse(code = 200, body = """{"name":"Workshop","version":"1","api":1,"language":"en","demo":$demo}""")
                    else -> MockResponse(code = 404, body = """{"error":"missing"}""")
                }
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val app by lazy { AppViewModel(RuntimeEnvironment.getApplication()) } // the app's own session, settings and router

    @After fun finish() {
        runBlocking { app.settings.clear() }
        server.close()
    }

    /** Also moves the main thread's clock: the search for a Hub that is away ends by a timeout on it. */
    private fun settle(condition: () -> Boolean) {
        rule.waitUntil(WAIT_MS) {
            shadowOf(Looper.getMainLooper()).idleFor(Duration.ofMillis(250))
            condition()
        }
        rule.waitForIdle()
    }

    private fun noticeShown() = rule.onAllNodesWithText("Demo data. Nothing here is real.").fetchSemanticsNodes().isNotEmpty()

    private fun online() = app.session.connection.value is Connection.Online

    private fun reconnect(before: Boolean) {
        demo = before
        runBlocking {
            // no update check: it could ask a server outside this test
            app.appSecurity.setUpdateCheck(false)
            app.appSecurity.setUpdateGitHub(false)
            app.settings.save(ServerConfig(listOf("127.0.0.1"), server.port, cert.fingerprint(), "fixture-token", "Workshop"))
        }
        val toast = SwToastState()
        val actions = TopBarActions()
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                CompositionLocalProvider(LocalToast provides toast, LocalTopBarActions provides actions) {
                    SpoolwardenApp(app, true, Appearance.Light, Look.Console, toast, actions)
                }
            }
        }
        settle { online() && HUB in paths && noticeShown() == before }
        val label = RuntimeEnvironment.getApplication().getString(Tab.Settings.label)
        rule.onNode(hasText(label) and SemanticsMatcher.expectValue(SemanticsProperties.Role, Role.Tab)).performClick()
        rule.waitForIdle()

        away = true
        rule.runOnIdle { app.session.refresh() }
        settle { app.session.connection.value is Connection.Refusing }
        assertEquals("kept while the Hub is away", before, noticeShown())

        demo = !before
        paths.clear()
        away = false
        rule.runOnIdle { app.session.refresh() }
        settle { online() && INFO in paths }
        settle { noticeShown() == !before }
    }

    @Test fun aDemoStartedMeanwhileShowsTheNotice() = reconnect(before = false)

    @Test fun aDemoLeftMeanwhileTakesTheNoticeAway() = reconnect(before = true)

    private companion object {
        const val INFO = "/api/info" // the public answer, also the probe for the connection
        const val HUB = "/api/hub" // the paired answer
    }
}
