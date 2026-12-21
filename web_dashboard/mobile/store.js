/**
 * Mobile PWA 响应式状态管理 + REST + WebSocket 断线续传 (after_seq)
 */
import { reactive } from './vendor/vue.esm-browser.prod.js';

const TOKEN_STORAGE_KEY = 'pc_cli_client_token';
const MANUAL_TOKEN_PERSIST_KEY = 'pc_cli_manual_token_persisted';
const USER_SESSION_TOKEN_KEY = 'user_session_token';
const USER_REFRESH_TOKEN_KEY = 'user_refresh_token';
const USER_SESSION_EXPIRES_KEY = 'user_session_expires_at';
const TOKEN_SOURCE_KEY = 'pc_cli_token_source';
const API_BASE = '/agent/api/v1/pc-cli';
const KB_API_BASE = '/agent/api/v1/kb';
const REFRESH_LEEWAY_SEC = 90;

function hasNativeBridge() {
  return (
    typeof window !== 'undefined' &&
    Boolean(window.AndroidPcCliVoiceChannel) &&
    typeof window.AndroidPcCliVoiceChannel.postMessage === 'function'
  );
}

function clearLegacyNativeStorageResidue() {
  try {
    if (localStorage.getItem(MANUAL_TOKEN_PERSIST_KEY) !== '1') {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
      if (sessionStorage.getItem(TOKEN_SOURCE_KEY) === 'manual') {
        sessionStorage.removeItem(TOKEN_SOURCE_KEY);
      }
    }
  } catch (_) {}
}

export function getPersistedManualToken() {
  try {
    if (hasNativeBridge()) {
      clearLegacyNativeStorageResidue();
      return localStorage.getItem(MANUAL_TOKEN_PERSIST_KEY) === '1'
        ? (localStorage.getItem(TOKEN_STORAGE_KEY) || '')
        : '';
    }
    return localStorage.getItem(TOKEN_STORAGE_KEY) || '';
  } catch (_) {
    return '';
  }
}

let _tokenSource = '';

function readInitialToken() {
  try {
    if (
      typeof window !== 'undefined' &&
      window.__pcCliPendingNativeToken &&
      typeof window.__pcCliPendingNativeToken === 'object'
    ) {
      const pendingTok = String(window.__pcCliPendingNativeToken.token || '').trim();
      delete window.__pcCliPendingNativeToken;
      clearLegacyNativeStorageResidue();
      if (pendingTok) {
        _tokenSource = 'native';
        return pendingTok;
      }
    }
    if (hasNativeBridge()) {
      clearLegacyNativeStorageResidue();
    }
    const source = sessionStorage.getItem(TOKEN_SOURCE_KEY);
    if (source === 'manual') {
      const manualTok = getPersistedManualToken();
      _tokenSource = manualTok ? 'manual' : '';
      return manualTok;
    }
    const sess = sessionStorage.getItem(USER_SESSION_TOKEN_KEY);
    if (sess && sess.trim()) {
      _tokenSource = 'session';
      return sess.trim();
    }
  } catch (_) {}
  const fallbackTok = getPersistedManualToken();
  _tokenSource = fallbackTok ? 'manual' : '';
  return fallbackTok;
}

const STATUS_WEIGHT = {
  waiting_approval: 0,
  running: 1,
  error: 2,
  idle: 3,
};

export const store = reactive({
  token: readInitialToken(),
  credentialEpoch: 0,
  wsState: 'disconnected', // disconnected | connecting | connected | auth_required
  nativeAuthInvalid: false,
  nodes: [],
  bots: [],
  activeBotId: null,
  selectedNodeFilter: '',
  eventsByBot: {},
  historySyncSeqByBot: {}, // 兼容旧引用
  sessionsByBot: {},
  sessionsMetaByBot: {}, // { [botId]: { loaded, failed, total, hasMore, nextOffset, activeSessionId } }
  activeSessionByBot: {}, // { [botId]: string | null }，null 代表本机新建会话草稿态
  viewSeqByBot: {}, // { [botId]: number }，每次本机切换会话/草稿递增，防止迟到回执覆盖选择
  draftKeyByBot: {}, // { [botId]: string }，本地草稿唯一标识，隔离草稿输入/附件/语音
  eventsBySession: {}, // { ["botId::sessionId"]: Event[] }
  sessionCursorByKey: {}, // { ["botId::sessionId"]: { newestSeq, oldestSeq, hasMoreOlder, initialized } }
  pendingApprovals: [],
  activeTab: 'bots', // bots | dashboard | manager
  models: [],
  selectedManagerModel: '',
  stats: null,
  managerMessages: [],
  toastMsg: '',
  loadingBots: false,
  loadingSessions: false,
  loadingEvents: false,
  loadingOlderEvents: false,
  favorites: [],
  botFavorites: [],
  collectedSourceKeys: [],
  loadingFavorites: false,
  notes: [],
  loadingNotes: false,
  ebooks: [],
  loadingEbooks: false,
});

let _ws = null;
let _wsMeta = null; // { ws, epoch, token, isCookie }
let _reconnectTimer = null;
let _reconnectDelay = 1000;
let _toastTimer = null;
let _subscribeWaiter = null; // { botId, resolve, timer }
let _nativeRefreshSeq = 0;
let _nativeAuthRefreshPending = false;
let _nativeAuthFallbackTimer = null;
let _lastRejectedNativeToken = '';
let _lastAutoReconnectedNativeTok = '';
let _nativeTransientToken = '';
let _nativeTransientEpoch = -1;
let _nativeTransientCount = 0;
const MAX_NATIVE_TRANSIENT_RETRIES = 3;
let _inflightNativeRefresh = null; // { reqId, epoch, failedToken, status: 'pending' | 'timed_out' | 'superseded', promise, resolve }
const _unsettledNativeRefreshIds = new Set();
let _nativeRefreshTimedOutEpoch = -1;
const _rejectedNativeTokens = new Set();
let _userExplicitOverride = false;
let _webRefreshPromise = null;
let _webAuthRefreshPending = false;
let _credentialEpoch = 0;
let _wsWebRefreshAttempts = 0;
const MAX_WS_WEB_REFRESH_ATTEMPTS = 1;
let _passkeySession = { active: false, csrf: '', checked: false };
let _passkeyProbePromise = null;
let _passkeyProbePending = false;
let _passkeyOverridePromise = null;
let _legacyManualSuspended = false;
let _nativeInitWaiters = [];
const _credentialReadyListeners = new Set();

export function onCredentialApplied(listener) {
  if (typeof listener !== 'function') return () => {};
  _credentialReadyListeners.add(listener);
  return () => {
    _credentialReadyListeners.delete(listener);
  };
}

function notifyCredentialApplied(token, source = 'native') {
  if ((!token && source !== 'passkey') || !_credentialReadyListeners.size) return;
  for (const fn of Array.from(_credentialReadyListeners)) {
    try { fn(token, source); } catch (_) {}
  }
}

function resolveNativeInitWaiters(token = '') {
  if (!_nativeInitWaiters.length) return;
  const waiters = _nativeInitWaiters.splice(0, _nativeInitWaiters.length);
  for (const fn of waiters) {
    try { fn(String(token || '')); } catch (_) {}
  }
}

export function awaitNativeInitialToken(timeoutMs = 2000) {
  if (store.token || !hasNativeBridge() || _userExplicitOverride) {
    return Promise.resolve(store.token || '');
  }
  try {
    if (localStorage.getItem(MANUAL_TOKEN_PERSIST_KEY) === '1') {
      return Promise.resolve(store.token || '');
    }
  } catch (_) {}
  try {
    window.AndroidPcCliVoiceChannel.postMessage(
      JSON.stringify({ action: 'requestAuthSnapshot' })
    );
  } catch (_) {}
  return new Promise((resolve) => {
    let settled = false;
    const finish = (tok) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      const idx = _nativeInitWaiters.indexOf(finish);
      if (idx >= 0) _nativeInitWaiters.splice(idx, 1);
      resolve(String(tok || store.token || ''));
    };
    const timer = setTimeout(() => finish(store.token || ''), timeoutMs);
    _nativeInitWaiters.push(finish);
  });
}

export function showToast(msg, durationMs = 2600) {
  store.toastMsg = msg;
  if (_toastTimer) clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => {
    store.toastMsg = '';
  }, durationMs);
}

export function getCredentialEpoch() {
  return _credentialEpoch;
}

function resetCredentialBoundState() {
  if (_reconnectTimer) {
    clearTimeout(_reconnectTimer);
    _reconnectTimer = null;
  }
  if (_ws) {
    const oldWs = _ws;
    _ws = null;
    _wsMeta = null;
    try { oldWs.close(); } catch (_) {}
  }
  if (_subscribeWaiter) {
    clearTimeout(_subscribeWaiter.timer);
    _subscribeWaiter.resolve(false);
    _subscribeWaiter = null;
  }
  store.nodes = [];
  store.bots = [];
  store.activeBotId = null;
  store.selectedNodeFilter = '';
  store.eventsByBot = {};
  store.historySyncSeqByBot = {};
  store.sessionsByBot = {};
  store.sessionsMetaByBot = {};
  store.activeSessionByBot = {};
  store.viewSeqByBot = {};
  store.draftKeyByBot = {};
  store.eventsBySession = {};
  store.sessionCursorByKey = {};
  store.pendingApprovals = [];
  store.models = [];
  store.selectedManagerModel = '';
  store.stats = null;
  store.managerMessages = [];
  store.loadingBots = false;
  store.loadingSessions = false;
  store.loadingEvents = false;
  store.loadingOlderEvents = false;
  store.favorites = [];
  store.botFavorites = [];
  store.collectedSourceKeys = [];
  store.loadingFavorites = false;
}

function clearPersistedManualTokenResidue() {
  try {
    if (sessionStorage.getItem(TOKEN_SOURCE_KEY) === 'manual') {
      sessionStorage.removeItem(TOKEN_SOURCE_KEY);
    }
    localStorage.removeItem(TOKEN_STORAGE_KEY);
    localStorage.removeItem(MANUAL_TOKEN_PERSIST_KEY);
  } catch (_) {}
}

