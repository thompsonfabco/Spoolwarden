package com.thompsonfabco.spoolwarden

import org.junit.Assert.assertEquals
import org.junit.Test

class SmokeTest {
    @Test
    fun applicationIdIsSpoolwarden() {
        assertEquals("com.thompsonfabco.filamentkit", BuildConfig.APPLICATION_ID)
    }
}
