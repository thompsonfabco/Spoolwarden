package com.thompsonfabco.spoolwarden.net

import com.thompsonfabco.spoolwarden.alerts.FakeHub
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

/** The inventory calls of plan 5.2 against a fake 0.8.0 Hub, and the same calls against a 0.7.7-shaped Hub (no such routes). */
class ApiInventoryTest {
    private val hub = FakeHub() // the last Hub answer, kept while a newer read fails
    private val api = hub.api() // the client under test

    private fun body(i: Int): JsonObject {
        val buffer = okio.Buffer()
        hub.requests[i].body!!.writeTo(buffer)
        return Json.parseToJsonElement(buffer.readUtf8()).jsonObject
    }

    /** What a 0.7.7 Hub answers for a path it does not serve: 404 `not_found` with the bare message "Not Found". */
    private val oldHub: (okhttp3.Request) -> Pair<Int, String> = { _ -> 404 to """{"error": "not_found", "message": "Not Found"}""" }

    @Test fun stateIsReadWithEveryPart() = runBlocking {
        hub.handler = { _ -> 200 to STATE }
        val s = api.inventoryState()!!
        assertEquals("/api/inventory/state", hub.requests[0].url.encodedPath)
        assertFalse(s.empty)
        assertEquals(ImportCounts(3, 12, 40), s.report!!.counts)
        assertEquals("managed", s.report!!.kind)
        assertEquals(2, s.report!!.flagged) // one weightless spool, one shared tag group
        assertEquals(listOf("API imports cannot see deleted ids"), s.report!!.notes)
        assertEquals(listOf(PendingPrinter("p-1", "Voron", "192.168.1.9", "moonraker")), s.printersPending)
        assertEquals(OldData("inventory.db.aside-2026-12-01", "store", "2026-12-01", 4096), s.oldData.single())
        assertEquals("spoolman_config", s.failClosed!!.case)
        assertEquals("sudo spoolwarden modules apply", s.failClosed!!.fix)
        assertTrue(s.listener!!.armed)
        assertEquals("#inventory/import", s.console.hash(ConsoleScreens.IMPORT))
    }

    @Test fun anEmptyHubAndItsDemoFlagAreRead() = runBlocking {
        hub.handler = { _ -> 200 to """{"empty": true, "demo": false, "report": null, "printers_pending": [], "old_data": [],
            "fail_closed": null, "listener": null, "console": {"screens": {}}}""" }
        val s = api.inventoryState()!!
        assertTrue(s.empty)
        assertNull(s.report)
        assertNull(s.failClosed)
        assertNull(s.listener)
        assertTrue(s.printersPending.isEmpty())
    }

    @Test fun anOldHubHasNoStateAndTheScreenIsHiddenNotCrashed() = runBlocking {
        hub.handler = oldHub
        assertNull(api.inventoryState())
        assertNull(api.inventoryFields("spool"))
        assertNull(api.inventoryCurrency())
    }

    @Test fun otherReadFailuresAreStillThrown() {
        hub.handler = { _ -> 503 to """{"error": "spoolman_unreachable", "message": "down"}""" }
        assertEquals("spoolman_unreachable", assertThrows(ApiError::class.java) { runBlocking { api.inventoryState() } }.code)
    }

    @Test fun fieldReadsDistinguishMissingRoutesEmptyListsAndUnreadableReplies() = runBlocking {
        for (status in listOf(404, 405)) {
            hub.handler = { status to "{}" }
            assertNull(api.inventoryFields("vendor"))
        }
        for (reply in listOf("[]", """{"fields":[]}""")) {
            hub.handler = { 200 to reply }
            assertEquals(emptyList<FieldDef>(), api.inventoryFields("vendor"))
        }
        for (reply in listOf("{}", """{"fields":false}""", """{"key":"one"}""")) {
            hub.handler = { 200 to reply }
            val error = assertThrows(ApiError::class.java) { runBlocking { api.inventoryFields("vendor") } }
            assertEquals(200, error.status)
            assertEquals(ApiError.BAD_RESPONSE, error.code)
            assertTrue(error.notFromHub)
        }
        assertEquals(7, hub.requests.size)
        assertTrue(hub.requests.all { it.method == "GET" })
    }

