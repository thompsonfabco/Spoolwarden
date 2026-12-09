package com.thompsonfabco.spoolwarden.net

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.callbackFlow
import kotlinx.coroutines.flow.conflate
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull
import java.util.concurrent.atomic.AtomicInteger
import kotlin.coroutines.resume

/** A Spoolwarden server announced on this network. [host] is a resolved address. */
data class DiscoveredServer(val name: String, val host: String, val port: Int)

/**
 * Finds servers advertising `_spoolwarden._tcp` or `_filamentkit._tcp` with NsdManager (a Hub announces both; older
 * Hubs only the second). One server found under both types is listed once. Collecting [servers] runs the browse;
 * cancelling stops it.
 */
class Discovery(context: Context) {
    private val nsd = context.applicationContext.getSystemService(Context.NSD_SERVICE) as NsdManager

    /** Live list of resolved servers, re-emitted whenever one appears or disappears. */
    fun servers(): Flow<List<DiscoveredServer>> = callbackFlow {
        val found = LinkedHashMap<Pair<String, String>, DiscoveredServer>()      // by (service type, service name)
        fun list() = uniqueServers(found.values)
        val events = Channel<Event>(Channel.UNLIMITED)

        // One consumer owns `found`; older Android allows one resolve at a time, so resolve sequentially.
        launch {
            for (event in events) {
                when (event) {
                    is Event.Found -> {
                        val resolved = withTimeoutOrNull(RESOLVE_TIMEOUT_MS) { resolve(event.info) } ?: continue
                        val host = resolved.addresses().firstOrNull() ?: continue
                        found[event.type to resolved.serviceName] = DiscoveredServer(resolved.serviceName, host, resolved.port)
                        trySend(list())
                    }
                    is Event.Lost -> if (found.remove(event.type to event.name) != null) trySend(list())
                }
            }
        }

        val failed = AtomicInteger(0)                   // browses that could not start; all of them failing ends the flow
        fun listener(type: String) = object : NsdManager.DiscoveryListener {
            override fun onServiceFound(serviceInfo: NsdServiceInfo) { events.trySend(Event.Found(type, serviceInfo)) }
            override fun onServiceLost(serviceInfo: NsdServiceInfo) { events.trySend(Event.Lost(type, serviceInfo.serviceName)) }
            override fun onDiscoveryStarted(serviceType: String) = Unit
            override fun onDiscoveryStopped(serviceType: String) = Unit
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                if (failed.incrementAndGet() == SERVICE_TYPES.size) close()
            }
            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) = Unit
        }
        val listeners = SERVICE_TYPES.map { it to listener(it) }
        trySend(emptyList())
        // Without the API 37 local network permission browsing would open the system device picker: stay empty.
        if (LocalNetwork.missing()) {
            awaitClose { events.close() }
            return@callbackFlow
        }
        val started = listeners.filter { (type, listener) ->
            try {
                nsd.discoverServices(type, NsdManager.PROTOCOL_DNS_SD, listener)
                true
            } catch (_: RuntimeException) { // NSD refused to start this browse: no servers from it, not a crash
                failed.incrementAndGet()
                false
            }
        }
        if (started.isEmpty()) {
            close()
            awaitClose { events.close() }
            return@callbackFlow
        }
        awaitClose {
            events.close()
            started.forEach { (_, listener) ->
                try {
                    nsd.stopServiceDiscovery(listener)
                } catch (_: IllegalArgumentException) {
                    // discovery never started
                }
            }
        }
    }.conflate()

    /**
     * Addresses of servers found within a few seconds; the fallback source for `Endpoints.firstReachable`. Empty (never
     * an exception) when nothing is found, browsing is not allowed (API 37 local network permission) or NSD fails to
     * start.
     */
    suspend fun hosts(): List<String> {
        if (LocalNetwork.missing()) return emptyList()
        return try {
            withTimeoutOrNull(HOSTS_WAIT_MS) { servers().first { it.isNotEmpty() } }?.map { it.host }.orEmpty()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) { // the browse ended without a result (start failed), or NsdManager threw
            emptyList()
        }
    }

    private sealed interface Event {
        class Found(
            val type: String,                // the mDNS type it was found under
            val info: NsdServiceInfo,        // the unresolved service to resolve
        ) : Event
        class Lost(
            val type: String,                // the mDNS type it was lost under
            val name: String,                // its service name
        ) : Event
    }

    @Suppress("DEPRECATION")
    private suspend fun resolve(info: NsdServiceInfo): NsdServiceInfo? = suspendCancellableCoroutine { cont ->
        val listener = object : NsdManager.ResolveListener {
            override fun onResolveFailed(serviceInfo: NsdServiceInfo, errorCode: Int) { if (cont.isActive) cont.resume(null) }
            override fun onServiceResolved(serviceInfo: NsdServiceInfo) { if (cont.isActive) cont.resume(serviceInfo) }
        }
        cont.invokeOnCancellation {
            if (android.os.Build.VERSION.SDK_INT >= 34) {
                try {
                    nsd.stopServiceResolution(listener)
                } catch (_: RuntimeException) {
                    // not resolving any more
                }
            }
        }
        nsd.resolveService(info, listener)
    }

    @Suppress("DEPRECATION")
    private fun NsdServiceInfo.addresses(): List<String> {
        val all = if (android.os.Build.VERSION.SDK_INT >= 34) hostAddresses else listOfNotNull(host)
        return all.mapNotNull { it.hostAddress }.sortedBy { ':' in it } // IPv4 first
    }

    internal companion object {
        /** The mDNS types a Hub announces: the new name first, then the old one, which Hubs keep announcing. */
        val SERVICE_TYPES = listOf("_spoolwarden._tcp", "_filamentkit._tcp")

        /** One entry per server: a Hub found under both types (same service name) is listed once, in first-found order. */
        fun uniqueServers(found: Collection<DiscoveredServer>): List<DiscoveredServer> = found.distinctBy { it.name }

        const val HOSTS_WAIT_MS = 3_000L
        const val RESOLVE_TIMEOUT_MS = 5_000L
    }
}
