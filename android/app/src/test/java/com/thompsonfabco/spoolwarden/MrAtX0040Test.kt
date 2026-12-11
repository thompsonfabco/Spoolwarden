package com.thompsonfabco.spoolwarden

import android.net.Uri
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.data.SettingsStore
import com.thompsonfabco.spoolwarden.data.UserSession
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ipUrl
import com.thompsonfabco.spoolwarden.session.PairRouter
import com.thompsonfabco.spoolwarden.session.ServerSession
import com.thompsonfabco.spoolwarden.ui.auth.EnterpriseLoginViewModel
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import kotlinx.coroutines.withTimeout
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.OkHttpClient
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

/** RTA-X0040: a sign-in answer without a token (NEED) or with a restricted session is held back, never applied. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
class MrAtX0040Test {
    private val server = MockWebServer().apply { start() } // the Hub stand-in that answers the sign-in or API call
    private val sessionScope = CoroutineScope(SupervisorJob() + Dispatchers.Default.limitedParallelism(1)) // session's own scope
    private val configs = MutableStateFlow<ServerConfig?>(null) // the stored pairing, read back to see what was applied
    private val savedSessions = mutableListOf<UserSession>() // user sessions the view model stored
    private lateinit var vm: EnterpriseLoginViewModel // the view model under test, built in setUp

    private val secondStepText = // the text for an answer that needs a second sign-in step
        "This account needs a second sign-in step (multi-factor). The app cannot complete it yet. Finish it on the Hub web page."
    private val setupText = // the text for an account that must finish setup on the Hub web page
        "This account must finish setup (change password or enrol multi-factor) on the Hub web page before it can sign in here."

    @Before fun setUp() {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        configs.value = ServerConfig(listOf("127.0.0.1"), server.port, "fp", "device-tok", "Hub")
        val baseUrl = server.ipUrl("/").toString().trimEnd('/')
        val session = ServerSession(
            scope = sessionScope,
            configs = configs,
            save = { configs.value = it },
            discover = { emptyList() },
            router = PairRouter(),
            clientFor = { OkHttpClient() },
            localNetworkGranted = { true },
        )
        val settings = object : SettingsStore {
            override suspend fun save(config: ServerConfig) {}
            override suspend fun clear() {}
            override suspend fun saveUserSession(session: UserSession) {
                savedSessions += session
            }
        }
        vm = EnterpriseLoginViewModel(Api(OkHttpClient(), { baseUrl }, { null }), session, settings)
    }

    @After fun tearDown() {
        sessionScope.cancel()
        server.close()
        Dispatchers.resetMain()
    }

    private fun respond(body: String) = server.enqueue(MockResponse(code = 200, body = body))

    private fun signIn() {
        vm.loginWithPassword("alice", "pw") {}
        runBlocking { withTimeout(5_000) { vm.state.first { !it.busy && it.error != null } } }
    }

    private fun callback() {
        val state = Uri.parse(vm.buildBrowserAuthUrl("http://hub")).getQueryParameter("state")!!
        vm.handleAuthCallback(Uri.parse("${EnterpriseLoginViewModel.CALLBACK_URI}?code=c1&state=$state")) {}
        runBlocking { withTimeout(5_000) { vm.state.first { !it.busy && it.error != null } } }
    }

    private fun assertNothingApplied() {
        assertEquals("device-tok", configs.value?.token)
        assertTrue(savedSessions.isEmpty())
    }

    @Test fun needAnswerDecodesAndShowsTheSecondStepText() {
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","pending_ref":"p1","options":["totp"]}""")
        signIn()
        assertEquals(secondStepText, vm.state.value.error)
        assertTrue(vm.state.value.mfaRequired)
        assertNothingApplied()
    }

    @Test fun challengeAnswerIsHeldBackToo() {
        respond("""{"state":"CHALLENGE","pending_ref":"p2","challenge":{"provider_id":"x","input_kind":"code"},"options":[]}""")
        signIn()
        assertEquals(secondStepText, vm.state.value.error)
        assertNothingApplied()
    }

    @Test fun restrictedSessionAnswerIsNotApplied() {
        respond(
            """{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","permissions":[],
               "client":"android","must_change_password":true,"restrictions":["change_password"]}""",
        )
        signIn()
        assertEquals(setupText, vm.state.value.error)
        assertTrue(vm.state.value.passwordChangeRequired)
        assertNothingApplied()
    }

    @Test fun mfaEnrolRequiredSessionAnswerIsNotApplied() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","mfa_enroll_required":true}""")
        signIn()
        assertEquals(setupText, vm.state.value.error)
        assertNothingApplied()
    }

    @Test fun pkceAnswersAreHeldBackTheSameWay() {
        respond("""{"state":"NEED","mfa_required":true,"pending_ref":"p3","options":[]}""")
        callback()
        assertEquals(secondStepText, vm.state.value.error)
        assertNothingApplied()

        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","must_change_password":true}""")
        callback()
        assertEquals(setupText, vm.state.value.error)
        assertNothingApplied()
    }

    @Test fun normalSessionAnswerStillAppliesTheToken() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","permissions":["spools:write"]}""")
        var done = false
        vm.loginWithPassword("alice", "pw") { done = true }
        runBlocking { withTimeout(5_000) { configs.first { it?.token == "user-tok" } } }
        assertTrue(done)
        assertFalse(vm.state.value.mfaRequired)
        assertEquals(listOf(UserSession("alice", "operator", listOf("spools:write"))), savedSessions)
    }
}
