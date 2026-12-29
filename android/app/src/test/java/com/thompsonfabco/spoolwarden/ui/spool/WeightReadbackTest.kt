package com.thompsonfabco.spoolwarden.ui.spool

import android.os.Build
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isEnabled
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextReplacement
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.alerts.FakeHub
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.io.IOException
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okio.Buffer
import org.junit.After
import org.junit.Before
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** An uncertain write needs a fresh comparison before another explicit save. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w800dp-h1500dp")
class WeightReadbackTest {
    @get:Rule val rule = createComposeRule() // Synchronizes weight-sheet assertions with preview updates.

    @Before fun prepare() {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        SpoolCache.clear()
    }

    @After fun finish() {
        SpoolCache.clear()
        Dispatchers.resetMain()
    }

    @Test fun lostReplyWithEqualGramsStillNeedsExplicitSave() = exercise(lost = true)
    @Test fun unavailableAfterPeerChangeShowsLatestWeightAndTare() = exercise(lost = false)

    private fun exercise(lost: Boolean) {
        val stored = AtomicInteger(620)
        val tare = AtomicInteger(200)
        val calls = CopyOnWriteArrayList<String>()
        fun answer(left: Int) = 200 to JsonObject(mapOf("spool" to spoolJson(1, remaining = left.toDouble()))).toString()
        val hub = FakeHub { request ->
            if (request.url.encodedPath == "/api/events") return@FakeHub 200 to """{"events":[]}"""
            check(request.url.encodedPath == "/api/spools/1")
            if (request.method == "GET") {
                calls.add("read")
                return@FakeHub answer(stored.get())
            }
            check(request.method == "PATCH")
            val buf = Buffer()
            requireNotNull(request.body).writeTo(buf)
            val body = Json.parseToJsonElement(buf.readUtf8()).jsonObject
            check(body.keys == setOf("gross", "dry_run"))
            check(body.getValue("gross").jsonPrimitive.content.toDouble() == 250.0)
            val dry = body.getValue("dry_run").jsonPrimitive.content.toBooleanStrict()
            val left = 250 - tare.get()
            calls.add(if (dry) "preview" else "save")
            if (!dry) {
                if (calls.size == 2 && !lost) {
                    return@FakeHub 503 to """{"error":"spoolman_unreachable","message":"Inventory unavailable"}"""
                }
                stored.set(left)
                if (calls.size == 2) throw IOException("reply lost")
            }
            answer(left)
        }
        val api = hub.api()
        val vm = SpoolViewModel(1, SpoolBackend.of { api }, spoolJson(1).toSpoolSummary(), previewPauseMs = 0L)
        vm.openWeight()
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                SpoolScreen(vm, onLoad = {}, onPairAgain = {})
            }
        }
        val save = rule.onNodeWithText("Save weight")
        val retry = rule.onNodeWithText("Try again")
        rule.onNode(hasSetTextAction()).performTextReplacement("250")
        rule.waitUntil(WAIT_MS) { vm.state.value.weight?.canSave == true }
        rule.onNodeWithText("Remaining becomes 50 g (now 620 g).").assertIsDisplayed()
        save.performClick()
        rule.waitUntil(WAIT_MS) { vm.state.value.weight?.failure != null }
        val enabled = rule.onAllNodes(hasText("Save weight") and isEnabled()).fetchSemanticsNodes().isNotEmpty()
        assertEquals(if (lost) 50 else 620, stored.get())
        if (!lost) {
            stored.set(375)
            tare.set(230)
        }
        val current = stored.get()
        val proposed = 250 - tare.get()
        retry.assertIsEnabled().performClick()
        rule.waitUntil(WAIT_MS) {
            val w = vm.state.value.weight
            calls.size >= 3 && w?.saving != true && w?.previewing != true
        }
        println("WEIGHT lost=$lost saveEnabledAfterFailure=$enabled calls=$calls stored=$stored draft=${vm.state.value.weight}")
        assertEquals(listOf("preview", "save", "read", "preview"), calls.toList())
        check(!enabled)
        assertEquals(current, stored.get())
        assertEquals(null, vm.state.value.result)
        assertEquals(current.toDouble(), vm.state.value.spool!!.remaining!!, 0.0)
        rule.onNode(hasSetTextAction() and hasText("250")).assertIsDisplayed()
        rule.onNodeWithText("Remaining becomes $proposed g (now $current g).").assertIsDisplayed()
        retry.assertDoesNotExist()
        save.assertIsEnabled().performClick()
        rule.waitUntil(WAIT_MS) { vm.state.value.weight == null }
        assertEquals(listOf("preview", "save", "read", "preview", "save"), calls.toList())
        assertEquals(proposed, stored.get())
        assertEquals(SpoolResult.WeightUpdated(proposed.toDouble()), vm.state.value.result)
    }
}
