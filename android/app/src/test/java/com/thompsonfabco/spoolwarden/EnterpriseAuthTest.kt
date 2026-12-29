package com.thompsonfabco.spoolwarden

import android.net.Uri
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.data.Settings
import com.thompsonfabco.spoolwarden.data.SettingsStore
import com.thompsonfabco.spoolwarden.data.UserSession
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.EnterpriseCapabilities
import com.thompsonfabco.spoolwarden.net.fingerprint
import com.thompsonfabco.spoolwarden.net.ipUrl
import com.thompsonfabco.spoolwarden.net.pinnedClient
import com.thompsonfabco.spoolwarden.net.serverCert
import com.thompsonfabco.spoolwarden.session.Connection
import com.thompsonfabco.spoolwarden.session.PairNotice
import com.thompsonfabco.spoolwarden.session.PairRouter
import com.thompsonfabco.spoolwarden.session.ServerSession
import com.thompsonfabco.spoolwarden.session.SessionWatcher
import com.thompsonfabco.spoolwarden.ui.auth.EnterpriseLoginViewModel
import java.io.File
import java.net.InetAddress
import java.security.MessageDigest
import java.util.Base64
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
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.OkHttpClient
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner

@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
class EnterpriseAuthTest {
    private lateinit var dir: File
    private lateinit var ioScope: CoroutineScope
    private lateinit var sessionScope: CoroutineScope
    private val servers = mutableListOf<MockWebServer>()

    @Before
    fun setUp() {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        dir = kotlin.io.path.createTempDirectory("enterprise-auth-test").toFile()
        ioScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        sessionScope = CoroutineScope(SupervisorJob() + Dispatchers.Default.limitedParallelism(1))
    }

    @After
    fun tearDown() {
        servers.forEach { it.close() }
        sessionScope.cancel()
        ioScope.cancel()
        dir.deleteRecursively()
        Dispatchers.resetMain()
    }

    private fun newPlainServer(): MockWebServer = MockWebServer().apply {
        start()
        servers += this
    }

    private fun httpsSingleProbeServer(cert: HeldCertificate, address: String = "127.0.0.3"): MockWebServer =
        MockWebServer().apply {
            useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
            enqueue(MockResponse(code = 200, body = """{"name":"kit"}"""))
            start(InetAddress.getByName(address), 0)
            servers += this
        }

    private fun await(block: suspend () -> Unit) = runBlocking {
        withTimeout(WAIT_MS) { block() }
    }

    @Test
    fun enterpriseCapabilitiesParsedFromInfoJson() = runBlocking {
        val server = newPlainServer()
        val api = Api(OkHttpClient(), { server.ipUrl("/").toString().trimEnd('/') }, { null })

        server.enqueue(
            MockResponse(
                code = 200,
                body = """
                    {
                      "name": "Workshop",
                      "version": "1.2.3",
                      "api": 1,
                      "enterprise": {
                        "enabled": true,
                        "login_required": true,
                        "methods": ["local", "ldap", "saml"]
                      }
                    }
                """.trimIndent(),
            ),
        )

        val caps = api.enterpriseCapabilities()
        assertEquals(
            EnterpriseCapabilities(
                enabled = true,
                loginRequired = true,
                methods = listOf("local", "ldap", "saml"),
            ),
            caps,
        )
        assertEquals(caps, api.enterprise)

        server.enqueue(
            MockResponse(
                code = 200,
                body = """{"name":"Workshop","version":"1.2.3","api":1}""",
            ),
        )
        val fallback = api.enterpriseCapabilities()
        assertFalse(fallback.enabled)
        assertFalse(fallback.loginRequired)
        assertTrue(fallback.methods.isEmpty())
    }