export function saveToken(tok, options = {}) {
  const clean = (tok || '').trim();
  const rawSource = options && options.source;
  const source = rawSource === 'session' ? 'session' : (rawSource === 'native' ? 'native' : 'manual');
  const isInternalRefresh = Boolean(options && options.internalRefresh);
  if ((options && options.userInitiated) || (source === 'manual' && clean && !isInternalRefresh)) {
    _userExplicitOverride = true;
  } else if (source === 'native' && !isInternalRefresh) {
    _userExplicitOverride = false;
  }
  if (!isInternalRefresh) {
    _credentialEpoch += 1;
    store.credentialEpoch = _credentialEpoch;
    _webRefreshPromise = null;
    _wsWebRefreshAttempts = 0;
    _webAuthRefreshPending = false;
    _legacyManualSuspended = false;
    _passkeySession = { active: false, csrf: '', checked: false };
    _passkeyProbePromise = null;
    _passkeyProbePending = false;
    _passkeyOverridePromise = null;
    _nativeAuthRefreshPending = false;
    _nativeRefreshTimedOutEpoch = -1;
    _lastRejectedNativeToken = '';
    _lastAutoReconnectedNativeTok = '';
    _nativeTransientToken = '';
    _nativeTransientEpoch = -1;
    _nativeTransientCount = 0;
    _rejectedNativeTokens.clear();
    if (_inflightNativeRefresh && _inflightNativeRefresh.status === 'pending') {
      _inflightNativeRefresh.status = 'superseded';
      if (typeof _inflightNativeRefresh.resolve === 'function') {
        _inflightNativeRefresh.resolve({ ok: false, outcome: 'superseded' });
        _inflightNativeRefresh.resolve = null;
      }
    }
    if (_nativeAuthFallbackTimer) {
      clearTimeout(_nativeAuthFallbackTimer);
      _nativeAuthFallbackTimer = null;
    }
    resetCredentialBoundState();
  }
  store.token = clean;
  if (clean) {
    store.nativeAuthInvalid = false;
  }
  if (source === 'session') {
    _tokenSource = clean ? 'session' : '';
    try {
      if (clean) {
        sessionStorage.setItem(USER_SESSION_TOKEN_KEY, clean);
        sessionStorage.setItem(TOKEN_SOURCE_KEY, 'session');
        if (options && typeof options.refreshToken === 'string' && options.refreshToken.trim()) {
          sessionStorage.setItem(USER_REFRESH_TOKEN_KEY, options.refreshToken.trim());
        }
        if (options && options.expiresAt) {
          sessionStorage.setItem(USER_SESSION_EXPIRES_KEY, String(options.expiresAt));
        }
      } else {
        sessionStorage.removeItem(USER_SESSION_TOKEN_KEY);
        sessionStorage.removeItem(USER_REFRESH_TOKEN_KEY);
        sessionStorage.removeItem(USER_SESSION_EXPIRES_KEY);
        sessionStorage.removeItem(TOKEN_SOURCE_KEY);
      }
    } catch (_) {}
    return;
  }
  if (source === 'native') {
    // 原生注入凭据（含 Pocket ID 短期会话）严格仅保存在 JS 内存中，绝不写入 localStorage / sessionStorage，并清理历史未标记残留
    _tokenSource = clean ? 'native' : '';
    clearLegacyNativeStorageResidue();
    return;
  }
  // 手动「Token 直连」：独立保留 localStorage 持久化行为并标记显式手动来源
  _tokenSource = clean ? 'manual' : '';
  try {
    if (clean) {
      sessionStorage.setItem(TOKEN_SOURCE_KEY, 'manual');
      localStorage.setItem(TOKEN_STORAGE_KEY, clean);
      localStorage.setItem(MANUAL_TOKEN_PERSIST_KEY, '1');
    } else {
      clearPersistedManualTokenResidue();
    }
  } catch (_) {}
}

function isNativeTokenActive() {
  return Boolean(store.token && _tokenSource === 'native' && !_userExplicitOverride);
}

function canUseWebRefresh() {
  try {
    if (sessionStorage.getItem(TOKEN_SOURCE_KEY) === 'manual') return false;
    const rt = sessionStorage.getItem(USER_REFRESH_TOKEN_KEY);
    return Boolean(rt && rt.trim());
  } catch (_) {
    return false;
  }
}

export function isPasskeySessionActive() {
  return Boolean(!store.token && _passkeySession.active && _passkeySession.csrf);
}

export function canStartInitialRequests() {
  if (store.token) return true;
  if (canUseWebRefresh() || isPasskeySessionActive()) return true;
  return !hasNativeBridge();
}

function canProbePasskey() {
  if (store.token) return false;
  if (hasNativeBridge()) return false;
  try {
    if (!_legacyManualSuspended && sessionStorage.getItem(TOKEN_SOURCE_KEY) === 'manual') return false;
    if (sessionStorage.getItem(USER_REFRESH_TOKEN_KEY)) return false;
  } catch (_) {}
  return true;
}

async function fetchPasskeySessionCsrf({ timeoutMs = 0 } = {}) {
  if (typeof window !== 'undefined' && window.__passkeyAuth
      && window.__passkeyAuth.active && window.__passkeyAuth.csrf
      && (!window.__passkeyAuth.mode || window.__passkeyAuth.mode === 'full')) {
    return String(window.__passkeyAuth.csrf);
  }
  const controller = (timeoutMs > 0 && typeof AbortController === 'function')
    ? new AbortController()
    : null;
  const fetchOpts = {
    headers: { 'X-Mail-View': '1' },
    credentials: 'same-origin',
    cache: 'no-store',
  };
  if (controller) {
    fetchOpts.signal = controller.signal;
  }
  let timer = null;
  const fetchPromise = (async () => {
    const resp = await fetch('/agent/api/v1/auth/passkey/session', fetchOpts);
    if (!resp.ok) return '';
    const data = await resp.json().catch(() => ({}));
    if (!data || !data.enabled || !data.csrf || (data.mode && data.mode !== 'full')) {
      return '';
    }
    return String(data.csrf);
  })();
  if (timeoutMs <= 0) {
    return fetchPromise;
  }
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(() => {
      if (controller) {
        try { controller.abort(); } catch (_) {}
      }
      reject(new Error('Passkey probe timeout'));
    }, timeoutMs);
  });
  try {
    return await Promise.race([fetchPromise, timeoutPromise]);
  } finally {
    if (timer) clearTimeout(timer);
    // Avoid unhandled rejection if fetch settles after timeout race
    fetchPromise.catch(() => '');
  }
}

function canOverrideLegacyManualTokenWithPasskey() {
  if (hasNativeBridge() || _userExplicitOverride || _legacyManualSuspended) return false;
  if (_tokenSource !== 'manual' || !store.token) return false;
  try {
    const rt = sessionStorage.getItem(USER_REFRESH_TOKEN_KEY);
    if (rt && rt.trim()) return false;
  } catch (_) {}
  return true;
}

function deactivateLegacyManualTokenForPasskey(csrf, { notify = true } = {}) {
  const hadActiveNonCookieWs = Boolean(
    _ws &&
    _wsMeta &&
    !_wsMeta.isCookie &&
    !_ws.closed &&
    (_ws.readyState === undefined || (_ws.readyState !== 2 && _ws.readyState !== 3))
  );
  _credentialEpoch += 1;
  const nextEpoch = _credentialEpoch;
  store.credentialEpoch = nextEpoch;
  _webRefreshPromise = null;
  _wsWebRefreshAttempts = 0;
  _passkeyProbePromise = null;
  _passkeyProbePending = false;
  _passkeyOverridePromise = null;
  _nativeAuthRefreshPending = false;
  _nativeRefreshTimedOutEpoch = -1;
  _lastRejectedNativeToken = '';
  _lastAutoReconnectedNativeTok = '';
  _nativeTransientToken = '';
  _nativeTransientEpoch = -1;
  _nativeTransientCount = 0;
  _rejectedNativeTokens.clear();
  resetCredentialBoundState();
  // 仅在当前运行时停用旧手动 Token，不删除共享 localStorage，避免影响其他标签页或主动保留的配置
  _legacyManualSuspended = true;
  _tokenSource = '';
  store.token = '';
  store.wsState = 'disconnected';
  _passkeySession = { active: true, csrf, checked: true };
  if (hadActiveNonCookieWs && !_webAuthRefreshPending) {
    connectWs();
  }
  if (notify) {
    notifyCredentialApplied('', 'passkey');
  }
  return nextEpoch;
}

export async function resolveWebInitialPasskey(timeoutMs = 1500) {
  if (!canOverrideLegacyManualTokenWithPasskey()) {
    return isPasskeySessionActive();
  }
  const res = await trySwitchToPasskeySession({ expectedEpoch: _credentialEpoch, timeoutMs, notify: false });
  return Boolean(res && res.switched);
}

async function trySwitchToPasskeySession({ expectedEpoch = _credentialEpoch, timeoutMs = 1500, notify = true } = {}) {
  if (!canOverrideLegacyManualTokenWithPasskey() || _credentialEpoch !== expectedEpoch) {
    return { switched: false, newEpoch: _credentialEpoch };
  }
  if (_passkeyOverridePromise) {
    return _passkeyOverridePromise;
  }
  let cancelled = false;
  const p = (async () => {
    try {
      const csrf = await fetchPasskeySessionCsrf({ timeoutMs });
      if (cancelled || _credentialEpoch !== expectedEpoch || !canOverrideLegacyManualTokenWithPasskey()) {
        return { switched: false, newEpoch: _credentialEpoch };
      }
      if (!csrf) {
        return { switched: false, newEpoch: _credentialEpoch };
      }
      const nextEpoch = deactivateLegacyManualTokenForPasskey(csrf, { notify });
      return { switched: true, newEpoch: nextEpoch };
    } catch (_) {
      cancelled = true;
      return { switched: false, newEpoch: _credentialEpoch };
    }
  })().finally(() => {
    cancelled = true;
    if (_passkeyOverridePromise === p) {
      _passkeyOverridePromise = null;
    }
  });
  _passkeyOverridePromise = p;
  return p;
}

