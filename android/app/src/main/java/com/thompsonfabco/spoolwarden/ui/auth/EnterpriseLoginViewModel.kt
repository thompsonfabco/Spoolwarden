package com.thompsonfabco.spoolwarden.ui.auth

import android.net.Uri
import androidx.lifecycle.SavedStateHandle
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.data.SettingsStore
import com.thompsonfabco.spoolwarden.data.UserSession
import com.thompsonfabco.spoolwarden.net.Api
import com.thompsonfabco.spoolwarden.net.ApiError
import com.thompsonfabco.spoolwarden.net.AuthSessionResult
import com.thompsonfabco.spoolwarden.net.EnterpriseCapabilities
import com.thompsonfabco.spoolwarden.session.ServerSession
import java.io.IOException
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonPrimitive

/** Which part of the sign-in the screen shows. */
enum class SignInStep {
    /** Username and password, or the browser sign-in. */
    Credentials,

    /** The Hub asked for a second factor: a code from an authenticator app or a recovery code. */
    Code,

    /** The account must change its password before it gets a full session. */
    ChangePassword,
}

data class EnterpriseLoginUiState(
    val step: SignInStep = SignInStep.Credentials, // the part of the sign-in the screen shows
    val busy: Boolean = false,
    val error: String? = null,
    val capabilities: EnterpriseCapabilities = EnterpriseCapabilities(),
    val mfaRequired: Boolean = false,
    val passwordChangeRequired: Boolean = false,
    val dbUnavailable: Boolean = false,
)

/**
 * Coordinates Enterprise authentication (direct password and generic PKCE browser client-login) against [Api],
 * persisting the resulting user role/permissions in [SettingsStore] and token in [ServerSession].
 */
