package com.thompsonfabco.spoolwarden.ui.add

import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.drafts.Draft
import com.thompsonfabco.spoolwarden.drafts.DraftStore
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.FilamentChoice
import com.thompsonfabco.spoolwarden.net.pinnedClient
import java.io.File
import java.io.IOException
import java.util.UUID
import kotlin.coroutines.CoroutineContext
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.flow.emptyFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.boolean
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** An add with an id: kept with its draft before it is sent, sent again unchanged, and ended by the Hub's word only. */
class SaveOnceTest {
    @get:Rule val tmp = TemporaryFolder() // the drafts, which a new flow opens again as after a restart of the app

    /** A Hub behind the real client: it keeps every body as text and gives the [given] answers to the saves in order. */
    private class Hub(vararg given: Pair<Int, String>?) {
        val answers = ArrayDeque(given.toList()) // null: the request arrives and the answer is lost; none left: saved
        var keyed: Boolean? = true // what the preview says of save ids; null: an older Hub
        val saves = mutableListOf<String>() // the bodies of the real adds
        var atSend: () -> Unit = {} // looks at the phone while the save is on its way

        val api = Api( // the client of the app, answered by this fake
            pinnedClient("0".repeat(64)).newBuilder().addInterceptor { chain ->
                val request = chain.request()
                var answer = 200 to "{}"
                if (request.url.encodedPath == "/api/intake/add") {
                    val text = Buffer().also { request.body!!.writeTo(it) }.readUtf8()
                    if (Json.parseToJsonElement(text).jsonObject["dry_run"]?.jsonPrimitive?.boolean == true) {
                        val offer = keyed?.let { ""","save_replay_v1":$it,"save_sender":"me"""" }.orEmpty()
                        answer = 200 to """{"dry":true,"lines":["preview"]$offer}"""
                    } else {
                        saves += text
                        atSend()
                        answer = if (answers.isEmpty()) SAVED else answers.removeFirst() ?: throw IOException("lost")
                    }
                }
                Response.Builder().request(request).protocol(Protocol.HTTP_1_1).code(answer.first)
                    .message("fixture").body(answer.second.toResponseBody()).build()
            }.build(),
            { "https://fixture.invalid" }, { "fixture" }, localNetworkMissing = { false },
        )
    }

    private fun refused(status: Int, state: String?, code: String = "refused") =
        status to """{"error":"$code","message":"The Hub's words"${state?.let { ""","save_state":"$it"""" }.orEmpty()}}"""

    private fun inner(text: String): JsonObject {
        val outer = Json.parseToJsonElement(text).jsonObject
        assertEquals(setOf("save_replay_v1"), outer.keys) // an older Hub finds nothing to add
        return outer.getValue("save_replay_v1").jsonObject
    }

    private fun id(text: String) = inner(text).getValue("save_id").jsonPrimitive.content.also { UUID.fromString(it) }

    private fun flowTest(block: suspend CoroutineScope.() -> Unit) = runBlocking {
        withTimeout(WAIT_MS) {
            try {
                block()
            } finally {
                coroutineContext.cancelChildren()
            }
        }
    }

    private fun CoroutineScope.flow(hub: Hub, draftId: String? = null, io: CoroutineDispatcher = Dispatchers.Unconfined) = AddViewModel(
        api = IntakeApi.of(hub.api), store = DraftStore(tmp.root), taps = emptyFlow(), draftId = draftId, manual = true,
        io = io, ownScope = this, onDraftSaveError = {},
    )

    private fun AddViewModel.pick() =
        pickFilament(FilamentChoice(3, "Elegoo", "PLA Red", "PLA", 1.24, 1000.0, 160.0, "cc0000", 210.0, 60.0, 2))

    private suspend fun AddViewModel.send() {
        if (state.value.stage == Stage.Review) preview()
        state.first { it.stage == Stage.Preview }
        dismissError()
        confirm()
        if (state.value.askAddAgain) addAgain()
        state.first { it.stage == Stage.Done || it.error != null || it.stage == Stage.Review }
    }

    private fun kept() = DraftStore(tmp.root).list().mapNotNull { it.pendingSave }

