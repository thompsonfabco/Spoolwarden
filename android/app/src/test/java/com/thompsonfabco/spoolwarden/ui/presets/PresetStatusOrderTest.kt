package com.thompsonfabco.spoolwarden.ui.presets

import android.os.Build
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.isDisplayed
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipeDown
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.alerts.FakeHub
import com.thompsonfabco.spoolwarden.net.ProfileStatus
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** The presets screen shows the answer to its newest status read; an older answer that comes later changes nothing. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h1800dp")
class PresetStatusOrderTest {
    @get:Rule val rule = createComposeRule() // draws the presets screen

    @Before fun prepare() = Dispatchers.setMain(UnconfinedTestDispatcher())

    @After fun finish() = Dispatchers.resetMain()

    /** One status answer of the Hub and what the screen must say about it. */
    private data class Frame(
        val pc: String = "pc-A", // the PC the Hub names
        val stamp: String? = STAMP, // the build installed there; null: none
        val warning: Boolean = false, // that PC reported an empty build
        val buildError: Boolean = false, // the Hub's own last build failed
        val failed: Boolean = false, // the read itself fails
    ) {
        fun answer(): Pair<Int, String> {
            if (failed) return 500 to """{"error":"broken","message":"Earlier read failed"}"""
            val failure = if (warning) """{"class":"empty_build","text":"Empty on $pc","at":null}""" else "null"
            val installed = stamp?.let { """{"stamp":"$it","at":"2026-12-19T06:00:01Z"}""" } ?: "null"
            val error = if (buildError) "\"Hub rejected profiles\"" else "null"
            return 200 to """{"lines":1,"presets":4,
                "build":{"stamp":"$STAMP","presets":4,"problems":0,"created":"2026-12-19T06:00:00Z","live_hash":"example"},
                "last_attempt":{"at":"2026-12-19T06:00:02Z","ok":${!buildError},"error":$error},
                "pc":{"device_id":"$pc","failure":$failure},"installed":$installed}"""
        }
    }

    private fun show(vm: PresetsViewModel) = rule.setContent {
        SpoolwardenTheme(Look.Console, Appearance.Light) {
            PresetsScreen(vm, onPairAgain = {}, onAddCatalogLine = {}, nowMillis = 1_797_660_100_000L)
        }
    }

    private fun shown(part: String) = rule.onNodeWithText(part, substring = true).isDisplayed()

    /** What the screen shows now; the model and the screen must agree. */
    private fun observe(vm: PresetsViewModel): Frame {
        rule.waitForIdle()
        val status = requireNotNull(vm.state.value.status) { "no status: ${vm.state.value.statusFail}" }
        val pc = requireNotNull(status.pc)
        val seen = Frame(pc.deviceId, status.installed?.stamp, pc.failure != null, status.lastAttempt?.ok == false)
        assertEquals(if (seen.warning) listOf(seen.pc) else emptyList<String>(), listOf("pc-A", "pc-B").filter { shown("Empty on $it") })
        assertEquals(seen.buildError, shown("Hub rejected profiles"))
        assertEquals(seen.stamp != null, shown("Installed on your PC"))
        assertEquals(seen.stamp == null, shown("Not installed on your PC yet"))
        return seen
    }

    /** Reads every frame in turn; the answer number [held] is kept back until all the others are on the screen. */
    private fun exercise(frames: List<Frame>, held: Int? = null) {
        val answered = AtomicInteger()
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val hub = FakeHub {
            val i = answered.getAndIncrement()
            if (i == held) {
                entered.countDown()
                check(release.await(WAIT_MS, TimeUnit.MILLISECONDS))
            }
            frames[i].answer()
        }
        val api = hub.api()
        val done = frames.map { CompletableDeferred<Unit>() }
        val started = AtomicInteger()
        val backend = object : PresetsBackend by FakePresets() {
            override suspend fun status(): ProfileStatus {
                val i = started.getAndIncrement()
                currentCoroutineContext()[Job]!!.invokeOnCompletion { done[i].complete(Unit) }
                return api.profileStatus()
            }
        }
        val vm = PresetsViewModel(backend)
        show(vm)
        val observed = mutableListOf<Frame>()
        fun observeAfter(i: Int) {
            rule.waitUntil(WAIT_MS) { done[i].isCompleted }
            observed += observe(vm)
        }
        try {
            for (i in frames.indices) {
                if (i > 0) rule.runOnIdle { vm.reload() }
                if (i == held) rule.waitUntil(WAIT_MS) { entered.count == 0L } else observeAfter(i)
            }
            if (held != null) {
                assertFalse(done[held].isCompleted)
                release.countDown()
                observeAfter(held)
            }
        } finally {
            release.countDown()
        }
        assertEquals(List(frames.size) { "GET /api/profiles/status" }, hub.requests.map { "${it.method} ${it.url.encodedPath}" })
        assertEquals(if (held == null) frames else frames.filterIndexed { i, _ -> i != held } + frames.last(), observed)
    }

