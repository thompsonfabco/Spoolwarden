package com.thompsonfabco.spoolwarden.session

import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.forgetHub
import com.thompsonfabco.spoolwarden.net.revokeOnHub
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/** Forget Hub runs once at a time: [busy] is true while it runs, and a second [run] meanwhile does nothing. */
class ForgetGate {
    private val _busy = MutableStateFlow(false)
    val busy: StateFlow<Boolean> = _busy.asStateFlow()

    /** Runs [block] unless a Forget is already running; false when it did not run. */
    suspend fun run(block: suspend () -> Unit): Boolean {
        if (!_busy.compareAndSet(false, true)) return false
        try {
            block()
        } finally {
            _busy.value = false
        }
        return true
    }
}

/**
 * From now on a 401 for [token] is stale: once Forget Hub has asked the Hub to revoke it, a call still in flight with it
 * must not make the session write the old Hub's config back (with a blank token) after this phone has forgotten it.
 * A later pairing's token counts as usual.
 */
fun PairRouter.ignoreToken(token: String?) {
    if (token.isNullOrBlank()) return
    val current = currentToken ?: return
    currentToken = { current()?.takeIf { it != token } }
}

/**
 * Forget Hub as Settings runs it: with a Hub paired ([api]), the current token's 401s are marked stale first ([ignore]),
 * then the Hub is asked to revoke it ([revoke], within its own time limit); then [clearLocal] forgets the Hub on this
 * phone, also when the Hub refused, could not be reached or [revoke] threw. With no Hub paired only [clearLocal] runs.
 */
internal suspend fun forgetSteps(
    api: Api?,
    baseUrl: () -> String,
    ignore: () -> Unit,
    clearLocal: suspend () -> Unit,
    revoke: suspend (Api, String) -> Boolean = { a, url -> revokeOnHub(a, url) },
) = forgetHub(
    revoke = {
        if (api != null) {
            ignore()
            revoke(api, baseUrl())
        }
    },
    clearLocal = clearLocal,
)
