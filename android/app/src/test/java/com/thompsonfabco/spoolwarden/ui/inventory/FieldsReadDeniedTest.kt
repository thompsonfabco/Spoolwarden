package com.thompsonfabco.spoolwarden.ui.inventory

import android.os.Build
import com.thompsonfabco.spoolwarden.WAIT_MS
import java.util.concurrent.atomic.AtomicInteger
import androidx.compose.runtime.collectAsState
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isEnabled
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextReplacement
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.alerts.FakeHub
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w800dp-h900dp")
class FieldsReadDeniedTest {
    @get:Rule val rule = createComposeRule() // Synchronize the screen clock and semantics with each Hub response.

    @Before fun setUp() {
        // Resume the ViewModel after each real IO dispatch while Robolectric pauses the main looper.
        Dispatchers.setMain(UnconfinedTestDispatcher())
    }

    @After fun tearDown() {
        Dispatchers.resetMain()
    }

    @Test fun pairedRoleDenied() = deniedRead("""{"error":"forbidden","message":"permission denied: spools.inventory required"}""")

    @Test fun roleDeniedWithoutMessage() = deniedRead("""{"error":"forbidden","code":"insufficient_role"}""")

    // The parser supplies forbidden for a message-only 403, so the same guidance applies.
    @Test fun messageOnly() = deniedRead("""{"message":"Access refused"}""")

    @Test fun bareForbidden() = deniedRead("{}", expectRole = false)

    @Test fun forbiddenWithoutMessage() = deniedRead("""{"error":"forbidden"}""", expectRole = false)

    @Test fun malformedRetryKeepsBothDraftsLockedUntilACompleteRead() {
        val app = RuntimeEnvironment.getApplication()
        val paths = listOf("spool", "filament", "vendor").map { "/api/inventory/fields/$it" }
        val phase = AtomicInteger()
        val hub = FakeHub { req ->
            val index = paths.indexOf(req.url.encodedPath)
            val row = """[{"key":"key$index","name":"Name $index","order":1,"field_type":"text"}]"""
            when {
                req.method != "GET" || index < 0 -> 404 to "{}"
                index != 2 -> 200 to row
                phase.get() == 1 -> 403 to """{"error":"forbidden","message":"permission denied: spools.inventory required"}"""
                phase.get() == 2 -> 200 to """{"unexpected":true}"""
                else -> 200 to """{"fields":$row}"""
            }
        }
        val api = hub.api(token = "tok-paired-test")
        val model = FieldsViewModel(InventoryBackend.of { api })
        rule.setContent {
            SpoolwardenTheme(Look.Workbench, Appearance.Light) {
                FieldsScreen(model.state.collectAsState().value, model::refresh, model::save, model::move, {}) {
                    error("Unexpected Setup handoff")
                }
            }
        }
        // The model changes before the screen does, so each wait below is for the screen.
        fun shown(id: Int) = rule.onAllNodesWithText(app.getString(id), ignoreCase = true).fetchSemanticsNodes().isNotEmpty()
        fun editableShows(text: String) =
            rule.onAllNodes(hasSetTextAction() and hasText(text) and isEnabled()).fetchSemanticsNodes().isNotEmpty()
        rule.runOnIdle { model.refresh() }
        rule.waitUntil(WAIT_MS) { editableShows("Name 0") && editableShows("Name 1") }
        for (index in 0..1) {
            rule.onNode(hasSetTextAction() and hasText("Name $index")).performScrollTo().performTextReplacement("Draft $index")
        }
        fun checkDrafts(locked: Boolean) {
            assertEquals(locked, model.state.value.readOnly)
            for (index in 0..1) {
                rule.onNodeWithText("Draft $index").assertExists()
                assertEquals(if (locked) 0 else 1, rule.onAllNodes(hasText("Draft $index") and isEnabled()).fetchSemanticsNodes().size)
            }
            rule.onNodeWithText("Name 2").assertExists()
            if (locked) assertEquals(0, rule.onAllNodes(hasSetTextAction() and isEnabled()).fetchSemanticsNodes().size)
        }
        fun retry(p: Int) {
            phase.set(p)
            rule.onNodeWithText(app.getString(R.string.common_try_again), ignoreCase = true).performScrollTo().performClick()
        }
        phase.set(1)
        rule.runOnIdle { model.refresh() }
        rule.waitUntil(WAIT_MS) { shown(R.string.common_try_again) }
        checkDrafts(true)
        val denied = model.state.value
        retry(2)
        rule.waitUntil(WAIT_MS) { model.state.value != denied && shown(R.string.common_list_load_failed) }
        checkDrafts(true)
        rule.onNodeWithText(app.getString(R.string.common_list_load_failed), ignoreCase = true).assertExists()
        retry(3)
        rule.waitUntil(WAIT_MS) { !model.state.value.failed && editableShows("Draft 0") && editableShows("Draft 1") }
        checkDrafts(false)
        assertEquals(List(4) { paths }.flatten(), hub.requests.map { it.url.encodedPath })
        check(hub.requests.all { it.method == "GET" })
    }

