package com.thompsonfabco.spoolwarden.ui.add

import com.thompsonfabco.spoolwarden.ui.parseWeight
import org.junit.Assert.assertEquals
import org.junit.Test

/** RTA-X0111: a number field that holds text which is no number must not leave the previous number in the view model. */
class TypedNumberTest {
    /** What the view model was told, in order. */
    private val told = mutableListOf<Double?>()

    private fun type(text: String) = typedNumber(text, ::parseWeight) { told += it }

    @Test fun anEditThatIsNoNumberClearsTheNumberInsteadOfKeepingTheOldOne() {
        type("120")
        type("120x")
        type("")
        type("1e400")
        type("98.5")
        assertEquals(listOf(120.0, null, null, null, 98.5), told)
    }
}
