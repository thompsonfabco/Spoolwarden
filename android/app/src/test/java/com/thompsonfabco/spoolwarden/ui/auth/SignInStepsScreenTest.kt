package com.thompsonfabco.spoolwarden.ui.auth

import android.os.Build
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextInput
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.data.SettingsStore
import com.thompsonfabco.spoolwarden.data.UserSession
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ipUrl
import com.thompsonfabco.spoolwarden.session.PairRouter
import com.thompsonfabco.spoolwarden.session.ServerSession
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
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
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** RTA-X0040: the sign-in screen shows the code step and the change-password step the view model opens. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class SignInStepsScreenTest {
    @get:Rule val rule = createComposeRule() // drives the sign-in screen

    private val answers = MutableStateFlow<Map<String, String>>(emptyMap()) // the Hub stand-in's answer per path
    private val seen = LinkedBlockingQueue<RecordedRequest>() // the sign-in calls (/api/auth/...) the stand-in got
    private val server = MockWebServer().apply { // answers by path, so the screen's own /api/info read takes no answer
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.url.encodedPath
                if (path.startsWith("/api/auth/")) seen += request
                return MockResponse(code = 200, body = answers.value[path] ?: """{"name":"Hub","api":1}""")
            }
        }
        start()
    }
    private val sessionScope = CoroutineScope(SupervisorJob() + Dispatchers.Default.limitedParallelism(1)) // session's own scope
    private val configs = MutableStateFlow<ServerConfig?>(null) // the stored pairing
    private lateinit var vm: EnterpriseLoginViewModel // the view model behind the screen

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
            override suspend fun saveUserSession(session: UserSession) {}
        }
        vm = EnterpriseLoginViewModel(Api(OkHttpClient(), { baseUrl }, { null }), session, settings)
    }

    @After fun tearDown() {
        sessionScope.cancel()
        server.close()
        Dispatchers.resetMain()
    }

    private fun show() {
        rule.setContent {
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                EnterpriseLoginScreen(viewModel = vm, hubBaseUrl = "http://hub", onSignedIn = {})
            }
        }
        rule.waitForIdle()
    }

    private fun signIn(answer: String) {
        answers.value = mapOf("/api/auth/login" to answer)
        show()
        rule.onNodeWithText("Username").performTextInput("alice")
        rule.onNodeWithText("Password").performTextInput("pw")
        rule.onNodeWithText("Sign in").performClick()
        rule.waitUntil(WAIT_MS) { !vm.state.value.busy && vm.state.value.step != SignInStep.Credentials }
        seen.poll(WAIT_MS, TimeUnit.MILLISECONDS)
        rule.waitForIdle()
    }

    @Test fun theCodeStepAsksForTheCodeAndSendsIt() {
        signIn("""{"state":"NEED","mfa_required":true,"mfa_token":"p1","options":[{"provider_id":"totp","fields":["code"]}]}""")
        rule.onNodeWithText("Enter the 6-digit code from your authenticator app, or one of your recovery codes.").assertExists()
        answers.value = mapOf("/api/auth/mfa/verify" to """{"error":"x"}""")
        rule.onNodeWithText("Code").performTextInput("123456")
        rule.onNodeWithText("Verify code").performClick()
        val sent = seen.poll(WAIT_MS, TimeUnit.MILLISECONDS)!!
        assertEquals("/api/auth/mfa/verify", sent.url.encodedPath)
        assertEquals("123456", Json.parseToJsonElement(sent.body!!.utf8()).jsonObject["code"]?.jsonPrimitive?.content)
    }

    @Test fun theChangePasswordStepHasThreeFieldsAndCancelGoesBackToTheForm() {
        signIn("""{"token":"user-tok","user":{"id":"u1","username":"alice"},"role":"operator","restrictions":["change_password"]}""")
        rule.onNodeWithText("You must change your password before signing in.").assertExists()
        rule.onNodeWithText("Current password").assertExists()
        rule.onNodeWithText("New password").assertExists()
        rule.onNodeWithText("Confirm new password").assertExists()
        rule.onNodeWithText("Change Password").assertExists()
        rule.onNodeWithText("Cancel").performClick()
        rule.waitForIdle()
        assertEquals(SignInStep.Credentials, vm.state.value.step)
        rule.onNodeWithText("Username").assertExists()
    }
}
