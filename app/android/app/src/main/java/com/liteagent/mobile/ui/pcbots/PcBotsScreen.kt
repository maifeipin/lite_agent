package com.liteagent.mobile.ui.pcbots

import android.Manifest
import android.annotation.SuppressLint
import android.app.DownloadManager
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.view.ViewGroup
import android.webkit.PermissionRequest
import android.webkit.URLUtil
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import com.google.gson.Gson
import com.liteagent.mobile.core.network.ApiClient
import com.liteagent.mobile.core.network.ServerUrlNormalizer
import com.liteagent.mobile.core.security.SecureTokenStorage
import com.liteagent.mobile.core.voice.OfflineAsrEngine
import com.liteagent.mobile.core.voice.OfflineVoiceModelManager
import com.liteagent.mobile.core.voice.OfflineVoiceResult
import com.liteagent.mobile.ui.theme.PrimaryIndigo
import com.liteagent.mobile.ui.theme.SurfaceElevated
import com.liteagent.mobile.ui.theme.TextSecondary
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID

private val pcBotsGson = Gson()
private const val VOICE_WEB_MESSAGE_CHANNEL = "AndroidPcCliVoiceChannel"

internal enum class PcBotsSnapshotSource {
    PROACTIVE,
    REFRESH_AUTH
}

internal data class PcBotsAuthSnapshot(
    val serverUrl: String,
    val targetUrl: String,
    val token: String,
    val source: PcBotsSnapshotSource = PcBotsSnapshotSource.PROACTIVE,
    val sessionId: String = ""
)

private data class VoiceBridgeRequest(
    val action: String? = null,
    val reqId: String? = null,
    val failedToken: String? = null,
    val target: String? = null,
    val botId: String? = null,
    val filename: String? = null,
    val content: String? = null,
    val mimeType: String? = null
)

private data class ActiveVoiceSession(
    val reqId: String,
    val target: String, // prompt | manager | offline
    val botId: String
)

internal fun buildMobilePwaUrl(serverUrl: String): String {
    val base = ServerUrlNormalizer.normalize(serverUrl).ifBlank {
        ServerUrlNormalizer.normalize(SecureTokenStorage.DEFAULT_SERVER_URL)
    }
    return "$base/mobile/"
}

internal fun extractOriginRule(targetUrl: String): String? {
    val u = targetUrl.toHttpUrlOrNull() ?: return null
    val scheme = u.scheme.lowercase()
    val host = u.host.lowercase()
    val defaultPort = if (scheme == "https") 443 else 80
    val hostPart = if (host.contains(":")) "[$host]" else host
    return if (u.port == defaultPort) "$scheme://$hostPart" else "$scheme://$hostPart:${u.port}"
}

internal fun isSameOrigin(url: String?, targetUrl: String): Boolean {
    if (url.isNullOrBlank() || targetUrl.isBlank()) return false
    val u1 = url.toHttpUrlOrNull() ?: return false
    val u2 = targetUrl.toHttpUrlOrNull() ?: return false
    return u1.scheme.equals(u2.scheme, ignoreCase = true) &&
        u1.host.equals(u2.host, ignoreCase = true) &&
        u1.port == u2.port
}

internal fun resolveTokenForUrl(url: String?, snapshot: PcBotsAuthSnapshot?): String? {
    if (snapshot == null) return null
    return if (isSameOrigin(url, snapshot.targetUrl)) snapshot.token else null
}

internal fun resolveSnapshotSource(
    requestedSource: PcBotsSnapshotSource,
    previousSnapshot: PcBotsAuthSnapshot?,
    normalizedServerUrl: String,
    loadedToken: String,
    activeRefreshForServer: Boolean,
    lastRefreshTokenForServer: String? = null,
    resetRefreshOrigin: Boolean = false
): PcBotsSnapshotSource {
    if (resetRefreshOrigin) {
        return requestedSource
    }
    if (requestedSource == PcBotsSnapshotSource.REFRESH_AUTH || activeRefreshForServer) {
        return PcBotsSnapshotSource.REFRESH_AUTH
    }
    if (lastRefreshTokenForServer != null && loadedToken == lastRefreshTokenForServer) {
        return PcBotsSnapshotSource.REFRESH_AUTH
    }
    if (previousSnapshot != null &&
        ServerUrlNormalizer.normalize(previousSnapshot.serverUrl) == normalizedServerUrl &&
        previousSnapshot.source == PcBotsSnapshotSource.REFRESH_AUTH &&
        previousSnapshot.token == loadedToken
    ) {
        return PcBotsSnapshotSource.REFRESH_AUTH
    }
    return requestedSource
}

internal fun shouldInjectUnpairedSnapshot(
    snapshot: PcBotsAuthSnapshot?,
    activeRefreshCount: Int = 0
): Boolean {
    if (snapshot == null) return false
    if (activeRefreshCount > 0) return false
    return snapshot.source == PcBotsSnapshotSource.PROACTIVE
}

internal fun resolveUnpairedInjectionToken(
    url: String?,
    snapshot: PcBotsAuthSnapshot?,
    activeRefreshCount: Int = 0
): String? {
    if (!shouldInjectUnpairedSnapshot(snapshot, activeRefreshCount)) return null
    return resolveTokenForUrl(url, snapshot)?.takeIf { it.isNotBlank() }
}

internal fun shouldClearExpiredPcBotsSession(
    session: com.liteagent.mobile.core.security.UserSession?,
    nowEpochSec: Long = System.currentTimeMillis() / 1000L
): Boolean {
    if (session == null) return false
    val sessionValid = session.sessionToken.isNotBlank() && session.expiresAt > nowEpochSec
    val canRefresh = !session.refreshToken.isNullOrBlank() && session.refreshExpiresAt > nowEpochSec
    return !sessionValid && !canRefresh
}

internal enum class PcBotsRefreshOutcome {
    RENEWED,
    TRANSIENT_FAILURE,
    EXPLICIT_INVALID,
    CREDENTIAL_MISMATCH
}

internal data class PcBotsRefreshResult(
    val outcome: PcBotsRefreshOutcome,
    val tokenToInject: String = ""
)