export async function ensurePasskeySession({ force = false, timeoutMs = 2500 } = {}) {
  if (!canProbePasskey()) return false;
  if (!force && typeof window !== 'undefined' && window.__passkeyAuth
      && window.__passkeyAuth.active && window.__passkeyAuth.csrf
      && (!window.__passkeyAuth.mode || window.__passkeyAuth.mode === 'full')) {
    _passkeySession = { active: true, csrf: String(window.__passkeyAuth.csrf), checked: true };
    return true;
  }
  if (!force && _passkeySession.active && _passkeySession.csrf) return true;
  if (!force && _passkeySession.checked && !_passkeySession.active) return false;
  if (_passkeyProbePromise) return _passkeyProbePromise;
  const startEpoch = _credentialEpoch;
  let cancelled = false;
  const p = (async () => {
    try {
      const csrf = await fetchPasskeySessionCsrf({ timeoutMs });
      if (cancelled || _credentialEpoch !== startEpoch || !canProbePasskey()) return false;
      if (!csrf) {
        _passkeySession = { active: false, csrf: '', checked: true };
        return false;
      }
      _passkeySession = { active: true, csrf, checked: true };
      return true;
    } catch (_) {
      if (_credentialEpoch === startEpoch) {
        _passkeySession = { active: false, csrf: '', checked: true };
      }
      return false;
    }
  })().finally(() => {
    cancelled = true;
    if (_passkeyProbePromise === p) {
      _passkeyProbePromise = null;
    }
  });
  _passkeyProbePromise = p;
  return p;
}

function isSessionNearExpiry() {
  try {
    const exp = Number(sessionStorage.getItem(USER_SESSION_EXPIRES_KEY) || 0);
    if (!exp) return false;
    return Date.now() / 1000 >= exp - REFRESH_LEEWAY_SEC;
  } catch (_) {
    return false;
  }
}

function clearWebRefreshTokens() {
  try {
    sessionStorage.removeItem(USER_REFRESH_TOKEN_KEY);
    sessionStorage.removeItem(USER_SESSION_EXPIRES_KEY);
  } catch (_) {}
}

export async function refreshWebSession({ failedToken = '' } = {}) {
  if (!canUseWebRefresh()) return false;
  // 若并发调用中已有其他协程率先完成刷新，直接复用新 token，严禁重复提交旧 refresh_token 触发重用检测
  if (failedToken && store.token && store.token !== failedToken) {
    return true;
  }
  if (_webRefreshPromise) {
    return _webRefreshPromise;
  }
  const p = (async () => {
    const startEpoch = _credentialEpoch;
    const startAccessToken = store.token;
    let refreshToken = '';
    try {
      refreshToken = (sessionStorage.getItem(USER_REFRESH_TOKEN_KEY) || '').trim();
    } catch (_) {}
    if (!refreshToken) return false;

    const isStaleContext = () => {
      if (_credentialEpoch !== startEpoch) return true;
      if (!canUseWebRefresh()) return true;
      try {
        if ((sessionStorage.getItem(USER_REFRESH_TOKEN_KEY) || '').trim() !== refreshToken) {
          return true;
        }
      } catch (_) {
        return true;
      }
      return store.token !== startAccessToken;
    };

    try {
      const resp = await fetch('/agent/api/v1/auth/refresh', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });
      const data = await resp.json().catch(() => ({}));
      // 在途期间若用户已切换手动 Token 或重新登录新会话，绝不覆盖新凭证或误删新会话的 refresh_token
      if (isStaleContext()) {
        return false;
      }
      const nextToken = (data.session_token || data.access_token || '').trim();
      if (!resp.ok || !data.success || !nextToken) {
        if (resp.status === 401 || resp.status === 403) {
          clearWebRefreshTokens();
        }
        return false;
      }
      saveToken(nextToken, {
        source: 'session',
        refreshToken: (data.refresh_token || '').trim(),
        expiresAt: data.access_token_expires_at || data.expires_at || '',
        internalRefresh: true,
      });
      try {
        if (data.review_token && data.review_token_expires_at) {
          sessionStorage.setItem('review_token', data.review_token);
          sessionStorage.setItem('review_token_expires_at', String(data.review_token_expires_at));
        }
      } catch (_) {}
      return true;
    } catch (_) {
      return false;
    }
  })().finally(() => {
    if (_webRefreshPromise === p) {
      _webRefreshPromise = null;
    }
  });
  _webRefreshPromise = p;
  return p;
}

async function apiFetch(path, options = {}, _retried = false, _expectedEpoch = _credentialEpoch, baseUrl = API_BASE) {
  if (_credentialEpoch !== _expectedEpoch) {
    throw new Error('登录凭证已变更，请重新操作');
  }
  if (!_retried && canUseWebRefresh() && isSessionNearExpiry()) {
    await refreshWebSession();
    if (_credentialEpoch !== _expectedEpoch) {
      throw new Error('登录凭证已变更，请重新操作');
    }
  }
  const usedToken = store.token;
  let usePasskey = false;
  if (!usedToken && !canUseWebRefresh() && canProbePasskey()) {
    usePasskey = await ensurePasskeySession();
    if (_credentialEpoch !== _expectedEpoch) {
      throw new Error('登录凭证已变更，请重新操作');
    }
  }
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
  const fetchOpts = { ...options, headers };
  if (usedToken) {
    headers['Authorization'] = `Bearer ${usedToken}`;
  } else if (usePasskey) {
    const method = String(options.method || 'GET').toUpperCase();
    headers['X-Mail-View'] = '1';
    if (method !== 'GET' && method !== 'HEAD' && _passkeySession.csrf) {
      headers['X-Mail-CSRF'] = _passkeySession.csrf;
    }
    fetchOpts.credentials = 'same-origin';
    fetchOpts.cache = 'no-store';
  }
  const resp = await fetch(`${baseUrl}${path}`, fetchOpts);
  if (_credentialEpoch !== _expectedEpoch) {
    throw new Error('登录凭证已变更，请重新操作');
  }
  if (resp.status === 401 || resp.status === 403) {
    if (usePasskey) {
      _passkeySession = { active: false, csrf: '', checked: true };
      if (_credentialEpoch === _expectedEpoch) {
        store.wsState = 'auth_required';
      }
      throw new Error('会话已过期或无权限，请重新登录');
    }
    if (hasNativeBridge() && isNativeTokenActive()) {
      // 原生 WebView 注入凭据模式下：
      // - 明确 HTTP 401 走受保护的原生 refreshAuth 链路（并发共用同一个 pending 请求，由原生续期或切回统一 LoginScreen）
      // - 普通权限不足的 403 不得清除整个原生登录会话，也不弹出网页 Token 登录框
      if (resp.status === 401) {
        if (!_retried) {
          const refreshReq = requestNativeAuthRefresh(usedToken, _expectedEpoch, '会话已过期，请重新登录');
          if (refreshReq && refreshReq.promise) {
            const refreshRes = await refreshReq.promise;
            if (_credentialEpoch !== _expectedEpoch) {
              throw new Error(store.nativeAuthInvalid ? '会话已过期，请重新登录' : '登录凭证已变更，请重新操作');
            }
            if (refreshRes && refreshRes.ok && store.token && store.token !== usedToken) {
              return apiFetch(path, options, true, _expectedEpoch, baseUrl);
            }
            if (refreshRes && refreshRes.outcome === 'transient_failure') {
              throw new Error('网络暂时不可用，请稍后重试');
            }
          } else if (isNativeTransientCapped(usedToken, _expectedEpoch)) {
            throw new Error('网络暂时不可用，请稍后重试');
          }
        } else if (_credentialEpoch === _expectedEpoch) {
          store.wsState = 'auth_required';
        }
        throw new Error('会话已过期，请重新登录');
      }
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.error || '无权执行此操作 (403)');
    }
    if (!_retried && canOverrideLegacyManualTokenWithPasskey()) {
      const switchRes = await trySwitchToPasskeySession({ expectedEpoch: _expectedEpoch, timeoutMs: 2500 });
      if (switchRes && switchRes.switched && _credentialEpoch === switchRes.newEpoch) {
        const method = String((options && options.method) || 'GET').toUpperCase();
        if (method === 'GET' || method === 'HEAD') {
          return apiFetch(path, options, true, switchRes.newEpoch, baseUrl);
        }
        throw new Error('登录身份已切换为 Pocket ID，请重新确认提交');
      }
      if (_credentialEpoch !== _expectedEpoch) {
        throw new Error('登录凭证已变更，请重新操作');
      }
    }
    if (!_retried && canUseWebRefresh()) {
      const ok = await refreshWebSession({ failedToken: usedToken });
      if (_credentialEpoch !== _expectedEpoch) {
        throw new Error('登录凭证已变更，请重新操作');
      }
      if (ok) {
        return apiFetch(path, options, true, _expectedEpoch, baseUrl);
      }
    }
    if (_credentialEpoch === _expectedEpoch) {
      store.wsState = 'auth_required';
    }
    throw new Error('鉴权失败，请检查访问 Token');
  }
  const data = await resp.json().catch(() => ({}));
  if (_credentialEpoch !== _expectedEpoch) {
    throw new Error('登录凭证已变更，请重新操作');
  }
  if (!resp.ok || data.success === false) {
    throw new Error(data.error || `请求失败 (${resp.status})`);
  }
  return data;
}

function isNativeTransientCapped(token, epoch) {
  return Boolean(
    token &&
    !store.nativeAuthInvalid &&
    _nativeTransientEpoch === epoch &&
    _nativeTransientToken === token &&
    _nativeTransientCount >= MAX_NATIVE_TRANSIENT_RETRIES
  );
}

