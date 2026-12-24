package com.thompsonfabco.spoolwarden.ui.components

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarColors
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.TopAppBarScrollBehavior
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.LayoutDirection
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme
import com.thompsonfabco.spoolwarden.ui.theme.WindowClass

/** The semantics tag of the top bar, for the semantics tests (AUT-8). */
internal enum class SwTag { TopBar, MainButton }

internal val TOP_BAR_TAG = SwTag.TopBar.name

/**
 * The top bar (05-android-app 2.2): the place as title, with the Hub's name under it where a screen gives one, the
 * back arrow when [onBack] is given, and [actions] at the end. A title or name too long for the room beside the
 * actions stands whole on a line of its own under the bar. `surface` ground with a 1 dp `border` hairline below.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun SwTopBar(
    title: String,
    modifier: Modifier = Modifier,
    subtitle: String? = null,
    onBack: (() -> Unit)? = null,
    scrollBehavior: TopAppBarScrollBehavior? = null,
    actions: @Composable RowScope.() -> Unit = {},
) {
    val colors = SpoolwardenTheme.colors
    val bar = TopAppBarColors(
        containerColor = colors.surface, scrolledContainerColor = colors.surface, navigationIconContentColor = colors.text,
        titleContentColor = colors.text, actionIconContentColor = colors.muted, subtitleContentColor = colors.muted,
    )
    // set once the words did not fit beside the actions; new words, type size or screen width are tried again
    var below by remember(title, subtitle, LocalDensity.current.fontScale, LocalConfiguration.current.screenWidthDp) {
        mutableStateOf(false)
    }
    val words: @Composable () -> Unit = {
        val fit: (TextLayoutResult) -> Unit = { if (!below && (it.hasVisualOverflow || it.isLineEllipsized(0))) below = true }
        Text(
            title, modifier = Modifier.semantics { heading() },
            maxLines = if (below) Int.MAX_VALUE else 1, overflow = TextOverflow.Ellipsis, onTextLayout = fit,
            style = if (SpoolwardenTheme.window == WindowClass.Phone) {
                MaterialTheme.typography.titleMedium
            } else {
                MaterialTheme.typography.titleLarge
            },
        )
        if (subtitle != null) {
            Text(
                subtitle, maxLines = if (below) Int.MAX_VALUE else 1, overflow = TextOverflow.Ellipsis, onTextLayout = fit,
                color = colors.muted, style = MaterialTheme.typography.bodySmall,
            )
        }
    }
    Column(modifier.testTag(TOP_BAR_TAG)) {
        TopAppBar(
            title = { if (!below) Column { words() } },
            navigationIcon = {
                if (onBack != null) {
                    val ltr = LocalLayoutDirection.current == LayoutDirection.Ltr
                    // the drawing points right; the back arrow points left in LTR and right in RTL
                    SwIconButton(
                        R.drawable.sw_ic_chevron, stringResource(R.string.common_back), onBack,
                        iconModifier = if (ltr) Modifier.rotate(180f) else Modifier,
                    )
                }
            },
            actions = actions,
            expandedHeight = SpoolwardenTheme.sizes.top,
            colors = bar,
            scrollBehavior = scrollBehavior,
        )
        if (below) {
            Column(Modifier.fillMaxWidth().background(colors.surface).padding(horizontal = SpoolwardenTheme.space.s4).padding(bottom = SpoolwardenTheme.space.s2)) {
                words()
            }
        }
        HorizontalDivider(thickness = SpoolwardenTheme.sizes.hairline, color = colors.border)
    }
}
