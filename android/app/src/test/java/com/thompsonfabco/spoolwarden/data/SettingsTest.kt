package com.thompsonfabco.spoolwarden.data

import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import java.io.File
import java.io.IOException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.emitAll
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.take
import kotlinx.coroutines.flow.toList
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.shadows.ShadowLog

@RunWith(RobolectricTestRunner::class)
class SettingsTest {
    private lateinit var dir: File
    private lateinit var scope: CoroutineScope

    @Before fun setUp() {
        dir = kotlin.io.path.createTempDirectory("settings").toFile()
        scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    }

    @After fun tearDown() {
        scope.cancel()
        dir.deleteRecursively()
    }

    private fun settings(): Settings {
        val store = PreferenceDataStoreFactory.create(scope = scope) { File(dir, "s.preferences_pb") }
        return Settings(store)
    }

    private val config = ServerConfig(listOf("kit.local", "192.168.1.5"), 8710, "ab".repeat(32), "tok-123", "Workshop server")

    @Test fun emptyByDefault() = runBlocking {
        assertNull(settings().server.first())
    }

    @Test fun saveRoundTrips() = runBlocking {
        val s = settings()
        s.save(config)
        assertEquals(config, s.server.first())
    }

    @Test fun theFingerprintCheckIsOnUntilTheUserSkipsIt() = runBlocking {
        val s = settings()
        assertFalse(s.skipsFingerprintCheck())
        s.setSkipFingerprintCheck(true)
        assertTrue(s.skipsFingerprintCheck())
        s.setSkipFingerprintCheck(false)
        assertFalse(s.skipsFingerprintCheck())
    }

    @Test fun forgettingAServerLeavesTheChoiceAboutTheCheck() = runBlocking {
        val s = settings()
        s.save(config)
        s.setSkipFingerprintCheck(true)
        s.clear()
        assertNull(s.server.first())
        assertTrue(s.skipsFingerprintCheck())
    }

    @Test fun saveReplacesAndClearRemoves() = runBlocking {
        val s = settings()
        s.save(config)
        val changed = config.copy(endpoints = listOf("other.local"), token = "new")
        s.save(changed)
        assertEquals(changed, s.server.first())
        s.clear()
        assertNull(s.server.first())
    }

    @Test fun aChangeIsStoredOnlyOverThePairingItIsAbout() = runBlocking {
        val s = settings()
        assertFalse("nothing stored", s.changeServer({ true }) { config })
        assertNull(s.server.first())
        s.save(config)
        assertFalse("another pairing", s.changeServer({ it.token == "gone" }) { it.copy(token = "") })
        assertEquals(config, s.server.first())
        assertTrue(s.changeServer({ it.token == config.token }) { it.copy(token = "") })
        assertEquals(config.copy(token = ""), s.server.first())
    }

    @Test fun anUnreadablePairingIsLoggedByItsKindOnlyAndNeverWrittenOver() = runBlocking {
        val store = realStore()
        val fingerprint = "cd".repeat(32)
        val broken = """{"endpoints":["192.0.2.77"],"port":8443,"fingerprint":"$fingerprint","token":"tok-SECRET","name":"x",}"""
        store.edit { it[stringPreferencesKey("server")] = broken }
        val s = Settings(store)
        ShadowLog.clear()
        assertNull(s.server.first())
        val lines = ShadowLog.getLogs().map { "${it.tag} ${it.msg} ${it.throwable?.stackTraceToString().orEmpty()}" }
        assertTrue("the kind of the error: $lines", lines.any { it.startsWith("Settings ") && "JsonDecodingException" in it })
        for (secret in listOf("tok-SECRET", "192.0.2.77", fingerprint)) assertTrue(secret, lines.none { secret in it })
        assertFalse(s.changeServer({ true }) { config })
        assertEquals(broken, store.data.first()[stringPreferencesKey("server")])
    }

