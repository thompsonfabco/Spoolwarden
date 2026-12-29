package com.thompsonfabco.spoolwarden.ui.spool

import androidx.lifecycle.SavedStateHandle
import com.thompsonfabco.spoolwarden.net.ActivityEvent
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.UndoAnswer
import com.thompsonfabco.spoolwarden.net.UndoState
import com.thompsonfabco.spoolwarden.ui.history.UndoOutcome
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * A read of the spool that started before a confirmed write changes nothing after it: not the weight, not the place, not the
 * cache and not the message, whether it succeeds or fails.
 */
@OptIn(ExperimentalCoroutinesApi::class)
class ScreenReadOrderTest {
    private val dispatcher = StandardTestDispatcher() // runs the model's work when the test says so
    private val first = spoolJson(214).toSpoolSummary() // what the screen opens with: 620 g
    private val calls = mutableListOf<String>() // the reads and writes the Hub got, in order
    private val late = CompletableDeferred<Unit>() // lets the first read answer
    private var lateFailure: Exception? = null // what the first read ends with instead of an answer
    private var reads = 0 // how many reads of the spool came in
    private var stored = checkedOut(620.0) // the spool as the Hub has it

    private fun checkedOut(grams: Double?, location: String = "Workshop X1 A1", home: String? = "Shelf B"): JsonObject = buildJsonObject {
        spoolJson(214, remaining = grams, location = location).forEach { (key, value) -> put(key, value) }
        put("view", buildJsonObject {
            put("checked_out", home != null)
            home?.let { put("home", it) }
        })
    }

    /** The first read takes the spool as it was when it came in and answers after [late], even when it was cancelled. */
    private val hub = object : SpoolBackend by FakeSpoolBackend() {
        override suspend fun spool(id: Int): JsonObject {
            calls += "read"
            val taken = stored
            if (++reads == 1) {
                withContext(NonCancellable) { late.await() }
                lateFailure?.let { throw it }
            }
            return taken
        }

        override suspend fun update(spoolId: Int, gross: Double?, location: String?, empty: Boolean, dryRun: Boolean): JsonObject {
            val next = when {
                empty -> checkedOut(0.0)
                location != null -> checkedOut(620.0, location)
                else -> checkedOut(gross!! - 140.0)
            }
            calls += if (dryRun) "preview" else "write"
            if (!dryRun) stored = next
            return next
        }

        override suspend fun returnSpool(spoolId: Int): JsonObject {
            calls += "write"
            return checkedOut(620.0, "Shelf B", home = null).also { stored = it }
        }

        override suspend fun setHome(spoolId: Int, home: String): JsonObject {
            calls += "write"
            return checkedOut(620.0, home = home).also { stored = it }
        }

        override suspend fun undoEvent(id: Long): UndoAnswer {
            calls += "write"
            stored = checkedOut(480.0)
            return UndoAnswer(true, 99, null)
        }
    }

    @Before fun setUp() {
        Dispatchers.setMain(dispatcher)
        SpoolCache.clear()
    }

    @After fun tearDown() {
        SpoolCache.clear()
        Dispatchers.resetMain()
    }

    private fun TestScope.refreshing(): SpoolViewModel {
        val vm = SpoolViewModel(214, hub, first)
        vm.refresh()
        advanceUntilIdle()
        assertEquals(listOf("read"), calls)
        assertTrue(vm.state.value.loading)
        return vm
    }

    private fun TestScope.saveWeight(vm: SpoolViewModel) {
        vm.openWeight()
        vm.setWeight("250")
        advanceUntilIdle()
        vm.saveWeight()
        advanceUntilIdle()
    }

    /** The write is confirmed; then the first read ends. Nothing on the screen or in the cache may move. */
    private fun TestScope.nothingChanges(vm: SpoolViewModel, sent: List<String>) {
        val confirmed = vm.state.value
        assertEquals(sent, calls)
        assertEquals(stored.toSpoolSummary(), confirmed.spool)
        assertNull(confirmed.failure)
        late.complete(Unit)
        advanceUntilIdle()
        assertEquals(confirmed.spool, vm.state.value.spool)
        assertEquals(confirmed.spool, SpoolCache.get(214))
        assertEquals(confirmed, vm.state.value)
        assertFalse("the older read is not waited for", confirmed.loading)
        assertEquals(sent, calls)
    }

    // ---- after a restart, with a typed weight that was not saved ----

    private fun TestScope.savedBeforeTheFirstRead() {
        val vm = SpoolViewModel(214, hub, handle = SavedStateHandle(mapOf("weight" to "250")))
        advanceUntilIdle()
        assertTrue(vm.state.value.loading && vm.state.value.weight!!.canSave)
        vm.saveWeight()
        advanceUntilIdle()
        assertEquals(SpoolResult.WeightUpdated(110.0), vm.state.value.result)
        nothingChanges(vm, listOf("read", "preview", "write"))
        assertEquals(110.0, SpoolCache.get(214)!!.remaining!!, 0.0)
    }

