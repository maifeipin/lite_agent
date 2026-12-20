package com.liteagent.mobile

import android.app.Activity
import com.liteagent.mobile.core.network.ServerUrlNormalizer
import com.liteagent.mobile.core.network.models.PasskeyStatusResponse
import com.liteagent.mobile.core.network.models.PocketIdStartResponse
import com.liteagent.mobile.core.security.SecureTokenStorage
import com.liteagent.mobile.core.security.UserSession
import com.liteagent.mobile.core.update.AppUpdateManager
import com.liteagent.mobile.core.update.AppVersionDto
import com.liteagent.mobile.ui.pcbots.PcBotsAuthSnapshot
import com.liteagent.mobile.ui.pcbots.PcBotsRefreshOutcome
import com.liteagent.mobile.ui.pcbots.PcBotsSnapshotSource
import com.liteagent.mobile.ui.pcbots.buildTokenInjectionScript
import com.liteagent.mobile.ui.pcbots.handlePcBotsRefreshAuth
import com.liteagent.mobile.ui.pcbots.resolveUnpairedInjectionToken
import com.liteagent.mobile.ui.pcbots.shouldClearExpiredPcBotsSession
import com.liteagent.mobile.ui.auth.POCKET_ID_ANDROID_REDIRECT_URI
import com.liteagent.mobile.ui.auth.PendingPocketIdFlow
import com.liteagent.mobile.ui.auth.PocketIdCallbackResult
import com.liteagent.mobile.ui.auth.PocketIdRawIntentData
import com.liteagent.mobile.ui.auth.computePkceS256Challenge
import com.liteagent.mobile.ui.auth.generatePkceS256
import com.liteagent.mobile.ui.auth.isTrustedPocketIdIdpEndpoint
import com.liteagent.mobile.ui.auth.isTrustedPocketIdServerUrl
import com.liteagent.mobile.ui.auth.isValidPocketIdRedirectUri
import com.liteagent.mobile.ui.auth.parsePocketIdActivityResult
import com.liteagent.mobile.ui.auth.validatePocketIdCallback
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.runTest
import org.junit.Assert.*
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class PocketIdAuthTest {

    @Test
    fun pkce_s256_matches_rfc7636_and_server_contract() {
        val pkce = generatePkceS256()
        assertTrue(
            "code_verifier 必须符合服务端 [A-Za-z0-9._~-]{43,128} 校验",
            Regex("^[A-Za-z0-9._~-]{43,128}$").matches(pkce.codeVerifier)
        )
        assertTrue(
            "code_challenge 必须符合服务端 43 位 Base64URL 校验",
            Regex("^[A-Za-z0-9_-]{43}$").matches(pkce.codeChallenge)
        )
        assertEquals(pkce.codeChallenge, computePkceS256Challenge(pkce.codeVerifier))
        assertNotEquals(pkce.codeVerifier, pkce.codeChallenge)
    }

    @Test
    fun trusted_server_and_idp_allowlist_blocks_untrusted_origins() {
        // 受信任服务端
        assertTrue(isTrustedPocketIdServerUrl("https://mail.maifeipin.com"))
        assertTrue(isTrustedPocketIdServerUrl("https://mail.maifeipin.com/"))

        // 不可信服务端（HTTP、非白名单域名、自定义端口、子路径、userinfo）
        assertFalse(isTrustedPocketIdServerUrl(null))
        assertFalse(isTrustedPocketIdServerUrl(""))
        assertFalse(isTrustedPocketIdServerUrl("http://mail.maifeipin.com"))
        assertFalse(isTrustedPocketIdServerUrl("https://evil.example.com"))
        assertFalse(isTrustedPocketIdServerUrl("https://mail.maifeipin.com:8443"))
        assertFalse(isTrustedPocketIdServerUrl("https://mail.maifeipin.com/proxy"))
        assertFalse(isTrustedPocketIdServerUrl("https://evil@mail.maifeipin.com"))

        // 受信任身份提供方端点
        assertTrue(isTrustedPocketIdIdpEndpoint("https://auth.maifeipin.com/authorize"))
        assertTrue(isTrustedPocketIdIdpEndpoint("https://auth.maifeipin.com/api/oidc/token"))

        // 不可信身份提供方端点
        assertFalse(isTrustedPocketIdIdpEndpoint(null))
        assertFalse(isTrustedPocketIdIdpEndpoint("http://auth.maifeipin.com/authorize"))
        assertFalse(isTrustedPocketIdIdpEndpoint("https://evil.example.com/authorize"))
        assertFalse(isTrustedPocketIdIdpEndpoint("https://auth.maifeipin.com:8443/authorize"))
        assertFalse(isTrustedPocketIdIdpEndpoint("https://auth.maifeipin.com"))
        assertFalse(isTrustedPocketIdIdpEndpoint("https://evil@auth.maifeipin.com/authorize"))
    }

    @Test
    fun redirect_uri_validation_rejects_abnormal_uris() {
        assertTrue(isValidPocketIdRedirectUri(POCKET_ID_ANDROID_REDIRECT_URI))
        assertTrue(isValidPocketIdRedirectUri("$POCKET_ID_ANDROID_REDIRECT_URI?code=abc&state=xyz"))

        // 异常回跳 URI 必须全部拒绝
        assertFalse(isValidPocketIdRedirectUri(null))
        assertFalse(isValidPocketIdRedirectUri(""))
        assertFalse(isValidPocketIdRedirectUri("http://mail.maifeipin.com/agent/android/oauth2redirect"))
        assertFalse(isValidPocketIdRedirectUri("https://evil.example.com/agent/android/oauth2redirect"))
        assertFalse(isValidPocketIdRedirectUri("https://mail.maifeipin.com/agent/android/other"))
        assertFalse(isValidPocketIdRedirectUri("https://mail.maifeipin.com:8443/agent/android/oauth2redirect"))
        assertFalse(isValidPocketIdRedirectUri("https://evil@mail.maifeipin.com/agent/android/oauth2redirect"))
        assertFalse(isValidPocketIdRedirectUri("https://mail.maifeipin.com/agent/android/oauth2redirect#frag"))
        assertFalse(isValidPocketIdRedirectUri("customscheme://oauth2redirect"))
    }

    @Test
    fun parse_activity_result_validates_actual_returned_intent_uri_and_cancel() {
        val pkce = generatePkceS256()
        val flow = PendingPocketIdFlow(
            serverUrl = "https://mail.maifeipin.com",
            state = "state_intent_1",
            nonce = "nonce_intent_1",
            codeVerifier = pkce.codeVerifier
        )

        // 1. 用户取消（Intent 为 null 且 RESULT_CANCELED）
        val cancelledNull = parsePocketIdActivityResult(flow, Activity.RESULT_CANCELED, null)
        assertTrue(cancelledNull is PocketIdCallbackResult.Cancelled)

        // 2. RESULT_OK 但 Intent 为 null（缺少实际回跳 URI）必须拒绝
        val okNull = parsePocketIdActivityResult(flow, Activity.RESULT_OK, null)
        assertTrue(okNull is PocketIdCallbackResult.Failure)

        // 3. 即使 state 与 code 匹配，但 Intent.data (actualRedirectUri) 缺失时必须拒绝
        val missingActualUri = parsePocketIdActivityResult(flow, Activity.RESULT_OK, null) {
            PocketIdRawIntentData(
                actualRedirectUri = null,
                returnedState = flow.state,
                authorizationCode = "code_123",
                userCancelledError = false,
                authError = null
            )
        }
        assertTrue(missingActualUri is PocketIdCallbackResult.Failure)

        // 4. 实际回跳 URI 指向异常域名时必须拒绝
        val evilActualUri = parsePocketIdActivityResult(flow, Activity.RESULT_OK, null) {
            PocketIdRawIntentData(
                actualRedirectUri = "https://evil.example.com/agent/android/oauth2redirect?code=code_123&state=${flow.state}",
                returnedState = flow.state,
                authorizationCode = "code_123",
                userCancelledError = false,
                authError = null
            )
        }
        assertTrue(evilActualUri is PocketIdCallbackResult.Failure)

        // 5. 实际回跳 URI、state、code 全部合法时通过
        val validResult = parsePocketIdActivityResult(flow, Activity.RESULT_OK, null) {
            PocketIdRawIntentData(
                actualRedirectUri = "$POCKET_ID_ANDROID_REDIRECT_URI?code=code_ok_99&state=${flow.state}",
                returnedState = flow.state,
                authorizationCode = "code_ok_99",
                userCancelledError = false,
                authError = null
            )
        }
        assertTrue(validResult is PocketIdCallbackResult.Success)
        val success = validResult as PocketIdCallbackResult.Success
        assertEquals("code_ok_99", success.code)
        assertEquals(flow.state, success.state)
        assertEquals(pkce.codeVerifier, success.verifier)
    }

    @Test
    fun callback_cancel_returns_cancelled_result() {
        val pkce = generatePkceS256()
        val flow = PendingPocketIdFlow(
            serverUrl = "https://mail.maifeipin.com",
            state = "state_cancel_1",
            nonce = "nonce_1",
            codeVerifier = pkce.codeVerifier
        )

        val cancelledByResultCode = validatePocketIdCallback(
            pendingFlow = flow,
            resultCancelled = true,
            userCancelledError = false,
            authError = null,
            redirectUri = null,
            returnedState = null,
            authorizationCode = null
        )
        assertTrue(cancelledByResultCode is PocketIdCallbackResult.Cancelled)

        val cancelledByAppAuthError = validatePocketIdCallback(
            pendingFlow = flow,
            resultCancelled = true,
            userCancelledError = true,
            authError = "User cancelled flow",
            redirectUri = null,
            returnedState = null,
            authorizationCode = null
        )
        assertTrue(cancelledByAppAuthError is PocketIdCallbackResult.Cancelled)
    }

    @Test
    fun callback_rejects_missing_flow_abnormal_redirect_state_mismatch_and_missing_code() {
        val pkce = generatePkceS256()
        val flow = PendingPocketIdFlow(
            serverUrl = "https://mail.maifeipin.com",
            state = "expected_state_abc",
            nonce = "nonce_abc",
            codeVerifier = pkce.codeVerifier
        )

        // 1. 无待处理流程（重复回跳或进程重建丢失状态）
        val missingFlow = validatePocketIdCallback(
            pendingFlow = null,
            resultCancelled = false,
            userCancelledError = false,
            authError = null,
            redirectUri = POCKET_ID_ANDROID_REDIRECT_URI,
            returnedState = flow.state,
            authorizationCode = "auth_code_1"
        )
        assertTrue(missingFlow is PocketIdCallbackResult.Failure)

        // 2. IdP 返回授权错误
        val idpError = validatePocketIdCallback(
            pendingFlow = flow,
            resultCancelled = false,
            userCancelledError = false,
            authError = "access_denied",
            redirectUri = POCKET_ID_ANDROID_REDIRECT_URI,
            returnedState = flow.state,
            authorizationCode = null
        )
        assertTrue(idpError is PocketIdCallbackResult.Failure)
        assertTrue((idpError as PocketIdCallbackResult.Failure).message.contains("access_denied"))

        // 3. 异常回跳 URI
        val badRedirect = validatePocketIdCallback(
            pendingFlow = flow,
            resultCancelled = false,
            userCancelledError = false,
            authError = null,
            redirectUri = "https://evil.example.com/agent/android/oauth2redirect",
            returnedState = flow.state,
            authorizationCode = "auth_code_1"
        )
        assertTrue(badRedirect is PocketIdCallbackResult.Failure)

        // 4. state 不匹配
        val wrongState = validatePocketIdCallback(
            pendingFlow = flow,
            resultCancelled = false,
            userCancelledError = false,
            authError = null,
            redirectUri = POCKET_ID_ANDROID_REDIRECT_URI,
            returnedState = "tampered_state",
            authorizationCode = "auth_code_1"
        )
        assertTrue(wrongState is PocketIdCallbackResult.Failure)

        // 5. 缺少授权码
        val missingCode = validatePocketIdCallback(
            pendingFlow = flow,
            resultCancelled = false,
            userCancelledError = false,
            authError = null,
            redirectUri = POCKET_ID_ANDROID_REDIRECT_URI,
            returnedState = flow.state,
            authorizationCode = "   "
        )
        assertTrue(missingCode is PocketIdCallbackResult.Failure)
    }

    @Test
    fun pocket_id_start_and_exchange_saves_in_memory_short_lived_session_and_rejects_untrusted_endpoints() = runTest {
        val serverUrl = "https://mail.maifeipin.com"
        val storage = FakeTokenStorage(serverUrl)
        val fakeService = FakeApiService()
        val client = FakeApiClient(fakeService, storage)
        val pkce = generatePkceS256()

        // 1. 非白名单服务端（含 HTTP 自定义服务端）直接拒绝，不发起网络请求
        val untrustedServerRes = client.startPocketIdLogin("http://192.168.1.10:8000", pkce.codeChallenge)
        assertTrue(untrustedServerRes.isFailure)
        assertNull(fakeService.lastPocketIdChallenge)

        // 2. 服务端返回非白名单 IdP 端点时必须拒绝
        fakeService.pocketIdStartResponse = PocketIdStartResponse(
            clientId = "pocket-client-1",
            authorization = "https://evil.example.com/authorize",
            token = "https://auth.maifeipin.com/api/oidc/token",
            nonce = "n1",
            state = "s1",
            maxAge = 300
        )
        val untrustedIdpRes = client.startPocketIdLogin(serverUrl, pkce.codeChallenge)
        assertTrue(untrustedIdpRes.isFailure)

        // 恢复合法 IdP 端点
        fakeService.pocketIdStartResponse = PocketIdStartResponse(
            clientId = "pocket-client-1",
            authorization = "https://auth.maifeipin.com/authorize",
            token = "https://auth.maifeipin.com/api/oidc/token",
            nonce = "mock_nonce_123",
            state = "mock_state_123",
            maxAge = 300
        )

        // 3. 预置一个旧的账密持久会话（带 refresh_token），验证 Pocket ID 登录后被仅内存短期会话替代
        storage.saveSession(
            serverUrl = serverUrl,
            username = "legacy_user",
            sessionId = "legacy_sess",
            sessionToken = "legacy_tok",
            expiresAt = System.currentTimeMillis() / 1000 + 3600,
            refreshToken = "legacy_refresh_tok",
            refreshExpiresAt = System.currentTimeMillis() / 1000 + 86400 * 30,
            rememberMe = true
        )

        val startRes = client.startPocketIdLogin(serverUrl, pkce.codeChallenge)
        assertTrue(startRes.isSuccess)
        assertEquals(pkce.codeChallenge, fakeService.lastPocketIdChallenge)

        val startData = startRes.getOrThrow()
        val exchangeRes = client.exchangePocketIdLogin(
            serverUrl = serverUrl,
            state = startData.state,
            code = "auth_code_ok",
            codeVerifier = pkce.codeVerifier
        )
        assertTrue(exchangeRes.isSuccess)
        assertEquals(startData.state, fakeService.lastPocketIdExchangeRequest?.state)
        assertEquals("auth_code_ok", fakeService.lastPocketIdExchangeRequest?.code)
        assertEquals(pkce.codeVerifier, fakeService.lastPocketIdExchangeRequest?.verifier)

        val saved = storage.getSession(serverUrl)
        assertNotNull(saved)
        assertEquals("owner_user", saved!!.username)
        assertEquals("pocket_sess_001", saved.sessionId)
        assertEquals("pocket_short_lived_token", saved.sessionToken)
        assertTrue("短期会话应当有效", saved.isSessionValid)
        assertFalse("Pocket ID 会话必须以仅内存模式保存 (rememberMe=false)", saved.rememberMe)
        assertNull("Pocket ID 独立短期会话严禁携带 refresh_token", saved.refreshToken)
        assertFalse("Pocket ID 独立短期会话不可自动刷新", saved.canRefresh)
    }

    @Test
    fun password_fallback_works_after_pocket_id_failure_and_respects_status_switch() = runTest {
        val serverUrl = "https://mail.maifeipin.com"
        val storage = FakeTokenStorage(serverUrl)
        val fakeService = FakeApiService()
        val client = FakeApiClient(fakeService, storage)

        // 1. Pocket ID 发起或换取失败时，未写入坏会话，账密回退可正常登录
        fakeService.shouldFailPocketIdExchange = true
        val failedExchange = client.exchangePocketIdLogin(
            serverUrl = serverUrl,
            state = "s1",
            code = "c1",
            codeVerifier = generatePkceS256().codeVerifier
        )
        assertTrue(failedExchange.isFailure)
        assertNull(storage.getSession(serverUrl))

        val fallbackLogin = client.login(
            serverUrl = serverUrl,
            username = "admin",
            password = "secret",
            rememberMe = true
        )
        assertTrue("密码回退登录应成功", fallbackLogin.isSuccess)
        val fallbackSession = storage.getSession(serverUrl)
        assertNotNull(fallbackSession)
        assertEquals("admin", fallbackSession!!.username)
        assertTrue(fallbackSession.canRefresh)

        // 2. 服务端关闭账密登录开关时，状态查询返回 passwordLoginEnabled=false，且密码接口返回 403
        fakeService.passkeyStatusResponse = PasskeyStatusResponse(
            enabled = true,
            mode = "full",
            androidEnabled = true,
            passwordLoginEnabled = false
        )
        val statusRes = client.getPasskeyStatus(serverUrl)
        assertTrue(statusRes.isSuccess)
        assertTrue(statusRes.getOrThrow().isAndroidPasskeyAvailable)
        assertFalse(statusRes.getOrThrow().passwordLoginEnabled)

        fakeService.shouldFailLogin = true
        fakeService.loginFailureCode = 403
        fakeService.loginFailureMessage = "账号密码登录已关闭，请使用 Pocket ID 通行密钥登录"
        val blockedLogin = client.login(serverUrl, "admin", "secret", rememberMe = true)
        assertTrue(blockedLogin.isFailure)
        assertTrue(blockedLogin.exceptionOrNull()!!.message!!.contains("已关闭"))
    }

    @Test
    fun update_channels_isolate_release_and_debug_feeds_and_packages() {
        assertEquals(
            "https://github.com/maifeipin/lite_agent/releases/download/android-release-latest/update.json",
            AppUpdateManager.resolveGithubReleaseFeedUrl("release")
        )
        assertEquals(
            "https://github.com/maifeipin/lite_agent/releases/download/android-debug-latest/update.json",
            AppUpdateManager.resolveGithubReleaseFeedUrl("debug")
        )
        assertNull(AppUpdateManager.resolveGithubReleaseFeedUrl("unknown"))

        val debugDto = AppVersionDto(
            hasUpdate = true,
            channel = "debug",
            versionCode = 99,
            packageName = "com.liteagent.mobile.debug"
        )
        val releaseDto = AppVersionDto(
            hasUpdate = true,
            channel = "release",
            versionCode = 99,
            packageName = "com.liteagent.mobile"
        )
        // 正式版严禁接受调试版更新清单，调试版严禁接受正式版更新清单
        assertTrue(AppUpdateManager.isCompatibleUpdate(releaseDto, "com.liteagent.mobile", "release"))
        assertFalse(AppUpdateManager.isCompatibleUpdate(debugDto, "com.liteagent.mobile", "release"))
        assertTrue(AppUpdateManager.isCompatibleUpdate(debugDto, "com.liteagent.mobile.debug", "debug"))
        assertFalse(AppUpdateManager.isCompatibleUpdate(releaseDto, "com.liteagent.mobile.debug", "debug"))
    }

    @Test
    fun pc_bots_refresh_auth_covers_expiry_revocation_stale_race_manual_token_network_error_and_password_refresh() = runTest {
        val serverUrl = "https://mail.maifeipin.com"
        val targetUrl = "https://mail.maifeipin.com/mobile/"
        val now = System.currentTimeMillis() / 1000L

        // 1. Pocket ID 本地过期判定
        val validShortSession = UserSession(
            serverUrl = serverUrl,
            username = "owner",
            sessionId = "s1",
            sessionToken = "tok1",
            expiresAt = now + 3600,
            refreshToken = null,
            rememberMe = false
        )
        val expiredShortSession = validShortSession.copy(expiresAt = now - 10)
        val expiredRefreshableSession = expiredShortSession.copy(
            refreshToken = "rt1",
            refreshExpiresAt = now + 86400
        )
        assertFalse(shouldClearExpiredPcBotsSession(null, now))
        assertFalse(shouldClearExpiredPcBotsSession(validShortSession, now))
        assertTrue(shouldClearExpiredPcBotsSession(expiredShortSession, now))
        assertFalse(shouldClearExpiredPcBotsSession(expiredRefreshableSession, now))

        // 2 & 3. Pocket ID 短期会话被服务端提前吊销（WS auth.error / HTTP 401 均通过 refreshAuth + failedToken 上报）
        val storage = FakeTokenStorage(serverUrl)
        val fakeService = FakeApiService()
        val client = FakeApiClient(fakeService, storage)
        val pkce = generatePkceS256()
        val start = client.startPocketIdLogin(serverUrl, pkce.codeChallenge).getOrThrow()
        assertTrue(client.exchangePocketIdLogin(serverUrl, start.state, "code_ok", pkce.codeVerifier).isSuccess)
        val pocketSess = storage.getSession(serverUrl)!!
        val pocketSnap = PcBotsAuthSnapshot(
            serverUrl = serverUrl,
            targetUrl = targetUrl,
            token = pocketSess.sessionToken,
            source = PcBotsSnapshotSource.PROACTIVE,
            sessionId = pocketSess.sessionId
        )

        // 5. 网页手动输入错误 Token（failedToken 与原生注入快照不匹配）-> 严禁清除原生会话且严禁回传当前原生 Token
        val manualWrongRes = handlePcBotsRefreshAuth(
            serverUrl = serverUrl,
            failedToken = "manual_wrong_token_xyz",
            injectedSnapshot = pocketSnap,
            tokenStorage = storage,
            apiClient = client
        )
        assertEquals(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH, manualWrongRes.outcome)
        assertEquals("", manualWrongRes.tokenToInject)
        assertEquals(pocketSess.sessionId, storage.getSession(serverUrl)?.sessionId)

        // 缺少 failedToken 也严禁清除原生会话且严禁回传当前原生 Token
        val missingTokenRes = handlePcBotsRefreshAuth(
            serverUrl = serverUrl,
            failedToken = null,
            injectedSnapshot = pocketSnap,
            tokenStorage = storage,
            apiClient = client
        )
        assertEquals(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH, missingTokenRes.outcome)
        assertEquals("", missingTokenRes.tokenToInject)
        assertEquals(pocketSess.sessionId, storage.getSession(serverUrl)?.sessionId)

        // 匹配的原生注入凭据被拒绝 -> 原子清理并触发回统一登录页 (EXPLICIT_INVALID, tokenToInject="")
        val revokedRes = handlePcBotsRefreshAuth(
            serverUrl = serverUrl,
            failedToken = pocketSess.sessionToken,
            injectedSnapshot = pocketSnap,
            tokenStorage = storage,
            apiClient = client
        )
        assertEquals(PcBotsRefreshOutcome.EXPLICIT_INVALID, revokedRes.outcome)
        assertEquals("", revokedRes.tokenToInject)
        assertNull(storage.getSession(serverUrl))
        assertFalse(storage.hasValidSession(serverUrl))

        // 4. 旧会话认证失败消息迟到（原生已切换到新会话 B）：无论快照是旧 A 还是新 B，均返回 CREDENTIAL_MISMATCH 且严禁误清/回传 B
        val sessB = UserSession(
            serverUrl = serverUrl,
            username = "owner_b",
            sessionId = "sess_B",
            sessionToken = "tok_B",
            expiresAt = now + 7200,
            refreshToken = null,
            rememberMe = false
        )
        storage.saveSession(sessB)
        val staleSnapA = PcBotsAuthSnapshot(
            serverUrl = serverUrl,
            targetUrl = targetUrl,
            token = "tok_A",
            source = PcBotsSnapshotSource.PROACTIVE,
            sessionId = "sess_A"
        )
        val currentSnapB = PcBotsAuthSnapshot(
            serverUrl = serverUrl,
            targetUrl = targetUrl,
            token = "tok_B",
            source = PcBotsSnapshotSource.PROACTIVE,
            sessionId = "sess_B"
        )
        val staleResA = handlePcBotsRefreshAuth(serverUrl, "tok_A", staleSnapA, storage, client)
        assertEquals(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH, staleResA.outcome)
        assertEquals("", staleResA.tokenToInject)
        assertEquals("sess_B", storage.getSession(serverUrl)?.sessionId)

        val staleResB = handlePcBotsRefreshAuth(serverUrl, "tok_A", currentSnapB, storage, client)
        assertEquals(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH, staleResB.outcome)
        assertEquals("", staleResB.tokenToInject)
        assertEquals("sess_B", storage.getSession(serverUrl)?.sessionId)

        // 6. 密码会话网络故障/5xx -> TRANSIENT_FAILURE，不误登出，保留本地会话
        assertTrue(client.login(serverUrl, "admin", "secret", rememberMe = true).isSuccess)
        val pwSess = storage.getSession(serverUrl)!!
        val pwSnap = PcBotsAuthSnapshot(
            serverUrl = serverUrl,
            targetUrl = targetUrl,
            token = pwSess.sessionToken,
            source = PcBotsSnapshotSource.PROACTIVE,
            sessionId = pwSess.sessionId
        )
        fakeService.shouldFailRefresh = true
        fakeService.refreshFailureCode = 503
        val netErrRes = handlePcBotsRefreshAuth(serverUrl, pwSess.sessionToken, pwSnap, storage, client)
        assertEquals(PcBotsRefreshOutcome.TRANSIENT_FAILURE, netErrRes.outcome)
        assertEquals("5xx 故障不得误登出密码会话", pwSess.sessionId, storage.getSession(serverUrl)?.sessionId)

        // 7. 密码会话可正常续期 -> RENEWED，无感轮换新 Token
        fakeService.shouldFailRefresh = false
        val refreshedRes = handlePcBotsRefreshAuth(serverUrl, pwSess.sessionToken, pwSnap, storage, client)
        assertEquals(PcBotsRefreshOutcome.RENEWED, refreshedRes.outcome)
        assertEquals("refreshed_session_token", refreshedRes.tokenToInject)
        assertEquals("refreshed_session_token", storage.getSession(serverUrl)?.sessionToken)
    }

    @Test
    fun secure_token_storage_in_memory_lookup_normalizes_trailing_slash_urls() = runTest {
        val storage = object : SecureTokenStorage(context = null, cryptoEngine = FakeCryptoEngine()) {
            fun putInMemorySession(session: UserSession) {
                inMemorySessions[ServerUrlNormalizer.normalize(session.serverUrl)] = session
            }
        }
        val futureEpoch = (System.currentTimeMillis() / 1000L) + 3600L
        storage.putInMemorySession(
            UserSession(
                serverUrl = "https://mail.maifeipin.com",
                username = "pocket_user",
                sessionId = "mem_sess_norm_1",
                sessionToken = "mem_tok_norm_1",
                expiresAt = futureEpoch,
                refreshToken = null,
                refreshExpiresAt = 0L,
                reviewToken = "mem_rev_norm_1",
                reviewExpiresAt = futureEpoch,
                rememberMe = false
            )
        )

        // DEFAULT_SERVER_URL 末尾带 '/'，与规范化 key 查询必须全部命中仅内存 Pocket ID 会话
        assertEquals("mem_sess_norm_1", storage.getSession(SecureTokenStorage.DEFAULT_SERVER_URL)?.sessionId)
        assertEquals("mem_tok_norm_1", storage.getGeneralToken(SecureTokenStorage.DEFAULT_SERVER_URL))
        assertEquals("mem_rev_norm_1", storage.getReviewToken(SecureTokenStorage.DEFAULT_SERVER_URL))

        // 大写、默认 443 端口及多余空白也必须命中同一规范化条目
        val noisyUrl = "  HTTPS://MAIL.MAIFEIPIN.COM:443/  "
        assertEquals("mem_sess_norm_1", storage.getSession(noisyUrl)?.sessionId)
        assertEquals("mem_tok_norm_1", storage.getGeneralToken(noisyUrl))
        assertEquals("mem_rev_norm_1", storage.getReviewToken(noisyUrl))
    }

    @Test
    fun pc_bots_unpaired_token_injection_and_snapshot_empty_script() {
        val base = "https://mail.maifeipin.com"
        val pageUrl = "https://mail.maifeipin.com/mobile/"
        val activeSnap = PcBotsAuthSnapshot(base, pageUrl, "tok_initial_1")

        assertEquals("tok_initial_1", resolveUnpairedInjectionToken(pageUrl, activeSnap, activeRefreshCount = 0))
        // WebView loadUrl 尚未提交（url == null）时不直接注入，等待 onPageCommitVisible / onPageFinished
        assertNull(resolveUnpairedInjectionToken(null, activeSnap, activeRefreshCount = 0))
        // 跨源页面与 activeRefresh 进行中均拒绝未配对注入
        assertNull(resolveUnpairedInjectionToken("https://other.example.com/mobile/", activeSnap, activeRefreshCount = 0))
        assertNull(resolveUnpairedInjectionToken(pageUrl, activeSnap, activeRefreshCount = 1))

        // 空令牌快照本身不作为 bearer token 注入，改由 snapshot_empty 脚本唤醒前端等待器
        val emptySnap = PcBotsAuthSnapshot(base, pageUrl, "")
        assertNull(resolveUnpairedInjectionToken(pageUrl, emptySnap, activeRefreshCount = 0))

        val emptyScript = buildTokenInjectionScript(
            token = "",
            refreshedOk = false,
            outcome = "snapshot_empty"
        )
        assertTrue(emptyScript.contains("applyNativeToken"))
        assertTrue(emptyScript.contains("snapshot_empty"))
        assertTrue(emptyScript.contains("false"))
    }
}
