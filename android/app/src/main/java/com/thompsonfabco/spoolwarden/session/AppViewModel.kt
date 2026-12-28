package com.thompsonfabco.spoolwarden.session

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.ViewModelStore
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.BuildConfig
import com.thompsonfabco.spoolwarden.alerts.AlertNotifier
import com.thompsonfabco.spoolwarden.alerts.AlertTarget
import com.thompsonfabco.spoolwarden.alerts.AlertsFeed
import com.thompsonfabco.spoolwarden.alerts.AlertsLauncher
import com.thompsonfabco.spoolwarden.alerts.AlertsStore
import com.thompsonfabco.spoolwarden.alerts.NotifyAction
import com.thompsonfabco.spoolwarden.ui.settings.VoiceModel
import com.thompsonfabco.spoolwarden.data.AppSecurityPrefs
import com.thompsonfabco.spoolwarden.data.Settings
import com.thompsonfabco.spoolwarden.drafts.Draft
import com.thompsonfabco.spoolwarden.drafts.DraftStore
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.ui.add.AddFlows
import com.thompsonfabco.spoolwarden.ui.add.IntakeApi
import com.thompsonfabco.spoolwarden.net.Discovery
import com.thompsonfabco.spoolwarden.net.LocalNetwork
import com.thompsonfabco.spoolwarden.ui.theme.Appearance
import com.thompsonfabco.spoolwarden.ui.theme.Look
import com.thompsonfabco.spoolwarden.ui.spool.LoadGate
import com.thompsonfabco.spoolwarden.update.ApkInstaller
import com.thompsonfabco.spoolwarden.update.FallbackUpdateSource
import com.thompsonfabco.spoolwarden.update.GitHubUpdateSource
import com.thompsonfabco.spoolwarden.update.HubOrGitHubSource
import com.thompsonfabco.spoolwarden.update.UpdateSource
import com.thompsonfabco.spoolwarden.update.Updater
import java.io.File
import java.io.IOException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

/**
 * What is read from the settings store before the first screen: the appearance, whether a Hub is paired, the theme this
 * phone chose (null: none yet) and the Hub's default theme as last seen (null: never).
 */
data class Startup(val appearance: Appearance, val paired: Boolean, val look: Look? = null, val hubLook: Look? = null)

