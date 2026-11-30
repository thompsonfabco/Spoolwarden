package com.thompsonfabco.filamentkit.data

import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.booleanPreferencesKey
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
import org.junit.Assert.assertEquals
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

    private var raw: DataStore<Preferences>? = null

    private fun store(name: String = "app_security") =
        AppSecurityPrefs(PreferenceDataStoreFactory.create(scope = scope) { File(dir, "$name.preferences_pb") }.also { raw = it })

    /** What the store itself holds under a switch's key (null: nothing written). */
    private suspend fun stored(key: String): Boolean? = raw!!.data.first()[booleanPreferencesKey(key)]

    @Test fun bothUpdateSwitchesAreOnUntilTheOwnerTurnsThemOff() = runBlocking {
        val prefs = store()
        assertTrue(AppSecurityPrefs.DEFAULT_UPDATE_CHECK)
        assertTrue(AppSecurityPrefs.DEFAULT_UPDATE_GITHUB)
        // an empty store reads as on, from every reader
        assertEquals(null, stored("update_check"))
        assertEquals(null, stored("update_github"))
        assertEquals(true, prefs.checksByItself())
        assertEquals(true, prefs.usesGitHub())
        assertEquals(true, prefs.updateCheck.first())
        assertEquals(true, prefs.updateGitHub.first())
    }

    @Test fun eachSwitchIsKeptOnItsOwn() = runBlocking {
        val prefs = store()
        prefs.setUpdateCheck(false)
        assertEquals(false, stored("update_check"))
        assertEquals("the other switch is not written", null, stored("update_github"))
        assertFalse(prefs.checksByItself())
        assertTrue("the other switch is not touched", prefs.usesGitHub())
        prefs.setUpdateGitHub(false)
        assertEquals(false, stored("update_github"))
        assertFalse(prefs.usesGitHub())
        prefs.setUpdateCheck(true)
        assertEquals(true, stored("update_check"))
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