    @Test fun malformedReadAfterAcknowledgedSaveKeepsTheSavedWarning() = runBlocking {
        val result = saveWithFailedRefresh("tok-123", "tok-123", 200 to """{"unexpected":true}""")
        assertSaveAndRefresh("tok-123", "tok-123")
        assertEquals(InventoryResult.SavedRefreshFailed, result)
    }

    @Test fun fieldsAreReadInOrderAndSavedByKey() = runBlocking {
        hub.handler = { _ -> 200 to """[{"key": "b", "name": "B", "order": 2, "field_type": "text"},
            {"key": "a", "name": "A", "order": 1, "field_type": "integer", "unit": "g", "choices": ["x"], "multi_choice": true},
            {"name": "no key"}]""" }
        val list = api.inventoryFields("filament")!!
        assertEquals("/api/inventory/fields/filament", hub.requests[0].url.encodedPath)
        assertEquals(listOf("a", "b"), list.map { it.key })
        assertEquals("g", list[0].unit)
        assertTrue(list[0].multiChoice)
        val (result, now) = api.saveInventoryField("spool", "dryer", FieldChange("Dryer", order = 3, fieldType = "choice", choices = listOf("a", "b")))
        assertEquals(InventoryResult.Done, result)
        assertEquals("POST", hub.requests[1].method)
        assertEquals("/api/inventory/fields/spool/dryer", hub.requests[1].url.encodedPath)
        assertEquals("Dryer", body(1)["name"]!!.jsonPrimitive.content)
        assertEquals("3", body(1)["order"]!!.jsonPrimitive.content)
        assertEquals("choice", body(1)["field_type"]!!.jsonPrimitive.content)
        assertEquals(listOf("a", "b"), body(1)["choices"]!!.jsonArray.map { it.jsonPrimitive.content })
        assertEquals(2, now.size)
    }

    @Test fun aMoveSendsTheNumberAlone() = runBlocking {
        hub.handler = { _ -> 200 to "[]" }
        api.saveInventoryField("spool", "dryer", FieldChange(order = 2))
        assertEquals("""{"order":2}""", body(0).toString())
    }

    @Test fun aRenameSendsNoTypeAndNoChoices() = runBlocking {
        hub.handler = { _ -> 200 to "[]" }
        api.saveInventoryField("spool", "dryer", FieldChange("Dryer 2"))
        assertEquals(setOf("name"), body(0).keys)
    }

    @Test fun aReplyThatIsOneFieldMakesTheAppReadTheListAgain() = runBlocking {
        hub.handler = { r ->
            if (r.method == "POST") 200 to """{"key": "dryer", "name": "Dryer", "order": 1, "field_type": "text"}"""
            else 200 to """[{"key": "dryer", "name": "Dryer", "order": 1, "field_type": "text"}]"""
        }
        val (result, now) = api.saveInventoryField("spool", "dryer", FieldChange("Dryer", fieldType = "text"))
        assertEquals(InventoryResult.Done, result)
        assertEquals(listOf("dryer"), now.map { it.key })
        assertEquals(listOf("POST", "GET"), hub.requests.map { it.method })
    }

    private suspend fun saveWithFailedRefresh(writeToken: String, readToken: String, failure: Pair<Int, String>): InventoryResult {
        var token = writeToken
        val changing = Api(api.client, { "https://hub.test:8443" }, { token }, localNetworkMissing = { false })
        hub.handler = { r ->
            if (r.method == "POST") {
                token = readToken
                200 to """{"key":"dryer","name":"Dryer","order":1,"field_type":"text"}"""
            } else failure
        }
        return changing.saveInventoryField("spool", "dryer", FieldChange("Dryer", fieldType = "text")).first
    }

    private fun assertSaveAndRefresh(writeToken: String, readToken: String) {
        assertEquals(listOf("POST", "GET"), hub.requests.map { it.method })
        assertEquals("/api/inventory/fields/spool/dryer", hub.requests[0].url.encodedPath)
        assertEquals("/api/inventory/fields/spool", hub.requests[1].url.encodedPath)
        assertEquals("Bearer $writeToken", hub.requests[0].header("Authorization"))
        assertEquals("Bearer $readToken", hub.requests[1].header("Authorization"))
    }

    @Test fun pairedSaveSurvivesForbiddenSignedInRefresh() = runBlocking {
        val result = saveWithFailedRefresh("tok-123", "fks_inventory", 403 to """{"error":"forbidden"}""")
        assertSaveAndRefresh("tok-123", "fks_inventory")
        assertEquals(InventoryResult.SavedRefreshFailed, result)
    }

