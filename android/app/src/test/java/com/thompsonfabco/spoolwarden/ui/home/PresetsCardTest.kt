package com.thompsonfabco.spoolwarden.ui.home

import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.net.BuildAttempt
import com.thompsonfabco.spoolwarden.net.BuildInfo
import com.thompsonfabco.spoolwarden.net.InstalledInfo
import com.thompsonfabco.spoolwarden.net.PcFailure
import com.thompsonfabco.spoolwarden.net.PcInfo
import com.thompsonfabco.spoolwarden.net.ProfileStatus
import com.thompsonfabco.spoolwarden.net.UpdatesInfo
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import java.util.TimeZone

@RunWith(RobolectricTestRunner::class)
class PresetsCardTest {
    private val res get() = RuntimeEnvironment.getApplication().resources

    /** Times shown as `<raw>` so the tests do not depend on the phone's locale. */
    private val fmt: (String?) -> String = { "<$it>" }

    private val build = BuildInfo("s1", "h", "2026-11-02T01:02:03Z", presets = 96, problems = 0)

    @Test fun builtAndInstalled() {
        val s = ProfileStatus(
            lines = 12, presets = 96, build = build, lastAttempt = BuildAttempt("2026-11-02T01:02:03Z", ok = true),
            installed = InstalledInfo("s1", "2026-11-02T01:05:00Z"), pc = PcInfo("pc-1", null),
        )
        assertEquals(
            listOf(
                PresetLine("96 presets for 12 lines, built <2026-11-02T01:02:03Z>"),
                PresetLine("Installed on your PC <2026-11-02T01:05:00Z>", mark = PresetMark.Installed, row = PresetRow.OnPc),
            ),
            presetLines(s, res, fmt),
        )
    }

    @Test fun aFailedBuildShowsItsErrorInErrorColour() {
        val s = ProfileStatus(
            lines = 12, presets = 96, build = build,
            lastAttempt = BuildAttempt("2026-11-02T02:00:00Z", ok = false, error = "validation failed: x.json"),
            installed = null, pc = PcInfo("pc-1", "2026-11-02T01:59:00Z"),
        )
        assertEquals(
            listOf(
                PresetLine("96 presets for 12 lines, built <2026-11-02T01:02:03Z>"),
                PresetLine("The last preset build failed: validation failed: x.json", error = true, row = PresetRow.LastBuild),
                PresetLine("Not installed on your PC yet", mark = PresetMark.NotYet, row = PresetRow.OnPc),
            ),
            presetLines(s, res, fmt),
        )
    }

    @Test fun aPcFailureIsShownWithItsTimeInErrorColour() {
        val s = ProfileStatus(
            lines = 12, presets = 96, build = build, lastAttempt = BuildAttempt("2026-11-02T01:02:03Z", ok = true),
            installed = InstalledInfo("s1", "2026-11-02T01:05:00Z"),
            pc = PcInfo("pc-1", null, PcFailure("error_crash", "see its log on the PC", "2026-12-13T07:05:00Z")),
        )
        assertEquals(
            PresetLine("Slicer Sync failed (<2026-12-13T07:05:00Z>): see its log on the PC", error = true, row = PresetRow.OnPc),
            presetLines(s, res, fmt).last(),
        )
    }

    @Test fun theHubsOwnEmptyBuildFlagIsShownWithoutATime() {
        val s = ProfileStatus(
            lines = 1, presets = 0, build = build.copy(presets = 0), installed = null,
            pc = PcInfo("pc-1", null, PcFailure("empty_build", "the current build has no presets", null)),
        )
        val lines = presetLines(s, res, fmt)
        assertEquals(PresetLine("Slicer Sync failed: the current build has no presets", error = true, row = PresetRow.OnPc), lines.last())
        assertEquals("no time slot is filled for a failure without a time", 0, lines.count { "<null>" in it.text || "<>" in it.text })
    }

    @Test fun aWhitespaceOnlyFailureTextIsNoFailure() {
        val s = ProfileStatus(build = build, installed = InstalledInfo("s1", null),
            pc = PcInfo("pc-1", null, PcFailure("error_crash", " \t\n ", "2026-12-13T07:05:00Z")))
        assertEquals(0, presetLines(s, res, fmt).count { it.error })
    }

