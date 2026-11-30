package com.thompsonfabco.filamentkit.session

import com.thompsonfabco.filamentkit.net.Api
import com.thompsonfabco.filamentkit.net.ApiError
import com.thompsonfabco.filamentkit.net.UNPAIR_TIMEOUT_S
import com.thompsonfabco.filamentkit.net.ipUrl
import java.io.IOException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.async
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.yield
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.SocketEffect
import okhttp3.OkHttpClient
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Forget Hub: one at a time with a busy state, a 401 for the forgotten token no longer reaches the session, and the steps
 * as Settings runs them ([forgetSteps]): stale token, then the Hub's revoke, then this phone forgets, whatever the Hub does.
 */
class ForgettingTest {
    private val server = MockWebServer().apply { start() }

    @After fun tearDown() = server.close()

    @Test fun aSecondForgetWhileTheFirstWaitsForTheHubDoesNothing() = runBlocking {
        val gate = ForgetGate()
        val hubAnswers = CompletableDeferred<Unit>()
        var runs = 0
        val first = async { gate.run { runs++; hubAnswers.await() } }
        yield()
        assertTrue("busy while the Hub is asked", gate.busy.value)
        assertFalse("the second tap does not run", gate.run { runs++ })
        hubAnswers.complete(Unit)
        assertTrue(first.await())
        assertFalse("not busy once done", gate.busy.value)
        assertEquals(1, runs)
        assertTrue("a later Forget runs again", gate.run { runs++ })
        assertEquals(2, runs)
    }

    @Test fun theGateIsFreeAgainWhenTheForgetFails() {
        val gate = ForgetGate()
        assertThrows(IllegalStateException::class.java) { runBlocking { gate.run { error("boom") } } }
        assertFalse(gate.busy.value)
    }

    @Test fun aCallInFlightWithTheForgottenTokenDoesNotRouteTheSession() = runBlocking {
        val router = PairRouter()
        var token: String? = "tok"
        router.currentToken = { token }
        val client = OkHttpClient.Builder().addInterceptor(SessionWatcher(router, onOffline = {})).build()
        val api = Api(client, { server.ipUrl("/").toString().trimEnd('/') }, { "tok" })
        router.ignoreToken("tok")
        server.enqueue(MockResponse(code = 401, body = """{"error":"unauthorized","message":"Token revoked"}"""))
        val e = assertThrows(ApiError::class.java) { runBlocking { api.search("grey", false) } }
        router.report(e)
        assertNull("no notice, so the session writes nothing back", router.notice.value)
        assertEquals(0, router.requests.value)
        token = "new"                                           // paired again: its 401 counts as usual
        router.unauthorized("new")
        assertEquals(PairNotice.Unpaired("new"), router.notice.value)
    }

    @Test fun noTokenChangesNothing() {
        val router = PairRouter()
        router.currentToken = { "tok" }
        router.ignoreToken(null)
        router.unauthorized("tok")
        assertEquals(PairNotice.Unpaired("tok"), router.notice.value)
    }

    private fun api() = Api(OkHttpClient(), { server.ipUrl("/").toString().trimEnd('/') }, { "tok" })

    @Test fun theStepsRunStaleTokenThenRevokeThenForgetOnThePhone() = runBlocking {
        val order = mutableListOf<String>()
        forgetSteps(
            api = api(), baseUrl = { "https://hub.test:8710" }, ignore = { order += "ignore" },
            clearLocal = { order += "clear" }, revoke = { _, url -> order += "revoke $url"; true },
        )
        assertEquals(listOf("ignore", "revoke https://hub.test:8710", "clear"), order)
    }

    @Test fun thePhoneForgetsAfterTheRevokeThrowsOrIsRefused() = runBlocking {
        val order = mutableListOf<String>()
        forgetSteps(api = api(), baseUrl = { "x" }, ignore = {}, clearLocal = { order += "clear" },
            revoke = { _, _ -> order += "revoke"; throw IOException("no route") })
        forgetSteps(api = api(), baseUrl = { "x" }, ignore = {}, clearLocal = { order += "clear" },
            revoke = { _, _ -> order += "revoke"; false })
        assertEquals(listOf("revoke", "clear", "revoke", "clear"), order)
    }

    @Test fun withNoHubPairedOnlyThePhoneForgets() = runBlocking {
        val order = mutableListOf<String>()
        forgetSteps(api = null, baseUrl = { error("not asked") }, ignore = { order += "ignore" }, clearLocal = { order += "clear" },
            revoke = { _, _ -> order += "revoke"; true })
        assertEquals(listOf("clear"), order)
    }

    @Test fun aHubThatTakesTheRequestButNeverAnswersHoldsForgetAtMostItsTimeLimit() = runBlocking {
        server.enqueue(MockResponse.Builder().onResponseStart(SocketEffect.Stall).build())
        var cleared = false
        val started = System.nanoTime()
        forgetSteps(api = api(), baseUrl = { server.ipUrl("/").toString().trimEnd('/') }, ignore = {}, clearLocal = { cleared = true })
        val seconds = (System.nanoTime() - started) / 1e9
        assertTrue("forgotten on the phone", cleared)
        assertEquals("the Hub took the request", 1, server.requestCount)
        assertTrue("waited $seconds s for a Hub that never answers", seconds < UNPAIR_TIMEOUT_S + 1.5)
    }
}
