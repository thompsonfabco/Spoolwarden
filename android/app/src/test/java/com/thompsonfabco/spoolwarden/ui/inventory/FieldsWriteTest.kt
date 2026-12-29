package com.thompsonfabco.spoolwarden.ui.inventory

import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/** What the fields screen sends and shows when a write is refused, its answer is lost, or the Hub is older. */
@OptIn(ExperimentalCoroutinesApi::class)
class FieldsWriteTest {
    @Before fun setUp() = Dispatchers.setMain(UnconfinedTestDispatcher())

    @After fun tearDown() = Dispatchers.resetMain()

    private val reads = listOf("GET spool", "GET filament", "GET vendor") // one complete refresh
    private val uncertain = InventoryNote.Words(R.string.inventory_field_uncertain) // the answer was lost
    private val exists = InventoryNote.Words(R.string.inventory_field_exists) // the key is taken
    private val saved = InventoryNote.Said(R.string.inventory_field_saved) // the toast of a confirmed write

    private fun hubWith(vararg keys: String, old: Boolean = false) = FieldsHub(old).apply {
        keys.forEachIndexed { i, key -> put("spool", key, "Field $key", i + 1) }
    }

    private fun waitUntil(condition: () -> Boolean) {
        val end = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(WAIT_MS)
        while (!condition()) {
            check(System.nanoTime() < end) { "no result in time" }
            Thread.sleep(5)
        }
    }

    private fun FieldsViewModel.rows() = state.value.fields["spool"].orEmpty().map { "${it.key}=${it.name}@${it.order}" }

    private fun FieldsViewModel.readAll() {
        refresh()
        waitUntil { state.value.loaded && !state.value.failed && !state.value.needsRead && state.value.note == null }
    }

    /** Opens the screen's model on [hub] and forgets the requests of that first read. */
    private fun open(hub: FieldsHub): FieldsViewModel = FieldsViewModel(InventoryBackend.of { hub.api }).apply {
        readAll()
        assertEquals(reads, hub.log)
        hub.log.clear()
    }

    private fun FieldsViewModel.finish(action: FieldsViewModel.() -> Unit): FieldsUi {
        action()
        waitUntil { !state.value.busy && state.value.note != null }
        return state.value
    }

    // ---- move ----

