package com.thompsonfabco.spoolwarden.ui.add

import com.thompsonfabco.spoolwarden.drafts.DraftStore
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.FilamentChoice
import com.thompsonfabco.spoolwarden.net.fingerprint
import com.thompsonfabco.spoolwarden.net.ipUrl
import com.thompsonfabco.spoolwarden.net.pinnedClient
import com.thompsonfabco.spoolwarden.net.serverCert
import java.io.File
import java.io.IOException
import java.util.UUID
import java.net.InetAddress
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.flow.emptyFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.boolean
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okhttp3.tls.HandshakeCertificates
import okio.Buffer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** Exercise the actual add serializer and both UI adapters without changing the existing intake fakes. */
class W01SaveReplayTest {
    @get:Rule val tmp = TemporaryFolder() // Isolated drafts that can be reopened by a new flow.

    private fun saveId(body: JsonObject): String {
        val field = requireNotNull(body["save_id"]) { "A real intake write needs a save_id" }.jsonPrimitive
        assertTrue(field.isString && field.content.isNotBlank())
        assertEquals(field.content, UUID.fromString(field.content).toString())
        return field.content
    }

    @Test fun automaticHttpRetryReplaysTheSameWriteBody() = runBlocking {
        val cert = serverCert()
        val server = MockWebServer()
        server.useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
        server.start(InetAddress.getByName("127.0.0.1"), 0)
        try {
            // An HTTP 408 with no delay exercises OkHttp's own retry path for a replayable POST.
            server.enqueue(MockResponse.Builder().code(408).addHeader("Retry-After", "0").build())
            server.enqueue(MockResponse(code = 200, body = """{"dry":false,"spool_ids":[17]}"""))
            val client = pinnedClient(cert.fingerprint())
            assertTrue(client.retryOnConnectionFailure)
            val api = Api(client, { server.ipUrl("/").toString().trimEnd('/') }, { "fixture" })
            val items = Json.parseToJsonElement("""[{"name":"PLA","count":1}]""") as JsonArray
            val id = UUID.randomUUID().toString()
            assertEquals(listOf(17), api.add(items, false, "04:11", "read-1", saveId = id).spoolIds)
            assertEquals(2, server.requestCount)
            val bodies = List(2) {
                val request = server.takeRequest()
                assertEquals("POST", request.method)
                assertEquals("/api/intake/add", request.url.encodedPath)
                requireNotNull(request.body).utf8()
            }
            assertEquals(bodies.first(), bodies.last())
            val outer = Json.parseToJsonElement(bodies.first()).jsonObject
            assertEquals(setOf("save_replay_v1"), outer.keys)
            val body = outer.getValue("save_replay_v1").jsonObject
            assertEquals(setOf("items", "dry_run", "tag", "read_id", "save_id"), body.keys)
            assertEquals("read-1", body["read_id"]!!.jsonPrimitive.content)
            assertEquals("04:11", body["tag"]!!.jsonPrimitive.content)
            assertEquals(items, body["items"])
            assertFalse(body.getValue("dry_run").jsonPrimitive.boolean)
            assertEquals(id, saveId(body))
        } finally {
            server.close()
        }
    }

    private class Capture {
        var capability: Boolean? = true // A missing flag models a Hub predating replay support.
        var legacyOnly = false // Simulate a rollback after a successful preview.
        val commits = mutableListOf<JsonObject>() // Exact outer bodies as a legacy handler would see them.
        val previews = mutableListOf<JsonObject>() // Every serialized dry run.
        val writes = mutableListOf<JsonObject>() // Writes observed before any simulated loss of the reply.
        var failure: String? = null // One-shot response fault for the next real submission.
        var atSend: ((JsonObject) -> Unit)? = null // Observe durable state at the transport boundary.

        fun api(): Api {
            val client = pinnedClient("0".repeat(64)).newBuilder().addInterceptor { chain ->
                val request = chain.request()
                var code = 200
                var answer = "{}"
                if (request.url.encodedPath == "/api/intake/add") {
                    val buffer = Buffer()
                    requireNotNull(request.body).writeTo(buffer)
                    val outer = Json.parseToJsonElement(buffer.readUtf8()).jsonObject
                    if (outer["dry_run"]?.jsonPrimitive?.boolean == true) {
                        previews += outer
                        val flag = capability?.let { ""","save_replay_v1":$it""" }.orEmpty()
                        answer = """{"dry":true,"lines":["preview"]$flag}"""
                    } else {
                        commits += outer
                        val body = outer["save_replay_v1"]?.jsonObject ?: outer
                        atSend?.invoke(body)
                        writes += body
                        val fault = if (legacyOnly && "items" !in outer) "legacy-refusal" else failure
                        failure = null
                        when (fault) {
                            "legacy-refusal" -> {
                                code = 400
                                answer = """{"error":"bad_request","message":"items required"}"""
                            }
                            "lost" -> throw IOException("reply lost after accepting the request")
                            "unavailable" -> {
                                code = 503
                                answer = """{"error":"spoolman_unreachable","message":"try again"}"""
                            }
                            else -> answer = """{"dry":false,"spool_ids":[17]}"""
                        }
                    }
                }
                Response.Builder().request(request).protocol(Protocol.HTTP_1_1).code(code)
                    .message("fixture").body(answer.toResponseBody()).build()
            }.build()
            return Api(client, { "https://fixture.invalid" }, { "fixture" }, localNetworkMissing = { false })
        }
    }