    @Test fun aFirstReadAfterASaveKeepsTheSavedWeight() = runTest(dispatcher) { savedBeforeTheFirstRead() }

    @Test fun aFirstReadThatFailsAfterASaveSaysNothing() = runTest(dispatcher) {
        lateFailure = ApiError(503, "unavailable", "Earlier read failed")
        savedBeforeTheFirstRead()
    }

    // ---- a refresh on its way ----

    @Test fun aRefreshFromBeforeASaveKeepsTheSavedWeight() = runTest(dispatcher) {
        val vm = refreshing()
        saveWeight(vm)
        nothingChanges(vm, listOf("read", "preview", "write"))
        assertEquals(110.0, vm.state.value.spool!!.remaining!!, 0.0)
    }

    @Test fun aRefreshFromBeforeMarkEmptyKeepsTheEmptySpool() = runTest(dispatcher) {
        val vm = refreshing()
        vm.askMarkEmpty()
        vm.confirmEmpty()
        advanceUntilIdle()
        assertEquals(SpoolResult.MarkedEmpty, vm.state.value.result)
        nothingChanges(vm, listOf("read", "write"))
        assertEquals(0.0, vm.state.value.spool!!.remaining!!, 0.0)
    }

    @Test fun aRefreshFromBeforeAMoveKeepsTheNewPlace() = runTest(dispatcher) {
        val vm = refreshing()
        vm.openMove()
        advanceUntilIdle()
        vm.move("Dry box 1")
        advanceUntilIdle()
        nothingChanges(vm, listOf("read", "write"))
        assertEquals("Dry box 1", vm.state.value.spool!!.location)
    }

    @Test fun aRefreshFromBeforeTheUndoOfAMoveKeepsThePlaceBefore() = runTest(dispatcher) {
        val vm = refreshing()
        vm.undoMove("Shelf B")
        advanceUntilIdle()
        nothingChanges(vm, listOf("read", "write"))
        assertEquals("Shelf B", vm.state.value.spool!!.location)
    }

    @Test fun aRefreshFromBeforeAReturnKeepsTheReturnedSpool() = runTest(dispatcher) {
        val vm = SpoolViewModel(214, hub, checkedOut(620.0).toSpoolSummary())
        vm.refresh()
        advanceUntilIdle()
        vm.returnToHome()
        advanceUntilIdle()
        nothingChanges(vm, listOf("read", "write"))
        assertFalse(vm.state.value.spool!!.checkedOut)
    }

    @Test fun aRefreshFromBeforeANewHomeKeepsTheNewHome() = runTest(dispatcher) {
        val vm = refreshing()
        vm.openHome()
        advanceUntilIdle()
        vm.setHome("Dry box 1")
        advanceUntilIdle()
        nothingChanges(vm, listOf("read", "write"))
        assertEquals("Dry box 1", vm.state.value.spool!!.home)
    }

    /** An undo answers without the spool, so the spool is read again, not left to the read from before. */
    @Test fun anUndoOnTheHubReadsTheSpoolAgain() = runTest(dispatcher) {
        val vm = refreshing()
        val event = ActivityEvent(8, "", 900L, "spool.weighed", "Pixel", "", "spool:214", UndoState(true, null, null), false, null)
        assertTrue(vm.undoOnHub(event) is UndoOutcome.Done)
        advanceUntilIdle()
        nothingChanges(vm, listOf("read", "write", "read"))
        assertEquals(480.0, vm.state.value.spool!!.remaining!!, 0.0)
    }

    /** A load is written by another screen; its result comes back through the saved state. */
    @Test fun theResultOfALoadReadsTheSpoolAgain() = runTest(dispatcher) {
        val handle = SavedStateHandle()
        val vm = SpoolViewModel(214, hub, first, handle = handle)
        vm.refresh()
        advanceUntilIdle()
        stored = checkedOut(620.0, "Workshop X1 A2")
        SpoolCache.put(stored.toSpoolSummary())
        handle[SpoolViewModel.RESULT_KEY] = SpoolResult.Loaded("Workshop X1", "A2").encode()
        advanceUntilIdle()
        nothingChanges(vm, listOf("read", "read"))
        assertEquals("Workshop X1 A2", vm.state.value.spool!!.location)
    }

    /** A refresh asked for after the write is a newer read and still counts. */
    @Test fun aRefreshAfterASaveShowsWhatTheHubHasThen() = runTest(dispatcher) {
        val vm = refreshing()
        saveWeight(vm)
        stored = checkedOut(95.0)
        vm.refresh()
        advanceUntilIdle()
        assertEquals(95.0, vm.state.value.spool!!.remaining!!, 0.0)
        late.complete(Unit)
        advanceUntilIdle()
        assertEquals(95.0, vm.state.value.spool!!.remaining!!, 0.0)
        assertEquals(95.0, SpoolCache.get(214)!!.remaining!!, 0.0)
    }
}
