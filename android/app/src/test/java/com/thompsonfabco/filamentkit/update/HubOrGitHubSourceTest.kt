package com.thompsonfabco.filamentkit.update

import com.thompsonfabco.filamentkit.net.ApiError
import com.thompsonfabco.filamentkit.net.ServerInfo
import java.io.File
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

/** S-16 "Use GitHub when the Hub can't answer": off, the GitHub path is never asked, for a check or a download. */
class HubOrGitHubSourceTest {
    @get:Rule val tmp = TemporaryFolder()

    private class Source(private val github: Boolean, var fail: Exception? = null) : UpdateSource {
        var infoCalls = 0
        var downloads = 0
        override val isGitHub: Boolean get() = github
        override suspend fun info(): ServerInfo {
            infoCalls++
            fail?.let { throw it }
            return ServerInfo("kit", "1.0", 1, "7")
        }
        override suspend fun downloadApk(to: File, onProgress: (Long, Long) -> Unit) {
            downloads++
            fail?.let { throw it }
        }
    }

    private var useGitHub = true

    private fun chosen(hub: UpdateSource?, withGitHub: UpdateSource) =
        HubOrGitHubSource(hub = { hub }, withGitHub = withGitHub, useGitHub = { useGitHub })

    @Test fun offTheGitHubPathIsNeverCalledEvenWhenTheHubFails() {
        useGitHub = false
        val hub = Source(github = false, fail = ApiError(0, "offline", "down"))
        val github = Source(github = true)
        val s = chosen(hub, github)
        val e = assertThrows(ApiError::class.java) { runBlocking { s.info() } }
        assertEquals("offline", e.code)
        assertThrows(ApiError::class.java) { runBlocking { s.downloadApk(File(tmp.root, "a.apk")) { _, _ -> } } }
        assertEquals(1, hub.infoCalls)
        assertEquals(0, github.infoCalls)
        assertEquals(0, github.downloads)
    }

    @Test fun offWithNoHubPairedThereIsNobodyToAsk() {
        useGitHub = false
        val github = Source(github = true)
        val s = chosen(null, github)
        val e = assertThrows(ApiError::class.java) { runBlocking { s.info() } }
        assertEquals("offline", e.code)
        assertEquals(0, github.infoCalls)
    }

    @Test fun offTheHubAnswersAndTheResultIsNotFromGitHub() = runBlocking {
        useGitHub = false
        val hub = Source(github = false)
        val github = Source(github = true)
        val s = chosen(hub, github)
        assertEquals("7", s.info().apkVersion)
        s.downloadApk(File(tmp.root, "a.apk")) { _, _ -> }
        assertFalse(s.isGitHub)
        assertEquals(1, hub.downloads)
        assertEquals(0, github.infoCalls + github.downloads)
    }

    @Test fun onTheHubThenGitHubPathIsUsed() = runBlocking {
        val hub = Source(github = false)
        val withGitHub = Source(github = true)
        val s = chosen(hub, withGitHub)
        s.info()
        s.downloadApk(File(tmp.root, "a.apk")) { _, _ -> }
        assertTrue(s.isGitHub)
        assertEquals(1, withGitHub.infoCalls)
        assertEquals(1, withGitHub.downloads)
        assertEquals(0, hub.infoCalls)
    }

    @Test fun gitHubsOfferIsNotDownloadedOnceTheSwitchIsOffNorFetchedFromTheHub() {
        val hub = Source(github = false)
        val withGitHub = Source(github = true)
        val s = chosen(hub, withGitHub)
        runBlocking { s.info() }
        useGitHub = false
        val e = assertThrows(ApiError::class.java) { runBlocking { s.downloadApk(File(tmp.root, "a.apk")) { _, _ -> } } }
        assertEquals("not_found", e.code)
        assertEquals("the Hub did not make the offer", 0, hub.downloads)
        assertEquals("GitHub is off", 0, withGitHub.downloads)
    }

    @Test fun theDownloadComesFromTheSourceOfTheLastOfferNotFromTheSwitchAtInstall() = runBlocking {
        val hub = Source(github = false)
        val withGitHub = Source(github = true)
        val s = chosen(hub, withGitHub)
        s.info()                    // GitHub's offer
        useGitHub = false
        s.info()                    // the Hub's offer
        useGitHub = true            // on again before Install
        s.downloadApk(File(tmp.root, "a.apk")) { _, _ -> }
        assertFalse(s.isGitHub)
        assertEquals(1, hub.downloads)
        assertEquals(0, withGitHub.downloads)
    }

    @Test fun theHubsAnswerOnTheGitHubPathIsDownloadedFromTheHub() = runBlocking {
        val hub = Source(github = false)
        val withGitHub = Source(github = false)      // the Hub answered first on the path with GitHub
        val s = chosen(hub, withGitHub)
        s.info()
        s.downloadApk(File(tmp.root, "a.apk")) { _, _ -> }
        assertEquals(1, hub.downloads)
        assertEquals(0, withGitHub.downloads)
    }
}
