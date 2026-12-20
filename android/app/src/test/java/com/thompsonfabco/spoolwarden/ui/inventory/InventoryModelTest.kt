package com.thompsonfabco.spoolwarden.ui.inventory

import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.data.ServerConfig
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.ConsoleScreens
import com.thompsonfabco.spoolwarden.net.FieldChange
import com.thompsonfabco.spoolwarden.net.FieldDef
import com.thompsonfabco.spoolwarden.net.FilamentChoice
import com.thompsonfabco.spoolwarden.net.HubAnswer
import com.thompsonfabco.spoolwarden.net.InventoryResult
import com.thompsonfabco.spoolwarden.net.InventoryState
import com.thompsonfabco.spoolwarden.net.VendorChoice
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * Plan 5.2, Android column: the first run, the sample data, the read-only report cards, currency, field definitions,
 * vendor edit and delete, and the hand-off cells; each against a 0.8.0-shaped Hub and a 0.7.7-shaped one.
 */
@OptIn(ExperimentalCoroutinesApi::class)
class InventoryModelTest {
    @Before fun setUp() = Dispatchers.setMain(UnconfinedTestDispatcher())
    @After fun tearDown() = Dispatchers.resetMain()

    private val screens = ConsoleScreens( // console screens a 0.8.0 Hub names
        mapOf(
            "import" to "#inventory/import", "restore" to "#backup/restore", "klipper" to "#inventory/klipper",
            "report" to "#inventory/report", "old_data" to "#inventory/old-data",
        ),
    )

    private fun stateOf(empty: Boolean = false, demo: Boolean = false) =
        InventoryState(empty, demo, null, emptyList(), emptyList(), null, null, screens)

    private fun hubOf(page: String? = "https://hub.local/setup/", console: ConsoleScreens = screens) = HubAnswer(
        name = "Workshop", version = "0.8.0", newest = null, updateAvailable = false, checks = emptyList(), gettingStarted = null,
        features = emptyList(), catalog = null, backup = null, reader = null, devices = emptyList(), recordsKept = null,
        hubPage = page, console = console,
    )

    /** A Hub that answers from fields; [old] true behaves like a 0.7.7 Hub: no state, no fields, no currency, writes missing. */
    private class FakeBackend(var old: Boolean = false) : InventoryBackend {
        var hubAnswer: HubAnswer? = null
        var stateAnswer: InventoryState? = null
        var currencyAnswer: String? = "EUR"
        var demoResult: InventoryResult = InventoryResult.Done
        var writeResult: InventoryResult = InventoryResult.Done
        var fieldList: List<FieldDef> = listOf(FieldDef("a", "A", 1, "text", null, null, emptyList(), false), FieldDef("b", "B", 2, "text", null, null, emptyList(), false)) // sorted by (order, key), as the Hub lists them
        val sent = mutableListOf<FieldChange>() // every field write the Hub received
        val calls = mutableListOf<String>()
        var failure: Exception? = null

        override suspend fun hub() = hubAnswer.also { failure?.let { throw it } }
        override suspend fun state() = if (old) null else stateAnswer
        override suspend fun currency() = if (old) null else currencyAnswer
        override suspend fun setCurrency(code: String) = if (old) InventoryResult.Missing else writeResult.also { calls += "currency:$code" }
        override suspend fun startDemo() = if (old) InventoryResult.Missing else demoResult.also { calls += "demo" }
        override suspend fun fields(entity: String) = if (old) null else fieldList
        /** Like the native service: a new key needs a type; order and name apply; the whole list comes back sorted by (order, key). */
        override suspend fun saveField(entity: String, key: String, change: FieldChange): Pair<InventoryResult, List<FieldDef>> {
            if (old) return InventoryResult.Missing to emptyList()
            if (writeResult != InventoryResult.Done) return writeResult to fieldList
            val have = fieldList.firstOrNull { it.key == key }
            if (have == null && change.fieldType == null) return InventoryResult.Refused("bad_field", "A new field needs a type.") to fieldList
            calls += "field:$entity:$key:${change.name}:${change.order}:${change.fieldType}"
            sent += change
            val next = (have ?: FieldDef(key, change.name.orEmpty(), 0, change.fieldType.orEmpty(), null, null, change.choices, false))
                .copy(name = change.name ?: have?.name.orEmpty(), order = change.order ?: have?.order ?: 0)
            fieldList = (fieldList.filter { it.key != key } + next).sortedWith(compareBy({ it.order }, { it.key }))
            return InventoryResult.Done to fieldList
        }
        override suspend fun vendors() = listOf(VendorChoice(1, "Prusa"), VendorChoice(2, "Sunlu"))
        override suspend fun filaments() = listOf(FilamentChoice(id = 9, vendor = "Prusa", name = "PLA", material = "PLA"))
        override suspend fun renameVendor(id: Int, name: String) = (if (old) InventoryResult.Missing else writeResult).also { calls += "rename:$id:$name" }
        override suspend fun deleteFilament(id: Int) = (if (old) InventoryResult.Missing else writeResult).also { calls += "delf:$id" }
        override suspend fun deleteVendor(id: Int) = (if (old) InventoryResult.Missing else writeResult).also { calls += "delv:$id" }
    }

