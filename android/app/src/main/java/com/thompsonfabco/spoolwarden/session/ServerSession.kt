package com.thompsonfabco.spoolwarden.session

import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.Endpoints
import com.thompsonfabco.spoolwarden.net.FingerprintMismatch
import com.thompsonfabco.spoolwarden.net.pinnedClient
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.OkHttpClient

/** How often [ServerSession.recheck] runs while the app is on screen. */
const val CONNECTION_POLL_MS = 20_000L

/** How long [ServerSession.trustCertificate] waits for the stored config to show the new pin. */
const val TRUST_WAIT_MS = 5_000L

/** How the app currently reaches the paired server (the Home screen's connection dot). */
sealed interface Connection {
    data object Unpaired : Connection
    /** API 37+: the local network permission is missing, so the server is not looked for (and is not "offline"). */
    data object NeedsLocalNetwork : Connection
    data object Checking : Connection
    data class Online(val host: String) : Connection
    /** The paired Hub answers, but not with 200: it is there and refuses requests (a database it may not use). */
    data class Refusing(
        val host: String, // the host that answered
        val moving: Boolean = false, // it refuses because it is moving its database
        val stopped: String = "", // the action id of a move that has stopped, or empty
        val busy: Boolean = false, // it refuses because its database is busy
    ) : Connection
    data object Offline : Connection
    data class CertChanged(val expected: String, val actual: String) : Connection
}

/**
 * The app's one connection to the paired server.
 *
 * Exactly one pinned client is built per stored fingerprint ([clientFor]) and rebuilt only when the fingerprint
 * changes; [api] is one [Api] over it (its client adds [SessionWatcher] in front, sharing the pinned client's pool).
 * The base URL is the first reachable endpoint ([Endpoints.firstReachable], then [discover]), cached, persisted
 * (winner first), and re-resolved whenever a call cannot reach the server.
 *
 * Every write goes through [changeStored]: it changes the stored pairing only while that is still the one the write is
 * about, so nothing that arrives late brings a forgotten Hub back or overwrites a newer pairing.
 */