    @Test fun signedInSaveSurvivesForbiddenPairedRefresh() = runBlocking {
        val result = saveWithFailedRefresh("fks_inventory", "tok-123", 403 to """{"error":"forbidden"}""")
        assertSaveAndRefresh("fks_inventory", "tok-123")
        assertEquals(InventoryResult.SavedRefreshFailed, result)
    }

    /** The field is stored, so only the list is reported missing; the client's own watcher tells the session of the 401. */
    @Test fun aSaveSurvivesARefusedSessionInTheReadAfterIt() = runBlocking {
        for (code in listOf("session_expired", "unauthorized")) {
            hub.requests.clear()
            val result = saveWithFailedRefresh("tok-123", "fks_inventory", 401 to """{"error":"$code"}""")
            assertSaveAndRefresh("tok-123", "fks_inventory")
            assertEquals(InventoryResult.SavedRefreshFailed, result)
        }
    }

    @Test fun aSaveSurvivesAChangedCertificateInTheReadAfterIt() = runBlocking {
        hub.handler = { r ->
            if (r.method != "POST") throw FingerprintMismatch("aa", "bb")
            200 to """{"key":"dryer","name":"Dryer","order":1,"field_type":"text"}"""
        }
        assertEquals(InventoryResult.SavedRefreshFailed, api.saveInventoryField("spool", "dryer", FieldChange("Dryer")).first)
        assertEquals(listOf("POST", "GET"), hub.requests.map { it.method })
    }

    @Test fun aSaveThatIsItselfRefusedStillFails() {
        hub.handler = { _ -> 401 to """{"error":"session_expired"}""" }
        assertEquals(401, assertThrows(ApiError::class.java) { runBlocking { api.saveInventoryField("spool", "dryer", FieldChange("Dryer")) } }.status)
        hub.handler = { _ -> throw FingerprintMismatch("aa", "bb") }
        assertThrows(FingerprintMismatch::class.java) { runBlocking { api.saveInventoryField("spool", "dryer", FieldChange("Dryer")) } }
        assertEquals(listOf("POST", "POST"), hub.requests.map { it.method })
    }

    @Test fun aTypeChangeIsTheHubsRefusalWithItsWords() = runBlocking {
        hub.handler = { _ -> 400 to """{"error": "bad_field", "message": "A field's type cannot change."}""" }
        val (result, _) = api.saveInventoryField("spool", "dryer", FieldChange("Dryer"))
        assertEquals(InventoryResult.Refused("bad_field", "A field's type cannot change."), result)
    }

    @Test fun currencyIsReadAndSaved() = runBlocking {
        hub.handler = { _ -> 200 to """{"currency": "EUR"}""" }
        assertEquals("EUR", api.inventoryCurrency())
        assertEquals(InventoryResult.Done, api.setInventoryCurrency("USD"))
        assertEquals("PUT", hub.requests[1].method)
        assertEquals("USD", body(1)["currency"]!!.jsonPrimitive.content)
        hub.handler = { _ -> 400 to """{"error": "bad_currency", "message": "Not a currency code."}""" }
        assertEquals(InventoryResult.Refused("bad_currency", "Not a currency code."), api.setInventoryCurrency("zz"))
    }

    @Test fun vendorEditPatchesTheVendor() = runBlocking {
        hub.handler = { _ -> 200 to """{"id": 4, "name": "Prusa"}""" }
        assertEquals(InventoryResult.Done, api.editVendor(4, buildJsonObject { put("name", "Prusa") }))
        assertEquals("PATCH", hub.requests[0].method)
        assertEquals("/api/vendors/4", hub.requests[0].url.encodedPath)
        hub.handler = { _ -> 404 to """{"error": "not_found", "message": "No such vendor."}""" }
        assertEquals(InventoryResult.Refused("not_found", "No such vendor."), api.editVendor(9, JsonObject(emptyMap())))
    }

    @Test fun deleteTakes204AsDoneAndInUseWithItsCount() = runBlocking {
        hub.handler = { _ -> 204 to "" }
        assertEquals(InventoryResult.Done, api.deleteFilament(5))
        assertEquals("DELETE", hub.requests[0].method)
        assertEquals("/api/filaments/5", hub.requests[0].url.encodedPath)
        assertEquals(InventoryResult.Done, api.deleteVendor(6))
        assertEquals("/api/vendors/6", hub.requests[1].url.encodedPath)
        hub.handler = { _ -> 409 to """{"error": "in_use", "message": "Still used.", "used_by": 3}""" }
        assertEquals(InventoryResult.InUse(3), api.deleteVendor(6))
        hub.handler = { _ -> 409 to """{"error": "in_use", "message": "Still used."}""" }
        assertEquals(InventoryResult.InUse(null), api.deleteFilament(5))
    }