    // ---- hand-off cells (Import URL, Import file, Restore with import, Klipper switch) ----

    @Test fun onTheHomeNetworkTheCellOpensTheConsolePageAtItsScreen() {
        assertEquals(
            HandOff.Open("https://hub.local/setup/#inventory/import"),
            handOff("import", screens, "https://hub.local/setup/", "https://192.168.1.2:8710/setup/", "Workshop"),
        )
        // a hub_page without the trailing slash gets exactly one
        assertEquals(
            HandOff.Open("https://hub.local/setup/#backup/restore"),
            handOff("restore", screens, "https://hub.local/setup", null, "Workshop"),
        )
    }

    @Test fun offTheHomeNetworkTheCellNamesThePairedLanAddressElseTheHub() {
        assertEquals(
            HandOff.OffHome("https://192.168.1.2:8710/setup/"),
            handOff("klipper", screens, null, "https://192.168.1.2:8710/setup/", "Workshop"),
        )
        assertEquals(HandOff.OffHome("Workshop"), handOff("klipper", screens, null, null, "Workshop"))
        assertEquals(HandOff.OffHome("Workshop"), handOff("klipper", screens, null, " ", "Workshop"))
    }

    @Test fun aNonWebHubPageIsNeverOpened() {
        assertEquals(HandOff.OffHome("Workshop"), handOff("import", screens, "javascript:alert(1)", null, "Workshop"))
    }

    @Test fun aHubThatNamesNoScreenHidesTheCell() {
        assertEquals(HandOff.Hidden, handOff("import", ConsoleScreens.NONE, "https://hub.local/setup/", null, "Workshop"))
        assertEquals(HandOff.Hidden, handOff("fields", screens, "https://hub.local/setup/", null, "Workshop"))
    }

    @Test fun importUrlAndImportFileShareTheImportScreen() {
        assertEquals("import", HandOffRow.ImportUrl.key)
        assertEquals("import", HandOffRow.ImportFile.key)
        assertEquals(listOf("import", "import", "restore", "klipper"), HandOffRow.entries.map { it.key })
    }

    @Test fun theAddressIsThePairedLanHostWithItsPort() {
        val cfg = ServerConfig(listOf("192.168.1.2", "fd00::1"), 8710, "fp", "tok", "Workshop")
        assertEquals("https://192.168.1.2:8710/setup/", lanConsoleAddress(cfg))
        assertEquals("https://[fd00::1]:8710/setup/", lanConsoleAddress(cfg.copy(endpoints = listOf("fd00::1"))))
        assertNull(lanConsoleAddress(cfg.copy(endpoints = emptyList())))
        assertNull(lanConsoleAddress(null))
    }

    // ---- empty-inventory first run, sample data ----

    @Test fun theFirstRunCardShowsOnlyForAnEmptyInventoryOutsideTheDemo() {
        assertTrue(firstRunShown(stateOf(empty = true)))
        assertFalse(firstRunShown(stateOf(empty = true, demo = true)))
        assertFalse(firstRunShown(stateOf(empty = false)))
        assertFalse(firstRunShown(null)) // a 0.7.7 Hub: no state, no card
    }