function requestNativeAuthRefresh(nativeFailedTok, expectedEpoch, fallbackToastMsg) {
  if (!hasNativeBridge() || !isNativeTokenActive()) {
    return { accepted: false, joined: false, promise: null };
  }
  if (!nativeFailedTok || _credentialEpoch !== expectedEpoch) {
    return { accepted: false, joined: false, promise: null };
  }
  // 同一凭证代数内已有并发原生续期率先成功并更新为全新 Token，直接复用新 Token
  if (store.token && store.token !== nativeFailedTok) {
    return { accepted: true, joined: true, promise: Promise.resolve({ ok: true, outcome: 'renewed' }) };
  }
  // 同一凭据已有正在进行的原生续期请求：共用该请求与 Promise，禁止重复发送，也禁止提前清除 pending 状态
  if (
    _nativeAuthRefreshPending &&
    _inflightNativeRefresh &&
    _inflightNativeRefresh.status === 'pending' &&
    _inflightNativeRefresh.epoch === expectedEpoch &&
    _inflightNativeRefresh.failedToken === nativeFailedTok
  ) {
    return {
      accepted: true,
      joined: true,
      reqId: _inflightNativeRefresh.reqId,
      promise: _inflightNativeRefresh.promise,
    };
  }
  if (_nativeAuthRefreshPending || nativeFailedTok === _lastRejectedNativeToken) {
    return { accepted: false, joined: false, promise: null };
  }
  const reqId = `nref_${++_nativeRefreshSeq}_${Date.now()}`;
  let resolvePromise = null;
  const promise = new Promise((resolve) => {
    resolvePromise = resolve;
  });
  _nativeAuthRefreshPending = true;
  _inflightNativeRefresh = {
    reqId,
    epoch: expectedEpoch,
    failedToken: nativeFailedTok,
    status: 'pending',
    promise,
    resolve: resolvePromise,
  };
  _unsettledNativeRefreshIds.add(reqId);
  _lastRejectedNativeToken = nativeFailedTok;
  try {
    window.AndroidPcCliVoiceChannel.postMessage(
      JSON.stringify({ action: 'refreshAuth', reqId, failedToken: nativeFailedTok })
    );
  } catch (_) {}
  if (_nativeAuthFallbackTimer) clearTimeout(_nativeAuthFallbackTimer);
  _nativeAuthFallbackTimer = setTimeout(() => {
    // 保留 _inflightNativeRefresh 记录并标记 timed_out + 锁定当前代数无 ID 回调，确保超时后任何后续无 ID 注入均无法覆盖 auth_required
    if (_inflightNativeRefresh && _inflightNativeRefresh.reqId === reqId && _inflightNativeRefresh.status === 'pending') {
      _inflightNativeRefresh.status = 'timed_out';
      if (typeof _inflightNativeRefresh.resolve === 'function') {
        _inflightNativeRefresh.resolve({ ok: false, outcome: 'timeout' });
        _inflightNativeRefresh.resolve = null;
      }
    }
    if (_credentialEpoch === expectedEpoch) {
      _nativeRefreshTimedOutEpoch = expectedEpoch;
    }
    if (_nativeAuthRefreshPending && _credentialEpoch === expectedEpoch) {
      _nativeAuthRefreshPending = false;
      store.wsState = 'auth_required';
      showToast(fallbackToastMsg || '鉴权失败，请更新 Token');
    }
  }, 4500);
  return { accepted: true, joined: false, reqId, promise };
}

export function sortBotsInPlace() {
  store.bots.sort((a, b) => {
    const wa = STATUS_WEIGHT[a.status] ?? 9;
    const wb = STATUS_WEIGHT[b.status] ?? 9;
    if (wa !== wb) return wa - wb;
    return (b.updated_at || 0) - (a.updated_at || 0);
  });
}

const IDLE_POLL_HEADERS = { 'X-Idle-Poll': '1' };

function withIdlePoll(options = {}, background = false) {
  if (!background) return options;
  return { ...options, headers: { ...(options.headers || {}), ...IDLE_POLL_HEADERS } };
}

export async function fetchNodes({ background = false } = {}) {
  const data = await apiFetch('/nodes', withIdlePoll({}, background));
  store.nodes = data.nodes || [];
  return store.nodes;
}

export async function fetchNodeDirs(nodeId, path = '') {
  const q = path ? `?path=${encodeURIComponent(path)}` : '';
  const data = await apiFetch(`/nodes/${encodeURIComponent(nodeId)}/dirs${q}`);
  return data.entries || [];
}

export async function fetchBots({ background = false } = {}) {
  const startEpoch = _credentialEpoch;
  store.loadingBots = true;
  try {
    const data = await apiFetch('/bots', withIdlePoll({}, background), false, startEpoch);
    store.bots = data.bots || [];
    sortBotsInPlace();
    return store.bots;
  } finally {
    if (_credentialEpoch === startEpoch) {
      store.loadingBots = false;
    }
  }
}

