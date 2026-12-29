/**
 * Declarative table of Spoolwarden Hub API endpoint paths, timeouts, and media-type/header constants.
 *
 * What lives here:
 * - [ApiEndpoints]: single source of truth for all HTTP path segments, timeout durations, and content-type headers
 *   used by `Api` and its domain extension files (`ApiAuth.kt`, `ApiSpools.kt`, `ApiPrinters.kt`, `ApiHistory.kt`,
 *   `ApiSettings.kt`).
 *
 * How to add an endpoint:
 * - Add a `val` (for static paths) or `fun` (for parameterized paths) returning `List<String>` of path segments to
 *   [ApiEndpoints], then call `request(ApiEndpoints.YOUR_ENDPOINT)` from the appropriate `Api*.kt` file.
 */
package com.thompsonfabco.spoolwarden.net

import okhttp3.MediaType.Companion.toMediaType

internal object ApiEndpoints {
    const val SLOW_READ_S = 120L
    const val DOWNLOAD_S = 600L
    const val EVENTS_EXTRA_S = 10L
    const val CLIENT_HEADER = "X-Spoolwarden-Client"

    val JPEG = "image/jpeg".toMediaType()
    val JSON = "application/json".toMediaType()

    // ---- Auth, pairing & app updates ----
    val INFO = listOf("api", "info")
    val AUTH_LOGIN = listOf("api", "auth", "login")
    val AUTH_EXCHANGE = listOf("api", "auth", "exchange")
    val AUTH_MFA_VERIFY = listOf("api", "auth", "mfa", "verify") // finishes a NEED sign-in with a typed code
    val AUTH_CHANGE_PASSWORD = listOf("api", "auth", "change-password") // allowed for a change_password session
    val AUTH_LOGOUT = listOf("api", "auth", "logout") // ends the session the bearer names
    val PAIR = listOf("api", "pair")
    val APP_APK = listOf("app.apk")

    // ---- Spools, intake, filaments, vendors, locations & storage ----
    val INTAKE_READ = listOf("api", "intake", "read")
    fun intakeRetry(readId: String) = listOf("api", "intake", "retry", readId)
    val INTAKE_ADD = listOf("api", "intake", "add")
    fun tag(uid: String) = listOf("api", "tags", uid)
    val SPOOLS = listOf("api", "spools")
    val SPOOL_LABELS = SPOOLS + "labels"  // Authenticated lookup of an opaque printed reference.
    val SPOOLS_LOW = listOf("api", "spools", "low")
    fun spool(id: Int) = listOf("api", "spools", id.toString())
    fun spoolLink(id: Int) = listOf("api", "spools", id.toString(), "link")
    fun spoolReturn(id: Int) = listOf("api", "spools", id.toString(), "return")
    fun spoolLabelSvg(id: Int) = listOf("api", "spools", id.toString(), "label.svg")
    val FILAMENTS = listOf("api", "filaments")
    val VENDORS = listOf("api", "vendors")
    val LOCATIONS = listOf("api", "locations")
    val STORAGE = listOf("api", "storage")

    // ---- Intake history, corrections, events, health & CSV export ----
    fun intakeHistory(vararg rest: String) = listOf("api", "intake", "history", *rest)
    val INTAKE_SHARE_CORRECTIONS = listOf("api", "intake", "share-corrections")
    val LABEL_READER_CORRECTIONS = listOf("api", "label-reader", "corrections")
    fun removeCorrection(id: String) = listOf("api", "label-reader", "corrections", id, "remove")
    val EVENTS = listOf("api", "events")
    fun undoEvent(id: Long) = listOf("api", "events", id.toString(), "undo")
    val HEALTH = listOf("api", "health")
    fun exportCsv(set: String) = listOf("api", "export", "$set.csv")
    const val SPOOLS_CSV = "inventory-spools" // the CSV set of every spool (0.8.0 Hub)
    const val SPOOLS_CSV_LEGACY = "spoolman-spools" // the same set under the name a 0.7.x Hub knows

