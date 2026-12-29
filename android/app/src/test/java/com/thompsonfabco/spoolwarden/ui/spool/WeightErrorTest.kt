package com.thompsonfabco.spoolwarden.ui.spool

import android.os.Build
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextReplacement
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.alerts.FakeHub
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.Dispatchers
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

/** Exercise the weight sheet against the Hub response for a weight below the empty spool. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w800dp-h1500dp")
class WeightErrorTest {
    @get:Rule val rule = createComposeRule() // Synchronizes weight-sheet assertions with preview updates.

    @Before fun prepare() {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        SpoolCache.clear()
    }

    @After fun finish() {
        SpoolCache.clear()
        Dispatchers.resetMain()
    }

    @Test fun belowEmptySpoolWeightExplainsHowToCorrectTheEntry() = checkPreview(
        "gross 150 g is below the spool tare 200 g - check the weight",
        "The weight you entered (150 g) is less than the empty spool (200 g). Weigh the spool with the filament and enter the total.",
    )

    @Test fun unrelatedWeightErrorKeepsTheHubMessage() = checkPreview(
        "Check the selected spool.", "Check the selected spool.",
    )

    private fun checkPreview(raw: String, message: String) {
        val refusal = """{"error":"bad_request","message":"$raw","field":"gross"}"""
        val base = spoolJson(1, remaining = 620.0)
        val filament = JsonObject(base.getValue("filament").jsonObject + ("spool_weight" to JsonPrimitive(200)))
        val spool = JsonObject(base + ("filament" to filament))
        // The capture retains only remaining_weight for successes. Supply the decoder's spool envelope.
        fun preview(remaining: Int) = JsonObject(mapOf(
            "spool" to JsonObject(spool + ("remaining_weight" to JsonPrimitive(remaining)))
        )).toString()
        val hub = FakeHub { request ->
            if (request.method == "GET" && request.url.encodedPath == "/api/events") {
                return@FakeHub 200 to """{"events":[]}"""
            }
            val buffer = Buffer()
            requireNotNull(request.body).writeTo(buffer)
            val body = Json.parseToJsonElement(buffer.readUtf8()).jsonObject
            when (body.getValue("gross").jsonPrimitive.content.toDouble()) {
                150.0 -> 400 to refusal
                200.0 -> 200 to preview(0)
                650.0 -> 200 to preview(450)
                else -> error("Unexpected gross")
            }
        }
        val api = hub.api()
        val vm = SpoolViewModel(1, SpoolBackend.of { api }, spool.toSpoolSummary(), previewPauseMs = 0L)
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
        field.performTextReplacement("150")
        settled(1)
        rule.onNodeWithText(message).assertIsDisplayed()
        if (raw != message) rule.onNodeWithText(raw).assertDoesNotExist()
        save.assertIsNotEnabled()
        rule.onNodeWithText("Try again").assertIsDisplayed().performClick()
        settled(2)
        rule.onNodeWithText(message).assertIsDisplayed()
        rule.onNode(hasSetTextAction() and hasText("150")).assertIsDisplayed()
        if (raw != message) rule.onNodeWithText(raw).assertDoesNotExist()
        save.assertIsNotEnabled()
        for ((index, values) in listOf(200 to 0, 650 to 450).withIndex()) {
            val (gross, remaining) = values
            field.performTextReplacement(gross.toString())
            settled(index + 3)
            rule.onNodeWithText(message).assertDoesNotExist()
            rule.onNodeWithText("Try again").assertDoesNotExist()
            rule.onNodeWithText("Remaining becomes $remaining g (now 620 g).").assertIsDisplayed()
            save.assertIsEnabled()
            assertEquals(620.0, vm.state.value.spool!!.remaining!!, 0.0)
        }
        assertEquals(listOf("/api/events"), hub.requests.filter { it.method == "GET" }.map { it.url.encodedPath })
        val grossValues = hub.requests.filter { it.method != "GET" }.map { request ->
            assertEquals("PATCH", request.method)
            assertEquals("/api/spools/1", request.url.encodedPath)
            val buffer = Buffer()
            requireNotNull(request.body).writeTo(buffer)
            val body = Json.parseToJsonElement(buffer.readUtf8()).jsonObject
            assertEquals(setOf("gross", "dry_run"), body.keys)
            assertEquals(JsonPrimitive(true), body["dry_run"])
            body.getValue("gross").jsonPrimitive.content.toDouble()
        }
        assertEquals(listOf(150.0, 150.0, 200.0, 650.0), grossValues)
    }
}
