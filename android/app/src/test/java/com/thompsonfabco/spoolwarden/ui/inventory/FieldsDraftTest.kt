package com.thompsonfabco.spoolwarden.ui.inventory

import android.os.Build
import androidx.compose.material3.Button
import androidx.compose.material3.Text
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.ui.semantics.SemanticsNode
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.StateRestorationTester
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onFirst
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextReplacement
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.navigation.NavHostController
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.rememberNavController
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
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
import org.junit.Assert.assertNotSame
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

/** Unsaved entries on the fields screen stay with their own field until they are stored or the field changes. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w800dp-h3600dp")
class FieldsDraftTest {
    @get:Rule val rule = createComposeRule() // draws the screen

    private val hub = FieldsHub() // what the app talks to
    private val vm by lazy { FieldsViewModel(InventoryBackend.of { hub.api }) } // the screen's model

    @Volatile private var drawn: FieldsUi? = null // the state the last composition drew from

    @Before fun setUp() = Dispatchers.setMain(UnconfinedTestDispatcher())

    @After fun tearDown() = Dispatchers.resetMain()

    private fun word(id: Int, vararg args: Any) = RuntimeEnvironment.getApplication().getString(id, *args)

    private fun store(vararg keys: String, entity: String = "spool") {
        hub.stored.getValue(entity).clear()
        keys.forEachIndexed { i, key -> hub.put(entity, key, "$entity $key", i + 1) }
    }

    private fun show() {
        rule.setContent { Screen(vm) }
        refresh()
    }

    @androidx.compose.runtime.Composable
    private fun Screen(model: FieldsViewModel) = SpoolwardenTheme(Look.Workbench, Appearance.Light) {
        val ui = model.state.collectAsState().value
        SideEffect { drawn = ui }
        FieldsScreen(ui, model::refresh, model::save, model::move, {}) { HandOff.Hidden }
    }

    private fun refresh() {
        val before = vm.state.value
        rule.runOnIdle { vm.refresh() }
        rule.waitUntil(WAIT_MS) { vm.state.value !== before }
        settle()
    }

    /** Waits until the screen shows the model's state: the answers come in on another thread than the one that draws. */
    private fun settle() {
        rule.waitUntil(WAIT_MS) { drawn === vm.state.value }
        rule.waitForIdle()
    }

    private fun top(node: SemanticsNode) = node.positionInRoot.y

    private fun nodes(matcher: SemanticsMatcher) = rule.onAllNodes(matcher).fetchSemanticsNodes().sortedBy { top(it) }

    private fun enabled(node: SemanticsNode) = !node.config.contains(SemanticsProperties.Disabled)

    private val saveButton get() = hasText(word(R.string.inventory_field_save), ignoreCase = true) and hasClickAction() // every Save

    private val textBox = SemanticsMatcher.keyIsDefined(SemanticsProperties.EditableText) // also a locked one, which takes no text

    private fun editors() = nodes(textBox)

    /** The rows of the spool panel from top to bottom as "text", with a star when Save is offered. */
    private fun rows(): List<String> {
        settle()
        val count = vm.state.value.fields["spool"].orEmpty().size
        val texts = editors().take(count).map { it.config.getOrNull(SemanticsProperties.EditableText)?.text.orEmpty() }
        return texts.zip(nodes(saveButton).take(count)) { text, save -> if (enabled(save)) "$text*" else text }
    }

    private fun offered() = nodes(saveButton).count { enabled(it) }

    private fun type(old: String, new: String) =
        rule.onNode(hasSetTextAction() and hasText(old)).performScrollTo().performTextReplacement(new)

    private fun press(text: Int) = rule.onNodeWithText(word(text), ignoreCase = true).performScrollTo().performClick()

    /** Presses the Save of the spool row number [index]. */
    private fun saveRow(index: Int) {
        val all = rule.onAllNodes(saveButton)
        val found = all.fetchSemanticsNodes()
        all[found.indices.sortedBy { top(found[it]) }[index]].performScrollTo().performClick()
    }

    private fun settled() {
        rule.waitUntil(WAIT_MS) { !vm.state.value.busy && vm.state.value.note != null }
        settle()
    }

    /** How many notices say that the unsaved name [draft] of the field [name] is gone. */
    private fun dropped(draft: String, name: String): Int {
        settle()
        val words = word(R.string.inventory_field_draft_dropped, draft, name)
        return rule.onAllNodes(hasText(words, substring = true)).fetchSemanticsNodes().size
    }

    private fun shown(text: Int) = rule.onAllNodesWithText(word(text), ignoreCase = true).fetchSemanticsNodes().isNotEmpty()

    // ---- rows that move ----

    private fun refreshWith(before: List<String>, after: List<String>, expected: List<String>) {
        store(*before.toTypedArray())
        show()
        type("spool dryer", "Dryer draft")
        type("spool rack", "Rack draft")
        assertEquals(2, offered())
        store(*after.toTypedArray())
        refresh()
        assertEquals(expected, rows())
        assertEquals(2, offered())
    }

    @Test fun draftsStayWhenARowIsInsertedAbove() =
        refreshWith(listOf("dryer", "rack"), listOf("shelf", "dryer", "rack"), listOf("spool shelf", "Dryer draft*", "Rack draft*"))

    @Test fun draftsStayWhenARowAboveIsRemoved() =
        refreshWith(listOf("shelf", "dryer", "rack"), listOf("dryer", "rack"), listOf("Dryer draft*", "Rack draft*"))

    @Test fun draftsStayWhenTheRowsAreReversed() =
        refreshWith(listOf("dryer", "rack"), listOf("rack", "dryer"), listOf("Rack draft*", "Dryer draft*"))

    @Test fun draftsStayWhenARowIsAdded() =
        refreshWith(listOf("dryer", "rack"), listOf("dryer", "rack", "shelf"), listOf("Dryer draft*", "Rack draft*", "spool shelf"))

    private fun moveWithDrafts(button: Int, key: String, expected: List<String>) {
        store("dryer", "rack", "shelf", "bin")
        show()
        type("spool dryer", "Dryer draft")
        type("spool rack", "Rack draft")
        rule.onNodeWithContentDescription(word(button, "spool $key")).performScrollTo().performClick()
        settled()
        assertEquals(expected, rows())
        assertEquals(2, hub.log.count { it.startsWith("POST") })
        assertTrue("no draft was sent", hub.rows().all { "spool " in it })
    }

    @Test fun movingTheEditedRowKeepsItsDraft() = moveWithDrafts(
        R.string.inventory_field_down, "dryer", listOf("Rack draft*", "Dryer draft*", "spool shelf", "spool bin"),
    )

    @Test fun movingANeighbourKeepsTheDrafts() = moveWithDrafts(
        R.string.inventory_field_up, "shelf", listOf("Dryer draft*", "spool shelf", "Rack draft*", "spool bin"),
    )

    @Test fun movingOtherRowsKeepsTheDrafts() = moveWithDrafts(
        R.string.inventory_field_down, "shelf", listOf("Dryer draft*", "Rack draft*", "spool bin", "spool shelf"),
    )

    // ---- a field that changed on the Hub ----

    /** A refused read keeps the draft locked; then the list comes back as [after]. */
    private fun recoverWith(after: () -> Unit, expected: List<String>) {
        store("dryer", "rack")
        show()
        type("spool dryer", "Dryer draft")
        hub.onRead = { FieldsHub.refuse(403, "forbidden", "permission denied: spools.inventory required") }
        refresh()
        assertTrue(shown(R.string.inventory_role_denied))
        assertEquals(listOf("Dryer draft", "spool rack"), rows())
        assertEquals(0, offered())
        hub.onRead = { null }
        after()
        press(R.string.common_try_again)
        rule.waitUntil(WAIT_MS) { !vm.state.value.failed }
        assertEquals(expected, rows())
    }

    @Test fun aReorderedListKeepsTheDraft() = recoverWith({ store("rack", "dryer") }, listOf("spool rack", "Dryer draft*"))

    @Test fun aFieldRenamedElsewhereShowsItsNewNameAndNamesTheDroppedOne() {
        recoverWith({ hub.put("spool", "dryer", "Renamed", 1) }, listOf("Renamed", "spool rack"))
        assertEquals(1, dropped("Dryer draft", "spool dryer"))
        press(R.string.common_dismiss)
        assertEquals(0, dropped("Dryer draft", "spool dryer"))
    }

    @Test fun everyDroppedNameIsNamedAndTheNoticeSurvivesARecreatedScreen() {
        store("dryer", "rack", "shelf")
        val restoration = StateRestorationTester(rule)
        restoration.setContent { Screen(vm) }
        refresh()
        type("spool dryer", "Dryer draft")
        type("spool rack", " Rack draft ")
        type("spool shelf", "Shelf draft")
        hub.put("spool", "dryer", "Renamed", 1)
        hub.stored.getValue("spool").remove("rack")
        refresh()
        assertEquals(listOf("Renamed", "Shelf draft*"), rows())
        restoration.emulateSavedInstanceStateRestore()
        assertEquals(listOf("Renamed", "Shelf draft*"), rows())
        assertEquals(1, dropped("Dryer draft", "spool dryer"))
        assertEquals(1, dropped("Rack draft", "spool rack"))
        assertEquals(0, dropped("Shelf draft", "spool shelf"))
    }

    @Test fun aSavedNameIsNotCalledDropped() {
        store("dryer", "rack")
        show()
        type("spool dryer", " Dryer draft ")
        saveRow(0)
        settled()
        assertEquals(listOf("Dryer draft", "spool rack"), rows())
        assertFalse(shown(R.string.common_dismiss))
        // the same name given elsewhere loses nothing either
        type("spool rack", "Rack draft")
        hub.put("spool", "rack", "Rack draft", 2)
        refresh()
        assertEquals(listOf("Dryer draft", "Rack draft"), rows())
        assertFalse(shown(R.string.common_dismiss))
    }

    @Test fun aRemovedFieldTakesItsDraftWithIt() {
        recoverWith({ store("rack") }, listOf("spool rack"))
        assertEquals(1, dropped("Dryer draft", "spool dryer"))
        store("dryer", "rack")
        refresh()
        assertEquals("an old draft does not come back", listOf("spool dryer", "spool rack"), rows())
    }

    @Test fun savingOneFieldWithAFailedReadKeepsTheOtherDraft() {
        store("dryer", "rack")
        show()
        type("spool dryer", "Dryer draft")
        type("spool rack", "Rack draft")
        hub.log.clear()
        hub.onWrite = { key, apply -> apply().let { 200 to hub.stored.getValue("spool").getValue(key).toString() } }
        hub.onRead = { FieldsHub.refuse(503, "unavailable", "Readback failed") }
        saveRow(0)
        settled()
        assertEquals(InventoryNote.SavedRefreshFailed, vm.state.value.note)
        assertEquals(0, editors().size)
        assertEquals(listOf("""POST spool/dryer {"name":"Dryer draft"}""", "GET spool"), hub.log)
        hub.onRead = { null }
        press(R.string.common_refresh)
        rule.waitUntil(WAIT_MS) { vm.state.value.note == null }
        assertEquals(listOf("Dryer draft", "Rack draft*"), rows())
    }

    @Test fun anUncertainRenameKeepsTheDraftAndLocksUntilTheListIsRead() {
        store("dryer", "rack")
        show()
        type("spool dryer", "Dryer draft")
        hub.onWrite = { _, _ -> throw IOException("lost") }
        hub.onRead = { throw IOException("offline") }
        saveRow(0)
        settled()
        assertTrue(shown(R.string.inventory_field_uncertain) && shown(R.string.inventory_field_list_stale))
        assertEquals(listOf("Dryer draft", "spool rack"), rows())
        assertEquals(0, editors().count { enabled(it) })
        hub.onRead = { null }
        press(R.string.common_refresh)
        rule.waitUntil(WAIT_MS) { !vm.state.value.needsRead }
        assertEquals(listOf("Dryer draft*", "spool rack"), rows())
        assertFalse(shown(R.string.inventory_field_list_stale))
        assertEquals(1, hub.log.count { it.startsWith("POST") })
    }

    @Test fun entriesSurviveARecreatedScreen() {
        store("dryer", "rack")
        val restoration = StateRestorationTester(rule)
        restoration.setContent { Screen(vm) }
        refresh()
        type("spool dryer", "Dryer draft")
        fillAdd()
        restoration.emulateSavedInstanceStateRestore()
        assertEquals(listOf("Dryer draft*", "spool rack"), rows())
        assertEquals(ADDED, addForm(rows = 2))
    }

    // ---- the Add form ----

    private fun editorAt(index: Int, text: String) {
        val all = rule.onAllNodes(hasSetTextAction())
        val found = all.fetchSemanticsNodes()
        all[found.indices.sortedBy { top(found[it]) }[index]].performScrollTo().performTextReplacement(text)
    }

    private fun addForm(rows: Int): List<String> {
        settle()
        return editors().drop(rows).take(3).map { it.config.getOrNull(SemanticsProperties.EditableText)?.text.orEmpty() }
    }

    /** Fills the spool panel's Add form with a choice field. */
    private fun fillAdd() {
        val rows = vm.state.value.fields["spool"].orEmpty().size
        rule.onAllNodes(hasText(word(R.string.inventory_type_choice), ignoreCase = true) and hasClickAction()).onFirst()
            .performScrollTo().performClick()
        rule.waitForIdle()
        ADDED.forEachIndexed { i, text -> editorAt(rows + i, text) }
        assertEquals(ADDED, addForm(rows))
    }

    /** Saves a new field; while the answer is held back the form keeps its entries. */
    private fun add(answer: (apply: () -> Reply) -> Reply) {
        show()
        fillAdd()
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        hub.onWrite = { _, apply ->
            entered.countDown()
            check(release.await(WAIT_MS, TimeUnit.MILLISECONDS))
            answer(apply)
        }
        try {
            saveRow(0)
            rule.waitUntil(WAIT_MS) { entered.count == 0L }
            assertEquals(ADDED, addForm(rows = 0))
            assertEquals(0, offered())
        } finally {
            release.countDown()
        }
        settled()
        val expected = """POST spool/finish {"name":"Surface finish","order":1,"field_type":"choice","choices":["Matte","Gloss"]}"""
        assertEquals(listOf(expected), hub.log.filter { it.startsWith("POST") })
    }

    @Test fun aRefusedAddKeepsItsEntries() {
        add { FieldsHub.refuse(400, "bad_field", "Field refused") }
        assertEquals(InventoryNote.Hub("Field refused"), vm.state.value.note)
        assertEquals(ADDED, addForm(rows = 0))
        refresh()
        assertEquals(ADDED, addForm(rows = 0))
        assertEquals(1, offered())
    }

    @Test fun anUnavailableInventoryKeepsTheEntriesOfAnAdd() {
        add { FieldsHub.refuse(503, "spoolman_unreachable", "Unavailable before commit") }
        assertEquals(ADDED, addForm(rows = 0))
        assertEquals(1, offered())
    }

    @Test fun aLostAnswerKeepsTheEntriesAndListsTheStoredField() {
        add { apply ->
            apply()
            throw IOException("lost")
        }
        assertTrue(shown(R.string.inventory_field_uncertain))
        assertEquals(listOf("Surface finish"), rows())
        assertEquals(ADDED, addForm(rows = 1))
    }

    @Test fun aConfirmedAddEmptiesTheForm() {
        add { apply -> apply() }
        assertEquals(listOf("Surface finish"), rows())
        assertEquals(listOf("", "", ""), addForm(rows = 1))
    }

    @Test fun aStoredAddWhoseListFailsEmptiesTheFormAfterTheRefresh() {
        add { apply ->
            apply()
            hub.onRead = { FieldsHub.refuse(503, "unavailable", "Readback failed") }
            200 to hub.stored.getValue("spool").getValue("finish").toString()
        }
        assertEquals(InventoryNote.SavedRefreshFailed, vm.state.value.note)
        hub.onRead = { null }
        press(R.string.common_refresh)
        rule.waitUntil(WAIT_MS) { vm.state.value.note == null }
        assertEquals(listOf("Surface finish"), rows())
        assertEquals(listOf("", "", ""), addForm(rows = 1))
    }

    @Test fun aTakenKeyKeepsTheEntriesAndShowsTheStoredField() {
        show()
        fillAdd()
        hub.put("spool", "finish", "Added elsewhere", 1)
        hub.log.clear()
        saveRow(0)
        settled()
        assertTrue(shown(R.string.inventory_field_exists))
        assertEquals(listOf("GET spool"), hub.log)
        assertEquals(listOf("Added elsewhere"), rows())
        assertEquals(ADDED, addForm(rows = 1))
    }

    // ---- leaving and coming back ----

    @Test fun failedReadsKeepTheDraftAndLeavingTheScreenDropsIt() {
        for (entity in hub.stored.keys) store("dryer", entity = entity)
        lateinit var nav: NavHostController
        var current: FieldsViewModel? = null
        rule.setContent {
            nav = rememberNavController()
            NavHost(nav, startDestination = "home") {
                composable("home") { Button(onClick = { nav.navigate(InventoryFieldsRoute) }) { Text("Open fields") } }
                composable<InventoryFieldsRoute> {
                    val model: FieldsViewModel = viewModel(
                        factory = viewModelFactory { initializer { FieldsViewModel(InventoryBackend.of { hub.api }) } },
                    )
                    SideEffect { current = model }
                    LaunchedEffect(Unit) { model.refresh() }
                    Screen(model)
                }
            }
        }
        fun open(): FieldsViewModel {
            rule.onNodeWithText("Open fields").performClick()
            rule.waitUntil(WAIT_MS) { current?.state?.value?.loaded == true }
            rule.waitForIdle()
            return current!!
        }
        fun draft() = nodes(textBox and hasText("Dryer draft"))
        val first = open()
        type("spool dryer", "Dryer draft")
        hub.onRead = { throw IOException("offline") }
        rule.runOnIdle { first.refresh() }
        rule.waitUntil(WAIT_MS) { first.state.value.failed }
        rule.waitForIdle()
        assertTrue(shown(R.string.common_offline_text) && enabled(draft().single()))
        hub.onRead = { FieldsHub.refuse(403, "forbidden", "permission denied: spools.inventory required") }
        press(R.string.common_try_again)
        rule.waitUntil(WAIT_MS) { first.state.value.readOnly }
        rule.waitForIdle()
        assertFalse(enabled(draft().single()))
        hub.onRead = { null }
        press(R.string.common_try_again)
        rule.waitUntil(WAIT_MS) { !first.state.value.failed }
        rule.waitForIdle()
        assertTrue(enabled(draft().single()))
        assertEquals(1, offered())

        rule.runOnIdle { check(nav.popBackStack()) }
        rule.waitForIdle()
        rule.onAllNodes(textBox).assertCountEquals(0)
        current = null
        assertNotSame(first, open())
        assertEquals(0, draft().size)
        assertEquals(0, offered())
    }

    // ---- the shapes a list comes in ----

    private fun recoverShape(reply: Reply, keys: List<String>?) {
        store("one", "two")
        show()
        type("spool one", "One draft")
        hub.onRead = { FieldsHub.refuse(403, "forbidden", "permission denied: spools.inventory required") }
        refresh()
        hub.onRead = { entity -> if (entity == "spool") reply else null }
        refresh()
        val ui = vm.state.value
        assertEquals(keys == null, ui.readOnly)
        assertEquals(keys == null, ui.failed)
        assertEquals(keys ?: listOf("one", "two"), ui.fields.getValue("spool").map { it.key })
        assertEquals(if (keys == null || "one" !in keys) 0 else 1, offered())
    }

    private fun row(key: String, name: String, order: Int) = """{"key":"$key","name":"$name","order":$order,"field_type":"text"}"""

    @Test fun aMissingRouteStaysLocked() = recoverShape(FieldsHub.refuse(404, "not_found", "Not Found"), null)

    @Test fun aMissingMethodStaysLocked() = recoverShape(405 to "{}", null)

    @Test fun anAnswerWithoutAListStaysLocked() = recoverShape(200 to """{"unexpected":true}""", null)

    @Test fun anEmptyListIsAccepted() = recoverShape(200 to "[]", emptyList())

    @Test fun anEmptyWrappedListIsAccepted() = recoverShape(200 to """{"fields":[]}""", emptyList())

    @Test fun rowsWithoutAKeyAreLeftOut() = recoverShape(
        200 to """[null,${row("one", "spool one", 1)},{"name":"Keyless"},${row("two", "spool two", 2)},{"key":" "}]""", listOf("one", "two"),
    )

    @Test fun aKeyListedTwiceDoesNotCrash() = recoverShape(
        200 to "[${row("one", "spool one", 1)},${row("one", "Alias", 2)},${row("two", "spool two", 3)}]", listOf("one", "one", "two"),
    )

    @Test fun aWrappedListInAnotherOrderKeepsTheDraft() = recoverShape(
        200 to """{"fields":[${row("two", "spool two", 1)},${row("one", "spool one", 2)}]}""", listOf("two", "one"),
    )

    private companion object {
        val ADDED = listOf("finish", "Surface finish", "Matte, Gloss") // key, name and choices typed into the Add form
    }
}
