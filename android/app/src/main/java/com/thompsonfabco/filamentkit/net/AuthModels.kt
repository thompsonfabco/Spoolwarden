/**
 * Authentication and enterprise session models for the Spoolwarden Hub API.
 *
 * What lives here:
 * - [EnterpriseCapabilities], [EnterpriseUser], and [AuthSessionResult] returned by `/api/info` (enterprise block)
 *   and `/api/auth/login`, `/api/auth/exchange`.
 *
 * How to add a DTO:
 * - Add `@Serializable` auth/session data classes here in `com.thompsonfabco.filamentkit.net` and expose matching
 *   methods in `ApiAuth.kt`.
 */
package com.thompsonfabco.filamentkit.net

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
    val token: String,
    val user: EnterpriseUser? = null,
    val role: String = "",
    val permissions: List<String> = emptyList(),
    @SerialName("must_change_password") val mustChangePassword: Boolean = false,
)
