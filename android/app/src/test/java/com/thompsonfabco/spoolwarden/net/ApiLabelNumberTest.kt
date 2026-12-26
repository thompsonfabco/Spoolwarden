package com.thompsonfabco.spoolwarden.net

import kotlinx.coroutines.runBlocking
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.tls.HandshakeCertificates
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Test
import java.net.InetAddress

/** A number-only label asks the Hub as such, so a number that another spool had before is not opened. */
class ApiLabelNumberTest {
    private val cert = serverCert()  // the fake Hub's certificate
    private val server = MockWebServer().also {  // the fake Hub
        it.useHttps(HandshakeCertificates.Builder().heldCertificate(cert).build().sslSocketFactory())
        it.start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val api = Api(pinnedClient(cert.fingerprint()), { server.ipUrl("/").toString().trimEnd('/') }, { "tok-123" })  // the client under test

    @After fun tearDown() = server.close()

    @Test fun aLabelNumberIsAskedForAsALabelNumber() = runBlocking {
        server.enqueue(MockResponse.Builder().code(404).addHeader("Content-Type", "application/json")
            .body("""{"error":"number_reused","message":"Used before."}""").build())
        val status = try {
            api.spoolByLabelNumber(214)
            200
        } catch (e: ApiError) {
            e.status
        }
        assertEquals(404, status)
        assertEquals("/api/spools/214?label=number", server.takeRequest().url.let { "${it.encodedPath}?${it.encodedQuery}" })
    }
}
