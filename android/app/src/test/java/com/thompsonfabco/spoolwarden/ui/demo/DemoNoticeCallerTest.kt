package com.thompsonfabco.spoolwarden.ui.demo

import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Column
import androidx.compose.runtime.Composable
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.test.isDisplayed
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import androidx.navigation.NavDestination.Companion.hasRoute
import androidx.navigation.NavHostController
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.rememberNavController
import com.thompsonfabco.spoolwarden.DemoNoticeBanner
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.alerts.FakeHub
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.hubVmKey
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.ui.LocalNetworkAccess
import com.thompsonfabco.spoolwarden.ui.app.nav.NavGraphEnv
import com.thompsonfabco.spoolwarden.ui.app.nav.sharedRoutes
import com.thompsonfabco.spoolwarden.ui.app.rememberServerInfo
import com.thompsonfabco.spoolwarden.ui.app.rememberShownHubState
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.hub.DatastoreUi
import com.thompsonfabco.spoolwarden.ui.hub.DatastoreViewModel
import com.thompsonfabco.spoolwarden.ui.hub.HealthViewModel
import com.thompsonfabco.spoolwarden.ui.hub.HubGlanceRoute
import com.thompsonfabco.spoolwarden.ui.hub.HubReach
import com.thompsonfabco.spoolwarden.ui.hub.HubViewModel
import com.thompsonfabco.spoolwarden.ui.settings.AlertsConfigModel
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

