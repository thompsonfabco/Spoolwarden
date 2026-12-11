/**
 * Authentication and enterprise session models for the Spoolwarden Hub API.
 *
 * What lives here:
 * - [EnterpriseCapabilities], [EnterpriseUser], and [AuthSessionResult] returned by `/api/info` (enterprise block)
 *   and `/api/auth/login`, `/api/auth/exchange`.
 *
 * How to add a DTO:
 * - Add `@Serializable` auth/session data classes here in `com.thompsonfabco.spoolwarden.net` and expose matching
 *   methods in `ApiAuth.kt`.
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class EnterpriseCapabilities(
    val enabled: Boolean = false,
    @SerialName("login_required") val loginRequired: Boolean = false,
    val methods: List<String> = emptyList(),
)

@Serializable
data class EnterpriseUser(
    val id: String = "",
    val username: String = "",
)

@Serializable
data class AuthSessionResult(
    val token: String = "", // empty when the Hub wants a second sign-in step (state NEED / CHALLENGE)
    val user: EnterpriseUser? = null,
    val role: String = "",
    val permissions: List<String> = emptyList(),
    @SerialName("must_change_password") val mustChangePassword: Boolean = false,
    val state: String = "", // "NEED" or "CHALLENGE" while the sign-in is unfinished; empty on a session answer
    @SerialName("mfa_required") val mfaRequired: Boolean = false, // the account needs a second factor to finish
    @SerialName("mfa_enroll_required") val mfaEnrollRequired: Boolean = false, // the account must enrol a factor first
    @SerialName("phr_enroll_required") val phrEnrollRequired: Boolean = false, // the account must enrol a passkey first
    val restrictions: List<String> = emptyList(), // limits on the session (change_password, enrol_factor, ...)
) {
    /** The sign-in is not finished: the Hub asks for a second step and sent no session token. */
    val needsSecondStep: Boolean get() = state == "NEED" || state == "CHALLENGE" || mfaRequired

    /** The session is restricted until the account finishes setup on the Hub web page; never a full session. */
    val needsSetup: Boolean
        get() = mustChangePassword || mfaEnrollRequired || phrEnrollRequired || restrictions.isNotEmpty()
}
