package com.thompsonfabco.spoolwarden.alerts

import java.util.concurrent.CountDownLatch
import kotlin.concurrent.thread
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Test

/** The test Hub records every call, also when several threads ask at once. */
class FakeHubTest {
    @Test fun callsOfSeveralThreadsAreAllRecorded() {
        val hub = FakeHub()
        val api = hub.api()
        val start = CountDownLatch(1)
        val threads = List(8) {
            thread {
                start.await()
                repeat(500) { runCatching { runBlocking { api.hub() } } }
            }
        }
        start.countDown()
        threads.forEach { it.join() }
        assertEquals(4000, hub.requests.size)
        assertEquals(4000, hub.readTimeoutsMs.size)
    }
}
