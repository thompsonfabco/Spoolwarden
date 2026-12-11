package com.thompsonfabco.spoolwarden.ui.inventory

import android.os.Build
import com.thompsonfabco.spoolwarden.R
import org.junit.Assert.assertFalse
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

/** RTA-X0403: the delete question of a vendor or filament cannot say "Nothing uses it": the app does not know that, the Hub does. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [Build.VERSION_CODES.S])
class InventoryDeleteWordsTest {
    @Test fun theDeleteBodyMakesNoClaimAboutUse() {
        val body = RuntimeEnvironment.getApplication().getString(R.string.inventory_delete_body)
        assertFalse(body, body.startsWith("Nothing uses it"))
    }
}
