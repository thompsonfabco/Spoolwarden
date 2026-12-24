package com.thompsonfabco.spoolwarden.net

import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.Call
import okhttp3.Callback
import okhttp3.HttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import java.io.IOException
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/**
 * The server's candidate addresses, best first: as stored (mDNS name, last good host, each pairing `ip=`), then any
 * found by discovery. The first stored host (the previous winner) is probed first; only if it fails are the
 * remaining stored hosts probed in parallel (and the discovered set in parallel when none of them answers); the first
 * to answer wins. A host is reachable when `GET https://<host>:<port>/api/info` gets any answer over the pinned
 * client, i.e. it presents the paired certificate; [serving] says whether that answer was 200. The winner moves to the front of [hosts] so it is tried first next time
 * (callers persist [hosts]).
 */
class Endpoints(stored: List<String>, private val port: Int) {
    private val order = stored.filter { it.isNotBlank() }.distinct().toMutableList()

    val hosts: List<String> get() = synchronized(order) { order.toList() }

    /** False when the last host found answered with something else than 200: the Hub is there but refuses requests. */
    @Volatile var serving = true
        private set

    /** True when that other answer says the Hub is moving its database: it takes no requests until the move ends. */
    @Volatile var moving = false
        private set

    /**
     * Returns the first reachable host, or null if none answers. Hosts presenting another certificate are skipped;
     * if no host is reachable but at least one presented another certificate, that [FingerprintMismatch] is thrown
     * so the user can be asked to re-pair (never auto-accepted).
     *
     * @param client a client from [pinnedClient].
     */
    suspend fun firstReachable(client: OkHttpClient, discovered: suspend () -> List<String>): String? {
        val probeClient = client.newBuilder()
            .connectTimeout(PROBE_TIMEOUT_S, TimeUnit.SECONDS)
            .readTimeout(PROBE_TIMEOUT_S, TimeUnit.SECONDS)
            .callTimeout(PROBE_TIMEOUT_S * 2, TimeUnit.SECONDS)
            .build()
        val tried = mutableSetOf<String>()
        var mismatch: FingerprintMismatch? = null

        // Probes the untried candidates at once; the first that answers wins and the rest are cancelled, so a dead
        // address never delays a live one.
        suspend fun tryAll(candidates: List<String>): String? {
            val fresh = candidates.filter { tried.add(it) }
            if (fresh.isEmpty()) return null
            return coroutineScope {
                val results = Channel<Pair<String, Result<Answer?>>>(fresh.size)
                val probes = fresh.map { host ->
                    launch { results.send(host to runCatching { reachable(probeClient, host) }) }
                }
                val mismatches = mutableMapOf<String, FingerprintMismatch>()
                var winner: String? = null
                var received = 0
                while (winner == null && received < fresh.size) {
                    val (host, outcome) = results.receive()
                    received++
                    when (val e = outcome.exceptionOrNull()) {
                        null -> outcome.getOrThrow()?.let {
                            winner = host
                            serving = it.code == HTTP_OK
                            moving = it.moving
                        }
                        is FingerprintMismatch -> mismatches[host] = e
                        else -> throw e
                    }
                }
                probes.forEach { it.cancel() }
                if (winner == null && mismatch == null) mismatch = fresh.firstNotNullOfOrNull { mismatches[it] }
                winner
            }
        }

        val stored = hosts
        val found = tryAll(stored.take(1))
            ?: tryAll(stored.drop(1))
            ?: tryAll(discovered().filter { it.isNotBlank() })
        if (found != null) {
            synchronized(order) {
                order.remove(found)
                order.add(0, found)
            }
            return found
        }
        mismatch?.let { throw it }
        return null
    }

    /** What a host said to `/api/info`: its status code, and whether it refuses because a move runs. */
    private data class Answer(
        val code: Int, // the HTTP status
        val moving: Boolean, // a 503 whose reason is a move under way
    )

    /** The body's reason is a move under way; an unreadable body says nothing. */
    private fun saysMoving(response: Response): Boolean = runCatching {
        val body = Json.parseToJsonElement(response.peekBody(REFUSAL_BYTES).string()).jsonObject
        body["reason"]?.jsonPrimitive?.contentOrNull == REASON_MOVING
    }.getOrDefault(false)

    /** What [host] answered, or null when it gave no answer. */
    private suspend fun reachable(client: OkHttpClient, host: String): Answer? {
        val url = try {
            HttpUrl.Builder().scheme("https").host(host).port(port).encodedPath("/api/info").build()
        } catch (_: IllegalArgumentException) {
            return null
        }
        val call = client.newCall(Request.Builder().url(url).build())
        // A losing probe is cancelled: abort its call instead of waiting out the timeout.
        return suspendCancellableCoroutine { cont ->
            cont.invokeOnCancellation { call.cancel() }
            call.enqueue(object : Callback {
                override fun onResponse(call: Call, response: Response) {
                    cont.resume(response.use { Answer(it.code, it.code == HTTP_UNAVAILABLE && saysMoving(it)) })
                }

                override fun onFailure(call: Call, e: IOException) {
                    if (e is FingerprintMismatch) cont.resumeWithException(e) else cont.resume(null)
                }
            })
        }
    }

    private companion object {
        const val PROBE_TIMEOUT_S = 3L
        const val HTTP_OK = 200 // the answer of a Hub that serves
        const val HTTP_UNAVAILABLE = 503 // the answer of a Hub that may not use its database now
        const val REFUSAL_BYTES = 4096L // more than any refusal's body
        const val REASON_MOVING = "migrating" // the Hub's reason for a move under way
    }
}
