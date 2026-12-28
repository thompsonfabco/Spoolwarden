package com.thompsonfabco.spoolwarden.ui.hub

import android.content.Context
import android.os.Build
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.LifecycleRegistry
import androidx.lifecycle.compose.LocalLifecycleOwner
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.nav.hubAddress
import com.thompsonfabco.spoolwarden.nav.hubState
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.DatastoreStatus
import com.thompsonfabco.spoolwarden.net.DatastoreWire
import com.thompsonfabco.spoolwarden.net.Endpoints
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import com.thompsonfabco.spoolwarden.net.fingerprint
import com.thompsonfabco.spoolwarden.net.httpsServer
import com.thompsonfabco.spoolwarden.net.pinnedClient
import com.thompsonfabco.spoolwarden.net.serverCert
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.session.PairRouter
import com.thompsonfabco.spoolwarden.session.ServerSession
import com.thompsonfabco.spoolwarden.ui.app.hubReach
import com.thompsonfabco.spoolwarden.ui.app.nav.DatastoreReread
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

private const val NOW = 100_000_000_000L // the clock of these tests, epoch millis
private const val HOUR_MS = 3_600_000L // one hour, epoch millis
private const val NO_PART = """"inventory":"unchecked","listener":"unchecked","schema":"unchecked","privileges":"unchecked"""" // files mode

// answers the server's own datastore_status.view and withheld made (server/spoolwarden/datastore_status.py)
private const val HOME = // a healthy Hub with its files
    """{"format":1,"available":true,"mode":"HOME","generation":0,"reason":"","message":"","action":"","action_id":"",""" +
        """"progress":"none","backup_age_s":null,"components":{$NO_PART}}"""
private const val MIGRATING = // the record says a move
    """{"format":1,"available":true,"mode":"MIGRATING","generation":0,"reason":"migrating",""" +
        """"message":"The database is being moved (maintenance window).",""" +
        """"action":"when no conversion is running: `sudo spoolwarden datastore migrate --resume` or `--abandon`",""" +
        """"action_id":"migrating","progress":"none","backup_age_s":null,"components":{$NO_PART}}"""
private const val ALL_OK = // a healthy Hub in PostgreSQL with an external inventory
    """{"format":1,"available":true,"mode":"ENTERPRISE_PG","generation":0,"reason":"","message":"","action":"",""" +
        """"action_id":"","progress":"none","backup_age_s":null,""" +
        """"components":{"inventory":"unchecked","listener":"ok","schema":"ok","privileges":"ok"}}"""

private fun parse(text: String): JsonObject = Json.parseToJsonElement(text) as JsonObject

private fun status(text: String, members: String = ""): DatastoreStatus =
    DatastoreWire.status(JsonObject(parse(text) + parse("{$members}")))!!

private fun DatastorePanel.words(context: Context): List<String> = quiet?.let { listOf(it.resolve(context)) } ?: lines.map {
    when (it) {
        is HubLine.Note -> it.text.resolve(context)
        is HubLine.Field -> "${it.label.resolve(context)}: ${it.value.resolve(context)}"
        is HubLine.Check -> it.text
    }
}

/** A lifecycle the test moves itself: the screen shown, hidden by a sleeping phone, shown again. */
private class Screen : LifecycleOwner {
    val registry = LifecycleRegistry.createUnsafe(this) // moved by the test
    override val lifecycle: Lifecycle get() = registry // what the screen reads
}

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S])
class DatastoreTruthTest {
    @get:Rule val compose = createComposeRule() // draws the effect under test