    // ---- Printers, slots, mapping & usage ----
    val PRINTERS = listOf("api", "printers")
    val PRINTERS_TEST = listOf("api", "printers", "test")
    val PRINTERS_SCAN = listOf("api", "printers", "scan")
    fun printer(id: String) = listOf("api", "printers", id)
    fun printerCommand(id: String) = listOf("api", "printers", id, "command")
    fun printerCameraHls(id: String) = listOf("api", "printers", id, "camera", "index.m3u8")
    fun printerCameraMjpeg(id: String) = listOf("api", "printers", id, "camera.mjpeg")
    fun printerMap(id: String) = listOf("api", "printers", id, "map")
    fun printerReport(id: String) = listOf("api", "printers", id, "report")
    fun printerManualMap(id: String, vararg rest: String) = listOf("api", "printers", id, "manual-map", *rest)
    fun printerSlotLoad(id: String, label: String) = listOf("api", "printers", id, "slots", label, "load")
    fun printerAutoLoad(id: String) = listOf("api", "printers", id, "slots", "auto", "load")
    fun printerAutoChoose(id: String) = listOf("api", "printers", id, "auto", "choose")
    fun printerAutoCancel(id: String) = listOf("api", "printers", id, "auto", "cancel")
    fun printerSlotUnload(id: String, label: String) = listOf("api", "printers", id, "slots", label, "unload")
    fun printerSlotClear(id: String, label: String) = listOf("api", "printers", id, "slots", label, "clear")
    fun printerUsage(id: String) = listOf("api", "printers", id, "usage")
    fun undoUsage(entryId: String) = listOf("api", "usage", entryId, "undo")

    // ---- Settings, alerts, voice, profiles, hub & local library ----
    val ALERTS = listOf("api", "alerts")
    val ALERTS_TEST = listOf("api", "alerts", "test")
    val VOICE = listOf("api", "voice")
    val VOICE_TEST = listOf("api", "voice", "test")
    val PROFILES_STATUS = listOf("api", "profiles", "status")
    val SYNC_REBUILD = listOf("api", "sync", "rebuild")
    val PROFILES_LINES = listOf("api", "profiles", "lines")
    fun profileLine(lineId: String) = listOf("api", "profiles", "lines", lineId)
    fun profileLineFilaments(line: String) = listOf("api", "profiles", "lines", line, "filaments")
    val PROFILES_PARENTS = listOf("api", "profiles", "parents")
    val PROFILES_ORCA_PARENTS = listOf("api", "profiles", "orca-parents")
    val PROFILES_UPDATES = listOf("api", "profiles", "updates")
    val PROFILES_UPDATES_ACCEPT = listOf("api", "profiles", "updates", "accept")
    val PROFILES_RESTORE_DELETED = listOf("api", "profiles", "restore-deleted")
    val PROFILES_PROPOSE = listOf("api", "profiles", "propose")
    val PROFILES_UNCOVERED = listOf("api", "profiles", "uncovered")
    val PROFILES_BUILD = listOf("api", "profiles", "build")
    val LIBRARY_LOCAL = listOf("api", "library", "local")
    val LIBRARY_LOCAL_FORM = listOf("api", "library", "local", "form")
    fun libraryLocal(id: String) = listOf("api", "library", "local", id)
    val HUB = listOf("api", "hub")
    val DATASTORE_STATUS = listOf("api", "datastore-status") // the state of the Hub's database
    val SECURITY = listOf("api", "security") // the Hub's security settings, read-only
    val DEMO_LEAVE = listOf("api", "demo", "leave")

    // ---- Built-in inventory: first run, report, fields, currency, tidy-up (0.8.0 Hub) ----
    val DEMO_START = listOf("api", "demo", "start")
    val INVENTORY_STATE = listOf("api", "inventory", "state") // first run, report, old data and update card
    val INVENTORY_CURRENCY = listOf("api", "inventory", "currency") // the inventory currency
    fun inventoryFields(entity: String) = listOf("api", "inventory", "fields", entity)
    fun inventoryField(entity: String, key: String) = listOf("api", "inventory", "fields", entity, key)
    fun vendor(id: Int) = listOf("api", "vendors", id.toString())
    fun filament(id: Int) = listOf("api", "filaments", id.toString())
}
