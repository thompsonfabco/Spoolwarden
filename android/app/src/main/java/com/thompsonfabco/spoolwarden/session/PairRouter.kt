package com.thompsonfabco.spoolwarden.session

import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import java.io.IOException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import okhttp3.Interceptor
import okhttp3.Response

const val UNPAIRED_MESSAGE = "This phone was unpaired from the Hub"

/** Why the app sent the user to the pairing screen. */
sealed interface PairNotice {
    /**
     * The server rejected the token (401). [token] is the token that request was sent with (null when only a screen
     * reported the error); the session forgets the stored token only if it is still that one, so a late 401 from
     * before a re-pair never blanks the new token.
     */
    data class Unpaired(val token: String? = null) : PairNotice {
        val message: String get() = UNPAIRED_MESSAGE

        override fun toString() = "Unpaired" // never log the token
    }

    /** The server presents a certificate other than the paired one; never accepted without the user's tap. */
    data class CertChanged(val expected: String, val actual: String) : PairNotice

    /** The Enterprise user session expired (401 `session_expired`); preserve Hub URL & cert pin and re-authenticate. */
    data class SessionExpired(val token: String? = null) : PairNotice {
        override fun toString() = "SessionExpired" // never log the token
    }
}

/**
 * The app-wide pairing signals. Any 401 on an authenticated call, or a [report]ed `unauthorized` /
 * [FingerprintMismatch], bumps [requests] and sets [notice] (what the Pair screen explains, and what the connection
 * chip says); the app never moves the user for it (05-android-app 2.7). The user's own "Pair again" or "Review the
 * certificate" ([pairAgain]) also bumps [pairAgainRequests], and the navigation host then opens the pairing graph.
 * [clear] after a successful pairing.
 *
 * A 401 routes only when the token its request was sent with is still [currentToken]: a late answer to a request
 * sent before a re-pair finished is stale and ignored.
 */
class PairRouter {
    /** The token requests are sent with now (the session sets it); null = no check (every 401 routes). */
    @Volatile var currentToken: (() -> String?)? = null

    /** The fingerprint pinned now (the session sets it); null = no check (every mismatch counts). */
    @Volatile var currentFingerprint: (() -> String?)? = null

    private val _notice = MutableStateFlow<PairNotice?>(null)
    val notice: StateFlow<PairNotice?> = _notice.asStateFlow()

    private val _requests = MutableStateFlow(0)
    /** Increases by one per reason to pair (a 401, a changed certificate, a screen asking); nothing navigates by it. */
    val requests: StateFlow<Int> = _requests.asStateFlow()

    private val _pairAgainRequests = MutableStateFlow(0)
    /** Increases by one each time the user asks to pair again; the only signal that opens the pairing graph. */
    val pairAgainRequests: StateFlow<Int> = _pairAgainRequests.asStateFlow()

    private val _loginRequests = MutableStateFlow(0)
    /**
     * Increases by one when an Enterprise session expires (401 `session_expired`) or the Hub refuses the device token
     * in multi-user mode (403 `legacy_tokens_disabled`), routing to EnterpriseLoginScreen.
     */
    val loginRequests: StateFlow<Int> = _loginRequests.asStateFlow()

    @Volatile private var lastMismatch: FingerprintMismatch? = null

    /** Routes to Pair for `unauthorized` and a certificate change, or to EnterpriseLogin for `session_expired` / 403 `legacy_tokens_disabled`; other 403 keeps token. */
    fun report(e: Throwable) {
        when {
            e is FingerprintMismatch -> if (!stale(e)) route(PairNotice.CertChanged(e.expected, e.actual))
            // Enterprise multi-user mode refuses the device token: ask for a user sign-in, keep the pairing and the token.
            e is ApiError && e.status == 403 && e.code == "legacy_tokens_disabled" -> legacyTokensDisabled(e.sentToken)
            e is ApiError && e.status == 403 -> Unit // permission error: keep token, screen shows refusal
            e is ApiError && e.code == "session_expired" && !stale(e.sentToken) -> {
                val tok = e.sentToken ?: (_notice.value as? PairNotice.SessionExpired)?.token
                route(PairNotice.SessionExpired(tok))
                _loginRequests.update { it + 1 }
            }
            // Keep the token a call already reported (StateFlow conflation must not hide it from the session).
            e is ApiError && e.code == "unauthorized" && !stale(e.sentToken) -> {
                val tok = e.sentToken?.ifBlank { null } ?: (_notice.value as? PairNotice.Unpaired)?.token
                route(PairNotice.Unpaired(tok))
            }
        }
    }