    @Test fun aLostAnswerIsFollowedByTheSameBytesAlsoAfterARestart() = flowTest {
        val hub = Hub(null, null)
        hub.atSend = { assertEquals(id(hub.saves.last()), kept().single().saveId) } // on the disk before it is sent
        val vm = flow(hub)
        vm.pick()
        vm.onTag("04:11:22:33")
        vm.send()
        assertTrue(vm.state.value.waiting)
        assertEquals(R.string.add_open_save, vm.state.value.error!!.message.res)
        vm.send()
        val again = flow(hub, vm.state.value.draftId)
        assertEquals(Stage.Preview, again.state.value.stage)
        assertTrue(again.state.value.waiting && again.state.value.error!!.canRetry)
        again.retry()
        again.state.first { it.stage == Stage.Done }
        assertEquals(3, hub.saves.size)
        assertEquals(1, hub.saves.distinct().size)
        val body = inner(hub.saves.first())
        assertEquals("me", body.getValue("save_sender").jsonPrimitive.content)
        assertEquals("04:11:22:33", body.getValue("tag").jsonPrimitive.content)
        assertFalse(body.getValue("dry_run").jsonPrimitive.boolean)
        assertTrue(DraftStore(tmp.root).list().isEmpty())
    }

    @Test fun aWaitingAddCannotBeChanged() = flowTest {
        val hub = Hub(null)
        val vm = flow(hub)
        vm.pick()
        vm.pick()
        vm.removeItem(1)
        vm.send()
        val before = vm.state.value
        vm.setCount(0, 5)
        vm.onTag("04:22:33:44")
        vm.clearTag()
        vm.undoRemoveItem()
        vm.pick()
        vm.backToCheck()
        assertEquals(before.items, vm.state.value.items)
        assertEquals(before.tag, vm.state.value.tag)
        assertEquals(Stage.Preview, vm.state.value.stage)
        vm.send()
        assertEquals(hub.saves[0], hub.saves[1])
    }

    @Test fun anEditQueuedBeforeTheSaveDoesNotForgetIt() = flowTest {
        val hub = Hub(null)
        val vm = flow(hub)
        vm.pick()
        vm.send()
        val store = DraftStore(tmp.root)
        val draft = store.get(vm.state.value.draftId!!)!!
        store.update(draft.copy(hint = "late", pendingSave = null))
        assertEquals("late", store.get(draft.id)!!.hint)
        assertEquals(id(hub.saves.single()), store.get(draft.id)!!.pendingSave!!.saveId)
        store.purge(0, now = System.currentTimeMillis() + 90L * 24 * 3600 * 1000)
        assertNotNull(store.get(draft.id))
    }

    @Test fun nothingSavedFreesTheAddAndTheNextOneHasItsOwnId() = flowTest {
        val hub = Hub(refused(409, "none", "tag_conflict"))
        val vm = flow(hub)
        vm.pick()
        vm.onTag("04:11:22:33")
        vm.send()
        assertFalse(vm.state.value.waiting)
        assertTrue(kept().isEmpty())
        assertNull(vm.state.value.addedBefore)
        assertTrue(vm.state.value.error!!.canDropTag)
        vm.dropTagAndRetry()
        vm.state.first { it.stage == Stage.Preview }
        vm.send()
        assertEquals(Stage.Done, vm.state.value.stage)
        assertFalse("tag" in inner(hub.saves[1]))
        assertNotEquals(id(hub.saves[0]), id(hub.saves[1]))
    }

    @Test fun aSaveThatIsOverIsNotSentAgainWithoutAQuestion() = flowTest {
        val hub = Hub(refused(409, "over"))
        val vm = flow(hub)
        vm.pick()
        vm.send()
        assertTrue(kept().isEmpty())
        assertEquals("The Hub's words", vm.state.value.addedBefore!!.hubMessage)
        vm.preview()
        vm.state.first { it.stage == Stage.Preview }
        vm.confirm()
        assertTrue(vm.state.value.askAddAgain)
        assertEquals(1, hub.saves.size)
    }

    @Test fun otherAnswersLeaveTheSaveAsItIs() = flowTest {
        val answers = arrayOf(
            refused(503, "open"), refused(400, null, "bad_request"), refused(500, null), refused(401, null, "unauthorized"),
            200 to "<html>", 200 to """{"dry":false,"spool_ids":[]}""",
        )
        val hub = Hub(*answers)
        val vm = flow(hub)
        vm.pick()
        repeat(answers.size) {
            vm.send()
            assertTrue("answer $it", vm.state.value.waiting)
            assertEquals(1, kept().size)
        }
        vm.send()
        assertEquals(Stage.Done, vm.state.value.stage)
        assertEquals(1, hub.saves.distinct().size)
    }