    @Test fun aMoveSendsOnlyTheNewNumbersAndKeepsANameChangedElsewhere() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.put("spool", "b", "Renamed on the Hub", 2)
        assertEquals(saved, vm.finish { move("spool", "a", 1) }.note)
        assertEquals(listOf("""POST spool/b {"order":1}""", """POST spool/a {"order":2}"""), hub.log)
        assertEquals(listOf("b=Renamed on the Hub@1", "a=Field a@2"), hub.rows())
        assertEquals(hub.rows(), vm.rows())
    }

    @Test fun aLostAnswerToTheLastStepShowsTheStoredOrder() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.onWrite = { key, apply -> if (key == "a") { apply(); throw IOException("lost acknowledgement") } else null }
        val ui = vm.finish { move("spool", "a", 1) }
        assertEquals(uncertain, ui.note)
        assertFalse(ui.locked)
        assertEquals(listOf("""POST spool/b {"order":1}""", """POST spool/a {"order":2}""", "GET spool"), hub.log)
        assertEquals(listOf("b=Field b@1", "a=Field a@2"), vm.rows())
    }

    @Test fun aRefusedSecondStepShowsWhatTheHubStored() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.onWrite = { key, _ -> if (key == "a") FieldsHub.refuse(400, "bad_field", "Second field refused") else null }
        val ui = vm.finish { move("spool", "a", 1) }
        assertEquals(InventoryNote.Hub("Second field refused"), ui.note)
        assertFalse(ui.locked)
        // the Hub took a number without a name before, so this refusal is not an older Hub's: nothing is sent again
        assertEquals(listOf("""POST spool/b {"order":1}""", """POST spool/a {"order":2}""", "GET spool"), hub.log)
        assertEquals(listOf("a=Field a@1", "b=Field b@1"), vm.rows())
    }

    @Test fun anUnreachableInventoryInTheSecondStepShowsWhatTheHubStored() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.onWrite = { key, _ -> if (key == "a") FieldsHub.refuse(503, "spoolman_unreachable", "Inventory unreachable") else null }
        val ui = vm.finish { move("spool", "a", 1) }
        assertEquals(InventoryNote.Failed("Inventory unreachable"), ui.note)
        assertEquals("GET spool", hub.log.last())
        assertEquals(listOf("a=Field a@1", "b=Field b@1"), vm.rows())
    }

    @Test fun anUnknownOrderLocksTheListUntilACompleteRead() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.onWrite = { key, apply -> if (key == "a") { apply(); throw IOException("lost") } else null }
        hub.onRead = { throw IOException("offline") }
        assertEquals(uncertain, vm.finish { move("spool", "a", 1) }.note)
        assertTrue(vm.state.value.needsRead)
        // what the first step confirmed is shown meanwhile
        assertEquals(listOf("a=Field a@1", "b=Field b@1"), vm.rows())
        hub.log.clear()
        vm.move("spool", "a", 1)
        vm.save("spool", "a", "Stale")
        vm.save("spool", "c", "New", "text")
        assertTrue(hub.log.isEmpty())

        hub.onRead = { entity -> if (entity == "vendor") FieldsHub.refuse(503, "unavailable", "Still away") else null }
        vm.refresh()
        waitUntil { vm.state.value.failed }
        assertTrue(vm.state.value.needsRead)
        hub.onRead = { null }
        vm.readAll()
        assertFalse(vm.state.value.locked)
        assertEquals(listOf("b=Field b@1", "a=Field a@2"), vm.rows())
    }

    /** A Hub that confirms a write with the one field, as JSON, so the app has to read the list itself. */
    private fun FieldsHub.answerWithTheField() {
        onWrite = { key, apply -> apply().let { 200 to stored.getValue("spool").getValue(key).toString() } }
    }

    @Test fun aHalfSentMoveIsNotSaidToBeSaved() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.answerWithTheField()
        hub.onRead = { throw IOException("offline") }
        val ui = vm.finish { move("spool", "a", 1) }
        assertEquals(uncertain, ui.note)
        assertTrue("no other change before the list is read", ui.locked)
        assertEquals(listOf("POST spool/b {\"order\":1}"), hub.log.filter { it.startsWith("POST") })
        hub.onRead = { null }
        vm.readAll()
        assertEquals(listOf("a=Field a@1", "b=Field b@1"), vm.rows())
        assertFalse(vm.state.value.locked)
    }

    @Test fun aHalfSentMoveShowsTheStoredOrderWhenTheNextReadWorks() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.answerWithTheField()
        var reads = 0
        hub.onRead = { if (++reads == 1) throw IOException("offline") else null }
        val ui = vm.finish { move("spool", "a", 1) }
        assertEquals(uncertain, ui.note)
        assertFalse(ui.locked)
        assertEquals(listOf("POST spool/b {\"order\":1}", "GET spool", "GET spool"), hub.log)
        assertEquals(listOf("a=Field a@1", "b=Field b@1"), vm.rows())
    }

    @Test fun aMoveWhoseEveryStepIsConfirmedStaysSavedWhenTheListCannotBeRead() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.answerWithTheField()
        hub.onRead = { if (hub.log.count { it.startsWith("POST") } == 2) throw IOException("offline") else null }
        assertEquals(InventoryNote.SavedRefreshFailed, vm.finish { move("spool", "a", 1) }.note)
        assertEquals(listOf("b=Field b@1", "a=Field a@2"), hub.rows())
    }

    @Test fun anOlderHubGetsTheNameItJustGave() {
        val hub = hubWith("a", "b", old = true)
        val vm = open(hub)
        hub.put("spool", "b", "Renamed on the Hub", 2)
        assertEquals(saved, vm.finish { move("spool", "a", 1) }.note)
        assertEquals(
            listOf(
                """POST spool/b {"order":1}""", "GET spool", """POST spool/b {"name":"Renamed on the Hub","order":1}""",
                """POST spool/a {"name":"Field a","order":2}""",
            ),
            hub.log,
        )
        assertEquals(listOf("b=Renamed on the Hub@1", "a=Field a@2"), vm.rows())
    }

    @Test fun movingAFieldThatIsGoneShowsTheListWithoutIt() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        hub.stored.getValue("spool").remove("b")
        val ui = vm.finish { move("spool", "a", 1) }
        assertEquals(InventoryNote.Hub("No such field."), ui.note)
        assertEquals(listOf("""POST spool/b {"order":1}""", "GET spool"), hub.log)
        assertEquals(listOf("a=Field a@1"), vm.rows())
        assertFalse(ui.locked)
    }

    // ---- rename ----

    @Test fun anUncertainRenameIsReadAgainAndNeverRepeated() {
        val lost: (() -> Reply) -> Reply = { throw IOException("lost") }
        val told: (() -> Reply) -> Reply = { FieldsHub.refuse(503, "save_uncertain", "Not known whether it was saved.") }
        val page: (() -> Reply) -> Reply = { 502 to "<html>Bad gateway</html>" }
        for (answer in listOf(lost, told, page)) for (stored in listOf(true, false)) {
            val hub = hubWith("a")
            val vm = open(hub)
            hub.onWrite = { _, apply ->
                if (stored) apply()
                answer(apply)
            }
            val ui = vm.finish { save("spool", "a", "New name") }
            assertEquals(uncertain, ui.note)
            assertEquals(listOf("""POST spool/a {"name":"New name"}""", "GET spool"), hub.log)
            assertEquals(if (stored) listOf("a=New name@1") else listOf("a=Field a@1"), vm.rows())
            assertFalse(ui.locked)
        }
    }

    @Test fun aRenameThatWasSurelyNotStoredKeepsItsOwnWords() {
        for ((status, code) in listOf(503 to "spoolman_unreachable", 502 to "spoolman_error")) {
            val hub = hubWith("a")
            val vm = open(hub)
            hub.onWrite = { _, _ -> FieldsHub.refuse(status, code, "Inventory unreachable") }
            val ui = vm.finish { save("spool", "a", "New name") }
            assertEquals(InventoryNote.Failed("Inventory unreachable"), ui.note)
            assertEquals(1, hub.log.size)
            assertFalse(ui.locked)
        }
    }

    @Test fun aStoredRenameIsNotAFailureWhenOnlyTheNextReadIsRefused() {
        val expired: () -> Reply = { FieldsHub.refuse(401, "session_expired", "Session expired") }
        val certificate: () -> Reply = { throw FingerprintMismatch("aa", "bb") }
        for (refused in listOf(expired, certificate)) {
            val hub = hubWith("a")
            val vm = open(hub)
            hub.onWrite = { key, apply -> apply().let { 200 to hub.stored.getValue("spool").getValue(key).toString() } }
            hub.onRead = { refused() }
            val ui = vm.finish { save("spool", "a", "New name") }
            assertEquals(InventoryNote.SavedRefreshFailed, ui.note)
            assertTrue("no other change before the list is read", ui.locked)
            assertEquals(listOf("""POST spool/a {"name":"New name"}""", "GET spool"), hub.log)
            hub.onRead = { null }
            vm.readAll()
            assertEquals(listOf("a=New name@1"), vm.rows())
            assertFalse(vm.state.value.locked)
        }
    }

    // ---- add ----

    @Test fun anAddGoesLastInTheListReadJustBefore() {
        val hub = hubWith("a")
        val vm = open(hub)
        hub.put("spool", "b", "Added elsewhere", 7)
        val ui = vm.finish { save("spool", "c", "Third", "choice", listOf("x", "y")) }
        assertEquals(saved, ui.note)
        assertEquals(listOf("GET spool", """POST spool/c {"name":"Third","order":8,"field_type":"choice","choices":["x","y"]}"""), hub.log)
        assertEquals(listOf("a", "b", "c"), ui.fields.getValue("spool").map { it.key })
        assertEquals(mapOf("spool" to 1), ui.added)
    }

    @Test fun anAddNeverReplacesAStoredFieldNotEvenOnAnOlderHub() {
        for (old in listOf(true, false)) {
            val hub = hubWith("a", old = old)
            val vm = open(hub)
            hub.put("spool", "b", "Added elsewhere", 2)
            val ui = vm.finish { save("spool", "b", "Mine", "text") }
            assertEquals(exists, ui.note)
            assertEquals(listOf("GET spool"), hub.log)
            assertEquals(listOf("a=Field a@1", "b=Added elsewhere@2"), vm.rows())
            assertTrue(ui.added.isEmpty())
            assertFalse(ui.locked)
        }
    }

    @Test fun anAddAtTheSameMomentAsAnotherIsToldAndListed() {
        val hub = hubWith("a")
        val vm = open(hub)
        hub.onWrite = { key, _ ->
            hub.put("spool", key, "Added elsewhere", 2)
            null
        }
        val ui = vm.finish { save("spool", "b", "Mine", "text") }
        assertEquals(exists, ui.note)
        assertEquals(listOf("GET", "POST", "GET"), hub.log.map { it.substringBefore(' ') })
        assertEquals(listOf("a=Field a@1", "b=Added elsewhere@2"), vm.rows())
        assertTrue(ui.added.isEmpty())
    }

    @Test fun anAddIsNotSentWhenTheListCannotBeReadFirst() {
        val hub = hubWith("a")
        val vm = open(hub)
        hub.onRead = { FieldsHub.refuse(503, "unavailable", "List unavailable") }
        val ui = vm.finish { save("spool", "b", "Mine", "text") }
        assertEquals(InventoryNote.Failed("List unavailable"), ui.note)
        assertEquals(listOf("GET spool"), hub.log)
        assertFalse(ui.locked)
    }

    @Test fun repeatingAnUncertainAddFindsTheStoredField() {
        val hub = hubWith("a")
        val vm = open(hub)
        hub.onWrite = { _, apply -> apply(); throw IOException("lost") }
        assertEquals(uncertain, vm.finish { save("spool", "b", "Mine", "text") }.note)
        assertEquals(listOf("a=Field a@1", "b=Mine@2"), vm.rows())
        assertEquals(exists, vm.finish { save("spool", "b", "Mine", "text") }.note)
        assertEquals(1, hub.log.count { it.startsWith("POST") })
        assertTrue(vm.state.value.added.isEmpty())
    }

    @Test fun noOtherWriteStartsWhileTheListIsReadAgain() {
        val hub = hubWith("a", "b")
        val vm = open(hub)
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        hub.onWrite = { _, _ -> throw IOException("lost") }
        hub.onRead = {
            entered.countDown()
            check(release.await(WAIT_MS, TimeUnit.MILLISECONDS))
            null
        }
        try {
            vm.save("spool", "a", "New name")
            waitUntil { entered.count == 0L }
            assertTrue(vm.state.value.busy)
            vm.save("spool", "b", "Other name")
            vm.refresh()
        } finally {
            release.countDown()
        }
        waitUntil { !vm.state.value.busy }
        assertEquals(listOf("""POST spool/a {"name":"New name"}""", "GET spool"), hub.log)
    }
}
