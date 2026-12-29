/**
 * Authentication, pairing, server info, and APK update endpoints on [Api].
 *
 * What lives here:
 * - Implementation of [Api.info], [Api.enterpriseCapabilities], [Api.login], [Api.exchangePkce], [Api.verifyMfa],
 *   [Api.changePassword], [Api.logout], [Api.pair], and [Api.downloadApk].
 *
 * How to add an endpoint:
 * - Add the path segments to [ApiEndpoints], add any DTOs to `AuthModels.kt` or `CommonModels.kt`, add the
 *   `internal` implementation here, and expose the 1-line delegating method on [Api].
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import java.io.File
import java.io.IOException
import java.security.DigestInputStream
import java.security.MessageDigest

private const val APK_DIGEST_HEADER = "X-Content-SHA256" // the Hub's SHA-256 of /app.apk

internal suspend fun info(api: Api): ServerInfo = with(api) {
    val raw = call(request(ApiEndpoints.INFO, auth = false).get())
    val entEl = raw.jsonObject["enterprise"]
    if (entEl != null && entEl !is JsonNull) {
        runCatching { decode<EnterpriseCapabilities>(entEl) }.onSuccess { enterprise = it }
    } else {
        enterprise = EnterpriseCapabilities()
    }
    decode<ServerInfo>(raw).also { it.language?.let { l -> hubLanguage = l } }
}

internal suspend fun enterpriseCapabilities(api: Api): EnterpriseCapabilities = with(api) {
    info()
    enterprise
}

internal suspend fun login(api: Api, username: String, password: String): AuthSessionResult = with(api) {
    val body = buildJsonObject {
        put("username", username)
        put("password", password)
        put("client", "android")
    }
    val res = decode<AuthSessionResult>(call(request(ApiEndpoints.AUTH_LOGIN, auth = false).post(body.toBody())))
    if (res.token.isBlank() && !res.needsSecondStep) throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return a token")
    res
}

internal suspend fun exchangePkce(
    api: Api,
    code: String,
    verifier: String,
    redirectUri: String?,
): AuthSessionResult = with(api) {
    val body = buildJsonObject {
        put("code", code)
        put("code_verifier", verifier)
        if (!redirectUri.isNullOrBlank()) put("redirect_uri", redirectUri)
    }
    val res = decode<AuthSessionResult>(call(request(ApiEndpoints.AUTH_EXCHANGE, auth = false).post(body.toBody())))
    if (res.token.isBlank() && !res.needsSecondStep) throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return a token")
    res
}

/** Finishes a NEED sign-in with a typed authenticator or recovery code; the Hub tells the two apart. */
internal suspend fun verifyMfa(api: Api, mfaToken: String, code: String): AuthSessionResult = with(api) {
    val body = buildJsonObject {
        put("mfa_token", mfaToken)
        put("code", code)
    }
    val res = decode<AuthSessionResult>(call(request(ApiEndpoints.AUTH_MFA_VERIFY, auth = false).post(body.toBody())))
    if (res.token.isBlank() && !res.needsSecondStep) throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return a token")
    res
}

/** Changes the password with [sessionToken], the restricted session the sign-in answered (never the stored token). */
internal suspend fun changePassword(api: Api, sessionToken: String, current: String, new: String) {
    with(api) {
        val body = buildJsonObject {
            put("current_password", current)
            put("new_password", new)
        }
        val req = request(ApiEndpoints.AUTH_CHANGE_PASSWORD, auth = false).header("Authorization", "Bearer $sessionToken")
        call(req.post(body.toBody()))
    }
}

/** Ends the session [sessionToken] on the Hub (a restricted one the app does not keep). */
internal suspend fun logout(api: Api, sessionToken: String) {
    with(api) {
        call(request(ApiEndpoints.AUTH_LOGOUT, auth = false).header("Authorization", "Bearer $sessionToken").post(emptyBody()))
    }
}

internal suspend fun pair(api: Api, code: String): String = with(api) {
    val body = buildJsonObject { put("code", code) }
    call(request(ApiEndpoints.PAIR, auth = false).post(body.toBody()))
        .jsonObject["token"]?.jsonPrimitive?.contentOrNull
        ?: throw ApiError(200, ApiError.BAD_RESPONSE, "The Hub did not return a token")
}

/**
 * Streams `/app.apk` into [to]; [to] is only replaced when the whole file arrived. [onProgress] gets (bytes so
 * far, total or -1 when the server sends no length) as the file is written. A Hub that sends the package's SHA-256
 * has the file checked against it; an older Hub sends none.
 */
internal suspend fun downloadApk(api: Api, to: File, onProgress: (Long, Long) -> Unit) {
    with(api) {
        val part = File(to.parentFile, to.name + ".part")
        try {
            withContext(Dispatchers.IO) {
                execute(request(ApiEndpoints.APP_APK, auth = false).get().build(), ApiEndpoints.DOWNLOAD_S).use { resp ->
                    // an error body that cannot be read still has its status: the answer is that status, not a raw IOException
                    if (!resp.isSuccessful) throw errorFor(resp.code, try { resp.body.string() } catch (_: IOException) { "" })
                    val total = resp.body.contentLength()
                    val digest = MessageDigest.getInstance("SHA-256")
                    DigestInputStream(resp.body.byteStream(), digest).use { src ->
                        copyToDisk(src, part, check = { ensureActive() }) { done -> onProgress(done, total) }
                    }
                    val expected = resp.header(APK_DIGEST_HEADER)
                    if (expected != null && !expected.equals(digest.digest().joinToString("") { "%02x".format(it) }, ignoreCase = true)) {
                        throw ApiError(0, "damaged", "APK checksum mismatch")
                    }
                }
                to.delete()
                if (!part.renameTo(to)) throw storageError("Could not write ${to.name}")
            }
        } finally {
            part.delete()
        }
    }
}
