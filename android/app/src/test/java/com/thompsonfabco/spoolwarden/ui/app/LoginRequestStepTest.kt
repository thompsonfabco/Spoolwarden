package com.thompsonfabco.spoolwarden.ui.app

import org.junit.Assert.assertEquals
import org.junit.Test

/** RTA-X0273: the saved "handled" number outlived the in-memory request counter. */
class LoginRequestStepTest {
    @Test fun aNewRequestAsksOnceAndANumberAlreadyHandledDoesNot() {
        assertEquals(1 to true, loginRequestStep(requests = 1, handled = 0))
        assertEquals(1 to false, loginRequestStep(requests = 1, handled = 1))
    }

    @Test fun aCounterThatStartedAgainAfterProcessDeathIsFollowedDownSoTheNextRequestIsSeen() {
        val afterRestart = loginRequestStep(requests = 0, handled = 3)
        assertEquals(0 to false, afterRestart)
        assertEquals("the first request after the restart asks", 1 to true, loginRequestStep(requests = 1, handled = afterRestart.first))
    }
}
