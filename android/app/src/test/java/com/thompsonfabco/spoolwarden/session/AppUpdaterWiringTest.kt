package com.thompsonfabco.spoolwarden.session

import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.ViewModelStore
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.data.AppSecurityPrefs
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ServerInfo
import com.thompsonfabco.spoolwarden.update.UpdateSource
import com.thompsonfabco.spoolwarden.update.Updater
import java.io.File
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment

/**
 * The app's update checker as AppViewModel builds it ([appUpdater]): "Use GitHub when the Hub can't answer" and "Look
 * for app updates by itself" are read from this phone's AppSecurityPrefs at each check. No Hub is paired here, so with
 * GitHub on a check asks GitHub, and with GitHub off it fails as "no Hub paired" without asking GitHub.
 */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
class AppUpdaterWiringTest {
    private lateinit var dir: File
    private lateinit var scope: CoroutineScope
    private lateinit var prefs: AppSecurityPrefs
    private val viewModels = ViewModelStore()
    private val github = CountingGitHub()
    private val problems = CopyOnWriteArrayList<Throwable>()

    private class CountingGitHub : UpdateSource {
        val infoCalls = AtomicInteger()
        override val isGitHub = true
        override suspend fun info(): ServerInfo {
            infoCalls.incrementAndGet()
            return ServerInfo("kit", "1.0", 1, "7")
        }
        override suspend fun downloadApk(to: File, onProgress: (Long, Long) -> Unit) = to.writeText("apk")
    }

    @Before fun setUp() {
        // the checks run where they resume, so the test waits for them on the clock rather than a scheduler
        Dispatchers.setMain(Dispatchers.Unconfined)
        dir = kotlin.io.path.createTempDirectory("app-updater").toFile()
        scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        prefs = AppSecurityPrefs(PreferenceDataStoreFactory.create(scope = scope) { File(dir, "app_security.preferences_pb") })
    }

    @After fun tearDown() {
        viewModels.clear()
        scope.cancel()
        dir.deleteRecursively()
        Dispatchers.resetMain()
    }

    private fun updater(): Updater = ViewModelProvider(
        viewModels,
        object : ViewModelProvider.Factory {
            @Suppress("UNCHECKED_CAST")
            override fun <T : ViewModel> create(modelClass: Class<T>): T =
                appUpdater(RuntimeEnvironment.getApplication(), prefs, hub = { null }, onProblem = { problems += it }, github = github) as T
        },
    )[Updater::class.java]

    private fun waitFor(what: String, look: () -> Boolean) {
        val until = System.currentTimeMillis() + WAIT_MS
        while (!look()) {
            check(System.currentTimeMillis() < until) { "waited for $what" }
            Thread.sleep(20)
        }
    }

    @Test fun withBothSwitchesOnTheFirstCheckAsksGitHubWhenNoHubAnswers() {
        val u = updater()
        waitFor("the check at start") { u.state.value.checked }
        assertEquals(1, github.infoCalls.get())
        assertTrue(u.state.value.fromGitHub)
        assertTrue(problems.isEmpty())
    }

    @Test fun withGitHubOffTheAppNeverAsksGitHubAndTurningItOnNeedsNoRestart() {
        runBlocking { prefs.setUpdateGitHub(false) }
        val u = updater()
        waitFor("the check at start to fail") { problems.isNotEmpty() }
        assertEquals("offline", (problems.single() as ApiError).code)
        u.checkNow()
        waitFor("Check for updates to fail") { problems.size == 2 && !u.state.value.checking }
        assertEquals(0, github.infoCalls.get())
        runBlocking { prefs.setUpdateGitHub(true) }
        u.checkNow()
        waitFor("Check for updates with GitHub") { u.state.value.checked && !u.state.value.checking }
        assertEquals(1, github.infoCalls.get())
    }

    @Test fun switchingGitHubOffTakesItsOfferAway() {
        val u = updater()
        waitFor("GitHub's offer") { u.state.value.checked }
        runBlocking { prefs.setUpdateGitHub(false) }
        waitFor("the offer to go") { !u.state.value.fromGitHub }
        assertEquals(null, u.state.value.offeredVersion)
        assertEquals(1, github.infoCalls.get())
    }

    @Test fun withAutomaticChecksOffOnlyCheckForUpdatesAsks() {
        runBlocking { prefs.setUpdateCheck(false) }
        val u = updater()
        u.onOnline()
        u.check()
        Thread.sleep(300)
        assertEquals("no check at start or when back online", 0, github.infoCalls.get())
        u.checkNow()
        waitFor("Check for updates") { u.state.value.checked && !u.state.value.checking }
        Thread.sleep(200)
        assertEquals(1, github.infoCalls.get())
        assertTrue(problems.isEmpty())
    }
}
