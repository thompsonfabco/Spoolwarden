package com.thompsonfabco.spoolwarden

import android.net.Uri
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.data.SettingsStore
import com.thompsonfabco.spoolwarden.data.UserSession
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ipUrl
import com.thompsonfabco.spoolwarden.session.PairRouter
import com.thompsonfabco.spoolwarden.session.ServerSession
import com.thompsonfabco.spoolwarden.session.SessionWatcher
import com.thompsonfabco.spoolwarden.ui.auth.EnterpriseLoginViewModel
import com.thompsonfabco.spoolwarden.ui.auth.SignInStep
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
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
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import okhttp3.OkHttpClient
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

/**
 * RTA-X0040: a sign-in answer without a token (NEED) or with a restricted session is never applied as a full session.
 * A NEED the app can answer with a code goes through `/api/auth/mfa/verify`; a session that must change its password
 * gets the change-password step (`/api/auth/change-password` with that session's token), then signs in again.
 */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
class MrAtX0040Test {
    private val answers = LinkedBlockingQueue<MockResponse>() // the stand-in's answers to sign-in calls, in order
    private val seen = LinkedBlockingQueue<RecordedRequest>() // the sign-in calls (/api/auth/...) the stand-in got
    private val server = MockWebServer().apply { // the Hub stand-in; the session's own probes get no sign-in answer
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                if (!request.url.encodedPath.startsWith("/api/auth/")) return MockResponse(code = 404)
                seen += request
                return answers.poll(WAIT_MS, TimeUnit.MILLISECONDS) ?: MockResponse(code = 500)
            }
        }
        start()
    }
    private val sessionScope = CoroutineScope(SupervisorJob() + Dispatchers.Default.limitedParallelism(1)) // session's own scope
    private val configs = MutableStateFlow<ServerConfig?>(null) // the stored pairing, read back to see what was applied
    private val savedSessions = mutableListOf<UserSession>() // user sessions the view model stored
    private val router = PairRouter() // the app-wide pairing signals, watched by the API client like in the app
    private lateinit var vm: EnterpriseLoginViewModel // the view model under test, built in setUp

    private val secondStepText = // the text for an answer that needs a second sign-in step the app cannot take
        "This account needs a second sign-in step (multi-factor). The app cannot complete it yet. Finish it on the Hub web page."
    private val setupText = // the text for an account that must finish setup on the Hub web page
        "This account must finish setup (change password or enrol multi-factor) on the Hub web page before it can sign in here."
    private val changeText = "You must change your password before signing in." // the change-password step's text
    private val codeOptions = // the NEED options the Hub sends for an account with an authenticator app
        """[{"provider_id":"totp","fields":["code"]},{"provider_id":"recovery","fields":["recovery_code"]}]"""
    private val fullSession = // a full session answer for alice
        """{"token":"full-tok","user":{"id":"u1","username":"alice"},"role":"operator","permissions":["spools:write"]}"""

    @Before fun setUp() {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        configs.value = ServerConfig(listOf("127.0.0.1"), server.port, "fp", "device-tok", "Hub")
        val baseUrl = server.ipUrl("/").toString().trimEnd('/')
        val session = ServerSession(
            scope = sessionScope,
            configs = configs,
            save = { configs.value = it },
            discover = { emptyList() },
            router = router,
            clientFor = { OkHttpClient() },
            localNetworkGranted = { true },
        )
        runBlocking { withTimeout(WAIT_MS) { session.config.first { it != null } } }
        val settings = object : SettingsStore {
            override suspend fun save(config: ServerConfig) {}
            override suspend fun clear() {}
            override suspend fun saveUserSession(session: UserSession) {
                savedSessions += session
            }
        }
        val client = OkHttpClient.Builder().addInterceptor(SessionWatcher(router, onOffline = {})).build()
        vm = EnterpriseLoginViewModel(Api(client, { baseUrl }, { configs.value?.token }), session, settings)
    }

    @After fun tearDown() {
        sessionScope.cancel()
        server.close()
        Dispatchers.resetMain()
    }

    private fun respond(body: String, code: Int = 200) {
        answers += MockResponse(code = code, body = body)
    }

    private fun settle() {
        runBlocking { withTimeout(WAIT_MS) { vm.state.first { !it.busy } } }
    }

    private fun signIn() {
        vm.loginWithPassword("alice", "pw") {}
        settle()
    }

    private fun callback() {
        val state = Uri.parse(vm.buildBrowserAuthUrl("http://hub")).getQueryParameter("state")!!
        vm.handleAuthCallback(Uri.parse("${EnterpriseLoginViewModel.CALLBACK_URI}?code=c1&state=$state")) {}
        settle()
    }

    private fun take(): RecordedRequest = seen.poll(WAIT_MS, TimeUnit.MILLISECONDS)!!

    private fun RecordedRequest.json() = Json.parseToJsonElement(body!!.utf8()).jsonObject

    private fun assertNothingApplied() {
        assertEquals("device-tok", configs.value?.token)
        assertTrue(savedSessions.isEmpty())
    }

    private fun awaitApplied(token: String) {
        runBlocking { withTimeout(WAIT_MS) { configs.first { it?.token == token } } }
    }

    @Test fun needAnswerOpensTheCodeStep() {
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","pending_ref":"p1","options":$codeOptions}""")
        signIn()
        assertEquals(SignInStep.Code, vm.state.value.step)
        assertNull(vm.state.value.error)
        assertTrue(vm.state.value.mfaRequired)
        assertNothingApplied()
    }

    @Test fun aCodeIsCheckedThroughMfaVerifyAndTheSessionApplied() {
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","pending_ref":"p1","options":$codeOptions}""")
        signIn()
        take()
        respond(fullSession)
        val done = MutableStateFlow(false)
        vm.verifyCode(" 123456 ") { done.value = true }
        awaitApplied("full-tok")
        runBlocking { withTimeout(WAIT_MS) { done.first { it } } }
        val sent = take()
        assertEquals("/api/auth/mfa/verify", sent.url.encodedPath)
        assertEquals("p1", sent.json()["mfa_token"]?.jsonPrimitive?.content)
        assertEquals("123456", sent.json()["code"]?.jsonPrimitive?.content)
        assertNull(sent.headers["Authorization"])
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        assertEquals(listOf(UserSession("alice", "operator", listOf("spools:write"))), savedSessions)
    }

    @Test fun aWrongCodeKeepsTheCodeStep() {
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","options":$codeOptions}""")
        signIn()
        respond("""{"error":"invalid_mfa_code","message":"invalid MFA code","code":"invalid_mfa_code"}""", code = 401)
        vm.verifyCode("000000") {}
        settle()
        assertEquals(SignInStep.Code, vm.state.value.step)
        assertEquals("invalid MFA code", vm.state.value.error)
        assertNothingApplied()
        assertEquals(0, router.requests.value) // a refused code is not a lost pairing
    }

    @Test fun aCodeSubmissionIgnoresQueuedSubmitAndCancelActions() {
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","options":$codeOptions}""")
        signIn()
        take()

        vm.verifyCode("123456") {}
        assertTrue(vm.state.value.busy)
        assertEquals("/api/auth/mfa/verify", take().url.encodedPath)
        // Keep the first response pending while a second input event from the same screen arrives.
        vm.verifyCode("000000") {}
        vm.cancelStep()
        assertTrue(vm.state.value.busy)
        assertEquals(SignInStep.Code, vm.state.value.step)
        assertNull(seen.poll(1, TimeUnit.SECONDS))

        respond(fullSession)
        awaitApplied("full-tok")
        settle()
        assertEquals(listOf(UserSession("alice", "operator", listOf("spools:write"))), savedSessions)
    }

    @Test fun anExpiredSecondStepGoesBackToTheSignInForm() {
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","options":$codeOptions}""")
        signIn()
        respond("""{"error":"invalid_mfa_token","message":"invalid or expired MFA challenge","code":"invalid_mfa_token"}""", code = 401)
        vm.verifyCode("123456") {}
        settle()
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        assertEquals("invalid or expired MFA challenge", vm.state.value.error)
        assertNothingApplied()
    }

    @Test fun anEmptyCodeIsNotSent() {
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","options":$codeOptions}""")
        signIn()
        vm.verifyCode("  ") {}
        assertEquals("Enter the code.", vm.state.value.error)
        assertEquals(1, seen.size)
    }

    @Test fun aNeedTheAppCannotAnswerWithACodeIsHeldBack() {
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","options":[{"provider_id":"webauthn","fields":[]}]}""")
        signIn()
        assertEquals(secondStepText, vm.state.value.error)
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        assertNothingApplied()
    }

    @Test fun challengeAnswerIsHeldBackToo() {
        respond("""{"state":"CHALLENGE","pending_ref":"p2","challenge":{"provider_id":"x","input_kind":"code"},"options":[]}""")
        signIn()
        assertEquals(secondStepText, vm.state.value.error)
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        assertNothingApplied()
    }

    @Test fun restrictedSessionAnswerOpensTheChangePasswordStep() {
        respond(
            """{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","permissions":[],
               "client":"android","must_change_password":true,"restrictions":["change_password"]}""",
        )
        signIn()
        assertEquals(SignInStep.ChangePassword, vm.state.value.step)
        assertEquals(changeText, vm.state.value.error)
        assertTrue(vm.state.value.passwordChangeRequired)
        assertNothingApplied()
    }

    @Test fun aChangeUsesTheRestrictedTokenThenSignsInAgainWithTheNewPassword() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","restrictions":["change_password"]}""")
        signIn()
        take()
        respond("""{"ok":true}""")
        respond("""{"logged_out":true}""")
        respond(fullSession)
        val done = MutableStateFlow(false)
        vm.changePassword("pw", "new-pw-1", "new-pw-1") { done.value = true }
        awaitApplied("full-tok")
        runBlocking { withTimeout(WAIT_MS) { done.first { it } } }
        val change = take()
        assertEquals("/api/auth/change-password", change.url.encodedPath)
        assertEquals("Bearer user-tok", change.headers["Authorization"])
        assertEquals("pw", change.json()["current_password"]?.jsonPrimitive?.content)
        assertEquals("new-pw-1", change.json()["new_password"]?.jsonPrimitive?.content)
        val logout = take()
        assertEquals("/api/auth/logout", logout.url.encodedPath)
        assertEquals("Bearer user-tok", logout.headers["Authorization"])
        val login = take()
        assertEquals("/api/auth/login", login.url.encodedPath)
        assertEquals("alice", login.json()["username"]?.jsonPrimitive?.content)
        assertEquals("new-pw-1", login.json()["password"]?.jsonPrimitive?.content)
        assertEquals(listOf(UserSession("alice", "operator", listOf("spools:write"))), savedSessions)
    }

    @Test fun aSignInAfterTheChangeThatNeedsACodeOpensTheCodeStep() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","restrictions":["change_password"]}""")
        signIn()
        respond("""{"ok":true}""")
        respond("""{"logged_out":true}""")
        respond("""{"state":"NEED","mfa_required":true,"mfa_token":"p9","options":$codeOptions}""")
        vm.changePassword("pw", "new-pw-1", "new-pw-1") {}
        runBlocking { withTimeout(WAIT_MS) { vm.state.first { !it.busy && it.step == SignInStep.Code } } }
        assertNothingApplied()
    }

    @Test fun mismatchedNewPasswordsAreNotSent() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","must_change_password":true}""")
        signIn()
        vm.changePassword("pw", "new-pw-1", "new-pw-2") {}
        assertEquals("New passwords do not match.", vm.state.value.error)
        vm.changePassword("", "new-pw-1", "new-pw-1") {}
        assertEquals("Enter your current and new password.", vm.state.value.error)
        assertEquals(1, seen.size)
        assertEquals(SignInStep.ChangePassword, vm.state.value.step)
    }

    @Test fun aRefusedChangeKeepsTheStepAndIsNotALostPairing() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","must_change_password":true}""")
        signIn()
        respond("""{"error":"unauthorized","message":"current password is incorrect"}""", code = 401)
        vm.changePassword("wrong", "new-pw-1", "new-pw-1") {}
        settle()
        assertEquals(SignInStep.ChangePassword, vm.state.value.step)
        assertEquals("current password is incorrect", vm.state.value.error)
        assertNothingApplied()
        assertEquals(0, router.requests.value)
    }

    @Test fun aPasswordChangeSubmissionIgnoresAnotherSubmitWhileBusy() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","must_change_password":true}""")
        signIn()
        take()

        vm.changePassword("pw", "new-pw-1", "new-pw-1") {}
        assertTrue(vm.state.value.busy)
        assertEquals("/api/auth/change-password", take().url.encodedPath)
        // The Hub has not replied to the first submit when the second event arrives.
        vm.changePassword("pw", "new-pw-2", "new-pw-2") {}
        assertNull(seen.poll(1, TimeUnit.SECONDS))

        respond("""{"error":"unauthorized","message":"current password is incorrect"}""", code = 401)
        settle()
        assertEquals(SignInStep.ChangePassword, vm.state.value.step)
        assertNothingApplied()
    }

    @Test fun anExpiredPasswordChangeSessionReturnsToSignIn() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","must_change_password":true}""")
        signIn()
        take()
        respond("""{"error":"session_expired"}""", code = 401)
        vm.changePassword("pw", "new-pw-1", "new-pw-1") {}
        settle()

        assertEquals("/api/auth/change-password", take().url.encodedPath)
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        assertEquals("Your session has expired. Sign in again to continue.", vm.state.value.error)
        assertFalse(vm.state.value.passwordChangeRequired)
        assertNothingApplied()
        // A queued action from the expired form must never send its old restricted token.
        vm.changePassword("pw", "new-pw-1", "new-pw-1") {}
        respond(fullSession)
        vm.loginWithPassword("alice", "pw") {}
        awaitApplied("full-tok")
        assertEquals("/api/auth/login", take().url.encodedPath)
    }

    @Test fun cancelLeavesTheStepAndSignsTheRestrictedSessionOut() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","must_change_password":true}""")
        signIn()
        take()
        respond("""{"logged_out":true}""")
        vm.cancelStep()
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        val logout = take()
        assertEquals("/api/auth/logout", logout.url.encodedPath)
        assertEquals("Bearer user-tok", logout.headers["Authorization"])
        assertNothingApplied()
    }

    @Test fun mfaEnrolRequiredSessionAnswerIsNotApplied() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","mfa_enroll_required":true}""")
        signIn()
        assertEquals(setupText, vm.state.value.error)
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        assertNothingApplied()
    }

    @Test fun pkceAnswerRestrictedOnlyByPasskeyEnrolmentIsHeldBack() {
        // the exchange answer shape of the Hub (routes_enterprise.py _format_session_outcome, exchange_shape)
        respond(
            """{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","permissions":[],
               "must_change_password":false,"phr_enroll_required":true,"restrictions":["enrol_phr"]}""",
        )
        callback()
        assertEquals(setupText, vm.state.value.error)
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        assertNothingApplied()
    }

    @Test fun pkceAnswersGetTheSameSteps() {
        respond("""{"state":"NEED","mfa_required":true,"pending_ref":"p3","options":$codeOptions}""")
        callback()
        assertEquals(SignInStep.Code, vm.state.value.step)
        assertNothingApplied()

        respond(
            """{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","must_change_password":true,
               "restrictions":["change_password"]}""",
        )
        callback()
        assertEquals(SignInStep.ChangePassword, vm.state.value.step)
        assertEquals(changeText, vm.state.value.error)
        assertNothingApplied()
        repeat(2) { take() }

        // the browser sign-in typed no name here: the new sign-in uses the name the Hub answered
        respond("""{"ok":true}""")
        respond("""{"logged_out":true}""")
        respond(fullSession)
        vm.changePassword("pw", "new-pw-1", "new-pw-1") {}
        awaitApplied("full-tok")
        repeat(2) { take() }
        assertEquals("alice", take().json()["username"]?.jsonPrimitive?.content)
    }

    @Test fun normalSessionAnswerStillAppliesTheToken() {
        respond("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","permissions":["spools:write"]}""")
        val done = MutableStateFlow(false)
        vm.loginWithPassword("alice", "pw") { done.value = true }
        awaitApplied("user-tok")
        runBlocking { withTimeout(WAIT_MS) { done.first { it } } }
        assertFalse(vm.state.value.mfaRequired)
        assertEquals(listOf(UserSession("alice", "operator", listOf("spools:write"))), savedSessions)
    }
}
