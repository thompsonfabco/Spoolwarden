package com.thompsonfabco.spoolwarden.net

import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonPrimitive
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.tls.HandshakeCertificates
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Test
import java.net.InetAddress

/** `GET api/security` against a stand-in Hub: the rows, an older Hub and answers that cannot be read. */
class ApiSecurityTest {
    private val cert = serverCert() // the stand-in Hub's certificate
    private val server = MockWebServer().also { // the stand-in Hub
        it.useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
        it.start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val api = Api(pinnedClient(cert.fingerprint()), { server.ipUrl("/").toString().trimEnd('/') }, { "tok" }) // the client under test

    @After fun tearDown() = server.close()

    private fun json(body: String, code: Int = 200) =
        server.enqueue(MockResponse.Builder().code(code).addHeader("Content-Type", "application/json").body(body).build())

    private fun read() = runBlocking { api.hubSecurity() }

    @Test fun theRowsAreReadAndExtraFieldsAndOddRowsDoNoHarm() {
        json(
            """{"rows":[{"id":"trusted","group":"changes","kind":"bool","label":"x","explain":"y","state":"ok","value":true,"new":1},
                7,{"id":"lan","state":"ok"},{"id":3,"kind":"bool","state":"ok"}],"console_path":"#settings/security","more":{}}""",
        )
        assertEquals(listOf(HubSecurityRow("trusted", "bool", "ok", JsonPrimitive(true))), read())
        val request = server.takeRequest()
        assertEquals("GET", request.method)
        assertEquals("/api/security", request.url.encodedPath)
    }

    @Test fun anOlderHubHasNoAnswer() {
        json("""{"error":"not_found","message":"No such route"}""", code = 404)
        assertNull(read())
    }

    @Test fun aRefusalAndAnUnreadableAnswerAreErrors() {
        json("""{"error":"forbidden","message":"Not for this phone"}""", code = 403)
        assertEquals(403, assertThrows(ApiError::class.java) { read() }.status)
        for (body in listOf("""{"rows":{}}""", "[]", "{}", "<html>")) {
            json(body)
            assertEquals(body, ApiError.BAD_RESPONSE, assertThrows(ApiError::class.java) { read() }.code)
        }
    }
}
