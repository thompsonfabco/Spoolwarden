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
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

data class EnterpriseLoginUiState(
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
            R.string.ent_auth_admins_local_only_denied -> "Administrator accounts must sign in with a local account."
            R.string.ent_signin_second_step_required ->
                "This account needs a second sign-in step (multi-factor). The app cannot complete it yet. Finish it on the Hub web page."
            R.string.ent_signin_setup_required ->
                "This account must finish setup (change password or enrol multi-factor) on the Hub web page before it can sign in here."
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

    private fun isDbUnavailable(e: ApiError): Boolean = e.code == "ent_db_unavailable"

    private fun errorMessageFor(e: ApiError): String {
        val fallback = when {
            isDbUnavailable(e) -> getString(R.string.ent_db_unavailable_banner)
            e.code == "admins_local_only" -> getString(R.string.ent_auth_admins_local_only_denied)
            e.code == "mfa_required" || e.code == "mfa_token_required" -> getString(R.string.ent_signin_mfa_required)
            e.code == "must_change_password" || e.code == "password_change_required" ->
                getString(R.string.ent_signin_password_change_required)
            else -> getString(R.string.ent_signin_failed)
        }
        return if (!e.noHubMessage && e.message.isNotBlank()) e.message else fallback
    }

    /**
     * Stops a sign-in answer that is not a full session: a second step (no token) or an account that must finish setup.
     * Nothing is stored and no token is applied; returns true when the answer was held back.
     */
    private fun holdBack(res: AuthSessionResult): Boolean {
        val message = when {
            res.needsSecondStep -> getString(R.string.ent_signin_second_step_required)
            res.needsSetup -> getString(R.string.ent_signin_setup_required)
            else -> return false
        }
        _state.update {
            it.copy(
                busy = false,
                error = message,
                mfaRequired = res.needsSecondStep || res.mfaEnrollRequired,
                passwordChangeRequired = res.mustChangePassword,
                dbUnavailable = false,
            )
        }
        return true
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
        _state.update { it.copy(busy = false, error = message) }
    }

    fun loginWithPassword(username: String, password: String, onSuccess: () -> Unit) {
        val cleanUser = username.trim()
        if (cleanUser.isEmpty() || password.isEmpty()) {
            _state.update { it.copy(error = getString(R.string.ent_signin_error_empty)) }
            return
        }
        viewModelScope.launch {
            _state.update {
                it.copy(
                    busy = true,
                    error = null,
                    mfaRequired = false,
                    passwordChangeRequired = false,
                    dbUnavailable = false,
                )
            }
            try {
                val res = api.login(cleanUser, password)
                if (holdBack(res)) return@launch
                val resolvedName = res.user?.username?.ifBlank { cleanUser } ?: cleanUser
                settings.saveUserSession(UserSession(resolvedName, res.role, res.permissions))
                session.applyUserToken(res.token)
                _state.update {
                    it.copy(busy = false, mfaRequired = false, passwordChangeRequired = false, dbUnavailable = false)
                }
                onSuccess()
            } catch (e: ApiError) {
                val isMfa = e.code == "mfa_required" || e.code == "mfa_token_required"
                val isPwChange = e.code == "must_change_password" || e.code == "password_change_required"
                val dbDown = isDbUnavailable(e)
                _state.update {
                    it.copy(
                        busy = false,
                        error = errorMessageFor(e),
                        mfaRequired = isMfa,
                        passwordChangeRequired = isPwChange,
                        dbUnavailable = dbDown,
                    )
                }
            } catch (e: Exception) {
                _state.update { it.copy(busy = false, error = e.message ?: getString(R.string.ent_signin_failed)) }
            }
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
        viewModelScope.launch {
            _state.update { it.copy(busy = true, error = null, dbUnavailable = false) }
            try {
                val res = api.exchangePkce(code, verifier, CALLBACK_URI)   // the redirect the code was minted for
                if (holdBack(res)) return@launch
                val resolvedName = res.user?.username ?: ""
                settings.saveUserSession(UserSession(resolvedName, res.role, res.permissions))
                session.applyUserToken(res.token)
                _state.update { it.copy(busy = false, dbUnavailable = false) }
                onSuccess()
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