    @Test fun trySampleDataPostsThenReadsTheStateAgain() {
        val b = FakeBackend().apply { hubAnswer = hubOf(); stateAnswer = stateOf(empty = true) }
        val vm = InventoryViewModel(b)
        vm.refresh()
        assertTrue(firstRunShown(vm.state.value.state))
        b.stateAnswer = stateOf(empty = true, demo = true)
        var started = false
        vm.startSample { started = true }
        assertEquals(listOf("demo"), b.calls)
        assertTrue(started)
        assertEquals(InventoryNote.Said(R.string.inventory_sample_started), vm.state.value.note)
        assertFalse(firstRunShown(vm.state.value.state))
    }

    @Test fun aHubThatDidNotStartTheSampleDataSaysSoInTheCataloguesWords() {
        val b = FakeBackend().apply { stateAnswer = stateOf(empty = true); demoResult = InventoryResult.NotStarted }
        val vm = InventoryViewModel(b)
        vm.startSample()
        assertEquals(InventoryNote.Words(R.string.inventory_sample_not_started), vm.state.value.note)
    }

    @Test fun theHubRefusesSampleDataOnRealDataWithItsOwnWords() {
        val b = FakeBackend().apply { stateAnswer = stateOf(empty = true); demoResult = InventoryResult.Refused("not_empty", "This Hub has real data.") }
        val vm = InventoryViewModel(b)
        var started = false
        vm.startSample { started = true }
        assertEquals(InventoryNote.Hub("This Hub has real data."), vm.state.value.note)
        assertFalse(started)
        assertFalse(vm.state.value.busy)
    }

    @Test fun anOldHubHasNoFirstRunAndTheScreenSaysSo() {
        val b = FakeBackend(old = true).apply { hubAnswer = hubOf(console = ConsoleScreens.NONE) }
        val vm = InventoryViewModel(b)
        vm.refresh()
        assertTrue(vm.state.value.unavailable)
        assertNull(vm.state.value.state)
        assertFalse(firstRunShown(vm.state.value.state))
        vm.startSample()
        assertEquals(InventoryNote.NotOnHub, vm.state.value.note)
    }

    @Test fun aFailedReadKeepsWhatWasShown() {
        val b = FakeBackend().apply { hubAnswer = hubOf(); stateAnswer = stateOf() }
        val vm = InventoryViewModel(b)
        vm.refresh()
        b.failure = ApiError(0, "offline", "gone")
        vm.refresh()
        assertTrue(vm.state.value.failed)
        assertEquals(b.stateAnswer, vm.state.value.state)
    }

    // ---- read-only cards ----

    @Test fun reportPrintersOldDataAndTheUnfinishedUpdateComeFromTheState() {
        assertEquals(R.string.inventory_kind_managed, reportKindText("managed"))
        assertEquals(R.string.inventory_kind_url, reportKindText("url"))
        assertEquals(R.string.inventory_kind_file, reportKindText("file"))
        assertEquals(R.string.inventory_kind_archive, reportKindText("archive"))
        assertNull(reportKindText("something-new")) // shown as the Hub wrote it
    }

    // ---- currency ----

    @Test fun currencyIsSavedTrimmedAndUpperCase() {
        val b = FakeBackend().apply { hubAnswer = hubOf(); stateAnswer = stateOf() }
        val vm = InventoryViewModel(b)
        vm.refresh()
        assertEquals("EUR", vm.state.value.currency)
        vm.saveCurrency(" usd ")
        assertEquals(listOf("currency:USD"), b.calls)
        assertEquals("USD", vm.state.value.currency)
        vm.saveCurrency("  ")
        assertEquals(1, b.calls.size)
    }

    @Test fun aRefusedCurrencyStaysAsItWasWithTheHubsWords() {
        val b = FakeBackend().apply { stateAnswer = stateOf(); writeResult = InventoryResult.Refused("bad_currency", "Not a currency code.") }
        val vm = InventoryViewModel(b)
        vm.refresh()
        vm.saveCurrency("zz")
        assertEquals("EUR", vm.state.value.currency)
        assertEquals(InventoryNote.Hub("Not a currency code."), vm.state.value.note)
    }