export async function createBot(payload) {
  const data = await apiFetch('/bots', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
  await fetchBots();
  return data.bot;
}

export async function updateBot(botId, payload) {
  const data = await apiFetch(`/bots/${encodeURIComponent(botId)}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
  if (data.bot) {
    const idx = store.bots.findIndex((b) => b.bot_id === botId);
    if (idx >= 0) {
      store.bots.splice(idx, 1, data.bot);
    } else {
      store.bots.push(data.bot);
    }
    sortBotsInPlace();
  }
  return data.bot;
}

export async function deleteBot(botId) {
  await apiFetch(`/bots/${encodeURIComponent(botId)}`, { method: 'DELETE' });
  store.bots = store.bots.filter((b) => b.bot_id !== botId);
  delete store.eventsByBot[botId];
  delete store.historySyncSeqByBot[botId];
  delete store.sessionsByBot[botId];
  delete store.sessionsMetaByBot[botId];
  delete store.activeSessionByBot[botId];
  delete store.viewSeqByBot[botId];
  delete store.draftKeyByBot[botId];
  const prefix = `${botId}::`;
  for (const k of Object.keys(store.eventsBySession)) {
    if (k.startsWith(prefix)) delete store.eventsBySession[k];
  }
  for (const k of Object.keys(store.sessionCursorByKey)) {
    if (k.startsWith(prefix)) delete store.sessionCursorByKey[k];
  }
  if (store.activeBotId === botId) {
    store.activeBotId = null;
  }
}

let _draftKeyCounter = 0;

export function getBotViewSeq(botId) {
  return Number(store.viewSeqByBot[botId] || 0);
}

export function bumpBotViewSeq(botId) {
  const next = getBotViewSeq(botId) + 1;
  store.viewSeqByBot[botId] = next;
  return next;
}

export function ensureBotDraftKey(botId, { forceNew = false } = {}) {
  if (!botId) return '';
  if (forceNew || !store.draftKeyByBot[botId]) {
    store.draftKeyByBot[botId] = `draft_${++_draftKeyCounter}_${Date.now()}`;
  }
  return store.draftKeyByBot[botId];
}

export function setLocalActiveSession(botId, sessionId, { newDraft = false } = {}) {
  if (!botId) return 0;
  store.activeSessionByBot[botId] = sessionId;
  if (sessionId === null) {
    ensureBotDraftKey(botId, { forceNew: Boolean(newDraft) });
  }
  return bumpBotViewSeq(botId);
}

export function getSessionKey(botId, sessionId) {
  return `${botId || ''}::${sessionId || ''}`;
}

export function getSessionEvents(botId, sessionId) {
  if (!botId || !sessionId) return [];
  return store.eventsBySession[getSessionKey(botId, sessionId)] || [];
}

export function getSessionCursor(botId, sessionId) {
  if (!botId || !sessionId) return null;
  return store.sessionCursorByKey[getSessionKey(botId, sessionId)] || null;
}

function ensureSessionCursor(key) {
  if (!store.sessionCursorByKey[key]) {
    store.sessionCursorByKey[key] = {
      newestSeq: 0, // 仅由连续 REST 分页推进，严禁被 WS / sendTurn 跳步推进
      oldestSeq: 0,
      hasMoreOlder: false,
      initialized: false,
    };
  }
  return store.sessionCursorByKey[key];
}

function sortSessionsStable(list) {
  return list.sort((a, b) => {
    const uDiff = (b.updated_at || 0) - (a.updated_at || 0);
    if (uDiff !== 0) return uDiff;
    const actDiff = (b.is_active ? 1 : 0) - (a.is_active ? 1 : 0);
    if (actDiff !== 0) return actDiff;
    const cDiff = (b.created_at || 0) - (a.created_at || 0);
    if (cDiff !== 0) return cDiff;
    return String(b.session_id || '').localeCompare(String(a.session_id || ''));
  });
}

export function upsertBotSession(botId, sessionObj) {
  if (!botId || !sessionObj || !sessionObj.session_id) return;
  const list = Array.isArray(store.sessionsByBot[botId]) ? store.sessionsByBot[botId].slice() : [];
  const idx = list.findIndex((s) => s.session_id === sessionObj.session_id);
  if (idx >= 0) {
    list.splice(idx, 1, { ...list[idx], ...sessionObj });
  } else {
    list.unshift(sessionObj);
  }
  sortSessionsStable(list);
  store.sessionsByBot[botId] = list;
}

export async function fetchBotSessions(botId, { limit = 50, offset = 0, append = false, background = false } = {}) {
  if (!botId) return { sessions: [], active_session_id: null, total: 0, has_more: false };
  const startEpoch = _credentialEpoch;
  store.loadingSessions = true;
  try {
    const data = await apiFetch(
      `/bots/${encodeURIComponent(botId)}/sessions?limit=${encodeURIComponent(limit)}&offset=${encodeURIComponent(offset)}`,
      withIdlePoll({}, background),
      false,
      startEpoch
    );
    if (_credentialEpoch !== startEpoch) {
      return { sessions: [], active_session_id: null, total: 0, has_more: false };
    }
    const incoming = Array.isArray(data.sessions) ? data.sessions : [];
    const prevList = Array.isArray(store.sessionsByBot[botId]) ? store.sessionsByBot[botId] : [];
    const byId = new Map();

    // 保留已加载的更深页会话与当前选中的会话，按 ID 去重合并，防止刷新首页丢失第 51+ 条选中项
    for (const s of prevList) {
      if (s && s.session_id) byId.set(s.session_id, s);
    }
    for (const s of incoming) {
      if (s && s.session_id) byId.set(s.session_id, { ...(byId.get(s.session_id) || {}), ...s });
    }
    const merged = sortSessionsStable(Array.from(byId.values()));
    store.sessionsByBot[botId] = merged;

    const total = typeof data.total === 'number' ? data.total : Math.max(merged.length, offset + incoming.length);
    const hasMore = typeof data.has_more === 'boolean' ? data.has_more : merged.length < total;
    const prevMeta = store.sessionsMetaByBot[botId] || {};
    const nextOffset = append
      ? Math.max(prevMeta.nextOffset || 0, offset + incoming.length)
      : Math.max(prevMeta.nextOffset || 0, incoming.length);

    store.sessionsMetaByBot[botId] = {
      loaded: true,
      failed: false,
      total,
      hasMore: hasMore && merged.length < total,
      nextOffset,
      activeSessionId: data.active_session_id !== undefined ? data.active_session_id : null,
    };
    return {
      sessions: merged,
      active_session_id: data.active_session_id !== undefined ? data.active_session_id : null,
      total,
      has_more: store.sessionsMetaByBot[botId].hasMore,
    };
  } catch (err) {
    if (_credentialEpoch === startEpoch) {
      const prevMeta = store.sessionsMetaByBot[botId] || {};
      store.sessionsMetaByBot[botId] = {
        ...prevMeta,
        loaded: Boolean(prevMeta.loaded),
        failed: true,
      };
    }
    throw err;
  } finally {
    if (_credentialEpoch === startEpoch) {
      store.loadingSessions = false;
    }
  }
}

export function mergeSessionEvents(
  botId,
  sessionId,
  newEvents,
  { advanceNewest = false, updateOldest = false, replace = false } = {}
) {
  if (!botId || !sessionId || !Array.isArray(newEvents)) return;
  const key = getSessionKey(botId, sessionId);
  if (replace || !store.eventsBySession[key]) {
    store.eventsBySession[key] = [];
  }
  const existing = store.eventsBySession[key];
  const seen = new Set(existing.map((e) => e.seq_id));
  const jobByJobId = new Map();
  for (const e of existing) {
    if (e.event_type === 'job_update' && e.payload && e.payload.job_id) {
      jobByJobId.set(e.payload.job_id, e);
    }
  }
  const cursor = ensureSessionCursor(key);
  let maxBatchSeq = replace ? 0 : (cursor.newestSeq || 0);
  let minBatchSeq = replace ? 0 : (cursor.oldestSeq || 0);

  for (const ev of newEvents) {
    if (ev.event_type === 'job_update' && ev.payload && ev.payload.job_id) {
      const cur = jobByJobId.get(ev.payload.job_id);
      if (!cur) {
        const entry = { ...ev, anchor_seq_id: ev.anchor_seq_id || ev.seq_id };
        existing.push(entry);
        seen.add(ev.seq_id);
        jobByJobId.set(ev.payload.job_id, entry);
      } else {
        cur.anchor_seq_id = Math.min(cur.anchor_seq_id || cur.seq_id, ev.anchor_seq_id || ev.seq_id);
        if ((ev.payload.revision || 0) > (cur.payload.revision || 0)) {
          cur.seq_id = ev.seq_id;
          cur.payload = ev.payload;
          cur.created_at = ev.created_at;
        }
        seen.add(ev.seq_id);
      }
    } else if (!seen.has(ev.seq_id)) {
      existing.push(ev);
      seen.add(ev.seq_id);
    }
    if (advanceNewest && ev.seq_id > maxBatchSeq) {
      maxBatchSeq = ev.seq_id;
    }
    if (updateOldest && ev.seq_id > 0) {
      minBatchSeq = minBatchSeq === 0 ? ev.seq_id : Math.min(minBatchSeq, ev.seq_id);
    }
  }
  existing.sort((a, b) => (a.anchor_seq_id || a.seq_id) - (b.anchor_seq_id || b.seq_id));
  if (advanceNewest) {
    cursor.newestSeq = maxBatchSeq;
  }
  if (updateOldest && minBatchSeq > 0) {
    cursor.oldestSeq = minBatchSeq;
  }
}

export function mergeEvents(botId, newEvents, { advanceHistoryCursor = false } = {}) {
  if (!botId || !Array.isArray(newEvents) || !newEvents.length) return;
  const bySid = new Map();
  const botLevel = [];
  for (const ev of newEvents) {
    if (ev.session_id) {
      if (!bySid.has(ev.session_id)) bySid.set(ev.session_id, []);
      bySid.get(ev.session_id).push(ev);
    } else {
      botLevel.push(ev);
    }
  }
  for (const [sid, evs] of bySid.entries()) {
    const key = getSessionKey(botId, sid);
    const cursor = store.sessionCursorByKey[key];
    // 仅合入已初始化或当前正在查看的会话缓存，且 WS 绝不推进 REST 同步游标（防止跳步产生历史缺口）
    if ((cursor && cursor.initialized) || store.activeSessionByBot[botId] === sid) {
      mergeSessionEvents(botId, sid, evs, { advanceNewest: advanceHistoryCursor });
    }
  }
  if (botLevel.length) {
    const curSid = store.activeSessionByBot[botId];
    if (curSid) {
      mergeSessionEvents(botId, curSid, botLevel, { advanceNewest: advanceHistoryCursor });
    }
  }
}

const eventSyncs = new Map();

export function fetchSessionEventsInitial(botId, sessionId, { pageSize = 200 } = {}) {
  if (!botId || !sessionId) return Promise.resolve([]);
  const cacheKey = getSessionKey(botId, sessionId);
  const existingCursor = ensureSessionCursor(cacheKey);
  // 若该会话已初始化，严禁再次用 tail=1 合并进旧缓存（避免中间出现永久缺口），改为从已确认 REST 游标连续追赶
  if (existingCursor.initialized) {
    return fetchSessionEventsIncremental(botId, sessionId);
  }
  const syncKey = `${_credentialEpoch}:${botId}:${sessionId}:init`;
  if (eventSyncs.has(syncKey)) return eventSyncs.get(syncKey);
  const startEpoch = _credentialEpoch;
  const pending = (async () => {
    const isCurrentView = () => _credentialEpoch === startEpoch && store.activeBotId === botId && store.activeSessionByBot[botId] === sessionId;
    if (isCurrentView()) {
      store.loadingEvents = true;
    }
    try {
      const data = await apiFetch(
        `/bots/${encodeURIComponent(botId)}/events?session_id=${encodeURIComponent(sessionId)}&tail=1&limit=${pageSize}`,
        typeof AbortSignal !== 'undefined' && AbortSignal.timeout ? { signal: AbortSignal.timeout(12000) } : {},
        false,
        startEpoch
      );
      if (_credentialEpoch !== startEpoch) return [];
      const batch = data.events || [];
      // 首次初始化原子替换尾页，重置游标连续区间 [oldestSeq .. newestSeq]
      mergeSessionEvents(botId, sessionId, batch, { advanceNewest: true, updateOldest: true, replace: true });
      const cur = ensureSessionCursor(cacheKey);
      cur.initialized = true;
      cur.hasMoreOlder = batch.length >= pageSize;
      return store.eventsBySession[cacheKey] || [];
    } finally {
      if (_credentialEpoch === startEpoch) {
        store.loadingEvents = false;
      }
    }
  })().finally(() => eventSyncs.delete(syncKey));
  eventSyncs.set(syncKey, pending);
  return pending;
}

export function fetchSessionEventsOlder(botId, sessionId, { pageSize = 200 } = {}) {
  if (!botId || !sessionId) return Promise.resolve([]);
  const cacheKey = getSessionKey(botId, sessionId);
  const cursor = ensureSessionCursor(cacheKey);
  if (!cursor.oldestSeq || !cursor.hasMoreOlder) return Promise.resolve([]);
  const syncKey = `${_credentialEpoch}:${botId}:${sessionId}:older:${cursor.oldestSeq}`;
  if (eventSyncs.has(syncKey)) return eventSyncs.get(syncKey);
  const startEpoch = _credentialEpoch;
  const beforeSeq = cursor.oldestSeq;
  const pending = (async () => {
    if (_credentialEpoch === startEpoch && store.activeBotId === botId && store.activeSessionByBot[botId] === sessionId) {
      store.loadingOlderEvents = true;
    }
    try {
      const data = await apiFetch(
        `/bots/${encodeURIComponent(botId)}/events?session_id=${encodeURIComponent(sessionId)}&before_seq=${beforeSeq}&limit=${pageSize}`,
        typeof AbortSignal !== 'undefined' && AbortSignal.timeout ? { signal: AbortSignal.timeout(12000) } : {},
        false,
        startEpoch
      );
      if (_credentialEpoch !== startEpoch) return [];
      const batch = data.events || [];
      if (batch.length > 0) {
        mergeSessionEvents(botId, sessionId, batch, { advanceNewest: false, updateOldest: true });
      }
      const cur = ensureSessionCursor(cacheKey);
      cur.hasMoreOlder = batch.length >= pageSize;
      return batch;
    } finally {
      if (_credentialEpoch === startEpoch) {
        store.loadingOlderEvents = false;
      }
    }
  })().finally(() => eventSyncs.delete(syncKey));
  eventSyncs.set(syncKey, pending);
  return pending;
}

export function fetchSessionEventsIncremental(botId, sessionId, { background = false } = {}) {
  if (!botId || !sessionId) return Promise.resolve([]);
  const cacheKey = getSessionKey(botId, sessionId);
  const cursor = store.sessionCursorByKey[cacheKey];
  if (!cursor || !cursor.initialized) {
    return fetchSessionEventsInitial(botId, sessionId);
  }
  const syncKey = `${_credentialEpoch}:${botId}:${sessionId}:inc`;
  if (eventSyncs.has(syncKey)) return eventSyncs.get(syncKey);
  const pending = syncSessionEventsIncrementally(botId, sessionId, { background }).finally(() => eventSyncs.delete(syncKey));
  eventSyncs.set(syncKey, pending);
  return pending;
}

async function syncSessionEventsIncrementally(botId, sessionId, { background = false } = {}) {
  const startEpoch = _credentialEpoch;
  const pageSize = 200;
  const maxPagesPerBatch = 10;
  const cacheKey = getSessionKey(botId, sessionId);
  let hasMore = false;
  for (let page = 0; page < maxPagesPerBatch; page++) {
    const cur = ensureSessionCursor(cacheKey);
    const afterSeq = cur.newestSeq || 0;
    const reqOpts = withIdlePoll(
      typeof AbortSignal !== 'undefined' && AbortSignal.timeout ? { signal: AbortSignal.timeout(12000) } : {},
      background
    );
    const data = await apiFetch(
      `/bots/${encodeURIComponent(botId)}/events?session_id=${encodeURIComponent(sessionId)}&after_seq=${afterSeq}&limit=${pageSize}`,
      reqOpts,
      false,
      startEpoch
    );
    if (_credentialEpoch !== startEpoch) return;
    const batch = data.events || [];
    if (batch.length > 0) {
      mergeSessionEvents(botId, sessionId, batch, { advanceNewest: true, updateOldest: cur.oldestSeq === 0 });
    }
    if (batch.length < pageSize) {
      hasMore = false;
      break;
    }
    hasMore = true;
  }
  // 漏收超过 10 页（2000 条）时继续自动调度追赶，确保不遗留任何区间缺口
  if (hasMore && _credentialEpoch === startEpoch) {
    await new Promise((resolve) => setTimeout(resolve, 20));
    if (_credentialEpoch === startEpoch) {
      await syncSessionEventsIncrementally(botId, sessionId, { background });
    }
  }
}

export function fetchEventsIncremental(botId, { background = false } = {}) {
  if (!botId) return Promise.resolve([]);
  const sid = store.activeSessionByBot[botId];
  if (!sid) return Promise.resolve([]);
  return fetchSessionEventsIncremental(botId, sid, { background });
}

export async function sendTurn(
  botId,
  prompt,
  inputSource = 'text',
  sessionId = undefined,
  { expectedViewSeq = null, expectedDraftKey = null } = {}
) {
  const startEpoch = _credentialEpoch;
  const viewSeqAtSend = expectedViewSeq !== null ? expectedViewSeq : getBotViewSeq(botId);
  const draftKeyAtSend = expectedDraftKey !== null ? expectedDraftKey : (store.draftKeyByBot[botId] || '');
  const payload = { prompt, input_source: inputSource };
  if (sessionId !== undefined) {
    payload.session_id = sessionId;
  }
  const data = await apiFetch(`/bots/${encodeURIComponent(botId)}/turns`, {
    method: 'POST',
    body: JSON.stringify(payload),
  }, false, startEpoch);
  if (_credentialEpoch !== startEpoch) {
    return data;
  }
  const resolvedSid = data.session_id || (data.turn && data.turn.session_id) || (data.event && data.event.session_id) || null;
  if (data.session) {
    upsertBotSession(botId, data.session);
  }
  if (resolvedSid) {
    const cacheKey = getSessionKey(botId, resolvedSid);
    const cur = ensureSessionCursor(cacheKey);
    if (sessionId === null && !cur.initialized) {
      // 显式新建会话：先标记初始化并写入首条消息，但不跳过游标，随后立即补拉以覆盖 WS 早于 HTTP 到达的流式事件
      cur.initialized = true;
      cur.hasMoreOlder = false;
      if (data.event) {
        mergeSessionEvents(botId, resolvedSid, [data.event], { advanceNewest: false, updateOldest: true });
      }
      fetchSessionEventsIncremental(botId, resolvedSid).catch(() => {});
    } else if (data.event && cur.initialized) {
      // 续聊：只合入展示数组，不推进 REST 同步游标，避免跳过断线期间的中间事件
      mergeSessionEvents(botId, resolvedSid, [data.event], { advanceNewest: false, updateOldest: false });
    }

    // 只有本机仍停留在发出时的同一视图（且草稿态匹配同一 draftKey）时，才把草稿转正；迟到回执绝不覆盖用户新选择！
    const sameView = store.activeBotId === botId && getBotViewSeq(botId) === viewSeqAtSend;
    const sameDraft = sessionId !== null || (store.activeSessionByBot[botId] === null && (store.draftKeyByBot[botId] || '') === draftKeyAtSend);
    if (sameView && sameDraft) {
      store.activeSessionByBot[botId] = resolvedSid;
      bumpBotViewSeq(botId);
    }
  } else if (data.event) {
    mergeEvents(botId, [data.event]);
  }
  return data;
}

export async function cancelTurn(botId, expectedTurnId = null) {
  const options = { method: 'POST' };
  if (expectedTurnId) {
    options.body = JSON.stringify({ expected_turn_id: expectedTurnId });
  }
  return apiFetch(`/bots/${encodeURIComponent(botId)}/cancel`, options);
}

export async function fetchPendingApprovals(botId = null, { background = false } = {}) {
  const q = botId ? `?bot_id=${encodeURIComponent(botId)}` : '';
  const data = await apiFetch(`/approvals${q}`, withIdlePoll({}, background));
  store.pendingApprovals = data.approvals || [];
  return store.pendingApprovals;
}

export async function submitApproval(approvalId, decision, inputSource = 'button') {
  const data = await apiFetch(`/approvals/${encodeURIComponent(approvalId)}`, {
    method: 'POST',
    body: JSON.stringify({ decision, input_source: inputSource }),
  });
  store.pendingApprovals = store.pendingApprovals.filter((a) => a.approval_id !== approvalId);
  // 同步标记总管对话中已渲染的授权卡片，防止重复点击
  for (const m of store.managerMessages) {
    if (Array.isArray(m.approvals)) {
      for (const a of m.approvals) {
        if (a.approval_id === approvalId) {
          a.resolved = decision;
        }
      }
    }
  }
  return data;
}

export async function fetchModels() {
  const data = await apiFetch('/models');
  store.models = data.models || [];
  if (!store.selectedManagerModel && data.default_model) {
    store.selectedManagerModel = data.default_model;
  }
  return store.models;
}

export async function fetchStats(days = 7, { background = false } = {}) {
  const data = await apiFetch(`/stats?days=${encodeURIComponent(days)}`, withIdlePoll({}, background));
  store.stats = data.stats || null;
  if (store.stats && Array.isArray(store.stats.pending_approvals)) {
    store.pendingApprovals = store.stats.pending_approvals;
  }
  return store.stats;
}

export async function sendManagerChat(message, modelName = '', priorHistory = null) {
  const history = Array.isArray(priorHistory)
    ? priorHistory
    : store.managerMessages
        .filter((m) => (m.role === 'user' || m.role === 'assistant') && !m.failed)
        .slice(-12)
        .map((m) => ({ role: m.role, content: m.text || '' }));
  return apiFetch('/manager/chat', {
    method: 'POST',
    body: JSON.stringify({
      message,
      model_name: modelName || store.selectedManagerModel || '',
      history,
    }),
  });
}

export async function fetchFavorites({ q = '', botId = '', limit = 30 } = {}) {
  const startEpoch = _credentialEpoch;
  store.loadingFavorites = true;
  try {
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (botId) params.set('bot_id', botId);
    params.set('limit', String(limit || 30));
    const data = await apiFetch(`/favorites?${params.toString()}`, {}, false, startEpoch);
    store.favorites = data.favorites || [];
    if (botId && Array.isArray(data.collected_keys)) {
      store.collectedSourceKeys = data.collected_keys;
    }
    return data;
  } finally {
    if (_credentialEpoch === startEpoch) {
      store.loadingFavorites = false;
    }
  }
}

export async function fetchBotFavorites(botId) {
  if (!botId) {
    store.botFavorites = [];
    store.collectedSourceKeys = [];
    return [];
  }
  const startEpoch = _credentialEpoch;
  const params = new URLSearchParams({ bot_id: botId, limit: '50' });
  const data = await apiFetch(`/favorites?${params.toString()}`, {}, false, startEpoch);
  if (_credentialEpoch === startEpoch && store.activeBotId === botId) {
    store.botFavorites = data.favorites || [];
    store.collectedSourceKeys = Array.isArray(data.collected_keys) ? data.collected_keys : [];
  }
  return store.botFavorites;
}

export async function saveFavorite(payload) {
  return apiFetch('/favorites', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function deleteFavorite(favId) {
  const data = await apiFetch(`/favorites/${encodeURIComponent(favId)}`, { method: 'DELETE' });
  store.favorites = store.favorites.filter((f) => f.id !== favId);
  store.botFavorites = store.botFavorites.filter((f) => f.id !== favId);
  return data;
}

export async function searchNotes({ q = '', limit = 20, purpose = 'search' } = {}) {
  const startEpoch = _credentialEpoch;
  store.loadingNotes = true;
  try {
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    params.set('limit', String(limit || 20));
    params.set('purpose', purpose || 'search');
    const data = await apiFetch(`/notes?${params.toString()}`, {}, false, startEpoch, KB_API_BASE);
    if (_credentialEpoch === startEpoch) {
      store.notes = Array.isArray(data.items) ? data.items : [];
    }
    return data;
  } finally {
    if (_credentialEpoch === startEpoch) {
      store.loadingNotes = false;
    }
  }
}

export async function searchEbooks({ q = '', limit = 20, author = '', publisher = '', tier = '', llmCategory = '', primaryFormat = '' } = {}) {
  const startEpoch = _credentialEpoch;
  store.loadingEbooks = true;
  try {
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    params.set('limit', String(limit || 20));
    if (author) params.set('author', author);
    if (publisher) params.set('publisher', publisher);
    if (tier) params.set('tier', tier);
    if (llmCategory) params.set('llm_category', llmCategory);
    if (primaryFormat) params.set('primary_format', primaryFormat);
    const data = await apiFetch(`/ebooks?${params.toString()}`, {}, false, startEpoch, KB_API_BASE);
    if (_credentialEpoch === startEpoch) {
      store.ebooks = Array.isArray(data.items) ? data.items : [];
    }
    return data;
  } finally {
    if (_credentialEpoch === startEpoch) {
      store.loadingEbooks = false;
    }
  }
}

export async function fetchEbookForQuote(bookId) {
  return apiFetch(`/ebooks/${encodeURIComponent(String(bookId))}/quote`, {}, false, _credentialEpoch, KB_API_BASE);
}

export async function uploadBotAttachment(botId, { filename, mimeType, dataBase64 }) {
  return apiFetch(`/bots/${encodeURIComponent(String(botId))}/attachments`, {
    method: 'POST',
    body: JSON.stringify({
      filename: String(filename || 'attachment'),
      mime_type: String(mimeType || ''),
      data_base64: String(dataBase64 || ''),
    }),
  });
}

export async function requestBotFileDownload(botId, filePath) {
  return apiFetch(`/bots/${encodeURIComponent(String(botId))}/files/download-ticket`, {
    method: 'POST',
    body: JSON.stringify({
      path: String(filePath || ''),
    }),
  });
}

export async function updateNoteRules(noteId, patch) {
  return apiFetch(`/notes/${encodeURIComponent(String(noteId))}/rules`, {
    method: 'POST',
    body: JSON.stringify(patch || {}),
  }, false, _credentialEpoch, KB_API_BASE);
}

export async function fetchNoteForQuote(noteId) {
  return apiFetch(`/notes/${encodeURIComponent(String(noteId))}/quote`, {}, false, _credentialEpoch, KB_API_BASE);
}

function getWsUrl() {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${window.location.host}/ws/pc-cli/client`;
}

export function subscribeBotOnWs(botId, timeoutMs = 1500) {
  if (_subscribeWaiter) {
    clearTimeout(_subscribeWaiter.timer);
    _subscribeWaiter.resolve(false);
    _subscribeWaiter = null;
  }
  if (!_ws || _ws.readyState !== WebSocket.OPEN || store.wsState !== 'connected') {
    return Promise.resolve(false);
  }
  const target = botId || null;
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      if (_subscribeWaiter && _subscribeWaiter.resolve === resolve) {
        _subscribeWaiter = null;
      }
      resolve(false);
    }, timeoutMs);
    _subscribeWaiter = { botId: target, resolve, timer };
    _ws.send(JSON.stringify({ type: 'subscribe', bot_id: target }));
  });
}