    @Test fun aLateWarningDoesNotReplaceTheInstalledBuild() =
        exercise(listOf(Frame(stamp = null, warning = true), Frame()), held = 0)

    @Test fun aLateReceiptDoesNotHideTheWarning() =
        exercise(listOf(Frame(), Frame(stamp = null, warning = true)), held = 0)

    @Test fun aLateFailureDoesNotRemoveTheNewerStatus() = exercise(listOf(Frame(failed = true), Frame()), held = 0)

    @Test fun answersInOrderAreEachShown() = exercise(
        listOf(
            Frame(stamp = null, warning = true, buildError = true), Frame(stamp = null, warning = true),
            Frame(stamp = null, warning = true, buildError = true), Frame(buildError = true), Frame(),
        ),
    )

    @Test fun aReplacedPcIsShownInOrder() =
        exercise(listOf(Frame(stamp = OLD_STAMP, warning = true), Frame("pc-B", stamp = null), Frame("pc-B")))

    @Test fun aLateWarningOfTheReplacedPcIsIgnored() =
        exercise(listOf(Frame(stamp = OLD_STAMP), Frame(stamp = OLD_STAMP, warning = true), Frame("pc-B")), held = 1)

    @Test fun aLateReceiptOfTheReplacedPcIsIgnored() = exercise(
        listOf(Frame(stamp = OLD_STAMP, warning = true), Frame(stamp = OLD_STAMP), Frame("pc-B", stamp = null, warning = true)),
        held = 1,
    )

    @Test fun pullingWhileTheFirstReadIsPendingKeepsTheNewerAnswer() {
        val entered = List(2) { CountDownLatch(1) }
        val release = List(2) { CountDownLatch(1) }
        val frames = listOf(Frame(stamp = null, warning = true), Frame())
        val calls = AtomicInteger()
        val hub = FakeHub {
            val i = calls.getAndIncrement()
            entered[i].countDown()
            check(release[i].await(WAIT_MS, TimeUnit.MILLISECONDS))
            frames[i].answer()
        }
        val api = hub.api()
        val vm = PresetsViewModel(object : PresetsBackend by FakePresets() {
            override suspend fun status() = api.profileStatus()
        })
        val jobs = vm.viewModelScope.coroutineContext[Job]!!
        show(vm)
        val progress = SemanticsMatcher.keyIsDefined(SemanticsProperties.ProgressBarRangeInfo)
        fun refreshing() = rule.onAllNodes(progress, useUnmergedTree = true).fetchSemanticsNodes().isNotEmpty()
        try {
            rule.waitUntil(WAIT_MS) { entered[0].count == 0L }
            rule.waitForIdle()
            rule.onRoot().performTouchInput { swipeDown(startY = height * 0.12f, endY = height * 0.84f, durationMillis = 650L) }
            rule.mainClock.advanceTimeBy(900L)
            rule.waitForIdle()
            rule.waitUntil(WAIT_MS) { entered[1].count == 0L }
            assertTrue(refreshing())
            release[1].countDown()
            rule.waitUntil(WAIT_MS) { vm.state.value.statusLoaded }
            assertEquals(frames[1], observe(vm))
            release[0].countDown()
            rule.waitUntil(WAIT_MS) { jobs.children.none() }
            rule.mainClock.advanceTimeBy(900L)
            assertEquals(frames[1], observe(vm))
            assertFalse(refreshing())
            assertEquals(2, hub.requests.size)
        } finally {
            release.forEach { it.countDown() }
        }
    }

    private companion object {
        const val STAMP = "20261219-060000" // the build now in force
        const val OLD_STAMP = "20261219-050000" // an earlier build
    }
}