    @Test fun aHubWithTheStateButNoCurrencyRouteStillShowsTheRest() {
        val b = FakeBackend().apply { stateAnswer = stateOf(); currencyAnswer = null }
        val vm = InventoryViewModel(b)
        vm.refresh()
        assertNull(vm.state.value.currency)
        assertEquals(b.stateAnswer, vm.state.value.state)
    }

    // ---- field definitions ----

    @Test fun olderReadCannotReplaceAnEditOrItsReadbackWarning() {
        for (result in listOf(InventoryResult.Done, InventoryResult.SavedRefreshFailed)) {
            for (response in listOf("success", "missing", "error")) {
                val b = FakeBackend().apply { writeResult = result }
                val hold = CompletableDeferred<Unit>()
                var pause = false
                var writes = 0
                val vm = FieldsViewModel(object : InventoryBackend by b {
                    override suspend fun fields(entity: String): List<FieldDef>? {
                        if (pause && entity == "vendor") {
                            hold.await()
                            if (response == "missing") return null
                            if (response == "error") error("stale")
                        }
                        return b.fields(entity)
                    }

                    override suspend fun saveField(entity: String, key: String, change: FieldChange): Pair<InventoryResult, List<FieldDef>> {
                        writes++
                        return b.saveField(entity, key, change)
                    }
                })
                vm.refresh()
                pause = true
                vm.refresh()
                vm.save("spool", "a", "Edited")
                val acknowledged = vm.state.value
                assertFalse(acknowledged.busy)
                hold.complete(Unit)
                assertEquals(acknowledged, vm.state.value)
                if (result == InventoryResult.SavedRefreshFailed) {
                    vm.move("spool", "a", 1)
                    vm.save("spool", "a", "Stale")
                    assertEquals(InventoryNote.SavedRefreshFailed, vm.state.value.note)
                } else assertEquals("Edited", vm.state.value.fields.getValue("spool").first().name)
                assertEquals(1, writes)
            }
        }
    }

    @Test fun refreshCannotClearBusyDuringAWriteOrUnlockAfterAnIncompleteRetry() {
        val b = FakeBackend().apply { writeResult = InventoryResult.SavedRefreshFailed }
        val read = CompletableDeferred<Unit>()
        val write = CompletableDeferred<Unit>()
        var writes = 0
        var pause = false
        val vm = FieldsViewModel(object : InventoryBackend by b {
            override suspend fun fields(entity: String): List<FieldDef>? {
                if (pause) read.await()
                return b.fields(entity)
            }

            override suspend fun saveField(entity: String, key: String, change: FieldChange): Pair<InventoryResult, List<FieldDef>> {
                writes++
                write.await()
                return b.saveField(entity, key, change)
            }
        })
        vm.refresh()
        pause = true
        vm.refresh()
        vm.save("spool", "a", "Updated")
        vm.refresh()
        read.complete(Unit)
        assertTrue(vm.state.value.busy)
        vm.move("spool", "a", 1)
        write.complete(Unit)
        assertFalse(vm.state.value.busy)
        b.old = true
        vm.refresh()
        vm.save("spool", "a", "Stale")
        assertEquals(1, writes)
        assertEquals(InventoryNote.SavedRefreshFailed, vm.state.value.note)
        b.old = false
        b.writeResult = InventoryResult.Done
        vm.refresh()
        assertNull(vm.state.value.note)
        vm.save("spool", "a", "Current")
        assertEquals(2, writes)
        assertEquals("Current", vm.state.value.fields.getValue("spool").first().name)
    }

    @Test fun laterRefreshWinsEvenIfTheEarlierReadFinishesLast() {
        val b = FakeBackend()
        val hold = CompletableDeferred<Unit>()
        var first = true
        val vm = FieldsViewModel(object : InventoryBackend by b {
            override suspend fun fields(entity: String): List<FieldDef>? {
                val rows = b.fields(entity)
                if (first) {
                    first = false
                    hold.await()
                }
                return rows
            }
        })
        vm.refresh()
        b.fieldList = b.fieldList.reversed()
        vm.refresh()
        hold.complete(Unit)
        assertEquals(b.fieldList, vm.state.value.fields.getValue("spool"))
    }

