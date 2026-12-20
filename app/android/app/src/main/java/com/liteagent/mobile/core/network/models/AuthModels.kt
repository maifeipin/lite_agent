package com.liteagent.mobile.core.network.models

import com.google.gson.annotations.SerializedName

internal fun defaultAndroidDeviceName(): String {
    val brand = runCatching { android.os.Build.BRAND.orEmpty().trim() }.getOrDefault("")
    val model = runCatching { android.os.Build.MODEL.orEmpty().trim() }.getOrDefault("")
    val combined = when {
        model.isBlank() -> brand
        brand.isBlank() || model.startsWith(brand, ignoreCase = true) -> model
        else -> "$brand $model"
    }.trim()
    return combined.ifBlank { "Android" }
}

data class LoginRequest(
    @SerializedName("username") val username: String,
    @SerializedName("password") val password: String,
    @SerializedName("remember_me") val rememberMe: Boolean = true,
    @SerializedName("client_type") val clientType: String = "android",
    @SerializedName("device_name") val deviceName: String = defaultAndroidDeviceName(),
    @SerializedName("device_id") val deviceId: String = ""
)

data class LoginResponse(
    @SerializedName("success") val success: Boolean = false,
    @SerializedName("username") val username: String? = null,
    @SerializedName("session_id") val sessionId: String? = null,
    @SerializedName("session_token") val sessionToken: String? = null,
    @SerializedName("access_token") val accessToken: String? = null,
    @SerializedName("expires_at") val expiresAt: Long = 0L,
    @SerializedName("access_token_expires_at") val accessTokenExpiresAt: Long = 0L,
    @SerializedName("refresh_token") val refreshToken: String? = null,
    @SerializedName("refresh_expires_at") val refreshExpiresAt: Long? = null,
    @SerializedName("scopes") val scopes: List<String>? = null,
    @SerializedName("remember_me") val rememberMe: Boolean = false,
    @SerializedName("review_token") val reviewToken: String? = null,
    @SerializedName("review_token_expires_at") val reviewTokenExpiresAt: Long = 0L,
    @SerializedName("scope") val scope: String? = null,
    @SerializedName("error") val error: String? = null
) {
    val effectiveSessionToken: String
        get() = sessionToken?.takeIf { it.isNotBlank() }
            ?: accessToken?.takeIf { it.isNotBlank() }
            ?: ""

    val effectiveExpiresAt: Long
        get() = if (expiresAt > 0L) expiresAt else accessTokenExpiresAt
}

data class RefreshRequest(
    @SerializedName("refresh_token") val refreshToken: String
)

data class RefreshResponse(
    @SerializedName("success") val success: Boolean = false,
    @SerializedName("username") val username: String? = null,
    @SerializedName("session_id") val sessionId: String? = null,
    @SerializedName("session_token") val sessionToken: String? = null,
    @SerializedName("access_token") val accessToken: String? = null,
    @SerializedName("expires_at") val expiresAt: Long = 0L,
    @SerializedName("access_token_expires_at") val accessTokenExpiresAt: Long = 0L,
    @SerializedName("refresh_token") val refreshToken: String? = null,
    @SerializedName("refresh_expires_at") val refreshExpiresAt: Long? = null,
    @SerializedName("review_token") val reviewToken: String? = null,
    @SerializedName("review_token_expires_at") val reviewTokenExpiresAt: Long = 0L,
    @SerializedName("error") val error: String? = null
) {
    val effectiveSessionToken: String
        get() = sessionToken?.takeIf { it.isNotBlank() }
            ?: accessToken?.takeIf { it.isNotBlank() }
            ?: ""

    val effectiveExpiresAt: Long
        get() = if (expiresAt > 0L) expiresAt else accessTokenExpiresAt
}

data class LogoutRequest(
    @SerializedName("refresh_token") val refreshToken: String? = null,
    @SerializedName("session_token") val sessionToken: String? = null,
    @SerializedName("review_token") val reviewToken: String? = null
)

data class LogoutResponse(
    @SerializedName("success") val success: Boolean = false,
    @SerializedName("message") val message: String? = null,
    @SerializedName("error") val error: String? = null
)

data class PasskeyStatusResponse(
    @SerializedName("enabled") val enabled: Boolean = false,
    @SerializedName("mode") val mode: String = "",
    @SerializedName("android_enabled") val androidEnabled: Boolean? = null,
    @SerializedName("password_login_enabled") val passwordLoginEnabled: Boolean = true
) {
    val isAndroidPasskeyAvailable: Boolean
        get() = enabled && (androidEnabled ?: (mode == "full"))
}

data class PocketIdStartRequest(
    @SerializedName("challenge") val challenge: String
)

data class PocketIdStartResponse(
    @SerializedName("clientId") val clientId: String = "",
    @SerializedName("authorization") val authorization: String = "",
    @SerializedName("token") val token: String = "",
    @SerializedName("nonce") val nonce: String = "",
    @SerializedName("state") val state: String = "",
    @SerializedName("maxAge") val maxAge: Int = 300,
    @SerializedName("error") val error: String? = null
)

data class PocketIdExchangeRequest(
    @SerializedName("state") val state: String,
    @SerializedName("code") val code: String,
    @SerializedName("verifier") val verifier: String
)
