package com.thompsonfabco.spoolwarden.ui.demo

import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.isDisplayed
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import com.thompsonfabco.spoolwarden.DemoNoticeBanner
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.alerts.FakeHub
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.hubVmKey
import com.thompsonfabco.spoolwarden.ui.app.rememberServerInfo
import com.thompsonfabco.spoolwarden.ui.hub.HubViewModel
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.util.concurrent.ConcurrentHashMap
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
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/**
 * The demo notice with the shell's own readers of the public (`/api/info`) and the paired (`/api/hub`) answer, whatever
 * order the answers come in: the paired answer of the selected Hub decides.
 */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34], qualifiers = "w411dp-h8000dp")
class DemoNoticeOrderTest {
    @get:Rule val rule = createComposeRule() // draws the notice

    /** One Hub; each of its two answers says [publicDemo] or [pairedDemo] as it was when the request came in. */
    private class Peer(val name: String, fingerprint: String, demo: Boolean) {
        val config = ServerConfig(listOf("hub.test"), 8443, fingerprint, "fixture-$name", name) // this Hub's pairing

        @Volatile var publicDemo = demo // what /api/info says

        @Volatile var pairedDemo = demo // what /api/hub says
        val entered: MutableSet<String> = ConcurrentHashMap.newKeySet() // the paths asked for since [hold]
        val gates = ConcurrentHashMap<String, CountDownLatch>() // path to the latch that lets its answer go
        val broken: MutableSet<String> = ConcurrentHashMap.newKeySet() // the paths that answer 503

        /** Answers for this Hub. */
        val hub = FakeHub { request ->
            val path = request.url.encodedPath
            val demo = if (path == INFO) publicDemo else pairedDemo
            val fails = path in broken
            entered += path
            gates[path]?.let { check(it.await(WAIT_MS, TimeUnit.MILLISECONDS)) }
            if (fails) 503 to """{"error":"unavailable"}"""
            else 200 to """{"name":"$name","version":"1","api":1,"language":"en","demo":$demo}"""
        }
        val api = hub.api(token = config.token) // the client the shell uses

        fun hold(vararg paths: String) {
            entered.clear()
            paths.forEach { gates[it] = CountDownLatch(1) }
        }

        fun release(path: String) = gates.getValue(path).countDown()
    }

    private val a = Peer("A", "ab", demo = true) // the Hub selected first
    private val b = Peer("B", "cd", demo = false) // the Hub the phone switches to
    private var selected by mutableStateOf(a) // the Hub the shell shows
    private var online by mutableStateOf(true) // the connection state
    private var inPairing by mutableStateOf(false) // the pairing screens are open
    private val models = ConcurrentHashMap<String, HubViewModel>() // the paired readers by Hub name

    @Volatile private var committed = "" // what the last composition drew from

    @Before fun prepare() = Dispatchers.setMain(UnconfinedTestDispatcher())

    @After fun finish() {
        listOf(a, b).forEach { peer -> peer.gates.values.forEach { it.countDown() } }
        Dispatchers.resetMain()
    }

    private fun showShell() = rule.setContent {
        val peer = selected
        val connected = online
        val pairing = inPairing
        val info = rememberServerInfo(peer.api, connected)
        val key = hubVmKey("${peer.config.fingerprint}:${System.identityHashCode(peer.api)}")
        val vm: HubViewModel = viewModel(key = key, factory = viewModelFactory { initializer { HubViewModel(load = { peer.api.hub() }) } })
        val ui by vm.state.collectAsStateWithLifecycle()
        val line = "${peer.name} online=$connected pairing=$pairing info=${info?.name}/${info?.demo} " +
            "hub=${ui.hub?.name}/${ui.hub?.demo} failed=${ui.failed || ui.unavailable}"
        SideEffect {
            models[peer.name] = vm
            committed = line
        }
        SpoolwardenTheme(Look.Console, Appearance.Light) {
            DemoNoticeBanner(info, ui.hub, peer.config, pairing, settingsOverPairing = false, scanning = false, api = peer.api)
        }
    }

    private fun settle(condition: () -> Boolean) {
        rule.waitForIdle()
        rule.mainClock.advanceTimeByFrame()
        rule.waitForIdle()
        rule.waitUntil(WAIT_MS) { condition() }
        rule.waitForIdle()
    }

    /** Waits until the shell drew from [parts], then checks the notice. */
    private fun expect(shown: Boolean, vararg parts: String) {
        settle { parts.all { it in committed } }
        assertEquals(committed, shown, rule.onNodeWithText("Demo data. Nothing here is real.").isDisplayed())
    }

    private fun refresh(peer: Peer) = rule.runOnIdle { models.getValue(peer.name).refresh() }

    private fun select(peer: Peer) = rule.runOnIdle { selected = peer }