    @Test fun cancelledAndFailedRefreshCannotDismissTheSavedWarning() {
        val b = FakeBackend().apply { writeResult = InventoryResult.SavedRefreshFailed }
        var failure: Exception? = null
        val vm = FieldsViewModel(object : InventoryBackend by b {
            override suspend fun fields(entity: String): List<FieldDef>? {
                if (entity == "vendor") failure?.let { throw it }
                return b.fields(entity)
            }
        })
        vm.refresh()
        vm.save("spool", "a", "Updated")
        val saved = vm.state.value
        failure = kotlinx.coroutines.CancellationException("cancelled")
        vm.refresh()
        assertEquals(saved, vm.state.value)
        failure = IllegalStateException("offline")
        vm.refresh()
        assertTrue(vm.state.value.failed)
        assertEquals(InventoryNote.SavedRefreshFailed, vm.state.value.note)
        failure = null
        vm.refresh()
        assertFalse(vm.state.value.failed)
        assertNull(vm.state.value.note)
    }

    @Test fun onlyCompleteReadsReopenFieldsAfterDenial() {
        val b = FakeBackend()
        val vm = FieldsViewModel(object : InventoryBackend by b {
            override suspend fun fields(entity: String): List<FieldDef>? {
                if (entity == "vendor") b.failure?.let { throw it }
                return b.fields(entity)
            }
        })
        vm.refresh()
        for (error in listOf(
            ApiError(403, "insufficient_role", "", noHubMessage = true) to R.string.inventory_role_denied,
            ApiError(0, "offline", "gone") to R.string.common_offline_text,
            ApiError(503, "internal", "", noHubMessage = true) to R.string.common_list_load_failed,
        )) {
            b.failure = error.first
            vm.refresh()
            assertEquals(error.second, vm.state.value.readError)
            assertTrue(vm.state.value.readOnly)
            vm.save("spool", "a", "Stale")
            vm.move("spool", "b", -1)
            assertTrue(b.sent.isEmpty())
        }
        for (error in listOf(
            ApiError(401, "session_expired", "Session expired"),
            ApiError(403, "step_up_required", "Verification required"),
            ApiError(403, "step_up_unavailable", "Verification unavailable"),
        )) {
            b.failure = error
            vm.refresh()
            assertEquals(error.message, vm.state.value.message)
            assertNull(vm.state.value.readError)
            assertTrue(vm.state.value.readOnly)
        }
        b.failure = null
        b.old = true
        vm.refresh()
        assertTrue(vm.state.value.readOnly)
        assertEquals(R.string.inventory_unavailable, vm.state.value.readError)
        b.old = false
        vm.refresh()
        assertFalse(vm.state.value.readOnly)
        assertFalse(vm.state.value.failed)
        vm.save("spool", "a", "Current")
        assertEquals("Current", b.sent.single().name)
    }

    @Test fun fieldsAreListedForEveryEntity() {
        val vm = FieldsViewModel(FakeBackend())
        vm.refresh()
        assertEquals(setOf("spool", "filament", "vendor"), vm.state.value.fields.keys)
    }

    @Test fun aNewFieldIsSentWithItsTypeAndChoicesAndGoesLast() {
        val b = FakeBackend()
        val vm = FieldsViewModel(b)
        vm.refresh()
        vm.save("spool", " dryer ", " Dryer ", "choice", listOf("x", "y"))
        assertEquals(listOf("field:spool:dryer:Dryer:3:choice"), b.calls)
        assertEquals(listOf("x", "y"), b.sent.single().choices)
        assertEquals(listOf("a", "b", "dryer"), vm.state.value.fields["spool"]!!.map { it.key })
        assertEquals(InventoryNote.Said(R.string.inventory_field_saved), vm.state.value.note)
    }

    @Test fun aNewFieldWithNoTypeIsTheHubsRefusalNotASilentAdd() {
        val b = FakeBackend()
        val vm = FieldsViewModel(b).apply { refresh(); save("spool", "dryer", "Dryer") }
        assertEquals(InventoryNote.Hub("A new field needs a type."), vm.state.value.note)
        assertTrue(b.calls.isEmpty())
        assertEquals(listOf("a", "b"), b.fieldList.map { it.key })
    }

