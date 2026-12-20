package com.thompsonfabco.spoolwarden.net

import java.io.IOException
import java.net.Proxy
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.OkHttpClient
import org.junit.Test

/** JVM consumer of the actual loopback Hub. No mock response or Hub decoder. */
class RefusalChainTest {
    @Test fun refusalThenReadback() = runBlocking {
        val port = requireNotNull(System.getenv("W4_LOOPBACK_PORT")).toInt()
        require(port in 1..65535)
        val base = "http://127.0.0.1:$port"
        val requests = CopyOnWriteArrayList<String>()
        val discarded = CopyOnWriteArrayList<Pair<String, Int>>()
        var discard = false
        fun fresh(): Api {
            val client = OkHttpClient.Builder().proxy(Proxy.NO_PROXY)
                .followRedirects(false).followSslRedirects(false)
                .addInterceptor { chain ->
                    val req = chain.request()
                    check(req.url.host == "127.0.0.1" && req.url.port == port)
                    check(req.url.encodedPath == "/api/spools/1")
                    val response = chain.proceed(req)
                    if (discard && req.method == "PATCH") {
                        response.use { check(it.code == 200) }
                        discarded.add(req.method to response.code)
                        throw IOException("fixture discarded reply after Hub success")
                    }
                    response
                }
                .addNetworkInterceptor { chain ->
                    requests.add(chain.request().method)
                    chain.proceed(chain.request())
                }.build()
            return Api(client, { base }, { "synthetic" }, { false }, "test")
        }
        suspend fun read(grams: Double) {
            val row = fresh().spoolById(1)
            check(row.getValue("id").jsonPrimitive.content.toInt() == 1)
            check(row.getValue("remaining_weight").jsonPrimitive.content.toDouble() == grams)
            println("W4 read " + grams)
        }
        suspend fun writeOnce(value: Double): ApiError {
            try {
                fresh().update(1, null, value, null, false, false)
            } catch (e: ApiError) {
                return e
            }
            error("unexpected application acknowledgement")
        }
        read(300.0)
        val refused = writeOnce(280.0)
        check(discarded.isEmpty())
        check(refused.status == 503 && refused.code == "datastore_refused")
        check(refused.message == "This store's content has moved to PostgreSQL; it is sealed.")
        check(refused.extra.keys == setOf("reason", "mode", "action"))
        check(refused.extra.getValue("mode").jsonPrimitive.content == "HOME")
        val reason = refused.extra.getValue("reason").jsonPrimitive.content
        val action = refused.extra.getValue("action").jsonPrimitive.content
        check(reason == "sealed_source")
        check(action == "use the verified target: this store has moved to PostgreSQL")
        println("W4 refused " + reason + " | " + action)
        read(300.0)
        check(requests.toList() == listOf("GET", "PATCH", "GET"))
        check(discarded.isEmpty())
        // A different explicit edit after the fixture's independently checked recovery.
        discard = true
        val uncertain = writeOnce(260.0)
        check(uncertain.status == 0 && uncertain.code == "offline")
        val expectedDiscard = listOf("PATCH" to 200)
        check(discarded.toList() == expectedDiscard) { "Offline without exactly one closed PATCH 200" }
        println("DISCARD after response.use " + discarded.single())
        check(uncertain.extra.isEmpty())
        println("W4 uncertain offline")
        read(260.0)
        check(discarded.toList() == expectedDiscard)
        check(requests.toList() == listOf("GET", "PATCH", "GET", "PATCH", "GET"))
        println("W4 complete GET PATCH GET PATCH GET")
    }
}

