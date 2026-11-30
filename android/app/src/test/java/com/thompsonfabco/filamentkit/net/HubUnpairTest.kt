package com.thompsonfabco.filamentkit.net

import java.io.IOException
import java.net.InetAddress
import kotlinx.coroutines.runBlocking
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.tls.HandshakeCertificates
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** Forget Hub revokes this phone's token on the Hub (`DELETE api/pair`) first, and forgets locally whatever happens. */
class HubUnpairTest {
    private val cert = serverCert()
    private val server = MockWebServer().also {
        it.useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
        it.start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val base = server.ipUrl("/").toString().trimEnd('/')
    private fun api(token: String? = "tok-123") = Api(pinnedClient(cert.fingerprint()), { base }, { token })

    @After fun tearDown() = server.close()

    @Test fun forgetSendsDeletePairWithThePhonesOwnToken() = runBlocking {
        server.enqueue(MockResponse.Builder().code(200).addHeader("Content-Type", "application/json").body("""{"revoked":true}""").build())
        assertTrue(revokeOnHub(api(), base))
        val q = server.takeRequest()
        assertEquals("DELETE", q.method)
        assertEquals("/api/pair", q.url.encodedPath)
        assertEquals("Bearer tok-123", q.headers["Authorization"])
    }

    @Test fun aRefusalIsFalseNotAnError() = runBlocking {
        server.enqueue(MockResponse.Builder().code(500).body("{}").build())
        assertFalse(revokeOnHub(api(), base))
    }

    @Test fun anUnreachableHubIsFalseNotAnError() = runBlocking {
        val gone = server.ipUrl("/").toString().trimEnd('/')
        server.close()
        assertFalse(revokeOnHub(api(), gone, timeoutS = 2))
    }

    @Test fun noStoredTokenSendsNothing() = runBlocking {
        assertFalse(revokeOnHub(api(token = null), base))
        assertEquals(0, server.requestCount)
    }

    @Test fun theHubIsToldFirstThenThePhoneForgets() = runBlocking {
        val order = mutableListOf<String>()
        forgetHub(revoke = { order += "revoke" }, clearLocal = { order += "clear" })
        assertEquals(listOf("revoke", "clear"), order)
    }

    @Test fun thePhoneForgetsEvenWhenTellingTheHubFails() = runBlocking {
        var cleared = false
        forgetHub(revoke = { throw IOException("no route") }, clearLocal = { cleared = true })
        assertTrue(cleared)
    }

    @Test fun thePhoneForgetsWhenTheHubCannotBeReached() = runBlocking {
        val gone = server.ipUrl("/").toString().trimEnd('/')
        server.close()
        var cleared = false
        forgetHub(revoke = { revokeOnHub(api(), gone, timeoutS = 2) }, clearLocal = { cleared = true })
        assertTrue(cleared)
    }
}
