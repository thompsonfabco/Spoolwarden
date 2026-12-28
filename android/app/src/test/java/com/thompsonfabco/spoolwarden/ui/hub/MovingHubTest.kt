package com.thompsonfabco.spoolwarden.ui.hub

import android.content.Context
import android.os.Build
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.nav.hubState
import com.thompsonfabco.spoolwarden.ui.settings.word
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.DatastoreStatus
import com.thompsonfabco.spoolwarden.net.DatastoreWire
import com.thompsonfabco.spoolwarden.net.Endpoints
import com.thompsonfabco.spoolwarden.net.fingerprint
import com.thompsonfabco.spoolwarden.net.httpsServer
import com.thompsonfabco.spoolwarden.net.pinnedClient
import com.thompsonfabco.spoolwarden.net.serverCert
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.session.PairRouter
import com.thompsonfabco.spoolwarden.session.ServerSession
import com.thompsonfabco.spoolwarden.ui.app.hubReach
import com.thompsonfabco.spoolwarden.ui.printers.PrinterHelp
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

private const val NOW = 100_000_000L // the clock of these tests, epoch millis
private const val WAIT = "The move is running. Wait for it to end." // the web pages' words for a running move

/** The Hub's short answer while its record says a move: no progress and no step. */
private const val SHORT =
    """{"format":1,"available":false,"mode":"MIGRATING","reason":"migrating",""" +
        """"action":"run `sudo spoolwarden datastore migrate --resume`","action_id":"migrating"}"""

/** A whole answer after the switch, the old files still being put away and the listener waiting for that. */
private const val ARCHIVING =
    """{"format":1,"available":true,"mode":"ENTERPRISE_PG","generation":1,"reason":"listener_pending",""" +
        """"message":"The listener has not started.","action":"restart it","action_id":"listener_pending",""" +
        """"progress":"available","phase":"archive","done":null,"total":null,"observed_age_s":4,"backup_age_s":null,""" +
        """"components":{"inventory":"ok","listener":"failed","schema":"ok","privileges":"ok"}}"""

