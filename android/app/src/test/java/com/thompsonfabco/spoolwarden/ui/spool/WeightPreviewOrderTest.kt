package com.thompsonfabco.spoolwarden.ui.spool

import android.os.Build
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextReplacement
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.alerts.FakeHub
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.withContext
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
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

/** Hold decoded replies across cancellation, including a new sheet with the same gross weight. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w800dp-h1500dp")
class WeightPreviewOrderTest {
    @get:Rule val rule = createComposeRule() // Synchronizes weight-sheet assertions with preview updates.

    @Before fun prepare() {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        SpoolCache.clear()
    }

    @After fun finish() {
        SpoolCache.clear()
        Dispatchers.resetMain()
    }

    @Test fun oldSuccessAfterLatestPreview() = exercise(refused = false, reopen = false)
    @Test fun oldRefusalAfterLatestPreview() = exercise(refused = true, reopen = false)
    @Test fun oldSuccessWhileReopenedSheetLoads() = exercise(refused = false, reopen = true)
    @Test fun oldRefusalWhileReopenedSheetLoads() = exercise(refused = true, reopen = true)

    private fun exercise(refused: Boolean, reopen: Boolean) {
        val base = spoolJson(1, remaining = 620.0)
        val filament = JsonObject(base.getValue("filament").jsonObject + ("spool_weight" to JsonPrimitive(200)))
        val spool = JsonObject(base + ("filament" to filament))
        fun preview(remaining: Int) = 200 to JsonObject(mapOf(
            "spool" to JsonObject(spool + ("remaining_weight" to JsonPrimitive(remaining)))
        )).toString()
        fun refusal(message: String) = 400 to """{"error":"bad_request","message":"$message","field":"gross"}"""
        fun body(buffer: Buffer) = Json.parseToJsonElement(buffer.readUtf8()).jsonObject
        val oldReady = CompletableDeferred<Unit>()
        val latestReady = CompletableDeferred<Unit>()
        val releaseOld = CompletableDeferred<Unit>()
        val releaseLatest = CompletableDeferred<Unit>()
        val oldDone = CompletableDeferred<Unit>()
        val hub = FakeHub { request ->
            if (request.method == "GET") return@FakeHub 200 to """{"events":[]}"""
            val buffer = Buffer()
            requireNotNull(request.body).writeTo(buffer)
            when {
                !oldReady.isCompleted -> if (refused) refusal("Earlier reading refused.") else preview(125)
                body(buffer).getValue("gross").jsonPrimitive.content.toDouble() == 500.0 -> preview(300)
                reopen && !latestReady.isCompleted -> refusal("Current reading refused.")
                else -> preview(450)
            }
        }
        val api = hub.api()
        val delegate = SpoolBackend.of { api }
        val backend = object : SpoolBackend by delegate {
            override suspend fun update(spoolId: Int, gross: Double?, location: String?, empty: Boolean, dryRun: Boolean): JsonObject {
                val reply = runCatching { delegate.update(spoolId, gross, location, empty, dryRun) }
                if (dryRun && gross == 650.0 && !oldReady.isCompleted) {
                    check(reply.isFailure == refused)
                    currentCoroutineContext()[Job]!!.invokeOnCompletion { oldDone.complete(Unit) }
                    oldReady.complete(Unit)
                    withContext(NonCancellable) { releaseOld.await() }
                } else if (dryRun && gross == 650.0 && !latestReady.isCompleted) {
                    latestReady.complete(Unit)
                    releaseLatest.await()
                }
                return reply.getOrThrow()
            }
        }
        val vm = SpoolViewModel(1, backend, spool.toSpoolSummary(), previewPauseMs = 0L)
        vm.openWeight()
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                SpoolScreen(vm, onLoad = {}, onPairAgain = {})
            }
        }
        fun settled(count: Int) {
            rule.waitUntil(timeoutMillis = WAIT_MS) {
                vm.state.value.weight?.previewing == false && hub.requests.count { it.method != "GET" } >= count
            }
            rule.waitForIdle()
            assertEquals(count, hub.requests.count { it.method != "GET" })
        }
        val field = rule.onNode(hasSetTextAction())
        val save = rule.onNodeWithText("Save weight")
        fun awaitSignal(signal: CompletableDeferred<Unit>) {
            rule.waitUntil(timeoutMillis = WAIT_MS) { signal.isCompleted }
            rule.waitForIdle()
        }
        val fresh = rule.onNodeWithText("Remaining becomes 450 g (now 620 g).")
        try {
            field.performTextReplacement("650")
            awaitSignal(oldReady)
            save.assertIsNotEnabled()
            if (reopen) {
                rule.runOnIdle { vm.askLeaveWeight() }
                rule.runOnIdle { check(vm.state.value.weight!!.leaving); vm.closeWeight() }
                rule.waitForIdle()
                save.assertDoesNotExist()
                rule.runOnIdle { vm.openWeight() }
            } else {
                field.performTextReplacement("500")
                settled(2)
                rule.onNodeWithText("Remaining becomes 300 g (now 620 g).").assertIsDisplayed()
            }
            field.performTextReplacement("650")
            awaitSignal(latestReady)
            save.assertIsNotEnabled()
            if (!reopen) {
                releaseLatest.complete(Unit)
                settled(3)
                fresh.assertIsDisplayed()
                save.assertIsEnabled()
            }
            val current = vm.state.value.weight!!
            check(!oldDone.isCompleted && current.previewing == reopen)
            releaseOld.complete(Unit)
            awaitSignal(oldDone)
            assertEquals(current, vm.state.value.weight)
            rule.onNodeWithText("Earlier reading refused.").assertDoesNotExist()
            rule.onNodeWithText("Remaining becomes 125 g (now 620 g).").assertDoesNotExist()
            rule.onNodeWithText("Try again").assertDoesNotExist()
            if (reopen) {
                save.assertIsNotEnabled()
                releaseLatest.complete(Unit)
                settled(2)
                rule.onNodeWithText("Current reading refused.").assertIsDisplayed()
                save.assertIsNotEnabled()
                rule.onNodeWithText("Try again").performClick()
                settled(3)
                rule.onNodeWithText("Current reading refused.").assertDoesNotExist()
            }
            fresh.assertIsDisplayed()
            save.assertIsEnabled()
            assertEquals(620.0, vm.state.value.spool!!.remaining!!, 0.0)
            save.performClick()
            rule.waitUntil(timeoutMillis = WAIT_MS) { vm.state.value.weight == null }
            assertEquals(450.0, vm.state.value.spool!!.remaining!!, 0.0)
            val patches = hub.requests.filter { it.method != "GET" }.map { request ->
                assertEquals("PATCH", request.method)
                assertEquals("/api/spools/1", request.url.encodedPath)
                val buffer = Buffer()
                requireNotNull(request.body).writeTo(buffer)
                body(buffer).also { assertEquals(setOf("gross", "dry_run"), it.keys) }
            }
            assertEquals(listOf(650.0, if (reopen) 650.0 else 500.0, 650.0, 650.0),
                patches.map { it.getValue("gross").jsonPrimitive.content.toDouble() })
            assertEquals(listOf(true, true, true, false), patches.map { it.getValue("dry_run").jsonPrimitive.content.toBooleanStrict() })
        } finally {
            releaseOld.complete(Unit)
            releaseLatest.complete(Unit)
        }
    }
}