    @Test fun renamingSendsNoTypeAndKeepsThePlace() {
        val b = FakeBackend()
        val vm = FieldsViewModel(b)
        vm.refresh()
        vm.save("spool", "a", "A2")
        assertEquals("field:spool:a:A2:null:null", b.calls.single())
        assertEquals(listOf("A2", "B"), vm.state.value.fields["spool"]!!.map { it.name })
    }

    @Test fun movingReallyChangesTheOrderOfTheListTheHubGivesBack() {
        val b = FakeBackend()
        val vm = FieldsViewModel(b)
        vm.refresh()
        vm.move("spool", "a", 1) // a goes below b
        assertEquals(listOf("b", "a"), vm.state.value.fields["spool"]!!.map { it.key })
        assertEquals(listOf("b", "a"), b.fieldList.map { it.key })
        vm.move("spool", "a", -1) // and back up
        assertEquals(listOf("a", "b"), b.fieldList.map { it.key })
        assertEquals(listOf(1, 2), b.fieldList.map { it.order })
    }

    @Test fun movingWorksWhenEveryFieldHoldsTheSameNumber() {
        // the Hub gives every new field order 0: sorted by key, so the neighbour's number alone would never move one
        val b = FakeBackend().apply { fieldList = listOf("a", "b", "c").map { FieldDef(it, it.uppercase(), 0, "text", null, null, emptyList(), false) } }
        val vm = FieldsViewModel(b)
        vm.refresh()
        vm.move("spool", "c", -1)
        assertEquals(listOf("a", "c", "b"), vm.state.value.fields["spool"]!!.map { it.key })
        assertEquals(listOf(1, 2, 3), vm.state.value.fields["spool"]!!.map { it.order })
        vm.move("spool", "a", 1)
        assertEquals(listOf("c", "a", "b"), vm.state.value.fields["spool"]!!.map { it.key })
    }

    @Test fun movingPastTheEndsOrSavingWithNoKeyDoesNothing() {
        val b = FakeBackend()
        val vm = FieldsViewModel(b)
        vm.refresh()
        vm.move("spool", "a", -1)
        vm.move("spool", "b", 1)
        vm.save("spool", "", "x", "text")
        assertTrue(b.calls.isEmpty())
    }

    @Test fun anOldHubHidesTheFieldsScreen() {
        val vm = FieldsViewModel(FakeBackend(old = true))
        vm.refresh()
        assertTrue(vm.state.value.missing)
        assertTrue(vm.state.value.loaded)
        assertTrue(vm.state.value.fields.isEmpty())
    }

    @Test fun aTypeChangeShowsTheHubsRefusalAndKeepsTheList() {
        val b = FakeBackend().apply { writeResult = InventoryResult.Refused("bad_field", "A field's type cannot change.") }
        val vm = FieldsViewModel(b)
        vm.refresh()
        val before = vm.state.value.fields
        vm.save("spool", "a", "A2")
        assertEquals(InventoryNote.Hub("A field's type cannot change."), vm.state.value.note)
        assertEquals(before, vm.state.value.fields)
    }

    // ---- vendor edit, delete unused filament / vendor ----

    @Test fun vendorDenialGuardsAllWritesUntilTheCurrentPairSucceeds() {
        val b = FakeBackend()
        var failure: ApiError? = ApiError(403, "insufficient_role", "", noHubMessage = true)
        val hold = CompletableDeferred<Unit>()
        val vm = VendorsViewModel(object : InventoryBackend by b {
            override suspend fun filaments(): List<FilamentChoice> {
                failure?.let { throw it }
                hold.await()
                return b.filaments()
            }
        })
        fun guarded() {
            assertTrue(vm.state.value.readOnly)
            vm.rename(1, "Draft")
            vm.deleteVendor(1)
            vm.deleteFilament(9)
            assertTrue(b.calls.isEmpty())
        }
        vm.refresh()
        guarded()
        assertEquals(R.string.inventory_role_denied, vm.state.value.readError)
        for (error in listOf(
            ApiError(0, "offline", "gone") to R.string.common_offline_text,
            ApiError(503, "internal", "", noHubMessage = true) to R.string.common_list_load_failed,
        )) {
            failure = error.first
            vm.refresh()
            guarded()
            assertEquals(error.second, vm.state.value.readError)
        }
        failure = null
        vm.refresh()
        guarded()
        hold.complete(Unit)
        assertFalse(vm.state.value.readOnly)
        assertNull(vm.state.value.readError)
        vm.rename(1, "Draft")
        assertEquals(listOf("rename:1:Draft"), b.calls)
    }

