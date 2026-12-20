package com.thompsonfabco.spoolwarden.ui.spool

import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.ActivityEvent
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.UndoAnswer
import com.thompsonfabco.spoolwarden.net.UndoState
import com.thompsonfabco.spoolwarden.ui.printers.Say
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/** The spool screen's Return and Home. */
@OptIn(ExperimentalCoroutinesApi::class)
class SpoolCheckedOutTest {
    private val dispatcher = StandardTestDispatcher()
    private val base = FakeSpoolBackend()
    private val calls = mutableListOf<String>()
    private var events = emptyList<ActivityEvent>()
    private var refusal: ApiError? = null
    private var returnedAt: String? = "Shelf B"

    private fun withFields(spool: JsonObject, out: Boolean, home: String?): JsonObject = buildJsonObject {
        spool.forEach { (k, v) -> put(k, v) }
        put("view", buildJsonObject { put("checked_out", out); home?.let { put("home", it) } })
    }

    private val backend = object : SpoolBackend by base {
        override suspend fun returnSpool(spoolId: Int): JsonObject {
            calls += "return:$spoolId"
            refusal?.let { throw it }
            return withFields(spoolJson(spoolId, location = returnedAt), out = false, home = null)
        }

        override suspend fun setHome(spoolId: Int, home: String): JsonObject {
            calls += "home:$spoolId:$home"
            refusal?.let { throw it }
            return withFields(spoolJson(spoolId), out = true, home = home)
        }

        override suspend fun activity(subject: String, limit: Int) = events
        override suspend fun undoEvent(id: Long): UndoAnswer { calls += "undo:$id"; return UndoAnswer(true, 99, null) }
    }

    private val out = withFields(spoolJson(214), out = true, home = "Shelf B").toSpoolSummary()

    @Before fun setUp() {
        Dispatchers.setMain(dispatcher)
        SpoolCache.clear()
    }

    @After fun tearDown() = Dispatchers.resetMain()

    private fun vm() = SpoolViewModel(214, backend, out, now = { 1_000L })

    private fun event(id: Long, kind: String = "spool.returned") =
        ActivityEvent(id, "", 900L, kind, "Pixel", "", "spool:214", UndoState(true, null, null), false, null)

    @Test fun theControlsAreOfferedOnlyWhenTheSpoolsOwnAnswerCarriesTheFields() = runTest(dispatcher) {
        // a spool opened first (a tag, a link, an alert) on a Hub that has the feature: the read of the spool says so
        val first = spoolJson(214).toSpoolSummary()
        assertFalse(CheckedOutRules.offered(first))
        base.spools = listOf(withFields(spoolJson(214), out = true, home = "Shelf B"))
        val vm = SpoolViewModel(214, base, first, now = { 1_000L })
        vm.refresh()
        advanceUntilIdle()
        assertTrue(CheckedOutRules.offered(vm.state.value.spool!!))
        assertEquals(Say.Words(R.string.spools_home, listOf("Shelf B")), CheckedOutRules.homeLine(vm.state.value.spool!!))
    }

    @Test fun aHubWithoutTheFeatureOffersNothingEvenForAnOpenSpool() = runTest(dispatcher) {
        base.spools = listOf(spoolJson(214))
        val vm = SpoolViewModel(214, base, null, now = { 1_000L })
        advanceUntilIdle()
        assertFalse(CheckedOutRules.offered(vm.state.value.spool!!))
        assertNull(CheckedOutRules.homeLine(vm.state.value.spool!!))
    }

    @Test fun aNotCheckedOutAnswerStillMeansTheHubHasTheFeature() {
        assertTrue(CheckedOutRules.offered(withFields(spoolJson(214), out = false, home = null).toSpoolSummary()))
    }

    @Test fun anotherHubsAnswerReplacesWhatTheScreenKnew() = runTest(dispatcher) {
        // the screen of one spool follows the answer it last read, so a Hub change (a new read) cannot leave the old controls
        base.spools = listOf(withFields(spoolJson(214), out = true, home = "Shelf B"))
        val vm = SpoolViewModel(214, base, null, now = { 1_000L })
        advanceUntilIdle()
        assertTrue(CheckedOutRules.offered(vm.state.value.spool!!))
        base.spools = listOf(spoolJson(214))
        vm.refresh()
        advanceUntilIdle()
        assertFalse(CheckedOutRules.offered(vm.state.value.spool!!))
    }

    @Test fun returnSendsTheSpoolHomeAndOffersUndo() = runTest(dispatcher) {
        events = listOf(event(8))
        val vm = vm()
        advanceUntilIdle()
        vm.returnToHome()
        advanceUntilIdle()
        assertEquals(listOf("return:214"), calls)
        assertFalse(vm.state.value.spool!!.checkedOut)
        assertEquals(Say.Words(R.string.spools_returned_to, listOf("Shelf B")), vm.state.value.returnToast!!.text)
        assertEquals(8L, vm.state.value.returnToast!!.event!!.id)
        assertFalse(vm.state.value.returning)
    }

