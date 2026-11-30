package com.thompsonfabco.filamentkit.net

import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.Request

/** How long Forget waits for the Hub before it forgets on this phone anyway. */
const val UNPAIR_TIMEOUT_S = 5L

/**
 * Forget Hub, on the Hub's side: `DELETE api/pair` revokes the token this phone sends (and only that one), over
 * [api]'s pinned client, at [baseUrl] (`https://<host>:<port>`). Best effort: true when the Hub answered 2xx, false
 * when no token is stored, the Hub could not be reached within [timeoutS] or it refused. It never throws (a cancel
 * excepted), so the caller forgets on this phone whatever happens here.
 */
suspend fun revokeOnHub(api: Api, baseUrl: String, timeoutS: Long = UNPAIR_TIMEOUT_S): Boolean = withContext(Dispatchers.IO) {
    val auth = api.authHeaders()
    val url = baseUrl.toHttpUrlOrNull()?.newBuilder()?.addPathSegment("api")?.addPathSegment("pair")?.build()
    if (auth.isEmpty() || url == null) return@withContext false
    val request = Request.Builder().url(url).delete().apply { auth.forEach { (k, v) -> header(k, v) } }.build()
    val client = api.client.newBuilder().callTimeout(timeoutS, TimeUnit.SECONDS).build()
    try {
        client.newCall(request).execute().use { it.isSuccessful }
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        false
    }
}

/**
 * The order of Forget Hub: [revoke] on the Hub first, then [clearLocal] on this phone, which runs even when [revoke]
 * fails or throws (a cancel excepted).
 */
suspend fun forgetHub(revoke: suspend () -> Unit, clearLocal: suspend () -> Unit) {
    try {
        revoke()
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        // the Hub could not be told: this phone forgets it all the same
    }
    clearLocal()
}