    @Test fun noFailureNoLine() {
        val s = ProfileStatus(build = build, installed = InstalledInfo("s1", null), pc = PcInfo("pc-1", null))
        assertEquals(0, presetLines(s, res, fmt).count { it.error })
    }

    @Test fun nothingBuiltAndNoPcSync() {
        val s = ProfileStatus(
            lines = 0, presets = 0, build = null,
            lastAttempt = BuildAttempt("2026-11-02T02:00:00Z", ok = false, error = "no system presets uploaded"),
            installed = null, pc = null,
        )
        assertEquals(
            listOf(
                PresetLine("The last preset build failed: no system presets uploaded", error = true, row = PresetRow.LastBuild),
                PresetLine("Slicer Sync is not set up", mark = PresetMark.NotSetUp, row = PresetRow.OnPc),
            ),
            presetLines(s, res, fmt),
        )
    }

    @Test fun aSwitchedOffModuleIsNotWordedAsAnOutage() {
        // RTA-X0379
        assertEquals("Slicer presets are switched off on this Hub.", res.getString(presetsUnavailableText(true)))
        assertEquals("Slicer preset status is not available right now.", res.getString(presetsUnavailableText(false)))
    }

    @Test fun neverAttempted() {
        assertEquals(
            listOf(PresetLine("No presets built yet"), PresetLine("Slicer Sync is not set up", mark = PresetMark.NotSetUp, row = PresetRow.OnPc)),
            presetLines(ProfileStatus(), res, fmt),
        )
    }

    /** A status as the Hub sends it, with one build run that did not succeed and [rest] as its other keys. */
    private fun unbuilt(rest: String): ProfileStatus = Json { ignoreUnknownKeys = true }
        .decodeFromString("{\"last_attempt\":{\"at\":\"x\",\"ok\":false,$rest}}")

