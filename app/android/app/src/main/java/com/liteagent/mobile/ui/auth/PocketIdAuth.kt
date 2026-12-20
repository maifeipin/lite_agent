package com.liteagent.mobile.ui.auth

import android.app.Activity
import android.content.Intent
import android.net.Uri
import com.liteagent.mobile.core.network.models.PocketIdStartResponse
import net.openid.appauth.AuthorizationException
import net.openid.appauth.AuthorizationRequest
import net.openid.appauth.AuthorizationResponse
import net.openid.appauth.AuthorizationServiceConfiguration
import net.openid.appauth.ResponseTypeValues
import java.net.URI
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64

const val POCKET_ID_ALLOWED_SERVER_ORIGIN = "https://mail.maifeipin.com"
const val POCKET_ID_ALLOWED_IDP_ORIGIN = "https://auth.maifeipin.com"
const val POCKET_ID_ANDROID_REDIRECT_URI = "https://mail.maifeipin.com/agent/android/oauth2redirect"

data class PkcePair(
    val codeVerifier: String,
    val codeChallenge: String
)

data class PendingPocketIdFlow(
    val serverUrl: String,
    val state: String,
    val nonce: String,
    val codeVerifier: String,
    val expectedRedirectUri: String = POCKET_ID_ANDROID_REDIRECT_URI
)

internal data class PocketIdRawIntentData(
    val actualRedirectUri: String?,
    val returnedState: String?,
    val authorizationCode: String?,
    val userCancelledError: Boolean,
    val authError: String?
)

sealed class PocketIdCallbackResult {
    data class Success(
        val state: String,
        val code: String,
        val verifier: String,
        val serverUrl: String
    ) : PocketIdCallbackResult()

    data class Cancelled(
        val message: String = "已取消 Pocket ID 登录"
    ) : PocketIdCallbackResult()

    data class Failure(
        val message: String
    ) : PocketIdCallbackResult()
}

private val VERIFIER_REGEX = Regex("^[A-Za-z0-9._~-]{43,128}$")
private val CHALLENGE_REGEX = Regex("^[A-Za-z0-9_-]{43}$")

internal fun computePkceS256Challenge(codeVerifier: String): String {
    require(VERIFIER_REGEX.matches(codeVerifier)) { "Invalid PKCE code_verifier format" }
    val digest = MessageDigest.getInstance("SHA-256")
        .digest(codeVerifier.toByteArray(Charsets.US_ASCII))
    val challenge = Base64.getUrlEncoder().withoutPadding().encodeToString(digest)
    require(CHALLENGE_REGEX.matches(challenge)) { "Invalid PKCE S256 code_challenge" }
    return challenge
}

internal fun generatePkceS256(random: SecureRandom = SecureRandom()): PkcePair {
    // 48 random bytes -> 64 Base64URL chars without padding (within 43..128 RFC 7636 range)
    val bytes = ByteArray(48)
    random.nextBytes(bytes)
    val verifier = Base64.getUrlEncoder().withoutPadding().encodeToString(bytes)
    return PkcePair(
        codeVerifier = verifier,
        codeChallenge = computePkceS256Challenge(verifier)
    )
}

internal fun isTrustedPocketIdServerUrl(
    serverUrl: String?,
    allowedOrigin: String = POCKET_ID_ALLOWED_SERVER_ORIGIN
): Boolean {
    if (serverUrl.isNullOrBlank()) return false
    return try {
        val actual = URI(serverUrl.trim())
        val expected = URI(allowedOrigin)
        val schemeOk = actual.scheme != null && actual.scheme.equals(expected.scheme, ignoreCase = true)
        val hostOk = actual.host != null && actual.host.equals(expected.host, ignoreCase = true)
        val portOk = actual.port == expected.port
        val pathOk = actual.rawPath.isNullOrEmpty() || actual.rawPath == "/"
        val noUserInfo = actual.rawUserInfo == null
        val noQuery = actual.rawQuery == null
        val noFragment = actual.rawFragment == null
        schemeOk && hostOk && portOk && pathOk && noUserInfo && noQuery && noFragment
    } catch (_: Exception) {
        false
    }
}

internal fun isTrustedPocketIdIdpEndpoint(
    endpointUrl: String?,
    allowedOrigin: String = POCKET_ID_ALLOWED_IDP_ORIGIN
): Boolean {
    if (endpointUrl.isNullOrBlank()) return false
    return try {
        val actual = URI(endpointUrl.trim())
        val expected = URI(allowedOrigin)
        val schemeOk = actual.scheme != null && actual.scheme.equals(expected.scheme, ignoreCase = true)
        val hostOk = actual.host != null && actual.host.equals(expected.host, ignoreCase = true)
        val portOk = actual.port == expected.port
        val pathOk = !actual.rawPath.isNullOrBlank() && actual.rawPath.startsWith("/")
        val noUserInfo = actual.rawUserInfo == null
        val noFragment = actual.rawFragment == null
        schemeOk && hostOk && portOk && pathOk && noUserInfo && noFragment
    } catch (_: Exception) {
        false
    }
}

internal fun isValidPocketIdRedirectUri(
    redirectUri: String?,
    expectedRedirectUri: String = POCKET_ID_ANDROID_REDIRECT_URI
): Boolean {
    if (redirectUri.isNullOrBlank()) return false
    return try {
        val actual = URI(redirectUri.trim())
        val expected = URI(expectedRedirectUri)
        val schemeOk = actual.scheme != null && actual.scheme.equals(expected.scheme, ignoreCase = true)
        val hostOk = actual.host != null && actual.host.equals(expected.host, ignoreCase = true)
        val portOk = actual.port == expected.port
        val pathOk = actual.rawPath == expected.rawPath
        val noUserInfo = actual.rawUserInfo == null
        val noFragment = actual.rawFragment == null
        schemeOk && hostOk && portOk && pathOk && noUserInfo && noFragment
    } catch (_: Exception) {
        false
    }
}

