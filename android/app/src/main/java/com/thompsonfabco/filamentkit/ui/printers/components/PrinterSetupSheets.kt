package com.thompsonfabco.filamentkit.ui.printers.components

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardType
import com.thompsonfabco.filamentkit.R
import com.thompsonfabco.filamentkit.net.KlipperFound
import com.thompsonfabco.filamentkit.net.Printer
import com.thompsonfabco.filamentkit.ui.components.NoticeCard
import com.thompsonfabco.filamentkit.ui.components.NoticeKind
import com.thompsonfabco.filamentkit.ui.components.SwButton
import com.thompsonfabco.filamentkit.ui.components.SwButtonKind
import com.thompsonfabco.filamentkit.ui.components.SwSheet
import com.thompsonfabco.filamentkit.ui.printers.AddGuide
import com.thompsonfabco.filamentkit.ui.printers.FindSheet
import com.thompsonfabco.filamentkit.ui.printers.FormField
import com.thompsonfabco.filamentkit.ui.printers.GuideRow
import com.thompsonfabco.filamentkit.ui.printers.PrintersScreenTokens
import com.thompsonfabco.filamentkit.ui.printers.PrintersViewModel
import com.thompsonfabco.filamentkit.ui.printers.Problem
import com.thompsonfabco.filamentkit.ui.printers.ProblemNotice
import com.thompsonfabco.filamentkit.ui.printers.guideRows
import com.thompsonfabco.filamentkit.ui.theme.SpoolwardenTheme

@Composable
internal fun GuideSheet(g: AddGuide, found: List<Printer>, onPairAgain: () -> Unit, viewModel: PrintersViewModel) {
    val space = SpoolwardenTheme.space
    val rows = guideRows(found, g.scanned)
    SwSheet(onDismiss = viewModel::closeGuide) {
        Column(
            Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(horizontal = space.s4).padding(bottom = space.s4),
            verticalArrangement = Arrangement.spacedBy(space.s3),
        ) {
            Text(stringResource(R.string.printers_add), Modifier.semantics { heading() }, style = MaterialTheme.typography.titleMedium)
            Text(stringResource(R.string.printer_guided_found), Modifier.semantics { heading() }, style = MaterialTheme.typography.titleSmall)
            g.problem?.let { FindProblem(it, onPairAgain) }
            if (rows.isNotEmpty()) {
                ListPanel {
                    rows.forEachIndexed { i, row ->
                        if (i > 0) ListDivider()
                        GuideRowView(row, viewModel)
                    }
                }
            }
            when {
                g.searching -> BusyReason(R.string.add_picker_looking)
                rows.isEmpty() -> Text(stringResource(R.string.printer_guided_none), style = MaterialTheme.typography.bodyMedium, color = SpoolwardenTheme.colors.muted)
            }
            SwButton(stringResource(R.string.printer_guided_bambu_address), viewModel::addBambuByAddress, Modifier.fillMaxWidth(), kind = SwButtonKind.Plain)
            SwButton(stringResource(R.string.printer_guided_by_address), viewModel::addByAddress, Modifier.fillMaxWidth(), kind = SwButtonKind.Plain)
        }
    }
}

@Composable
private fun GuideRowView(row: GuideRow, viewModel: PrintersViewModel) {
    val space = SpoolwardenTheme.space
    val (title, address) = when (row) {
        is GuideRow.Known -> modelLine(row.printer) to ((if (row.printer.family == PrintersScreenTokens.FAMILY_KLIPPER) row.printer.host else null) ?: row.printer.ip)
        is GuideRow.Scanned -> stringResource(R.string.common_klipper) to "${row.found.host}:${row.found.port}"
    }
    val use = stringResource(R.string.printers_use_name, listOfNotNull(title, address?.takeIf { it.isNotBlank() }).joinToString(" "))
    Row(
        Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).padding(space.s3),
        horizontalArrangement = Arrangement.spacedBy(space.s3),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f)) {
            Text(title, style = MaterialTheme.typography.titleSmall)
            if (!address.isNullOrBlank()) Text(address, style = SpoolwardenTheme.type.dataSmall)
        }
        SwButton(
            stringResource(R.string.printers_use), { viewModel.useGuideRow(row) },
            Modifier.semantics { contentDescription = use }, kind = SwButtonKind.Plain,
        )
    }
}

@Composable
internal fun FindSheetContent(f: FindSheet, onPairAgain: () -> Unit, viewModel: PrintersViewModel) {
    val space = SpoolwardenTheme.space
    var network by remember { mutableStateOf("") }
    SwSheet(onDismiss = viewModel::closeFind) {
        Column(
            Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(horizontal = space.s4)
                .padding(bottom = space.s4),
            verticalArrangement = Arrangement.spacedBy(space.s3),
        ) {
            Text(stringResource(R.string.printers_find), Modifier.semantics { heading() }, style = MaterialTheme.typography.titleMedium)
            FormField(
                network, { network = it }, stringResource(R.string.printer_find_network), enabled = !f.searching,
                mono = true, placeholder = stringResource(R.string.printer_find_placeholder),
                hint = stringResource(R.string.printer_find_hint), keyboard = KeyboardType.Uri,
            )
            SwButton(
                stringResource(if (f.searching) R.string.common_searching else R.string.common_search),
                { viewModel.search(network) }, Modifier.fillMaxWidth(), kind = SwButtonKind.Main, busy = f.searching,
            )
            f.problem?.let { FindProblem(it, onPairAgain) }
            f.results?.let { results -> FindResults(results, f.network, viewModel) }
        }
    }
}

@Composable
private fun FindProblem(problem: Problem, onPairAgain: () -> Unit) {
    if (problem is Problem.FeatureOff) {
        val feature = if (problem.module == PrintersScreenTokens.FAMILY_KLIPPER) stringResource(R.string.common_klipper) else problem.module
        NoticeCard(
            NoticeKind.Info, stringResource(R.string.common_feature_off_hint),
            title = stringResource(R.string.common_feature_off_title, feature),
        )
    } else {
        ProblemNotice(problem, onPairAgain)
    }
}

@Composable
private fun FindResults(results: List<KlipperFound>, network: String, viewModel: PrintersViewModel) {
    val space = SpoolwardenTheme.space
    if (results.isEmpty()) {
        Text(
            if (network.isEmpty()) stringResource(R.string.printer_find_none_own) else stringResource(R.string.printer_find_none, network),
            style = MaterialTheme.typography.bodyMedium, color = SpoolwardenTheme.colors.muted,
        )
        return
    }
    ListPanel {
        results.forEachIndexed { i, r ->
            if (i > 0) ListDivider()
            val address = "${r.host}:${r.port}"
            val addFor = stringResource(R.string.printer_find_add_for, address)
            Row(
                Modifier.fillMaxWidth().heightIn(min = SpoolwardenTheme.sizes.row).padding(space.s3),
                horizontalArrangement = Arrangement.spacedBy(space.s3),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(address, Modifier.weight(1f), style = SpoolwardenTheme.type.data)
                SwButton(
                    stringResource(R.string.common_add), { viewModel.openAddKlipper(r.host, r.port) },
                    Modifier.semantics { contentDescription = addFor }, kind = SwButtonKind.Plain,
                )
            }
        }
    }
}
