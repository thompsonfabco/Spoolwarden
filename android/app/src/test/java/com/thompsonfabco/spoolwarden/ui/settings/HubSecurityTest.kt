package com.thompsonfabco.spoolwarden.ui.settings

import android.os.Build
import androidx.activity.ComponentActivity
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isToggleable
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.data.AppSecurityPrefs
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import com.thompsonfabco.spoolwarden.net.HubSecurityRow
import com.thompsonfabco.spoolwarden.net.fingerprint
import com.thompsonfabco.spoolwarden.net.ipUrl
import com.thompsonfabco.spoolwarden.net.pinnedClient
import com.thompsonfabco.spoolwarden.net.serverCert
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.io.File
import java.net.InetAddress
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import okhttp3.tls.HandshakeCertificates
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

/** "On the Hub" of Settings > Security against stand-in Hubs: what is shown, and that nothing old stays. */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class HubSecurityTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>() // hosts the page

    /** A stand-in Hub that answers every request with [body] and [code], after [gate] when one is set. */
    private class StandIn {
        val cert = serverCert() // this stand-in's own certificate
        @Volatile var body = "" // the next answer
        @Volatile var code = 200 // its status
        @Volatile var gate: CountDownLatch? = null // holds the answer back
        @Volatile var asked = 0 // requests so far
        val server = MockWebServer().also { // serves it
            it.useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
            it.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    asked++
                    val reply = MockResponse.Builder().code(code).addHeader("Content-Type", "application/json").body(body).build()
                    gate?.await(WAIT_MS, TimeUnit.MILLISECONDS)
                    return reply
                }
            }
            it.start(InetAddress.getByName("127.0.0.1"), 0)
        }

        fun api(pin: String = cert.fingerprint()) =
            Api(pinnedClient(pin), { server.ipUrl("/").toString().trimEnd('/') }, { "tok" })
    }

    private val hub = StandIn() // the paired Hub
    private val other = StandIn() // the Hub paired afterwards
    private val api = MutableStateFlow<Api?>(null) // the client of the paired Hub
    private val connection = MutableStateFlow<Connection>(Connection.Online("hub")) // how it is reached
    private val problems = CopyOnWriteArrayList<Throwable>() // what went to the pairing screen's router
    private var paired by mutableStateOf(true) // whether a Hub is paired
    private lateinit var dir: File // the phone switches' store
    private lateinit var scope: CoroutineScope // runs that store
    private lateinit var prefs: AppSecurityPrefs // the phone switches

    @Before fun setUp() {
        dir = kotlin.io.path.createTempDirectory("hub-security").toFile()
        scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        prefs = AppSecurityPrefs(PreferenceDataStoreFactory.create(scope = scope) { File(dir, "app_security.preferences_pb") })
        hub.body = answer(row("trusted", "bool", "true"))
        api.value = hub.api()
    }

    @After fun tearDown() {
        hub.gate?.countDown()
        // DataStore shows a new value before the file has its name, so a write can still be under way: let it end
        runBlocking { scope.coroutineContext.job.cancelAndJoin() }
        dir.deleteRecursively()
        hub.server.close()
        other.server.close()
    }

    private fun row(id: String, kind: String, value: String?, state: String = "ok", more: String = "") =
        """{"id":"$id","group":"g","kind":"$kind","label":"l","explain":"Explained on this page","state":"$state"""" +
            (value?.let { ""","value":$it""" }.orEmpty()) + more + "}"

    private fun answer(vararg rows: String) = """{"rows":[${rows.joinToString()}],"console_path":"#elsewhere"}"""
    private fun text(id: Int) = RuntimeEnvironment.getApplication().getString(id)
    private val trusted = "Trusted computers" // the row every answer of [hub] holds
    private val notTold = R.string.settings_app_security_hub_not_told // the line for 404 and 403
    private val unreachable = R.string.settings_app_security_hub_unreachable // the line for a lost or refusing Hub
    private val unreadable = R.string.settings_app_security_hub_unreadable // the line for an answer that cannot be read

    private fun page() {
        val source = HubSecuritySource(api, connection) { problems += it }
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                SecuritySettings(false, {}, prefs = prefs) {
                    HubSecuritySection(source, paired, setupUrl = { "https://192.0.2.10:8443/setup" })
                }
            }
        }
    }

    private fun there(shown: String) = rule.onAllNodes(hasText(shown)).fetchSemanticsNodes().isNotEmpty()
    private fun waitFor(shown: String) = rule.waitUntil(WAIT_MS) { there(shown) }
    private fun reads(label: String, value: String) = rule.onNode(hasText(label) and hasText(value)).assertExists()

    private fun onlyTheLine(line: Int) {
        waitFor(text(line))
        rule.onNodeWithText(trusted).assertDoesNotExist()
        rule.onAllNodes(isToggleable()).assertCountEquals(3)
    }

    @Test fun everyKindAndStateReadsUnderItsHeadingAndNothingCanBeChanged() {
        hub.body = answer(
            row("update_schedule", "choice", "\"daily\""),
            row("trusted", "bool", "true"),
            row("public_changes", "bool", "false"),
            row("lan", "list", """{"count":3}"""),
            row("hosts", "list", null, state = "unknown"),
            row("passphrase", "action", """{"set":true}"""),
            row("push", "bool", null, state = "governed", more = ""","governed_by":"enterprise""""),
            row("auto_updates", "link", "false"),
        )
        page()
        waitFor(trusted)
        reads(trusted, "On")
        reads("Allow changes from the public address", "Off")
        reads("Home network ranges", "3")
        reads("Other names for the Hub page", "Not known")
        reads("Web passphrase", "Set")
        reads("Alerts to phones while the web app is closed", "Set by Enterprise policy")
        reads("Automatic updates", "Off")
        reads("How often to check for updates", "Every day")
        rule.onNodeWithText("Names for this page").assertDoesNotExist()
        rule.onNodeWithText("Explained on this page", substring = true).assertDoesNotExist()
        // headings and rows stand in the table's order, below this phone's switches
        val order = listOf(
            "This phone", "On the Hub", "Changes on the Hub page", trusted, "Who can reach the Hub", "Home network ranges",
            "Web app and remote access", "Web passphrase", "Backups and updates", "Automatic updates",
        )
        val tops = order.map { rule.onNode(hasText(it)).fetchSemanticsNode().boundsInRoot.top }
        assertEquals(tops.sorted(), tops)
        rule.onAllNodes(isToggleable()).assertCountEquals(3)
        rule.onAllNodes(hasSetTextAction()).assertCountEquals(0)
        rule.onNodeWithText("Open the Hub page").assertExists()
    }

    @Test fun anEarlierYesForPrintersOnlyReadsAsThat() {
        hub.body = answer(row("trusted", "bool", "true"), row("public_changes", "bool", "false", more = ""","printers_only":true"""))
        page()
        waitFor(trusted)
        reads("Allow changes from the public address", "On for printers only")
        rule.onNodeWithText(text(R.string.settings_security_public_printers_only_explain)).assertExists()
    }

    @Test fun theRemovalOfUnusedDevicesReadsUnderPairedDevices() {
        hub.body = answer(row("trusted", "bool", "true"), row("device_idle_days", "int", "30", more = ""","off":0"""))
        page()
        waitFor(trusted)
        reads("Remove devices not used for (days)", "30")
        rule.onNodeWithText("Paired devices").assertExists()
    }

    @Test fun unknownRowsDoNoHarmAndAWrongValueIsNotKnown() {
        hub.body = answer(
            row("from_a_later_hub", "bool", "true"),
            row("hosts", "a_new_kind", "1"),
            row("lan", "list", "1", state = "a_new_state"),
            row("trusted", "bool", "\"false\"", more = ""","added":[1]"""),
            row("public_changes", "bool", null),
            row("passphrase", "action", "false"),
            row("update_schedule", "choice", "\"hourly\""),
        )
        page()
        waitFor(trusted)
        for (label in listOf(trusted, "Allow changes from the public address", "Web passphrase", "How often to check for updates")) {
            reads(label, "Not known")
        }
        rule.onNodeWithText("Off").assertDoesNotExist()
        rule.onNodeWithText("Home network ranges").assertDoesNotExist()
        rule.onNodeWithText("Other names for the Hub page").assertDoesNotExist()
        rule.onNodeWithText("Who can reach the Hub").assertDoesNotExist()
    }

    /** No row of the table with a number has words on the phone yet, so the reading is checked by itself. */
    @Test fun aNumberReadsAsItselfAndTheOffNumberAsOff() {
        val tries = SECURITY_TABLE.first { it.id == SecurityId.LoginTries }
        fun read(value: String?) = hubReading(
            tries, HubSecurityRow("login_tries", "int", "ok", value?.let { Json.parseToJsonElement(it) }, Json.parseToJsonElement("0")),
        )
        assertEquals(HubReading.Number(5), read("5"))
        assertEquals(HubReading.Word(R.string.status_off), read("0"))
        for (wrong in listOf(null, "\"0\"", "false", "{}")) assertEquals(wrong, HubReading.Word(R.string.hub_not_known), read(wrong))
    }

    @Test fun everyRowOfTheHubsTableHasTheSameNameInTheApp() {
        val xml = File("../../server/spoolwarden/security_table.xml").readText()
        val names = Regex("<setting\\s+id=\"([a-z_]+)\"").findAll(xml).map { it.groupValues[1] }.toList()
        assertEquals(names, SECURITY_TABLE.map { it.id.wire })
    }

    @Test fun anOlderHubAndARefusedPhoneAreSentToTheHubPage() {
        hub.code = 404
        hub.body = """{"error":"not_found","message":"No such route"}"""
        page()
        onlyTheLine(notTold)
        assertTrue(problems.isEmpty())
        hub.code = 403
        hub.body = """{"error":"forbidden","message":"Not for this phone"}"""
        connection.value = Connection.Offline
        onlyTheLine(unreachable)
        connection.value = Connection.Online("hub")
        onlyTheLine(notTold)
    }

    @Test fun anUnreadableAnswerHasItsLine() {
        hub.body = "<html>"
        page()
        onlyTheLine(unreadable)
    }

    @Test fun aHubThatCannotBeReachedHasItsLine() {
        hub.server.close()
        page()
        onlyTheLine(unreachable)
    }

    @Test fun aRefusingHubIsNotAskedAndHasItsLine() {
        connection.value = Connection.Refusing("hub")
        page()
        onlyTheLine(unreachable)
        assertEquals(0, hub.asked)
    }

    @Test fun withNoHubPairedThereIsOneLineAndTheSwitchesStillWork() {
        paired = false
        api.value = null
        connection.value = Connection.Unpaired
        page()
        onlyTheLine(R.string.settings_hub_none)
        rule.onNodeWithText("Open the Hub page").assertDoesNotExist()
        rule.onNodeWithText(text(R.string.settings_app_security_update_check)).performClick()
        rule.waitUntil(WAIT_MS) { runBlocking { !prefs.updateCheck.first() } }
    }

    @Test fun whileTheHubIsStillLookedForThePageSaysCheckingAndShowsNoRow() {
        connection.value = Connection.Checking
        page()
        onlyTheLine(R.string.common_checking)
        assertEquals(0, hub.asked)
        connection.value = Connection.Online("hub")
        waitFor(trusted)
        connection.value = Connection.Checking
        onlyTheLine(R.string.common_checking)
        connection.value = Connection.Offline
        onlyTheLine(unreachable)
        connection.value = Connection.Checking
        onlyTheLine(R.string.common_checking)
    }

    @Test fun rowsGoWhenTheHubIsLostAndAreReadAnewWhenItIsReached() {
        page()
        waitFor(trusted)
        connection.value = Connection.Offline
        onlyTheLine(unreachable)
        hub.body = answer(row("trusted", "bool", "false"))
        connection.value = Connection.Online("hub")
        waitFor(trusted)
        reads(trusted, "Off")
        assertEquals(2, hub.asked)
    }

    @Test fun afterPairingWithAnotherHubNoRowOfTheFirstIsShownAlsoWhenItAnswersLate() {
        page()
        waitFor(trusted)
        val late = CountDownLatch(1)
        hub.gate = late
        connection.value = Connection.Offline
        rule.waitForIdle()
        connection.value = Connection.Online("hub")
        rule.waitUntil(WAIT_MS) { hub.asked == 2 } // the first Hub holds its second answer back
        other.body = answer(row("lan", "list", """{"count":2}"""))
        api.value = other.api()
        waitFor("Home network ranges")
        late.countDown()
        Thread.sleep(500) // time for the late answer to arrive
        rule.waitForIdle()
        rule.onNodeWithText(trusted).assertDoesNotExist()
        reads("Home network ranges", "2")
    }

    @Test fun aRevokedTokenGoesToTheRouter() {
        hub.code = 401
        hub.body = """{"error":"unauthorized","message":"Pair again"}"""
        page()
        onlyTheLine(unreachable)
        assertEquals("unauthorized", (problems.single() as com.thompsonfabco.spoolwarden.net.ApiError).code)
    }

    @Test fun aChangedCertificateGoesToTheRouter() {
        api.value = hub.api(pin = serverCert().fingerprint())
        page()
        onlyTheLine(unreachable)
        assertTrue(problems.single() is FingerprintMismatch)
    }
}