    @Test fun anOlderHubsRefusalIsToldAndAddingAgainIsAsked() = flowTest {
        for (status in listOf(400, 404)) {
            val hub = Hub(null, refused(status, null, "bad_request"))
            val vm = flow(hub)
            vm.pick()
            vm.send()
            hub.keyed = null // the Hub is the older one from here on
            vm.send()
            assertEquals(R.string.add_save_older_hub, vm.state.value.error!!.message.res)
            assertTrue(vm.state.value.error!!.olderHub && !vm.state.value.error!!.canRetry)
            assertTrue(vm.state.value.waiting && kept().size == 1) // nothing happens until the person chooses
            assertEquals(2, hub.saves.size)
            vm.addAgainOnOlderHub()
            vm.state.first { it.stage == Stage.Preview }
            assertTrue(kept().isEmpty())
            assertFalse(vm.state.value.waiting)
            assertEquals(2, hub.saves.size) // the check is not an Add
            vm.confirm()
            assertTrue(vm.state.value.askAddAgain)
            vm.addAgain()
            vm.state.first { it.stage == Stage.Done }
            assertEquals(setOf("items", "dry_run"), Json.parseToJsonElement(hub.saves.last()).jsonObject.keys)
        }
    }

    @Test fun givingUpASaveNeverLeavesTheDraftWithoutItsWarning() = flowTest {
        val hub = Hub(null, refused(400, null, "bad_request"))
        val onDisk = mutableListOf<Draft>() // the draft after every piece of disk work, where a kill could leave it
        val watched = object : CoroutineDispatcher() {
            override fun dispatch(context: CoroutineContext, block: Runnable) {
                block.run()
                onDisk += DraftStore(tmp.root).list()
            }
        }
        val vm = flow(hub, io = watched)
        vm.pick()
        vm.send()
        hub.keyed = null
        vm.send()
        onDisk.clear()
        vm.addAgainOnOlderHub()
        vm.state.first { it.stage == Stage.Preview }
        assertTrue(onDisk.any { it.pendingSave == null })
        assertTrue(onDisk.all { it.pendingSave != null || it.addedBefore != null })
    }

    @Test fun aBusyHubKeepsTryAgain() = flowTest {
        val hub = Hub(refused(503, null, "maintenance"))
        val vm = flow(hub)
        vm.pick()
        vm.send()
        assertEquals(R.string.add_open_save, vm.state.value.error!!.message.res)
        assertTrue(vm.state.value.error!!.canRetry && !vm.state.value.error!!.olderHub)
        vm.addAgainOnOlderHub()
        assertTrue(vm.state.value.waiting && kept().size == 1)
    }

    @Test fun aHubWithoutIdsGetsThePlainAdd() = flowTest {
        for (flag in listOf(null, false)) {
            val hub = Hub().apply { keyed = flag }
            val vm = flow(hub)
            vm.pick()
            vm.send()
            assertEquals(Stage.Done, vm.state.value.stage)
            assertEquals(setOf("items", "dry_run"), Json.parseToJsonElement(hub.saves.single()).jsonObject.keys)
        }
    }

    @Test fun aSaveThatCannotBeStoredIsNotSent() = flowTest {
        val store = DraftStore(tmp.root)
        val draft = store.create(manual = true)
        val hub = Hub()
        val vm = flow(hub, draft.id)
        vm.pick()
        vm.preview()
        vm.state.first { it.stage == Stage.Preview }
        val blocked = File(tmp.root, "${draft.id}/draft.json.tmp")
        assertTrue(blocked.mkdir())
        vm.confirm()
        vm.state.first { it.error != null }
        assertTrue(hub.saves.isEmpty())
        assertFalse(vm.state.value.waiting)
        assertEquals(R.string.add_save_not_kept, vm.state.value.error!!.message.res)
        assertTrue(blocked.delete())
        vm.retry()
        vm.state.first { it.stage == Stage.Done }
        assertEquals(1, hub.saves.size)
    }

    @Test fun whatTheHubSaysOfTheSavedSpoolIsShown() = flowTest {
        val hub = Hub(200 to """{"dry":false,"spool_ids":[17],"finishing":true,"tag_text":"Its tag is not linked."}""")
        val vm = flow(hub)
        vm.pick()
        vm.onTag("04:11:22:33")
        vm.send()
        val done = vm.state.value
        assertTrue(done.stage == Stage.Done && done.finishing)
        assertNull(done.doneTag)
        assertTrue("Its tag is not linked." in done.resultLines)
    }

    private companion object {
        val SAVED = 200 to """{"dry":false,"spool_ids":[17]}""" // the Hub has the spool
    }
}