    /** The server answered 401 to a request sent with [sentToken]; ignored when that is no longer the token. */
    fun unauthorized(sentToken: String) {
        if (!stale(sentToken)) route(PairNotice.Unpaired(sentToken))
    }

    /** The server answered 401 `session_expired` to a request sent with [sentToken]; preserves Hub URL & cert pin. */
    fun sessionExpired(sentToken: String) {
        if (!stale(sentToken)) {
            route(PairNotice.SessionExpired(sentToken.ifBlank { null }))
            _loginRequests.update { it + 1 }
        }
    }

    /**
     * The Hub answered 403 `legacy_tokens_disabled` to a request sent with [sentToken] (Enterprise multi-user mode
     * refuses device tokens): ask for a user sign-in; the pairing and the token stay. Each later refused call asks
     * again, so a dismissed sign-in comes back with the next call. A stale token says nothing about now.
     */
    fun legacyTokensDisabled(sentToken: String?) {
        if (!stale(sentToken)) _loginRequests.update { it + 1 }
    }

    /** [sent] is a token other than the current one (a re-pair replaced it, or it was already revoked). */
    private fun stale(sent: String?): Boolean {
        val current = currentToken ?: return false
        return sent != null && sent != current()
    }

    /** A late answer from before the pin changed (trusting a new certificate, a re-pair) says nothing about it now. */
    private fun stale(e: FingerprintMismatch): Boolean {
        val pinned = currentFingerprint?.invoke() ?: return false
        return !pinned.equals(e.expected, ignoreCase = true)
    }

    /** A call saw another certificate; remembered so a later [pairAgain] can show it. */
    fun noteMismatch(e: FingerprintMismatch) {
        if (!stale(e)) lastMismatch = e
    }

    /** A screen's "Pair again": explains the last certificate change if there was one. */
    fun pairAgain() {
        val m = lastMismatch
        route(m?.let { PairNotice.CertChanged(it.expected, it.actual) } ?: _notice.value)
        _pairAgainRequests.update { it + 1 }
    }

    fun clear() {
        lastMismatch = null
        _notice.value = null
    }

    private fun route(notice: PairNotice?) {
        _notice.value = notice
        _requests.update { it + 1 }
    }
}

/**
 * Sits outermost on the API client: a 401 on a request that carried a bearer token routes to pairing, a 403
 * `legacy_tokens_disabled` on one asks for an Enterprise sign-in; a connection
 * failure calls [onOffline] (the session re-resolves the server's address); a certificate change is remembered.
 */
class SessionWatcher(
    private val router: PairRouter,
    private val onAnswer: () -> Unit = {},
    private val onOffline: () -> Unit,
) : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        val response = try {
            chain.proceed(request)
        } catch (e: FingerprintMismatch) {
            router.noteMismatch(e)
            onOffline()
            throw e
        } catch (e: IOException) {
            if (!chain.call().isCanceled()) onOffline()
            throw e
        }
        onAnswer()
        val auth = request.header("Authorization")
        if (response.code == 403 && auth != null) {
            val bodyPeek = runCatching { response.peekBody(4096).string() }.getOrNull().orEmpty()
            if ("\"legacy_tokens_disabled\"" in bodyPeek) router.legacyTokensDisabled(auth.removePrefix("Bearer ").trim())
        }
        if (response.code == 401 && auth != null) {
            val sent = auth.removePrefix("Bearer ").trim()
            val bodyPeek = runCatching { response.peekBody(4096).string() }.getOrNull().orEmpty()
            if ("\"session_expired\"" in bodyPeek) {
                router.sessionExpired(sent)
            } else {
                router.unauthorized(sent)
            }
        }
        return response
    }
}
