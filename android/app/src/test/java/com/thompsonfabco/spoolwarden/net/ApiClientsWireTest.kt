package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** The read-only client list as the Hub sends it (`GET api/inventory/api-clients`) and how the app reads it. */
class ApiClientsWireTest {
    private fun read(text: String) = InventoryWire.apiClients(Json.parseToJsonElement(text))

    @Test fun theListReadsNameAddressAndRoleAndTheConsoleScreen() {
        val list = read(
            """{"clients":[{"address":"192.168.1.40","name":"Farm tool","role":"read"},
               {"address":"192.168.1.41","name":"","role":"read-write"}],"console_path":"#inventory/api-clients"}""",
        )
        assertEquals(
            listOf(ApiClient("192.168.1.40", "Farm tool", "read"), ApiClient("192.168.1.41", "", "read-write")),
            list.clients,
        )
        assertEquals("#inventory/api-clients", list.consolePath)
        assertEquals("#inventory/api-clients", list.console().hash(ConsoleScreens.API_CLIENTS))
    }

    @Test fun anEntryWithoutAnAddressIsDropped() {
        val list = read("""{"clients":[{"name":"x","role":"read"},{"address":" ","role":"read"},{"address":"10.0.0.2","role":"read"}]}""")
        assertEquals(listOf(ApiClient("10.0.0.2", "", "read")), list.clients)
    }

    @Test fun anEmptyOrOddAnswerReadsAsAnEmptyListWithNoConsoleScreen() {
        for (text in listOf("""{"clients":[]}""", "{}", "[]", """{"clients":"no"}""")) {
            val list = read(text)
            assertTrue(text, list.clients.isEmpty())
            assertEquals(ConsoleScreens.NONE, list.console())
        }
    }
}