    private fun flowTest(block: suspend CoroutineScope.() -> Unit) = runBlocking {
        withTimeout(10_000) {
            try {
                block()
            } finally {
                coroutineContext.cancelChildren()
            }
        }
    }

    private fun CoroutineScope.flow(hub: Capture, draftId: String? = null): AddViewModel {
        val api = hub.api()
        val adapter = if (draftId == null) IntakeApi.of(api) else IntakeApi.of { api }
        return AddViewModel(
            api = adapter, store = DraftStore(tmp.root), taps = emptyFlow(), draftId = draftId,
            manual = draftId == null, io = Dispatchers.Unconfined, ownScope = this,
        )
    }

    private fun pick(vm: AddViewModel) {
        vm.pickFilament(FilamentChoice(3, "Elegoo", "PLA Red", "PLA", 1.24, 1000.0, 160.0, "cc0000", 210.0, 60.0, 2))
    }

    private suspend fun submit(vm: AddViewModel) {
        vm.preview()
        vm.state.first { it.stage == Stage.Preview }
        vm.confirm()
        if (vm.state.value.askAddAgain) vm.addAgain()
        vm.state.first { it.stage == Stage.Done || it.error != null }
    }

    @Test fun lostReplyReusesIdAfterReopeningTheSameDraft() = flowTest {
        val hub = Capture()
        val store = DraftStore(tmp.root)
        val draft = store.create()
        val read = Json.parseToJsonElement(
            """{"read_id":"read-1","items":[{"vendor":"SUNLU","name":"Grey","material":"PLA",
                "net":1000,"tare":213,"density":1.24,"count":1}]}""",
        ).jsonObject
        val original = draft.copy(tag = "04:11", readResult = read)
        store.update(original)
        hub.atSend = { body ->
            val saved = requireNotNull(DraftStore(tmp.root).get(draft.id)?.pendingSave)
            assertEquals(saveId(body), saved.saveId)
            assertEquals(body["items"], saved.items)
            assertEquals("04:11", saved.tag)
            assertEquals("read-1", saved.readId)
        }
        hub.failure = "lost"
        val first = flow(hub, draft.id)
        submit(first)
        assertEquals(Stage.Review, first.state.value.stage)
        // An earlier queued editor write arrives after the submission. It cannot remove the receipt.
        store.update(original)
        hub.capability = null
        val reopened = flow(hub, draft.id)
        submit(reopened)
        assertEquals(Stage.Done, reopened.state.value.stage)
        assertEquals(2, hub.previews.size)
        assertTrue(hub.previews.none { "save_id" in it || "save_replay_v1" in it })
        assertTrue(hub.commits.all { it.keys == setOf("save_replay_v1") })
        assertEquals(2, hub.writes.size)
        assertEquals("read-1", hub.writes.first()["read_id"]!!.jsonPrimitive.content)
        assertEquals("04:11", hub.writes.first()["tag"]!!.jsonPrimitive.content)
        assertEquals(saveId(hub.writes.first()), saveId(hub.writes.last()))
        assertEquals(hub.writes.first(), hub.writes.last())
    }

    @Test fun sameManualIntentSurvivesLostReplyButStartOverGetsANewId() = flowTest {
        val hub = Capture()
        val vm = flow(hub)
        pick(vm)
        hub.failure = "lost"
        submit(vm)
        assertEquals(Stage.Review, vm.state.value.stage)
        submit(vm)
        assertEquals(Stage.Done, vm.state.value.stage)
        vm.startOver()
        pick(vm)
        submit(vm)
        assertEquals(Stage.Done, vm.state.value.stage)
        assertEquals(3, hub.writes.size)
        val (lost, replay, fresh) = hub.writes
        assertFalse("read_id" in lost)
        assertEquals(saveId(lost), saveId(replay))
        assertEquals(replay["items"], fresh["items"])
        assertNotEquals(saveId(replay), saveId(fresh))
    }

