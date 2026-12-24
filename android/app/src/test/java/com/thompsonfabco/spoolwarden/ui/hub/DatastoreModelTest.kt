package com.thompsonfabco.spoolwarden.ui.hub

import android.content.Context
import android.os.Build
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.unit.Density
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.DatastoreStatus
import com.thompsonfabco.spoolwarden.net.DatastoreWire
import com.thompsonfabco.spoolwarden.net.fingerprint
import com.thompsonfabco.spoolwarden.net.ipUrl
import com.thompsonfabco.spoolwarden.net.pinnedClient
import com.thompsonfabco.spoolwarden.net.serverCert
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import com.thompsonfabco.spoolwarden.ui.printers.PrinterHelp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import kotlinx.serialization.json.Json
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.tls.HandshakeCertificates
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.net.InetAddress

private const val NOW = 10_000_000L // the clock of the panel tests, epoch millis

/** An answer as the Hub's `view` builds it, with the given members over a healthy one. */
private fun answer(mode: String, members: String = ""): DatastoreStatus {
    val base = """"format":1,"available":true,"mode":"$mode","generation":3,"reason":"","message":"","action":"",""" +
        """"action_id":"","progress":"none","backup_age_s":null,"components":""" +
        """{"inventory":"unchecked","listener":"unchecked","schema":"unchecked","privileges":"unchecked"}"""
    val over = Json.parseToJsonElement("{$members}") as kotlinx.serialization.json.JsonObject
    val whole = Json.parseToJsonElement("{$base}") as kotlinx.serialization.json.JsonObject
    return DatastoreWire.status(kotlinx.serialization.json.JsonObject(whole + over))!!
}

private fun moving(phase: String, count: String = "\"done\":null,\"total\":null", mode: String = "MIGRATING") = answer(
    mode,
    """"reason":"migrating","action_id":"migrating","progress":"available","run":"r","phase":"$phase",$count,""" +
        """"observed":"2026-12-23T10:00:00Z","observed_age_s":5""",
)

private fun ready(members: String) = answer("ENTERPRISE_PG", members)

private val ALL_OK = """"components":{"inventory":"ok","listener":"ok","schema":"ok","privileges":"ok"}""" // every component well

/** The panel's words in one string per line, as a phone in English shows them. */
private fun DatastorePanel.words(context: Context): List<String> = quiet?.let { listOf(it.resolve(context)) } ?: lines.map {
    when (it) {
        is HubLine.Note -> it.text.resolve(context)
        is HubLine.Field -> "${it.label.resolve(context)}: ${it.value.resolve(context)}"
        is HubLine.Check -> it.text
    }
}

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S])
class DatastorePanelTest {
    private val context: Context = RuntimeEnvironment.getApplication() // resolves the catalogue's words

    private fun shown(a: DatastoreStatus, failure: DatastoreFailure? = null, online: Boolean = true, loadedAt: Long = NOW) =
        datastorePanel(DatastoreUi(a, loadedAt, failure = failure), online, NOW)!!.words(context)

    @Test fun aHubWithNothingToDoGetsOneLine() {
        for ((mode, words) in listOf("HOME" to "Files on this Hub", "LEGACY_SPLIT" to "Enterprise: part in PostgreSQL, part in files")) {
            assertEquals(listOf("Database: all well ($words)"), shown(answer(mode)))
        }
        val finished = ready(""""progress":"available","phase":"finished","done":null,"total":null,"observed_age_s":1,$ALL_OK,"backup_age_s":100""")
        assertEquals(listOf("Database: all well (PostgreSQL)"), shown(finished))
        val abandoned = answer("LEGACY_SPLIT", """"progress":"available","phase":"abandoned","done":null,"total":null,"observed_age_s":1""")
        assertEquals(listOf("Database: all well (Enterprise: part in PostgreSQL, part in files) · The move was abandoned"), shown(abandoned))
    }

    @Test fun aMoveShowsItsStepItsCountAndWhatToDo() {
        assertEquals(
            listOf(
                "Mode: Moving to PostgreSQL",
                "The database is being moved (maintenance window).",
                "What to do: " + context.getString(R.string.datastore_status_action_migrating).replace("`", ""),
                "Step: Importing into PostgreSQL",
                "Imported: 4 of 11",
                "Reported: 5 s ago",
            ),
            shown(moving("import", "\"done\":4,\"total\":11")),
        )
        for ((phase, words) in listOf(
            "freeze" to "Stopping writes", "snapshot" to "Copying the old data", "check" to "Checking the import",
            "seal" to "Sealing the old stores", "activate" to "Switching to PostgreSQL", "abandoning" to "Abandoning the move",
        )) {
            val lines = shown(moving(phase))
            assertTrue(phase, "Step: $words" in lines)
            assertFalse("no count without both numbers", lines.any { it.startsWith("Imported") })
        }
        assertFalse(shown(moving("import", "\"done\":4,\"total\":null")).any { it.startsWith("Imported") })
    }

