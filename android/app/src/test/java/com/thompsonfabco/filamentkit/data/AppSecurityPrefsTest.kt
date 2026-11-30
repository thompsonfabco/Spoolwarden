package com.thompsonfabco.filamentkit.data

import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import java.io.File
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

@RunWith(RobolectricTestRunner::class)
class AppSecurityPrefsTest {
    private lateinit var dir: File
    private lateinit var scope: CoroutineScope

    @Before fun setUp() {
        dir = kotlin.io.path.createTempDirectory("app-security").toFile()
        scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    }

    @After fun tearDown() {
        scope.cancel()
        dir.deleteRecursively()
    }

    private fun store(name: String = "app_security") =
        AppSecurityPrefs(PreferenceDataStoreFactory.create(scope = scope) { File(dir, "$name.preferences_pb") })

    @Test fun bothUpdateSwitchesAreOnUntilTheOwnerTurnsThemOff() = runBlocking {
        val prefs = store()
        assertTrue(AppSecurityPrefs.DEFAULT_UPDATE_CHECK)
        assertTrue(AppSecurityPrefs.DEFAULT_UPDATE_GITHUB)
        assertTrue(prefs.checksByItself())
        assertTrue(prefs.usesGitHub())
        assertTrue(prefs.updateCheck.first())
        assertTrue(prefs.updateGitHub.first())
    }

    @Test fun eachSwitchIsKeptOnItsOwn() = runBlocking {
        val prefs = store()
        prefs.setUpdateCheck(false)
        assertFalse(prefs.checksByItself())
        assertTrue("the other switch is not touched", prefs.usesGitHub())
        prefs.setUpdateGitHub(false)
        assertFalse(prefs.usesGitHub())
        prefs.setUpdateCheck(true)
        assertTrue(prefs.checksByItself())
        assertFalse(prefs.updateGitHub.first())
    }

    @Test fun aChoiceSurvivesANewStoreOnTheSameFile() = runBlocking {
        store("kept").setUpdateGitHub(false)
        // the first store lets go of the file before a second one opens it
        scope.coroutineContext[Job]!!.cancelAndJoin()
        scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val again = store("kept")
        assertFalse(again.usesGitHub())
        assertTrue(again.checksByItself())
    }
}
