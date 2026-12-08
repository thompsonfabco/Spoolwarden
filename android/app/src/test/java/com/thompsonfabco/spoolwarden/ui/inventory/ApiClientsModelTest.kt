package com.thompsonfabco.spoolwarden.ui.inventory

import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.ApiClient
import com.thompsonfabco.spoolwarden.net.ApiClientList
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ConsoleScreens
import com.thompsonfabco.spoolwarden.net.HubAnswer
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

/** The client list screen's model and hand-off: read-only, a Hub without the route hides it, the off-home text names the console. */
@OptIn(ExperimentalCoroutinesApi::class)
class ApiClientsModelTest {
    @Before fun setUp() = Dispatchers.setMain(UnconfinedTestDispatcher())
    @After fun tearDown() = Dispatchers.resetMain()

    private val list = ApiClientList(listOf(ApiClient("192.168.1.40", "Farm tool", "read")), "#inventory/api-clients") // a Hub with one client

    private fun hubOf(page: String?) = HubAnswer(
        name = "Workshop", version = "0.8.0", newest = null, updateAvailable = false, checks = emptyList(), gettingStarted = null,
        features = emptyList(), catalog = null, backup = null, reader = null, devices = emptyList(), recordsKept = null,
        hubPage = page, console = ConsoleScreens.NONE,
    )

    @Test fun theListIsReadOnceAndKept() {
        val vm = ApiClientsViewModel { list }
        vm.refresh()
        val ui = vm.state.value
        assertEquals(list, ui.list)
        assertTrue(ui.loaded)
        assertFalse(ui.missing || ui.failed || ui.loading)
    }

    @Test fun aHubWithoutTheRouteIsMissingNotFailed() {
        val vm = ApiClientsViewModel { null }
        vm.refresh()
        assertTrue(vm.state.value.missing)
        assertFalse(vm.state.value.failed)
        assertNull(vm.state.value.list)
    }

    @Test fun aFailedReadKeepsTheLastListAndSaysSo() {
        var fail = false
        val vm = ApiClientsViewModel { if (fail) throw ApiError(500, "boom", "The Hub hit an error.") else list }
        vm.refresh()
        fail = true
        vm.refresh()
        assertTrue(vm.state.value.failed)
        assertEquals(list, vm.state.value.list)
        assertEquals("The Hub hit an error.", vm.state.value.message)
    }

    @Test fun onTheHomeNetworkTheHandOffOpensTheConsoleScreenTheHubNames() {
        assertEquals(
            HandOff.Open("https://hub.local/setup/#inventory/api-clients"),
            apiClientsHandOff(list, hubOf("https://hub.local/setup/"), "https://192.168.1.2:8710/setup/"),
        )
    }

    @Test fun offTheHomeNetworkTheHandOffNamesTheConsoleAddress() {
        assertEquals(
            HandOff.OffHome("https://192.168.1.2:8710/setup/"),
            apiClientsHandOff(list, hubOf(null), "https://192.168.1.2:8710/setup/"),
        )
        assertEquals(HandOff.OffHome("Workshop"), apiClientsHandOff(list, hubOf(null), null))
    }

    @Test fun aHubThatNamesNoConsoleScreenShowsNoHandOff() {
        assertEquals(HandOff.Hidden, apiClientsHandOff(list.copy(consolePath = null), hubOf("https://hub.local/setup/"), null))
    }

    @Test fun rolesHaveTheirOwnWordsAndAnUnknownRoleIsShownAsGiven() {
        assertEquals(R.string.inventory_api_role_read, apiRoleText("read"))
        assertEquals(R.string.inventory_api_role_read_write, apiRoleText("read-write"))
        assertNull(apiRoleText("admin"))
    }
}
