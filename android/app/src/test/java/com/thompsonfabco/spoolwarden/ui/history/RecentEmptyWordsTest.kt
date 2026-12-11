package com.thompsonfabco.spoolwarden.ui.history

import com.thompsonfabco.spoolwarden.R
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** RTA-X0402: a filter or search that matches nothing must not say that nothing was ever added. */
class RecentEmptyWordsTest {
    @Test fun aFilterThatMatchesNothingSaysSoAndOnlyAnEmptyHistorySaysNothingWasAdded() {
        assertEquals(R.string.activity_empty_filtered, recentEmptyTitle(anyRecords = true))
        assertNull(recentEmptyText(anyRecords = true))
        assertEquals(R.string.recent_empty_title, recentEmptyTitle(anyRecords = false))
        assertEquals(R.string.recent_empty_text, recentEmptyText(anyRecords = false))
    }
}
