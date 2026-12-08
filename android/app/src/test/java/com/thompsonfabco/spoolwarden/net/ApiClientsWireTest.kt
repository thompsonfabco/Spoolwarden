package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** The read-only client list as the Hub sends it (`GET api/inventory/api-clients`) and how the app reads it. */
class ApiClientsWireTest {
    private fun read(text: String) = InventoryWire.apiClients(Json.parseToJsonElement(text))

    @Test fun theListReadsNameAndRoleAndTheCountAndTheConsoleScreen() {
        val list = read(
            """{"clients":[{"name":"Farm tool","role":"read"},{"name":"","role":"read-write"}],"count":2,"console_path":"#inventory/api-clients"}""",
        )
        assertEquals(listOf(ApiClient("Farm tool", "read"), ApiClient("", "read-write")), list.clients)
        assertEquals(2, list.count)
        assertEquals("#inventory/api-clients", list.consolePath)
        assertEquals("#inventory/api-clients", list.console().hash(ConsoleScreens.API_CLIENTS))
    }

    @Test fun anAddressInAnEntryIsNotKept() {
        val list = read("""{"clients":[{"address":"192.168.1.40","name":"x","role":"read"}],"count":1}""")
        assertEquals(listOf(ApiClient("x", "read")), list.clients)
    }

    @Test fun anEntryWithAnUnknownOrMissingRoleIsDropped() {
        val list = read("""{"clients":[{"name":"a","role":"admin"},{"name":"b"},{"name":"c","role":"read"}],"count":3}""")
        assertEquals(listOf(ApiClient("c", "read")), list.clients)
        assertEquals(3, list.count)
    }

    @Test fun theCountFallsBackToTheEntriesWhenTheHubSendsNone() {
        assertEquals(1, read("""{"clients":[{"name":"a","role":"read"}]}""").count)
    }

    @Test fun anEmptyOrOddAnswerReadsAsAnEmptyListWithNoConsoleScreen() {
        for (text in listOf("""{"clients":[]}""", "{}", "[]", """{"clients":"no"}""")) {
            val list = read(text)
            assertTrue(text, list.clients.isEmpty())
            assertEquals(ConsoleScreens.NONE, list.console())
        }
    }
}
