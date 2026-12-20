package com.thompsonfabco.spoolwarden.ui.spool

import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import androidx.lifecycle.SavedStateHandle
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class SpoolViewModelTest {
    private val dispatcher = StandardTestDispatcher()
    private val backend = FakeSpoolBackend()
    private val first = spoolJson(214).toSpoolSummary()

    @Before fun setUp() {
        Dispatchers.setMain(dispatcher)
        SpoolCache.clear()
    }

    @After fun tearDown() = Dispatchers.resetMain()

    private fun vm(initial: SpoolSummary? = first, tag: String? = null) = SpoolViewModel(214, backend, initial, tag)

    @Test fun itOpensWithTheSummaryItWasGivenAndAsksNothing() = runTest(dispatcher) {
        val vm = vm(tag = "04A1B2")
        runCurrent()
        assertEquals(first, vm.state.value.spool)
        assertEquals("04A1B2", vm.state.value.openedByTag)
        assertFalse(vm.state.value.loading)
        assertTrue(backend.calls.isEmpty())
    }

    @Test fun afterARestartItFindsTheSpoolAmongTheHubsSpools() = runTest(dispatcher) {
        backend.spools = listOf(spoolJson(7), spoolJson(214, remaining = 500.0))
        val vm = vm(initial = null)
        assertTrue(vm.state.value.loading)
        advanceUntilIdle()
        assertEquals(500.0, vm.state.value.spool!!.remaining!!, 0.0)
        assertFalse(vm.state.value.loading)
        assertEquals(listOf("spool:214"), backend.calls)
    }

    @Test fun refreshAsksForThisSpoolByItsNumberEvenWhenTheTagMovedAway() = runTest(dispatcher) {
        val tagged = spoolJson(214, tag = "04A1B2").toSpoolSummary()
        // the tag was moved to spool 300 meanwhile; spool 214 is still there
        backend.tagAnswer = spoolJson(300, tag = "04A1B2", remaining = 10.0)
        backend.spools = listOf(spoolJson(214, remaining = 480.0))
        val vm = vm(initial = tagged)
        vm.refresh()
        assertTrue(vm.state.value.loading)
        advanceUntilIdle()
        assertEquals(214, vm.state.value.spool!!.id)
        assertEquals(480.0, vm.state.value.spool!!.remaining!!, 0.0)
        assertEquals(listOf("spool:214"), backend.calls)
    }

    @Test fun aSpoolTheHubDoesNotHaveIsAFailureWithTryAgainNeverABlankScreen() = runTest(dispatcher) {
        val vm = vm(initial = null)
        advanceUntilIdle()
        assertNull(vm.state.value.spool)
        assertFalse(vm.state.value.loading)
        assertEquals(HubFailure.Message("spool 214 was not found"), vm.state.value.failure)
        assertEquals(Retry.Refresh, vm.state.value.retry)
        backend.spools = listOf(spoolJson(214))
        vm.retry()
        advanceUntilIdle()
        assertEquals(214, vm.state.value.spool!!.id)
        assertNull(vm.state.value.failure)
    }

    @Test fun aFailedRefreshKeepsTheSpoolAndSaysWhy() = runTest(dispatcher) {
        backend.failure = "spool" to ApiError(0, "offline", "no route")
        val vm = vm()
        vm.refresh()
        advanceUntilIdle()
        assertEquals(first, vm.state.value.spool)
        assertEquals(HubFailure.Unreachable, vm.state.value.failure)
        assertFalse(vm.state.value.loading)
    }

    // ---- Update weight ----

    @Test fun aValidWeightIsPreviewedAfter400msAndTypingAgainDropsThePreview() = runTest(dispatcher) {
        backend.updateAnswer = { gross, _, _, _ -> spoolJson(214, remaining = (gross ?: 0.0) - 140) }
        val vm = vm()
        vm.openWeight()
        vm.setWeight("622")
        runCurrent()
        assertTrue(vm.state.value.weight!!.previewing)
        advanceTimeBy(399)
        assertTrue(backend.calls.isEmpty())
        advanceTimeBy(2)
        runCurrent()
        val w = vm.state.value.weight!!
        assertEquals(482.0, w.preview!!.becomes!!, 0.0)
        assertEquals(620.0, w.preview!!.now!!, 0.0)
        assertTrue(w.canSave)
        assertEquals(listOf("update:214:gross=622.0:location=null:empty=false:dry=true"), backend.calls)

        vm.setWeight("6225")
        assertNull(vm.state.value.weight!!.preview)
        assertFalse(vm.state.value.weight!!.canSave)
    }

    @Test fun anInvalidWeightIsNeverSent() = runTest(dispatcher) {
        val vm = vm()
        vm.openWeight()
        for (bad in listOf("0", "-5", "abc", "1e400", "NaN")) {
            vm.setWeight(bad)
            advanceTimeBy(1_000)
        }
        assertTrue(backend.calls.isEmpty())
        assertTrue(vm.state.value.weight!!.invalid)
        vm.saveWeight()
        assertTrue(backend.calls.isEmpty())
    }

    @Test fun savingNeedsThePreviewFirst() = runTest(dispatcher) {
        val vm = vm()
        vm.openWeight()
        vm.setWeight("622")
        vm.saveWeight()
        advanceTimeBy(100)
        assertTrue("no save before the preview is shown", backend.calls.none { it.endsWith("dry=false") })
    }

    @Test fun savingWritesTheWeightClosesTheSheetAndSetsTheResultLine() = runTest(dispatcher) {
        backend.updateAnswer = { gross, _, _, dry -> spoolJson(214, remaining = if (dry) 482.0 else 481.5) }
        val vm = vm()
        vm.openWeight()
        vm.setWeight("622")
        advanceTimeBy(500)
        runCurrent()
        vm.saveWeight()
        assertTrue(vm.state.value.weight!!.saving)
        assertTrue("a save in flight is waited for", vm.state.value.writing)
        vm.closeWeight()
        assertNotNull("the sheet cannot be closed while it saves", vm.state.value.weight)
        advanceUntilIdle()
        assertNull(vm.state.value.weight)
        assertEquals(SpoolResult.WeightUpdated(481.5), vm.state.value.result)
        assertEquals(481.5, vm.state.value.spool!!.remaining!!, 0.0)
        assertTrue(backend.calls.last().endsWith("gross=622.0:location=null:empty=false:dry=false"))
    }

    @Test fun aRefusedSaveKeepsTheSheetAndTheTypedWeight() = runTest(dispatcher) {
        val vm = vm()
        vm.openWeight()
        vm.setWeight("100")
        advanceTimeBy(500)
        runCurrent()
        backend.failure = "update" to ApiError(400, "bad_request", "gross 100 g is below the spool tare 140 g - check the weight")
        vm.saveWeight()
        advanceUntilIdle()
        val w = vm.state.value.weight!!
        assertEquals("100", w.text)
        assertFalse(w.saving)
        assertEquals(HubFailure.Message("gross 100 g is below the spool tare 140 g - check the weight"), w.failure)
        assertNull(vm.state.value.result)
    }

    @Test fun closingWithoutATypedWeightJustCloses() = runTest(dispatcher) {
        val vm = vm()
        vm.openWeight()
        assertFalse(vm.state.value.weight!!.dirty)
        vm.closeWeight()
        assertNull(vm.state.value.weight)
    }

    // ---- Move ----

    @Test fun theMoveSheetCarriesHowFullEachLocationIs() = runTest(dispatcher) {
        backend.storageAnswer = com.thompsonfabco.spoolwarden.net.StorageWire.parse(
            kotlinx.serialization.json.Json.parseToJsonElement("""{"locations":[{"name":"Rack 1","limit":20,"used":18}]}"""),
        )
        val vm = vm()
        vm.openMove()
        advanceUntilIdle()
        assertEquals(listOf("Rack 1"), vm.state.value.move!!.locations)
        assertEquals(18, vm.state.value.move!!.storage!!.locations.single().used)
    }

    @Test fun movingToAnotherLocationSavesAtOnceAndOffersUndo() = runTest(dispatcher) {
        backend.updateAnswer = { _, location, _, _ -> spoolJson(214, location = location) }
        val vm = vm()
        vm.openMove()
        advanceUntilIdle()
        assertEquals(listOf("Shelf B", "Workshop X1 A1", "Dry box 1"), vm.state.value.move!!.locations)
        vm.move("Shelf B")
        assertEquals("Shelf B", vm.state.value.move!!.movingTo)
        assertTrue(vm.state.value.writing)
        advanceUntilIdle()
        assertNull(vm.state.value.move)
        assertEquals("Shelf B", vm.state.value.spool!!.location)
        assertEquals(SpoolResult.Moved("Shelf B"), vm.state.value.result)
        assertEquals(MoveToast("Shelf B", previous = "Workshop X1 A1"), vm.state.value.moveToast)

        vm.toastShown()
        vm.undoMove("Workshop X1 A1")
        advanceUntilIdle()
        assertEquals("Workshop X1 A1", vm.state.value.spool!!.location)
        assertNull("undoing a move offers no second undo", vm.state.value.moveToast)
        assertEquals(
            listOf("locations", "update:214:gross=null:location=Shelf B:empty=false:dry=false", "update:214:gross=null:location=Workshop X1 A1:empty=false:dry=false"),
            backend.calls,
        )
    }

    @Test fun theCurrentLocationOnlyClosesTheSheet() = runTest(dispatcher) {
        val vm = vm()
        vm.openMove()
        advanceUntilIdle()
        vm.move("Workshop X1 A1")
        assertNull(vm.state.value.move)
        assertEquals(listOf("locations"), backend.calls)
    }

    @Test fun aFailedMoveStaysInTheSheetWithItsNotice() = runTest(dispatcher) {
        val vm = vm()
        vm.openMove()
        advanceUntilIdle()
        backend.failure = "update" to ApiError(0, "offline", "gone")
        vm.move("Shelf B")
        advanceUntilIdle()
        assertEquals(HubFailure.Unreachable, vm.state.value.move!!.failure)
        assertNull(vm.state.value.move!!.movingTo)
        assertEquals("Workshop X1 A1", vm.state.value.spool!!.location)
        assertNull(vm.state.value.result)
    }

    @Test fun noLocationsIsAnEmptyListNotAFailure() = runTest(dispatcher) {
        backend.locations = emptyList()
        val vm = vm()
        vm.openMove()
        advanceUntilIdle()
        assertEquals(emptyList<String>(), vm.state.value.move!!.locations)
        assertNull(vm.state.value.move!!.failure)
    }

    // ---- Mark empty ----

    @Test fun markingEmptyAsksThenWritesAndSetsTheResult() = runTest(dispatcher) {
        backend.updateAnswer = { _, _, empty, _ -> spoolJson(214, remaining = 0.0, archived = empty) }
        val vm = vm()
        vm.askMarkEmpty()
        assertTrue(vm.state.value.confirmEmpty)
        vm.cancelEmpty()
        assertFalse(vm.state.value.confirmEmpty)
        assertTrue(backend.calls.isEmpty())
        vm.askMarkEmpty()
        vm.confirmEmpty()
        assertTrue(vm.state.value.emptying)
        advanceUntilIdle()
        assertFalse(vm.state.value.confirmEmpty)
        assertEquals(SpoolState.Empty, vm.state.value.spool!!.state)
        assertEquals(SpoolResult.MarkedEmpty, vm.state.value.result)
        assertEquals(listOf("update:214:gross=null:location=null:empty=true:dry=false"), backend.calls)
    }

    // ---- Hub notices and results from other screens ----

    @Test fun aHubNoticeClearsAfterTheNextSuccessfulCall() = runTest(dispatcher) {
        backend.spools = listOf(spoolJson(214))
        val vm = vm()
        backend.failure = "spool" to ApiError(401, "unauthorized", "nope")
        vm.refresh()
        advanceUntilIdle()
        assertEquals(HubFailure.NotPaired, vm.state.value.failure)
        vm.refresh()
        advanceUntilIdle()
        assertNull(vm.state.value.failure)
    }

    @Test fun aChangedCertificateIsItsOwnNotice() = runTest(dispatcher) {
        val vm = vm()
        backend.failure = "spool" to FingerprintMismatch("aa", "bb")
        vm.refresh()
        advanceUntilIdle()
        assertEquals(HubFailure.CertificateChanged, vm.state.value.failure)
    }

    @Test fun aResultTheLoadStepsEndedWithIsShownAndTakenFromTheSavedState() = runTest(dispatcher) {
        val handle = SavedStateHandle()
        val vm = SpoolViewModel(214, backend, first, handle = handle)
        runCurrent()
        // what the load step does: the spool as the Hub has it now goes to the cache, the result to the entry's saved state
        SpoolCache.put(spoolJson(214, location = "Workshop X1 A2").toSpoolSummary())
        handle[SpoolViewModel.RESULT_KEY] = SpoolResult.Loaded("Workshop X1", "A2").encode()
        runCurrent()
        assertEquals(SpoolResult.Loaded("Workshop X1", "A2"), vm.state.value.result)
        assertEquals("Workshop X1 A2", vm.state.value.spool!!.location)
        assertNull("it is shown once", handle.get<String>(SpoolViewModel.RESULT_KEY))
    }

    @Test fun aResultTheLinkEndedWithIsThereFromTheStart() = runTest(dispatcher) {
        val vm = SpoolViewModel(214, backend, first, startResult = SpoolResult.TagLinked)
        assertEquals(SpoolResult.TagLinked, vm.state.value.result)
    }

    @Test fun theTopBarTitleIsTheSpoolsName() = runTest(dispatcher) {
        vm()
        advanceUntilIdle()
        assertNull(SpoolCache.title(214))
        SpoolCache.put(first)
        assertEquals("PolyTerra PLA Charcoal Black", SpoolCache.title(214))
    }

    @Test fun aRestoredSpoolWithNoAnswerShowsOnlyTheFailure() = runTest(dispatcher) {
        backend.failure = "spool" to ApiError(0, "offline", "gone")
        val vm = vm(initial = null)
        advanceUntilIdle()
        assertNull(vm.state.value.spool)
        assertFalse(vm.state.value.loading)
        assertEquals(HubFailure.Unreachable, vm.state.value.failure)
    }

    // ---- rotation, process death, Try again ----

    @Test fun aTypedWeightAndTheLeavingQuestionSurviveTheProcessBeingStopped() = runTest(dispatcher) {
        val handle = SavedStateHandle()
        backend.updateAnswer = { _, _, _, _ -> spoolJson(214, remaining = 482.0) }
        val vm = SpoolViewModel(214, backend, first, handle = handle)
        vm.openWeight()
        vm.setWeight("622")
        vm.askLeaveWeight()
        assertTrue(vm.state.value.weight!!.leaving)
        // a new process: a new view model over the saved state
        val again = SpoolViewModel(214, backend, first, handle = handle)
        assertEquals("622", again.state.value.weight!!.text)
        assertTrue(again.state.value.weight!!.leaving)
        advanceTimeBy(500)
        runCurrent()
        assertTrue("the preview is asked for again", again.state.value.weight!!.canSave)
        again.stayWeight()
        assertFalse(again.state.value.weight!!.leaving)
        assertFalse(SpoolViewModel(214, backend, first, handle = handle).state.value.weight!!.leaving)
    }

    @Test fun leavingDropsTheTextForGood() = runTest(dispatcher) {
        val handle = SavedStateHandle()
        val vm = SpoolViewModel(214, backend, first, handle = handle)
        vm.openWeight()
        vm.setWeight("622")
        vm.askLeaveWeight()
        vm.closeWeight()
        assertNull(vm.state.value.weight)
        assertNull(SpoolViewModel(214, backend, first, handle = handle).state.value.weight)
    }

    @Test fun backOnAnEmptySheetJustClosesItAndASaveInFlightIsWaitedFor() = runTest(dispatcher) {
        val vm = vm()
        vm.openWeight()
        vm.askLeaveWeight()
        assertNull(vm.state.value.weight)
        vm.openWeight()
        vm.setWeight("622")
        advanceTimeBy(500)
        runCurrent()
        vm.saveWeight()
        vm.askLeaveWeight()
        assertFalse("no question while it saves", vm.state.value.weight!!.leaving)
        advanceUntilIdle()
    }

    private fun uncertain(vm: SpoolViewModel) {
        vm.openWeight()
        vm.setWeight("622")
        dispatcher.scheduler.advanceUntilIdle()
        backend.failure = "update" to ApiError(0, "offline", "Reply lost")
        vm.saveWeight()
        dispatcher.scheduler.advanceUntilIdle()
        assertFalse(vm.state.value.weight!!.canSave)
        assertNull(vm.state.value.weight!!.preview)
        backend.calls.clear()
    }

    private fun coldDraft(source: SpoolBackend): SpoolViewModel {
        val handle = SavedStateHandle(mapOf("weight" to "250", "readWeightBeforePreview" to true))
        return SpoolViewModel(214, source, handle = handle)
    }

    @Test fun refusedReadAndDiscardKeepTheInitialRequest() = runTest(dispatcher) {
        for (discard in listOf(false, true)) {
            val cold = kotlinx.coroutines.CompletableDeferred<Unit>()
            val read = kotlinx.coroutines.CompletableDeferred<Unit>()
            var gets = 0
            val source = object : SpoolBackend by backend {
                override suspend fun spool(id: Int): kotlinx.serialization.json.JsonObject {
                    if (++gets == 1) {
                        cold.await()
                        return spoolJson(id, remaining = 512.0)
                    }
                    if (!discard) throw ApiError(0, "offline", "Lost")
                    kotlinx.coroutines.withContext(kotlinx.coroutines.NonCancellable) { read.await() }
                    return spoolJson(id, remaining = 375.0)
                }
            }
            val vm = coldDraft(source)
            advanceUntilIdle()
            assertEquals(2, gets)
            assertTrue(vm.state.value.loading)
            if (discard) {
                vm.askLeaveWeight()
                vm.closeWeight()
                read.complete(Unit)
                advanceUntilIdle()
                assertNull(vm.state.value.weight)
            } else {
                assertEquals(HubFailure.Unreachable, vm.state.value.weight!!.failure)
                assertFalse(vm.state.value.weight!!.canSave)
            }
            assertTrue(vm.state.value.loading)
            cold.complete(Unit)
            advanceUntilIdle()
            assertFalse(vm.state.value.loading)
            assertEquals(512.0, vm.state.value.spool!!.remaining!!, 0.0)
            assertEquals(512.0, SpoolCache.get(214)!!.remaining!!, 0.0)
            assertTrue(backend.calls.isEmpty())
        }
    }

    @Test fun aLaterRefreshOwnsTheScreenDespiteLateColdCompletion() = runTest(dispatcher) {
        for (failed in listOf(false, true)) {
            val cold = kotlinx.coroutines.CompletableDeferred<Unit>()
            val latest = kotlinx.coroutines.CompletableDeferred<Unit>()
            var gets = 0
            val source = object : SpoolBackend by backend {
                override suspend fun spool(id: Int): kotlinx.serialization.json.JsonObject = when (++gets) {
                    1 -> {
                        kotlinx.coroutines.withContext(kotlinx.coroutines.NonCancellable) { cold.await() }
                        if (failed) throw ApiError(503, "earlier", "Earlier error")
                        spoolJson(id, remaining = 510.0)
                    }
                    2 -> spoolJson(id, remaining = 375.0)
                    else -> {
                        latest.await()
                        if (failed) throw ApiError(503, "current", "Current error")
                        spoolJson(id, remaining = 295.0)
                    }
                }
            }
            val vm = coldDraft(source)
            advanceUntilIdle()
            assertFalse(vm.state.value.loading)
            assertTrue(vm.state.value.weight!!.canSave)
            vm.askLeaveWeight()
            vm.closeWeight()
            vm.refresh()
            advanceUntilIdle()
            assertTrue(vm.state.value.loading)
            latest.complete(Unit)
            advanceUntilIdle()
            assertEquals(3, gets)
            assertFalse(vm.state.value.loading)
            val current = vm.state.value
            assertEquals(if (failed) 375.0 else 295.0, current.spool!!.remaining!!, 0.0)
            assertEquals(if (failed) HubFailure.Message("Current error") else null, current.failure)
            assertEquals(if (failed) Retry.Refresh else null, current.retry)
            cold.complete(Unit)
            advanceUntilIdle()
            assertEquals(current, vm.state.value)
            assertEquals(current.spool, SpoolCache.get(214))
            assertTrue(backend.calls.single().endsWith("dry=true"))
            backend.calls.clear()
        }
    }

    @Test fun identicalMarkEmptyFailureReplacesTheScreenReadFailure() = runTest(dispatcher) {
        val vm = vm()
        val refusal = ApiError(409, "refused", "Unavailable")
        backend.failure = "spool" to refusal
        vm.refresh()
        advanceUntilIdle()
        assertEquals(Retry.Refresh, vm.state.value.retry)
        backend.failure = "update" to refusal
        vm.askMarkEmpty()
        vm.confirmEmpty()
        advanceUntilIdle()
        assertEquals(Retry.MarkEmpty, vm.state.value.retry)
        uncertain(vm)
        backend.spools = listOf(spoolJson(214, remaining = 375.0))
        vm.retryWeight()
        advanceUntilIdle()
        val state = vm.state.value
        assertEquals(WeightPreview(620.0, 375.0), state.weight!!.preview)
        assertEquals(HubFailure.Message("Unavailable"), state.failure)
        assertEquals(Retry.MarkEmpty, state.retry)
        assertEquals(listOf("spool:214", "update:214:gross=622.0:location=null:empty=false:dry=true"), backend.calls)
    }

    @Test fun readbackClearsOnlyTheEarlierRefreshFailure() = runTest(dispatcher) {
        for (otherAction in listOf(false, true)) {
            backend.failure = "spool" to ApiError(503, "earlier", "Earlier error")
            backend.spools = listOf(spoolJson(214, remaining = 375.0))
            val vm = coldDraft(backend)
            runCurrent()
            assertEquals(Retry.Refresh, vm.state.value.retry)
            if (otherAction) {
                backend.failure = "update" to ApiError(400, "refused", "Move rejected")
                vm.undoMove("Shelf B")
                runCurrent()
            }
            advanceUntilIdle()
            val state = vm.state.value
            assertEquals(WeightPreview(620.0, 375.0), state.weight!!.preview)
            assertEquals(if (otherAction) Retry.UndoMove("Shelf B") else null, state.retry)
            assertEquals(if (otherAction) HubFailure.Message("Move rejected") else null, state.failure)
            assertFalse(state.loading)
            assertNull(state.result)
            assertTrue(backend.calls.last().endsWith("dry=true"))
        }
    }

    @Test fun aSavedWeightClearsOnlyTheEarlierReadFailure() = runTest(dispatcher) {
        for (otherAction in listOf(false, true)) {
            val vm = vm()
            backend.failure = "spool" to ApiError(503, "earlier", "Earlier error")
            vm.refresh()
            advanceUntilIdle()
            assertEquals(Retry.Refresh, vm.state.value.retry)
            if (otherAction) {
                backend.failure = "update" to ApiError(400, "refused", "Move rejected")
                vm.undoMove("Shelf B")
                advanceUntilIdle()
            }
            backend.failure = null
            vm.openWeight()
            vm.setWeight("622")
            advanceUntilIdle()
            assertTrue(vm.state.value.weight!!.canSave)
            vm.saveWeight()
            advanceUntilIdle()
            val state = vm.state.value
            assertNull(state.weight)
            assertTrue(state.result is SpoolResult.WeightUpdated)
            assertEquals(if (otherAction) HubFailure.Message("Move rejected") else null, state.failure)
            assertEquals(if (otherAction) Retry.UndoMove("Shelf B") else null, state.retry)
        }
    }

    @Test fun aFailedReadOrPreviewRequiresAnotherReadBeforeSave() = runTest(dispatcher) {
        val vm = vm()
        uncertain(vm)
        backend.spools = listOf(spoolJson(214, remaining = 375.0))
        val dry = "update:214:gross=622.0:location=null:empty=false:dry=true"
        for (stage in listOf("spool", "update")) {
            backend.failure = stage to ApiError(503, "spoolman_unreachable", "Offline")
            vm.retryWeight()
            vm.saveWeight()
            advanceUntilIdle()
            val draft = vm.state.value.weight!!
            assertEquals("622", draft.text)
            assertEquals(HubFailure.SpoolmanDown, draft.failure)
            assertFalse(draft.canSave)
            assertNull(draft.preview)
            vm.saveWeight()
            advanceUntilIdle()
            assertEquals(if (stage == "spool") listOf("spool:214") else listOf("spool:214", dry), backend.calls)
            backend.calls.clear()
        }
        backend.spools = listOf(spoolJson(214, remaining = 311.0))
        vm.retryWeight()
        advanceUntilIdle()
        assertEquals(listOf("spool:214", dry), backend.calls)
        assertEquals(WeightPreview(620.0, 311.0), vm.state.value.weight!!.preview)
        assertNull(vm.state.value.result)
    }

    /** The Hub may not know a spool's weight: a fresh reading that says so is enough to compare with and to save again. */
    @Test fun tryAgainWithAnUnknownWeightMakesSavePossible() = runTest(dispatcher) {
        for (known in listOf(null, 620.0)) {
            val vm = vm(spoolJson(214, remaining = known).toSpoolSummary())
            uncertain(vm)
            backend.spools = listOf(spoolJson(214, remaining = null))
            vm.retryWeight()
            advanceUntilIdle()
            val draft = vm.state.value.weight!!
            assertNull(draft.failure)
            assertEquals("the old weight is not used again", WeightPreview(620.0, null), draft.preview)
            assertNull(vm.state.value.spool!!.remaining)
            assertTrue(draft.canSave)
            val dry = "update:214:gross=622.0:location=null:empty=false:dry=true"
            assertEquals("nothing is written without Save", listOf("spool:214", dry), backend.calls)
            vm.saveWeight()
            advanceUntilIdle()
            assertEquals(dry.replace("dry=true", "dry=false"), backend.calls.last())
            assertEquals(SpoolResult.WeightUpdated(620.0), vm.state.value.result)
        }
    }

    @Test fun missingWeightsAndWrongSpoolCannotReuseTheOldBalance() = runTest(dispatcher) {
        val vm = vm()
        uncertain(vm)
        backend.spools = listOf(spoolJson(214, remaining = 340.0))
        for (reply in listOf(spoolJson(214, remaining = null), spoolJson(222))) {
            backend.updateAnswer = { _, _, _, _ -> reply }
            vm.retryWeight()
            advanceUntilIdle()
            assertEquals(HubFailure.Unexpected, vm.state.value.weight!!.failure)
            assertNull(vm.state.value.weight!!.preview)
            assertFalse(vm.state.value.weight!!.canSave)
        }
        assertEquals(2, backend.calls.count { it == "spool:214" })
        assertTrue(backend.calls.none { it.endsWith("dry=false") })
    }

    @Test fun restoredUncertainDraftReadsBeforePreviewAndDiscardClearsIt() = runTest(dispatcher) {
        val handle = SavedStateHandle()
        uncertain(SpoolViewModel(214, backend, first, handle = handle))
        backend.spools = listOf(spoolJson(214, remaining = 371.0))
        val restored = SpoolViewModel(214, backend, first, handle = handle)
        advanceUntilIdle()
        assertEquals(WeightPreview(620.0, 371.0), restored.state.value.weight!!.preview)
        assertEquals("spool:214", backend.calls.first())
        assertTrue(backend.calls.last().endsWith("dry=true"))
        restored.askLeaveWeight()
        restored.closeWeight()
        assertNull(SpoolViewModel(214, backend, first, handle = handle).state.value.weight)
    }

    @Test fun lateReadCannotOverwriteCorrectionOrReopenedDraft() = runTest(dispatcher) {
        for (discard in listOf(false, true)) {
            val gate = kotlinx.coroutines.CompletableDeferred<Unit>()
            var reads = 0
            val held = object : SpoolBackend by backend {
                override suspend fun spool(id: Int): kotlinx.serialization.json.JsonObject {
                    if (++reads > 1) return spoolJson(id, remaining = 345.0)
                    kotlinx.coroutines.withContext(kotlinx.coroutines.NonCancellable) { gate.await() }
                    return spoolJson(id, remaining = 45.0)
                }
            }
            val vm = SpoolViewModel(214, held, first)
            uncertain(vm)
            vm.retryWeight()
            advanceUntilIdle()
            assertEquals(1, reads)
            if (discard) {
                vm.askLeaveWeight()
                vm.closeWeight()
                vm.openWeight()
            }
            vm.setWeight(if (discard) "622" else "711")
            advanceUntilIdle()
            val current = vm.state.value
            assertTrue(current.weight!!.canSave)
            assertEquals(if (discard) 620.0 else 345.0, current.weight!!.preview!!.now!!, 0.0)
            gate.complete(Unit)
            advanceUntilIdle()
            assertEquals(current, vm.state.value)
            assertEquals(1, backend.calls.size)
            assertTrue(backend.calls.single().endsWith("dry=true"))
        }
    }

    @Test fun tryAgainInTheWeightSheetRepeatsThePreviewAfterAnUncertainSave() = runTest(dispatcher) {
        val vm = vm()
        vm.openWeight()
        backend.failure = "update" to ApiError(0, "offline", "gone")
        vm.setWeight("622")
        advanceTimeBy(500)
        runCurrent()
        assertEquals(HubFailure.Unreachable, vm.state.value.weight!!.failure)
        assertFalse(vm.state.value.weight!!.failedSave)
        vm.retryWeight()
        advanceTimeBy(500)
        runCurrent()
        assertTrue(vm.state.value.weight!!.canSave)
        backend.failure = "update" to ApiError(503, "spoolman_unreachable", "The inventory is not reachable")
        vm.saveWeight()
        advanceUntilIdle()
        assertFalse(vm.state.value.weight!!.canSave)
        backend.spools = listOf(spoolJson(214, remaining = 399.0))
        vm.retryWeight()
        advanceUntilIdle()
        assertEquals(WeightPreview(620.0, 399.0), vm.state.value.weight!!.preview)
        assertNull(vm.state.value.result)
        vm.saveWeight()
        advanceUntilIdle()
        assertEquals(SpoolResult.WeightUpdated(620.0), vm.state.value.result)
        assertNull(vm.state.value.weight)
    }

    @Test fun tryAgainInTheMoveSheetReloadsTheListOrRepeatsTheMove() = runTest(dispatcher) {
        val vm = vm()
        backend.failure = "locations" to ApiError(0, "offline", "gone")
        vm.openMove()
        advanceUntilIdle()
        assertNull(vm.state.value.move!!.locations)
        vm.retryMove()
        advanceUntilIdle()
        assertEquals(3, vm.state.value.move!!.locations!!.size)
        backend.failure = "update" to ApiError(0, "offline", "gone")
        vm.move("Shelf B")
        advanceUntilIdle()
        assertEquals("Shelf B", vm.state.value.move!!.lastTry)
        vm.retryMove()
        advanceUntilIdle()
        assertEquals(SpoolResult.Moved("Shelf B"), vm.state.value.result)
    }

    @Test fun tryAgainRepeatsMarkEmptyAndTheUndo() = runTest(dispatcher) {
        backend.updateAnswer = { _, _, empty, _ -> spoolJson(214, archived = empty) }
        val vm = vm()
        backend.failure = "update" to ApiError(0, "offline", "gone")
        vm.askMarkEmpty()
        vm.confirmEmpty()
        advanceUntilIdle()
        assertEquals(Retry.MarkEmpty, vm.state.value.retry)
        vm.retry()
        advanceUntilIdle()
        assertEquals(SpoolResult.MarkedEmpty, vm.state.value.result)
        backend.failure = "update" to ApiError(0, "offline", "gone")
        vm.undoMove("Shelf B")
        advanceUntilIdle()
        assertEquals(Retry.UndoMove("Shelf B"), vm.state.value.retry)
    }

    @Test fun openWeightGuardsInFlightSaveAndCancelsPendingPreviewAndLeaving() = runTest(dispatcher) {
        val handle = SavedStateHandle()
        val vm = SpoolViewModel(214, backend, first, handle = handle)
        vm.openWeight()
        vm.setWeight("622")
        vm.askLeaveWeight()
        assertTrue(vm.state.value.weight!!.leaving)
        vm.openWeight()
        advanceTimeBy(500)
        runCurrent()
        assertTrue("pending preview was cancelled", backend.calls.isEmpty())
        assertFalse(vm.state.value.weight!!.leaving)
        assertFalse(SpoolViewModel(214, backend, first, handle = handle).state.value.weight!!.leaving)

        vm.setWeight("622")
        advanceTimeBy(500)
        runCurrent()
        vm.saveWeight()
        assertTrue(vm.state.value.weight!!.saving)
        vm.openWeight()
        assertTrue("in-flight save is not reset", vm.state.value.weight!!.saving)
        assertEquals("622", vm.state.value.weight!!.text)
        advanceUntilIdle()
    }
}
