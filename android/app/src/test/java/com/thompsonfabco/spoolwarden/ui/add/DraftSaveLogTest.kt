package com.thompsonfabco.spoolwarden.ui.add

import com.thompsonfabco.spoolwarden.drafts.DraftStore
import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.shadows.ShadowLog

/** A draft that cannot be saved is logged by the kind of its error: the message can carry the draft's content. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
class DraftSaveLogTest {
    private val dispatcher = StandardTestDispatcher() // runs the view model's work
    private lateinit var dir: File // the drafts' folder

    @Before fun setUp() {
        Dispatchers.setMain(dispatcher)
        dir = kotlin.io.path.createTempDirectory("drafts").toFile()
    }

    @After fun tearDown() {
        Dispatchers.resetMain()
        dir.deleteRecursively()
    }

    @Test fun theLineNamesTheErrorAndNothingOfItsMessage() = runTest(dispatcher) {
        val store = DraftStore(dir)
        val vm = AddViewModel(api = FakeIntakeApi(), store = store, taps = MutableSharedFlow(), prepare = { it }, io = dispatcher)
        vm.addPhoto(byteArrayOf(1, 2, 3))
        advanceUntilIdle()
        val id = store.list().single().id // the known text: the failed write's message holds the path, and so this
        File(File(dir, id), "draft.json.tmp").mkdirs()
        ShadowLog.clear()
        vm.setHint("PLA")
        advanceUntilIdle()
        val lines = ShadowLog.getLogs().filter { it.tag == "AddViewModel" }
            .map { "${it.msg} ${it.throwable?.stackTraceToString().orEmpty()}" }
        assertTrue("the kind of the error: $lines", lines.any { "FileNotFoundException" in it })
        assertTrue("$lines", lines.none { id in it || dir.name in it })
    }
}
