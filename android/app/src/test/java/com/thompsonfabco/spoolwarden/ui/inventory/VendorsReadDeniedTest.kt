package com.thompsonfabco.spoolwarden.ui.inventory

import android.os.Build
import com.thompsonfabco.spoolwarden.WAIT_MS
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import androidx.compose.runtime.SideEffect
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
import kotlinx.coroutines.flow.onEach
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import kotlinx.coroutines.withContext
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

private const val SCREEN_LAG_MS = 100L // how late the screen hears of each state, as on a loaded machine

@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w800dp-h900dp")
class VendorsReadDeniedTest {
    @get:Rule val rule = createComposeRule() // Synchronize the screen clock and semantics with each Hub response.

    @Before fun setUp() {
        // Resume the ViewModel after each real IO dispatch while Robolectric pauses the main looper.
        Dispatchers.setMain(UnconfinedTestDispatcher())
    }

    @After fun tearDown() {
        Dispatchers.resetMain()
    }

    @Test fun vendorDenied() = deniedRead("vendors", """{"error":"forbidden","message":"permission denied: spools.inventory required"}""")

    @Test fun filamentDenied() = deniedRead("filaments", """{"error":"forbidden","code":"insufficient_role"}""")

    @Test fun forbiddenWithoutMessage() = deniedRead("vendors", """{"error":"forbidden"}""", expectRole = false)

    @Test fun messageOnly() = deniedRead("filaments", """{"message":"Access refused"}""")

    @Test fun bareForbidden() = deniedRead("filaments", "{}", expectRole = false)

    @Test fun pendingVendorDelete() = deniedRead("vendors", """{"code":"insufficient_role"}""", pending = 0)

    @Test fun pendingFilamentDelete() = deniedRead("filaments", """{"code":"insufficient_role"}""", pending = 1)

    @Test fun missingVendorsKeepsDraftLocked() = deniedRead("vendors", """{"code":"insufficient_role"}""", badList = "vendors")

    @Test fun missingFilamentsKeepsDraftLocked() = deniedRead("filaments", """{"code":"insufficient_role"}""", badList = "filaments")

    @Test fun missingVendorsCannotBeMaskedByValidFilaments() =
        deniedRead("filaments", """{"code":"insufficient_role"}""", badList = "vendors", filamentOutage = false)

    @Test fun explicitEmptyListsCompleteTheRetry() {
        val phase = AtomicInteger()
        val hub = FakeHub { req ->
            if (phase.get() == 0) 403 to """{"code":"insufficient_role"}"""
            else if (req.url.encodedPath == "/api/vendors") 200 to """{"vendors":[]}"""
            else 200 to """{"filaments":[],"total":0,"offset":0,"has_more":false}"""
        }
        val api = hub.api()
        val model = VendorsViewModel(InventoryBackend.of { api })
        rule.runOnIdle { model.refresh() }
        rule.waitUntil(WAIT_MS) { model.state.value.loaded }
        check(model.state.value.readOnly)
        phase.set(1)
        rule.runOnIdle { model.refresh() }
        rule.waitUntil(WAIT_MS) { !model.state.value.failed }
        val state = model.state.value
        check(!state.readOnly && state.vendors.isEmpty() && state.filaments.isEmpty())
        assertEquals(listOf("/api/vendors", "/api/vendors", "/api/filaments"), hub.requests.map { it.url.encodedPath })
    }