    private fun assertRequests(peer: Peer, vararg paths: String) {
        assertEquals(paths.toList(), peer.hub.requests.map { it.url.encodedPath })
        peer.hub.requests.forEach {
            assertEquals("GET", it.method)
            if (it.url.encodedPath == INFO) assertNull(it.header("Authorization"))
            else assertEquals("Bearer " + peer.config.token, it.header("Authorization"))
        }
    }

    @Test fun anotherHubNeverShowsTheNoticeOfTheHubBefore() {
        showShell()
        expect(true, "info=A/true")
        refresh(a)
        expect(true, "hub=A/true")
        select(b)
        expect(false, "info=B/false")
        refresh(b)
        expect(false, "hub=B/false")
        assertNotSame(models["A"], models["B"])
        assertRequests(a, INFO, HUB)
        assertRequests(b, INFO, HUB)
    }

    @Test fun aLateAnswerOfTheHubBeforeChangesNothing() {
        a.hold(HUB)
        b.hold(INFO)
        showShell()
        expect(true, "info=A/true")
        refresh(a)
        settle { HUB in a.entered }
        expect(true, "info=A/true", "hub=null")
        select(b)
        settle { INFO in b.entered }
        expect(false, "B online", "info=null")
        b.release(INFO)
        expect(false, "info=B/false")
        refresh(b)
        expect(false, "hub=B/false")
        a.release(HUB)
        settle { models.getValue("A").state.value.let { it.loaded && !it.loading } }
        assertEquals(true, models.getValue("A").state.value.hub?.demo)
        expect(false, "info=B/false", "hub=B/false")
    }

    @Test fun thePairingScreensHideTheNoticeOnlyWhileTheyAreOpen() {
        showShell()
        expect(true, "info=A/true")
        refresh(a)
        expect(true, "info=A/true", "hub=A/true")
        rule.runOnIdle { inPairing = true }
        expect(false, "pairing=true")
        rule.runOnIdle { inPairing = false }
        expect(true, "pairing=false")
        assertTrue(b.hub.requests.isEmpty())
    }

    @Test fun anotherHubWithoutAPublicAnswerShowsNoNotice() {
        b.broken += INFO
        showShell()
        expect(true, "info=A/true")
        refresh(a)
        expect(true, "hub=A/true")
        select(b)
        settle { INFO in b.entered }
        expect(false, "B online", "info=null", "hub=null")
        refresh(b)
        expect(false, "info=null", "hub=B/false")
        b.broken.clear()
        rule.runOnIdle { online = false }
        expect(false, "B online=false", "hub=B/false")
        rule.runOnIdle { online = true }
        expect(false, "online=true", "info=B/false", "hub=B/false")
        assertRequests(b, INFO, HUB, INFO)
    }

    @Test fun anotherHubWithoutAPairedAnswerShowsNoNotice() {
        b.broken += HUB
        showShell()
        expect(true, "info=A/true")
        refresh(a)
        expect(true, "hub=A/true")
        select(b)
        expect(false, "info=B/false")
        refresh(b)
        expect(false, "info=B/false", "hub=null", "failed=true")
        b.broken.clear()
        refresh(b)
        expect(false, "hub=B/false", "failed=false")
        assertRequests(b, INFO, HUB, HUB)
    }

    @Test fun demoStartedPublicAnswerFirst() = reconnect(target = true, publicFirst = true)
    @Test fun demoStartedPairedAnswerFirst() = reconnect(target = true, publicFirst = false)
    @Test fun demoLeftPublicAnswerFirst() = reconnect(target = false, publicFirst = true)
    @Test fun demoLeftPairedAnswerFirst() = reconnect(target = false, publicFirst = false)

    /** The demo changes to [target] while the phone is offline; the public answer was taken before that, the paired one after. */
    private fun reconnect(target: Boolean, publicFirst: Boolean) {
        val old = !target
        a.publicDemo = old
        a.pairedDemo = target
        showShell()
        expect(old, "info=A/$old", "hub=null")
        rule.runOnIdle { online = false }
        expect(old, "online=false", "info=null")
        a.hold(INFO, HUB)
        rule.runOnIdle { online = true }
        settle { INFO in a.entered }
        refresh(a)
        settle { HUB in a.entered }
        expect(old, "online=true", "info=null", "hub=null")
        a.release(if (publicFirst) INFO else HUB)
        if (publicFirst) expect(old, "info=A/$old", "hub=null") else expect(target, "info=null", "hub=A/$target")
        a.release(if (publicFirst) HUB else INFO)
        expect(target, "info=A/$old", "hub=A/$target")
        refresh(a)
        settle { a.hub.requests.size == 4 && !models.getValue("A").state.value.loading }
        expect(target, "info=A/$old", "hub=A/$target")
        assertFalse(models.getValue("A").state.value.failed)
        assertRequests(a, INFO, INFO, HUB, HUB)
    }

    private companion object {
        const val INFO = "/api/info" // the public answer, read without a token
        const val HUB = "/api/hub" // the paired answer
    }
}
