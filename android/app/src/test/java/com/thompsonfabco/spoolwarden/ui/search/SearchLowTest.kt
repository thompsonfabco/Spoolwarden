package com.thompsonfabco.spoolwarden.ui.search

import com.thompsonfabco.spoolwarden.alerts.LowSpool
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.ui.spool.HubFailure
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/** The Running low filter of Spools. */
@OptIn(ExperimentalCoroutinesApi::class)
class SearchLowTest {
    @Before fun setUp() = Dispatchers.setMain(UnconfinedTestDispatcher())
    @After fun tearDown() = Dispatchers.resetMain()

    private var loads = 0
    private var error: Exception? = null
    private val low = listOf(
        LowSpool(7, "Prusament PLA", "PLA", "ff8800", 96.5, "Shelf A", inStock = 0, lastOne = true),
        LowSpool(9, "Polymaker PETG", "PETG", null, 140.0, null, inStock = 2, lastOne = false),
    )
    private val vm = SearchViewModel(loadLow = { loads++; error?.let { throw it }; low }) { _, _ -> emptyList() }

    @Test fun theChipLoadsTheListAndTurnsTheFilterOn() {
        vm.setLowOnly(true)
        val ui = vm.state.value
        assertTrue(ui.lowOnly)
        assertTrue(ui.lowLoaded)
        assertEquals(listOf(7, 9), ui.low.map { it.id })
        assertFalse(ui.busy)
        assertEquals(1, loads)
    }

    @Test fun aRowIsASpoolSummaryOfTheLowSpool() {
        val summary = low[0].toSummary()
        assertEquals(7, summary.id)
        assertEquals("Prusament PLA", summary.title)
        assertEquals("PLA", summary.material)
        assertEquals("Shelf A", summary.location)
        assertEquals(96.5, summary.remaining!!, 0.0)
    }

    @Test fun turningTheFilterOffReturnsToTheSearch() {
        vm.setLowOnly(true)
        vm.setLowOnly(false)
        assertFalse(vm.state.value.lowOnly)
        assertEquals("no second read", 1, loads)
    }

    @Test fun aFailureShowsTheHubNoticeAndTryAgainReadsAgain() {
        error = ApiError(0, "offline", "no")
        vm.setLowOnly(true)
        assertTrue(vm.state.value.failure is HubFailure)
        assertFalse(vm.state.value.lowLoaded)
        error = null
        vm.loadLowSpools()
        assertNull(vm.state.value.failure)
        assertTrue(vm.state.value.lowLoaded)
    }

    @Test fun withoutALowListNothingHappens() {
        val plain = SearchViewModel { _, _ -> emptyList() }
        plain.setLowOnly(true)
        assertFalse(plain.state.value.lowLoaded)
    }

    @Test fun aReconnectedHubReadsTheFailedViewAgain() {
        // RTA-X0230: the offline notice stayed until the person searched again
        var searches = 0
        var down: Exception? = ApiError(0, "offline", "no")
        val searcher = SearchViewModel { _, _ -> searches++; down?.let { throw it }; emptyList() }
        searcher.setQuery("pla")
        searcher.search()
        assertTrue(searcher.state.value.failure is HubFailure)
        val before = searches
        down = null
        searcher.reconnected()
        assertNull(searcher.state.value.failure)
        assertEquals("the failed search is asked again", before + 1, searches)
        searcher.reconnected()
        assertEquals("nothing failed, nothing is read", before + 1, searches)
    }

    @Test fun aReconnectedHubReadsTheRunningLowListWhenThatIsTheViewThatFailed() {
        error = ApiError(0, "offline", "no")
        vm.setLowOnly(true)
        error = null
        vm.reconnected()
        assertNull(vm.state.value.failure)
        assertTrue(vm.state.value.lowLoaded)
    }

    @Test fun theQuietCheckedOutReadDoesNotEndTheBusyOfARunningLowRead() {
        // RTA-X0275: one busy flag, written by three loaders
        val dispatcher = kotlinx.coroutines.test.StandardTestDispatcher()
        Dispatchers.setMain(dispatcher)
        val gate = kotlinx.coroutines.CompletableDeferred<List<LowSpool>>()
        val shared = SearchViewModel(
            loadLow = { gate.await() },
            loadChecked = { com.thompsonfabco.spoolwarden.net.SpoolsAnswer(emptyList(), listOf("checked_out"), null) },
        ) { _, _ -> emptyList() }
        shared.loadCheckedOut()
        shared.setLowOnly(true)
        dispatcher.scheduler.runCurrent()
        assertTrue("the checked-out answer arrived while the low list is still being read", shared.state.value.busy)
        gate.complete(low)
        dispatcher.scheduler.runCurrent()
        assertFalse(shared.state.value.busy)
    }
}