    @Test fun latestVendorRefreshWinsForBothDenialAndSuccess() {
        for (olderDenied in listOf(true, false)) {
            val b = FakeBackend()
            val hold = CompletableDeferred<Unit>()
            var older = true
            val vm = VendorsViewModel(object : InventoryBackend by b {
                override suspend fun filaments(): List<FilamentChoice> {
                    val first = older
                    if (first) hold.await()
                    if (first == olderDenied) throw ApiError(403, "forbidden", "Denied")
                    return b.filaments()
                }
            })
            vm.refresh()
            older = false
            vm.refresh()
            val current = vm.state.value
            assertEquals(!olderDenied, current.readOnly)
            assertEquals(!olderDenied, current.failed)
            hold.complete(Unit)
            assertEquals(current, vm.state.value)
        }
    }

    @Test fun vendorReadDistinguishesSessionAndVerificationFailuresFromRoleDenial() {
        for (error in listOf(
            ApiError(401, "session_expired", "Session expired"),
            ApiError(403, "step_up_required", "Verification required"),
            ApiError(403, "step_up_unavailable", "Verification unavailable"),
        )) {
            val vm = VendorsViewModel(object : InventoryBackend by FakeBackend() {
                override suspend fun vendors(): List<VendorChoice> = throw error
            })
            vm.refresh()
            assertEquals(error.message, vm.state.value.message)
            assertNull(vm.state.value.readError)
            assertFalse(vm.state.value.readOnly)
        }
    }

    @Test fun vendorsAreRenamedAndDeletedWhenUnused() {
        val b = FakeBackend()
        val vm = VendorsViewModel(b)
        vm.refresh()
        assertEquals(2, vm.state.value.vendors.size)
        assertEquals(1, vm.state.value.filaments.size)
        vm.rename(1, " Prusa Research ")
        vm.deleteVendor(2)
        vm.deleteFilament(9)
        assertEquals(listOf("rename:1:Prusa Research", "delv:2", "delf:9"), b.calls)
        assertEquals(InventoryNote.Said(R.string.inventory_deleted), vm.state.value.note)
    }

    @Test fun aUsedFilamentIsRefusedWithItsCount() {
        val b = FakeBackend().apply { writeResult = InventoryResult.InUse(3) }
        val vm = VendorsViewModel(b)
        vm.refresh()
        vm.deleteFilament(9)
        assertEquals(InventoryNote.InUse(3), vm.state.value.note)
        assertFalse(vm.state.value.missing)
    }

    @Test fun anOldHubHidesTheEditAndDeleteButtonsAndNeverCrashes() {
        val b = FakeBackend(old = true)
        val vm = VendorsViewModel(b)
        vm.refresh()
        vm.deleteVendor(2)
        assertTrue(vm.state.value.missing)
        assertEquals(InventoryNote.NotOnHub, vm.state.value.note)
        assertFalse(vm.state.value.busy)
    }

    @Test fun offlineIsToldNotHidden() {
        val b = FakeBackend()
        val vm = VendorsViewModel(object : InventoryBackend by b {
            override suspend fun deleteVendor(id: Int): InventoryResult = throw ApiError(0, "offline", "gone")
        })
        vm.refresh()
        vm.deleteVendor(2)
        assertTrue(vm.state.value.note is InventoryNote.Failed)
        assertFalse(vm.state.value.missing)
    }

    // ---- 403 for a device token: hand off to the console (D-B2-15) ----

    @Test fun theSampleStartIs403HandsOffToTheConsoleStartPage() {
        val b = FakeBackend().apply { stateAnswer = stateOf(empty = true); demoResult = InventoryResult.AdminOnly }
        val vm = InventoryViewModel(b)
        var started = false
        vm.startSample { started = true }
        assertEquals(InventoryNote.Console(null), vm.state.value.note)
        assertFalse(started)
    }