internal suspend fun handlePcBotsRefreshAuth(
    serverUrl: String,
    failedToken: String?,
    injectedSnapshot: PcBotsAuthSnapshot?,
    tokenStorage: SecureTokenStorage,
    apiClient: ApiClient?
): PcBotsRefreshResult {
    val normalizedServer = ServerUrlNormalizer.normalize(serverUrl)
    val snap = injectedSnapshot ?: return PcBotsRefreshResult(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH)
    if (ServerUrlNormalizer.normalize(snap.serverUrl) != normalizedServer) {
        return PcBotsRefreshResult(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH)
    }
    val injectedToken = snap.token.trim()
    val injectedSessionId = snap.sessionId.trim()
    val reportedFailed = failedToken?.trim().orEmpty()
    // 严格校验 Web 端上报的失败凭据就是原生最近注入的会话 Token：
    // 杜绝旧会话迟到消息或网页手动输入错误 Token 误清当前有效原生会话，也严禁回传当前原生 Token！
    if (injectedToken.isBlank() || injectedSessionId.isBlank() || reportedFailed.isBlank()) {
        return PcBotsRefreshResult(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH)
    }
    val matchesInjected = java.security.MessageDigest.isEqual(
        reportedFailed.toByteArray(Charsets.UTF_8),
        injectedToken.toByteArray(Charsets.UTF_8)
    )
    if (!matchesInjected) {
        return PcBotsRefreshResult(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH)
    }
    val currentBefore = try {
        tokenStorage.getSession(normalizedServer)
    } catch (_: Exception) {
        null
    } ?: return PcBotsRefreshResult(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH)
    if (currentBefore.sessionId != injectedSessionId) {
        return PcBotsRefreshResult(PcBotsRefreshOutcome.CREDENTIAL_MISMATCH)
    }

    val refreshedOk = try {
        apiClient?.handleUnauthorized(
            serverUrl = normalizedServer,
            tokenUsed = injectedToken,
            sessionIdUsed = injectedSessionId
        ) ?: false
    } catch (_: Exception) {
        false
    }

    val currentAfter = try {
        tokenStorage.getSession(normalizedServer)
    } catch (_: Exception) {
        null
    }

    return when {
        refreshedOk && currentAfter != null && currentAfter.sessionId == injectedSessionId && currentAfter.sessionToken.isNotBlank() -> {
            PcBotsRefreshResult(PcBotsRefreshOutcome.RENEWED, currentAfter.sessionToken)
        }
        currentAfter == null || currentAfter.sessionId != injectedSessionId -> {
            PcBotsRefreshResult(PcBotsRefreshOutcome.EXPLICIT_INVALID, "")
        }
        else -> {
            PcBotsRefreshResult(PcBotsRefreshOutcome.TRANSIENT_FAILURE, injectedToken)
        }
    }
}

internal fun buildTokenInjectionScript(
    token: String,
    refreshedOk: Boolean = true,
    reqId: String = "",
    outcome: String = ""
): String {
    val quoted = pcBotsGson.toJson(token)
    val okLiteral = if (refreshedOk) "true" else "false"
    if (reqId.isNotBlank() || outcome.isNotBlank()) {
        val reqLiteral = pcBotsGson.toJson(reqId)
        val outcomeArg = if (outcome.isNotBlank()) ", ${pcBotsGson.toJson(outcome)}" else ""
        return """
            (function() {
              try {
                if (typeof window.__onPcCliNativeToken === 'function') {
                  window.__onPcCliNativeToken($quoted, $okLiteral, $reqLiteral$outcomeArg);
                }
              } catch (e) {}
            })();
        """.trimIndent()
    }
    // 严格仅内存注入原生 Token（绝不写入 localStorage / sessionStorage，并清理历史未标记残留）
    return """
        (function() {
          try {
            var tok = $quoted;
            if (window.localStorage && window.localStorage.getItem('pc_cli_manual_token_persisted') !== '1') {
              window.localStorage.removeItem('pc_cli_client_token');
            }
            if (window.sessionStorage && (!window.localStorage || window.localStorage.getItem('pc_cli_manual_token_persisted') !== '1')) {
              window.sessionStorage.removeItem('pc_cli_token_source');
            }
            if (typeof window.__onPcCliNativeToken === 'function') {
              window.__onPcCliNativeToken(tok, $okLiteral);
              return;
            }
            window.__pcCliPendingNativeToken = { token: tok, refreshedOk: $okLiteral };
          } catch (e) {}
        })();
    """.trimIndent()
}

internal fun buildVoiceStateDispatchScript(reqId: String, state: String, target: String, message: String): String {
    val r = pcBotsGson.toJson(reqId)
    val s = pcBotsGson.toJson(state)
    val t = pcBotsGson.toJson(target)
    val m = pcBotsGson.toJson(message)
    return "if (window.__onPcCliVoiceState) { window.__onPcCliVoiceState($r, $s, $t, $m); }"
}

internal fun buildVoiceResultDispatchScript(
    reqId: String,
    target: String,
    botId: String,
    text: String,
    meta: String
): String {
    val r = pcBotsGson.toJson(reqId)
    val t = pcBotsGson.toJson(target)
    val b = pcBotsGson.toJson(botId)
    val txt = pcBotsGson.toJson(text)
    val m = pcBotsGson.toJson(meta)
    return "if (window.__onPcCliVoiceResult) { window.__onPcCliVoiceResult($r, $t, $b, $txt, $m); }"
}

