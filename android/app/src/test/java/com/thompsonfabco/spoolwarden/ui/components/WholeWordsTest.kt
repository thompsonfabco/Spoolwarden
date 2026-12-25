package com.thompsonfabco.spoolwarden.ui.components

import android.os.Build
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.text.TextLayoutResult
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.nav.HubState
import com.thompsonfabco.spoolwarden.nav.Tab
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

private const val SOFT_HYPHEN = "\u00AD" // where a word may break, shown as a hyphen only there

/** Screen titles and bottom labels are whole on a narrow phone, measured with real glyphs. */
@OptIn(ExperimentalMaterial3Api::class)
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w360dp-h800dp")
class WholeWordsTest {
    @get:Rule val rule = createComposeRule()  // hosts each component under test so its text layout can be read

    private val context = RuntimeEnvironment.getApplication() // resolves the catalogue's words

    private fun themed(content: @Composable () -> Unit) = rule.setContent {
        SpoolwardenTheme(Look.Console, Appearance.Light, content)
    }

    /** The layout of the one text that reads [words], with or without break points in it. */
    private fun layout(words: String): TextLayoutResult {
        val node = rule.onNode(SemanticsMatcher("reads $words") { node ->
            node.config.getOrElseNullable(SemanticsProperties.Text) { null }
                ?.any { it.text.replace(SOFT_HYPHEN, "") == words } == true
        }, useUnmergedTree = true).fetchSemanticsNode()
        val layouts = mutableListOf<TextLayoutResult>()
        node.config[SemanticsActions.GetTextLayoutResult].action?.invoke(layouts)
        return layouts.first()
    }

    private fun assertWhole(words: String) {
        val it = layout(words)
        assertFalse("$words is cut", it.hasVisualOverflow || (0 until it.lineCount).any(it::isLineEllipsized))
    }

    private fun checkTitle() {
        val title = context.getString(R.string.hub_glance_title)
        themed {
            SwTopBar(title = title, onBack = {}) {
                SwConnectionChip(HubState.Refusing, onClick = {})
                AppearanceMenu(current = Appearance.System, onChoose = {})
                Text("Refresh")
            }
        }
        rule.waitForIdle()
        assertWhole(title)
    }

    @Test fun aScreenTitleIsWholeBesideTheActions() = checkTitle()

    @Config(sdk = [Build.VERSION_CODES.S], fontScale = 2.0f, qualifiers = "w360dp-h800dp")
    @Test fun aScreenTitleIsWholeAtFontScaleTwo() = checkTitle()

    @Config(sdk = [Build.VERSION_CODES.S], qualifiers = "w220dp-h800dp")
    @Test fun aBarLabelTooWideForItsPlaceBreaksWhereTheCatalogueSays() {
        themed { SwNav(selected = Tab.Spools, visible = true, onSelect = {}) { Box(Modifier.fillMaxSize()) } }
        rule.waitForIdle()
        for (tab in listOf(Tab.Printers, Tab.Settings)) {
            val label = context.getString(tab.label)
            assertWhole(label)
            assertTrue("$label takes more than two lines", layout(label).lineCount <= 2)
            val laid = layout(label)
            assertTrue("$label breaks elsewhere", laid.layoutInput.text.text.substring(0, laid.getLineEnd(0)).endsWith(SOFT_HYPHEN))
        }
    }
}
