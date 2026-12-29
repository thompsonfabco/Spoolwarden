package com.thompsonfabco.spoolwarden.ui.spool

import android.os.Build
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.isDisplayed
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isEnabled
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.lifecycle.SavedStateHandle
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import kotlinx.serialization.json.JsonObject
import org.junit.After
import org.junit.Before
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w800dp-h1500dp")
class WeightColdTest {
    @get:Rule val rule = createComposeRule() // draws the weight sheet
    private val dispatcher = UnconfinedTestDispatcher() // runs the model's work at once

    @Before fun prepare() {
        Dispatchers.setMain(dispatcher)
        SpoolCache.clear()
    }

    @After fun finish() {
        SpoolCache.clear()
        Dispatchers.resetMain()
    }

    @Test fun coldSuccessLast() = exercise(false, true)
    @Test fun coldFailureLast() = exercise(true, true)
    @Test fun coldSuccessFirst() = exercise(false, false)
    @Test fun coldFailureFirst() = exercise(true, false)

    private fun exercise(fail: Boolean, last: Boolean) {
        val calls = mutableListOf<String>()
        val cold = CompletableDeferred<Unit>()
        val proposal = CompletableDeferred<Unit>()
        var gets = 0
        val stale = "Earlier cold read failed."
        val backend = object : SpoolBackend by FakeSpoolBackend() {
            override suspend fun spool(id: Int): JsonObject {
                calls.add("GET-$id")
                return when (++gets) {
                    1 -> {
                        cold.await()
                        if (fail) throw ApiError(503, "unavailable", stale)
                        spoolJson(id, remaining = 620.0)
                    }
                    2 -> throw ApiError(0, "offline", "Read unavailable")
                    3 -> spoolJson(id, remaining = 375.0)
                    else -> error("extra GET")
                }
            }
            override suspend fun update(spoolId: Int, gross: Double?, location: String?, empty: Boolean, dryRun: Boolean): JsonObject {
                calls.add("PATCH-$spoolId-$gross-$dryRun")
                check(dryRun && !empty && location == null)
                proposal.await()
                return spoolJson(spoolId, remaining = 110.0)
            }
        }
        val handle = SavedStateHandle(mapOf("weight" to "250", "readWeightBeforePreview" to true))
        val vm = SpoolViewModel(1, backend, initial = null, handle = handle)
        val save = rule.onNodeWithText("Save weight")
        val line = rule.onNodeWithText("Remaining becomes 110 g (now 375 g).")
        fun inspect(stage: String) {
            rule.waitForIdle()
            val state = vm.state.value
            val enabled = rule.onAllNodes(hasText("Save weight") and isEnabled()).fetchSemanticsNodes().isNotEmpty()
            fun displayed(label: String) = rule.onNodeWithText(label, useUnmergedTree = true).isDisplayed()
            println("WEIGHT fail=$fail last=$last stage=$stage calls=$calls balance=${state.spool?.remaining} cache=${SpoolCache.get(1)?.remaining} loading=${state.loading} failure=${state.failure} retry=${state.retry} staleShown=${displayed(stale)} oldShown=${displayed("620 g left")} freshShown=${displayed("375 g left")} draft=${state.weight} proposalShown=${line.isDisplayed()} save=$enabled")
        }
        try {
            dispatcher.scheduler.advanceUntilIdle()
            assertEquals(listOf("GET-1", "GET-1"), calls)
            check(vm.state.value.loading && vm.state.value.weight?.failure == HubFailure.Unreachable)
            rule.setContent {
                SpoolwardenTheme(Look.Console, Appearance.Light) {
                    SpoolScreen(vm, onLoad = {}, onPairAgain = {})
                }
            }
            inspect("read-refused")
            save.assertIsNotEnabled()
            rule.onNodeWithText("Try again").assertIsEnabled().performClick()
            rule.runOnIdle { dispatcher.scheduler.advanceUntilIdle() }
            val expected = listOf("GET-1", "GET-1", "GET-1", "PATCH-1-250.0-true")
            assertEquals(expected, calls)
            inspect("both-held")
            save.assertIsNotEnabled()
            fun release(gate: CompletableDeferred<Unit>) {
                rule.runOnIdle {
                    gate.complete(Unit)
                    dispatcher.scheduler.advanceUntilIdle()
                }
            }
            release(if (last) proposal else cold)
            inspect(if (last) "proposal-first" else "cold-first")
            release(if (last) cold else proposal)
            inspect("final")
            line.assertIsDisplayed()
            save.assertIsEnabled()
            val state = vm.state.value
            assertEquals(expected, calls)
            assertEquals("250", state.weight!!.text)
            assertEquals(null, state.weight!!.failure)
            assertEquals(null, state.result)
            assertEquals(375.0, state.spool!!.remaining!!, 0.0)
            assertEquals(375.0, SpoolCache.get(1)!!.remaining!!, 0.0)
            assertEquals(null, state.failure)
            assertEquals(null, state.retry)
        } finally {
            cold.complete(Unit)
            proposal.complete(Unit)
        }
    }
}