class EnterpriseLoginViewModel(
    private val api: Api,
    private val session: ServerSession,
    private val settings: SettingsStore,
    private val handle: SavedStateHandle = SavedStateHandle(),
    private val getString: (Int) -> String = { resId ->
        when (resId) {
            R.string.ent_signin_error_empty -> "Enter your username and password."
            R.string.ent_db_unavailable_banner -> "Enterprise database is unavailable. Sign-in and changes are paused until it returns."
            R.string.ent_db_busy -> "Enterprise database is busy. Try again."
            R.string.ent_auth_admins_local_only_denied -> "Administrator accounts must sign in with a local account."
            R.string.ent_signin_second_step_required ->
                "This account needs a second sign-in step (multi-factor). The app cannot complete it yet. Finish it on the Hub web page."
            R.string.ent_signin_setup_required ->
                "This account must finish setup (change password or enrol multi-factor) on the Hub web page before it can sign in here."
            R.string.ent_signin_password_change_required -> "You must change your password before signing in."
            R.string.ent_signin_session_expired -> "Your session has expired. Sign in again to continue."
            R.string.ent_signin_code_error_empty -> "Enter the code."
            R.string.ent_signin_password_changed -> "Password changed. Sign in with your new password."
            R.string.ent_pw_error_empty -> "Enter your current and new password."
            R.string.ent_pw_error_mismatch -> "New passwords do not match."
            else -> "Sign-in failed."
        }
    },
) : ViewModel() {

    private val _state = MutableStateFlow(EnterpriseLoginUiState(capabilities = api.enterprise))
    val state: StateFlow<EnterpriseLoginUiState> = _state.asStateFlow()

    private var pendingPkceVerifier: String?
        get() = handle[KEY_PKCE_VERIFIER]
        set(value) {
            handle[KEY_PKCE_VERIFIER] = value
        }

    /** The `state` sent with the sign-in; the callback must bring the same one back (a link someone else started does not). */
    private var pendingPkceState: String?
        get() = handle[KEY_PKCE_STATE]
        set(value) {
            handle[KEY_PKCE_STATE] = value
        }

    /** The Hub's handle for a sign-in waiting for a code (state NEED); in memory only, never saved. */
    private var pendingMfaToken: String? = null

    /** The restricted session of an account that must change its password; in memory only, never applied. */
    private var restrictedToken: String? = null

    /** The account name of the sign-in in progress (typed, or the one the Hub answered), for the sign-in after a change. */
    private var signInName: String = ""

    private fun isDbUnavailable(e: ApiError): Boolean = e.code == "ent_db_unavailable"

    private fun isDbBusy(e: ApiError): Boolean =
        isDbUnavailable(e) && e.extra["reason"]?.jsonPrimitive?.contentOrNull in setOf("pool_exhausted", "conflict")

    private fun errorMessageFor(e: ApiError): String {
        val fallback = when {
            isDbBusy(e) -> getString(R.string.ent_db_busy)
            isDbUnavailable(e) -> getString(R.string.ent_db_unavailable_banner)
            e.code == "admins_local_only" -> getString(R.string.ent_auth_admins_local_only_denied)
            e.code == "mfa_required" || e.code == "mfa_token_required" -> getString(R.string.ent_signin_mfa_required)
            e.code == "session_expired" -> getString(R.string.ent_signin_session_expired)
            e.code == "must_change_password" || e.code == "password_change_required" ->
                getString(R.string.ent_signin_password_change_required)
            else -> getString(R.string.ent_signin_failed)
        }
        return if (!e.noHubMessage && e.message.isNotBlank()) e.message else fallback
    }

    /**
     * Stops a sign-in answer that is not a full session: a second step (no token) or an account that must finish setup.
     * Nothing is stored and no token is applied; returns true when the answer was held back. A code the app can take
     * opens [SignInStep.Code], a password that must change opens [SignInStep.ChangePassword]; anything else is
     * finished on the Hub web page.
     */
    private fun holdBack(res: AuthSessionResult): Boolean {
        pendingMfaToken = null
        restrictedToken = null
        val (step, message) = when {
            res.takesCode -> {
                pendingMfaToken = res.secondStepRef
                SignInStep.Code to null
            }
            res.needsSecondStep -> SignInStep.Credentials to getString(R.string.ent_signin_second_step_required)
            res.mustChangeFirst -> {
                restrictedToken = res.token
                res.user?.username?.takeIf { it.isNotBlank() }?.let { signInName = it }
                SignInStep.ChangePassword to getString(R.string.ent_signin_password_change_required)
            }
            res.needsSetup -> SignInStep.Credentials to getString(R.string.ent_signin_setup_required)
            else -> return false
        }
        _state.update {
            it.copy(
                step = step,
                busy = false,
                error = message,
                mfaRequired = res.needsSecondStep || res.mfaEnrollRequired,
                passwordChangeRequired = res.mustChangePassword || res.mustChangeFirst,
                dbUnavailable = false,
            )
        }
        return true
    }

    /** Stores and applies a full session, or holds the answer back ([holdBack]); [onSuccess] runs only for a full one. */
    private suspend fun finish(res: AuthSessionResult, onSuccess: () -> Unit) {
        if (holdBack(res)) return
        val resolvedName = res.user?.username?.ifBlank { signInName } ?: signInName
        settings.saveUserSession(UserSession(resolvedName, res.role, res.permissions))
        session.applyUserToken(res.token)
        _state.update {
            it.copy(
                step = SignInStep.Credentials,
                busy = false,
                mfaRequired = false,
                passwordChangeRequired = false,
                dbUnavailable = false,
            )
        }
        onSuccess()
    }

    fun loadCapabilities() {
        viewModelScope.launch {
            try {
                val caps = api.enterpriseCapabilities()
                _state.update { it.copy(capabilities = caps, dbUnavailable = false) }
            } catch (e: ApiError) {
                if (isDbUnavailable(e)) {
                    _state.update { it.copy(dbUnavailable = true, error = errorMessageFor(e)) }
                }
            } catch (_: Exception) {
                // Keep last known capabilities.
            }
        }
    }

    fun reportError(message: String) {
        _state.update { if (it.busy) it else it.copy(error = message) }
    }

    /** Sign-in actions arrive on the main thread. Mark the accepted action busy before launching its request. */
    private fun canSubmit(step: SignInStep): Boolean = _state.value.let { it.step == step && !it.busy }

    fun loginWithPassword(username: String, password: String, onSuccess: () -> Unit) {
        if (!canSubmit(SignInStep.Credentials)) return
        val cleanUser = username.trim()
        if (cleanUser.isEmpty() || password.isEmpty()) {
            _state.update { it.copy(error = getString(R.string.ent_signin_error_empty)) }
            return
        }
        signInName = cleanUser
        _state.update {
            it.copy(
                busy = true,
                error = null,
                mfaRequired = false,
                passwordChangeRequired = false,
                dbUnavailable = false,
            )
        }
        viewModelScope.launch {
            passwordSignIn(cleanUser, password, onSuccess)
        }
    }

    private suspend fun passwordSignIn(user: String, password: String, onSuccess: () -> Unit) {
        try {
            finish(api.login(user, password), onSuccess)
        } catch (e: ApiError) {
            val isMfa = e.code == "mfa_required" || e.code == "mfa_token_required"
            val isPwChange = e.code == "must_change_password" || e.code == "password_change_required"
            val dbDown = isDbUnavailable(e)
            _state.update {
                it.copy(
                    step = SignInStep.Credentials,
                    busy = false,
                    error = errorMessageFor(e),
                    mfaRequired = isMfa,
                    passwordChangeRequired = isPwChange,
                    dbUnavailable = dbDown,
                )
            }
        } catch (e: Exception) {
            _state.update {
                it.copy(step = SignInStep.Credentials, busy = false, error = e.message ?: getString(R.string.ent_signin_failed))
            }
        }
    }

    /** Sends the code for the sign-in waiting in [SignInStep.Code] to `/api/auth/mfa/verify`. */
    fun verifyCode(code: String, onSuccess: () -> Unit) {
        if (!canSubmit(SignInStep.Code)) return
        val ref = pendingMfaToken ?: return cancelStep()
        val clean = code.trim()
        if (clean.isEmpty()) {
            _state.update { it.copy(error = getString(R.string.ent_signin_code_error_empty)) }
            return
        }
        _state.update { it.copy(busy = true, error = null, dbUnavailable = false) }
        viewModelScope.launch {
            try {
                finish(api.verifyMfa(ref, clean), onSuccess)
            } catch (e: ApiError) {
                // an expired or used-up sign-in cannot take another code: start over from the form
                val expired = e.extra["code"]?.jsonPrimitive?.contentOrNull == "invalid_mfa_token" || e.code == "invalid_mfa_token"
                if (expired) pendingMfaToken = null
                _state.update {
                    it.copy(
                        step = if (expired) SignInStep.Credentials else SignInStep.Code,
                        busy = false,
                        error = errorMessageFor(e),
                        dbUnavailable = isDbUnavailable(e),
                    )
                }
            } catch (e: Exception) {
                _state.update { it.copy(busy = false, error = e.message ?: getString(R.string.ent_signin_failed)) }
            }
        }
    }

    /**
     * Changes the password with the restricted session the sign-in answered, ends that session, then signs in again
     * with the new password (a new answer may still ask for a code or for setup on the Hub web page).
     */
    fun changePassword(current: String, new: String, confirm: String, onSuccess: () -> Unit) {
        if (!canSubmit(SignInStep.ChangePassword)) return
        val token = restrictedToken ?: return cancelStep()
        if (current.isEmpty() || new.isEmpty()) {
            _state.update { it.copy(error = getString(R.string.ent_pw_error_empty)) }
            return
        }
        if (new != confirm) {
            _state.update { it.copy(error = getString(R.string.ent_pw_error_mismatch)) }
            return
        }
        _state.update { it.copy(busy = true, error = null, dbUnavailable = false) }
        viewModelScope.launch {
            try {
                api.changePassword(token, current, new)
            } catch (e: ApiError) {
                val expired = e.code == "session_expired"
                if (expired) restrictedToken = null
                _state.update {
                    it.copy(
                        step = if (expired) SignInStep.Credentials else it.step,
                        busy = false,
                        error = errorMessageFor(e),
                        mfaRequired = !expired && it.mfaRequired,
                        passwordChangeRequired = !expired && it.passwordChangeRequired,
                        dbUnavailable = isDbUnavailable(e),
                    )
                }
                return@launch
            } catch (e: Exception) {
                _state.update { it.copy(busy = false, error = e.message ?: getString(R.string.ent_signin_failed)) }
                return@launch
            }
            restrictedToken = null
            signOut(token)
            val name = signInName
            if (name.isBlank()) {
                _state.update {
                    it.copy(step = SignInStep.Credentials, busy = false, error = getString(R.string.ent_signin_password_changed))
                }
                return@launch
            }
            passwordSignIn(name, new, onSuccess)
        }
    }

    /** Leaves the code or change-password step for the sign-in form; a restricted session the app holds is ended. */
    fun cancelStep() {
        if (_state.value.let { it.busy || it.step == SignInStep.Credentials }) return
        val token = restrictedToken
        pendingMfaToken = null
        restrictedToken = null
        _state.update {
            it.copy(step = SignInStep.Credentials, busy = false, error = null, mfaRequired = false, passwordChangeRequired = false)
        }
        if (token != null) viewModelScope.launch { signOut(token) }
    }

    /** Ends a restricted session on the Hub; a failure is left alone (the session runs out on its own). */
    private suspend fun signOut(token: String) {
        try {
            api.logout(token)
        } catch (_: ApiError) {
            // refused or offline: nothing to show, the session expires on the Hub
        } catch (_: IOException) {
            // a certificate change: same, the pairing screen handles it on the next call
        }
    }

    /** Generates a PKCE S256 verifier/challenge pair and returns the generic client-login URL for Chrome Custom Tabs. */
    fun buildBrowserAuthUrl(baseUrl: String): String {
        val raw = ByteArray(32).also { SecureRandom().nextBytes(it) }
        val verifier = Base64.getUrlEncoder().withoutPadding().encodeToString(raw)
        val digest = MessageDigest.getInstance("SHA-256").digest(verifier.toByteArray(Charsets.US_ASCII))
        val challenge = Base64.getUrlEncoder().withoutPadding().encodeToString(digest)
        pendingPkceVerifier = verifier
        val state = Base64.getUrlEncoder().withoutPadding().encodeToString(ByteArray(24).also { SecureRandom().nextBytes(it) })
        pendingPkceState = state
        val cleanBase = baseUrl.trimEnd('/')
        return Uri.parse("$cleanBase/auth/client-login")
            .buildUpon()
            .appendQueryParameter("redirect_uri", CALLBACK_URI)
            .appendQueryParameter("code_challenge", challenge)
            .appendQueryParameter("code_challenge_method", "S256")
            .appendQueryParameter("state", state)
            .appendQueryParameter("client_type", "android")
            .build()
            .toString()
    }

    fun handleAuthCallback(uri: Uri, onSuccess: () -> Unit) {
        if (_state.value.busy) return
        val err = uri.getQueryParameter("error")
        if (!err.isNullOrBlank()) {
            val dbDown = err == "ent_db_unavailable"
            val msg = when (err) {
                "ent_db_unavailable" -> getString(R.string.ent_db_unavailable_banner)
                "admins_local_only" -> getString(R.string.ent_auth_admins_local_only_denied)
                else -> err
            }
            _state.update { it.copy(busy = false, error = msg, dbUnavailable = dbDown) }
            return
        }
        val code = uri.getQueryParameter("code")
        val verifier = pendingPkceVerifier
        val expectedState = pendingPkceState
        val gotState = uri.getQueryParameter("state")
        if (code.isNullOrBlank() || verifier.isNullOrBlank() || expectedState.isNullOrBlank() || gotState.isNullOrBlank() ||
            !MessageDigest.isEqual(gotState.toByteArray(Charsets.UTF_8), expectedState.toByteArray(Charsets.UTF_8))
        ) {
            _state.update { it.copy(busy = false, error = getString(R.string.ent_signin_failed)) }
            return
        }
        pendingPkceVerifier = null
        pendingPkceState = null
        signInName = ""
        _state.update { it.copy(busy = true, error = null, dbUnavailable = false) }
        viewModelScope.launch {
            try {
                finish(api.exchangePkce(code, verifier, CALLBACK_URI), onSuccess)   // the redirect the code was minted for
            } catch (e: ApiError) {
                val dbDown = isDbUnavailable(e)
                _state.update { it.copy(busy = false, error = errorMessageFor(e), dbUnavailable = dbDown) }
            } catch (e: Exception) {
                _state.update { it.copy(busy = false, error = e.message ?: getString(R.string.ent_signin_failed)) }
            }
        }
    }

    companion object {
        const val CALLBACK_URI = "spoolwarden://auth/callback"
        private const val KEY_PKCE_VERIFIER = "pending_pkce_verifier"
        private const val KEY_PKCE_STATE = "pending_pkce_state"
    }
}
