package com.thompsonfabco.spoolwarden.ui.settings

import android.os.Build
import androidx.activity.ComponentActivity
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertIsOff
import androidx.compose.ui.test.assertIsOn
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isToggleable
import androidx.compose.ui.test.junit4.v2.createAndroidComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.booleanPreferencesKey
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.SpoolwardenApp
import com.thompsonfabco.spoolwarden.WAIT_MS
import com.thompsonfabco.spoolwarden.data.AppSecurityPrefs
import com.thompsonfabco.spoolwarden.data.Settings
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.session.AppViewModel
import com.thompsonfabco.spoolwarden.ui.components.LocalToast
import com.thompsonfabco.spoolwarden.ui.components.LocalTopBarActions
import com.thompsonfabco.spoolwarden.ui.components.SwToastState
import com.thompsonfabco.spoolwarden.ui.components.TopBarActions
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import com.thompsonfabco.spoolwarden.update.UpdateUi
import java.io.File
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

/** Settings > Security: this phone's switches, drawn from [SECURITY_TABLE], and the ways to reach the page. */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w411dp-h8000dp")
class SecuritySettingsTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>() // hosts the page or the whole app

    private lateinit var dir: File // the two stores of one test
    private lateinit var scope: CoroutineScope // runs the stores
    private lateinit var security: AppSecurityPrefs // the update switches
    private lateinit var securityKeys: suspend () -> Set<String> // what the update switches' store holds
    private lateinit var secondReader: AppSecurityPrefs // the same store, read as the updater reads it
    private lateinit var settings: Settings // the "skip" setting

    @Before fun setUp() {
        dir = kotlin.io.path.createTempDirectory("security-page").toFile()
        scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val store = PreferenceDataStoreFactory.create(scope = scope) { File(dir, "app_security.preferences_pb") }
        security = AppSecurityPrefs(store)
        secondReader = AppSecurityPrefs(store)
        securityKeys = { store.data.first().asMap().keys.map { it.name }.toSet() }
        settings = Settings(PreferenceDataStoreFactory.create(scope = scope) { File(dir, "settings.preferences_pb") })
    }

    @After fun tearDown() {
        scope.cancel()
        dir.deleteRecursively()
    }

    private fun text(id: Int) = RuntimeEnvironment.getApplication().getString(id)
    private val check = R.string.settings_hub_check_title // label of the fingerprint switch
    private val updates = R.string.settings_app_security_update_check // label of "look for updates"
    private val github = R.string.settings_app_security_update_github // label of "use GitHub"
    private val appRows get() = SECURITY_TABLE.filter { it.app } // the rows the page must draw

    private fun row(label: Int) = rule.onNodeWithText(text(label))
    private fun skip() = runBlocking { settings.skipFingerprintCheck.first() }

    private fun page() = rule.setContent {
        val skipped by settings.skipFingerprintCheck.collectAsState(initial = false)
        val writes = rememberCoroutineScope()
        SpoolwardenTheme(Look.Console, Appearance.Light) {
            SecuritySettings(skipped, { writes.launch { settings.setSkipFingerprintCheck(it) } }, prefs = security)
        }
    }

    @Test fun thePageShowsTheThreeSwitchesWithTheWordsOfTheTableOnByDefault() {
        page()
        rule.waitForIdle()
        rule.onNodeWithText("This phone").assertExists()
        for (label in listOf(check, updates, github)) row(label).assertIsOn()
        for (shown in appRows) rule.onNodeWithText(text(shown.explain)).assertExists()
        rule.onNodeWithText("Needs a look").assertDoesNotExist()
    }

    @Test fun everyAppRowOfTheTableHasASwitch() {
        page()
        rule.waitForIdle()
        rule.onAllNodes(isToggleable()).assertCountEquals(appRows.size)
        for (shown in appRows) rule.onNode(isToggleable() and hasText(text(shown.label))).assertExists()
    }

    @Test fun whatAnOlderAppStoredAsOffShowsOff() {
        runBlocking {
            settings.setSkipFingerprintCheck(true)
            security.setUpdateCheck(false)
            security.setUpdateGitHub(false)
        }
        page()
        rule.waitUntil(WAIT_MS) { rule.onAllNodes(isToggleable() and SemanticsMatcher.expectValue(
            SemanticsProperties.ToggleableState, androidx.compose.ui.state.ToggleableState.Off,
        )).fetchSemanticsNodes().size == appRows.size }
        for (label in listOf(check, updates, github)) row(label).assertIsOff()
        rule.onNode(hasText(text(check)) and hasText("Needs a look")).assertExists()
    }

    @Test fun switchingTheCheckOffAsksFirstAndSwitchingItOnDoesNot() {
        page()
        rule.waitForIdle()
        row(check).performClick()
        rule.onNodeWithText("Skip the fingerprint check?").assertExists()
        rule.onNodeWithText("Cancel").performClick()
        rule.waitForIdle()
        rule.onNodeWithText("Skip the fingerprint check?").assertDoesNotExist()
        assertEquals("Cancel stores nothing", false, skip())
        row(check).assertIsOn()

        row(check).performClick()
        rule.onNodeWithText("Skip the check").performClick()
        rule.waitUntil(WAIT_MS) { skip() }
        row(check).assertIsOff()

        row(check).performClick()
        rule.onNodeWithText("Skip the fingerprint check?").assertDoesNotExist()
        rule.waitUntil(WAIT_MS) { !skip() }
        row(check).assertIsOn()
    }

    @Test fun eachUpdateSwitchWritesItsOwnKeyAndNoOther() {
        page()
        rule.waitForIdle()
        row(updates).performClick()
        rule.waitUntil(WAIT_MS) { runBlocking { !secondReader.checksByItself() } }
        assertEquals(setOf("update_check"), runBlocking { securityKeys() })
        assertEquals(true, runBlocking { secondReader.usesGitHub() })
        row(updates).assertIsOff()
        row(github).assertIsOn()

        row(github).performClick()
        rule.waitUntil(WAIT_MS) { runBlocking { !secondReader.usesGitHub() } }
        assertEquals(setOf("update_check", "update_github"), runBlocking { securityKeys() })
        assertEquals(false, runBlocking { secondReader.checksByItself() })
        assertEquals("the check's setting is untouched", false, skip())
    }

    private fun facts(skip: Boolean = false) = SettingsFacts(
        appearance = Appearance.System, hub = null, hubState = HubState.Connected, update = UpdateUi(),
        appVersion = "0.5.2", developer = false, skipFingerprintCheck = skip,
    )

    @Test fun theListSaysWhetherTheFingerprintCheckIsOn() {
        rule.setContent { SpoolwardenTheme(Look.Console, Appearance.Light) { SettingsScreen(facts(), onOpen = {}) } }
        rule.onNodeWithText("Fingerprint check on", substring = true).assertExists()
    }

    @Test fun theListSaysWhenTheFingerprintCheckIsOff() {
        rule.setContent { SpoolwardenTheme(Look.Console, Appearance.Light) { SettingsScreen(facts(skip = true), onOpen = {}) } }
        rule.onNodeWithText("Fingerprint check off", substring = true).assertExists()
    }

    /** The whole app with no Hub paired: the button on each old page leads to the Security page, and neither has a switch. */
    @Test fun theOldPagesHaveNoSwitchAndTheirButtonOpensSecurityWithNoHubPaired() {
        val toast = SwToastState()
        val actions = TopBarActions()
        rule.setContent {
            val app = remember { AppViewModel(RuntimeEnvironment.getApplication()) }
            SpoolwardenTheme(Look.Console, Appearance.Light) {
                CompositionLocalProvider(LocalToast provides toast, LocalTopBarActions provides actions) {
                    SpoolwardenApp(app, true, Appearance.Light, Look.Console, toast, actions)
                }
            }
        }
        rule.waitForIdle()
        rule.onNode(hasText(text(Tab.Settings.label)) and SemanticsMatcher.expectValue(SemanticsProperties.Role, Role.Tab)).performClick()
        rule.waitForIdle()
        for (old in listOf(R.string.hub_sheet_title, R.string.settings_updates_title)) {
            rule.onNodeWithText(text(old)).performClick()
            rule.waitForIdle()
            rule.onAllNodes(isToggleable()).assertCountEquals(0)
            rule.onNodeWithText("Open Security").performClick()
            rule.waitForIdle()
            rule.onAllNodes(isToggleable()).assertCountEquals(appRows.size)
            repeat(2) {
                rule.runOnUiThread { rule.activity.onBackPressedDispatcher.onBackPressed() }
                rule.waitForIdle()
            }
        }
    }
}