/** The demo notice over the real Hub glance route: the app goes to the background while both answers are on their way. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34], qualifiers = "w411dp-h1100dp")
class DemoNoticeCallerTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>() // an activity that can go to the background

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default) // the shell's own work
    private val config = ServerConfig(listOf("hub.test"), 8443, "ab", "fixture-token", "Workshop") // the pairing
    private val gates = mapOf(INFO to CountDownLatch(1), HUB to CountDownLatch(1)) // path to the latch that lets it answer
    private val entered = CopyOnWriteArrayList<String>() // the paths asked for

    /** The public answer was taken before the demo started, the paired one after. */
    private val peer = FakeHub { request ->
        val path = request.url.encodedPath
        entered.add(path)
        val gate = gates[path]
        if (gate == null) {
            404 to """{"error":"missing"}"""
        } else {
            check(gate.await(WAIT_MS, TimeUnit.MILLISECONDS))
            200 to """{"name":"Workshop","version":"1","api":1,"language":"en","demo":${path == HUB}}"""
        }
    }
    private val api = peer.api(token = config.token) // the client of the shell

    private lateinit var nav: NavHostController // moves between the start screen and the Hub glance
    private lateinit var model: HubViewModel // reads the paired answer

    @Volatile private var committed = "" // public and paired demo value the last composition drew from

    @Before fun prepare() = Dispatchers.setMain(UnconfinedTestDispatcher())

    @After fun finish() {
        gates.values.forEach { it.countDown() }
        scope.cancel()
        Dispatchers.resetMain()
    }

    @Composable
    private fun Shell(app: AppViewModel) {
        val controller = rememberNavController()
        nav = controller
        val info = rememberServerInfo(api, true)
        val key = hubVmKey("${config.fingerprint}:${System.identityHashCode(api)}")
        val vm: HubViewModel = viewModel(key = key, factory = viewModelFactory { initializer { HubViewModel(load = { api.hub() }) } })
        model = vm
        val health = remember { HealthViewModel { days -> api.health(days) } }
        val datastore = remember { DatastoreViewModel({ api.datastoreStatus() }) } // the Hub screen's database panel
        val alerts = remember { AlertsConfigModel(scope, { api }, app.router::report) }
        val toast = remember { SwToastState() }
        val hubUi by vm.state.collectAsStateWithLifecycle()
        val healthUi by health.state.collectAsStateWithLifecycle()
        val line = "${info?.demo}/${hubUi.hub?.demo}"
        SideEffect { committed = line }
        SpoolwardenTheme(Look.Console, Appearance.Light) {
            val env = NavGraphEnv(
                nav = controller, app = app, api = api, online = true, reach = HubReach.Serving, unreachedAt = 0, config = config, pairings = 1, info = info,
                labelRoutes = false, labelPhotos = false, appearance = Appearance.Light, look = Look.Console,
                shown = rememberShownHubState(Connection.Online("hub.test"), null, config),
                update = app.updater.state.value, alertsUi = app.alerts.state.value, alertsOn = false,
                alertsConfigUi = alerts.state.value, alertsConfigModel = alerts, voiceUi = app.voice.state.value,
                skipFingerprintCheck = false, localNetwork = LocalNetworkAccess(true, false, {}, {}), toast = toast,
                pairScope = scope, context = LocalContext.current, appContext = RuntimeEnvironment.getApplication(),
                lifecycle = LocalLifecycleOwner.current.lifecycle, hubVm = vm, hubUi = hubUi, healthVm = health,
                healthUi = healthUi, datastoreVm = datastore, datastoreUi = DatastoreUi(), lowRequest = 0, notice = null, currentApi = { api }, pushPairing = {},
                finishPairing = {}, openHubGlance = {}, openSettingsOverPairing = {}, tabTapped = {},
                openAlertTarget = {}, openQueued = {}, onSummary = { _, _ -> },
            )
            Column {
                DemoNoticeBanner(info, hubUi.hub, config, inPairing = false, settingsOverPairing = false, scanning = false, api = api)
                NavHost(controller, startDestination = "fixture") {
                    composable("fixture") {}
                    sharedRoutes(env)
                }
            }
        }
    }

    private fun settle(condition: () -> Boolean) {
        rule.waitForIdle()
        rule.mainClock.advanceTimeByFrame()
        rule.waitForIdle()
        rule.waitUntil(WAIT_MS) { condition() }
        rule.waitForIdle()
    }

    private fun expect(shown: Boolean, answers: String) {
        settle { committed == answers }
        assertTrue(rule.runOnIdle { nav.currentDestination?.hasRoute(HubGlanceRoute::class) == true })
        assertEquals(answers, shown, rule.onNodeWithText("Demo data. Nothing here is real.").isDisplayed())
    }

    private fun openGlance() = rule.runOnIdle { nav.navigate(HubGlanceRoute) { launchSingleTop = true } }

    @Test fun theOlderPublicAnswerComesLast() = exercise(publicLast = true)
    @Test fun thePairedAnswerComesLast() = exercise(publicLast = false)

    private fun exercise(publicLast: Boolean) {
        val app = AppViewModel(RuntimeEnvironment.getApplication())
        rule.setContent { Shell(app) }
        rule.waitForIdle()
        openGlance()
        settle { entered.containsAll(gates.keys) }
        expect(false, "null/null")
        val scenario = rule.activityRule.scenario
        scenario.moveToState(Lifecycle.State.CREATED)
        scenario.moveToState(Lifecycle.State.RESUMED)
        expect(false, "null/null")

        gates.getValue(if (publicLast) HUB else INFO).countDown()
        if (publicLast) expect(true, "null/true") else expect(false, "false/null")
        gates.getValue(if (publicLast) INFO else HUB).countDown()
        expect(true, "false/true")

        // opening the screen again reads the paired answer again; the notice stays
        val stamp = model.state.value.loadedAt
        rule.runOnIdle { check(nav.popBackStack()) }
        rule.waitForIdle()
        rule.mainClock.advanceTimeBy(1_000)
        rule.waitForIdle()
        openGlance()
        settle { entered.count { it == HUB } >= 2 && !model.state.value.loading && model.state.value.loadedAt != stamp }
        expect(true, "false/true")

        val reads = peer.requests.filter { it.url.encodedPath in gates.keys }
        assertTrue(peer.requests.all { it.method == "GET" })
        assertEquals(listOf(1, 2), listOf(INFO, HUB).map { path -> reads.count { it.url.encodedPath == path } })
        reads.forEach {
            if (it.url.encodedPath == INFO) assertNull(it.header("Authorization"))
            else assertEquals("Bearer " + config.token, it.header("Authorization"))
        }
    }

    private companion object {
        const val INFO = "/api/info" // the public answer, read without a token
        const val HUB = "/api/hub" // the paired answer
    }
}