export function connectWs() {
  const targetIsCookie = Boolean(!store.token && !canUseWebRefresh() && isPasskeySessionActive());
  const canReuseExistingWs = Boolean(
    _ws &&
    !_ws.closed &&
    (_ws.readyState === undefined || (_ws.readyState !== 2 && _ws.readyState !== 3)) &&
    (store.wsState === 'connecting' || store.wsState === 'connected') &&
    _wsMeta &&
    _wsMeta.ws === _ws &&
    _wsMeta.epoch === _credentialEpoch &&
    _wsMeta.isCookie === targetIsCookie &&
    (targetIsCookie || _wsMeta.token === store.token) &&
    !(canUseWebRefresh() && isSessionNearExpiry())
  );
  if (canReuseExistingWs) {
    if (_reconnectTimer) {
      clearTimeout(_reconnectTimer);
      _reconnectTimer = null;
    }
    return;
  }
  if (!store.token && (_webAuthRefreshPending || _passkeyProbePending)) {
    return;
  }
  if (store.token && _webAuthRefreshPending) {
    return;
  }
  if (_reconnectTimer) {
    clearTimeout(_reconnectTimer);
    _reconnectTimer = null;
  }
  if (_ws) {
    const oldWs = _ws;
    _ws = null;
    _wsMeta = null;
    try { oldWs.close(); } catch (_) {}
  }
  let isCookieWs = false;
  if (!store.token) {
    if (canUseWebRefresh() && !_webAuthRefreshPending && _wsWebRefreshAttempts < MAX_WS_WEB_REFRESH_ATTEMPTS) {
      _wsWebRefreshAttempts += 1;
      _webAuthRefreshPending = true;
      const wsEpoch = _credentialEpoch;
      store.wsState = 'connecting';
      refreshWebSession().then((ok) => {
        if (_credentialEpoch !== wsEpoch) return;
        _webAuthRefreshPending = false;
        if (ok && store.token) {
          connectWs();
        } else {
          store.wsState = 'auth_required';
        }
      });
      return;
    }
    if (isPasskeySessionActive()) {
      isCookieWs = true;
    } else if (canProbePasskey() && !_passkeySession.checked && !_passkeyProbePending) {
      _passkeyProbePending = true;
      const wsEpoch = _credentialEpoch;
      store.wsState = 'connecting';
      ensurePasskeySession().then((ok) => {
        if (_credentialEpoch !== wsEpoch) return;
        _passkeyProbePending = false;
        if (ok) {
          connectWs();
        } else {
          store.wsState = 'auth_required';
        }
      });
      return;
    } else {
      store.wsState = (hasNativeBridge() && !_userExplicitOverride && !store.nativeAuthInvalid)
        ? 'disconnected'
        : 'auth_required';
      return;
    }
  }

  if (canUseWebRefresh() && isSessionNearExpiry() && !_webAuthRefreshPending && _wsWebRefreshAttempts < MAX_WS_WEB_REFRESH_ATTEMPTS) {
    _wsWebRefreshAttempts += 1;
    _webAuthRefreshPending = true;
    const wsEpoch = _credentialEpoch;
    store.wsState = 'connecting';
    refreshWebSession().then((ok) => {
      if (_credentialEpoch !== wsEpoch) return;
      _webAuthRefreshPending = false;
      if (ok && store.token) {
        connectWs();
      } else {
        store.wsState = 'auth_required';
      }
    });
    return;
  }

  store.wsState = 'connecting';
  // Explicitly declare token mode on upgrade query so REST (Bearer) and WS never bind different identities.
  const ws = new WebSocket(isCookieWs ? getWsUrl() : `${getWsUrl()}?auth=token`);
  const sockEpoch = _credentialEpoch;
  let sentToken = '';
  let receivedAuthOk = false;
  _ws = ws;
  _wsMeta = { ws, epoch: sockEpoch, token: store.token, isCookie: isCookieWs };

  ws.onopen = () => {
    if (_ws !== ws || _credentialEpoch !== sockEpoch) return;
    if (isCookieWs) {
      // Cookie handshake is authenticated by server upgrade; wait for server auth.ok.
      return;
    }
    sentToken = store.token;
    ws.send(JSON.stringify({ type: 'auth', token: sentToken }));
  };

  ws.onmessage = (evt) => {
    if (_ws !== ws || _credentialEpoch !== sockEpoch) return;
    let msg;
    try { msg = JSON.parse(evt.data); } catch (_) { return; }

    if (msg.type === 'auth.ok') {
      receivedAuthOk = true;
      const hasActiveInflightRefresh =
        _nativeAuthRefreshPending &&
        _inflightNativeRefresh &&
        _inflightNativeRefresh.status === 'pending' &&
        _inflightNativeRefresh.epoch === sockEpoch;
      if (!hasActiveInflightRefresh) {
        _nativeAuthRefreshPending = false;
        _nativeRefreshTimedOutEpoch = -1;
        _rejectedNativeTokens.clear();
        _lastRejectedNativeToken = '';
        _nativeTransientToken = '';
        _nativeTransientEpoch = -1;
        _nativeTransientCount = 0;
        if (_nativeAuthFallbackTimer) {
          clearTimeout(_nativeAuthFallbackTimer);
          _nativeAuthFallbackTimer = null;
        }
      }
      _wsWebRefreshAttempts = 0;
      store.wsState = 'connected';
      _reconnectDelay = 1000;
      if (store.activeBotId) {
        const activeId = store.activeBotId;
        subscribeBotOnWs(activeId)
          .then(() => {
            if (_credentialEpoch === sockEpoch && store.activeBotId === activeId) {
              return fetchEventsIncremental(activeId, { background: true });
            }
          })
          .catch(() => {});
      }
      fetchNodes({ background: true }).catch(() => {});
      fetchBots({ background: true }).catch(() => {});
      fetchPendingApprovals(null, { background: true }).catch(() => {});
      fetchModels({ background: true }).catch(() => {});
      return;
    }

    if (msg.type === 'subscribe.ok') {
      if (_subscribeWaiter && _subscribeWaiter.botId === (msg.bot_id || null)) {
        clearTimeout(_subscribeWaiter.timer);
        const res = _subscribeWaiter.resolve;
        _subscribeWaiter = null;
        res(true);
      }
      return;
    }

    if (msg.type === 'auth.error') {
      if (isCookieWs) {
        _passkeySession = { active: false, csrf: '', checked: true };
        store.wsState = 'auth_required';
        showToast('会话已过期，请重新登录');
        ws.close();
        return;
      }
      const canAskNative = hasNativeBridge();
      const nativeFailedTok = sentToken || store.token;
      if (canAskNative && isNativeTokenActive()) {
        const refreshReq = requestNativeAuthRefresh(nativeFailedTok, sockEpoch, 'WebSocket 鉴权失败，请更新 Token');
        if (refreshReq && refreshReq.accepted) {
          if (
            !_nativeAuthRefreshPending &&
            nativeFailedTok &&
            store.token &&
            store.token !== nativeFailedTok &&
            _credentialEpoch === sockEpoch &&
            nativeFailedTok !== _lastAutoReconnectedNativeTok
          ) {
            _lastAutoReconnectedNativeTok = nativeFailedTok;
            ws.close();
            connectWs();
            return;
          }
          ws.close();
          return;
        }
        if (isNativeTransientCapped(nativeFailedTok, sockEpoch)) {
          // 达到临时故障重试上限：严禁进入 auth_required 或弹出网页登录框，保留原生凭据等待网络恢复
          store.wsState = 'disconnected';
          showToast('网络暂时不可用，请稍后重试');
          if (_reconnectTimer) {
            clearTimeout(_reconnectTimer);
            _reconnectTimer = null;
          }
          if (_ws === ws) {
            _ws = null;
            _wsMeta = null;
          }
          ws.close();
          return;
        }
      }
      if (!canAskNative && _credentialEpoch === sockEpoch && !_webAuthRefreshPending && _wsWebRefreshAttempts < MAX_WS_WEB_REFRESH_ATTEMPTS) {
        const failedTok = sentToken || store.token;
        // 若同一凭证代数内并发 REST 401 已率先完成刷新并替换了 store.token，无需再次请求 /auth/refresh，直接用新令牌重连一次
        if (failedTok && store.token && store.token !== failedTok) {
          _wsWebRefreshAttempts += 1;
          _webAuthRefreshPending = true;
          ws.close();
          _webAuthRefreshPending = false;
          connectWs();
          return;
        }
        if (canUseWebRefresh()) {
          _wsWebRefreshAttempts += 1;
          _webAuthRefreshPending = true;
          ws.close();
          refreshWebSession({ failedToken: failedTok }).then((ok) => {
            if (_credentialEpoch !== sockEpoch) return;
            _webAuthRefreshPending = false;
            if (ok && store.token && store.token !== failedTok) {
              connectWs();
            } else {
              store.wsState = 'auth_required';
              showToast('会话已过期，请重新登录');
            }
          });
          return;
        }
        if (!isCookieWs && canOverrideLegacyManualTokenWithPasskey()) {
          _webAuthRefreshPending = true;
          ws.close();
          trySwitchToPasskeySession({ expectedEpoch: sockEpoch, timeoutMs: 2500 }).then((switchRes) => {
            if (switchRes && switchRes.switched && _credentialEpoch === switchRes.newEpoch) {
              _webAuthRefreshPending = false;
              connectWs();
              return;
            }
            if (_credentialEpoch !== sockEpoch) return;
            _webAuthRefreshPending = false;
            store.wsState = 'auth_required';
            showToast('WebSocket 鉴权失败，请更新 Token');
          }).catch(() => {
            if (_credentialEpoch === sockEpoch) {
              _webAuthRefreshPending = false;
              store.wsState = 'auth_required';
              showToast('WebSocket 鉴权失败，请更新 Token');
            }
          });
          return;
        }
      }
      _nativeAuthRefreshPending = false;
      store.wsState = 'auth_required';
      showToast('WebSocket 鉴权失败，请更新 Token');
      ws.close();
      return;
    }

    if (msg.type === 'nodes.updated') {
      store.nodes = msg.nodes || [];
      return;
    }

    if (msg.type === 'bot.summary_updated' && msg.bot) {
      const idx = store.bots.findIndex((b) => b.bot_id === msg.bot.bot_id);
      if (idx >= 0) {
        store.bots.splice(idx, 1, msg.bot);
      } else {
        store.bots.push(msg.bot);
      }
      sortBotsInPlace();
      if (msg.bot.status === 'waiting_approval') {
        fetchPendingApprovals(null, { background: true }).catch(() => {});
      }
      return;
    }

    if (msg.type === 'bot.deleted' && msg.bot_id) {
      store.bots = store.bots.filter((b) => b.bot_id !== msg.bot_id);
      if (store.activeBotId === msg.bot_id) {
        store.activeBotId = null;
      }
      return;
    }

    if (msg.type === 'approval.created' && msg.approval) {
      fetchPendingApprovals(null, { background: true }).catch(() => {});
      fetchStats(7, { background: true }).catch(() => {});
      return;
    }

    if (msg.type === 'bot.event' && msg.event) {
      const ev = msg.event;
      const evBotId = ev.bot_id;
      // WS 只按事件归属入对应缓存，严禁凭草稿态为空认领远端消息
      mergeEvents(evBotId, [ev], { advanceHistoryCursor: false });
      if (ev.session_id && evBotId && (ev.event_type === 'user_message' || ev.event_type === 'turn_status')) {
        if (store.activeBotId === evBotId) {
          fetchBotSessions(evBotId, { background: true }).catch(() => {});
        }
      }
      if (ev.event_type === 'approval_request') {
        fetchPendingApprovals(null, { background: true }).catch(() => {});
      }
    }
  };

  ws.onclose = (evt) => {
    if (_ws !== ws) return;
    _ws = null;
    _wsMeta = null;
    if (isCookieWs && evt && evt.code === 4001) {
      _passkeySession = { active: false, csrf: '', checked: true };
      store.wsState = 'auth_required';
      showToast('会话已过期，请重新登录');
      return;
    }
    if (isCookieWs && !receivedAuthOk && _credentialEpoch === sockEpoch) {
      store.wsState = 'disconnected';
      ensurePasskeySession({ force: true }).then((ok) => {
        if (_credentialEpoch !== sockEpoch || _ws) return;
        if (!ok) {
          store.wsState = 'auth_required';
          return;
        }
        _reconnectTimer = setTimeout(() => {
          _reconnectDelay = Math.min(_reconnectDelay * 2, 15000);
          connectWs();
        }, _reconnectDelay);
      });
      return;
    }
    if (store.wsState === 'auth_required' || _nativeAuthRefreshPending || _webAuthRefreshPending) return;
    store.wsState = 'disconnected';
    _reconnectTimer = setTimeout(() => {
      _reconnectDelay = Math.min(_reconnectDelay * 2, 15000);
      connectWs();
    }, _reconnectDelay);
  };
}