@SuppressLint("SetJavaScriptEnabled")
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun PcBotsScreen(
    tokenStorage: SecureTokenStorage,
    apiClient: ApiClient? = null,
    onOpenDrawer: () -> Unit = {},
    onToggleQuickBar: () -> Unit = {},
    onOpenSettings: () -> Unit = {},
    modifier: Modifier = Modifier
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val clipboardManager = LocalClipboardManager.current
    val scope = rememberCoroutineScope()

    val rawActiveServer by tokenStorage.activeServerUrlFlow.collectAsState(initial = "")
    val activeServer = remember(rawActiveServer) {
        ServerUrlNormalizer.normalize(rawActiveServer)
    }
    val session by tokenStorage.sessionFlow.collectAsState(initial = null)
    val displayTargetUrl = remember(activeServer) {
        if (activeServer.isNotBlank()) buildMobilePwaUrl(activeServer)
        else buildMobilePwaUrl(SecureTokenStorage.DEFAULT_SERVER_URL)
    }

    // 离线语音模型管理器与 Sherpa-ONNX 引擎
    val modelManager = remember(context.applicationContext) { OfflineVoiceModelManager(context.applicationContext) }
    val asrEngine = remember(modelManager) { OfflineAsrEngine(modelManager) }
    val selectedVoiceModel by modelManager.selectedModel.collectAsState()
    var showVoiceModelSheet by remember { mutableStateOf(false) }
    var lastVoiceResult by remember { mutableStateOf<OfflineVoiceResult?>(null) }
    var activeVoiceSession by remember { mutableStateOf<ActiveVoiceSession?>(null) }
    var pendingPermissionSession by remember { mutableStateOf<ActiveVoiceSession?>(null) }

    // 飞行模式离线兜底草稿箱状态
    var offlineDraftText by remember { mutableStateOf("") }
    var offlineVoiceStatus by remember { mutableStateOf("") }
    var offlineRecording by remember { mutableStateOf(false) }
    var offlineTranscribing by remember { mutableStateOf(false) }

    // 将服务器地址、目标 URL 与对应 Token 绑定为原子快照：切换服务器时立即清空，严禁把旧服 Token 注入新服
    var readySnapshot by remember { mutableStateOf<PcBotsAuthSnapshot?>(null) }
    val currentServerState = rememberUpdatedState(activeServer)
    var activeRefreshAuthCount by remember { mutableIntStateOf(0) }
    val activeRefreshServers = remember { mutableStateMapOf<String, Int>() }
    val lastRefreshTokenByServer = remember { mutableStateMapOf<String, String>() }

    suspend fun syncAuthSnapshot(
        serverUrl: String,
        forceRefresh: Boolean = false,
        requestedSource: PcBotsSnapshotSource = PcBotsSnapshotSource.PROACTIVE,
        resetRefreshOrigin: Boolean = false
    ): PcBotsAuthSnapshot {
        val normNew = ServerUrlNormalizer.normalize(serverUrl)
        val prevSnap = readySnapshot
        val normPrev = prevSnap?.serverUrl?.let { ServerUrlNormalizer.normalize(it) }
        if (normPrev != null && normPrev != normNew && normNew == ServerUrlNormalizer.normalize(currentServerState.value)) {
            readySnapshot = null
        }
        try {
            apiClient?.ensureFreshSession(serverUrl, force = forceRefresh)
        } catch (_: Exception) {
        }
        val currentSession = try {
            tokenStorage.getSession(serverUrl)
        } catch (_: Exception) {
            null
        }
        if (shouldClearExpiredPcBotsSession(currentSession)) {
            val expired = currentSession!!
            try {
                tokenStorage.clearSession(
                    serverUrl = serverUrl,
                    matchingToken = expired.sessionToken,
                    matchingSessionId = expired.sessionId
                )
            } catch (_: Exception) {
            }
        }
        val targetForServer = buildMobilePwaUrl(serverUrl)
        val loadedToken = try {
            tokenStorage.getGeneralToken(serverUrl)
        } catch (_: Exception) {
            ""
        }
        val activeForSrv = (activeRefreshServers[normNew] ?: 0) > 0
        val effectiveSource = resolveSnapshotSource(
            requestedSource = requestedSource,
            previousSnapshot = readySnapshot ?: prevSnap,
            normalizedServerUrl = normNew,
            loadedToken = loadedToken,
            activeRefreshForServer = activeForSrv,
            lastRefreshTokenForServer = lastRefreshTokenByServer[normNew],
            resetRefreshOrigin = resetRefreshOrigin
        )
        if (effectiveSource == PcBotsSnapshotSource.REFRESH_AUTH) {
            lastRefreshTokenByServer[normNew] = loadedToken
        } else {
            lastRefreshTokenByServer.remove(normNew)
        }
        val snap = PcBotsAuthSnapshot(
            serverUrl = serverUrl,
            targetUrl = targetForServer,
            token = loadedToken,
            source = effectiveSource,
            sessionId = currentSession?.sessionId.orEmpty()
        )
        if (normNew == ServerUrlNormalizer.normalize(currentServerState.value)) {
            readySnapshot = snap
        }
        return snap
    }

    LaunchedEffect(activeServer, session?.sessionId, session?.sessionToken) {
        if (activeServer.isBlank()) return@LaunchedEffect
        syncAuthSnapshot(activeServer)
    }

    // 长时间停留在 PC Bots 页面（>1 小时）时，每 15 分钟静默预检续期并在页面内热更新 Token（不触发整页 reload）
    LaunchedEffect(activeServer) {
        if (activeServer.isBlank()) return@LaunchedEffect
        while (true) {
            kotlinx.coroutines.delay(15 * 60_000L)
            syncAuthSnapshot(activeServer)
        }
    }

    val currentSnapshotState = rememberUpdatedState(readySnapshot)

    var webViewRef by remember { mutableStateOf<WebView?>(null) }
    var registeredChannelTarget by remember { mutableStateOf<Pair<WebView, String>?>(null) }
    var loadProgress by remember { mutableIntStateOf(0) }
    var isLoading by remember { mutableStateOf(true) }
    var canGoBack by remember { mutableStateOf(false) }
    var errorMessage by remember { mutableStateOf<String?>(null) }
    var lastLoadedTargetUrl by remember { mutableStateOf("") }
    var pendingPageCommitInjection by remember { mutableStateOf(false) }

    fun dispatchVoiceState(sess: ActiveVoiceSession, state: String, message: String = "") {
        if (sess.target == "offline") {
            offlineRecording = (state == "recording")
            offlineTranscribing = (state == "transcribing")
            if (message.isNotBlank()) offlineVoiceStatus = message
            return
        }
        val wv = webViewRef ?: return
        wv.post {
            val snap = currentSnapshotState.value
            if (snap != null && isSameOrigin(wv.url, snap.targetUrl)) {
                wv.evaluateJavascript(
                    buildVoiceStateDispatchScript(sess.reqId, state, sess.target, message),
                    null
                )
            }
        }
    }

    fun dispatchVoiceResult(sess: ActiveVoiceSession, text: String, meta: String) {
        if (sess.target == "offline") {
            offlineDraftText = if (offlineDraftText.isBlank()) text else "${offlineDraftText.trim()} $text"
            offlineVoiceStatus = "识别完成 ($meta)"
            return
        }
        val wv = webViewRef ?: return
        wv.post {
            val snap = currentSnapshotState.value
            if (snap != null && isSameOrigin(wv.url, snap.targetUrl)) {
                wv.evaluateJavascript(
                    buildVoiceResultDispatchScript(sess.reqId, sess.target, sess.botId, text, meta),
                    null
                )
            }
        }
    }

    fun stopAndRunTranscription(sess: ActiveVoiceSession) {
        val spec = modelManager.selectedModel.value
        dispatchVoiceState(sess, "transcribing", "本地识别中 (${spec.displayName.substringBefore("（")})...")
        scope.launch {
            val res = asrEngine.stopAndTranscribe(spec)
            res.onSuccess { vr ->
                lastVoiceResult = vr
                val meta = String.format(
                    Locale.US,
                    "%s · %.2fs (RTF %.2f)",
                    vr.modelId.displayName.substringBefore("（"),
                    vr.inferenceSec,
                    vr.rtf
                )
                if (activeVoiceSession?.reqId == sess.reqId) {
                    if (vr.text.isBlank()) {
                        dispatchVoiceState(sess, "idle", "未识别到有效语音内容")
                    } else {
                        dispatchVoiceResult(sess, vr.text, meta)
                        dispatchVoiceState(sess, "idle", "")
                    }
                    activeVoiceSession = null
                }
            }.onFailure { err ->
                if (activeVoiceSession?.reqId == sess.reqId) {
                    dispatchVoiceState(sess, "idle", err.message ?: "离线语音识别失败")
                    activeVoiceSession = null
                }
            }
        }
    }

    fun beginRecording(sess: ActiveVoiceSession) {
        val spec = modelManager.selectedModel.value
        if (!modelManager.isInstalled(spec)) {
            showVoiceModelSheet = true
            dispatchVoiceState(sess, "idle", "请先下载离线语音模型")
            return
        }
        activeVoiceSession = sess
        val startRes = asrEngine.startRecording(
            onAutoStop = {
                stopAndRunTranscription(sess)
            }
        )
        startRes.onSuccess {
            dispatchVoiceState(sess, "recording", "正在聆听（${spec.displayName.substringBefore("（")}）...")
        }.onFailure { err ->
            activeVoiceSession = null
            dispatchVoiceState(sess, "idle", err.message ?: "启动录音失败")
        }
    }

    val recordAudioPermissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission()
    ) { granted ->
        val pending = pendingPermissionSession
        pendingPermissionSession = null
        if (granted && pending != null) {
            beginRecording(pending)
        } else if (pending != null) {
            dispatchVoiceState(pending, "idle", "未授予麦克风权限，无法语音输入")
        }
    }

    var pendingSafSave by remember { mutableStateOf<Pair<String, String>?>(null) }
    val createDocumentLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.CreateDocument("text/markdown")
    ) { destUri ->
        val pending = pendingSafSave
        pendingSafSave = null
        if (destUri == null || pending == null) return@rememberLauncherForActivityResult
        val (fileName, content) = pending
        scope.launch {
            val saved = withContext(Dispatchers.IO) {
                try {
                    val stream = context.contentResolver.openOutputStream(destUri)
                        ?: return@withContext false
                    stream.use { it.write(content.toByteArray(Charsets.UTF_8)) }
                    true
                } catch (_: Exception) {
                    false
                }
            }
            Toast.makeText(
                context,
                if (saved) "已保存文件: $fileName" else "保存文件失败: $fileName",
                Toast.LENGTH_SHORT
            ).show()
        }
    }

    fun handleVoiceToggle(reqId: String, target: String, botId: String) {
        val safeTarget = when (target) {
            "manager", "offline" -> target
            else -> "prompt"
        }
        val current = activeVoiceSession
        if (asrEngine.isRecording && current != null) {
            stopAndRunTranscription(current)
            return
        }
        val nextSession = ActiveVoiceSession(
            reqId = reqId.ifBlank { "native_${System.currentTimeMillis()}" },
            target = safeTarget,
            botId = botId
        )
        val granted = ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (!granted) {
            pendingPermissionSession = nextSession
            recordAudioPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
            return
        }
        beginRecording(nextSession)
    }

    fun cancelActiveVoiceSession() {
        val cur = activeVoiceSession
        activeVoiceSession = null
        asrEngine.cancelRecording()
        if (cur != null) {
            dispatchVoiceState(cur, "idle", "")
        }
    }

    fun registerVoiceWebMessageListener(wv: WebView, targetUrl: String) {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            return
        }
        val originRule = extractOriginRule(targetUrl) ?: return
        if (registeredChannelTarget?.first === wv && registeredChannelTarget?.second == originRule) return
        try {
            WebViewCompat.removeWebMessageListener(wv, VOICE_WEB_MESSAGE_CHANNEL)
        } catch (_: Exception) {
        }
        WebViewCompat.addWebMessageListener(
            wv,
            VOICE_WEB_MESSAGE_CHANNEL,
            setOf(originRule)
        ) { view, message, sourceOrigin, isMainFrame, _ ->
            // 仅接受可信主 Frame + 严格同源调用，彻底阻断 iframe 滥用
            if (!isMainFrame) return@addWebMessageListener
            val snap = currentSnapshotState.value ?: return@addWebMessageListener
            if (!isSameOrigin(sourceOrigin.toString(), snap.targetUrl)) return@addWebMessageListener
            val raw = message.data ?: return@addWebMessageListener
            val req = try {
                pcBotsGson.fromJson(raw, VoiceBridgeRequest::class.java)
            } catch (_: Exception) {
                null
            } ?: return@addWebMessageListener
            view.post {
                when (req.action) {
                    "toggle" -> handleVoiceToggle(
                        reqId = req.reqId.orEmpty(),
                        target = req.target.orEmpty(),
                        botId = req.botId.orEmpty()
                    )
                    "cancel" -> cancelActiveVoiceSession()
                    "openModels" -> showVoiceModelSheet = true
                    "saveTextFile" -> {
                        val rawContent = req.content ?: return@post
                        if (rawContent.length > 15 * 1024 * 1024) {
                            Toast.makeText(context, "文件内容过大，无法保存", Toast.LENGTH_SHORT).show()
                            return@post
                        }
                        val safeName = sanitizeDownloadFilename(req.filename.orEmpty(), "reply.md")
                        val mime = req.mimeType?.takeIf { it.isNotBlank() } ?: "text/markdown"
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                            scope.launch {
                                val saved = withContext(Dispatchers.IO) {
                                    saveTextToDownloadsQ(context, safeName, rawContent, mime)
                                }
                                Toast.makeText(
                                    context,
                                    if (saved) "已保存到下载目录: $safeName" else "保存文件失败: $safeName",
                                    Toast.LENGTH_SHORT
                                ).show()
                            }
                        } else {
                            // Android 8–9 走 SAF CreateDocument，无需申请 WRITE_EXTERNAL_STORAGE 权限
                            pendingSafSave = safeName to rawContent
                            try {
                                createDocumentLauncher.launch(safeName)
                            } catch (_: Exception) {
                                pendingSafSave = null
                                Toast.makeText(context, "无法打开系统保存对话框", Toast.LENGTH_SHORT).show()
                            }
                        }
                    }
                    "requestAuthSnapshot" -> {
                        val targetSrv = currentServerState.value
                        if (targetSrv.isBlank()) return@post
                        val normTargetSrv = ServerUrlNormalizer.normalize(targetSrv)
                        val canResetRefreshOrigin = (activeRefreshServers[normTargetSrv] ?: 0) == 0
                        scope.launch {
                            val snap = syncAuthSnapshot(
                                serverUrl = targetSrv,
                                forceRefresh = false,
                                requestedSource = PcBotsSnapshotSource.PROACTIVE,
                                resetRefreshOrigin = canResetRefreshOrigin
                            )
                            val sameActiveServer = normTargetSrv == ServerUrlNormalizer.normalize(currentServerState.value)
                            if (!sameActiveServer) return@launch
                            val tok = resolveUnpairedInjectionToken(view.url, snap, activeRefreshAuthCount)
                            if (tok != null) {
                                view.evaluateJavascript(buildTokenInjectionScript(tok), null)
                            } else if (snap.token.isBlank() && isSameOrigin(view.url, buildMobilePwaUrl(targetSrv))) {
                                view.evaluateJavascript(
                                    buildTokenInjectionScript(
                                        token = "",
                                        refreshedOk = false,
                                        outcome = "snapshot_empty"
                                    ),
                                    null
                                )
                            }
                        }
                    }
                    "refreshAuth" -> {
                        val refreshReqId = req.reqId?.trim().orEmpty()
                        if (refreshReqId.isEmpty()) return@post
                        val reportedFailedToken = req.failedToken
                        val snapshotAtRequest = currentSnapshotState.value
                        val targetSrv = currentServerState.value
                        val normTargetSrv = ServerUrlNormalizer.normalize(targetSrv)
                        activeRefreshAuthCount += 1
                        activeRefreshServers[normTargetSrv] = (activeRefreshServers[normTargetSrv] ?: 0) + 1
                        scope.launch {
                            try {
                                val result = handlePcBotsRefreshAuth(
                                    serverUrl = targetSrv,
                                    failedToken = reportedFailedToken,
                                    injectedSnapshot = snapshotAtRequest,
                                    tokenStorage = tokenStorage,
                                    apiClient = apiClient
                                )
                                val sameActiveServer = normTargetSrv == ServerUrlNormalizer.normalize(currentServerState.value)
                                when (result.outcome) {
                                    PcBotsRefreshOutcome.CREDENTIAL_MISMATCH -> {
                                        // 凭据不匹配（例如手动 Token 或迟到旧凭据）：严禁调用 syncAuthSnapshot，严禁回传当前原生 Token！
                                        if (sameActiveServer && isSameOrigin(view.url, buildMobilePwaUrl(targetSrv))) {
                                            view.evaluateJavascript(
                                                buildTokenInjectionScript(
                                                    token = "",
                                                    refreshedOk = false,
                                                    reqId = refreshReqId,
                                                    outcome = "mismatch"
                                                ),
                                                null
                                            )
                                        }
                                    }
                                    PcBotsRefreshOutcome.RENEWED -> {
                                        val snap = syncAuthSnapshot(
                                            serverUrl = targetSrv,
                                            forceRefresh = false,
                                            requestedSource = PcBotsSnapshotSource.REFRESH_AUTH
                                        )
                                        val tok = if (sameActiveServer) resolveTokenForUrl(view.url, snap) else null
                                        if (tok != null) {
                                            view.evaluateJavascript(
                                                buildTokenInjectionScript(
                                                    token = tok,
                                                    refreshedOk = true,
                                                    reqId = refreshReqId,
                                                    outcome = "renewed"
                                                ),
                                                null
                                            )
                                        }
                                    }
                                    PcBotsRefreshOutcome.EXPLICIT_INVALID -> {
                                        if (sameActiveServer && isSameOrigin(view.url, buildMobilePwaUrl(targetSrv))) {
                                            view.evaluateJavascript(
                                                buildTokenInjectionScript(
                                                    token = "",
                                                    refreshedOk = false,
                                                    reqId = refreshReqId,
                                                    outcome = "invalid"
                                                ),
                                                null
                                            )
                                        }
                                    }
                                    PcBotsRefreshOutcome.TRANSIENT_FAILURE -> {
                                        if (sameActiveServer && isSameOrigin(view.url, buildMobilePwaUrl(targetSrv))) {
                                            view.evaluateJavascript(
                                                buildTokenInjectionScript(
                                                    token = result.tokenToInject,
                                                    refreshedOk = false,
                                                    reqId = refreshReqId,
                                                    outcome = "transient_failure"
                                                ),
                                                null
                                            )
                                        }
                                    }
                                }
                            } finally {
                                val nextForSrv = ((activeRefreshServers[normTargetSrv] ?: 1) - 1).coerceAtLeast(0)
                                if (nextForSrv == 0) {
                                    activeRefreshServers.remove(normTargetSrv)
                                } else {
                                    activeRefreshServers[normTargetSrv] = nextForSrv
                                }
                                activeRefreshAuthCount = (activeRefreshAuthCount - 1).coerceAtLeast(0)
                            }
                        }
                    }
                }
            }
        }
        registeredChannelTarget = wv to originRule
    }

    // 退到后台时自动取消录音并在锁保护下释放 Native 模型内存；回到前台时主动检查并续期即将过期的会话 Token
    DisposableEffect(lifecycleOwner, activeServer) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_STOP) {
                if (asrEngine.isRecording) {
                    cancelActiveVoiceSession()
                }
                scope.launch {
                    asrEngine.releaseModel()
                }
            } else if (event == Lifecycle.Event.ON_RESUME) {
                if (activeServer.isNotBlank()) {
                    scope.launch {
                        syncAuthSnapshot(activeServer)
                    }
                }
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(observer)
        }
    }

    BackHandler(enabled = canGoBack) {
        webViewRef?.goBack()
    }

    // 仅在当前服务器的原子快照就绪后，才绑定同源消息通道、加载目标页面或同步最新主动快照（禁止 refreshAuth 快照走无 ID 注入）
    LaunchedEffect(readySnapshot) {
        val snap = readySnapshot ?: return@LaunchedEffect
        val wv = webViewRef ?: return@LaunchedEffect
        registerVoiceWebMessageListener(wv, snap.targetUrl)
        if (lastLoadedTargetUrl != snap.targetUrl) {
            errorMessage = null
            lastLoadedTargetUrl = snap.targetUrl
            pendingPageCommitInjection = snap.token.isNotBlank()
            wv.loadUrl(snap.targetUrl)
        } else if (shouldInjectUnpairedSnapshot(snap, activeRefreshAuthCount)) {
            val tok = resolveUnpairedInjectionToken(wv.url, snap, activeRefreshAuthCount)
            if (tok != null) {
                pendingPageCommitInjection = false
                wv.evaluateJavascript(buildTokenInjectionScript(tok), null)
            } else if (snap.token.isNotBlank()) {
                // WebView 首次 loadUrl 尚未提交 wv.url 时，标记挂起，待 onPageCommitVisible/onPageFinished 补注
                pendingPageCommitInjection = true
            }
        }
    }

    DisposableEffect(Unit) {
        onDispose {
            modelManager.cancelDownload()
            asrEngine.destroy()
            webViewRef?.let { wv ->
                if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
                    try {
                        WebViewCompat.removeWebMessageListener(wv, VOICE_WEB_MESSAGE_CHANNEL)
                    } catch (_: Exception) {
                    }
                }
                wv.stopLoading()
                wv.destroy()
            }
            webViewRef = null
            registeredChannelTarget = null
        }
    }

    if (showVoiceModelSheet) {
        VoiceModelSheet(
            modelManager = modelManager,
            mirrorBaseUrl = ServerUrlNormalizer.normalize(activeServer),
            lastResult = lastVoiceResult,
            onModelDeleted = { deletedSpec ->
                asrEngine.releaseIfMatches(deletedSpec)
            },
            onDismiss = { showVoiceModelSheet = false }
        )
    }

    Scaffold(
        modifier = modifier.fillMaxSize(),
        containerColor = MaterialTheme.colorScheme.background,
        contentWindowInsets = WindowInsets(0, 0, 0, 0),
        topBar = {
            Column {
                TopAppBar(
                    windowInsets = WindowInsets(0, 0, 0, 0),
                    navigationIcon = {
                        IconButton(onClick = onOpenDrawer) {
                            Icon(Icons.Default.Menu, contentDescription = "打开导航抽屉")
                        }
                    },
                    title = {
                        Column {
                            Text(
                                text = "PC 终端 (Bots)",
                                style = MaterialTheme.typography.titleMedium,
                                fontWeight = FontWeight.Bold,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                            Text(
                                text = displayTargetUrl.removePrefix("https://").removePrefix("http://"),
                                style = MaterialTheme.typography.bodySmall,
                                color = TextSecondary,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                    },
                    actions = {
                        IconButton(onClick = { showVoiceModelSheet = true }) {
                            Icon(Icons.Default.Mic, contentDescription = "离线语音模型设置", tint = TextSecondary)
                        }
                        IconButton(onClick = onToggleQuickBar) {
                            Icon(Icons.Default.Apps, contentDescription = "快捷切换栏", tint = TextSecondary)
                        }
                        IconButton(
                            onClick = {
                                val requestedServer = currentServerState.value
                                val normRequested = ServerUrlNormalizer.normalize(requestedServer)
                                scope.launch {
                                    val snap = syncAuthSnapshot(
                                        serverUrl = requestedServer,
                                        forceRefresh = false,
                                        requestedSource = PcBotsSnapshotSource.PROACTIVE,
                                        resetRefreshOrigin = true
                                    )
                                    if (normRequested != ServerUrlNormalizer.normalize(currentServerState.value)) {
                                        return@launch
                                    }
                                    errorMessage = null
                                    val wv = webViewRef ?: return@launch
                                    if (wv.url.isNullOrBlank() || !isSameOrigin(wv.url, snap.targetUrl)) {
                                        lastLoadedTargetUrl = snap.targetUrl
                                        wv.loadUrl(snap.targetUrl)
                                    } else {
                                        val clearLegacyScript = "(function(){try{if(window.localStorage&&window.localStorage.getItem('pc_cli_manual_token_persisted')!=='1'){window.localStorage.removeItem('pc_cli_client_token');}if(window.sessionStorage&&(!window.localStorage||window.localStorage.getItem('pc_cli_manual_token_persisted')!=='1')){window.sessionStorage.removeItem('pc_cli_token_source');}}catch(e){}})();"
                                        wv.evaluateJavascript(clearLegacyScript) {
                                            if (
                                                webViewRef === wv &&
                                                normRequested == ServerUrlNormalizer.normalize(currentServerState.value) &&
                                                isSameOrigin(wv.url, snap.targetUrl)
                                            ) {
                                                wv.reload()
                                            }
                                        }
                                    }
                                }
                            }
                        ) {
                            Icon(Icons.Default.Refresh, contentDescription = "刷新")
                        }
                        IconButton(onClick = onOpenSettings) {
                            Icon(Icons.Default.Settings, contentDescription = "设置", tint = TextSecondary)
                        }
                    }
                )
                if (isLoading && loadProgress in 1..99) {
                    LinearProgressIndicator(
                        progress = { loadProgress / 100f },
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(2.dp),
                        color = PrimaryIndigo
                    )
                }
            }
        }
    ) { innerPadding ->
        Box(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding)
        ) {
            val activeSnap = readySnapshot
            if (activeSnap == null) {
                Box(modifier = Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                    CircularProgressIndicator(color = PrimaryIndigo)
                }
            } else {
                AndroidView(
                    modifier = Modifier.fillMaxSize(),
                    factory = { ctx ->
                        WebView(ctx).apply {
                            layoutParams = ViewGroup.LayoutParams(
                                ViewGroup.LayoutParams.MATCH_PARENT,
                                ViewGroup.LayoutParams.MATCH_PARENT
                            )
                            isVerticalScrollBarEnabled = true
                            overScrollMode = android.view.View.OVER_SCROLL_IF_CONTENT_SCROLLS
                            setOnTouchListener { v, event ->
                                when (event.actionMasked) {
                                    android.view.MotionEvent.ACTION_DOWN,
                                    android.view.MotionEvent.ACTION_MOVE -> {
                                        v.parent?.requestDisallowInterceptTouchEvent(true)
                                    }
                                    android.view.MotionEvent.ACTION_UP,
                                    android.view.MotionEvent.ACTION_CANCEL -> {
                                        v.parent?.requestDisallowInterceptTouchEvent(false)
                                    }
                                }
                                false
                            }
                            setBackgroundColor(android.graphics.Color.parseColor("#0B1120"))
                            settings.apply {
                                javaScriptEnabled = true
                                domStorageEnabled = true
                                databaseEnabled = true
                                cacheMode = WebSettings.LOAD_DEFAULT
                                allowFileAccess = false
                                allowContentAccess = false
                                loadsImagesAutomatically = true
                                useWideViewPort = true
                                loadWithOverviewMode = false
                            }

                            registerVoiceWebMessageListener(this, activeSnap.targetUrl)

                            setDownloadListener { url, userAgent, contentDisposition, mimetype, _ ->
                                val snap = currentSnapshotState.value
                                val uri = try {
                                    Uri.parse(url)
                                } catch (_: Exception) {
                                    null
                                }
                                if (uri == null || (uri.scheme != "http" && uri.scheme != "https")) {
                                    return@setDownloadListener
                                }
                                if (snap == null || !isSameOrigin(url, snap.targetUrl)) {
                                    Toast.makeText(context, "已拦截非同源下载请求", Toast.LENGTH_SHORT).show()
                                    return@setDownloadListener
                                }
                                val guessed = URLUtil.guessFileName(url, contentDisposition, mimetype)
                                val uniqueName = makeUniqueDownloadFilename(guessed, "attachment")
                                try {
                                    val dm = context.getSystemService(Context.DOWNLOAD_SERVICE) as? DownloadManager
                                    if (dm != null) {
                                        val dlReq = DownloadManager.Request(uri).apply {
                                            if (!mimetype.isNullOrBlank()) setMimeType(mimetype)
                                            if (!userAgent.isNullOrBlank()) addRequestHeader("User-Agent", userAgent)
                                            setTitle(uniqueName)
                                            setDescription("Lite Agent PC Bot 附件下载")
                                            setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                                            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                                                setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, uniqueName)
                                            } else {
                                                // Android 8–9 写入应用专属外部下载目录，避免无 WRITE_EXTERNAL_STORAGE 抛异常
                                                setDestinationInExternalFilesDir(context, Environment.DIRECTORY_DOWNLOADS, uniqueName)
                                            }
                                        }
                                        dm.enqueue(dlReq)
                                        Toast.makeText(context, "已加入系统下载: $uniqueName", Toast.LENGTH_SHORT).show()
                                    } else {
                                        context.startActivity(Intent(Intent.ACTION_VIEW, uri))
                                    }
                                } catch (_: Exception) {
                                    try {
                                        context.startActivity(Intent(Intent.ACTION_VIEW, uri))
                                    } catch (_: Exception) {
                                        Toast.makeText(context, "启动下载失败: $uniqueName", Toast.LENGTH_SHORT).show()
                                    }
                                }
                            }

                            webChromeClient = object : WebChromeClient() {
                                override fun onProgressChanged(view: WebView?, newProgress: Int) {
                                    loadProgress = newProgress
                                    isLoading = newProgress < 100
                                }

                                override fun onPermissionRequest(request: PermissionRequest?) {
                                    if (request == null) return
                                    val snap = currentSnapshotState.value
                                    val originUrl = request.origin?.toString()
                                    if (snap != null && isSameOrigin(originUrl, snap.targetUrl)) {
                                        val allowed = request.resources.filter {
                                            it == PermissionRequest.RESOURCE_AUDIO_CAPTURE
                                        }.toTypedArray()
                                        if (allowed.isNotEmpty()) {
                                            request.grant(allowed)
                                            return
                                        }
                                    }
                                    request.deny()
                                }
                            }
                            webViewClient = object : WebViewClient() {
                                override fun shouldOverrideUrlLoading(
                                    view: WebView?,
                                    request: WebResourceRequest?
                                ): Boolean {
                                    val uri = request?.url ?: return false
                                    val urlStr = uri.toString()
                                    val snap = currentSnapshotState.value
                                    if (snap != null && isSameOrigin(urlStr, snap.targetUrl)) {
                                        return false
                                    }
                                    if (uri.scheme == "http" || uri.scheme == "https") {
                                        try {
                                            context.startActivity(Intent(Intent.ACTION_VIEW, uri))
                                        } catch (_: Exception) {
                                        }
                                        return true
                                    }
                                    return true
                                }

                                override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                                    isLoading = true
                                    errorMessage = null
                                }

                                override fun onPageCommitVisible(view: WebView?, url: String?) {
                                    val snap = currentSnapshotState.value
                                    val tok = resolveUnpairedInjectionToken(url, snap, activeRefreshAuthCount)
                                    if (view != null && tok != null) {
                                        pendingPageCommitInjection = false
                                        view.evaluateJavascript(buildTokenInjectionScript(tok), null)
                                    }
                                }

                                override fun onPageFinished(view: WebView?, url: String?) {
                                    isLoading = false
                                    canGoBack = view?.canGoBack() == true
                                    val snap = currentSnapshotState.value
                                    val tok = resolveUnpairedInjectionToken(url, snap, activeRefreshAuthCount)
                                    if (view != null && (tok != null || pendingPageCommitInjection)) {
                                        val finalTok = tok ?: resolveUnpairedInjectionToken(url, snap, activeRefreshAuthCount)
                                        if (finalTok != null) {
                                            pendingPageCommitInjection = false
                                            view.evaluateJavascript(
                                                buildTokenInjectionScript(finalTok),
                                                null
                                            )
                                        }
                                    }
                                }

                                override fun onReceivedError(
                                    view: WebView?,
                                    request: WebResourceRequest?,
                                    error: WebResourceError?
                                ) {
                                    if (request?.isForMainFrame == true) {
                                        isLoading = false
                                        errorMessage = error?.description?.toString()
                                            ?: "页面加载失败，请检查网络连接"
                                    }
                                }
                            }
                            webViewRef?.let { oldWv ->
                                if (oldWv !== this) {
                                    oldWv.stopLoading()
                                    oldWv.destroy()
                                }
                            }
                            webViewRef = this
                            lastLoadedTargetUrl = activeSnap.targetUrl
                            loadUrl(activeSnap.targetUrl)
                        }
                    },
                    update = { view ->
                        canGoBack = view.canGoBack()
                    }
                )
            }

            if (errorMessage != null) {
                Surface(
                    color = MaterialTheme.colorScheme.background,
                    modifier = Modifier.fillMaxSize()
                ) {
                    Column(
                        modifier = Modifier
                            .fillMaxSize()
                            .verticalScroll(rememberScrollState())
                            .padding(20.dp),
                        horizontalAlignment = Alignment.CenterHorizontally,
                        verticalArrangement = Arrangement.spacedBy(12.dp)
                    ) {
                        Spacer(modifier = Modifier.height(8.dp))
                        Icon(
                            imageVector = Icons.Default.CloudOff,
                            contentDescription = null,
                            tint = TextSecondary,
                            modifier = Modifier.size(40.dp)
                        )
                        Text(
                            text = "当前处于离线状态，无法连接 PC Bots",
                            style = MaterialTheme.typography.titleMedium,
                            fontWeight = FontWeight.Bold
                        )
                        Text(
                            text = errorMessage ?: "",
                            style = MaterialTheme.typography.bodySmall,
                            color = TextSecondary
                        )
                        Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                            Button(
                                onClick = {
                                    val snap = currentSnapshotState.value ?: return@Button
                                    errorMessage = null
                                    lastLoadedTargetUrl = snap.targetUrl
                                    webViewRef?.loadUrl(snap.targetUrl)
                                }
                            ) {
                                Icon(Icons.Default.Refresh, contentDescription = null, modifier = Modifier.size(18.dp))
                                Spacer(modifier = Modifier.width(6.dp))
                                Text("重试联网")
                            }
                            OutlinedButton(onClick = { showVoiceModelSheet = true }) {
                                Icon(Icons.Default.Tune, contentDescription = null, modifier = Modifier.size(18.dp))
                                Spacer(modifier = Modifier.width(6.dp))
                                Text("管理语音模型")
                            }
                        }

                        HorizontalDivider(modifier = Modifier.padding(vertical = 4.dp))

                        // 飞行模式冷启动兜底：无需联网即可测试/使用本地离线语音识别草稿箱
                        Card(
                            colors = CardDefaults.cardColors(containerColor = SurfaceElevated),
                            shape = RoundedCornerShape(14.dp),
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Column(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .padding(14.dp),
                                verticalArrangement = Arrangement.spacedBy(10.dp)
                            ) {
                                Text(
                                    text = "离线语音草稿箱（飞行模式可用）",
                                    style = MaterialTheme.typography.titleSmall,
                                    fontWeight = FontWeight.SemiBold
                                )
                                Text(
                                    text = "当前模型：${selectedVoiceModel.displayName}",
                                    style = MaterialTheme.typography.bodySmall,
                                    color = TextSecondary
                                )
                                if (offlineVoiceStatus.isNotBlank()) {
                                    Text(
                                        text = offlineVoiceStatus,
                                        style = MaterialTheme.typography.labelMedium,
                                        color = PrimaryIndigo
                                    )
                                }
                                OutlinedTextField(
                                    value = offlineDraftText,
                                    onValueChange = { offlineDraftText = it },
                                    placeholder = { Text("点击下方按钮说话，识别结果会离线填入此处...") },
                                    minLines = 3,
                                    maxLines = 6,
                                    modifier = Modifier.fillMaxWidth()
                                )
                                Row(
                                    modifier = Modifier.fillMaxWidth(),
                                    horizontalArrangement = Arrangement.spacedBy(8.dp)
                                ) {
                                    Button(
                                        onClick = {
                                            handleVoiceToggle(
                                                reqId = "offline_${System.currentTimeMillis()}",
                                                target = "offline",
                                                botId = ""
                                            )
                                        },
                                        enabled = !offlineTranscribing,
                                        modifier = Modifier.weight(1f)
                                    ) {
                                        Icon(
                                            imageVector = if (offlineRecording) Icons.Default.Stop else Icons.Default.Mic,
                                            contentDescription = null,
                                            modifier = Modifier.size(18.dp)
                                        )
                                        Spacer(modifier = Modifier.width(6.dp))
                                        Text(
                                            when {
                                                offlineTranscribing -> "本地识别中..."
                                                offlineRecording -> "停止并识别"
                                                else -> "开始离线语音"
                                            }
                                        )
                                    }
                                    OutlinedButton(
                                        onClick = {
                                            if (offlineDraftText.isNotBlank()) {
                                                clipboardManager.setText(AnnotatedString(offlineDraftText))
                                                offlineVoiceStatus = "已复制到剪贴板"
                                            }
                                        },
                                        enabled = offlineDraftText.isNotBlank()
                                    ) {
                                        Icon(Icons.Default.ContentCopy, contentDescription = null, modifier = Modifier.size(16.dp))
                                        Spacer(modifier = Modifier.width(4.dp))
                                        Text("复制")
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

private fun truncateUtf8(text: String, maxBytes: Int): String {
    if (maxBytes <= 0) return ""
    val sb = StringBuilder()
    var usedBytes = 0
    var i = 0
    while (i < text.length) {
        val cp = text.codePointAt(i)
        val chCount = Character.charCount(cp)
        val cpStr = text.substring(i, i + chCount)
        val cpBytes = cpStr.toByteArray(Charsets.UTF_8).size
        if (usedBytes + cpBytes > maxBytes) break
        sb.append(cpStr)
        usedBytes += cpBytes
        i += chCount
    }
    return sb.toString()
}

private fun splitSafeStemAndExt(rawName: String, fallback: String): Pair<String, String> {
    val base = rawName.substringAfterLast('/').substringAfterLast('\\').trim()
    val cleaned = base.replace(Regex("[^A-Za-z0-9._\\u4e00-\\u9fff-]+"), "_").trimStart('.')
    val effective = cleaned.ifBlank { fallback }
    val dotIdx = effective.lastIndexOf('.')
    return if (dotIdx > 0 && dotIdx < effective.length - 1) {
        val rawExt = effective.substring(dotIdx)
        val safeExt = if (rawExt.toByteArray(Charsets.UTF_8).size <= 16) rawExt else ""
        val rawStem = if (safeExt.isNotEmpty()) effective.substring(0, dotIdx) else effective
        rawStem.ifBlank { fallback.substringBeforeLast('.') } to safeExt
    } else {
        effective to ""
    }
}

internal fun sanitizeDownloadFilename(rawName: String, fallback: String): String {
    val (stem, ext) = splitSafeStemAndExt(rawName, fallback)
    val maxStemBytes = (180 - ext.toByteArray(Charsets.UTF_8).size).coerceAtLeast(16)
    val truncatedStem = truncateUtf8(stem, maxStemBytes).trimEnd('.', '_', '-').ifBlank { "file" }
    return "$truncatedStem$ext"
}

internal fun makeUniqueDownloadFilename(rawName: String, fallback: String): String {
    val (stem, ext) = splitSafeStemAndExt(rawName, fallback)
    val stamp = SimpleDateFormat("yyyyMMdd_HHmmss_SSS", Locale.US).format(Date())
    val rand = UUID.randomUUID().toString().replace("-", "").take(6)
    val suffix = "_${stamp}_${rand}"
    val reservedBytes = suffix.toByteArray(Charsets.UTF_8).size + ext.toByteArray(Charsets.UTF_8).size
    val maxStemBytes = (180 - reservedBytes).coerceAtLeast(16)
    val truncatedStem = truncateUtf8(stem, maxStemBytes).trimEnd('.', '_', '-').ifBlank { "file" }
    return "$truncatedStem$suffix$ext"
}

private fun saveTextToDownloadsQ(
    context: Context,
    filename: String,
    content: String,
    mimeType: String
): Boolean {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return false
    val resolver = context.contentResolver
    val values = ContentValues().apply {
        put(MediaStore.MediaColumns.DISPLAY_NAME, filename)
        put(MediaStore.MediaColumns.MIME_TYPE, mimeType)
        put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
        put(MediaStore.MediaColumns.IS_PENDING, 1)
    }
    val uri = try {
        resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
    } catch (_: Exception) {
        null
    } ?: return false
    return try {
        val outStream = resolver.openOutputStream(uri)
            ?: throw IllegalStateException("openOutputStream returned null")
        outStream.use { it.write(content.toByteArray(Charsets.UTF_8)) }
        val publishValues = ContentValues().apply {
            put(MediaStore.MediaColumns.IS_PENDING, 0)
        }
        val updated = resolver.update(uri, publishValues, null, null)
        if (updated <= 0) {
            throw IllegalStateException("MediaStore publish update returned $updated")
        }
        true
    } catch (_: Exception) {
        try {
            resolver.delete(uri, null, null)
        } catch (_: Exception) {
        }
        false
    }
}