/** Activity-wide state: settings, the one [ServerSession], the pairing router and the drafts on disk. */
class AppViewModel @JvmOverloads constructor(
    app: Application,
    val settings: Settings = Settings.create(app), // the stored pairing and choices; tests pass their own
) : AndroidViewModel(app) {
    init {
        LocalNetwork.install(app) // before anything below can open a socket
    }

    val router = PairRouter()
    val discovery = Discovery(app)
    val session = ServerSession(
        viewModelScope, settings.server, settings::save, discovery::hosts, router,
        localNetworkGranted = { LocalNetwork.granted(app) },
        change = settings::changeServer,
    )
    val drafts = DraftStore(File(app.filesDir, "drafts"))

    /** Whether a load into a printer is being written: a tag tapped meanwhile waits, and the load screen ignores Back. */
    val loadGate = LoadGate()

    /** The adds that are open (one per draft): their reads and adds go on whichever screen is showing. */
    val addFlows = AddFlows(
        viewModelScope, drafts,
        IntakeApi.of { this.session.api.value ?: throw ApiError.noHubPaired() },
    )

    private val updaterStore = ViewModelStore()

    /** This phone's own security rows: the two update switches (Settings > Updates). */
    val appSecurity = AppSecurityPrefs.create(app)

    /** The update checker ([appUpdater]), with this phone's two update switches. */
    val updater: Updater = ViewModelProvider(
        updaterStore,
        object : ViewModelProvider.Factory {
            @Suppress("UNCHECKED_CAST")
            override fun <T : ViewModel> create(modelClass: Class<T>): T =
                appUpdater(app, appSecurity, hub = { session.api.value?.let(UpdateSource::of) }, onProblem = router::report) as T
        },
    )[Updater::class.java]

    /** The switch "Alerts on this phone", the last event the watching service saw and the banners put away. */
    val alertsStore = AlertsStore.create(app)

    /** The banners, the Alerts list and the running-low count while the app is open; the test alert shows as a notification. */
    val alerts = AlertsFeed(
        viewModelScope, { session.api.value }, alertsStore,
        onTest = { AlertNotifier(app).act(listOf(NotifyAction.ShowTest(it))) },
        hub = session.config.map { c -> c?.takeIf { it.isPaired() }?.fingerprint },
    )

    /** The Weigh Station voice group: its state, and the saves and the Test the Settings page asks for. */
    internal val voice = VoiceModel(viewModelScope, { session.api.value }, router::report)

    private val _alertTap = MutableStateFlow<AlertTarget?>(null)

    /** Where a tapped alert notification wants to go; the navigation host takes it with [consumeAlertTap]. */
    val alertTap: StateFlow<AlertTarget?> = _alertTap.asStateFlow()

    fun openAlert(target: AlertTarget?) {
        if (target != null) _alertTap.value = target
    }

    fun consumeAlertTap() {
        _alertTap.value = null
    }

    /** The last Running low request the Spools screen acted on (survives rotation). */
    var handledLowRequests = 0

    /** Settings > Alerts > the switch: on starts the watching service (the app is showing), off stops it. */
    fun setAlertsOn(on: Boolean) {
        viewModelScope.launch {
            alertsStore.setOn(on)
            if (on) AlertsLauncher.start(getApplication()) else AlertsLauncher.stop(getApplication())
        }
    }

    /** Settings > Alerts > Send a test alert: the Hub hands the test out in the next events answer. */
    fun sendTestAlert() {
        viewModelScope.launch {
            try {
                session.api.value?.sendTestAlert()
                alerts.refresh(com.thompsonfabco.spoolwarden.alerts.AlertsUi.BANNER_DAYS)
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (_: Exception) {
                // the Hub could not be reached: there is nothing to show
            }
        }
    }

    private val draftsMutex = Mutex()
    private val _draftList = MutableStateFlow<List<Draft>>(emptyList())
    val draftList: StateFlow<List<Draft>> = _draftList.asStateFlow()

    init {
        purgeDrafts()
    }

    /** The last [PairRouter.pairAgainRequests] value the navigation host acted on (survives rotation). */
    var handledPairRequests = 0

    /** What the splash screen waits for: the stored pairing and appearance (null until both are read). */
    private val _startup = MutableStateFlow<Startup?>(null)
    val startup: StateFlow<Startup?> = _startup.asStateFlow()

    init {
        viewModelScope.launch {
            // a server is stored with a usable token: start on Home; none, or a revoked token: start on Pair
            _startup.value = Startup(
                settings.appearance.first(), settings.serverOrNull().isPaired(), settings.lookChoice.first(), settings.hubLook.first(),
            )
        }
    }

    /** The user's choice from the top bar's appearance menu; applies at once. */
    fun setAppearance(appearance: Appearance) {
        viewModelScope.launch { settings.setAppearance(appearance) }
    }

    /** The user's choice in Settings > Appearance > Theme; the theme recomposes at once. */
    fun setLook(look: Look) {
        viewModelScope.launch { settings.setLook(look) }
    }

    /** The Hub's default theme from its latest `GET api/info`: what a phone that has not chosen follows. */
    fun rememberHubLook(look: Look) {
        viewModelScope.launch { settings.setHubLook(look) }
    }

    /** At start: delete expired, photo-less and unreadable drafts ([DraftStore.purge]), then show what is left. */
    private fun purgeDrafts() {
        viewModelScope.launch(Dispatchers.IO) {
            draftsMutex.withLock {
                runCatching { drafts.purge(DraftStore.MAX_AGE_MS, open = addFlows.openIds()) }
                updateDraftList()
            }
        }
    }

    /** Home → Discard (confirmed): delete the draft and its photos. */
    fun discardDraft(id: String) {
        viewModelScope.launch(Dispatchers.IO) {
            addFlows.release(id)
            draftsMutex.withLock {
                runCatching { drafts.delete(id) }
                updateDraftList()
            }
        }
    }

    fun refreshDrafts() {
        viewModelScope.launch(Dispatchers.IO) {
            draftsMutex.withLock {
                updateDraftList()
            }
        }
    }

    private fun updateDraftList() {
        _draftList.value = try {
            drafts.list().filter { it.hasContent }.sortedByDescending { it.created }
        } catch (_: Exception) {
            emptyList()
        }
    }

    override fun onCleared() {
        updaterStore.clear()
    }

    /** Settings → Skip the fingerprint check for new servers. */
    fun setSkipFingerprintCheck(skip: Boolean) {
        viewModelScope.launch { settings.setSkipFingerprintCheck(skip) }
    }

    private val _trustFailed = MutableStateFlow(false)

    /** The last "Trust the new certificate" did not take effect; the notice that offered it says so. */
    val trustFailed: StateFlow<Boolean> = _trustFailed.asStateFlow()

    /** The notice that showed the failure is gone (or shows another certificate): the next one starts clean. */
    fun clearTrustFailed() {
        _trustFailed.value = false
    }

    /** Pair or a changed-certificate notice → Trust the new certificate; [then] runs only if the pin changed. */
    fun trustCertificate(expected: String, actual: String, then: () -> Unit = {}) {
        _trustFailed.value = false
        viewModelScope.launch {
            if (session.trustCertificate(expected, actual)) {
                router.clear()
                then()
            } else {
                _trustFailed.value = true
            }
        }
    }

    private val forgetGate = ForgetGate()

    /** True while Forget server runs (it may wait for the Hub); a second Forget meanwhile does nothing. */
    val forgetting: StateFlow<Boolean> = forgetGate.busy

    private val _forgets = MutableStateFlow(0) // count behind [forgets]

    /** Increases by one per Forget that ended with the Hub forgotten; the navigation host then opens pairing, once. */
    val forgets: StateFlow<Int> = _forgets.asStateFlow() // Forgets done in this process

    /** The last [forgets] value the navigation host acted on (survives rotation). */
    var handledForgets = 0 // the last [forgets] value acted on

    private val _forgetFailed = MutableStateFlow(false) // state behind [forgetFailed]

    /** The last Forget could not clear the stored pairing, which stays; Settings > Hub connection says so. */
    val forgetFailed: StateFlow<Boolean> = _forgetFailed.asStateFlow()

    /** A pairing finished: the notice about a failed Forget belongs to the one before. */
    fun clearForgetFailed() {
        _forgetFailed.value = false
    }

    /**
     * Settings → Forget server: the Hub revokes this phone's token first (best effort), then this phone forgets it. A
     * 401 for that token from then on is ignored; a write that arrives after the clear finds nothing to change.
     */
    fun forget() {
        viewModelScope.launch {
            forgetGate.run {
                _forgetFailed.value = false
                forgetSteps(
                    api = session.api.value,
                    baseUrl = session::baseUrl,
                    ignore = { router.ignoreToken(router.currentToken?.invoke()) },
                    clearLocal = { forgetOnPhone() },
                )
            }
        }
    }

    /** The stored pairing first: when it cannot be cleared, it stays and so does everything that goes with it. */
    private suspend fun forgetOnPhone() {
        try {
            settings.clear()
        } catch (_: IOException) {
            _forgetFailed.value = true
            return
        }
        // nothing of the old Hub stays: the watching service stops with it
        alertsStore.setOn(false)
        AlertsLauncher.stop(getApplication())
        alerts.clear()
        router.clear()
        _forgets.value += 1
    }
}

/**
 * The app's update checker, wired to this phone's two update switches ([prefs]): the paired Hub ([hub]) first and
 * GitHub Releases ([github]) after it while "Use GitHub when the Hub can't answer" is on, the Hub alone while it is off;
 * checks by itself while "Look for app updates by itself" is on. Both are read at each check; switching GitHub off also
 * takes GitHub's offer away at once.
 */
internal fun appUpdater(
    app: Application,
    prefs: AppSecurityPrefs,
    hub: () -> UpdateSource?,
    onProblem: (Throwable) -> Unit,
    github: UpdateSource = GitHubUpdateSource(),
): Updater = Updater(
    source = HubOrGitHubSource(
        hub = hub,
        withGitHub = FallbackUpdateSource(hub = hub, github = github),
        useGitHub = prefs::usesGitHub,
    ),
    installer = ApkInstaller(app),
    currentVersion = BuildConfig.VERSION_CODE,
    apkFile = File(app.cacheDir, "updates/filament-kit.apk"),
    onProblem = onProblem,
    words = { app.getString(it.text) },
    autoCheck = prefs::checksByItself,
    gitHubOn = prefs.updateGitHub,
)