private fun status(text: String): DatastoreStatus = DatastoreWire.status(Json.parseToJsonElement(text) as JsonObject)!!

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S])
class MovingHubTest {
    private val context: Context = RuntimeEnvironment.getApplication() // resolves the catalogue's words
    private val cert = serverCert("kit.local") // the certificate the app is paired with
    private val servers = mutableListOf<MockWebServer>() // closed after each test
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default) // the session's
    @Volatile private var code = 503 // what /api/info answers with now
    @Volatile private var reason = "migrating" // the refusal's reason it answers with
    @Volatile private var error = "datastore_refused" // the refusal's error code
    @Volatile private var stopped = "" // the action of a stopped move, when the refusal names one

    @After fun tearDown() {
        scope.cancel()
        servers.forEach { it.close() }
    }

    private fun hub(): MockWebServer = httpsServer(cert, "127.0.0.3").also {
        it.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest) =
                MockResponse(code = code, body = """{"error":"$error","reason":"$reason","stopped":"$stopped"}""")
        }
        servers += it
    }

    private fun shown(a: DatastoreStatus, read: Long = 0): List<String> =
        datastorePanel(DatastoreUi(a, NOW - read), true, NOW)!!.lines.map {
            when (it) {
                is HubLine.Note -> it.text.resolve(context)
                is HubLine.Field -> "${it.label.resolve(context)}: ${it.value.resolve(context)}"
                is HubLine.Check -> it.text
            }
        }

    @Test fun aRunningMoveOffersNoCommand() {
        val lines = shown(status(SHORT))
        assertTrue(lines.toString(), WAIT in lines)
        assertFalse(lines.toString(), lines.any { "What to do" in it || "sudo" in it })
        // an answer kept for an hour no longer says that the move runs
        assertFalse(WAIT in shown(status(SHORT), read = 3_600_000))
    }

    @Test fun aStoppedMoveOffersItsCommand() {
        val lines = shown(status(SHORT.replace(""""reason":"migrating"""", """"reason":"conversion_stopped"""")))
        assertTrue(lines.toString(), lines.any { it.startsWith("What to do") })
        assertFalse(WAIT in lines)
    }

    @Test fun aListenerThatWaitsForTheRunningMoveIsNotCalledFailed() {
        val lines = shown(status(ARCHIVING))
        assertTrue(lines.toString(), WAIT in lines)
        assertTrue(lines.toString(), lines.any { it.endsWith(": Waiting") })
        assertFalse(lines.toString(), lines.any { it.endsWith(": Failed") || "What to do" in it })
    }

    @Test fun onlyA503ForAMoveSaysTheHubIsMoving(): Unit = runBlocking {
        val server = hub()
        val endpoints = Endpoints(listOf("127.0.0.3"), server.port)
        for ((answer, moving) in listOf((503 to "migrating") to true, (503 to "database_unreachable") to false, (500 to "migrating") to false)) {
            code = answer.first
            reason = answer.second
            endpoints.firstReachable(pinnedClient(cert.fingerprint())) { emptyList() }
            assertEquals("$answer", moving, endpoints.moving)
        }
    }

    @Test fun theSessionSaysThatTheRefusingHubIsMoving(): Unit = runBlocking {
        val server = hub()
        val configs = MutableStateFlow<ServerConfig?>(ServerConfig(listOf("127.0.0.3"), server.port, cert.fingerprint(), "tok", "Hub"))
        val s = ServerSession(scope, configs, { configs.value = it }, { emptyList() }, PairRouter())
        withTimeout(WAIT_MS) { s.connection.first { it == Connection.Refusing("127.0.0.3", moving = true) } }
    }

    /** What the app's own session makes of the Hub's answer. */
    private fun connected(): Connection = runBlocking {
        val server = hub()
        val configs = MutableStateFlow<ServerConfig?>(ServerConfig(listOf("127.0.0.3"), server.port, cert.fingerprint(), "tok", "Hub"))
        val s = ServerSession(scope, configs, { configs.value = it }, { emptyList() }, PairRouter())
        withTimeout(WAIT_MS) { s.connection.first { it is Connection.Refusing } }
    }

    private val paired = ServerConfig(listOf("127.0.0.3"), 8710, "ab", "tok", "Hub") // a phone paired with that Hub

    @Test fun aStoppedMoveIsNotToldAsARunningOne() {
        for (ident in listOf("conversion_stopped", "conversion_stopped.resume", "conversion_stopped.abandon")) {
            stopped = ident
            val state = hubState(connected(), null, paired)
            assertEquals(ident, "Needs a look", context.getString(state.word))
            assertEquals(ident, "The move to PostgreSQL stopped before it ended.", context.getString(state.sentence))
        }
    }

    @Test fun aBusyDatabaseIsToldAsBusy() {
        error = "ent_db_unavailable"
        for (why in listOf("pool_exhausted", "conflict")) {
            reason = why
            val connection = connected()
            val state = hubState(connection, null, paired)
            assertEquals(why, "Enterprise database is busy. Try again.", context.getString(state.sentence))
            assertEquals(why, "Waiting", context.getString(state.word))
            val a = status(SHORT.replace("MIGRATING", "ENTERPRISE_PG").replace("\"migrating\"", "\"hub_unanswered\""))
            val panel = datastorePanel(DatastoreUi(a, NOW), false, NOW, hubReach(connection))!!
            val lines = panel.lines.filterIsInstance<HubLine.Note>().map { it.text.resolve(context) }
            assertTrue(lines.toString(), lines.any { "busy" in it })
            assertFalse(lines.toString(), lines.any { "start the Hub" in it || "did not answer" in it || "refuses" in it })
        }
    }

    @Test fun aBusyDatabaseIsSaidToBeBusyEvenWhenItsStatusIsWell() {
        error = "ent_db_unavailable"
        reason = "pool_exhausted"
        val a = status(ARCHIVING.replace("listener_pending", ""))
        val panel = datastorePanel(DatastoreUi(a, NOW), false, NOW, hubReach(connected()))!!
        val lines = panel.lines.filterIsInstance<HubLine.Note>().map { it.text.resolve(context) }
        assertTrue(lines.toString(), "Enterprise database is busy. Try again." in lines)
    }

    @Test fun aHeldRestoreNamesTheCommandThatTellsWhichWordGoesOn() {
        val a = status(SHORT.replace("MIGRATING", "RECOVERY_REQUIRED").replace("\"migrating\"", "\"restore_interrupted\""))
        val lines = shown(a)
        assertTrue(lines.toString(), lines.any { "sudo spoolwarden datastore verify" in it })
        assertFalse(lines.toString(), lines.any { "--abandon" in it })
    }

    @Test fun theChipOfAMovingHubSaysWaitingAndNotNeedsALook() {
        val paired = ServerConfig(listOf("192.0.2.10"), 8710, "ab", "tok", "Hub")
        val state = hubState(Connection.Refusing("192.0.2.10", moving = true), null, paired)
        assertEquals(HubState.Moving, state)
        assertEquals("Waiting", context.getString(state.word))
        assertEquals(WAIT, context.getString(state.sentence))
        assertEquals(HubState.Refusing, hubState(Connection.Refusing("192.0.2.10"), null, paired))
    }

    @Test fun theHubsOwnReasonForAMissingPresetIsShown() {
        val why = "no preset of yours for Spoolman filament 3; slot left unchanged"
        assertEquals(why, PrinterHelp.message(ApiError(409, "no_preset", why)))
    }
}