export function applyNativeToken(newToken, refreshedOk = true, reqId = '', outcome = '') {
  const cleaned = String(newToken || '').trim();
  const cleanReqId = String(reqId || '').trim();
  const cleanOutcome = String(outcome || '').trim();

  // 1. 携带配对 reqId 的原生续期响应：必须精确命中当前唯一 pending 且同凭证代数的请求，超时/切换/旧请求一律丢弃
  if (cleanReqId) {
    _unsettledNativeRefreshIds.delete(cleanReqId);
    const cur = _inflightNativeRefresh;
    if (!cur || cur.reqId !== cleanReqId) {
      return;
    }
    _inflightNativeRefresh = null;
    if (_nativeAuthFallbackTimer) {
      clearTimeout(_nativeAuthFallbackTimer);
      _nativeAuthFallbackTimer = null;
    }
    const validPending = cur.status === 'pending' && _nativeAuthRefreshPending && cur.epoch === _credentialEpoch;
    _nativeAuthRefreshPending = false;
    const settle = (ok, out = cleanOutcome) => {
      if (typeof cur.resolve === 'function') {
        cur.resolve({ ok, outcome: out });
        cur.resolve = null;
      }
    };
    if (!validPending) {
      if (cur.epoch === _credentialEpoch) {
        _nativeRefreshTimedOutEpoch = _credentialEpoch;
      }
      if (cleaned) {
        _rejectedNativeTokens.add(cleaned);
      }
      settle(false, 'stale');
      return;
    }
    if (cleanOutcome === 'mismatch') {
      // 凭据不匹配：严禁覆盖当前 store.token，也不写入持久化存储
      if (_tokenSource === 'native') {
        store.wsState = 'auth_required';
      }
      settle(false, 'mismatch');
      return;
    }
    if (cleanOutcome === 'transient_failure') {
      // 临时网络故障 / 5xx：严禁清理原生凭据、严禁进入 auth_required，允许在有限次数内于网络恢复后重新续期
      const sameTransientScope =
        _nativeTransientEpoch === _credentialEpoch && _nativeTransientToken === cur.failedToken;
      _nativeTransientEpoch = _credentialEpoch;
      _nativeTransientToken = cur.failedToken;
      _nativeTransientCount = sameTransientScope ? (_nativeTransientCount + 1) : 1;
      store.nativeAuthInvalid = false;
      store.wsState = 'disconnected';
      if (_nativeTransientCount < MAX_NATIVE_TRANSIENT_RETRIES) {
        // 允许网络恢复后同一 Token 再次尝试续期（WS 重连由指数退避限制频率，HTTP 每次请求仅重试一次且有总次数上限）
        _lastRejectedNativeToken = '';
      } else {
        _lastRejectedNativeToken = cur.failedToken;
      }
      showToast('网络暂时不可用，请稍后重试');
      settle(false, 'transient_failure');
      if (!_ws && !_reconnectTimer && _nativeTransientCount < MAX_NATIVE_TRANSIENT_RETRIES) {
        const retryEpoch = _credentialEpoch;
        const backoffMs = Math.min(2000 * (1 << (_nativeTransientCount - 1)), 15000);
        _reconnectDelay = Math.max(_reconnectDelay, backoffMs);
        _reconnectTimer = setTimeout(() => {
          _reconnectTimer = null;
          if (_credentialEpoch === retryEpoch && !_ws && store.token && !_nativeAuthRefreshPending && store.wsState === 'disconnected') {
            connectWs();
          }
        }, backoffMs);
      }
      return;
    }
    if (!refreshedOk) {
      // 明确失效：严禁替换为其他 Token；仅当明确失效（outcome==='invalid' 或空令牌）时清理原生内存 Token
      if (cleanOutcome === 'invalid') {
        store.nativeAuthInvalid = true;
      }
      if (!cleaned && _tokenSource === 'native') {
        saveToken('', { source: 'native' });
      }
      store.wsState = 'auth_required';
      showToast(cleanOutcome === 'invalid' ? '登录会话已过期，请重新登录' : 'WebSocket 鉴权失败，请重新登录或更新 Token');
      settle(false, cleanOutcome || 'invalid');
      return;
    }
    if (!cleaned) {
      if (_tokenSource === 'native') {
        saveToken('', { source: 'native' });
      }
      store.wsState = 'auth_required';
      settle(false, 'invalid');
      return;
    }
    const changed = cleaned !== store.token;
    if (changed) {
      _lastRejectedNativeToken = '';
      _nativeTransientToken = '';
      _nativeTransientEpoch = -1;
      _nativeTransientCount = 0;
      saveToken(cleaned, { source: 'native', internalRefresh: true });
    }
    settle(true, cleanOutcome || 'renewed');
    connectWs();
    notifyCredentialApplied(cleaned, 'native');
    return;
  }

  // 2. 无 reqId 回调无法证明续期归属：存在在途/未决续期、当前代数已发生续期超时、令牌曾被拒收，或用户已显式覆盖凭证时一律丢弃
  if (
    _nativeAuthRefreshPending ||
    _inflightNativeRefresh !== null ||
    _unsettledNativeRefreshIds.size > 0 ||
    _nativeRefreshTimedOutEpoch === _credentialEpoch ||
    _userExplicitOverride ||
    (cleaned && _rejectedNativeTokens.has(cleaned))
  ) {
    if (!cleaned && cleanOutcome === 'snapshot_empty') {
      resolveNativeInitWaiters('');
    }
    return;
  }

  if (!cleaned) {
    if (cleanOutcome === 'snapshot_empty') {
      resolveNativeInitWaiters('');
      return;
    }
    if (_tokenSource === 'native' || !store.token) {
      saveToken('', { source: 'native' });
      store.wsState = 'auth_required';
    }
    resolveNativeInitWaiters('');
    return;
  }

  const changed = cleaned !== store.token;
  if (changed) {
    saveToken(cleaned, { source: 'native', internalRefresh: Boolean(store.token && _tokenSource === 'native') });
  }
  resolveNativeInitWaiters(cleaned);

  if (changed && store.wsState !== 'connected') {
    connectWs();
  }
  notifyCredentialApplied(cleaned, 'native');
}

