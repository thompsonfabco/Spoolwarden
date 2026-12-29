package com.thompsonfabco.spoolwarden.ui.spool

import android.os.Build
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isDisplayed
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

/** A changed tare can invalidate the preview between typing the weight and saving it. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w800dp-h1500dp")
class WeightTarePreviewTest {
    @get:Rule val rule = createComposeRule() // Synchronizes weight-sheet assertions with preview updates.

    @Before fun prepare() {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        SpoolCache.clear()
    }

    @After fun finish() {
        SpoolCache.clear()
        Dispatchers.resetMain()
    }

    @Test fun refusalClearsPreviewAndDisablesSave() = exercise("refusal")
    @Test fun lowerTareRequiresPreviewBeforeExplicitSave() = exercise("lower")
    @Test fun equalTarePreviewsZero() = exercise("equal")
    @Test fun continuedRefusalDoesNotSave() = exercise("continued")
    @Test fun correctedGrossGetsFreshPreview() = exercise("correct")
    @Test fun discardDropsRefusedDraft() = exercise("discard")
    @Test fun lateRetryCannotReplaceCorrectedPreview() = exercise("late")
    @Test fun similarSentenceKeepsSaveRetry() = exercise("similar")
    @Test fun unrelatedRefusalKeepsSaveRetry() = exercise("unrelated")
    @Test fun differentFieldKeepsSaveRetry() = exercise("field")
    @Test fun differentCodeKeepsSaveRetry() = exercise("code")
    @Test fun serviceUnavailableRequiresReadback() = exercise("503")
    @Test fun transportFailureRequiresReadback() = exercise("transport")
    @Test fun exponentRefusalRequiresFreshPreview() = exercise("exponent")

    @Test fun capturesBothWeightsWithOptionalExponents() {
        for ((gross, tare) in listOf("250.0" to "251", "1e-05" to "1", "1E+2" to "2e3", "1.5e2" to "2.5E+3",
            "1E3" to "2E4", "1e+2" to "2e+3", "1E-5" to "2e-4", "1e-5" to "2E-4")) {
            val message = "gross $gross g is below the spool tare $tare g - check the weight"
            assertEquals(listOf(message, gross, tare), belowTareMessage.matchEntire(message)?.groupValues)
        }
    }

    @Test fun rejectsIncompleteExponentsAndExtraText() {
        fun message(gross: String, tare: String) = "gross $gross g is below the spool tare $tare g - check the weight"
        for (bad in listOf("1e", "1E+", "1e-", "1e--2", "1E2.5", "e3", "1e2e3")) {
            check(!belowTareMessage.matches(message(bad, "1")))
            check(!belowTareMessage.matches(message("1", bad)))
        }
        check(!belowTareMessage.matches(message("1e-05", "1") + "."))
    }

    private fun exercise(mode: String) {
        val tiny = mode == "exponent"
        val input = if (tiny) "0.00001" else "250"
        val grams = input.toDouble()
        val initial = if (tiny) 0 else 50
        val tare = AtomicInteger(if (tiny) 0 else 200)
        val patches = CopyOnWriteArrayList<Pair<Double, Boolean>>()
        val writes = CopyOnWriteArrayList<Int>()
        val rejectedGross = if (tiny) "1e-05" else "250.0"
        val rejectedTare = if (tiny) 1 else 251
        val message = "gross $rejectedGross g is below the spool tare $rejectedTare g - check the weight"
        fun refusal(text: String = message, field: String = "gross", code: String = "bad_request", status: Int = 400) =
            status to """{"error":"$code","message":"$text","field":"$field"}"""
        fun snapshot(left: Int): JsonObject {
            val base = spoolJson(1, remaining = left.toDouble())
            val filament = JsonObject(base.getValue("filament").jsonObject + ("spool_weight" to JsonPrimitive(tare.get())))
            return JsonObject(base + ("filament" to filament))
        }
        val controls = setOf("similar", "unrelated", "field", "code", "503", "transport")
        val ambiguous = mode == "503" || mode == "transport"
        val reads = AtomicInteger()
        val hub = FakeHub { request ->
            if (request.method == "GET" && request.url.encodedPath == "/api/events") return@FakeHub 200 to """{"events":[]}"""
            if (request.method == "GET" && request.url.encodedPath == "/api/spools/1") {
                reads.incrementAndGet()
                return@FakeHub 200 to JsonObject(mapOf("spool" to snapshot(312))).toString()
            }
            check(request.method == "PATCH" && request.url.encodedPath == "/api/spools/1")
            val buffer = Buffer()
            requireNotNull(request.body).writeTo(buffer)
            val body = Json.parseToJsonElement(buffer.readUtf8()).jsonObject
            check(body.keys == setOf("gross", "dry_run"))
            val gross = body.getValue("gross").jsonPrimitive.content.toDouble()
            val dry = body.getValue("dry_run").jsonPrimitive.content.toBooleanStrict()
            patches.add(gross to dry)
            if (patches.size == 2 && mode in controls) return@FakeHub when (mode) {
                "similar" -> refusal("$message.")
                "unrelated" -> refusal("Check the selected spool.")
                "field" -> refusal(field = "location")
                "code" -> refusal(code = "invalid")
                "503" -> refusal(status = 503)
                else -> throw IOException("reply unavailable")
            }
            val left = gross.toInt() - tare.get()
            if (left < 0) return@FakeHub refusal()
            if (!dry) writes.add(left)
            200 to JsonObject(mapOf("spool" to snapshot(left))).toString()
        }
        val api = hub.api()
        val delegate = SpoolBackend.of { api }
        val held = CompletableDeferred<Unit>()
        val release = CompletableDeferred<Unit>()
        val done = CompletableDeferred<Unit>()
        val backend = object : SpoolBackend by delegate {
            override suspend fun update(spoolId: Int, gross: Double?, location: String?, empty: Boolean, dryRun: Boolean): JsonObject {
                val reply = delegate.update(spoolId, gross, location, empty, dryRun)
                if (mode == "late" && dryRun && patches.size == 3) {
                    currentCoroutineContext()[Job]!!.invokeOnCompletion { done.complete(Unit) }
                    held.complete(Unit)
                    withContext(NonCancellable) { release.await() }
                }
                return reply
            }
        }
        val vm = SpoolViewModel(1, backend, snapshot(620).toSpoolSummary(), previewPauseMs = 0L)
        vm.openWeight()
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                SpoolScreen(vm, onLoad = {}, onPairAgain = {})
            }
        }
        val field = rule.onNode(hasSetTextAction())
        val save = rule.onNodeWithText("Save weight")
        val retry = rule.onNodeWithText("Try again")
        fun preview(left: Int) = rule.onNodeWithText("Remaining becomes $left g (now 620 g).")
        fun settled(count: Int) {
            rule.waitUntil(WAIT_MS) {
                val w = vm.state.value.weight
                patches.size >= count && w?.saving != true && w?.previewing != true
            }
            rule.waitForIdle()
            val enabled = rule.onAllNodes(hasText("Save weight") and isEnabled()).fetchSemanticsNodes().isNotEmpty()
            println("WEIGHT $mode tare=${tare.get()} patches=$patches writes=$writes stale=${preview(initial).isDisplayed()} enabled=$enabled draft=${vm.state.value.weight} model=${vm.state.value.spool?.remaining}")
            assertEquals(count, patches.size)
        }
        field.performTextReplacement(input)
        settled(1)
        preview(initial).assertIsDisplayed()
        if (mode !in controls) tare.set(rejectedTare)
        save.assertIsEnabled().performClick()
        settled(2)
        val first = listOf(grams to true, grams to false)
        assertEquals(first, patches.toList())
        check(writes.isEmpty() && vm.state.value.spool!!.remaining == 620.0)
        rule.onNode(hasSetTextAction() and hasText(input)).assertIsDisplayed()
        retry.assertIsDisplayed().assertIsEnabled()
        if (ambiguous) {
            preview(50).assertDoesNotExist()
            save.assertIsNotEnabled()
            retry.performClick()
            settled(3)
            assertEquals(1, reads.get())
            assertEquals(first + (250.0 to true), patches.toList())
            rule.onNodeWithText("Remaining becomes 50 g (now 312 g).").assertIsDisplayed()
            check(writes.isEmpty())
            save.assertIsEnabled()
            return
        }
        if (mode in controls) {
            preview(50).assertIsDisplayed()
            save.assertIsEnabled()
            retry.performClick()
            settled(3)
            assertEquals(first + (250.0 to false), patches.toList())
            assertEquals(listOf(50), writes.toList())
            return
        }
        rule.onNodeWithText("The weight you entered ($rejectedGross g) is less than the empty spool ($rejectedTare g). Weigh the spool with the filament and enter the total.").assertIsDisplayed()
        if (mode == "refusal" || tiny) {
            preview(initial).assertDoesNotExist()
            save.assertIsNotEnabled()
            val w = vm.state.value.weight!!
            check(w.preview == null && w.previewOf == null && !w.canSave && !w.failedSave)
            if (!tiny) return
        }
        if (mode == "discard") {
            rule.runOnIdle { vm.askLeaveWeight() }
            rule.runOnIdle { check(vm.state.value.weight!!.leaving); vm.closeWeight() }
            rule.waitForIdle()
            save.assertDoesNotExist()
            check(vm.state.value.weight == null && writes.isEmpty() && patches == first)
            return
        }
        if (mode == "correct") {
            field.performTextReplacement("300")
            settled(3)
            assertEquals(first + (300.0 to true), patches.toList())
            preview(49).assertIsDisplayed()
            retry.assertDoesNotExist()
            save.assertIsEnabled()
            check(writes.isEmpty())
            return
        }
        tare.set(when (mode) { "continued" -> 251; "equal" -> 250; "exponent" -> 0; else -> 230 })
        try {
            retry.performClick()
            if (mode == "late") {
                rule.waitUntil(WAIT_MS) { held.isCompleted || vm.state.value.weight == null }
                check(held.isCompleted && writes.isEmpty())
                save.assertIsNotEnabled()
                field.performTextReplacement("300")
                settled(4)
                release.complete(Unit)
                rule.waitUntil(WAIT_MS) { done.isCompleted }
                preview(70).assertIsDisplayed()
                preview(20).assertDoesNotExist()
                save.assertIsEnabled()
                assertEquals(first + listOf(250.0 to true, 300.0 to true), patches.toList())
                check(writes.isEmpty())
                return
            }
            settled(3)
            assertEquals(first + (grams to true), patches.toList())
            check(writes.isEmpty() && vm.state.value.spool!!.remaining == 620.0)
            if (mode == "continued") {
                preview(50).assertDoesNotExist()
                save.assertIsNotEnabled()
                retry.assertIsDisplayed()
                return
            }
            val left = grams.toInt() - tare.get()
            preview(left).assertIsDisplayed()
            retry.assertDoesNotExist()
            save.assertIsEnabled().performClick()
            settled(4)
            assertEquals(first + first, patches.toList())
            assertEquals(listOf(left), writes.toList())
            check(vm.state.value.weight == null && vm.state.value.spool!!.remaining == left.toDouble())
        } finally {
            release.complete(Unit)
        }
    }
}
