package com.thompsonfabco.spoolwarden.net

import com.thompsonfabco.spoolwarden.alerts.FakeHub
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class VendorListsTest {
    @Test fun editorRequiresTheNamedArrayAndDecodableRows() {
        for (key in listOf("vendors", "filaments")) {
            val hub = FakeHub()
            val api = hub.api()
            val replies = listOf(
                "{}", "[]", "null", "{", """{"$key":null}""", """{"$key":false}""",
                """{"$key":{}}""", """{"$key":[{"id":1,"name":"First"},null]}""",
            )
            for (body in replies) {
                hub.handler = { 200 to body }
                val failure = assertThrows(ApiError::class.java) {
                    runBlocking {
                        if (key == "vendors") api.inventoryVendors() else api.inventoryFilaments()
                    }
                }
                assertEquals(200, failure.status)
                assertEquals(ApiError.BAD_RESPONSE, failure.code)
                assertTrue(failure.notFromHub)
            }
            assertEquals(List(replies.size) { "GET /api/$key" }, hub.requests.map { "${it.method} ${it.url.encodedPath}" })
        }
    }

    @Test fun emptyListsAreValidAndSharedReadersKeepTheirFallback() = runBlocking {
        val hub = FakeHub { req ->
            val key = req.url.encodedPath.removePrefix("/api/")
            200 to """{"$key":[]}"""
        }
        val api = hub.api()
        assertTrue(api.inventoryVendors().isEmpty())
        assertTrue(api.inventoryFilaments().isEmpty())
        hub.handler = { 200 to "{}" }
        assertTrue(api.vendors().isEmpty())
        assertTrue(api.filaments("").isEmpty())
    }
}