    @Test fun failedDraftWriteBlocksSubmissionUntilPersistenceRecovers() = flowTest {
        val store = DraftStore(tmp.root)
        val draft = store.create(manual = true)
        val hub = Capture()
        val vm = AddViewModel(
            api = IntakeApi.of(hub.api()), store = store, draftId = draft.id, manual = true,
            taps = emptyFlow(), io = Dispatchers.Unconfined, ownScope = this, onDraftSaveError = {},
        )
        pick(vm)
        vm.preview()
        vm.state.first { it.stage == Stage.Preview }
        assertEquals(null, store.get(draft.id)?.pendingSave)
        val blocked = File(tmp.root, "${draft.id}/draft.json.tmp")
        assertTrue(blocked.mkdir())
        vm.confirm()
        vm.state.first { it.stage == Stage.Done || it.error != null }
        assertTrue(hub.writes.isEmpty())
        assertTrue(vm.state.value.error?.canRetry == true)
        assertTrue(blocked.delete())
        vm.retry()
        vm.state.first { it.stage == Stage.Done }
        saveId(hub.writes.single())
        assertEquals(null, store.get(draft.id))
    }

    @Test fun missingAndFalseCapabilitiesKeepFreshSavesLegacy() = flowTest {
        for (flag in listOf(null, false)) {
            val hub = Capture().apply { capability = flag }
            val vm = flow(hub)
            pick(vm)
            submit(vm)
            assertEquals(Stage.Done, vm.state.value.stage)
            val body = hub.commits.single()
            assertEquals(setOf("items", "dry_run"), body.keys)
            assertFalse(body.getValue("dry_run").jsonPrimitive.boolean)
        }
    }

    @Test fun rollbackBetweenPreviewAndCommitCannotCreateALegacySpool() = flowTest {
        val hub = Capture()
        val vm = flow(hub)
        pick(vm)
        vm.preview()
        vm.state.first { it.stage == Stage.Preview }
        hub.legacyOnly = true
        vm.confirm()
        vm.state.first { it.error != null || it.stage == Stage.Done }
        assertEquals(Stage.Preview, vm.state.value.stage)
        assertEquals(setOf("save_replay_v1"), hub.commits.single().keys)
        val first = hub.commits.single()
        hub.capability = false
        vm.backToCheck()
        submit(vm)
        assertEquals(listOf(first, first), hub.commits)
        assertTrue(vm.state.value.error != null)
        hub.legacyOnly = false
        hub.capability = true
        vm.backToCheck()
        submit(vm)
        assertEquals(Stage.Done, vm.state.value.stage)
        assertEquals(listOf(first, first, first), hub.commits)
    }

    @Test fun uncertainLegacySaveRequiresReconciliationBeforeRepeating() = flowTest {
        val hub = Capture().apply { capability = false; failure = "lost" }
        val vm = flow(hub)
        pick(vm)
        submit(vm)
        val draftId = requireNotNull(vm.state.value.draftId)
        val persisted = requireNotNull(DraftStore(tmp.root).get(draftId)?.pendingSave)
        assertFalse(persisted.replay)
        hub.capability = true
        vm.retry()
        vm.state.first { it.stage == Stage.Preview }
        vm.confirm()
        assertTrue(vm.state.value.askAddAgain)
        assertEquals(1, hub.commits.size)
        vm.addAgain()
        vm.state.first { it.stage == Stage.Done }
        assertEquals(2, hub.commits.size)
        assertTrue(hub.commits.all { it.keys == setOf("items", "dry_run") })
    }

    @Test fun directRetryAfterServiceFailureKeepsTheId() = flowTest {
        val hub = Capture()
        val vm = flow(hub)
        pick(vm)
        hub.failure = "unavailable"
        submit(vm)
        assertEquals(Stage.Preview, vm.state.value.stage)
        vm.retry()
        vm.state.first { it.stage == Stage.Done }
        assertEquals(1, hub.previews.size)
        assertEquals(2, hub.writes.size)
        assertEquals(saveId(hub.writes.first()), saveId(hub.writes.last()))
    }

    @Test fun changingQuantityOrTagAfterLostReplyCreatesANewIntent() = flowTest {
        val hub = Capture()
        val vm = flow(hub)
        pick(vm)
        vm.setCount(0, 2)
        hub.failure = "lost"
        submit(vm)
        vm.setCount(0, 1)
        hub.failure = "lost"
        submit(vm)
        vm.onTag("04:22")
        submit(vm)
        assertEquals(Stage.Done, vm.state.value.stage)
        assertEquals(3, hub.writes.size)
        val (original, edited, tagged) = hub.writes
        assertNotEquals(original["items"], edited["items"])
        assertEquals(edited["items"], tagged["items"])
        assertEquals("04:22", tagged["tag"]!!.jsonPrimitive.content)
        assertEquals(3, hub.writes.map(::saveId).distinct().size)
    }
}