class ServerSession(
    private val scope: CoroutineScope,
    private val configs: Flow<ServerConfig?>,
    private val save: suspend (ServerConfig) -> Unit,
    private val discover: suspend () -> List<String>,
    val router: PairRouter,
    private val clientFor: (fingerprint: String) -> OkHttpClient = { pinnedClient(it) },
    /** API 37 `ACCESS_LOCAL_NETWORK`; while false the server is not resolved ([Connection.NeedsLocalNetwork]). */
    private val localNetworkGranted: () -> Boolean = { true },
    private val trustWaitMs: Long = TRUST_WAIT_MS,
    private val now: () -> Long = System::currentTimeMillis, // the clock, epoch millis
    /** The store's own check-and-change (`Settings.changeServer`); null: the config seen here is checked, then [save]d. */
    private val change: (suspend ((ServerConfig) -> Boolean, (ServerConfig) -> ServerConfig) -> Boolean)? = null,
) {
    private val _config = MutableStateFlow<ServerConfig?>(null)
    val config: StateFlow<ServerConfig?> = _config.asStateFlow()

    private val _api = MutableStateFlow<Api?>(null)
    val api: StateFlow<Api?> = _api.asStateFlow()

    private val _pairings = MutableStateFlow(0)

    /**
     * How many times a token has been stored since the app started (a successful pairing, also with the same Hub: the
     * [api] object then stays). A screen that must read everything again after pairing keys on this, not on [api].
     */
    val pairings: StateFlow<Int> = _pairings.asStateFlow()

    private val _connection = MutableStateFlow<Connection>(Connection.Unpaired)
    val connection: StateFlow<Connection> = _connection.asStateFlow()

    private val _unreachedAt = MutableStateFlow(0L) // when a look for the Hub last failed, epoch millis
    /** When the Hub was last looked for and not found (0: never): anything it answered after that is newer. */
    val unreachedAt: StateFlow<Long> = _unreachedAt.asStateFlow()

    private val _sessionExpired = MutableStateFlow(false)
    val sessionExpired: StateFlow<Boolean> = _sessionExpired.asStateFlow()

    private val lock = Any()
    @Volatile private var fingerprint: String? = null
    @Volatile private var pinned: OkHttpClient? = null
    @Volatile private var endpoints: Endpoints? = null
    @Volatile private var endpointsPort = 0
    /** A token the server rejected (401); never sent again and never written back by a later save. */
    @Volatile private var revokedToken: String? = null
    /** The token of the pairing in use, null while none (blank or no config); a different one is a new pairing. */
    private var pairedToken: String? = null
    private var resolveJob: Job? = null
    private var storing: Job? = null // the last search that found the Hub: it may still be storing the addresses
    private var answered = false // a call was answered while the running search was looking
    @Volatile private var host: String? = null

    init {
        router.currentToken = ::currentToken
        router.currentFingerprint = { _config.value?.fingerprint }
        scope.launch { configs.collect(::apply) }
        scope.launch {
            router.notice.collect {
                when (it) {
                    is PairNotice.Unpaired -> if (it.token != null) forgetToken(it.token)
                    is PairNotice.SessionExpired -> if (it.token != null) expireSession(it.token)
                    else -> Unit
                }
            }
        }
    }

    /** `https://<host>:<port>` of the server: the last reachable host, else the best stored one. */
    fun baseUrl(): String {
        val cfg = _config.value ?: return "https://unpaired.invalid"
        val h = host ?: cfg.endpoints.firstOrNull() ?: "unpaired.invalid"
        return "https://${if (':' in h) "[$h]" else h}:${cfg.port}"
    }

    /** The bearer token, or null (no Authorization header) when it is blank or was revoked. */
    private fun currentToken(): String? = _config.value?.token?.takeIf { it.isNotBlank() && it != revokedToken }

    /**
     * Finds the server again (no-op while a search is already running). Without the local network permission it only
     * shows [Connection.NeedsLocalNetwork]; call it again once the permission is granted.
     */
    fun refresh() {
        synchronized(lock) {
            if (resolveJob?.isActive == true) return
            val client = pinned ?: return
            val eps = endpoints ?: return
            if (!localNetworkGranted()) {
                _connection.value = Connection.NeedsLocalNetwork
                return
            }
            _connection.value = Connection.Checking
            answered = false
            resolveJob = scope.launch { resolve(client, eps) }
        }
    }

    /**
     * Looks again without showing "Connecting…": the dot only moves if the answer differs. It never moves to the Pair
     * screen; a changed certificate is only noted, as in [resolve].
     */
    fun recheck() {
        synchronized(lock) {
            if (resolveJob?.isActive == true) return
            val client = pinned ?: return
            val eps = endpoints ?: return
            if (!localNetworkGranted()) {
                _connection.value = Connection.NeedsLocalNetwork
                return
            }
            answered = false
            resolveJob = scope.launch { resolve(client, eps) }
        }
    }

    /**
     * A call got an answer: if the dot still says the server can't be reached, look again now. While a search is running
     * the answer is kept: that search may have asked before the Hub was back.
     */
    fun onServerAnswered() {
        synchronized(lock) {
            if (resolveJob?.isActive == true) answered = true
            else if (_connection.value == Connection.Offline) recheck()
        }
    }

    /**
     * [sent] was rejected: never send it again, and if it is still the stored token keep the server (endpoints,
     * fingerprint) but store a blank token so a cold start opens Pair. A 401 for an older token changes nothing.
     */
    private suspend fun forgetToken(sent: String) {
        if (sent.isBlank()) return
        revokedToken = sent
        val cfg = _config.value ?: return
        if (cfg.token != sent) return
        changeStored({ it.samePinAs(cfg) && it.token == sent }) { it.copy(token = "") }
    }

    /**
     * [sent] was rejected as an expired Enterprise session: stop sending it, mark [sessionExpired] true,
     * and preserve the stored token so [isPaired] remains true on cold start (routing to EnterpriseLoginScreen
     * instead of PairScreen).
     */
    private fun expireSession(sent: String) {
        if (sent.isBlank()) return
        revokedToken = sent
        _sessionExpired.value = true
    }

    /** Store a newly acquired Enterprise user Bearer token while preserving the Hub URL and pinned cert fingerprint. */
    suspend fun applyUserToken(token: String) {
        val cfg = _config.value ?: return
        if (token.isBlank()) return
        revokedToken = null
        _sessionExpired.value = false
        changeStored({ it.samePinAs(cfg) }) { it.copy(token = token) }
        router.clear()
    }

    /**
     * The user trusts the certificate they were shown: pin exactly [actual] in place of [expected] and keep the token
     * and addresses. False when [expected] is no longer what this pairing pins (nothing saved), or when the stored
     * config does not show the new pin within [trustWaitMs] (the new pin was already saved and may yet take effect).
     * If the server no longer knows the token, its next 401
     * goes to Pair as usual. Returns once the new pin is in use.
     */
    suspend fun trustCertificate(expected: String, actual: String): Boolean {
        val cfg = _config.value
        if (cfg == null || !cfg.canTrust(expected) || cfg.token == revokedToken) return false
        val pinned = changeStored({ it.canTrust(expected) && it.token != revokedToken }) { it.copy(fingerprint = actual) }
        if (!pinned) return false
        val updated = withTimeoutOrNull(trustWaitMs) {
            _config.first { !it?.fingerprint.equals(expected, ignoreCase = true) }
        }
        if (updated != null) return true
        // Timed out waiting for the collector: re-read the stored config in case the write landed without waking it.
        val current = withTimeoutOrNull(trustWaitMs) { configs.first() }
        if (current != null && !current.fingerprint.equals(expected, ignoreCase = true)) {
            apply(current)
            return true
        }
        return false
    }

    /** Stores [edit] of the pairing while it still [matches]; false when nothing was changed. */
    private suspend fun changeStored(matches: (ServerConfig) -> Boolean, edit: (ServerConfig) -> ServerConfig): Boolean {
        change?.let { return it(matches, edit) }
        val cfg = _config.value?.takeIf(matches) ?: return false
        save(edit(cfg))
        return true
    }

    private fun ServerConfig.samePinAs(other: ServerConfig): Boolean = fingerprint.equals(other.fingerprint, ignoreCase = true)

    private fun apply(cfg: ServerConfig?) {
        var changed = false
        synchronized(lock) {
            _config.value = cfg
            val token = cfg?.token?.takeIf { it.isNotBlank() }
            if (token != null && token != pairedToken) {
                _pairings.value += 1
                _sessionExpired.value = false
            }
            pairedToken = token
            if (cfg == null) {
                cancelSearch()
                fingerprint = null
                pinned = null
                endpoints = null
                host = null
                _api.value = null
                _sessionExpired.value = false
                _connection.value = Connection.Unpaired
                return
            }
            if (cfg.fingerprint != fingerprint) {
                cancelSearch()
                val client = clientFor(cfg.fingerprint)
                val watched = client.newBuilder()
                    .apply { interceptors().add(0, SessionWatcher(router, onAnswer = ::onServerAnswered) { refresh() }) }
                    .build()
                fingerprint = cfg.fingerprint
                pinned = client
                _api.value = Api(watched, ::baseUrl, ::currentToken)
                endpoints = null
            }
            val eps = endpoints
            if (eps == null || endpointsPort != cfg.port || eps.hosts != cfg.endpoints) {
                cancelSearch()
                endpoints = Endpoints(cfg.endpoints, cfg.port)
                endpointsPort = cfg.port
                host = null
                changed = true
            }
        }
        if (changed) refresh()
    }

    private suspend fun resolve(client: OkHttpClient, eps: Endpoints) {
        try {
            val found = eps.firstReachable(client, discover)
            if (endpoints !== eps) return
            if (found == null) {
                endUnreached(eps)
                return
            }
            // over before its result shows, as in [endUnreached]; [storing] keeps what is left of it stoppable
            synchronized(lock) {
                if (endpoints !== eps) return
                storing?.cancel()
                storing = resolveJob
                resolveJob = null
                host = found
                _connection.value = if (eps.serving) Connection.Online(found) else Connection.Refusing(found, eps.moving, eps.stopped, eps.busy)
            }
            val cfg = _config.value
            if (cfg != null && endpoints === eps && cfg.endpoints != eps.hosts) {
                // the same token, or blank because that token was rejected meanwhile
                changeStored({ it.samePinAs(cfg) && (it.token == cfg.token || (it.token.isEmpty() && cfg.token == revokedToken)) }) {
                    it.copy(endpoints = eps.hosts, token = if (it.token == revokedToken && !_sessionExpired.value) "" else it.token)
                }
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: FingerprintMismatch) {
            router.noteMismatch(e)
            _unreachedAt.value = now()
            endUnreached(eps, Connection.CertChanged(e.expected, e.actual))
        } catch (_: Exception) {
            endUnreached(eps)
        }
    }

    /** Stops the running search and whatever the last one is still storing. */
    private fun cancelSearch() {
        resolveJob?.cancel()
        storing?.cancel()
    }

    /**
     * The end of a search that did not reach the Hub; [state] is set when the reason is known. The search counts as over
     * before its result shows, so a recheck or an answer from then on starts the next one; an answer that came during it
     * starts one here.
     */
    private suspend fun endUnreached(eps: Endpoints, state: Connection? = null) {
        val search = currentCoroutineContext()[Job]
        synchronized(lock) {
            // a newer search has the say when this one failed only after its result showed (storing the addresses)
            val latest = resolveJob ?: storing
            if (endpoints !== eps || (latest !== search && latest?.isActive == true)) return
            resolveJob = null
            _connection.value = state ?: unreachable()
            if (answered) onServerAnswered()
            answered = false
        }
    }

    /** No host answered: blame the missing local network permission when that is the cause. */
    private fun unreachable(): Connection {
        _unreachedAt.value = now()
        return if (localNetworkGranted()) Connection.Offline else Connection.NeedsLocalNetwork
    }
}

/** A server is stored and its token has not been revoked (a revoked token is stored blank). */
fun ServerConfig?.isPaired(): Boolean = this != null && token.isNotBlank()

/** There is a pairing to keep, and it pins [expected]: the only case "Trust the new certificate" can apply to. */
fun ServerConfig?.canTrust(expected: String): Boolean =
    this != null && isPaired() && fingerprint.equals(expected, ignoreCase = true)
