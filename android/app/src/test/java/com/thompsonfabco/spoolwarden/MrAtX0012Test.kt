package com.thompsonfabco.spoolwarden

import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ipUrl
import com.thompsonfabco.spoolwarden.session.PairRouter
import com.thompsonfabco.spoolwarden.session.ServerSession
import com.thompsonfabco.spoolwarden.session.SessionWatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.OkHttpClient
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Test

/** RTA-X0012: a 403 `legacy_tokens_disabled` (Enterprise multi-user mode) asks for a user sign-in and keeps the pairing. */
class MrAtX0012Test {
    private val server = MockWebServer().apply { start() } // the Hub stand-in that answers the sign-in or API call
    private val sessionScope = CoroutineScope(SupervisorJob() + Dispatchers.Default.limitedParallelism(1)) // session's own scope

    @After fun tearDown() {
        sessionScope.cancel()
        server.close()
    }

    /** A screen call (search) through the app's interceptor; the Hub answers 403 with [error]. */
    private fun screenCall403(router: PairRouter, error: String, token: String = "device-tok"): ApiError {
        server.enqueue(MockResponse(code = 403, body = """{"error":"$error"}"""))
        val client = OkHttpClient.Builder().addInterceptor(SessionWatcher(router, onOffline = {})).build()
        val api = Api(client, { server.ipUrl("/").toString().trimEnd('/') }, { token })
        return assertThrows(ApiError::class.java) { runBlocking { api.search("pla", false) } }
    }

    private fun answer403(error: String): ApiError = screenCall403(PairRouter(), error)

    private fun sessionWith(router: PairRouter, configs: MutableStateFlow<ServerConfig?>) = ServerSession(
        scope = sessionScope,
        configs = configs,
        save = { configs.value = it },
        discover = { emptyList() },
        router = router,
        clientFor = { OkHttpClient() },
        localNetworkGranted = { true },
    )

    @Test fun legacyTokensDisabledOpensSignInAndKeepsTheToken() {
        val err = answer403("legacy_tokens_disabled")
        assertEquals(403, err.status)
        assertEquals("legacy_tokens_disabled", err.code)

        val router = PairRouter()
        val configs = MutableStateFlow<ServerConfig?>(ServerConfig(listOf("127.0.0.1"), server.port, "fp", "device-tok", "Hub"))
        val session = sessionWith(router, configs)
        runBlocking { withTimeout(WAIT_MS) { session.config.first { it != null } } } // the session has read the pairing
        router.report(err)

        assertEquals(1, router.loginRequests.value) // the navigation host opens EnterpriseLogin by this
        assertEquals(0, router.pairAgainRequests.value) // the pairing graph stays closed
        assertNull(router.notice.value) // not Unpaired: the session never forgets the token
        assertFalse(session.sessionExpired.value)
        assertEquals("device-tok", session.config.value?.token)
    }

    @Test fun plainForbiddenDoesNotOpenSignIn() {
        val err = answer403("forbidden")
        val router = PairRouter()
        router.report(err)
        assertEquals(0, router.loginRequests.value)
        assertEquals(0, router.requests.value)
        assertNull(router.notice.value)
    }

    @Test fun anyScreenCallRefusedForTheDeviceTokenOpensSignIn() {
        val router = PairRouter()
        router.currentToken = { "device-tok" }
        val err = screenCall403(router, "legacy_tokens_disabled") // no screen reports it: the interceptor alone routes
        assertEquals("legacy_tokens_disabled", err.code)
        assertEquals(1, router.loginRequests.value) // the navigation host opens EnterpriseLogin by this
        assertEquals(0, router.requests.value) // not a reason to pair
        assertEquals(0, router.pairAgainRequests.value)
        assertNull(router.notice.value)
    }

    @Test fun aLaterRefusedCallAsksAgainAfterTheSignInWasClosed() {
        val router = PairRouter()
        screenCall403(router, "legacy_tokens_disabled")
        screenCall403(router, "legacy_tokens_disabled") // e.g. the Spools list after the user closed the sign-in
        assertEquals(2, router.loginRequests.value) // above the host's handled count: the sign-in opens again
    }

    @Test fun plainForbiddenThroughTheInterceptorDoesNotOpenSignIn() {
        val router = PairRouter()
        screenCall403(router, "forbidden")
        assertEquals(0, router.loginRequests.value)
        assertEquals(0, router.requests.value)
        assertNull(router.notice.value)
    }

    @Test fun aRefusalForAnOldTokenIsIgnored() {
        val router = PairRouter()
        router.currentToken = { "new-tok" } // re-paired since the request was sent
        screenCall403(router, "legacy_tokens_disabled", token = "device-tok")
        assertEquals(0, router.loginRequests.value)
    }
}