    private fun deniedRead(body: String, expectRole: Boolean = true) {
        val app = RuntimeEnvironment.getApplication()
        val reads = listOf("spool", "filament", "vendor").map { "GET /api/inventory/fields/$it" }
        val phase = AtomicInteger()
        val hub = FakeHub { req ->
            val op = "${req.method} ${req.url.encodedPath}"
            when {
                op !in reads -> 404 to "{}"
                phase.get() == 1 && op == reads[1] -> 403 to body
                op == reads.first() -> 200 to """[{"key":"dryer","name":"Dryer","order":1,"field_type":"text"}]"""
                else -> 200 to "[]"
            }
        }
        val api = hub.api(token = "tok-paired-test")
        val model = FieldsViewModel(InventoryBackend.of { api })
        rule.setContent {
            SpoolwardenTheme(Look.Workbench, Appearance.Light) {
                FieldsScreen(model.state.collectAsState().value, model::refresh, model::save, model::move, {}) {
                    error("Unexpected Setup handoff")
                }
            }
        }
        // The model changes before the screen does, so each wait below is for the screen.
        fun shown(id: Int) = rule.onAllNodesWithText(app.getString(id), ignoreCase = true).fetchSemanticsNodes().isNotEmpty()
        fun editableShows(text: String) =
            rule.onAllNodes(hasSetTextAction() and hasText(text) and isEnabled()).fetchSemanticsNodes().isNotEmpty()
        rule.runOnIdle { model.refresh() }
        rule.waitUntil(WAIT_MS) { editableShows("Dryer") }
        rule.onNode(hasSetTextAction() and hasText("Dryer")).performScrollTo().performTextReplacement("Draft")
        phase.set(1)
        rule.runOnIdle { model.refresh() }
        rule.waitUntil(WAIT_MS) { shown(R.string.common_try_again) }
        val role = shown(R.string.inventory_role_denied)
        assertEquals(!expectRole, shown(R.string.common_list_load_failed))
        check(!shown(R.string.inventory_admin_only) && !shown(R.string.inventory_console_open))
        val offline = shown(R.string.common_offline_text)
        val editable = rule.onAllNodes(hasSetTextAction() and isEnabled()).fetchSemanticsNodes().size
        val message = model.state.value.message
        rule.onNodeWithText("Draft").assertExists()
        phase.set(2)
        rule.onNodeWithText(app.getString(R.string.common_try_again), ignoreCase = true).performScrollTo().performClick()
        rule.waitUntil(WAIT_MS) { !model.state.value.failed && editableShows("Draft") }
        rule.onNode(hasSetTextAction() and hasText("Draft") and isEnabled()).assertExists()
        assertEquals(reads + reads.take(2) + reads, hub.requests.map { "${it.method} ${it.url.encodedPath}" })
        check(!shown(R.string.inventory_role_denied) && !shown(R.string.common_try_again))
        check(role == expectRole && !offline && editable == 0 && message == null) {
            "role=$role offline=$offline editable=$editable message=$message"
        }
    }
}