    @Test
    fun forbidden403DoesNotClearTokenOrTriggerSessionExpired() = runBlocking {
        val cert = serverCert("kit.local")
        val fp = cert.fingerprint()
        val server = httpsSingleProbeServer(cert, "127.0.0.3")
        val router = PairRouter()
        val configs = MutableStateFlow<ServerConfig?>(
            ServerConfig(listOf("127.0.0.3"), server.port, fp, "user-tok", "Workshop"),
        )
        val saved = mutableListOf<ServerConfig>()
        val session = ServerSession(
            scope = sessionScope,
            configs = configs,
            save = {
                saved += it
                configs.value = it
            },
            discover = { emptyList() },
            router = router,
            clientFor = { pinnedFp ->
                pinnedClient(pinnedFp).newBuilder()
                    .addInterceptor(SessionWatcher(router, onOffline = {}))
                    .build()
            },
            localNetworkGranted = { true },
        )

        await { session.connection.first { it is Connection.Online } }

        server.enqueue(
            MockResponse(
                code = 403,
                body = """{"error":"forbidden","message":"Admin role required"}""",
            ),
        )
        val api = Api(
            pinnedClient(fp).newBuilder().addInterceptor(SessionWatcher(router, onOffline = {})).build(),
            { session.baseUrl() },
            { configs.value?.token },
        )

        val err = assertThrows(ApiError::class.java) { runBlocking { api.search("pla", false) } }
        assertEquals(403, err.status)
        assertEquals("forbidden", err.code)

        router.report(err)
        assertNull(router.notice.value)
        assertEquals(0, router.requests.value)
        assertEquals(0, router.loginRequests.value)
        assertEquals("user-tok", session.config.value?.token)
        assertEquals(fp, session.config.value?.fingerprint)
        assertEquals("https://127.0.0.3:${server.port}", session.baseUrl())
        assertTrue(saved.none { it.token.isBlank() })
    }

    @Test
    fun sessionExpired401TriggersLoginFlowAndPreservesHubUrlAndFingerprint() = runBlocking {
        val cert = serverCert("kit.local")
        val fp = cert.fingerprint()
        val server = httpsSingleProbeServer(cert, "127.0.0.3")
        val router = PairRouter()
        val configs = MutableStateFlow<ServerConfig?>(
            ServerConfig(listOf("127.0.0.3"), server.port, fp, "expired-tok", "Workshop"),
        )
        val session = ServerSession(
            scope = sessionScope,
            configs = configs,
            save = { configs.value = it },
            discover = { emptyList() },
            router = router,
            clientFor = { pinnedFp ->
                pinnedClient(pinnedFp).newBuilder()
                    .addInterceptor(SessionWatcher(router, onOffline = {}))
                    .build()
            },
            localNetworkGranted = { true },
        )

        await { session.connection.first { it is Connection.Online } }

        server.enqueue(
            MockResponse(
                code = 401,
                body = """{"error":"session_expired","message":"Session expired"}""",
            ),
        )
        val api = Api(
            pinnedClient(fp).newBuilder().addInterceptor(SessionWatcher(router, onOffline = {})).build(),
            { session.baseUrl() },
            { configs.value?.token },
        )

        val err = assertThrows(ApiError::class.java) { runBlocking { api.search("pla", false) } }
        assertEquals(401, err.status)
        assertEquals("session_expired", err.code)

        assertEquals(PairNotice.SessionExpired("expired-tok"), router.notice.value)
        assertEquals(1, router.loginRequests.value)
        assertEquals(0, router.pairAgainRequests.value)

        await { session.sessionExpired.first { it } }
        assertEquals("expired-tok", session.config.value?.token)
        assertTrue(!session.config.value?.token.isNullOrEmpty())
        assertEquals(fp, session.config.value?.fingerprint)
        assertEquals(listOf("127.0.0.3"), session.config.value?.endpoints)
        assertEquals(server.port, session.config.value?.port)
        assertEquals("https://127.0.0.3:${server.port}", session.baseUrl())

        session.applyUserToken("fresh-user-tok")
        await { session.config.first { it?.token == "fresh-user-tok" } }
        assertFalse(session.sessionExpired.value)
        assertEquals("fresh-user-tok", session.config.value?.token)
        assertEquals(fp, session.config.value?.fingerprint)
        assertEquals("https://127.0.0.3:${server.port}", session.baseUrl())
        assertNull(router.notice.value)
    }