    @Test fun theThemeIsNoneUntilChosenAndKeepsTheChoice() = runBlocking {
        val s = settings()
        assertNull(s.lookChoice.first())
        s.setLook(Look.Workbench)
        assertEquals(Look.Workbench, s.lookChoice.first())
        s.setLook(Look.Console)
        assertEquals(Look.Console, s.lookChoice.first())
        assertNull("the Hub's default is a separate value", s.hubLook.first())
    }

    @Test fun anUnknownStoredThemeIsNoChoice() = runBlocking {
        val store = PreferenceDataStoreFactory.create(scope = scope) { File(dir, "t.preferences_pb") }
        val s = Settings(store)
        for (bad in listOf("sepia", "Console", "")) {
            store.edit { it[stringPreferencesKey("look")] = bad }
            assertNull(bad, s.lookChoice.first())
        }
    }

    @Test fun theHubsLookIsKeptUntilTheHubIsForgotten() = runBlocking {
        val s = settings()
        s.save(config)
        s.setHubLook(Look.Palette)
        s.setLook(Look.Panes)
        assertEquals(Look.Palette, s.hubLook.first())
        s.clear()
        assertNull("the next Hub says its own", s.hubLook.first())
        assertEquals("the phone's own choice stays", Look.Panes, s.lookChoice.first())
    }

    @Test fun theThemeKeepsEmittingAfterAReadError() = runBlocking {
        val real = realStore()
        real.edit { it[stringPreferencesKey("look")] = "palette" }
        val s = Settings(failingOnce(real))
        assertEquals(listOf(null, Look.Palette), s.lookChoice.take(2).toList())
    }

    @Test fun anUnknownStoredAppearanceIsSystem() = runBlocking {
        val store = PreferenceDataStoreFactory.create(scope = scope) { File(dir, "u.preferences_pb") }
        val s = Settings(store)
        for (bad in listOf("sepia", "Dark", "")) {
            store.edit { it[stringPreferencesKey("appearance")] = bad }
            assertEquals(bad, Appearance.System, s.appearance.first())
        }
    }

    /** A store whose first collection fails with an IOException; later ones read [real]. */
    private fun failingOnce(real: DataStore<Preferences>) = object : DataStore<Preferences> {
        var failed = false
        override val data: Flow<Preferences> = flow {
            if (!failed) {
                failed = true
                throw IOException("unreadable")
            }
            emitAll(real.data)
        }
        override suspend fun updateData(transform: suspend (Preferences) -> Preferences) = real.updateData(transform)
    }

    private fun realStore() = PreferenceDataStoreFactory.create(scope = scope) { File(dir, "s.preferences_pb") }

    @Test fun theAppearanceKeepsEmittingAfterAReadError() = runBlocking {
        val real = realStore()
        real.edit { it[stringPreferencesKey("appearance")] = "dark" }
        val s = Settings(failingOnce(real))
        assertEquals(listOf(Appearance.System, Appearance.Dark), s.appearance.take(2).toList())
    }

    @Test fun thePairingFlowIsNotCaught() = runBlocking {
        val s = Settings(failingOnce(realStore()))
        try {
            s.server.first()
            throw AssertionError("a read error must reach the collector")
        } catch (e: IOException) {
            // the session's collector sees the error; only the one-shot startup read maps it to unpaired
        }
        assertNull(s.serverOrNull())
    }

    @Test fun theStartupReadOfAnUnreadableStoreIsUnpaired() = runBlocking {
        assertNull(Settings(failingOnce(realStore())).serverOrNull())
    }

    @Test fun appearanceIsSystemUntilChosenAndKeepsTheChoice() = runBlocking {
        val s = settings()
        assertEquals(Appearance.System, s.appearance.first())
        s.setAppearance(Appearance.Dark)
        assertEquals(Appearance.Dark, s.appearance.first())
        s.setAppearance(Appearance.Light)
        assertEquals(Appearance.Light, s.appearance.first())
        s.setAppearance(Appearance.System)
        assertEquals(Appearance.System, s.appearance.first())
    }
}