    @Test fun theResultNamesTheLocationInTheAnswerOrSaysOnlyReturned() = runTest(dispatcher) {
        returnedAt = "Dry box 1"
        val vm = vm()
        vm.returnToHome()
        advanceUntilIdle()
        assertEquals(Say.Words(R.string.spools_returned_to, listOf("Dry box 1")), vm.state.value.returnToast!!.text)
        returnedAt = null
        val none = vm()
        none.returnToHome()
        advanceUntilIdle()
        assertEquals(Say.Words(R.string.spools_returned), none.state.value.returnToast!!.text)
    }

    @Test fun aRefusalReadsTheHubsMessageAndNothingChanges() = runTest(dispatcher) {
        refusal = ApiError(409, "not_checked_out", "This spool is not checked out.")
        val vm = vm()
        advanceUntilIdle()
        vm.returnToHome()
        advanceUntilIdle()
        assertEquals(HubFailure.Message("This spool is not checked out."), vm.state.value.failure)
        assertNull(vm.state.value.returnToast)
        assertFalse(vm.state.value.returning)
    }

    @Test fun uncertainWeightReadKeepsReturnRefusalUntilExplicitRefresh() = runTest(dispatcher) {
        val gate = CompletableDeferred<Unit>()
        val held = object : SpoolBackend by backend {
            override suspend fun update(spoolId: Int, gross: Double?, location: String?, empty: Boolean, dryRun: Boolean): JsonObject {
                val answer = base.update(spoolId, gross, location, empty, dryRun)
                if (dryRun && "spool:214" in base.calls) gate.await()
                return answer
            }
        }
        val message = "This spool is not checked out."
        refusal = ApiError(409, "not_checked_out", message)
        base.spools = listOf(withFields(spoolJson(214, remaining = 375.0), out = false, home = null))
        base.updateAnswer = { _, _, _, _ -> spoolJson(214, remaining = 110.0) }
        val vm = SpoolViewModel(214, held, out)
        vm.returnToHome()
        advanceUntilIdle()
        assertEquals(HubFailure.Message(message), vm.state.value.failure)
        assertEquals(Retry.Refresh, vm.state.value.retry)
        vm.openWeight()
        vm.setWeight("250")
        advanceUntilIdle()
        assertEquals(WeightPreview(110.0, 620.0), vm.state.value.weight!!.preview)
        base.failure = "update" to ApiError(503, "unavailable", "No reply")
        vm.saveWeight()
        advanceUntilIdle()
        assertEquals(HubFailure.Message(message), vm.state.value.failure)
        assertFalse(vm.state.value.weight!!.canSave)

        vm.retryWeight()
        advanceUntilIdle()
        val reading = vm.state.value
        gate.complete(Unit)
        advanceUntilIdle()
        val ready = vm.state.value
        val dry = "update:214:gross=250.0:location=null:empty=false:dry=true"
        val write = dry.replace("dry=true", "dry=false")
        assertEquals(listOf(dry, write, "spool:214", dry), base.calls)
        assertEquals(375.0, reading.spool!!.remaining!!, 0.0)
        assertTrue(reading.weight!!.previewing)
        assertFalse(reading.weight!!.canSave)
        assertEquals(WeightPreview(110.0, 375.0), ready.weight!!.preview)
        assertTrue(ready.weight!!.canSave)
        assertNull(ready.result)
        val refusalAndRetry = HubFailure.Message(message) to Retry.Refresh
        assertEquals(listOf(refusalAndRetry, refusalAndRetry), listOf(reading, ready).map { it.failure to it.retry })

        vm.saveWeight()
        advanceUntilIdle()
        assertEquals(SpoolResult.WeightUpdated(110.0), vm.state.value.result)
        assertEquals(HubFailure.Message(message), vm.state.value.failure)
        assertEquals(Retry.Refresh, vm.state.value.retry)
        vm.retry()
        advanceUntilIdle()
        assertEquals(listOf(dry, write, "spool:214", dry, write, "spool:214"), base.calls)
        assertEquals(listOf("return:214"), calls)
        assertNull(vm.state.value.failure)
        assertNull(vm.state.value.retry)
    }

    /** Each write of the screen that shows the Hub's new answer, by its name. */
    private val writes = mapOf<String, SpoolViewModel.() -> Unit>(
        "move" to { openMove(); move("Shelf C") },
        "undo move" to { undoMove("Shelf C") },
        "return" to { returnToHome() },
        "home" to { openHome(); setHome("Dry box 1") },
        "empty" to { askMarkEmpty(); confirmEmpty() },
    )

    @Test fun aConfirmedWriteRemovesTheErrorOfAReadThatFailedBefore() = runTest(dispatcher) {
        val left = mutableListOf<String>()      // the writes that kept the old error or its Try again
        for ((name, write) in writes) {
            base.failure = "spool" to ApiError(503, "earlier", "Earlier error")
            val vm = vm()
            vm.refresh()
            advanceUntilIdle()
            assertEquals(name, Retry.Refresh, vm.state.value.retry)
            vm.write()
            advanceUntilIdle()
            assertFalse(name, vm.state.value.writing)
            if (vm.state.value.failure != null || vm.state.value.retry != null) left += name
        }
        assertEquals(emptyList<String>(), left)
    }