internal fun validatePocketIdCallback(
    pendingFlow: PendingPocketIdFlow?,
    resultCancelled: Boolean,
    userCancelledError: Boolean,
    authError: String?,
    redirectUri: String?,
    returnedState: String?,
    authorizationCode: String?
): PocketIdCallbackResult {
    if (pendingFlow == null) {
        return PocketIdCallbackResult.Failure("Pocket ID 登录状态已失效，请重新发起登录")
    }
    if (userCancelledError || (resultCancelled && authError.isNullOrBlank() && authorizationCode.isNullOrBlank())) {
        return PocketIdCallbackResult.Cancelled()
    }
    if (!authError.isNullOrBlank()) {
        return PocketIdCallbackResult.Failure("Pocket ID 授权失败：$authError")
    }
    if (!isValidPocketIdRedirectUri(redirectUri, pendingFlow.expectedRedirectUri)) {
        return PocketIdCallbackResult.Failure("回跳地址校验失败，已拒绝本次授权")
    }
    val expectedStateBytes = pendingFlow.state.toByteArray(Charsets.UTF_8)
    val actualStateBytes = returnedState?.toByteArray(Charsets.UTF_8)
    if (returnedState.isNullOrBlank() || actualStateBytes == null || !MessageDigest.isEqual(expectedStateBytes, actualStateBytes)) {
        return PocketIdCallbackResult.Failure("授权状态校验失败（state 不匹配），请重试")
    }
    val trimmedCode = authorizationCode?.trim().orEmpty()
    if (trimmedCode.isBlank()) {
        return PocketIdCallbackResult.Failure("未收到有效授权码，请重试")
    }
    return PocketIdCallbackResult.Success(
        state = pendingFlow.state,
        code = trimmedCode,
        verifier = pendingFlow.codeVerifier,
        serverUrl = pendingFlow.serverUrl
    )
}

internal fun buildPocketIdAuthRequest(
    start: PocketIdStartResponse,
    pkce: PkcePair,
    redirectUri: String = POCKET_ID_ANDROID_REDIRECT_URI
): AuthorizationRequest {
    require(isTrustedPocketIdIdpEndpoint(start.authorization)) {
        "Untrusted Pocket ID authorization endpoint"
    }
    require(isTrustedPocketIdIdpEndpoint(start.token)) {
        "Untrusted Pocket ID token endpoint"
    }
    require(isValidPocketIdRedirectUri(redirectUri)) { "Invalid Pocket ID redirect URI" }
    val serviceConfig = AuthorizationServiceConfiguration(
        Uri.parse(start.authorization),
        Uri.parse(start.token)
    )
    return AuthorizationRequest.Builder(
        serviceConfig,
        start.clientId,
        ResponseTypeValues.CODE,
        Uri.parse(redirectUri)
    )
        .setScope("openid profile")
        .setState(start.state)
        .setNonce(start.nonce)
        .setResponseMode(AuthorizationRequest.ResponseMode.QUERY)
        .setCodeVerifier(
            pkce.codeVerifier,
            pkce.codeChallenge,
            AuthorizationRequest.CODE_CHALLENGE_METHOD_S256
        )
        .setAdditionalParameters(
            mapOf("max_age" to start.maxAge.coerceAtLeast(1).toString())
        )
        .build()
}

internal fun extractPocketIdIntentData(data: Intent?): PocketIdRawIntentData {
    if (data == null) {
        return PocketIdRawIntentData(
            actualRedirectUri = null,
            returnedState = null,
            authorizationCode = null,
            userCancelledError = false,
            authError = null
        )
    }
    val authResponse = AuthorizationResponse.fromIntent(data)
    val authException = AuthorizationException.fromIntent(data)
    val userCancelledError = authException != null &&
        authException.type == AuthorizationException.TYPE_GENERAL_ERROR &&
        authException.code == AuthorizationException.GeneralErrors.USER_CANCELED_AUTH_FLOW.code
    val errorText = authException?.let { ex ->
        ex.errorDescription?.takeIf { it.isNotBlank() }
            ?: ex.error?.takeIf { it.isNotBlank() }
            ?: ex.message?.takeIf { it.isNotBlank() }
            ?: "code=${ex.code}"
    }
    // 严格读取 AppAuth 写入返回 Intent 的实际回跳 URI (data.data)，绝不回退到发起请求时的 redirectUri
    return PocketIdRawIntentData(
        actualRedirectUri = data.data?.toString(),
        returnedState = authResponse?.state,
        authorizationCode = authResponse?.authorizationCode,
        userCancelledError = userCancelledError,
        authError = errorText
    )
}

internal fun parsePocketIdActivityResult(
    pendingFlow: PendingPocketIdFlow?,
    resultCode: Int,
    data: Intent?,
    intentExtractor: (Intent?) -> PocketIdRawIntentData = ::extractPocketIdIntentData
): PocketIdCallbackResult {
    val raw = intentExtractor(data)
    return validatePocketIdCallback(
        pendingFlow = pendingFlow,
        resultCancelled = resultCode == Activity.RESULT_CANCELED,
        userCancelledError = raw.userCancelledError,
        authError = raw.authError,
        redirectUri = raw.actualRedirectUri,
        returnedState = raw.returnedState,
        authorizationCode = raw.authorizationCode
    )
}