    @Test
    fun pkceChallengeAndVerifierRoundTripWithEnterpriseLoginViewModel() = runBlocking {
        val server = newPlainServer()
        val baseUrl = server.ipUrl("/").toString().trimEnd('/')
        val api = Api(OkHttpClient(), { baseUrl }, { null })
        val router = PairRouter()
        val configs = MutableStateFlow<ServerConfig?>(null)
        val session = ServerSession(
            scope = sessionScope,
            configs = configs,
            save = { configs.value = it },
            discover = { emptyList() },
            router = router,
            clientFor = { OkHttpClient() },
            localNetworkGranted = { true },
        )
        val savedSessions = mutableListOf<UserSession>()
        val fakeSettings = object : SettingsStore {
            override suspend fun save(config: ServerConfig) {}
            override suspend fun clear() {}
            override suspend fun saveUserSession(session: UserSession) {
                savedSessions += session
            }
        }

        val vm = EnterpriseLoginViewModel(api, session, fakeSettings)
        val completed = MutableStateFlow(false)
        val authUrl = vm.buildBrowserAuthUrl("$baseUrl/")
        val parsed = Uri.parse(authUrl)
        assertEquals("/auth/client-login", parsed.path)
        assertEquals(EnterpriseLoginViewModel.CALLBACK_URI, parsed.getQueryParameter("redirect_uri"))
        assertEquals("S256", parsed.getQueryParameter("code_challenge_method"))
        assertEquals("android", parsed.getQueryParameter("client_type"))
        val challenge = parsed.getQueryParameter("code_challenge")
        assertNotNull(challenge)
        assertTrue(Regex("^[A-Za-z0-9_-]{43}$").matches(challenge!!))
        val state = parsed.getQueryParameter("state")
        assertNotNull(state)
        assertTrue(Regex("^[A-Za-z0-9_-]{32}$").matches(state!!))

        // a callback without the state this sign-in sent (a link someone else started) is refused, nothing exchanged
        vm.handleAuthCallback(Uri.parse("${EnterpriseLoginViewModel.CALLBACK_URI}?code=forged&state=other")) {
            completed.value = true
        }
        assertEquals("Sign-in failed.", vm.state.value.error)
        vm.handleAuthCallback(Uri.parse("${EnterpriseLoginViewModel.CALLBACK_URI}?code=forged")) {
            completed.value = true
        }
        assertEquals(0, server.requestCount)

        server.enqueue(
            MockResponse(
                code = 200,
                body = """
                    {
                      "token": "sso-tok-99",
                      "user": {"id": "usr_0123456789abcdef", "username": "alice"},
                      "role": "operator",
                      "permissions": ["spools:write"],
                      "must_change_password": false
                    }
                """.trimIndent(),
            ),
        )

        vm.handleAuthCallback(Uri.parse("${EnterpriseLoginViewModel.CALLBACK_URI}?code=code-123&state=$state")) {
            completed.value = true
        }

        val recorded = server.takeRequest()
        assertEquals("/api/auth/exchange", recorded.url.encodedPath)
        val bodyJson = Json.parseToJsonElement(recorded.body!!.utf8()).jsonObject
        assertEquals("code-123", bodyJson["code"]?.jsonPrimitive?.content)
        // the Hub requires the redirect the code was minted for
        assertEquals(EnterpriseLoginViewModel.CALLBACK_URI, bodyJson["redirect_uri"]?.jsonPrimitive?.content)
        val verifier = bodyJson["code_verifier"]?.jsonPrimitive?.content
        assertNotNull(verifier)
        assertTrue(Regex("^[A-Za-z0-9_-]{43}$").matches(verifier!!))

        val expectedChallenge = Base64.getUrlEncoder().withoutPadding().encodeToString(
            MessageDigest.getInstance("SHA-256").digest(verifier.toByteArray(Charsets.US_ASCII)),
        )
        assertEquals(expectedChallenge, challenge)
        await { completed.first { it } }
        assertTrue(completed.value)
        assertEquals(listOf(UserSession("alice", "operator", listOf("spools:write"))), savedSessions)
    }