    @Test fun anActivatedHubStillPuttingFilesAwayIsNotCalledDone() {
        val lines = shown(ready(""""progress":"available","phase":"archive","observed_age_s":61,$ALL_OK"""))
        assertTrue("Step: Putting the old files away" in lines)
        assertTrue("Reported: 1 min ago" in lines)
        assertFalse(lines.any { "all well" in it || "finished" in it })
    }

    /** Every reason and action id of docs/architecture/datastore-mode.md has the app's own words. */
    @Test fun everyReasonAndActionHasItsWords() {
        for (action in DATASTORE_ACTIONS.keys) {
            val reason = action.substringBefore('.').let { if (it == "record") action.substringAfter('.') else it }
            val unit = if (reason == "inventory_unavailable") ""","unit":"example-inventory.service"""" else ""
            val lines = shown(
                answer(
                    "RECOVERY_REQUIRED",
                    """"reason":"$reason","message":"HUB-MESSAGE","action":"HUB-ACTION","action_id":"$action"$unit""",
                ),
            )
            assertTrue(action, reason in DATASTORE_REASONS)
            assertEquals(action, context.getString(DATASTORE_REASONS.getValue(reason)), lines[1])
            assertFalse(action, lines.any { "HUB-" in it || "%" in it || "{" in it })
            assertTrue(action, lines[2].startsWith("What to do: "))
        }
        assertEquals(20, DATASTORE_REASONS.size)
        assertEquals(27, DATASTORE_ACTIONS.size)
    }

    @Test fun theInventoryServiceIsNamed() {
        val lines = shown(
            ready(
                """"reason":"inventory_unavailable","action_id":"inventory_unavailable","unit":"example-inventory.service",""" +
                    """"components":{"inventory":"failed","listener":"ok","schema":"ok","privileges":"ok"}""",
            ),
        )
        assertTrue(lines.any { "systemctl status example-inventory.service" in it })
        assertTrue("Inventory: Failed" in lines)
        assertTrue("Database schema: OK" in lines)
    }

    @Test fun aHubThatIsNotReadyShowsItsParts() {
        val lines = shown(
            ready(
                """"reason":"schema_mismatch","action_id":"schema_mismatch",""" +
                    """"components":{"inventory":"unchecked","listener":"unchecked","schema":"failed","privileges":"unchecked"},""" +
                    """"backup_age_s":7200""",
            ),
        )
        assertEquals("The database schema does not fit this release.", lines[1])
        assertEquals(
            listOf("Last backup: 2 h ago", "Inventory: Not checked", "Printer listener: Not checked", "Database schema: Failed", "Database rights: Not checked"),
            lines.drop(3),
        )
    }

