package com.thompsonfabco.spoolwarden.ui.search

import com.thompsonfabco.spoolwarden.EXPORT_SPOOLS_SET
import com.thompsonfabco.spoolwarden.alerts.FakeHub
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.ui.history.csvFileName
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/** 5.2 parity: no "Open Spoolman"; the CSV set is `inventory-spools`, with `spoolman-spools` asked of an older Hub. */
class SearchInventoryCsvTest {
    private val hub = FakeHub() // the last Hub answer, kept while a newer read fails
    private val api = hub.api() // the client under test

    @Test fun theSetAndTheFileNameAreInventorySpools() {
        assertEquals("inventory-spools", EXPORT_SPOOLS_SET)
        assertEquals("inventory-spools.csv", csvFileName(EXPORT_SPOOLS_SET, null))
    }

    @Test fun aNewHubAnswersTheNewSetAndNothingElseIsAsked() = runBlocking {
        val dir = java.nio.file.Files.createTempDirectory("inv").toFile()
        hub.handler = { _ -> 200 to "id,name\n1,PLA\n" }
        api.exportCsv(EXPORT_SPOOLS_SET, File(dir, "a.csv"))
        assertEquals(listOf("/api/export/inventory-spools.csv"), hub.requests.map { it.url.encodedPath })
        assertTrue(dir.deleteRecursively())
    }

    @Test fun anOlderHubIsAskedForTheOldNameAfterItsNotFound() = runBlocking {
        val dir = java.nio.file.Files.createTempDirectory("inv").toFile()
        hub.handler = { r ->
            if (r.url.encodedPath.endsWith("inventory-spools.csv")) 404 to """{"detail": "Not Found"}""" else 200 to "id\n7\n"
        }
        val to = File(dir, "a.csv")
        api.exportCsv(EXPORT_SPOOLS_SET, to)
        assertEquals(
            listOf("/api/export/inventory-spools.csv", "/api/export/spoolman-spools.csv"), hub.requests.map { it.url.encodedPath },
        )
        assertEquals("id\n7\n", to.readText())
        assertTrue(dir.deleteRecursively())
    }

    @Test fun otherSetsAndOtherFailuresAreNotRetried() {
        val dir = java.nio.file.Files.createTempDirectory("inv").toFile()
        hub.handler = { _ -> 404 to """{"error": "not_found"}""" }
        assertThrows(ApiError::class.java) { runBlocking { api.exportCsv("recent", File(dir, "r.csv")) } }
        assertEquals(1, hub.requests.size)
        hub.handler = { _ -> 503 to """{"error": "spoolman_unreachable", "message": "down"}""" }
        val e = assertThrows(ApiError::class.java) { runBlocking { api.exportCsv(EXPORT_SPOOLS_SET, File(dir, "r.csv")) } }
        assertEquals("spoolman_unreachable", e.code) // the 0.8.x wire code is still read
        assertEquals(2, hub.requests.size)
        assertTrue(dir.deleteRecursively())
    }

    @Test fun onlyWebAddressesAreLinks() {
        assertEquals("https://hub.local/setup/", webLink(" https://hub.local/setup/ "))
        assertNull(webLink("file:///etc/passwd"))
        assertNull(webLink("javascript:alert(1)"))
        assertNull(webLink(null))
    }
}