    @Test
    fun dbUnavailable503KeepsStoredTokenAndShowsUnavailableMessage() = runBlocking {
        val cert = serverCert("kit.local")
        val fp = cert.fingerprint()
        val server = httpsSingleProbeServer(cert, "127.0.0.3")
        val router = PairRouter()
        val configs = MutableStateFlow<ServerConfig?>(
            ServerConfig(listOf("127.0.0.3"), server.port, fp, "active-user-tok", "Workshop"),
        )
        val saved = mutableListOf<ServerConfig>()
        val session = ServerSession(
            scope = sessionScope,
            configs = configs,
            save = {
                saved += it
                configs.value = it
            },
            discover = { emptyList() },
            router = router,
            clientFor = { pinnedFp ->
                pinnedClient(pinnedFp).newBuilder()
                    .addInterceptor(SessionWatcher(router, onOffline = {}))
                    .build()
            },
            localNetworkGranted = { true },
        )

        await { session.connection.first { it is Connection.Online } }

        server.enqueue(
            MockResponse(
                code = 503,
                body = """{"error":"ent_db_unavailable"}""",
            ),
        )
        val api = Api(
            pinnedClient(fp).newBuilder().addInterceptor(SessionWatcher(router, onOffline = {})).build(),
            { session.baseUrl() },
            { configs.value?.token },
        )

        val err = assertThrows(ApiError::class.java) { runBlocking { api.search("pla", false) } }
        assertEquals(503, err.status)
        assertEquals("ent_db_unavailable", err.code)
        assertNull(err.sentToken)

        router.report(err)
        assertNull(router.notice.value)
        assertEquals(0, router.requests.value)
        assertEquals(0, router.loginRequests.value)
        assertEquals(0, router.pairAgainRequests.value)
        assertFalse(session.sessionExpired.value)
        assertEquals("active-user-tok", session.config.value?.token)
        assertTrue(saved.none { it.token.isBlank() })

        val fakeSettings = object : SettingsStore {
            override suspend fun save(config: ServerConfig) {}
            override suspend fun clear() {}
            override suspend fun saveUserSession(session: UserSession) {}
        }
        val vm = EnterpriseLoginViewModel(api, session, fakeSettings)

        // Password sign-in hitting 503 ent_db_unavailable shows unavailable message and keeps stored token
        server.enqueue(
            MockResponse(
                code = 503,
                body = """{"error":"ent_db_unavailable"}""",
            ),
        )
        vm.loginWithPassword("alice", "pw") {}
        await { vm.state.first { !it.busy && it.error != null } }
        assertTrue(vm.state.value.dbUnavailable)
        assertEquals(
            "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
            vm.state.value.error,
        )
        assertEquals("active-user-tok", session.config.value?.token)

        // PKCE exchange hitting 503 ent_db_unavailable also keeps stored token and shows unavailable message
        val vmPkce503 = EnterpriseLoginViewModel(api, session, fakeSettings)
        val authUrl = vmPkce503.buildBrowserAuthUrl(session.baseUrl())
        val state = Uri.parse(authUrl).getQueryParameter("state")!!
        server.enqueue(
            MockResponse(
                code = 503,
                body = """{"error":"ent_db_unavailable"}""",
            ),
        )
        vmPkce503.handleAuthCallback(Uri.parse("${EnterpriseLoginViewModel.CALLBACK_URI}?code=code-503&state=$state")) {}
        await { vmPkce503.state.first { !it.busy && it.error != null } }
        assertTrue(vmPkce503.state.value.dbUnavailable)
        assertEquals(
            "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
            vmPkce503.state.value.error,
        )
        assertEquals("active-user-tok", session.config.value?.token)

        // A busy database (503 with a busy reason) says busy, not that sign-in is paused
        for (reason in listOf("pool_exhausted", "conflict")) {
            val vmBusy = EnterpriseLoginViewModel(api, session, fakeSettings)
            server.enqueue(
                MockResponse(
                    code = 503,
                    body = """{"error":"ent_db_unavailable","reason":"$reason"}""",
                ),
            )
            vmBusy.loginWithPassword("alice", "pw") {}
            await { vmBusy.state.first { !it.busy && it.error != null } }
            assertEquals("Enterprise database is busy. Try again.", vmBusy.state.value.error)
        }

        // PKCE exchange refused with 403 admins_local_only surfaces the exact policy message
        val vmPkce403 = EnterpriseLoginViewModel(api, session, fakeSettings)
        val authUrl2 = vmPkce403.buildBrowserAuthUrl(session.baseUrl())
        val state2 = Uri.parse(authUrl2).getQueryParameter("state")!!
        server.enqueue(
            MockResponse(
                code = 403,
                body = """{"error":"admins_local_only"}""",
            ),
        )
        vmPkce403.handleAuthCallback(Uri.parse("${EnterpriseLoginViewModel.CALLBACK_URI}?code=code-403&state=$state2")) {}
        await { vmPkce403.state.first { !it.busy && it.error != null } }
        assertFalse(vmPkce403.state.value.dbUnavailable)
        assertEquals(
            "Administrator accounts must sign in with a local account.",
            vmPkce403.state.value.error,
        )
        assertEquals("active-user-tok", session.config.value?.token)
    }

    @Test
    fun userSessionSerializationRoundTripsInSettings() = runBlocking {
        val store = PreferenceDataStoreFactory.create(scope = ioScope) {
            File(dir, "enterprise_settings.preferences_pb")
        }
        val settings = Settings(store)
        assertNull(settings.userSession.first())

        val expected = UserSession(
            username = "bob",
            role = "admin",
            permissions = listOf("spools:read", "spools:write", "users:manage"),
        )
        settings.saveUserSession(expected)
        assertEquals(expected, settings.userSession.first())

        settings.clearUserSession()
        assertNull(settings.userSession.first())
    }
}
