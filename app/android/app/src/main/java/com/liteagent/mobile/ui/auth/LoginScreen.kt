package com.liteagent.mobile.ui.auth

import android.content.ActivityNotFoundException
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusDirection
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.*
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.liteagent.mobile.core.network.ApiClient
import com.liteagent.mobile.core.network.ServerUrlNormalizer
import com.liteagent.mobile.core.security.SecureTokenStorage
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import com.liteagent.mobile.ui.common.autoDismissKeyboardOnTap
import com.liteagent.mobile.ui.common.fullScreenInputPadding
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import net.openid.appauth.AuthorizationService

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun LoginScreen(
    tokenStorage: SecureTokenStorage,
    apiClient: ApiClient,
    onLoginSuccess: (serverUrl: String) -> Unit
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val focusManager = LocalFocusManager.current
    val scrollState = rememberScrollState()

    val authService = remember(context) { AuthorizationService(context) }
    DisposableEffect(authService) {
        onDispose {
            authService.dispose()
        }
    }

    var serverUrl by remember { mutableStateOf("https://mail.maifeipin.com/") }
    var username by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    var rememberMe by remember { mutableStateOf(true) }
    var showPassword by remember { mutableStateOf(false) }

    var isLoading by remember { mutableStateOf(false) }
    var isPocketIdLoading by remember { mutableStateOf(false) }
    var errorMessage by remember { mutableStateOf<String?>(null) }

    var passwordLoginEnabled by remember { mutableStateOf(true) }
    var pocketIdAvailable by remember { mutableStateOf(true) }
    var pendingPocketIdFlow by remember { mutableStateOf<PendingPocketIdFlow?>(null) }

    val anyLoading = isLoading || isPocketIdLoading

    LaunchedEffect(Unit) {
        val activeUrl = tokenStorage.getActiveServerUrl()
        serverUrl = if (activeUrl.isNotBlank()) activeUrl else "https://mail.maifeipin.com/"
        val session = tokenStorage.getSession(serverUrl)
        if (session != null && session.username.isNotBlank()) {
            username = session.username
        }
    }

    // 根据服务器地址动态探测 Passkey / Pocket ID 状态与账号密码登录开关
    // 仅允许受信任服务端 (https://mail.maifeipin.com) 启用 Pocket ID；其他自定义服务器自动回退账密登录
    LaunchedEffect(serverUrl) {
        val trimmed = serverUrl.trim()
        if (trimmed.isBlank()) return@LaunchedEffect
        delay(250)
        val normalized = ServerUrlNormalizer.normalize(trimmed)
        if (!isTrustedPocketIdServerUrl(normalized)) {
            pocketIdAvailable = false
            passwordLoginEnabled = true
            return@LaunchedEffect
        }
        val statusRes = apiClient.getPasskeyStatus(normalized)
        if (statusRes.isSuccess) {
            val status = statusRes.getOrNull()
            if (status != null) {
                passwordLoginEnabled = status.passwordLoginEnabled
                pocketIdAvailable = status.isAndroidPasskeyAvailable
            }
        } else {
            // 服务端未开启 Passkey 端点或网络暂不可达时，保持密码回退可用
            passwordLoginEnabled = true
            pocketIdAvailable = true
        }
    }

    val isImeVisible = WindowInsets.isImeVisible
    LaunchedEffect(isImeVisible) {
        if (isImeVisible) {
            scrollState.animateScrollTo(scrollState.maxValue)
        }
    }

    val pocketIdLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.StartActivityForResult()
    ) { activityResult ->
        val flow = pendingPocketIdFlow
        pendingPocketIdFlow = null

        when (val parsed = parsePocketIdActivityResult(flow, activityResult.resultCode, activityResult.data)) {
            is PocketIdCallbackResult.Cancelled -> {
                isPocketIdLoading = false
                errorMessage = parsed.message
            }
            is PocketIdCallbackResult.Failure -> {
                isPocketIdLoading = false
                errorMessage = parsed.message
            }
            is PocketIdCallbackResult.Success -> {
                isPocketIdLoading = true
                errorMessage = null
                scope.launch {
                    val exchangeRes = apiClient.exchangePocketIdLogin(
                        serverUrl = parsed.serverUrl,
                        state = parsed.state,
                        code = parsed.code,
                        codeVerifier = parsed.verifier
                    )
                    isPocketIdLoading = false
                    if (exchangeRes.isSuccess) {
                        onLoginSuccess(parsed.serverUrl)
                    } else {
                        errorMessage = exchangeRes.exceptionOrNull()?.message
                            ?: "Pocket ID 登录失败，请重试"
                    }
                }
            }
        }
    }

    fun startPocketIdLogin() {
        if (serverUrl.isBlank()) {
            errorMessage = "请输入服务器地址"
            return
        }
        val normalizedCheck = ServerUrlNormalizer.normalize(serverUrl)
        if (!isTrustedPocketIdServerUrl(normalizedCheck)) {
            errorMessage = "当前服务器不支持 Pocket ID 登录，请使用账号密码登录"
            return
        }
        errorMessage = null
        isPocketIdLoading = true
        focusManager.clearFocus()

        scope.launch {
            val normalizedUrl = ServerUrlNormalizer.normalize(serverUrl)
            val pkce = generatePkceS256()
            val startRes = apiClient.startPocketIdLogin(
                serverUrl = normalizedUrl,
                codeChallenge = pkce.codeChallenge
            )
            if (startRes.isFailure) {
                isPocketIdLoading = false
                errorMessage = startRes.exceptionOrNull()?.message
                    ?: "无法发起 Pocket ID 登录，请检查网络或服务器配置"
                return@launch
            }
            val startData = startRes.getOrThrow()
            try {
                val authRequest = buildPocketIdAuthRequest(
                    start = startData,
                    pkce = pkce,
                    redirectUri = POCKET_ID_ANDROID_REDIRECT_URI
                )
                val authIntent = authService.getAuthorizationRequestIntent(authRequest)
                pendingPocketIdFlow = PendingPocketIdFlow(
                    serverUrl = normalizedUrl,
                    state = startData.state,
                    nonce = startData.nonce,
                    codeVerifier = pkce.codeVerifier,
                    expectedRedirectUri = POCKET_ID_ANDROID_REDIRECT_URI
                )
                pocketIdLauncher.launch(authIntent)
            } catch (_: ActivityNotFoundException) {
                pendingPocketIdFlow = null
                isPocketIdLoading = false
                errorMessage = "未检测到可用的系统浏览器，无法发起 Pocket ID 登录"
            } catch (e: Exception) {
                pendingPocketIdFlow = null
                isPocketIdLoading = false
                errorMessage = e.message ?: "无法拉起 Pocket ID 授权页面"
            }
        }
    }

    fun submitLogin() {
        if (!passwordLoginEnabled) {
            errorMessage = "账号密码登录已关闭，请使用 Pocket ID 登录"
            return
        }
        if (serverUrl.isBlank()) {
            errorMessage = "请输入服务器地址"
            return
        }
        if (username.isBlank() || password.isBlank()) {
            errorMessage = "请输入账号和密码"
            return
        }

        errorMessage = null
        isLoading = true
        focusManager.clearFocus()

        scope.launch {
            val normalizedUrl = ServerUrlNormalizer.normalize(serverUrl)
            val result = apiClient.login(
                serverUrl = normalizedUrl,
                username = username,
                password = password,
                rememberMe = rememberMe
            )
            isLoading = false
            if (result.isSuccess) {
                onLoginSuccess(normalizedUrl)
            } else {
                errorMessage = result.exceptionOrNull()?.message ?: "登录失败，请检查账号密码或服务器地址"
            }
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(MaterialTheme.colorScheme.background)
            .fullScreenInputPadding()
            .autoDismissKeyboardOnTap(focusManager)
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .verticalScroll(scrollState)
                .padding(horizontal = 24.dp, vertical = 24.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center
        ) {
            // App Logo & Header
            Surface(
                modifier = Modifier.size(72.dp),
                shape = RoundedCornerShape(20.dp),
                color = MaterialTheme.colorScheme.primaryContainer,
                tonalElevation = 4.dp
            ) {
                Box(contentAlignment = Alignment.Center) {
                    Icon(
                        imageVector = Icons.Default.SmartToy,
                        contentDescription = "Lite Agent Logo",
                        tint = MaterialTheme.colorScheme.primary,
                        modifier = Modifier.size(40.dp)
                    )
                }
            }

            Spacer(modifier = Modifier.height(20.dp))

            Text(
                text = "Lite Agent",
                style = MaterialTheme.typography.headlineMedium.copy(
                    fontWeight = FontWeight.Bold,
                    letterSpacing = 0.5.sp
                ),
                color = MaterialTheme.colorScheme.onBackground
            )

            Text(
                text = "随身 AI 智脑与决策中枢",
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )

            Spacer(modifier = Modifier.height(36.dp))

            // Login Card
            Card(
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(20.dp),
                colors = CardDefaults.cardColors(
                    containerColor = MaterialTheme.colorScheme.surface
                ),
                border = androidx.compose.foundation.BorderStroke(
                    1.dp,
                    MaterialTheme.colorScheme.outlineVariant
                )
            ) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(24.dp),
                    verticalArrangement = Arrangement.spacedBy(16.dp)
                ) {
                    Text(
                        text = if (passwordLoginEnabled) "账号登录" else "Pocket ID 登录",
                        style = MaterialTheme.typography.titleMedium.copy(fontWeight = FontWeight.SemiBold),
                        color = MaterialTheme.colorScheme.onSurface
                    )

                    // Error Alert
                    if (errorMessage != null) {
                        Surface(
                            modifier = Modifier.fillMaxWidth(),
                            shape = RoundedCornerShape(12.dp),
                            color = MaterialTheme.colorScheme.errorContainer
                        ) {
                            Row(
                                modifier = Modifier.padding(12.dp),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.spacedBy(8.dp)
                            ) {
                                Icon(
                                    imageVector = Icons.Default.ErrorOutline,
                                    contentDescription = null,
                                    tint = MaterialTheme.colorScheme.error,
                                    modifier = Modifier.size(20.dp)
                                )
                                Text(
                                    text = errorMessage!!,
                                    style = MaterialTheme.typography.bodySmall,
                                    color = MaterialTheme.colorScheme.onErrorContainer
                                )
                            }
                        }
                    }

                    // Server Address
                    OutlinedTextField(
                        value = serverUrl,
                        onValueChange = {
                            serverUrl = it
                            errorMessage = null
                        },
                        label = { Text("服务器地址") },
                        placeholder = { Text("https://mail.maifeipin.com/") },
                        singleLine = true,
                        enabled = !anyLoading,
                        leadingIcon = {
                            Icon(Icons.Default.Dns, contentDescription = null, tint = MaterialTheme.colorScheme.onSurfaceVariant)
                        },
                        keyboardOptions = KeyboardOptions(
                            keyboardType = KeyboardType.Uri,
                            imeAction = if (passwordLoginEnabled) ImeAction.Next else ImeAction.Done
                        ),
                        keyboardActions = KeyboardActions(
                            onNext = { focusManager.moveFocus(FocusDirection.Down) },
                            onDone = { focusManager.clearFocus() }
                        ),
                        modifier = Modifier.fillMaxWidth(),
                        shape = RoundedCornerShape(12.dp)
                    )

                    // Pocket ID Passkey Login
                    if (pocketIdAvailable || !passwordLoginEnabled) {
                        Button(
                            onClick = { startPocketIdLogin() },
                            enabled = !anyLoading,
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(50.dp),
                            shape = RoundedCornerShape(14.dp)
                        ) {
                            if (isPocketIdLoading) {
                                CircularProgressIndicator(
                                    modifier = Modifier.size(22.dp),
                                    color = MaterialTheme.colorScheme.onPrimary,
                                    strokeWidth = 2.5.dp
                                )
                                Spacer(modifier = Modifier.width(10.dp))
                                Text(
                                    text = "正在等待 Pocket ID 授权...",
                                    fontSize = 15.sp,
                                    fontWeight = FontWeight.SemiBold
                                )
                            } else {
                                Icon(
                                    imageVector = Icons.Default.Key,
                                    contentDescription = null,
                                    modifier = Modifier.size(20.dp)
                                )
                                Spacer(modifier = Modifier.width(8.dp))
                                Text(
                                    text = "使用 Pocket ID 登录",
                                    fontSize = 16.sp,
                                    fontWeight = FontWeight.Bold
                                )
                            }
                        }

                        Text(
                            text = "通过系统浏览器与通行密钥完成授权，签发独立短期会话",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }

                    if (passwordLoginEnabled) {
                        if (pocketIdAvailable) {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.spacedBy(12.dp)
                            ) {
                                HorizontalDivider(modifier = Modifier.weight(1f))
                                Text(
                                    text = "或使用账号密码",
                                    style = MaterialTheme.typography.labelSmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                )
                                HorizontalDivider(modifier = Modifier.weight(1f))
                            }
                        }

                        // Username
                        OutlinedTextField(
                            value = username,
                            onValueChange = {
                                username = it
                                errorMessage = null
                            },
                            label = { Text("账号") },
                            placeholder = { Text("例如：admin") },
                            singleLine = true,
                            enabled = !anyLoading,
                            leadingIcon = {
                                Icon(Icons.Default.Person, contentDescription = null, tint = MaterialTheme.colorScheme.onSurfaceVariant)
                            },
                            keyboardOptions = KeyboardOptions(
                                keyboardType = KeyboardType.Text,
                                imeAction = ImeAction.Next
                            ),
                            keyboardActions = KeyboardActions(
                                onNext = { focusManager.moveFocus(FocusDirection.Down) }
                            ),
                            modifier = Modifier.fillMaxWidth(),
                            shape = RoundedCornerShape(12.dp)
                        )

                        // Password
                        OutlinedTextField(
                            value = password,
                            onValueChange = {
                                password = it
                                errorMessage = null
                            },
                            label = { Text("密码") },
                            placeholder = { Text("输入账号登录密码") },
                            singleLine = true,
                            enabled = !anyLoading,
                            visualTransformation = if (showPassword) VisualTransformation.None else PasswordVisualTransformation(),
                            leadingIcon = {
                                Icon(Icons.Default.Lock, contentDescription = null, tint = MaterialTheme.colorScheme.onSurfaceVariant)
                            },
                            trailingIcon = {
                                IconButton(onClick = { showPassword = !showPassword }) {
                                    Icon(
                                        imageVector = if (showPassword) Icons.Default.VisibilityOff else Icons.Default.Visibility,
                                        contentDescription = if (showPassword) "隐藏密码" else "显示密码"
                                    )
                                }
                            },
                            keyboardOptions = KeyboardOptions(
                                keyboardType = KeyboardType.Password,
                                imeAction = ImeAction.Done
                            ),
                            keyboardActions = KeyboardActions(
                                onDone = { submitLogin() }
                            ),
                            modifier = Modifier.fillMaxWidth(),
                            shape = RoundedCornerShape(12.dp)
                        )

                        // Remember Login
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Text(
                                text = "记住登录状态（30天免密）",
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Switch(
                                checked = rememberMe,
                                enabled = !anyLoading,
                                onCheckedChange = { rememberMe = it }
                            )
                        }

                        // Password Login Action Button
                        OutlinedButton(
                            onClick = { submitLogin() },
                            enabled = !anyLoading,
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(50.dp),
                            shape = RoundedCornerShape(14.dp)
                        ) {
                            if (isLoading) {
                                CircularProgressIndicator(
                                    modifier = Modifier.size(24.dp),
                                    color = MaterialTheme.colorScheme.primary,
                                    strokeWidth = 2.5.dp
                                )
                            } else {
                                Text(
                                    text = "账号密码登录",
                                    fontSize = 15.sp,
                                    fontWeight = FontWeight.SemiBold
                                )
                            }
                        }
                    } else {
                        Surface(
                            modifier = Modifier.fillMaxWidth(),
                            shape = RoundedCornerShape(12.dp),
                            color = MaterialTheme.colorScheme.secondaryContainer
                        ) {
                            Row(
                                modifier = Modifier.padding(12.dp),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.spacedBy(8.dp)
                            ) {
                                Icon(
                                    imageVector = Icons.Default.VerifiedUser,
                                    contentDescription = null,
                                    tint = MaterialTheme.colorScheme.onSecondaryContainer,
                                    modifier = Modifier.size(18.dp)
                                )
                                Text(
                                    text = "服务端已关闭账号密码登录，请使用上方 Pocket ID 通行密钥登录。",
                                    style = MaterialTheme.typography.bodySmall,
                                    color = MaterialTheme.colorScheme.onSecondaryContainer
                                )
                            }
                        }
                    }
                }
            }
        }
    }
}