    @Test fun aStatusFileThatCannotBeTrustedSaysSoBesideTheLiveReason() {
        val lines = shown(answer("MIGRATING", """"reason":"migrating","action_id":"migrating","progress":"unavailable""""))
        assertEquals("The database is being moved (maintenance window).", lines[1])
        assertEquals("Move to PostgreSQL: Status unavailable", lines[3])
        assertEquals(
            listOf("Mode: Files on this Hub", "Move to PostgreSQL: Status unavailable"),
            shown(answer("HOME", """"progress":"unavailable"""")),
        )
    }

    @Test fun theShortPublicAnswerSaysThatItIsShort() {
        fun public(members: String) = DatastoreWire.status(Json.parseToJsonElement("""{"format":1,"available":false,$members}"""))!!
        assertEquals(
            listOf("Database mode: PostgreSQL. The Hub shows this phone no more than that."),
            shown(public(""""mode":"ENTERPRISE_PG","reason":"","action":"","action_id":""""")),
        )
        val down = shown(
            public(""""mode":"ENTERPRISE_PG","reason":"database_unreachable","action":"x","action_id":"database_unreachable""""),
        )
        assertEquals("The database does not answer.", down[1])
        assertEquals("The Hub shows this phone only what it tells anyone.", down.last())
    }

    @Test fun whatTheAppDoesNotKnowIsShownAndNothingCrashes() {
        val lines = shown(
            answer(
                "NEW_MODE",
                """"reason":"new_reason","message":"The Hub's own sentence.","action":"do this","action_id":"new_reason",""" +
                    """"progress":"available","phase":"new_phase","components":{"cache":"slow"},"brand_new":{"a":1}""",
            ),
        )
        assertEquals(
            listOf("The Hub did not say how its database is doing.", "Mode: NEW_MODE", "The Hub's own sentence.", "What to do: do this", "Step: A step this app does not know (new_phase)", "cache: slow"),
            lines,
        )
        val bare = shown(answer("HOME", """"reason":"new_reason","action_id":"new_reason""""))
        assertEquals("The Hub gave a reason this app does not know (new_reason).", bare[1])
        assertEquals("What to do: Update this app, or look on the Hub page.", bare[2])
    }

    @Test fun anotherFormatIsNotBelieved() {
        assertNull(DatastoreWire.status(Json.parseToJsonElement("""{"format":2,"mode":"HOME","available":true}""")))
        assertNull(DatastoreWire.status(Json.parseToJsonElement("""{"format":1,"available":true}""")))
        assertNull(DatastoreWire.status(Json.parseToJsonElement("[]")))
        assertEquals(
            listOf("Status unavailable", "The Hub answered in a form this app does not read. Update the app."),
            datastorePanel(DatastoreUi(failure = DatastoreFailure.NotRead), true, NOW)!!.words(context),
        )
    }

    @Test fun aHubThatIsNotReachedIsNeverCalledADatabaseThatIsDown() {
        val never = listOf("The Hub could not be reached, so how its database is doing is not known.")
        assertEquals(never, datastorePanel(DatastoreUi(failure = DatastoreFailure.Unreached), true, NOW)!!.words(context))
        assertEquals(never, datastorePanel(DatastoreUi(), false, NOW)!!.words(context))
        assertNull("nothing to say while the first read runs", datastorePanel(DatastoreUi(loading = true), true, NOW))
        val kept = shown(answer("HOME"), DatastoreFailure.Unreached, loadedAt = NOW - 120_000)
        assertEquals(listOf("The Hub cannot be reached now.", "This is what it said 2 min ago.", "Mode: Files on this Hub"), kept)
        assertFalse(kept.any { "database does not answer" in it })
        assertEquals("an app that is offline shows the answer as old", kept, shown(answer("HOME"), online = false, loadedAt = NOW - 120_000))
    }

    @Test fun silenceDuringAMoveIsExpected() {
        val lines = shown(moving("import"), DatastoreFailure.Unreached)
        assertEquals("While the Hub moves its database it stops answering for a while. That is expected.", lines[1])
        assertFalse(shown(answer("HOME"), DatastoreFailure.Unreached).any { "expected" in it })
    }

    @Test fun anOldAnswerOnScreenSaysWhenItWasReadAndItsAgesGrow() {
        val a = ready(""""reason":"restore_pending","action_id":"restore_pending","backup_age_s":3600""")
        val lines = shown(a, loadedAt = NOW - 3_600_000)
        assertEquals("Read 1 h ago. Pull down to read again.", lines[0])
        assertTrue("Last backup: 2 h ago" in lines)
        assertFalse(shown(a, loadedAt = NOW - 299_000).any { it.startsWith("Read ") })
    }

    @Test fun anOlderHubARefusalAndASilentErrorEachHaveTheirLine() {
        fun of(failure: DatastoreFailure) = datastorePanel(DatastoreUi(failure = failure), true, NOW)!!.words(context)
        assertEquals(listOf("This Hub does not report how its database is. Update the Hub to see it here."), of(DatastoreFailure.OldHub))
        assertEquals(listOf("This phone may not ask how the Hub’s database is doing."), of(DatastoreFailure.Refused))
        assertEquals(listOf("The Hub did not say how its database is doing."), of(DatastoreFailure.NoWord))
    }

    @Test fun thePrinterNoLongerPromisesAPresetAtTheNextBuild() {
        val said = PrinterHelp.message(ApiError(409, "no_preset", "x"))
        assertFalse(said, "next preset build" in said)
        assertTrue(said, "nothing was changed" in said)
    }
}

@OptIn(ExperimentalCoroutinesApi::class)
class DatastoreViewModelTest {
    private val dispatcher = StandardTestDispatcher() // runs the model's reads by hand
    private val cert = serverCert() // the fake Hub's certificate
    private val server = MockWebServer().also { // the fake Hub
        it.useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
        it.start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val api = Api(pinnedClient(cert.fingerprint()), { server.ipUrl("/").toString().trimEnd('/') }, { "tok-123" }) // the app's client, pinned to it

    @Before fun setUp() = Dispatchers.setMain(dispatcher)

    @After fun tearDown() {
        server.close()
        Dispatchers.resetMain()
    }

    private fun serve(code: Int, body: String) =
        server.enqueue(MockResponse.Builder().code(code).addHeader("Content-Type", "application/json").body(body).build())

    @Test fun theStatusIsAskedOfTheHubWithTheToken() = runBlocking {
        serve(200, """{"format":1,"available":false,"mode":"HOME","reason":"","action":"","action_id":""}""")
        assertEquals("HOME", api.datastoreStatus()!!.mode)
        val asked = server.takeRequest()
        assertEquals("/api/datastore-status", asked.url.encodedPath)
        assertEquals("Bearer tok-123", asked.headers["Authorization"])
    }

    @Test fun anOlderHubGivesNoneAndAnotherFormatIsNotRead() = runBlocking {
        serve(404, """{"error":"not_found"}""")
        assertNull(api.datastoreStatus())
        serve(200, """{"format":2,"mode":"HOME"}""")
        val failed = runCatching { api.datastoreStatus() }.exceptionOrNull() as ApiError
        assertEquals(DatastoreFailure.NotRead, datastoreFailure(failed))
    }

    @Test fun eachFailureHasItsKind() {
        assertEquals(DatastoreFailure.Unreached, datastoreFailure(ApiError(0, "offline", "")))
        assertEquals(DatastoreFailure.Refused, datastoreFailure(ApiError(403, "forbidden", "")))
        assertEquals(DatastoreFailure.NoWord, datastoreFailure(ApiError(503, "ent_db_unavailable", "")))
    }

    @Test fun aLostHubKeepsTheAnswerAndARefusalDropsIt() {
        var fail: ApiError? = null
        val vm = DatastoreViewModel({ fail?.let { throw it } ?: answer("HOME") }, { NOW })
        vm.refresh()
        dispatcher.scheduler.runCurrent()
        assertEquals(NOW, vm.state.value.loadedAt)
        fail = ApiError(0, "offline", "no route")
        vm.refresh()
        dispatcher.scheduler.runCurrent()
        assertNotNull(vm.state.value.answer)
        assertEquals(DatastoreFailure.Unreached, vm.state.value.failure)
        assertFalse(vm.state.value.loading)
        fail = ApiError(403, "forbidden", "")
        vm.refresh()
        dispatcher.scheduler.runCurrent()
        assertNull(vm.state.value.answer)
    }

    @Test fun anOlderHubIsSaidToBeOlder() {
        val vm = DatastoreViewModel({ null })
        vm.refresh()
        dispatcher.scheduler.runCurrent()
        assertEquals(DatastoreFailure.OldHub, vm.state.value.failure)
    }
}

/** The panel on the Hub screen, also when `api/hub` itself gave nothing, in light and dark at font scale 1 and 2. */
@OptIn(ExperimentalMaterial3Api::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class HubScreenDatastoreTest {
    @get:Rule val rule = createComposeRule() // hosts the screen

    private var dark by mutableStateOf(false) // look under test
    private var fontScale by mutableStateOf(1f) // text size under test
    private var data by mutableStateOf(DatastoreUi(answer("RECOVERY_REQUIRED", """"reason":"record_missing","action_id":"record_missing""""))) // the panel's state

    private fun show() {
        rule.setContent {
            val base = LocalDensity.current
            CompositionLocalProvider(LocalDensity provides Density(base.density, fontScale)) {
                SpoolwardenTheme(Look.Console, if (dark) Appearance.Dark else Appearance.Light) {
                    HubScreen(HubUi(loaded = true, failed = true), online = true, onTryAgain = {}, nowMillis = 0, datastore = data)
                }
            }
        }
    }

    private fun there(text: String) = rule.onAllNodesWithText(text, substring = true).fetchSemanticsNodes().isNotEmpty()

    @Test fun theReasonAndTheActionStandWhenTheRestOfTheScreenFails() {
        show()
        for (isDark in listOf(false, true)) for (scale in listOf(1f, 2f)) {
            dark = isDark
            fontScale = scale
            rule.waitForIdle()
            assertTrue(there("The database mode record is missing."))
            assertTrue(there("What to do: restart the Hub"))
        }
        data = DatastoreUi(answer("HOME"))
        rule.waitForIdle()
        assertTrue(there("Database: all well"))
        assertFalse(there("Mode"))
    }
}