    @Test fun aNewHubSaysNoPcHasSentPresetsAndShowsNoFailure() {
        val s = unbuilt(""""error":"no Bambu Studio system presets yet: install and pair the PC sync"""")
        assertEquals(
            listOf(
                PresetLine("No presets built yet"),
                PresetLine(
                    "No Bambu Studio presets yet. Set up Slicer Sync on your PC; it sends them at its first run",
                    row = PresetRow.LastBuild,
                ),
                PresetLine("Slicer Sync is not set up", mark = PresetMark.NotSetUp, row = PresetRow.OnPc),
            ),
            presetLines(s, res, fmt),
        )
    }

    @Test fun eachWaitTheHubNamesIsShownInItsWordsAndIsNoFailure() {
        val texts = mapOf(
            "presets_wait_next_sync" to R.string.presets_wait_next_sync,
            "presets_wait_orca_off" to R.string.presets_wait_orca_off,
            "presets_wait_orca" to R.string.presets_wait_orca,
            "presets_wait_sync" to R.string.presets_wait_sync,
            "presets_wait_pc_built" to R.string.presets_wait_pc_built,
        )
        for ((key, text) in texts) {
            val lines = presetLines(unbuilt(""""error":"words of the Hub","wait":"$key""""), res, fmt)
            assertEquals(key, PresetLine(res.getString(text), row = PresetRow.LastBuild), lines[1])
            assertEquals(key, 0, lines.count { it.error })
        }
    }

    @Test fun anOlderHubsNextSyncSentenceAloneIsAWaitAndNoFailure() {
        val next = "waiting for the PC's next sync"
        val lines = presetLines(unbuilt(""""error":"$next""""), res, fmt)
        assertEquals(PresetLine(res.getString(R.string.presets_wait_next_sync), row = PresetRow.LastBuild), lines[1])
        assertEquals(0, lines.count { it.error })
        assertEquals(1, presetLines(unbuilt(""""error":"$next: disk full""""), res, fmt).count { it.error })
    }

    @Test fun aWaitForASilentPcNamesItAndTheDayOfItsLastSync() {
        val since = "2026-11-02T12:00:00Z"
        val lines = presetLines(unbuilt(""""error":"x","wait":"presets_wait_stale","wait_pc":"Den PC","wait_since":"$since""""), res, fmt)
        val words = res.getString(R.string.presets_wait_stale, "Den PC", formatDay(since))
        assertEquals(PresetLine(words, row = PresetRow.LastBuild), lines[1])
        assertEquals(true, "Den PC" in words && "2026" in words)
        assertEquals(0, lines.count { it.error })
    }

    @Test fun aFailureWithoutTextStillSaysSo() {
        val s = ProfileStatus(lastAttempt = BuildAttempt("x", ok = false, error = null))
        assertEquals(PresetLine("The last preset build failed", error = true, row = PresetRow.LastBuild), presetLines(s, res, fmt)[0])
    }

    @Test fun oneLineAndOnePresetAreSingular() {
        val s = ProfileStatus(lines = 1, presets = 1, build = build.copy(presets = 1))
        assertEquals("1 preset for 1 line, built <2026-11-02T01:02:03Z>", presetLines(s, res, fmt)[0].text)
    }

    @Test fun timesFromTheServerAreReadAsIsoOrEpochSeconds() {
        val utc = TimeZone.getTimeZone("UTC")
        assertEquals(1793581323000L, stampMillis("2026-11-02T01:02:03Z"))
        assertEquals(1793581323000L, stampMillis("2026-11-02T01:02:03+00:00"))
        assertEquals(1793581323500L, stampMillis("1793581323.5"))
        assertEquals(null, stampMillis("soon"))
        assertEquals(null, stampMillis(null))
        assertEquals("soon", formatStamp("soon", utc))
        assertEquals("", formatStamp(null, utc))
    }

    @Test fun anInstallWithoutATimeIsAWholeTextNeverAnEmptySlot() {
        val s = ProfileStatus(installed = InstalledInfo("s1", null), pc = PcInfo("pc-1", null))
        assertEquals(PresetLine("Installed on your PC", mark = PresetMark.Installed, row = PresetRow.OnPc), presetLines(s, res, fmt).last())
        assertEquals("Installed on your PC", presetLines(s.copy(installed = InstalledInfo("s1", " ")), res, fmt).last().text)
    }

    @Test fun aBuildWithoutATimeIsAWholeTextNeverBuiltUnknownTime() {
        val s = ProfileStatus(lines = 12, presets = 96, build = build.copy(created = null))
        assertEquals("96 presets for 12 lines", presetLines(s, res, fmt).first().text)
        assertEquals("96 presets for 12 lines", presetLines(s.copy(build = build.copy(created = " ")), res, fmt).first().text)
        assertEquals("96 presets for 12 lines, built <soon>", presetLines(s.copy(build = build.copy(created = "soon")), res, fmt).first().text)
    }

    @Test fun buildNowIsOfferedOnlyWhileNoPcSyncIsSetUp() {
        assertEquals(PresetActions(canBuild = true, hints = emptyList()), presetActions(ProfileStatus(), res))
        val withPc = presetActions(ProfileStatus(pc = PcInfo("pc-1", null)), res)
        assertEquals(false, withPc.canBuild)
        // no hint about where to build: the card's header opens Slicer presets
        assertEquals(emptyList<String>(), withPc.hints)
    }

    @Test fun waitingUpdatesAreReviewedOnThePhoneAndAcceptedOnesAreNotCounted() {
        val a = presetActions(ProfileStatus(updates = UpdatesInfo(count = 3, lines = 2, accepted = 1)), res)
        assertEquals(listOf("2 updates are waiting."), a.hints)
        assertEquals(2, a.waiting)
        assertEquals("Review 2 updates", updatesButton(a, res))
        val none = presetActions(ProfileStatus(updates = UpdatesInfo(count = 2, lines = 1, accepted = 2)), res)
        assertEquals(emptyList<String>(), none.hints)
        assertEquals("Updates", updatesButton(none, res))
        assertEquals("Review 1 update", updatesButton(presetActions(ProfileStatus(updates = UpdatesInfo(count = 1)), res), res))
    }

    @Test fun timesAreAgesForTwoDaysThenTheDate() {
        val built = stampMillis("2026-11-02T01:02:03Z")!!
        assertEquals("40 s ago", presetAge(res, "2026-11-02T01:02:03Z", built + 40_000))
        assertEquals("2 min ago", presetAge(res, "2026-11-02T01:02:03Z", built + 150_000))
        assertEquals("3 h ago", presetAge(res, "2026-11-02T01:02:03Z", built + 3 * 3_600_000 + 5_000))
        assertEquals(formatStamp("2026-11-02T01:02:03Z"), presetAge(res, "2026-11-02T01:02:03Z", built + 3 * 86_400_000L))
        assertEquals("soon", presetAge(res, "soon", built))
        assertEquals("", presetAge(res, null, built))
    }
}