    @Test fun anOldHubAnswersWritesWithMissingNeverACrash() = runBlocking {
        hub.handler = oldHub
        assertEquals(InventoryResult.Missing, api.deleteFilament(1))
        assertEquals(InventoryResult.Missing, api.deleteVendor(1))
        assertEquals(InventoryResult.Missing, api.editVendor(1, JsonObject(emptyMap())))
        assertEquals(InventoryResult.Missing, api.setInventoryCurrency("EUR"))
        assertEquals(InventoryResult.Missing, api.startDemo())
        assertEquals(InventoryResult.Missing, api.saveInventoryField("spool", "k", FieldChange("n", fieldType = "text")).first)
    }

    @Test fun aHubWithTheStateRouteButNotAWriteRouteGivesMissingNotARawNotFound() = runBlocking {
        hub.handler = { r -> if (r.method == "GET") 200 to "{}" else 404 to """{"error": "not_found", "message": "Not Found"}""" }
        assertEquals(InventoryResult.Missing, api.deleteVendor(1))
        // but a real "no such vendor" from a Hub that has the route is the Hub's own refusal
        hub.handler = { _ -> 404 to """{"error": "not_found", "message": "No such vendor."}""" }
        assertEquals(InventoryResult.Refused("not_found", "No such vendor."), api.deleteVendor(1))
    }

    @Test fun aDeviceTokenGets403OnTheAdminOnlyWritesAndTheAppHandsOff() = runBlocking {
        hub.handler = { _ -> 403 to """{"error": "forbidden", "message": "Admin only."}""" }
        assertEquals(InventoryResult.AdminOnly, api.saveInventoryField("spool", "k", FieldChange("n", fieldType = "text")).first)
        assertEquals(InventoryResult.AdminOnly, api.setInventoryCurrency("EUR"))
        assertEquals(InventoryResult.AdminOnly, api.deleteFilament(1))
        assertEquals(InventoryResult.AdminOnly, api.deleteVendor(1))
        assertEquals(InventoryResult.AdminOnly, api.startDemo())
    }

    @Test fun signedInForbiddenMeansPermissionDeniedOnAdminWrites() = runBlocking {
        val signedIn = hub.api(token = "fks_inventory")
        hub.handler = { _ -> 403 to """{"error":"forbidden","message":"Admin only."}""" }
        val field = signedIn.saveInventoryField("spool", "k", FieldChange("n", fieldType = "text"))
        assertEquals(InventoryResult.PermissionDenied, field.first)
        assertEquals(InventoryResult.PermissionDenied, signedIn.setInventoryCurrency("EUR"))
        assertEquals(InventoryResult.PermissionDenied, signedIn.deleteFilament(1))
        assertEquals(InventoryResult.PermissionDenied, signedIn.deleteVendor(1))
        assertEquals(InventoryResult.PermissionDenied, signedIn.startDemo())
        assertTrue(hub.requests.all { it.header("Authorization") == "Bearer fks_inventory" })
    }

    @Test fun forbiddenUsesTheTokenSentEvenIfTheSessionEndsDuringTheRequest() = runBlocking {
        var token = "fks_inventory"
        val changing = Api(api.client, { "https://hub.test:8443" }, { token }, localNetworkMissing = { false })
        hub.handler = { _ ->
            token = "tok-123"
            403 to """{"error":"forbidden"}"""
        }
        assertEquals(InventoryResult.PermissionDenied, changing.deleteVendor(1))
        assertEquals("Bearer fks_inventory", hub.requests.single().header("Authorization"))
        assertEquals(InventoryResult.AdminOnly, changing.deleteVendor(1))
    }

    @Test fun stepUpCodesWithoutMessagesTakePrecedenceForBothKindsOfCaller() = runBlocking {
        for (caller in listOf(hub.api(token = "fks_inventory"), api)) {
            hub.handler = { _ -> 403 to """{"error":"step_up_required"}""" }
            assertEquals(InventoryResult.StepUp, caller.setInventoryCurrency("EUR"))
            hub.handler = { _ -> 403 to """{"error":"forbidden","code":"step_up_unavailable"}""" }
            assertEquals(InventoryResult.StepUpUnavailable, caller.deleteFilament(1))
        }
    }

