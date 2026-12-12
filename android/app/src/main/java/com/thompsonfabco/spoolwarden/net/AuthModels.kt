/**
 * Authentication and enterprise session models for the Spoolwarden Hub API.
 *
 * What lives here:
 * - [EnterpriseCapabilities], [EnterpriseUser], and [AuthSessionResult] returned by `/api/info` (enterprise block)
 *   and `/api/auth/login`, `/api/auth/exchange`, `/api/auth/mfa/verify`.
 *
 * How to add a DTO:
 * - Add `@Serializable` auth/session data classes here in `com.thompsonfabco.spoolwarden.net` and expose matching
 *   methods in `ApiAuth.kt`.
 */
package com.thompsonfabco.spoolwarden.net

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull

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
    @SerialName("mfa_token") val mfaToken: String = "", // the handle of an unfinished sign-in (state NEED) for mfa/verify
    @SerialName("pending_ref") val pendingRef: String = "", // the same handle under its newer name
    val options: List<JsonElement> = emptyList(), // the factors that can finish a NEED: objects with provider_id and fields
) {
    /** The sign-in is not finished: the Hub asks for a second step and sent no session token. */
    val needsSecondStep: Boolean get() = state == "NEED" || state == "CHALLENGE" || mfaRequired

    /** The session is restricted until the account finishes setup on the Hub web page; never a full session. */
    val needsSetup: Boolean
        get() = mustChangePassword || mfaEnrollRequired || phrEnrollRequired || restrictions.isNotEmpty()

    /** The handle `/api/auth/mfa/verify` takes to finish this sign-in; empty when the Hub sent none. */
    val secondStepRef: String get() = mfaToken.ifBlank { pendingRef }

    /**
     * A NEED the app can finish with a typed code (authenticator or recovery code) through `/api/auth/mfa/verify`.
     * A CHALLENGE, or a NEED whose factors all take something else (a passkey), is not one.
     */
    val takesCode: Boolean
        get() = state != "CHALLENGE" && needsSecondStep && secondStepRef.isNotBlank() &&
            (options.isEmpty() || options.any(::isCodeOption))

    /** A session that may only change its password first: the app offers the change, then signs in again. */
    val mustChangeFirst: Boolean
        get() = token.isNotBlank() && (mustChangePassword || "change_password" in restrictions)
}

/** One NEED option that takes a typed code: its `fields` hold `code` or `recovery_code` (or it is named by id only). */
private fun isCodeOption(option: JsonElement): Boolean {
    val fields = ((option as? JsonObject)?.get("fields") as? JsonArray)
        ?.mapNotNull { (it as? JsonPrimitive)?.contentOrNull }
    if (fields != null) return "code" in fields || "recovery_code" in fields
    val id = ((option as? JsonObject)?.get("provider_id") ?: option) as? JsonPrimitive
    return id?.contentOrNull in CODE_PROVIDERS
}

/** The factor ids that take a typed code, for options that name a factor without its fields. */
private val CODE_PROVIDERS = setOf("totp", "recovery")