    private val context: Context = RuntimeEnvironment.getApplication() // resolves the catalogue's words
    private val cert = serverCert("kit.local") // the certificate the app is paired with
    private val servers = mutableListOf<MockWebServer>() // closed after each test
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default) // the session's
    @Volatile private var code = 200 // what /api/info answers with now

    @After fun tearDown() {
        scope.cancel()
        servers.forEach { it.close() }
    }

    private fun hub(): MockWebServer = httpsServer(cert, "127.0.0.3").also {
        it.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest) =
                MockResponse(code = code, body = """{"error":"datastore_refused","code":"datastore_refused"}""")
        }
        servers += it
    }

    private fun shown(
        a: DatastoreStatus,
        reach: HubReach = HubReach.Serving,
        read: Long = 0,
        unreachedAt: Long = Long.MAX_VALUE,
        failure: DatastoreFailure? = null,
    ) = datastorePanel(DatastoreUi(a, NOW - read, failure = failure), reach == HubReach.Serving, NOW, reach, unreachedAt)!!
        .words(context)

    // --- 1: a Hub that answers and refuses is reached ---

    @Test fun aRefusingHubIsFoundAndSaidToRefuse(): Unit = runBlocking {
        val server = hub()
        val endpoints = Endpoints(listOf("127.0.0.3"), server.port)
        for ((answered, serves) in listOf(503 to false, 500 to false, 200 to true)) {
            code = answered
            assertEquals("127.0.0.3", endpoints.firstReachable(pinnedClient(cert.fingerprint())) { emptyList() })
            assertEquals("$answered", serves, endpoints.serving)
        }
    }

    @Test fun theSessionTellsRefusingFromServingAndFromGone(): Unit = runBlocking {
        val server = hub()
        code = 503
        val configs = MutableStateFlow<ServerConfig?>(ServerConfig(listOf("127.0.0.3"), server.port, cert.fingerprint(), "tok", "Hub"))
        val s = ServerSession(scope, configs, { configs.value = it }, { emptyList() }, PairRouter(), now = { NOW })
        suspend fun await(wanted: Connection) = withTimeout(WAIT_MS) { s.connection.first { it == wanted } }
        await(Connection.Refusing("127.0.0.3"))
        assertEquals("a Hub that answered was not missed", 0L, s.unreachedAt.value)
        code = 200
        s.recheck()
        await(Connection.Online("127.0.0.3"))
        server.close()
        s.recheck()
        await(Connection.Offline)
        assertEquals(NOW, s.unreachedAt.value)
    }

    @Test fun theChipAndTheSheetSayThatTheHubRefuses() {
        val paired = ServerConfig(listOf("192.0.2.10"), 8710, "ab", "tok", "Hub")
        val refusing = Connection.Refusing("192.0.2.11")
        assertEquals(HubState.Refusing, hubState(refusing, null, paired))
        assertEquals("192.0.2.11:8710", hubAddress(refusing, paired))
        assertEquals(HubReach.Refusing, hubReach(refusing))
        val words = context.getString(HubState.Refusing.sentence, "Hub", "192.0.2.11:8710")
        assertEquals("Hub at 192.0.2.11:8710 answers, but refuses requests now.", words)
    }

    @Test fun aRefusingHubsStatusIsShownAsTheHubsPresentWord() {
        val lines = shown(status(MIGRATING), HubReach.Refusing)
        assertEquals("The Hub answers, but refuses requests now.", lines[0])
        assertEquals("Mode: Moving to PostgreSQL", lines[1])
        assertTrue("The database is being moved (maintenance window)." in lines)
        assertFalse(lines.toString(), lines.any { "cannot be reached" in it })
        // a healthy status beside a Hub that refuses is not one quiet line
        assertEquals(listOf("The Hub answers, but refuses requests now.", "Mode: Files on this Hub"), shown(status(HOME), HubReach.Refusing))
    }

    @Test fun aStatusReadAfterTheLastFailedLookOutranksOffline() {
        val after = shown(status(HOME), HubReach.Unreached, read = 1_000, unreachedAt = NOW - 2_000)
        assertEquals(listOf("Database: all well (Files on this Hub)"), after)
        val before = shown(status(HOME), HubReach.Unreached, read = 3_000, unreachedAt = NOW - 2_000)
        assertEquals("The Hub cannot be reached now.", before[0])
    }

    // --- 2: nothing on screen is without its age, and coming back reads again ---

    @Test fun anOldHealthyLineSaysWhenItWasRead() {
        assertEquals(listOf("Database: all well (Files on this Hub)"), shown(status(HOME), read = 299_000))
        assertEquals(listOf("Database: all well (Files on this Hub) · Read 8 h ago"), shown(status(HOME), read = 8 * HOUR_MS))
        val public = status("""{"format":1,"available":false,"mode":"HOME","reason":"","action":"","action_id":""}""")
        assertEquals(
            listOf("Database mode: Files on this Hub. The Hub shows this phone no more than that. · Read 5 min ago"),
            shown(public, read = 300_000),
        )
    }

    @Test fun theStatusIsReadOnOpeningOnResumeAndOnAChangeOfTheHub() {
        val screen = Screen()
        var reach by mutableStateOf(HubReach.Serving)
        var reads = 0
        fun expect(count: Int, why: String) {
            compose.waitForIdle()
            assertEquals(why, count, reads)
        }
        fun move(state: Lifecycle.State) = compose.runOnUiThread { screen.registry.currentState = state }
        move(Lifecycle.State.RESUMED)
        compose.setContent {
            CompositionLocalProvider(LocalLifecycleOwner provides screen) { DatastoreReread(Unit, reach) { reads++ } }
        }
        expect(1, "the screen opens")
        move(Lifecycle.State.CREATED)
        expect(1, "the phone sleeps")
        move(Lifecycle.State.RESUMED)
        expect(2, "it wakes")
        reach = HubReach.Refusing
        expect(3, "the Hub starts to refuse")
        reach = HubReach.Unreached
        expect(3, "nothing is asked of a Hub that is not reached")
        reach = HubReach.Serving
        expect(4, "reached again")
    }

    // --- 3: a silent Hub is expected only during a move that was running, and lately ---

    @Test fun silenceIsExpectedOnlyDuringARunningMoveReadWithinTheHour() {
        fun expected(a: DatastoreStatus, read: Long = 0) =
            shown(a, HubReach.Unreached, read, failure = DatastoreFailure.Unreached).any { "That is expected" in it }
        val step = """"progress":"available","phase":"archive","done":1,"total":2,"observed_age_s":5"""
        assertTrue(expected(status(MIGRATING)))
        assertTrue(expected(status(MIGRATING, step), read = HOUR_MS - 1_000))
        assertFalse(expected(status(MIGRATING, step), read = HOUR_MS))
        for (stop in listOf("conversion_stopped", "migration_interrupted", "stale_dataset")) {
            assertFalse(stop, expected(status(MIGRATING, """$step,"reason":"$stop","action_id":"$stop"""")))
        }
    }

    // --- 4: what the app cannot understand is never "all well" ---

    @Test fun everyFieldMissingOfAWrongTypeOrUnknownIsNotAllWell() {
        val wrong = listOf<JsonElement>(JsonNull, JsonPrimitive(7), JsonPrimitive("7"), JsonPrimitive(true), JsonArray(emptyList()))
        // the fields that may be null or a number of their own
        val nullable = setOf("backup_age_s")
        val numbers = setOf("backup_age_s", "generation") // generation is not read
        for (text in listOf(HOME, ALL_OK)) {
            val whole = parse(text)
            assertTrue(shown(status(text))[0].startsWith("Database: all well"))
            for (key in whole.keys - "generation") {
                val changed = buildList {
                    add("$key missing" to JsonObject(whole - key))
                    for (value in wrong) {
                        if (key in nullable && value == JsonNull) continue
                        if (key in numbers && value == JsonPrimitive(7)) continue
                        if (key == "available" && value == JsonPrimitive(true)) continue
                        add("$key $value" to JsonObject(whole + (key to value)))
                    }
                    add("$key unknown" to JsonObject(whole + (key to JsonPrimitive("moon"))))
                }
                for ((why, answer) in changed) {
                    val a = DatastoreWire.status(answer) ?: continue // another format or no mode: "Update the app"
                    assertFalse("$why: ${shown(a)}", shown(a).any { "all well" in it || "no more than that" in it })
                }
            }
        }
        assertEquals("The Hub did not say how its database is doing.", shown(status(HOME, """"reason":null"""))[0])
    }

    @Test fun anUnknownPartStateAFailedPartOrAStepWithoutItsNameIsNotAllWell() {
        for (members in listOf(
            """"components":{"listener":"slow"}""",
            """"components":{"listener":"failed"}""",
            """"components":{}""",
            """"progress":"available"""",
            """"progress":"available","phase":"finished","done":-1,"total":0,"observed_age_s":1""",
            """"progress":"warp"""",
            """"action_id":"schema_mismatch"""",
        )) {
            assertFalse(members, shown(status(ALL_OK, members)).any { "all well" in it })
        }
        assertNull(DatastoreWire.status(JsonObject(parse(HOME) + ("format" to JsonPrimitive("1")))))
    }

    // --- 5: the small ones ---

    @Test fun anAbandonedMoveKeepsTheModeInItsLine() {
        val a = status(HOME, """"progress":"available","phase":"abandoned","done":null,"total":null,"observed_age_s":9""")
        assertEquals(listOf("Database: all well (Files on this Hub) · The move was abandoned"), shown(a))
    }

    @Test fun oldAgesAreToldInDaysAndAbsurdCountsNotAtAll() {
        val step = """"progress":"available","phase":"import","done":-1,"total":0,"observed_age_s":5"""
        val lines = shown(status(MIGRATING, """$step,"backup_age_s":31568400"""))
        assertTrue(lines.toString(), "Last backup: 365 days ago" in lines)
        assertFalse(lines.toString(), lines.any { it.startsWith("Imported") })
    }

    @Test fun commandsAreShownWithoutBackticks() {
        val stopped = status(MIGRATING, """"reason":"conversion_stopped","action_id":"conversion_stopped"""") // a running move shows no command
        val todo = shown(stopped).single { it.startsWith("What to do") }
        assertTrue(todo, "sudo spoolwarden datastore migrate --resume" in todo)
        assertFalse(todo, "`" in todo)
    }

    @Test fun aChangedCertificateAndAMissingPermissionAreNotToldAsUnreached() {
        assertEquals(DatastoreFailure.WrongCertificate, datastoreFailure(FingerprintMismatch("ab", "cd")))
        assertEquals(DatastoreFailure.NoPermission, datastoreFailure(ApiError(0, "local_network", "x")))
        for ((reach, word) in listOf(HubReach.WrongCertificate to "certificate", HubReach.NoPermission to "local network")) {
            val lines = shown(status(HOME), reach)
            assertTrue(lines.toString(), word in lines[0] && lines.none { "cannot be reached" in it })
        }
    }
}
