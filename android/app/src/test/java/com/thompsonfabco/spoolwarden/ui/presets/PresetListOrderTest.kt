package com.thompsonfabco.spoolwarden.ui.presets

import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ParentList
import com.thompsonfabco.spoolwarden.net.ProfileLine
import com.thompsonfabco.spoolwarden.net.UncoveredFilament
import com.thompsonfabco.spoolwarden.ui.profile.SaveFailure
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test

/** The product lines and the filaments without a line show the newest read; an older answer that comes later changes nothing. */
@OptIn(ExperimentalCoroutinesApi::class)
class PresetListOrderTest {
    private val dispatcher = StandardTestDispatcher() // runs the model's reads in the order the test answers them
    private val base = FakePresets() // the rest of the Hub
    private val lineReads = mutableListOf<CompletableDeferred<List<ProfileLine>>>() // each read of the lines, answered by the test
    private val openReads = mutableListOf<CompletableDeferred<List<UncoveredFilament>>>() // the same for the filaments without a line
    // a backend whose list reads wait until the test answers them, in any order
    private val hub = object : PresetsBackend by base {
        override suspend fun lines() = CompletableDeferred<List<ProfileLine>>().also { lineReads += it }.await()
        override suspend fun uncovered() = CompletableDeferred<List<UncoveredFilament>>().also { openReads += it }.await()
    } // a Hub whose two list answers the test holds back

    private val old = listOf(ProfileLine(lineId = "old", vendor = "Example", product = "Old", material = "PLA")) // the earlier lines
    private val new = listOf(ProfileLine(lineId = "new", vendor = "Example", product = "New", material = "PLA")) // the lines of the newer read
    private val seven = UncoveredFilament(7, "Example", "Matte Pink", "PLA", listOf("Example New")) // a filament without a line
    private val nine = UncoveredFilament(9, "Example", "Matte Black", "PLA", emptyList()) // another one

    @Before fun setUp() = Dispatchers.setMain(dispatcher)

    @After fun tearDown() = Dispatchers.resetMain()

    @Test fun lateLinesDoNotReplaceTheNewerOnes() = runTest(dispatcher) {
        val vm = PresetsViewModel(hub)
        runCurrent()
        vm.loadLines()
        runCurrent()
        lineReads[1].complete(new)
        runCurrent()
        assertEquals(new, vm.state.value.lines)
        lineReads[0].complete(old)
        runCurrent()
        assertEquals(new, vm.state.value.lines)
    }

    @Test fun olderLinesThatComeFirstAreNotShown() = runTest(dispatcher) {
        val vm = PresetsViewModel(hub)
        runCurrent()
        vm.loadLines()
        runCurrent()
        lineReads[0].complete(old)
        runCurrent()
        assertNull("the newer read is not answered yet", vm.state.value.lines)
        lineReads[1].complete(new)
        runCurrent()
        assertEquals(new, vm.state.value.lines)
    }

    @Test fun aLateLinesFailureIsNotShownOverTheNewerLines() = runTest(dispatcher) {
        val vm = PresetsViewModel(hub)
        runCurrent()
        vm.loadLines()
        runCurrent()
        lineReads[1].complete(new)
        lineReads[0].completeExceptionally(ApiError(0, "offline", "socket"))
        runCurrent()
        assertEquals(new, vm.state.value.lines)
        assertNull(vm.state.value.linesFail)
    }

    @Test fun aLateListOfFilamentsDoesNotReplaceTheNewerOne() = runTest(dispatcher) {
        val vm = PresetsViewModel(hub)
        runCurrent()
        vm.loadUncovered()
        runCurrent()
        openReads[1].complete(listOf(nine))
        runCurrent()
        openReads[0].complete(listOf(seven, nine))
        runCurrent()
        assertEquals(listOf(9), vm.state.value.uncovered?.map { it.id })
        assertEquals(setOf(9), vm.state.value.cards.keys)
    }

    @Test fun aLateFailureDoesNotEmptyTheNewerListOfFilaments() = runTest(dispatcher) {
        val vm = PresetsViewModel(hub)
        runCurrent()
        vm.loadUncovered()
        runCurrent()
        openReads[1].complete(listOf(nine))
        openReads[0].completeExceptionally(ApiError(0, "offline", "socket"))
        runCurrent()
        assertEquals(listOf(9), vm.state.value.uncovered?.map { it.id })
        assertNull(vm.state.value.uncoveredFail)
    }

    @Test fun theNewestFailureIsShown() = runTest(dispatcher) {
        val vm = PresetsViewModel(hub)
        runCurrent()
        vm.reload()
        runCurrent()
        lineReads[0].complete(old)
        openReads[0].complete(listOf(seven))
        lineReads[1].completeExceptionally(ApiError(0, "offline", "socket"))
        openReads[1].completeExceptionally(ApiError(0, "offline", "socket"))
        runCurrent()
        val s = vm.state.value
        assertEquals(emptyList<ProfileLine>(), s.lines)
        assertEquals(emptyList<UncoveredFilament>(), s.uncovered)
        assertEquals(listOf(SaveFailure.Unreachable, SaveFailure.Unreachable), listOf(s.linesFail?.kind, s.uncoveredFail?.kind))
    }

    @Test fun anAddedFilamentDoesNotComeBackWithAnOlderList() = runTest(dispatcher) {
        val vm = PresetsViewModel(hub)
        runCurrent()
        lineReads[0].complete(new)
        openReads[0].complete(listOf(seven, nine))
        runCurrent()
        val gate = CompletableDeferred<Unit>().also { base.gate = it }
        vm.addToLine(seven)
        runCurrent()
        vm.reload() // pulled down while the filament is being added
        runCurrent()
        gate.complete(Unit)
        runCurrent()
        openReads[1].complete(listOf(seven, nine)) // read before the Hub had added it
        openReads.getOrNull(2)?.complete(listOf(nine))
        runCurrent()
        assertEquals(listOf("new" to 7), base.added)
        assertEquals(listOf(9), vm.state.value.uncovered?.map { it.id })
    }

    @Test fun aSavedParentIsNotReplacedByOlderLines() = runTest(dispatcher) {
        base.parentLists["PLA"] = ParentList(listOf("Generic PLA", "Example Base"), synced = true)
        base.lines = new
        val vm = PresetsViewModel(hub)
        runCurrent()
        lineReads[0].complete(new)
        runCurrent()
        vm.editParent(new[0])
        runCurrent()
        vm.pickParent("Example Base")
        vm.reload() // pulled down before the parent is saved
        runCurrent()
        vm.saveParent()
        runCurrent()
        lineReads[1].complete(new) // read before the Hub had the new parent
        lineReads.getOrNull(2)?.complete(listOf(new[0].copy(bambuParent = "Example Base")))
        runCurrent()
        assertEquals(listOf("new" to "Example Base"), base.reparented)
        assertEquals(listOf("Example Base"), vm.state.value.lines?.map { it.bambuParent })
    }
}