    @Test fun currencyFieldsAndDeletesHandOffToTheirConsoleScreens() {
        val b = FakeBackend().apply { stateAnswer = stateOf(); writeResult = InventoryResult.AdminOnly }
        val inv = InventoryViewModel(b)
        inv.refresh()
        inv.saveCurrency("USD")
        assertEquals(InventoryNote.Console("currency"), inv.state.value.note)
        assertEquals("EUR", inv.state.value.currency)
        val fields = FieldsViewModel(b)
        fields.refresh()
        fields.save("spool", "k", "K", "text")
        assertEquals(InventoryNote.Console("fields"), fields.state.value.note)
        fields.move("spool", "a", 1)
        assertEquals(InventoryNote.Console("fields"), fields.state.value.note)
        val vendors = VendorsViewModel(b)
        vendors.refresh()
        vendors.deleteVendor(1)
        assertEquals(InventoryNote.Console("vendors"), vendors.state.value.note)
        vendors.deleteFilament(9)
        assertEquals(InventoryNote.Console("vendors"), vendors.state.value.note)
        assertFalse(vendors.state.value.missing)
    }

    @Test fun failedRefreshAfterSaveRequiresAReadBeforeAnotherWrite() {
        val backend = FakeBackend().apply { writeResult = InventoryResult.SavedRefreshFailed }
        val fields = FieldsViewModel(backend)
        fields.refresh()
        val before = fields.state.value.fields
        fields.save("spool", "a", "Updated")
        assertEquals(InventoryNote.SavedRefreshFailed, fields.state.value.note)
        assertEquals(before, fields.state.value.fields)
        backend.writeResult = InventoryResult.Done
        fields.save("spool", "a", "Updated")
        assertTrue(backend.sent.isEmpty())
        fields.refresh()
        assertNull(fields.state.value.note)
        assertTrue(backend.sent.isEmpty())
        fields.save("spool", "a", "Next")
        assertEquals(1, backend.sent.size)
    }

    @Test fun unavailableVerificationDoesNotAssumeDirectoryPasswordLogin() {
        val note = noteOf(InventoryResult.StepUpUnavailable, R.string.inventory_field_saved, "fields")
        assertTrue(note is InventoryNote.Words)
        assertFalse(note == InventoryNote.Words(R.string.ent_auth_step_up_unavailable))
    }

    @Test fun permissionsAndVerificationNeverOfferConsoleAccess() {
        for ((result, text) in listOf(
            InventoryResult.PermissionDenied to R.string.inventory_role_denied,
            InventoryResult.StepUp to R.string.ent_auth_step_up_text,
            InventoryResult.StepUpUnavailable to R.string.inventory_verification_unavailable,
            InventoryResult.Reauthenticate to R.string.ent_auth_step_up_reauth_text,
        )) {
            val backend = FakeBackend().apply { stateAnswer = stateOf(); writeResult = result }
            val inventory = InventoryViewModel(backend)
            inventory.refresh()
            inventory.saveCurrency("USD")
            assertEquals(InventoryNote.Words(text), inventory.state.value.note)
            assertEquals("EUR", inventory.state.value.currency)
            assertFalse(inventory.state.value.busy)
            assertEquals(InventoryNote.Words(text), noteOf(result, R.string.inventory_field_saved, "fields"))
        }
    }

    @Test fun theHandOffCellsOfA403() {
        val hub = hubOf()
        assertEquals(HandOff.Open("https://hub.local/setup/#inventory/currency"), consoleHandOff("currency", hub.copy(console = ConsoleScreens(mapOf("currency" to "#inventory/currency"))), null))
        assertEquals(HandOff.Open("https://hub.local/setup/"), consoleHandOff(null, hub, null)) // the sample: the console's start page
        val off = hubOf(page = null)
        assertEquals(HandOff.OffHome("https://192.168.1.2:8710/setup/"), consoleHandOff(null, off, "https://192.168.1.2:8710/setup/"))
        assertEquals(HandOff.OffHome("Workshop"), consoleHandOff(null, off, null))
        assertEquals(HandOff.Hidden, consoleHandOff("fields", hub.copy(console = ConsoleScreens.NONE), null))
        assertEquals(HandOff.Hidden, consoleHandOff(null, null, null))
    }
}