if (typeof window !== 'undefined') {
  window.__onPcCliNativeToken = applyNativeToken;
}

// 手机锁屏/切后台恢复后自动增量补齐进度
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') {
    if (store.wsState !== 'connected' && (store.token || canUseWebRefresh() || isPasskeySessionActive())) {
      connectWs();
    } else if (store.token || canUseWebRefresh() || isPasskeySessionActive()) {
      fetchBots({ background: true }).catch(() => {});
      fetchPendingApprovals(null, { background: true }).catch(() => {});
      if (store.activeBotId) {
        fetchEventsIncremental(store.activeBotId, { background: true }).catch(() => {});
      }
    }
  }
});


// REST is also the recovery path when the WebSocket is unavailable or a
// foreground client missed events while its socket was suspended.
window.addEventListener('online', () => {
  const recoveredFromTransient =
    !store.nativeAuthInvalid && _nativeRefreshTimedOutEpoch !== _credentialEpoch && _nativeTransientCount > 0;
  if (recoveredFromTransient) {
    _nativeTransientCount = 0;
    _nativeTransientToken = '';
    _nativeTransientEpoch = -1;
    _lastRejectedNativeToken = '';
    _reconnectDelay = 1000;
  }
  if (
    recoveredFromTransient &&
    !_ws &&
    !_nativeAuthRefreshPending &&
    !_webAuthRefreshPending &&
    store.wsState !== 'connected' &&
    store.wsState !== 'connecting' &&
    store.wsState !== 'auth_required' &&
    (store.token || canUseWebRefresh() || isPasskeySessionActive())
  ) {
    connectWs();
  }
  if (store.activeBotId && store.wsState !== 'auth_required' && (store.token || canUseWebRefresh() || isPasskeySessionActive())) {
    fetchEventsIncremental(store.activeBotId, { background: true }).catch(() => {});
  }
});
setInterval(() => {
  if (document.visibilityState === 'visible' && store.activeBotId &&
      store.wsState !== 'auth_required' && (store.token || canUseWebRefresh() || isPasskeySessionActive())) {
    fetchEventsIncremental(store.activeBotId, { background: true }).catch(() => {});
  }
}, 20000);
