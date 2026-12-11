package com.thompsonfabco.spoolwarden.net

import kotlinx.coroutines.runBlocking
import okhttp3.MediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody
import okio.BufferedSource
import okio.Buffer
import okio.Source
import okio.Timeout
import okio.buffer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.IOException

/** RTA-X0271: an APK download refused with an error body that cannot be read is the status's error, not a raw IOException. */
class ApiErrorBodyReadTest {
    /** Where the download would be written. */
    @get:Rule val tmp = TemporaryFolder()

    /** A body whose read fails half-way, as a dropped connection does. */
    private val brokenBody = object : ResponseBody() {
        override fun contentType(): MediaType? = null
        override fun contentLength(): Long = -1
        override fun source(): BufferedSource = object : Source {
            override fun read(sink: Buffer, byteCount: Long): Long = throw IOException("connection reset")
            override fun timeout(): Timeout = Timeout.NONE
            override fun close() {}
        }.buffer()
    }

    /** A client whose every answer is a 404 with the broken body. */
    private val client = OkHttpClient.Builder().addInterceptor { chain ->
        Response.Builder().request(chain.request()).protocol(Protocol.HTTP_1_1).code(404).message("Not Found").body(brokenBody).build()
    }.build()

    /** The API under test, on that client. */
    private val api = Api(client, { "http://hub.example" }, { null }, { false }, "test")

    @Test fun anUnreadableErrorBodyStillGivesTheStatusError() {
        val e = assertThrows(ApiError::class.java) { runBlocking { api.downloadApk(tmp.newFile("x.apk")) { _, _ -> } } }
        assertEquals(404, e.status)
    }
}