    @Test fun aConfirmedWriteRemovesTheErrorOfAReadThatFailedMeanwhile() = runTest(dispatcher) {
        val left = mutableListOf<String>()      // the writes that kept the old error or its Try again
        for ((name, write) in writes) {
            val read = CompletableDeferred<Unit>()
            val answer = CompletableDeferred<Unit>()
            val held = object : SpoolBackend by backend {
                override suspend fun spool(id: Int): JsonObject {
                    read.await()
                    throw ApiError(503, "earlier", "Earlier error")
                }
                override suspend fun update(spoolId: Int, gross: Double?, location: String?, empty: Boolean, dryRun: Boolean): JsonObject {
                    answer.await()
                    return base.update(spoolId, gross, location, empty, dryRun)
                }
                override suspend fun returnSpool(spoolId: Int): JsonObject {
                    answer.await()
                    return backend.returnSpool(spoolId)
                }
                override suspend fun setHome(spoolId: Int, home: String): JsonObject {
                    answer.await()
                    return backend.setHome(spoolId, home)
                }
            }
            val vm = SpoolViewModel(214, held, out)
            vm.refresh()
            vm.write()
            advanceUntilIdle()
            read.complete(Unit)
            advanceUntilIdle()
            assertEquals(name, HubFailure.Message("Earlier error"), vm.state.value.failure)
            answer.complete(Unit)
            advanceUntilIdle()
            assertFalse(name, vm.state.value.writing)
            if (vm.state.value.failure != null || vm.state.value.retry != null) left += name
        }
        assertEquals(emptyList<String>(), left)
    }

    @Test fun aConfirmedWriteKeepsTheErrorOfAnotherAction() = runTest(dispatcher) {
        for (name in listOf("move", "home")) {
            base.failure = "spool" to ApiError(503, "earlier", "Earlier error")
            val vm = vm()
            vm.refresh()
            advanceUntilIdle()
            base.failure = "update" to ApiError(400, "refused", "Move rejected")
            vm.undoMove("Shelf B")
            advanceUntilIdle()
            writes.getValue(name)(vm)
            advanceUntilIdle()
            assertFalse(name, vm.state.value.writing)
            assertEquals(name, HubFailure.Message("Move rejected"), vm.state.value.failure)
            assertEquals(name, Retry.UndoMove("Shelf B"), vm.state.value.retry)
        }
    }

    @Test fun aSpoolThatIsNotCheckedOutHasNoReturn() = runTest(dispatcher) {
        val vm = SpoolViewModel(214, backend, withFields(spoolJson(214), out = false, home = null).toSpoolSummary())
        advanceUntilIdle()
        vm.returnToHome()
        advanceUntilIdle()
        assertTrue(calls.isEmpty())
    }

    @Test fun undoOnTheToastPutsItBackThroughTheActivity() = runTest(dispatcher) {
        events = listOf(event(8))
        val vm = vm()
        vm.returnToHome()
        advanceUntilIdle()
        assertTrue(vm.undoOnHub(vm.state.value.returnToast!!.event!!) is com.thompsonfabco.spoolwarden.ui.history.UndoOutcome.Done)
        assertTrue("undo:8" in calls)
    }

    @Test fun homeIsChosenFromTheStorageLocationsAndSavedAtOnce() = runTest(dispatcher) {
        val vm = vm()
        vm.openHome()
        advanceUntilIdle()
        assertEquals(listOf("Shelf B", "Workshop X1 A1", "Dry box 1"), vm.state.value.home!!.locations)
        vm.setHome("Dry box 1")
        advanceUntilIdle()
        assertEquals("home:214:Dry box 1", calls.last())
        assertNull(vm.state.value.home)
        assertEquals("Dry box 1", vm.state.value.spool!!.home)
        assertEquals(Say.Words(R.string.spools_home_done, listOf("Dry box 1")), vm.state.value.returnToast!!.text)
        assertNull(vm.state.value.returnToast!!.event)
    }

    @Test fun choosingTheCurrentHomeOnlyClosesTheSheet() = runTest(dispatcher) {
        val vm = vm()
        vm.openHome()
        advanceUntilIdle()
        vm.setHome("Shelf B")
        assertNull(vm.state.value.home)
        assertTrue(calls.isEmpty())
    }

    @Test fun anUnknownLocationIsRefusedInTheSheetInTheHubsWords() = runTest(dispatcher) {
        refusal = ApiError(400, "unknown_location", "There is no location called Attic.")
        val vm = vm()
        vm.openHome()
        advanceUntilIdle()
        vm.setHome("Attic")
        advanceUntilIdle()
        assertEquals(HubFailure.Message("There is no location called Attic."), vm.state.value.home!!.failure)
        assertNotNull(vm.state.value.home)
        assertNull(vm.state.value.home!!.savingTo)
    }

    @Test fun aWriteInFlightIsWaitedFor() = runTest(dispatcher) {
        val vm = vm()
        vm.openHome()
        advanceUntilIdle()
        vm.setHome("Dry box 1")
        assertTrue(vm.state.value.writing)
        advanceUntilIdle()
        assertFalse(vm.state.value.writing)
    }
}