    private fun deniedRead(
        target: String,
        body: String,
        expectRole: Boolean = true,
        pending: Int? = null,
        badList: String? = null,
        filamentOutage: Boolean = true,
    ) {
        val app = RuntimeEnvironment.getApplication()
        val phase = AtomicInteger()
        val hub = FakeHub { req ->
            val path = req.url.encodedPath.removePrefix("/api/")
            when {
                req.method != "GET" -> 400 to "{}"
                path == target && phase.get() == 1 -> 403 to body
                path == badList && phase.get() == 2 -> 200 to "{}"
                path == "filaments" && phase.get() == 2 && filamentOutage -> 503 to """{"error":"unavailable","message":"Temporary outage"}"""
                path == "vendors" -> {
                    val name = if (phase.get() in 1..2) "Partial" else "Supplier"
                    200 to """{"vendors":[{"id":7,"name":"$name"}]}"""
                }
                path == "filaments" -> 200 to """{"filaments":[{"id":8,"name":"Resin"}]}"""
                else -> 404 to "{}"
            }
        }
        val api = hub.api(token = "tok-paired-test")
        val model = VendorsViewModel(InventoryBackend.of { api })
        // Compose's idle check does not see this wait, so the model is ahead of the screen for that long.
        val late = model.state.onEach { withContext(Dispatchers.IO) { Thread.sleep(SCREEN_LAG_MS) } }
        val drawn = AtomicReference(VendorsUi()) // the state the screen last drew
        // Every check of the screen waits for this, never for the model alone.
        fun awaitDrawn(wanted: (VendorsUi) -> Boolean) = rule.waitUntil(WAIT_MS) { wanted(drawn.get()) }
        rule.setContent {
            SpoolwardenTheme(Look.Workbench, Appearance.Light) {
                val ui = late.collectAsState(VendorsUi()).value
                SideEffect { drawn.set(ui) }
                VendorsScreen(ui, model::refresh, model::rename, model::deleteVendor,
                    model::deleteFilament, model::noteShown) { HandOff.Hidden }
            }
        }
        fun shown(id: Int) = rule.onAllNodesWithText(app.getString(id), ignoreCase = true).fetchSemanticsNodes().isNotEmpty()
        fun enabled(id: Int) = rule.onAllNodes(hasText(app.getString(id), ignoreCase = true) and isEnabled()).fetchSemanticsNodes().size
        fun checkControls(locked: Boolean) {
            rule.waitForIdle()
            rule.onNodeWithText("Draft").assertExists()
            rule.onNodeWithText("Resin").assertExists()
            assertEquals("Supplier", model.state.value.vendors.single().name)
            assertEquals(if (locked) 0 else 1, rule.onAllNodes(hasSetTextAction() and isEnabled()).fetchSemanticsNodes().size)
            assertEquals(if (locked) 0 else 1, enabled(R.string.inventory_vendor_save))
            assertEquals(if (locked) 0 else 2, enabled(R.string.inventory_delete))
            assertEquals(locked, shown(R.string.common_try_again))
            check(!shown(R.string.inventory_delete_body))
        }
        fun retry(next: Int) {
            phase.set(next)
            rule.onNodeWithText(app.getString(R.string.common_try_again), ignoreCase = true).performScrollTo().performClick()
        }
        rule.runOnIdle { model.refresh() }
        awaitDrawn { it.loaded }
        rule.onNode(hasSetTextAction() and hasText("Supplier")).performScrollTo().performTextReplacement("Draft")
        checkControls(false)
        if (pending != null) {
            rule.onAllNodesWithText(app.getString(R.string.inventory_delete), ignoreCase = true)[pending].performScrollTo().performClick()
            check(shown(R.string.inventory_delete_body))
        }
        phase.set(1)
        rule.runOnIdle { model.refresh() }
        awaitDrawn { it.failed }
        check(!shown(R.string.inventory_delete_body)) { "Pending deletion survived a denied read" }
        checkControls(true)
        assertEquals(expectRole, shown(R.string.inventory_role_denied))
        assertEquals(!expectRole, shown(R.string.common_list_load_failed))
        check(!shown(R.string.inventory_admin_only) && !shown(R.string.common_offline_text))
        assertEquals(null, model.state.value.message)
        val denial = model.state.value
        retry(2)
        awaitDrawn { it.loaded && it != denial }
        assertEquals(true, model.state.value.readOnly)
        if (badList == null) assertEquals("Temporary outage", model.state.value.message)
        else check(shown(R.string.common_list_load_failed))
        checkControls(true)
        retry(3)
        awaitDrawn { it.loaded && !it.failed }
        checkControls(false)
        val pair = listOf("/api/vendors", "/api/filaments")
        val refused = pair.take(if (target == "vendors") 1 else 2)
        val failedRetry = pair.take(if (badList == "vendors") 1 else 2)
        assertEquals(pair + refused + failedRetry + pair, hub.requests.map { it.url.encodedPath })
        check(hub.requests.all { it.method == "GET" })
    }
}