    @Test fun stepUpWithIdentityProviderOptionRequestsSignInAgain() = runBlocking {
        hub.handler = { _ -> 403 to """{"error":"step_up_required","options":["reauthenticate_at_idp"]}""" }
        val result = hub.api(token = "fks_inventory").setInventoryCurrency("EUR")
        assertEquals(InventoryResult.Reauthenticate, result)
    }

    @Test fun signedInWritesPreserveExpiryInUseAndMissingRoutes() {
        val signedIn = hub.api(token = "fks_inventory")
        hub.handler = { _ -> 401 to """{"error":"session_expired"}""" }
        val expired = assertThrows(ApiError::class.java) { runBlocking { signedIn.deleteVendor(1) } }
        assertEquals(401, expired.status)
        assertEquals("session_expired", expired.code)
        assertEquals("fks_inventory", expired.sentToken)
        runBlocking {
            hub.handler = { _ -> 409 to """{"error":"in_use","used_by":3}""" }
            assertEquals(InventoryResult.InUse(3), signedIn.deleteVendor(1))
            hub.handler = oldHub
            assertEquals(InventoryResult.Missing, signedIn.deleteVendor(1))
        }
    }


    @Test fun aVendorEditOr401IsNotAHandOff() {
        hub.handler = { _ -> 403 to """{"error": "forbidden", "message": "No."}""" }
        assertEquals(403, assertThrows(ApiError::class.java) { runBlocking { api.editVendor(1, JsonObject(emptyMap())) } }.status)
        hub.handler = { _ -> 401 to """{"error": "unauthorized", "message": "Pair again."}""" }
        assertEquals(401, assertThrows(ApiError::class.java) { runBlocking { api.deleteVendor(1) } }.status)
        assertEquals(401, assertThrows(ApiError::class.java) { runBlocking { api.startDemo() } }.status)
    }

    @Test fun offlineIsThrownNotHidden() {
        hub.handler = { _ -> throw java.io.IOException("no route") }
        val e = assertThrows(ApiError::class.java) { runBlocking { api.deleteVendor(1) } }
        assertEquals(0, e.status)
    }

    @Test fun aHubThatAnswersDemoFalseDidNotStartIt() = runBlocking {
        hub.handler = { _ -> 200 to """{"demo": false}""" }
        assertEquals(InventoryResult.NotStarted, api.startDemo())
    }

    @Test fun sampleDataStartsWithAPostAndTheHubRefusesRealData() = runBlocking {
        hub.handler = { _ -> 200 to """{"demo": true}""" }
        assertEquals(InventoryResult.Done, api.startDemo())
        assertEquals("POST", hub.requests[0].method)
        assertEquals("/api/demo/start", hub.requests[0].url.encodedPath)
        hub.handler = { _ -> 409 to """{"error": "not_empty", "message": "This Hub has real data."}""" }
        assertEquals(InventoryResult.Refused("not_empty", "This Hub has real data."), api.startDemo())
    }

    private companion object {
        // STATE: a 0.8.0 state answer with every part
        const val STATE = """{
          "empty": false, "demo": false,
          "report": {"kind": "managed", "finished": "2026-12-01T10:00:00+00:00", "counts": {"vendors": 3, "filaments": 12, "spools": 40},
                     "difference": null, "anomalies": {"null_initial_weight": [4], "used_over_initial": [], "shared_nfc": [[7, 8]]},
                     "printers": [], "printers_pending": [], "notes": ["API imports cannot see deleted ids"]},
          "printers_pending": [{"printer_id": "p-1", "name": "Voron", "server": "192.168.1.9", "reason": "moonraker"}],
          "old_data": [{"name": "inventory.db.aside-2026-12-01", "kind": "store", "date": "2026-12-01", "size": 4096}],
          "fail_closed": {"case": "spoolman_config", "text": "Settings still name Spoolman.", "fix": "sudo spoolwarden modules apply"},
          "listener": {"on": true, "armed": true, "port_holder": null, "printer_edits": false},
          "console": {"screens": {"import": "#inventory/import", "report": "#inventory/report"}}
        }"""
    }
}
