package com.thompsonfabco.filamentkit.update

import com.thompsonfabco.filamentkit.net.ServerInfo
import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestCoroutineScheduler
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** S-15 "Look for app updates by itself": the automatic checks honour it, "Check for updates" never does. */
@OptIn(ExperimentalCoroutinesApi::class)
class UpdaterAutoCheckTest {
    @get:Rule val tmp = TemporaryFolder()
    private val scheduler = TestCoroutineScheduler()

    @Before fun setUp() = Dispatchers.setMain(StandardTestDispatcher(scheduler))
    @After fun tearDown() = Dispatchers.resetMain()

    private class CountingSource : UpdateSource {
        var infoCalls = 0
        override suspend fun info(): ServerInfo {
            infoCalls++
            return ServerInfo("kit", "1.0", 1, "7")
        }
        override suspend fun downloadApk(to: File, onProgress: (Long, Long) -> Unit) = to.writeText("apk")
    }

    private object NoInstaller : ApkInstall {
        override fun canInstall() = true
        override fun requestPermission() = Unit
        override suspend fun install(apk: File) = Unit
        override val confirmPending: Flow<Boolean> = MutableStateFlow(false)
        override fun showConfirm() = Unit
        override val failure = MutableStateFlow<UpdateFailure?>(null)
    }

    private var autoCheck = true

    private fun updater(source: UpdateSource) = Updater(
        source, NoInstaller, currentVersion = 5, apkFile = File(tmp.root, "update.apk"), onProblem = {}, words = { it.name },
        autoCheck = { autoCheck },
    )

    @Test fun withTheSwitchOffNoCheckRunsAtStartOrADayLater() {
        autoCheck = false
        val source = CountingSource()
        val u = updater(source)
        scheduler.runCurrent()
        assertEquals(0, source.infoCalls)
        scheduler.advanceTimeBy(DAY + 1)
        scheduler.runCurrent()
        assertEquals(0, source.infoCalls)
        assertNull(u.state.value.available)
    }

    @Test fun withTheSwitchOffTheServerComingBackDoesNotCheck() {
        autoCheck = false
        val source = CountingSource()
        val u = updater(source)
        scheduler.runCurrent()
        u.onOnline()
        u.check()
        scheduler.runCurrent()
        assertEquals(0, source.infoCalls)
    }

    @Test fun withTheSwitchOffCheckForUpdatesStillChecks() {
        autoCheck = false
        val source = CountingSource()
        val u = updater(source)
        scheduler.runCurrent()
        u.checkNow()
        scheduler.runCurrent()
        assertEquals(1, source.infoCalls)
        assertEquals(7, u.state.value.available)
    }

    @Test fun theSwitchIsReadAtEachCheckSoTurningItOnNeedsNoRestart() {
        autoCheck = false
        val source = CountingSource()
        updater(source)
        scheduler.runCurrent()
        assertEquals(0, source.infoCalls)
        autoCheck = true
        scheduler.advanceTimeBy(DAY + 1)
        scheduler.runCurrent()
        assertEquals(1, source.infoCalls)
    }

    @Test fun withTheSwitchOnTheAppChecksAtStartAndDaily() {
        val source = CountingSource()
        updater(source)
        scheduler.runCurrent()
        assertEquals(1, source.infoCalls)
        scheduler.advanceTimeBy(DAY + 1)
        scheduler.runCurrent()
        assertEquals(2, source.infoCalls)
    }

    private companion object {
        const val DAY = 24L * 60 * 60 * 1000
    }
}
