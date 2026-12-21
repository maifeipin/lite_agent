/**
 * Lite Agent PC CLI Mobile PWA 根应用 (零构建 Vue 3 ESM)
 */
import { createApp, computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from './vendor/vue.esm-browser.prod.js';
import {
  awaitNativeInitialToken,
  cancelTurn,
  canStartInitialRequests,
  connectWs,
  createBot,
  deleteBot,
  deleteFavorite,
  ensureBotDraftKey,
  fetchBotFavorites,
  fetchBotSessions,
  fetchBots,
  fetchEventsIncremental,
  fetchFavorites,
  fetchModels,
  fetchNodeDirs,
  fetchNodes,
  fetchNoteForQuote,
  fetchEbookForQuote,
  fetchSessionEventsInitial,
  fetchSessionEventsOlder,
  searchEbooks,
  fetchPendingApprovals,
  fetchStats,
  getBotViewSeq,
  getCredentialEpoch,
  getPersistedManualToken,
  getSessionCursor,
  getSessionEvents,
  isPasskeySessionActive,
  onCredentialApplied,
  requestBotFileDownload,
  resolveWebInitialPasskey,
  saveFavorite,
  saveToken,
  searchNotes,
  sendManagerChat,
  sendTurn,
  setLocalActiveSession,
  showToast,
  store,
  submitApproval,
  subscribeBotOnWs,
  updateBot,
  updateNoteRules,
  uploadBotAttachment,
} from './store.js?v=29';

function escapeHtml(raw) {
  return String(raw || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function _parseMessageDate(rawTs) {
  if (rawTs === null || rawTs === undefined || rawTs === '') return null;
  let ts = rawTs;
  if (typeof ts === 'number' || (typeof ts === 'string' && /^\d+(\.\d+)?$/.test(ts.trim()))) {
    const num = Number(ts);
    if (!Number.isFinite(num) || num <= 0) return null;
    ts = num < 1e11 ? num * 1000 : num;
  }
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? null : d;
}

export function getLocalDayKey(d = new Date()) {
  const pad2 = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

export function formatMessageTimestamp(rawTs, nowDate = new Date()) {
  const d = _parseMessageDate(rawTs);
  if (!d) return '';
  const pad2 = (n) => String(n).padStart(2, '0');
  const hms = `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  const sameYear = d.getFullYear() === nowDate.getFullYear();
  const sameDay = sameYear && d.getMonth() === nowDate.getMonth() && d.getDate() === nowDate.getDate();
  if (sameDay) return hms;
  const md = `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
  if (sameYear) return `${md} ${hms}`;
  return `${d.getFullYear()}-${md} ${hms}`;
}

export function formatFullMessageTimestamp(rawTs) {
  const d = _parseMessageDate(rawTs);
  if (!d) return '';
  const pad2 = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

export function parseFileUrlToPath(url) {
  const raw = String(url || '').trim();
  if (!/^file:/i.test(raw)) return '';
  let body = raw.replace(/^file:\/\//i, '').replace(/^file:/i, '');
  body = body.split('#')[0].split('?')[0];
  try {
    body = decodeURIComponent(body);
  } catch (_) {}
  if (/^\/[A-Za-z]:\//.test(body)) {
    body = body.slice(1);
  }
  return body.trim();
}

export function buildMarkdownFilename(botName, createdAtMs = Date.now()) {
  const safeBot = String(botName || 'bot')
    .replace(/[^A-Za-z0-9._\u4e00-\u9fff-]+/g, '_')
    .replace(/^[_.-]+|[_.-]+$/g, '')
    .slice(0, 36) || 'bot';
  const d = _parseMessageDate(createdAtMs) || new Date();
  const pad2 = (n) => String(n).padStart(2, '0');
  const stamp = `${d.getFullYear()}${pad2(d.getMonth() + 1)}${pad2(d.getDate())}_${pad2(d.getHours())}${pad2(d.getMinutes())}${pad2(d.getSeconds())}`;
  return `${safeBot}_${stamp}.md`;
}

function isSafeUrl(url) {
  const trimmed = String(url || '').trim();
  if (!trimmed) return false;
  if (trimmed.startsWith('#') || trimmed.startsWith('/')) return true;
  return /^(https?:|mailto:)/i.test(trimmed);
}

function sanitizeRenderedHtml(html) {
  return String(html || '')
    .replace(/\b(href|src)\s*=\s*"([^"]*)"/gi, (match, attr, val) => {
      if (isSafeUrl(val)) {
        return attr.toLowerCase() === 'href'
          ? `href="${val}" target="_blank" rel="noopener noreferrer"`
          : `${attr}="${val}"`;
      }
      return `${attr}="#"`;
    })
    .replace(/\b(href|src)\s*=\s*'([^']*)'/gi, (match, attr, val) => {
      if (isSafeUrl(val)) {
        return attr.toLowerCase() === 'href'
          ? `href='${val}' target='_blank' rel='noopener noreferrer'`
          : `${attr}='${val}'`;
      }
      return `${attr}='#'`;
    });
}

let _safeMarkdownRenderer = null;

function getSafeMarkdownRenderer() {
  if (_safeMarkdownRenderer) return _safeMarkdownRenderer;
  if (typeof window.marked === 'undefined' || typeof window.marked.Renderer !== 'function') {
    return null;
  }
  const renderer = new window.marked.Renderer();
  // 禁用原始 HTML 直出（防 XSS），同时避免提前 escapeHtml 破坏引用块与代码块转义
  renderer.html = (html) => escapeHtml(typeof html === 'string' ? html : (html && html.text) || '');
  renderer.link = (href, title, text) => {
    const rawHref = typeof href === 'object' && href !== null ? href.href : href;
    const rawText = typeof href === 'object' && href !== null ? href.text : text;
    const url = String(rawHref || '').trim();
    const label = String(rawText || url);
    if (/^file:/i.test(url)) {
      const filePath = parseFileUrlToPath(url);
      if (filePath) {
        return `<button type="button" class="md-file-ref md-file-download" data-file-path="${escapeHtml(filePath)}" title="点击从 PC 节点下载附件: ${escapeHtml(filePath)}">📎 ${label}</button>`;
      }
      return `<code class="md-file-ref">${label}</code>`;
    }
    if (isSafeUrl(url)) {
      return `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    }
    return `<span>${label}</span>`;
  };
  renderer.image = (href, title, text) => {
    const rawHref = typeof href === 'object' && href !== null ? href.href : href;
    const rawAlt = typeof href === 'object' && href !== null ? href.text : text;
    const url = String(rawHref || '').trim();
    const alt = escapeHtml(rawAlt || '');
    if (isSafeUrl(url)) {
      return `<img src="${escapeHtml(url)}" alt="${alt}" loading="lazy" />`;
    }
    return alt ? `<span>[${alt}]</span>` : '';
  };
  renderer.table = (header, body) =>
    `<div class="md-table-wrap"><table><thead>${header}</thead><tbody>${body}</tbody></table></div>`;
  _safeMarkdownRenderer = renderer;
  return renderer;
}

const _markdownRenderCache = new Map();
const _MARKDOWN_CACHE_LIMIT = 300;

function renderMarkdownSafe(text) {
  const raw = String(text || '');
  const cached = _markdownRenderCache.get(raw);
  if (cached !== undefined) return cached;
  let rendered;
  if (typeof window.marked !== 'undefined' && typeof window.marked.parse === 'function') {
    const renderer = getSafeMarkdownRenderer();
    const opts = { gfm: true, breaks: true };
    if (renderer) opts.renderer = renderer;
    rendered = sanitizeRenderedHtml(window.marked.parse(raw, opts));
  } else {
    rendered = escapeHtml(raw).replace(/\n/g, '<br>');
  }
  if (_markdownRenderCache.size >= _MARKDOWN_CACHE_LIMIT) {
    _markdownRenderCache.clear();
  }
  _markdownRenderCache.set(raw, rendered);
  return rendered;
}

function formatApprovalField(val) {
  if (val === null || val === undefined) return '';
  if (typeof val === 'string') return val.trim();
  if (Array.isArray(val)) {
    if (!val.length) return '';
    if (val.every((x) => typeof x === 'string')) {
      return val
        .map((x) => (/^[A-Za-z0-9_./:@=-]+$/.test(x) ? x : JSON.stringify(x)))
        .join(' ');
    }
    return JSON.stringify(val, null, 2);
  }
  if (typeof val === 'object') {
    return Object.keys(val).length ? JSON.stringify(val, null, 2) : '';
  }
  return String(val).trim();
}

function formatApprovalFullDetail(appr) {
  if (!appr || typeof appr !== 'object') return '';
  const raw = appr.raw_request && typeof appr.raw_request === 'object' ? appr.raw_request : {};
  const tc = raw.toolCall && typeof raw.toolCall === 'object' ? raw.toolCall : {};
  const sections = [];

  const fullTitle = formatApprovalField(tc.title) || String(appr.tool_name || '').trim();
  const rawCmd =
    formatApprovalField(raw.command) ||
    formatApprovalField(tc.rawInput) ||
    formatApprovalField(raw.parsedCmd) ||
    formatApprovalField(raw.changes);
  const summary = String(appr.summary || '').trim();
  const summaryPrefix = summary.replace(/\s*\.\.\.\s*\[(?:truncated|已截断)[^\]]*\]\s*$/i, '').replace(/…$/, '');

  if (fullTitle && fullTitle !== rawCmd) {
    sections.push(fullTitle);
  }
  if (rawCmd) {
    sections.push(rawCmd);
  } else if (summary && summary !== fullTitle && (!summaryPrefix || !fullTitle.startsWith(summaryPrefix))) {
    sections.push(summary);
  }

  const scopeFields = [
    ['执行目录', raw.cwd],
    ['网络目标', raw.networkApprovalContext || raw.network_approval_context],
    ['附加权限', raw.additionalPermissions || raw.additional_permissions],
    ['申请权限', raw.permissions],
    ['授权根目录', raw.grantRoot || raw.writableRoots],
  ];
  for (const [label, val] of scopeFields) {
    const formatted = formatApprovalField(val);
    if (formatted) {
      sections.push(`${label}: ${formatted}`);
    }
  }

  if (typeof raw.reason === 'string' && raw.reason.trim() && !sections.some((s) => s.includes(raw.reason.trim()))) {
    sections.push(`原因: ${raw.reason.trim()}`);
  }
  if (!sections.length && summary) {
    sections.push(summary);
  }
  return sections.join('\n\n');
}

const app = createApp({
  setup() {
    const showCreateDrawer = ref(false);
    const showPromptModal = ref(false);
    const promptEditBotId = ref('');
    const promptEditBotName = ref('');
    const promptEditText = ref('');
    const promptEditHasSession = ref(false);
    const promptEditResetSession = ref(false);
    const savingPrompt = ref(false);
    const selectFavMode = ref(false);
    const selectedFavKeys = ref([]);
    const showCollectModal = ref(false);
    const collectMode = ref('new'); // new | append
    const collectTargetId = ref('');
    const collectTitle = ref('');
    const collectContent = ref('');
    const collectTags = ref('');
    const collectNote = ref('');
    const collectItems = ref([]);
    const savingFavorite = ref(false);
    let collectModalToken = 0;
    const showSessionMenu = ref(false);
    const showFavoritesDrawer = ref(false);
    const favSearchQuery = ref('');
    const favScope = ref('all'); // all | current_bot
    const favSearchEngine = ref('');
    const showTokenModal = ref(false);
    const authMode = ref('password'); // passkey | password | token
    const passkeyLoginEnabled = ref(false);
    const passwordLoginEnabled = ref(true);
    const loginUsername = ref('');
    const loginPassword = ref('');
    const loginError = ref('');
    const loggingIn = ref(false);
    let loginAttemptSeq = 0;
    const tokenInput = ref(getPersistedManualToken());
    const draftTextByScope = reactive({});
    const draftAttachmentsByScope = reactive({});
    const sending = ref(false);
    const updatingApprovalMode = ref(false);
    const streamEl = ref(null);
    const managerInput = ref('');
    const managerSending = ref(false);
    const managerStreamEl = ref(null);

    const forceDesktop = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('desktop') === '1';
    const isDesktop = ref(
      typeof window !== 'undefined' ? (forceDesktop || window.innerWidth >= 900) : false
    );
    const handleResize = () => {
      isDesktop.value = forceDesktop || window.innerWidth >= 900;
    };

    // Android 离线语音输入（WebViewCompat.addWebMessageListener 安全消息通道）
    const hasNativeVoice = ref(
      typeof window !== 'undefined' &&
      typeof window.AndroidPcCliVoiceChannel !== 'undefined' &&
      typeof window.AndroidPcCliVoiceChannel.postMessage === 'function'
    );
    const voiceState = ref('idle'); // idle | recording | transcribing
    const voiceTarget = ref(''); // prompt | manager | ''
    const promptInputSource = ref('text');
    let voiceReqSeq = 0;
    let activeVoiceReqId = '';
    let activeVoiceBotId = '';
    let activeVoiceScopeKey = '';
    let activeVoiceEpoch = -1;

    const instructionTemplates = [
      {
        key: 'general_dev',
        label: '通用开发规范',
        content: '## 角色定位\n你是项目开发工程师，负责代码排查、修改与验证。\n\n## 约束规则\n- 严禁硬编码密码、Token、API Key 或私密配置。\n- 修改前先阅读相关上下文与现有规范（自动遵循工作目录中的 AGENTS.md）。\n- 改完代码后运行对应测试或语法校验，并简洁汇报改动与结果。',
      },
      {
        key: 'readonly_audit',
        label: '只读巡检专家',
        content: '## 角色定位\n你是只读巡检与分析专家，仅负责核查状态、日志与数据。\n\n## 约束规则\n- 严格只读：禁止修改代码/配置、禁止写库、禁止重启或停止线上服务。\n- 结论先总后分，关键指标与异常项优先用 Markdown 表格和证据行呈现。',
      },
      {
        key: 'bill_analyst',
        label: '账单查询助手',
        content: '## 角色定位\n你是个人财务与账单分析助手，负责查询账单、交易明细与解析健康度。\n\n## 约束规则\n- 仅以只读方式读取账单数据库与视图，严禁修改数据或回显邮箱密码/凭证配置。\n- 汇总金额、币种、异常告警时优先使用表格，并标明时间范围与口径。',
      },
      {
        key: 'ops_debugger',
        label: '安全运维排障',
        content: '## 角色定位\n你是服务器与系统运维排障助手，负责定位故障根因并给出最小化修复方案。\n\n## 约束规则\n- 先查日志、进程、端口与配置确认根因，不做猜测性修改。\n- 涉及服务重启或线上变更前，先说明影响面与回滚方式。',
      },
      {
        key: 'rss_meili_digest',
        label: 'RSS与聚合情报专家',
        content: '## 角色定位\n你是 RSS 热点阅读、Meilisearch 信息聚合与邮件/日程简报专家。\n\n## 上下文与数据源\n- 围绕 `scripts/rss_topic`（热点聚类、主题演进、去重与推送）及 Meilisearch 中的新闻、邮件、待办与日程索引开展检索与提炼。\n\n## 约束规则\n- 默认以只读方式检索和汇总，不随意修改索引数据或触发线上推送脚本；如需回写或重跑先征求确认。\n- 输出按「核心要点 / 热点主题 / 邮件与日程提醒」结构化呈现，优先使用 Markdown 表格与时间线，严禁输出密钥或邮箱密码。',
      },
    ];

    function applyInstructionTemplate(key) {
      const tpl = instructionTemplates.find((t) => t.key === key);
      if (!tpl) return;
      const cur = (form.value.system_prompt || '').trim();
      if (!cur) {
        form.value.system_prompt = tpl.content;
      } else if (!cur.includes(tpl.content)) {
        form.value.system_prompt = `${cur}\n\n${tpl.content}`;
      }
    }

    // 新建 Bot 表单
    const form = ref({
      node_id: '',
      engine: 'codex',
      cwd: '',
      approval_mode: 'auto',
      execution_mode: 'agent',
      reasoning_effort: '',
      model_select: '',
      model: '',
      name: '',
      system_prompt: '',
      create_cwd_if_missing: false,
    });
    const dirEntries = ref([]);
    const dirLoading = ref(false);
    const creating = ref(false);
    const currentDayKey = ref(getLocalDayKey());
    let midnightTimerId = null;

    function refreshCurrentDayKey() {
      const next = getLocalDayKey();
      if (currentDayKey.value !== next) {
        currentDayKey.value = next;
      }
    }

    function scheduleNextDayRollover() {
      if (midnightTimerId !== null) {
        clearTimeout(midnightTimerId);
        midnightTimerId = null;
      }
      const now = new Date();
      const nextMidnight = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 0, 0, 200);
      const delayMs = Math.max(500, nextMidnight.getTime() - now.getTime());
      midnightTimerId = setTimeout(() => {
        refreshCurrentDayKey();
        scheduleNextDayRollover();
      }, delayMs);
    }

    function handleVisibilityOrFocus() {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      refreshCurrentDayKey();
      scheduleNextDayRollover();
    }

    const onlineNodes = computed(() => store.nodes.filter((n) => n.status === 'online'));

    const filteredBots = computed(() => {
      if (!store.selectedNodeFilter) return store.bots;
      return store.bots.filter((b) => b.node_id === store.selectedNodeFilter);
    });

    const activeBot = computed(() => store.bots.find((b) => b.bot_id === store.activeBotId) || null);

    const activeSessions = computed(() => {
      if (!store.activeBotId) return [];
      return store.sessionsByBot[store.activeBotId] || [];
    });

    const activeSessionId = computed(() => {
      if (!store.activeBotId) return null;
      // 必须直接通过属性读取触发 Vue 3 Proxy GET 依赖追踪（不能用 Object.prototype.hasOwnProperty）
      const sid = store.activeSessionByBot[store.activeBotId];
      return sid !== undefined ? sid : null;
    });

    const activeSessionObj = computed(() => {
      if (!activeSessionId.value) return null;
      return activeSessions.value.find((s) => s.session_id === activeSessionId.value) || null;
    });

    const activeSessionsMeta = computed(() => {
      if (!store.activeBotId) return { loaded: false, failed: false, total: 0, hasMore: false, nextOffset: 0, activeSessionId: null };
      return store.sessionsMetaByBot[store.activeBotId] || { loaded: false, failed: false, total: 0, hasMore: false, nextOffset: 0, activeSessionId: null };
    });

    const hasMoreSessions = computed(() => Boolean(activeSessionsMeta.value && activeSessionsMeta.value.hasMore));
    const totalSessionsCount = computed(() => Math.max(activeSessions.value.length, Number((activeSessionsMeta.value && activeSessionsMeta.value.total) || 0)));

    const currentInputScopeKey = computed(() => {
      const botId = store.activeBotId;
      if (!botId) return '';
      const epoch = store.credentialEpoch;
      if (activeSessionId.value) {
        return `e${epoch}::${botId}::${activeSessionId.value}`;
      }
      const dkey = store.draftKeyByBot[botId] || ensureBotDraftKey(botId);
      return `e${epoch}::${botId}::${dkey}`;
    });

    function clearAllDraftsAndAttachments() {
      for (const k of Object.keys(draftAttachmentsByScope)) {
        const list = draftAttachmentsByScope[k] || [];
        for (const att of list) {
          if (att && att.previewUrl && typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
            URL.revokeObjectURL(att.previewUrl);
          }
        }
        delete draftAttachmentsByScope[k];
      }
      for (const k of Object.keys(draftTextByScope)) {
        delete draftTextByScope[k];
      }
    }

    watch(() => store.credentialEpoch, () => {
      // 非内部续期导致凭证代次切换时，立刻清空所有草稿与附件、作废语音与收藏弹窗，杜绝跨凭证泄露
      clearAllDraftsAndAttachments();
      cancelActiveVoice();
      exitSessionScopedSelection();
      showSessionMenu.value = false;
      if (showCollectModal.value) {
        showCollectModal.value = false;
        collectModalToken += 1;
      }
    }, { flush: 'sync' });

    const promptInput = computed({
      get() {
        const k = currentInputScopeKey.value;
        return k ? (draftTextByScope[k] || '') : '';
      },
      set(val) {
        const k = currentInputScopeKey.value;
        if (k) {
          draftTextByScope[k] = String(val ?? '');
        }
      },
    });

    const runningSessionForActiveBot = computed(() => {
      const bot = activeBot.value;
      if (bot && bot.running_session_id) {
        const found = activeSessions.value.find((s) => s.session_id === bot.running_session_id);
        return found || { session_id: bot.running_session_id };
      }
      return activeSessions.value.find((s) => s.has_running_turn) || null;
    });

    const canCancelCurrentSession = computed(() => {
      const bot = activeBot.value;
      if (!bot || (bot.status !== 'running' && bot.status !== 'waiting_approval')) return false;
      // 中止严格依赖同一份 Bot 快照中的 running_turn_id 与 running_session_id，严禁使用历史列表缓存推断
      const runTurnId = String(bot.running_turn_id || '').trim();
      const runSid = String(bot.running_session_id || '').trim();
      if (!runTurnId || !runSid) {
        return false;
      }
      return activeSessionId.value === runSid;
    });

    const isViewingOtherSessionWhileBusy = computed(() => {
      const bot = activeBot.value;
      if (!bot || (bot.status !== 'running' && bot.status !== 'waiting_approval')) return false;
      const runSess = runningSessionForActiveBot.value;
      if (!runSess) return false;
      return activeSessionId.value !== runSess.session_id;
    });

    const canLoadOlderEvents = computed(() => {
      if (!store.activeBotId || !activeSessionId.value) return false;
      const cur = getSessionCursor(store.activeBotId, activeSessionId.value);
      return Boolean(cur && cur.hasMoreOlder);
    });

    const groupedSessions = computed(() => {
      const list = activeSessions.value;
      if (!list.length) return [];
      const now = new Date();
      const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
      const yesterdayStart = todayStart - 86400000;
      const groups = [
        { key: 'today', label: '今天', items: [] },
        { key: 'yesterday', label: '昨天', items: [] },
        { key: 'earlier', label: '更早', items: [] },
      ];
      for (const s of list) {
        const ts = Number(s.updated_at || s.created_at || 0);
        if (ts >= todayStart) groups[0].items.push(s);
        else if (ts >= yesterdayStart) groups[1].items.push(s);
        else groups[2].items.push(s);
      }
      return groups.filter((g) => g.items.length > 0);
    });

    function formatSessionTime(ts) {
      if (!ts) return '';
      const d = new Date(ts);
      const now = new Date();
      const pad = (n) => String(n).padStart(2, '0');
      if (d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()) {
        return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
      }
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }

    function formatApprovalSessionTag(appr) {
      if (!appr) return '';
      const sid = appr.session_id || (appr.raw_request && appr.raw_request.session_id) || '';
      const title = appr.session_title || (appr.raw_request && appr.raw_request.session_title) || '';
      if (sid) {
        const shortId = sid.slice(-6);
        return title ? `会话: ${title.slice(0, 22)} (#${shortId})` : `会话 #${shortId}`;
      }
      if (appr.turn_id) {
        return `回合 ${appr.turn_id.slice(-8)}`;
      }
      return appr.bot_id ? `Bot ${appr.bot_id}` : '';
    }

    const activeBotApprovals = computed(() => {
      if (!store.activeBotId) return [];
      const curSid = activeSessionId.value;
      return store.pendingApprovals.filter((a) => {
        if (a.bot_id !== store.activeBotId) return false;
        // 单会话聊天只显示对应回合所属会话的审批（无会话归属的 Bot 级审批如删 Bot 除外）
        if (a.session_id) {
          return curSid && a.session_id === curSid;
        }
        return true;
      });
    });

    // 将原始事件流聚合为结构化展示项（把连续 text_delta 合并、把 tool_start/tool_end 配对）
    const activeTimeline = computed(() => {
      const dayParts = String(currentDayKey.value || '').split('-').map(Number);
      const refNow = dayParts.length === 3 && dayParts.every(Number.isFinite)
        ? new Date(dayParts[0], dayParts[1] - 1, dayParts[2], 12, 0, 0)
        : new Date();
      if (!store.activeBotId || !activeSessionId.value) return [];
      const raw = getSessionEvents(store.activeBotId, activeSessionId.value);
      const items = [];
      const toolIndexByKey = new Map();
      const jobsById = new Map();
      const activeDeltaByTurn = new Map();

      for (const ev of raw) {
        const p = ev.payload || {};
        const botIdForKey = ev.bot_id || store.activeBotId || '';
        const sourceKey = `pc_cli:${botIdForKey}:${ev.turn_id || ''}:${ev.seq_id}`;
        if (ev.event_type === 'job_update' && p.job_id) {
          let card = jobsById.get(p.job_id);
          if (!card) {
            card = { key: `job-${p.job_id}`, kind: 'job', job: p, updatedAt: ev.created_at };
            jobsById.set(p.job_id, card);
            items.push(card);
          } else if (p.revision > card.job.revision) {
            card.job = p;
            card.updatedAt = ev.created_at;
          }
        } else if (ev.event_type === 'user_message') {
          if (ev.turn_id) activeDeltaByTurn.delete(ev.turn_id);
          items.push({
            key: `e-${ev.seq_id}`,
            kind: 'user',
            text: p.text || '',
            rawText: p.text || '',
            seqId: ev.seq_id,
            turnId: ev.turn_id || '',
            sourceKey,
          });
        } else if (ev.event_type === 'thinking') {
          if (ev.turn_id) activeDeltaByTurn.delete(ev.turn_id);
          items.push({ key: `e-${ev.seq_id}`, kind: 'thinking', text: p.text || '' });
        } else if (ev.event_type === 'tool_start') {
          if (ev.turn_id) activeDeltaByTurn.delete(ev.turn_id);
          const tkey = `${ev.turn_id}:${p.tool_id || ev.seq_id}`;
          const card = {
            key: `tool-${tkey}`,
            kind: 'tool',
            toolName: p.tool_name || 'tool',
            command: p.command || p.parameters || '',
            output: '',
            done: false,
            isError: false,
          };
          toolIndexByKey.set(tkey, items.length);
          items.push(card);
        } else if (ev.event_type === 'tool_end') {
          if (ev.turn_id) activeDeltaByTurn.delete(ev.turn_id);
          const tkey = `${ev.turn_id}:${p.tool_id || ''}`;
          const idx = toolIndexByKey.get(tkey);
          if (idx !== undefined && items[idx]) {
            items[idx].output = p.output || (p.changes ? JSON.stringify(p.changes, null, 2) : '');
            items[idx].done = true;
            items[idx].isError = Boolean(p.is_error);
          } else {
            items.push({
              key: `e-${ev.seq_id}`,
              kind: 'tool',
              toolName: p.tool_name || 'tool',
              command: p.command || '',
              output: p.output || '',
              done: true,
              isError: Boolean(p.is_error),
            });
          }
        } else if (ev.event_type === 'text_delta') {
          const turnKey = ev.turn_id || '';
          const prev = turnKey ? activeDeltaByTurn.get(turnKey) : items[items.length - 1];
          if (prev && prev.kind === 'delta' && !prev._superseded && prev.turnId === ev.turn_id) {
            prev.text += p.delta || '';
          } else {
            const deltaItem = {
              key: `delta-${ev.seq_id}`,
              kind: 'delta',
              turnId: ev.turn_id,
              text: p.delta || '',
              html: '',
            };
            items.push(deltaItem);
            if (turnKey) activeDeltaByTurn.set(turnKey, deltaItem);
          }
        } else if (ev.event_type === 'assistant_message') {
          // 若同 turn 已有未替换流式 delta（即使中间穿插了 job_update 卡片），标记淘汰避免重复气泡
          const turnKey = ev.turn_id || '';
          const prevDelta = turnKey ? activeDeltaByTurn.get(turnKey) : items[items.length - 1];
          if (prevDelta && prevDelta.kind === 'delta' && prevDelta.turnId === ev.turn_id) {
            prevDelta._superseded = true;
            if (turnKey) activeDeltaByTurn.delete(turnKey);
          }
          items.push({
            key: `e-${ev.seq_id}`,
            kind: 'assistant',
            html: renderMarkdownSafe(p.text || ''),
            rawText: p.text || '',
            seqId: ev.seq_id,
            turnId: ev.turn_id || '',
            sourceKey,
            createdAt: ev.created_at || 0,
            timeText: formatMessageTimestamp(ev.created_at, refNow),
            fullTimeText: formatFullMessageTimestamp(ev.created_at),
          });
        } else if (ev.event_type === 'turn_status') {
          if (ev.turn_id) activeDeltaByTurn.delete(ev.turn_id);
          items.push({
            key: `e-${ev.seq_id}`,
            kind: 'status',
            botId: ev.bot_id || store.activeBotId || '',
            turnId: ev.turn_id || '',
            status: p.status || '',
            error: p.error || '',
          });
        } else if (ev.event_type === 'error' || ev.event_type === 'warning') {
          if (ev.turn_id) activeDeltaByTurn.delete(ev.turn_id);
          items.push({
            key: `e-${ev.seq_id}`,
            kind: 'status',
            botId: ev.bot_id || store.activeBotId || '',
            turnId: ev.turn_id || '',
            status: ev.event_type === 'warning' || p.non_fatal ? 'warning' : 'error',
            error: p.message || '执行异常',
          });
        }
      }
      const visible = items.filter((item) => !item._superseded);
      // 仅对最终保留的流式片段做一次 Markdown 解析，避免增量循环与已被替换片段重复解析
      for (const item of visible) {
        if (item.kind === 'delta') {
          item.html = renderMarkdownSafe(item.text);
        }
      }
      return visible;
    });

    const selectedNodePlatform = computed(() => {
      const node = store.nodes.find((n) => n.node_id === form.value.node_id);
      return (node && node.platform) || '';
    });

    const selectedNodeEngines = computed(() => {
      const node = store.nodes.find((n) => n.node_id === form.value.node_id);
      return node && node.engines && node.engines.length ? node.engines : ['codex', 'agy'];
    });

    const selectedEngineModels = computed(() => {
      const node = store.nodes.find((n) => n.node_id === form.value.node_id);
      const map = node && node.engine_models && typeof node.engine_models === 'object' ? node.engine_models : {};
      const list = map[form.value.engine];
      return Array.isArray(list) ? list : [];
    });

    const availableReasoningEfforts = computed(() => {
      const defaults = ['low', 'medium', 'high', 'xhigh'];
      const picked = selectedEngineModels.value.find((m) => m.id === form.value.model_select);
      if (picked && Array.isArray(picked.reasoning_efforts) && picked.reasoning_efforts.length) {
        return picked.reasoning_efforts;
      }
      return defaults;
    });

    function executionModeLabel(mode) {
      return {
        agent: '🤖 Agent',
        plan: '📋 Plan',
        chat: '💬 Chat',
      }[mode || 'agent'] || '🤖 Agent';
    }

    function reasoningEffortLabel(effort) {
      return {
        '': '🧠 默认',
        low: '🧠 Low',
        medium: '🧠 Med',
        high: '🧠 High',
        xhigh: '🧠 XHigh',
      }[effort || ''] || `🧠 ${effort}`;
    }

    function reasoningEffortOptionLabel(effort) {
      return {
        low: 'Low (快速)',
        medium: 'Medium (均衡)',
        high: 'High (深度)',
        xhigh: 'XHigh (极限)',
      }[effort] || effort;
    }

    function statusLabel(st) {
      return {
        idle: '空闲',
        running: '运行中',
        waiting_approval: '待审批',
        error: '异常',
      }[st] || st;
    }

    function scrollToBottom() {
      nextTick(() => {
        if (streamEl.value) {
          streamEl.value.scrollTop = streamEl.value.scrollHeight;
        }
      });
    }

    function cancelActiveVoice() {
      const hadActive = Boolean(activeVoiceReqId || voiceState.value !== 'idle');
      activeVoiceReqId = '';
      activeVoiceBotId = '';
      activeVoiceScopeKey = '';
      activeVoiceEpoch = -1;
      voiceState.value = 'idle';
      voiceTarget.value = '';
      if (hadActive && window.AndroidPcCliVoiceChannel && typeof window.AndroidPcCliVoiceChannel.postMessage === 'function') {
        try {
          window.AndroidPcCliVoiceChannel.postMessage(JSON.stringify({ action: 'cancel' }));
        } catch (_) {}
      }
    }

    function confirmLeaveCollectModalIfNeeded() {
      if (!showCollectModal.value) return true;
      const ok = window.confirm('当前有未保存的收藏弹窗，切换会话将放弃已编辑内容，是否继续？');
      if (ok) {
        showCollectModal.value = false;
        collectModalToken += 1;
      }
      return ok;
    }

    function exitSessionScopedSelection() {
      selectFavMode.value = false;
      selectedFavKeys.value = [];
    }

    async function openBot(botId) {
      if (store.activeBotId && store.activeBotId !== botId) {
        if (!confirmLeaveCollectModalIfNeeded()) return;
      }
      const startEpoch = getCredentialEpoch();
      showSessionMenu.value = false;
      if (store.activeBotId !== botId) {
        cancelActiveVoice();
        promptInputSource.value = 'text';
        exitSessionScopedSelection();
      }
      store.activeBotId = botId;
      window.location.hash = `#bot/${botId}`;
      fetchBotFavorites(botId).catch(() => {});
      await subscribeBotOnWs(botId);
      if (getCredentialEpoch() !== startEpoch || store.activeBotId !== botId) {
        return;
      }
      try {
        const sessRes = await fetchBotSessions(botId, { limit: 50, offset: 0, append: false });
        if (getCredentialEpoch() !== startEpoch || store.activeBotId !== botId) {
          return;
        }
        const sessions = sessRes.sessions || [];
        const hasLocalChoice = Object.prototype.hasOwnProperty.call(store.activeSessionByBot, botId);
        let chosenSid = hasLocalChoice ? store.activeSessionByBot[botId] : undefined;

        // 严格优先本次 sessions 响应的 active_session_id：服务端明确为 null（如已重置/新建）时初次进入草稿态，绝不回退 sessions[0]
        if (!hasLocalChoice) {
          const srvActive = sessRes.active_session_id;
          if (srvActive) {
            chosenSid = srvActive;
          } else {
            chosenSid = null;
          }
          setLocalActiveSession(botId, chosenSid, { newDraft: chosenSid === null });
        } else if (chosenSid !== null && !sessions.some((s) => s.session_id === chosenSid)) {
          // 若本机旧选中的会话已不在列表里，按服务端 active_session_id 重置（不擅自选旧会话）
          chosenSid = sessRes.active_session_id || null;
          setLocalActiveSession(botId, chosenSid, { newDraft: chosenSid === null });
        }

        if (chosenSid) {
          await fetchSessionEventsInitial(botId, chosenSid);
          if (getCredentialEpoch() !== startEpoch || store.activeBotId !== botId) {
            return;
          }
        }
        await fetchPendingApprovals();
        if (getCredentialEpoch() === startEpoch && store.activeBotId === botId) {
          scrollToBottom();
        }
      } catch (e) {
        if (getCredentialEpoch() === startEpoch) {
          showToast(e.message || '加载会话列表失败');
        }
      }
    }

    function toggleSessionMenu(bot) {
      if (!bot) return;
      showSessionMenu.value = !showSessionMenu.value;
      if (showSessionMenu.value) {
        fetchBotSessions(bot.bot_id, { limit: 50, offset: 0, append: false }).catch(() => {});
      }
    }

    async function handleLoadMoreSessions(bot) {
      if (!bot || store.loadingSessions) return;
      const meta = store.sessionsMetaByBot[bot.bot_id];
      if (!meta || !meta.hasMore) return;
      try {
        await fetchBotSessions(bot.bot_id, {
          limit: 50,
          offset: meta.nextOffset || (store.sessionsByBot[bot.bot_id] || []).length,
          append: true,
        });
      } catch (e) {
        showToast(e.message || '加载更多会话失败');
      }
    }

    function handleStartNewSession(bot) {
      if (!bot) return;
      if (!confirmLeaveCollectModalIfNeeded()) return;
      showSessionMenu.value = false;
      exitSessionScopedSelection();
      // 同一凭证、同一 Bot 下复用未发送的本地草稿（回看历史后再返回可完整恢复文字、引用与附件）
      setLocalActiveSession(bot.bot_id, null, { newDraft: false });
      showToast('已进入新会话草稿，发送首条消息后自动创建历史记录', 2200);
    }

    async function handleSelectSession(bot, sessionId) {
      if (!bot || !sessionId) return;
      if (store.activeSessionByBot[bot.bot_id] === sessionId) {
        showSessionMenu.value = false;
        return;
      }
      if (!confirmLeaveCollectModalIfNeeded()) return;
      const startEpoch = getCredentialEpoch();
      showSessionMenu.value = false;
      exitSessionScopedSelection();
      setLocalActiveSession(bot.bot_id, sessionId);
      try {
        await fetchSessionEventsInitial(bot.bot_id, sessionId);
        if (getCredentialEpoch() === startEpoch && store.activeBotId === bot.bot_id && store.activeSessionByBot[bot.bot_id] === sessionId) {
          scrollToBottom();
        }
      } catch (e) {
        if (getCredentialEpoch() === startEpoch) {
          showToast(e.message || '加载历史会话失败');
        }
      }
    }

    async function handleLoadOlderEvents() {
      const botId = store.activeBotId;
      const sid = activeSessionId.value;
      if (!botId || !sid || store.loadingOlderEvents) return;
      const el = streamEl.value;
      const prevHeight = el ? el.scrollHeight : 0;
      const prevTop = el ? el.scrollTop : 0;
      try {
        await fetchSessionEventsOlder(botId, sid);
        await nextTick();
        if (el && store.activeBotId === botId && store.activeSessionByBot[botId] === sid) {
          el.scrollTop = prevTop + (el.scrollHeight - prevHeight);
        }
      } catch (e) {
        showToast(e.message || '加载更早历史失败');
      }
    }

    function backToList() {
      if (!confirmLeaveCollectModalIfNeeded()) return;
      showSessionMenu.value = false;
      cancelActiveVoice();
      store.activeBotId = null;
      window.location.hash = '';
      subscribeBotOnWs(null);
      fetchBots().catch(() => {});
    }

    function onSwitchBot(evt) {
      const nextId = evt.target.value;
      if (nextId) openBot(nextId);
    }

    async function openCreateDrawer() {
      showCreateDrawer.value = true;
      await fetchNodes().catch(() => {});
      const firstOnline = onlineNodes.value[0];
      if (firstOnline) {
        form.value.node_id = firstOnline.node_id;
        form.value.engine = (firstOnline.engines && firstOnline.engines[0]) || 'codex';
        form.value.cwd = '';
        form.value.model_select = '';
        form.value.model = '';
        form.value.execution_mode = 'agent';
        form.value.reasoning_effort = '';
        await loadDirs(firstOnline.node_id, '');
      }
    }

    async function loadDirs(nodeId, path) {
      if (!nodeId) return;
      dirLoading.value = true;
      try {
        dirEntries.value = await fetchNodeDirs(nodeId, path);
      } catch (e) {
        dirEntries.value = [];
        showToast(e.message);
      } finally {
        dirLoading.value = false;
      }
    }

    async function onPickDir(entry) {
      form.value.cwd = entry.path;
      if (!form.value.name) {
        form.value.name = entry.name;
      }
      await loadDirs(form.value.node_id, entry.path);
    }

    async function onNodeChange() {
      form.value.cwd = '';
      form.value.model_select = '';
      form.value.model = '';
      if (selectedNodePlatform.value === 'win32') {
        form.value.create_cwd_if_missing = false;
      }
      const engines = selectedNodeEngines.value;
      if (!engines.includes(form.value.engine)) {
        form.value.engine = engines[0] || 'codex';
      }
      await loadDirs(form.value.node_id, '');
    }

    function onEngineChange() {
      form.value.model_select = '';
      form.value.model = '';
      form.value.reasoning_effort = '';
    }

    function onModelSelectChange() {
      if (form.value.model_select !== '__custom__') {
        form.value.model = '';
      }
      if (form.value.reasoning_effort && !availableReasoningEfforts.value.includes(form.value.reasoning_effort)) {
        form.value.reasoning_effort = '';
      }
    }

    async function handleCreateBot() {
      if (!form.value.node_id || !form.value.cwd) {
        showToast('请选择在线 PC 与工作目录');
        return;
      }
      const autoName = form.value.cwd.split(/[\\/]/).filter(Boolean).pop() || 'cli-bot';
      const resolvedModel = form.value.model_select === '__custom__'
        ? form.value.model.trim()
        : form.value.model_select.trim();
      creating.value = true;
      try {
        const bot = await createBot({
          name: (form.value.name || autoName).trim(),
          node_id: form.value.node_id,
          engine: form.value.engine,
          cwd: form.value.cwd.trim(),
          approval_mode: form.value.approval_mode,
          execution_mode: form.value.execution_mode || 'agent',
          reasoning_effort: form.value.reasoning_effort || '',
          model: resolvedModel || null,
          system_prompt: (form.value.system_prompt || '').trim(),
          create_cwd_if_missing: Boolean(form.value.create_cwd_if_missing),
        });
        showCreateDrawer.value = false;
        form.value.name = '';
        form.value.model_select = '';
        form.value.model = '';
        form.value.execution_mode = 'agent';
        form.value.reasoning_effort = '';
        form.value.system_prompt = '';
        form.value.create_cwd_if_missing = false;
        showToast(`已创建 Bot: ${bot.name}`);
        await openBot(bot.bot_id);
      } catch (e) {
        showToast(e.message);
      } finally {
        creating.value = false;
      }
    }

    const pendingAttachments = computed(() => {
      const k = currentInputScopeKey.value;
      return k ? (draftAttachmentsByScope[k] || []) : [];
    });
    const attachmentInputRef = ref(null);
    let _attSeq = 0;
    const MAX_ATTACHMENT_BYTES = 2.5 * 1024 * 1024;
    const MAX_PENDING_ATTACHMENTS = 5;

    function _ensureScopeAttachments(scopeKey) {
      if (!draftAttachmentsByScope[scopeKey]) {
        draftAttachmentsByScope[scopeKey] = [];
      }
      return draftAttachmentsByScope[scopeKey];
    }

    function readFileAsBase64(file) {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => {
          const result = String(reader.result || '');
          const comma = result.indexOf(',');
          resolve(comma >= 0 ? result.slice(comma + 1) : result);
        };
        reader.onerror = () => reject(new Error('读取附件失败'));
        reader.readAsDataURL(file);
      });
    }

    async function addAttachmentFiles(files) {
      const startEpoch = getCredentialEpoch();
      const scopeKey = currentInputScopeKey.value;
      if (!scopeKey) return;
      const list = Array.from(files || []).filter(Boolean);
      if (list.length === 0) return;
      for (const file of list) {
        if (getCredentialEpoch() !== startEpoch) return;
        const bucket = _ensureScopeAttachments(scopeKey);
        if (bucket.length >= MAX_PENDING_ATTACHMENTS) {
          showToast(`单次最多附加 ${MAX_PENDING_ATTACHMENTS} 个文件`);
          break;
        }
        const mime = String(file.type || '').toLowerCase();
        const isImg = mime.startsWith('image/');
        const isAud = mime.startsWith('audio/');
        if (!isImg && !isAud) {
          showToast(`不支持的文件类型：${file.name || mime || '未知'}（仅支持图片与音频）`);
          continue;
        }
        if (file.size > MAX_ATTACHMENT_BYTES) {
          showToast(`文件过大：${file.name || '附件'} 超过 2.5 MB 限制`);
          continue;
        }
        try {
          const dataBase64 = await readFileAsBase64(file);
          // 异步读文件期间若已切换登录凭证，直接丢弃，绝不写回新凭证缓存
          if (getCredentialEpoch() !== startEpoch) {
            return;
          }
          const ext = (mime.split('/')[1] || (isImg ? 'png' : 'mp3')).replace(/[^a-z0-9]/g, '') || (isImg ? 'png' : 'mp3');
          const filename = file.name || `${isImg ? 'pasted-image' : 'pasted-audio'}-${Date.now()}.${ext}`;
          const previewUrl = isImg && typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function'
            ? URL.createObjectURL(file)
            : '';
          if (getCredentialEpoch() !== startEpoch) {
            if (previewUrl && typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
              URL.revokeObjectURL(previewUrl);
            }
            return;
          }
          _ensureScopeAttachments(scopeKey).push({
            id: `att_${++_attSeq}_${Date.now()}`,
            kind: isImg ? 'image' : 'audio',
            filename,
            mimeType: mime,
            size: file.size || 0,
            previewUrl,
            dataBase64,
          });
        } catch (e) {
          if (getCredentialEpoch() === startEpoch) {
            showToast(e.message || '读取粘贴附件失败');
          }
        }
      }
    }

    function handlePromptPaste(event) {
      const cd = event && event.clipboardData;
      if (!cd) return;
      const mediaFiles = [];
      if (cd.items && cd.items.length > 0) {
        for (const item of Array.from(cd.items)) {
          if (item.kind === 'file' && (String(item.type || '').startsWith('image/') || String(item.type || '').startsWith('audio/'))) {
            const f = item.getAsFile();
            if (f) mediaFiles.push(f);
          }
        }
      } else if (cd.files && cd.files.length > 0) {
        for (const f of Array.from(cd.files)) {
          if (String(f.type || '').startsWith('image/') || String(f.type || '').startsWith('audio/')) {
            mediaFiles.push(f);
          }
        }
      }
      if (mediaFiles.length > 0) {
        event.preventDefault();
        addAttachmentFiles(mediaFiles);
      }
    }

    function triggerAttachmentPicker() {
      if (attachmentInputRef.value) {
        attachmentInputRef.value.value = '';
        attachmentInputRef.value.click();
      }
    }

    function handleAttachmentFileSelect(event) {
      const files = event && event.target && event.target.files;
      let pending = Promise.resolve();
      if (files && files.length > 0) {
        pending = addAttachmentFiles(files);
      }
      if (event && event.target) {
        event.target.value = '';
      }
      return pending;
    }

    function removePendingAttachment(id, scopeKey = currentInputScopeKey.value) {
      if (!scopeKey || !draftAttachmentsByScope[scopeKey]) return;
      const bucket = draftAttachmentsByScope[scopeKey];
      const idx = bucket.findIndex((a) => a.id === id);
      if (idx < 0) return;
      const [removed] = bucket.splice(idx, 1);
      if (removed && removed.previewUrl && typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
        URL.revokeObjectURL(removed.previewUrl);
      }
    }

    function clearPendingAttachments(scopeKey = currentInputScopeKey.value, onlyIds = null) {
      if (!scopeKey || !draftAttachmentsByScope[scopeKey]) return;
      const bucket = draftAttachmentsByScope[scopeKey];
      const idSet = onlyIds ? new Set(onlyIds) : null;
      const kept = [];
      for (const att of bucket) {
        if (idSet && !idSet.has(att.id)) {
          kept.push(att);
        } else if (att && att.previewUrl && typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
          URL.revokeObjectURL(att.previewUrl);
        }
      }
      draftAttachmentsByScope[scopeKey] = kept;
    }

    async function handleSendPrompt() {
      const targetBotId = store.activeBotId;
      const targetBot = activeBot.value;
      const sessMeta = targetBotId ? store.sessionsMetaByBot[targetBotId] : null;
      if (sessMeta && sessMeta.failed && !sessMeta.loaded) {
        showToast('会话列表加载失败，请先刷新或重试后再发送');
        return;
      }
      if (!targetBotId || !Object.prototype.hasOwnProperty.call(store.activeSessionByBot, targetBotId)) {
        showToast('正在初始化会话状态，请稍候再发送');
        return;
      }
      const targetSessionId = store.activeSessionByBot[targetBotId];
      const snapScopeKey = currentInputScopeKey.value;
      const snapViewSeq = getBotViewSeq(targetBotId);
      const snapDraftKey = store.draftKeyByBot[targetBotId] || '';
      const rawText = snapScopeKey ? (draftTextByScope[snapScopeKey] || '') : '';
      const text = rawText.trim();
      const attachmentsToSend = snapScopeKey ? (draftAttachmentsByScope[snapScopeKey] || []).slice() : [];
      const sentAttIds = attachmentsToSend.map((a) => a.id);

      if ((!text && attachmentsToSend.length === 0) || !targetBotId || sending.value || updatingApprovalMode.value) {
        if (updatingApprovalMode.value) {
          showToast('正在切换审批模式，请稍候再发送');
        }
        return;
      }
      if (targetBot && (targetBot.status === 'running' || targetBot.status === 'waiting_approval')) {
        showToast('当前 Bot 有运行中的回合，请待结束或中止后再发送');
        return;
      }
      if (activeSessionObj.value && activeSessionObj.value.read_only) {
        showToast('早期历史记录为只读归档，请点「＋ 新会话」继续对话');
        return;
      }
      sending.value = true;
      const src = promptInputSource.value === 'voice' ? 'voice' : 'text';
      try {
        let finalPrompt = text;
        if (attachmentsToSend.length > 0) {
          const uploadedLines = [];
          for (const att of attachmentsToSend) {
            if (store.activeBotId !== targetBotId || getBotViewSeq(targetBotId) !== snapViewSeq) {
              throw new Error('已切换会话，已取消本次发送');
            }
            const up = await uploadBotAttachment(targetBotId, {
              filename: att.filename,
              mimeType: att.mimeType,
              dataBase64: att.dataBase64,
            });
            if (!up || !up.success || !up.path) {
              throw new Error((up && up.error) || `附件 ${att.filename} 上传失败`);
            }
            if (att.kind === 'image') {
              uploadedLines.push(`【附带图片：${att.filename}】本地路径：${up.path}（请直接读取并分析该图片）`);
            } else {
              uploadedLines.push(`【附带音频：${att.filename}】本地路径：${up.path}（请读取或转写该音频内容）`);
            }
          }
          finalPrompt = finalPrompt
            ? `${finalPrompt}\n\n${uploadedLines.join('\n')}`
            : uploadedLines.join('\n');
        }
        const noteMatches = Array.from(text.matchAll(/\[\[kb:note:(\d+)(?:\|[^\]]*)?\]\]/g));
        if (noteMatches.length > 0) {
          const uniqueIds = Array.from(new Set(noteMatches.map((m) => Number(m[1]))));
          const verifiedById = {};
          for (const nid of uniqueIds) {
            const res = await fetchNoteForQuote(nid);
            if (!res || !res.success || !res.note) {
              throw new Error((res && res.error) || `笔记 #${nid} 当前不可引用，已阻止发送`);
            }
            verifiedById[nid] = res.note;
          }
          finalPrompt = finalPrompt.replace(/\[\[kb:note:(\d+)(?:\|[^\]]*)?\]\]/g, (_all, idStr) => {
            const n = verifiedById[Number(idStr)];
            if (!n) return '';
            const meta = [n.folder_path, n.url].filter(Boolean).join(' · ');
            return `【引用笔记：${n.title}】${meta ? `（出处：${meta}）` : ''}\n${n.content || ''}`;
          });
        }
        const ebookMatches = Array.from(finalPrompt.matchAll(/\[\[kb:ebook:([A-Za-z0-9_.-]+)(?:\|[^\]]*)?\]\]/g));
        if (ebookMatches.length > 0) {
          const uniqueIds = Array.from(new Set(ebookMatches.map((m) => m[1])));
          const verifiedById = {};
          for (const bid of uniqueIds) {
            const res = await fetchEbookForQuote(bid);
            if (!res || !res.success || !res.book) {
              throw new Error((res && res.error) || `书目 ${bid} 当前不可引用，已阻止发送`);
            }
            verifiedById[bid] = res.book;
          }
          finalPrompt = finalPrompt.replace(/\[\[kb:ebook:([A-Za-z0-9_.-]+)(?:\|[^\]]*)?\]\]/g, (_all, bid) => {
            const b = verifiedById[bid];
            if (!b) return '';
            const meta = [b.author, b.translator, b.publisher, b.tier && `${b.tier} 档`].filter(Boolean).join(' · ');
            return `【引用电子书：${b.title}】${meta ? `（${meta}）` : ''} book_id=${b.book_id}`;
          });
        }
        if (store.activeBotId !== targetBotId || getBotViewSeq(targetBotId) !== snapViewSeq) {
          throw new Error('已切换会话，已取消本次发送');
        }
        const startEpoch = getCredentialEpoch();
        await sendTurn(targetBotId, finalPrompt, src, targetSessionId, {
          expectedViewSeq: snapViewSeq,
          expectedDraftKey: snapDraftKey,
        });
        if (getCredentialEpoch() !== startEpoch) {
          return;
        }
        fetchBotSessions(targetBotId, { limit: 50, offset: 0, append: false }).catch(() => {});
        lastTurnSentAt = Date.now();
        // 核对发送快照后仅清理来源 scope 中已发送的草稿与附件，绝不误清用户切走后的新输入
        if (snapScopeKey && (draftTextByScope[snapScopeKey] || '') === rawText) {
          draftTextByScope[snapScopeKey] = '';
        }
        if (snapScopeKey && sentAttIds.length > 0) {
          clearPendingAttachments(snapScopeKey, sentAttIds);
        }
        // 草稿首发成功后轮换草稿键；若发送途中用户在原草稿又输入了新内容，迁移到新草稿键保留
        if (targetSessionId === null) {
          const leftoverText = snapScopeKey ? (draftTextByScope[snapScopeKey] || '') : '';
          const leftoverAtts = snapScopeKey ? (draftAttachmentsByScope[snapScopeKey] || []).slice() : [];
          if (snapScopeKey) {
            delete draftTextByScope[snapScopeKey];
            delete draftAttachmentsByScope[snapScopeKey];
          }
          const nextDraftKey = ensureBotDraftKey(targetBotId, { forceNew: true });
          const nextDraftScope = `e${startEpoch}::${targetBotId}::${nextDraftKey}`;
          if (leftoverText) draftTextByScope[nextDraftScope] = leftoverText;
          if (leftoverAtts.length) draftAttachmentsByScope[nextDraftScope] = leftoverAtts;
        }
        if (currentInputScopeKey.value === snapScopeKey) {
          promptInputSource.value = 'text';
        }
        if (store.activeBotId === targetBotId) {
          scrollToBottom();
        }
      } catch (e) {
        showToast(e.message || '发送失败');
      } finally {
        sending.value = false;
      }
    }

    function handleVoiceToggle(target) {
      if (!window.AndroidPcCliVoiceChannel || typeof window.AndroidPcCliVoiceChannel.postMessage !== 'function') {
        showToast('请在 Lite Agent Android App 中使用离线语音');
        return;
      }
      const safeTarget = target === 'manager' ? 'manager' : 'prompt';
      if (voiceState.value === 'recording' && activeVoiceReqId) {
        window.AndroidPcCliVoiceChannel.postMessage(JSON.stringify({
          action: 'toggle',
          reqId: activeVoiceReqId,
          target: voiceTarget.value || safeTarget,
          botId: activeVoiceBotId,
        }));
        return;
      }
      const nextReqId = `v_${++voiceReqSeq}_${Date.now()}`;
      const boundBotId = safeTarget === 'prompt' ? String(store.activeBotId || '') : '';
      activeVoiceReqId = nextReqId;
      activeVoiceBotId = boundBotId;
      activeVoiceScopeKey = safeTarget === 'prompt' ? currentInputScopeKey.value : '';
      activeVoiceEpoch = getCredentialEpoch();
      window.AndroidPcCliVoiceChannel.postMessage(JSON.stringify({
        action: 'toggle',
        reqId: nextReqId,
        target: safeTarget,
        botId: boundBotId,
      }));
    }

    window.__onPcCliVoiceState = (reqId, state, target, message) => {
      if (reqId && activeVoiceReqId && reqId !== activeVoiceReqId) {
        return;
      }
      voiceState.value = state || 'idle';
      voiceTarget.value = state === 'idle' ? '' : (target || '');
      if (state === 'idle') {
        activeVoiceReqId = '';
        activeVoiceBotId = '';
        activeVoiceScopeKey = '';
        activeVoiceEpoch = -1;
      }
      if (message) {
        showToast(message, state === 'recording' ? 2200 : 3200);
      }
    };

    window.__onPcCliVoiceResult = (reqId, target, botId, text, meta) => {
      if (!reqId || reqId !== activeVoiceReqId) {
        return;
      }
      if (activeVoiceEpoch !== getCredentialEpoch()) {
        return;
      }
      if (target === 'prompt' && (String(botId || '') !== String(store.activeBotId || '') || activeVoiceScopeKey !== currentInputScopeKey.value)) {
        return;
      }
      const clean = String(text || '').trim();
      if (!clean) return;
      if (target === 'manager') {
        managerInput.value = managerInput.value.trim() ? `${managerInput.value.trim()} ${clean}` : clean;
      } else {
        promptInput.value = promptInput.value.trim() ? `${promptInput.value.trim()} ${clean}` : clean;
        promptInputSource.value = 'voice';
      }
      showToast(meta ? `识别完成 (${meta})` : '离线语音识别完成', 3500);
    };

    const cancelling = ref(false);
    let lastTurnSentAt = 0;
    const isActiveBotBusy = computed(() => Boolean(
      activeBot.value && (activeBot.value.status === 'running' || activeBot.value.status === 'waiting_approval')
    ));

    async function handleCancel() {
      if (!store.activeBotId || cancelling.value) return;
      // 防止刚点「发送」后手抖双击立即把刚发出的回合停掉
      if (Date.now() - lastTurnSentAt < 400) return;
      const bot = activeBot.value;
      const expectedTurnId = bot ? String(bot.running_turn_id || '').trim() : '';
      const runningSid = bot ? String(bot.running_session_id || '').trim() : '';
      if (!canCancelCurrentSession.value || !expectedTurnId || !runningSid || activeSessionId.value !== runningSid) {
        fetchBots().catch(() => {});
        showToast('运行回合信息尚未同步，正在刷新状态，请稍后再试');
        return;
      }
      cancelling.value = true;
      try {
        const res = await cancelTurn(store.activeBotId, expectedTurnId);
        showToast(res.forced ? '节点离线，已强制重置状态' : '已下发中止指令');
      } catch (e) {
        showToast(e.message);
      } finally {
        cancelling.value = false;
      }
    }

    async function handleApproval(approvalId, decision) {
      try {
        const res = await submitApproval(approvalId, decision, 'button');
        const atype = res.approval && res.approval.approval_type;
        if (res.cancel_state === 'cancel_requested') {
          showToast('已请求中止，等待 PC 确认');
        } else if (res.cancel_state === 'hub_marked_cancelled') {
          showToast('Hub 已标记中止，PC 尚未确认');
        } else if (atype === 'bot_delete') {
          showToast(res.executed ? '已确认删除 Bot' : '已拒绝删除 Bot');
        } else if (atype === 'turn_cancel') {
          showToast('已拒绝中止请求');
        } else {
          showToast(res.delivered ? `守护进程已接收审批: ${decision}` : `审批已提交: ${decision}`);
        }
        if (store.activeTab === 'dashboard') {
          fetchStats().catch(() => {});
        }
        fetchBots().catch(() => {});
      } catch (e) {
        showToast(e.message);
        fetchPendingApprovals(store.activeBotId).catch(() => {});
      }
    }

    async function switchTab(tab) {
      if (store.activeTab !== tab) {
        cancelActiveVoice();
      }
      store.activeTab = tab;
      if (tab === 'dashboard') {
        await fetchStats().catch((e) => showToast(e.message));
      } else if (tab === 'manager') {
        await fetchModels().catch(() => {});
      } else {
        await refreshAll();
      }
    }

    async function handleSendManager() {
      const text = managerInput.value.trim();
      if (!text || managerSending.value) return;
      // 先采集已有历史再把本次输入推入 UI，并过滤掉发送失败的旧消息避免污染上下文
      const priorHistory = store.managerMessages
        .filter((m) => (m.role === 'user' || m.role === 'assistant') && !m.failed)
        .slice(-12)
        .map((m) => ({ role: m.role, content: m.text || '' }));
      const userEntry = { key: `u-${Date.now()}`, role: 'user', text, failed: false };
      store.managerMessages.push(userEntry);
      managerInput.value = '';
      managerSending.value = true;
      nextTick(() => {
        if (managerStreamEl.value) managerStreamEl.value.scrollTop = managerStreamEl.value.scrollHeight;
      });
      try {
        const res = await sendManagerChat(text, store.selectedManagerModel, priorHistory);
        store.managerMessages.push({
          key: `a-${Date.now()}`,
          role: 'assistant',
          text: res.reply || '',
          html: renderMarkdownSafe(res.reply || ''),
          model: res.model || '',
          toolTrace: res.tool_trace || [],
          approvals: res.created_approvals || [],
        });
        if (res.created_approvals && res.created_approvals.length) {
          await fetchPendingApprovals().catch(() => {});
        }
        await fetchBots().catch(() => {});
      } catch (e) {
        userEntry.failed = true;
        store.managerMessages.push({
          key: `e-${Date.now()}`,
          role: 'error',
          text: e.message || '总管调用失败',
        });
      } finally {
        managerSending.value = false;
        nextTick(() => {
          if (managerStreamEl.value) managerStreamEl.value.scrollTop = managerStreamEl.value.scrollHeight;
        });
      }
    }

    async function handleToggleApprovalMode(bot) {
      if (!bot || updatingApprovalMode.value || sending.value) return;
      if (bot.status === 'running' || bot.status === 'waiting_approval') {
        showToast('当前回合运行中，请待结束或中止后再切换审批模式');
        return;
      }
      const nextMode = bot.approval_mode === 'ask' ? 'auto' : 'ask';
      updatingApprovalMode.value = true;
      try {
        await updateBot(bot.bot_id, { approval_mode: nextMode });
        showToast(nextMode === 'ask' ? '已切换为需审批 (ask)' : '已切换为自动 (auto)');
      } catch (e) {
        showToast(e.message || '切换审批模式失败');
      } finally {
        updatingApprovalMode.value = false;
      }
    }

    async function handleCycleExecutionMode(bot) {
      if (!bot || updatingApprovalMode.value || sending.value) return;
      if (bot.status === 'running' || bot.status === 'waiting_approval') {
        showToast('当前回合运行中，请待结束或中止后再切换工作模式');
        return;
      }
      const order = ['agent', 'plan', 'chat'];
      const idx = order.indexOf(bot.execution_mode || 'agent');
      const nextMode = order[(idx + 1) % order.length];
      updatingApprovalMode.value = true;
      try {
        await updateBot(bot.bot_id, { execution_mode: nextMode });
        showToast(`已切换工作模式: ${executionModeLabel(nextMode)}`);
      } catch (e) {
        showToast(e.message || '切换工作模式失败');
      } finally {
        updatingApprovalMode.value = false;
      }
    }

    async function handleCycleReasoningEffort(bot) {
      if (!bot || updatingApprovalMode.value || sending.value) return;
      if (bot.status === 'running' || bot.status === 'waiting_approval') {
        showToast('当前回合运行中，请待结束或中止后再切换思考深度');
        return;
      }
      const order = ['', 'low', 'medium', 'high', 'xhigh'];
      const idx = order.indexOf(bot.reasoning_effort || '');
      const nextEffort = order[(idx + 1) % order.length];
      updatingApprovalMode.value = true;
      try {
        await updateBot(bot.bot_id, { reasoning_effort: nextEffort });
        showToast(`已切换思考深度: ${reasoningEffortLabel(nextEffort)}`);
      } catch (e) {
        showToast(e.message || '切换思考深度失败');
      } finally {
        updatingApprovalMode.value = false;
      }
    }

    async function handleResetSession(bot) {
      if (!bot || updatingApprovalMode.value || sending.value) return;
      if (bot.status === 'running' || bot.status === 'waiting_approval') {
        showToast('当前回合运行中，请待结束或中止后再开启新会话');
        return;
      }
      if (!window.confirm(`确认重置 "${bot.name}" 的上下文并开启新会话？（保留 Bot 配置与历史展示记录）`)) return;
      updatingApprovalMode.value = true;
      try {
        await updateBot(bot.bot_id, { reset_session: true });
        showToast('已开启新会话，下一条指令将使用全新上下文');
      } catch (e) {
        showToast(e.message || '开启新会话失败');
      } finally {
        updatingApprovalMode.value = false;
      }
    }

    function openPromptModal(bot) {
      if (!bot) return;
      if (bot.status === 'running' || bot.status === 'waiting_approval') {
        showToast('当前回合运行中，请待结束或中止后再编辑角色指令');
        return;
      }
      promptEditBotId.value = bot.bot_id;
      promptEditBotName.value = bot.name || bot.bot_id;
      promptEditText.value = bot.system_prompt || '';
      promptEditHasSession.value = Boolean(bot.native_session_id);
      promptEditResetSession.value = false;
      showPromptModal.value = true;
    }

    function applyEditInstructionTemplate(key) {
      const tpl = instructionTemplates.find((t) => t.key === key);
      if (!tpl) return;
      const cur = (promptEditText.value || '').trim();
      if (!cur) {
        promptEditText.value = tpl.content;
      } else if (!cur.includes(tpl.content)) {
        promptEditText.value = `${cur}\n\n${tpl.content}`;
      }
    }

    async function handleSaveSystemPrompt() {
      const targetId = promptEditBotId.value;
      if (!targetId || savingPrompt.value) return;
      const liveBot = store.bots.find((b) => b.bot_id === targetId);
      if (liveBot && (liveBot.status === 'running' || liveBot.status === 'waiting_approval')) {
        showToast('当前回合运行中，请待结束或中止后再保存');
        return;
      }
      savingPrompt.value = true;
      updatingApprovalMode.value = true;
      try {
        const nextPrompt = (promptEditText.value || '').trim();
        const doReset = Boolean(promptEditHasSession.value && promptEditResetSession.value);
        const payload = { system_prompt: nextPrompt };
        if (doReset) {
          payload.reset_session = true;
        }
        await updateBot(targetId, payload);
        showPromptModal.value = false;
        if (doReset) {
          exitSessionScopedSelection();
          setLocalActiveSession(targetId, null, { newDraft: false });
          showToast('已保存角色指令并开启新会话（下一条消息立即生效）');
        } else if (promptEditHasSession.value && nextPrompt) {
          showToast('已保存角色指令（将在下次开启「新会话」时注入）');
        } else {
          showToast(nextPrompt ? '已保存角色指令' : '已清空角色指令');
        }
      } catch (e) {
        showToast(e.message || '保存角色指令失败');
      } finally {
        savingPrompt.value = false;
        updatingApprovalMode.value = false;
      }
    }

    async function handleDeleteBot(bot) {
      if (!window.confirm(`确认删除 Bot "${bot.name}" 及其全部历史会话与日志？（已保存的独立知识库收藏将保留）`)) return;
      try {
        await deleteBot(bot.bot_id);
        showToast(`已删除 ${bot.name}`);
        if (isDesktop.value && !store.activeBotId && filteredBots.value.length) {
          await openBot(filteredBots.value[0].bot_id);
        }
      } catch (e) {
        showToast(e.message);
      }
    }

    async function selectDesktopBot(botId) {
      store.activeTab = 'bots';
      if (botId) {
        await openBot(botId);
      }
    }

    function copyBotId(botId) {
      if (!botId) return;
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        navigator.clipboard.writeText(botId).then(
          () => showToast(`已复制 Bot ID: ${botId}`),
          () => showToast(`Bot ID: ${botId}`)
        );
      } else {
        showToast(`Bot ID: ${botId}`);
      }
    }

    function _copyTextWithFallback(text) {
      const content = String(text || '');
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        return navigator.clipboard.writeText(content).then(
          () => true,
          () => _execCopyFallback(content)
        );
      }
      return Promise.resolve(_execCopyFallback(content));
    }

    function _execCopyFallback(content) {
      try {
        const ta = document.createElement('textarea');
        ta.value = content;
        ta.setAttribute('readonly', 'readonly');
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        ta.style.pointerEvents = 'none';
        document.body.appendChild(ta);
        ta.select();
        const ok = document.execCommand && document.execCommand('copy');
        document.body.removeChild(ta);
        return Boolean(ok);
      } catch (_) {
        return false;
      }
    }

    async function copyMessageMarkdown(item) {
      const raw = String((item && item.rawText) || '');
      if (!raw) {
        showToast('无可复制内容');
        return;
      }
      const ok = await _copyTextWithFallback(raw);
      showToast(ok ? '已复制 Markdown 原文' : '复制失败，请手动长按选择');
    }

    function downloadMessageMarkdown(item) {
      const raw = String((item && item.rawText) || '');
      if (!raw) {
        showToast('无可导出内容');
        return;
      }
      const botName = (activeBot.value && activeBot.value.name) || store.activeBotId || 'bot';
      const filename = buildMarkdownFilename(botName, (item && item.createdAt) || Date.now());
      if (
        typeof window !== 'undefined' &&
        window.AndroidPcCliVoiceChannel &&
        typeof window.AndroidPcCliVoiceChannel.postMessage === 'function'
      ) {
        try {
          window.AndroidPcCliVoiceChannel.postMessage(
            JSON.stringify({
              action: 'saveTextFile',
              filename,
              content: raw,
              mimeType: 'text/markdown',
            })
          );
          showToast(`正在保存到下载目录: ${filename}`);
          return;
        } catch (_) {}
      }
      try {
        const blob = new Blob([raw], { type: 'text/markdown;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        a.style.display = 'none';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(() => {
          try { URL.revokeObjectURL(url); } catch (_) {}
        }, 10000);
        showToast(`已导出 ${filename}`);
      } catch (e) {
        showToast(`导出失败: ${e.message || e}`);
      }
    }

    const downloadingFilePaths = new Set();

    async function handleDownloadBotFile(filePath, triggerEl = null) {
      const cleanPath = String(filePath || '').trim();
      const botId = store.activeBotId;
      if (!cleanPath || !botId) return;
      if (downloadingFilePaths.has(cleanPath)) return;
      downloadingFilePaths.add(cleanPath);
      if (triggerEl && triggerEl.classList) triggerEl.classList.add('is-loading');
      try {
        showToast('正在从 PC 节点生成下载链接...', 2000);
        const data = await requestBotFileDownload(botId, cleanPath);
        if (!data || !data.download_url) {
          throw new Error((data && data.error) || '生成下载链接失败');
        }
        const a = document.createElement('a');
        a.href = data.download_url;
        a.download = data.filename || '';
        a.rel = 'noopener noreferrer';
        a.style.display = 'none';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        showToast(`开始下载 ${data.filename || '附件'}（链接 5 分钟内有效）`, 3000);
      } catch (e) {
        showToast(`下载失败: ${e.message || e}`, 3500);
      } finally {
        downloadingFilePaths.delete(cleanPath);
        if (triggerEl && triggerEl.classList) triggerEl.classList.remove('is-loading');
      }
    }

    function handleStreamClick(event) {
      const target = event && event.target && typeof event.target.closest === 'function'
        ? event.target.closest('.md-file-download[data-file-path]')
        : null;
      if (!target) return;
      event.preventDefault();
      const filePath = target.getAttribute('data-file-path') || '';
      if (filePath) {
        handleDownloadBotFile(filePath, target);
      }
    }

    async function loadWebAuthCapabilities() {
      if (hasNativeVoice.value || typeof fetch !== 'function') return;
      try {
        const resp = await fetch('/agent/api/v1/auth/passkey/status', { cache: 'no-store' });
        if (!resp || !resp.ok) return;
        const d = await resp.json().catch(() => ({}));
        const pkEnabled = Boolean(d && d.enabled === true && (!d.mode || d.mode === 'full'));
        const pwdEnabled = !d || d.password_login_enabled !== false;
        passkeyLoginEnabled.value = pkEnabled;
        passwordLoginEnabled.value = pwdEnabled;
        if (!pwdEnabled && authMode.value === 'password') {
          authMode.value = pkEnabled ? 'passkey' : 'token';
        }
      } catch (_) {}
    }

    function handlePasskeyLogin() {
      if (typeof window === 'undefined') return;
      let targetWin = window;
      try {
        if (window.top && window.top.location) {
          targetWin = window.top;
        }
      } catch (_) {}
      targetWin.location.assign('/login.html');
    }

    function handleSaveToken() {
      loginAttemptSeq += 1;
      loggingIn.value = false;
      loginError.value = '';
      awaitingInitialCredential = false;
      if (window.location.hash.startsWith('#bot/')) {
        window.location.hash = '';
      }
      saveToken(tokenInput.value, { source: 'manual', userInitiated: true });
      showTokenModal.value = false;
      connectWs();
      refreshAll();
    }

    async function handlePasswordLogin() {
      const username = loginUsername.value.trim();
      const password = loginPassword.value.trim();
      if (!username || !password || loggingIn.value) return;
      const attemptId = ++loginAttemptSeq;
      const startEpoch = getCredentialEpoch();
      loginError.value = '';
      loggingIn.value = true;
      try {
        const resp = await fetch('/agent/api/v1/auth', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            username,
            password,
            device_name: isDesktop.value ? 'web-pc-bots' : 'mobile-pwa',
            remember_me: true,
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (attemptId !== loginAttemptSeq || getCredentialEpoch() !== startEpoch) {
          return;
        }
        const tok = data.session_token || data.access_token || '';
        if (!resp.ok || !data.success || !tok) {
          loginError.value = data.error || '账号或密码错误';
          return;
        }
        if (window.location.hash.startsWith('#bot/')) {
          window.location.hash = '';
        }
        awaitingInitialCredential = false;
        saveToken(tok, {
          source: 'session',
          refreshToken: data.refresh_token || '',
          expiresAt: data.access_token_expires_at || data.expires_at || '',
          userInitiated: true,
        });
        loginPassword.value = '';
        showTokenModal.value = false;
        showToast('登录成功，正在连接...');
        connectWs();
        await refreshAll();
      } catch (e) {
        if (attemptId === loginAttemptSeq && getCredentialEpoch() === startEpoch) {
          loginError.value = (e && e.message) || '网络错误，请稍后重试';
        }
      } finally {
        if (attemptId === loginAttemptSeq) {
          loggingIn.value = false;
        }
      }
    }

    async function refreshAll() {
      try {
        await Promise.all([fetchNodes(), fetchBots(), fetchPendingApprovals(), fetchModels().catch(() => {})]);
      } catch (e) {
        showToast(e.message);
      }
    }

    function isMessageCollected(item) {
      return Boolean(item && item.sourceKey && store.collectedSourceKeys.includes(item.sourceKey));
    }

    function toggleSelectFavMode() {
      selectFavMode.value = !selectFavMode.value;
      if (!selectFavMode.value) {
        selectedFavKeys.value = [];
      }
    }

    function isSelectedFav(item) {
      return Boolean(item && item.sourceKey && selectedFavKeys.value.includes(item.sourceKey));
    }

    function toggleSelectFavItem(item) {
      if (!item || !item.sourceKey) return;
      const idx = selectedFavKeys.value.indexOf(item.sourceKey);
      if (idx >= 0) {
        selectedFavKeys.value.splice(idx, 1);
      } else {
        selectedFavKeys.value.push(item.sourceKey);
      }
    }

    function _buildDefaultCollectTitle(items) {
      for (const it of items) {
        const txt = String(it.text || '').trim();
        if (txt) {
          const first = txt.split(/\r?\n/)[0].replace(/^[#*\-\s>]+/, '').trim();
          if (first) return first.slice(0, 60);
        }
      }
      return (activeBot.value && activeBot.value.name) ? `${activeBot.value.name} 收藏` : 'PC Bot 收藏';
    }

    async function _openCollectModalWithItems(items, overrideContent = '') {
      if (!activeBot.value || !items.length) return;
      const myToken = ++collectModalToken;
      const snapBotId = activeBot.value.bot_id;
      collectItems.value = items;
      collectTitle.value = _buildDefaultCollectTitle(items);
      if (overrideContent) {
        collectContent.value = overrideContent;
      } else {
        collectContent.value = items
          .map((it) => (it.role === 'user' ? `**用户提问：**\n${it.text}` : it.text))
          .join('\n\n');
      }
      collectTags.value = '';
      collectNote.value = '';
      collectMode.value = 'new';
      collectTargetId.value = '';
      showCollectModal.value = true;
      try {
        const list = await fetchBotFavorites(snapBotId);
        if (myToken === collectModalToken && showCollectModal.value && list.length && !collectTargetId.value) {
          collectTargetId.value = list[0].id;
        }
      } catch (_) {}
    }

    async function openCollectForSingle(item) {
      if (!item || !activeBot.value) return;
      let selectedExcerpt = '';
      try {
        const sel = window.getSelection ? window.getSelection().toString().trim() : '';
        if (sel && sel.length >= 6 && item.rawText && item.rawText.includes(sel)) {
          selectedExcerpt = sel;
        }
      } catch (_) {}
      const payloadItem = {
        source_key: item.sourceKey,
        turn_id: item.turnId || '',
        seq_id: item.seqId || 0,
        role: item.kind === 'user' ? 'user' : 'assistant',
        text: selectedExcerpt || item.rawText || '',
      };
      await _openCollectModalWithItems([payloadItem], selectedExcerpt);
    }

    async function openCollectForSelected() {
      if (!activeBot.value || !selectedFavKeys.value.length) return;
      const pickedSet = new Set(selectedFavKeys.value);
      const ordered = activeTimeline.value
        .filter((it) => (it.kind === 'user' || it.kind === 'assistant') && pickedSet.has(it.sourceKey))
        .map((it) => ({
          source_key: it.sourceKey,
          turn_id: it.turnId || '',
          seq_id: it.seqId || 0,
          role: it.kind === 'user' ? 'user' : 'assistant',
          text: it.rawText || '',
        }));
      if (!ordered.length) {
        showToast('请先勾选至少一条提问或回复');
        return;
      }
      await _openCollectModalWithItems(ordered);
    }

    async function handleSaveFavorite() {
      if (!activeBot.value || savingFavorite.value) return;
      const content = collectContent.value.trim();
      if (!content) {
        showToast('收藏正文不能为空');
        return;
      }
      if (collectMode.value === 'append' && !collectTargetId.value) {
        showToast('请选择要追加的已有收藏');
        return;
      }
      // 固定本次保存的来源、目标和弹窗代数，异步返回不得污染切换后的新会话选择或覆盖新弹窗
      const snapToken = collectModalToken;
      const snapBot = {
        bot_id: activeBot.value.bot_id,
        name: activeBot.value.name || '',
        node_id: activeBot.value.node_id || '',
        cwd: activeBot.value.cwd || '',
      };
      const snapSessionId = activeSessionId.value;
      const snapItems = collectItems.value.slice();
      const snapTitle = collectTitle.value.trim();
      const snapTags = collectTags.value.trim();
      const snapNote = collectNote.value.trim();
      const snapAppendToId = collectMode.value === 'append' ? collectTargetId.value : '';

      savingFavorite.value = true;
      try {
        const res = await saveFavorite({
          bot_id: snapBot.bot_id,
          bot_name: snapBot.name,
          node_id: snapBot.node_id,
          cwd: snapBot.cwd,
          title: snapTitle,
          content,
          tags: snapTags,
          note: snapNote,
          items: snapItems,
          append_to_id: snapAppendToId,
        });
        if (snapToken === collectModalToken) {
          showCollectModal.value = false;
          if (store.activeBotId === snapBot.bot_id && activeSessionId.value === snapSessionId) {
            selectFavMode.value = false;
            selectedFavKeys.value = [];
          }
        }
        await fetchBotFavorites(snapBot.bot_id).catch(() => {});
        if (showFavoritesDrawer.value) {
          await handleSearchFavorites();
        }
        if (res.deduplicated) {
          showToast('该条内容已在收藏中，未重复创建');
        } else if (res.appended) {
          showToast(res.meili_synced ? '已增量追加到收藏并同步索引' : '已追加到收藏（本地库已保存）');
        } else {
          showToast(res.meili_synced ? '已收藏到知识库并同步索引' : '已收藏到知识库（本地库已保存）');
        }
      } catch (e) {
        showToast(e.message);
      } finally {
        savingFavorite.value = false;
      }
    }

    async function openFavoritesDrawer() {
      showFavoritesDrawer.value = true;
      if (kbDrawerTab.value === 'notes') {
        await handleSearchNotes();
      } else if (kbDrawerTab.value === 'ebooks') {
        await handleSearchEbooks();
      } else {
        await handleSearchFavorites();
      }
    }

    const kbDrawerTab = ref('favorites'); // favorites | notes | ebooks
    const noteSearchQuery = ref('');
    const noteSearchError = ref('');
    const ebookSearchQuery = ref('');
    const ebookSearchError = ref('');

    async function handleSearchNotes() {
      noteSearchError.value = '';
      try {
        const res = await searchNotes({ q: noteSearchQuery.value.trim(), limit: 25, purpose: 'search' });
        if (res && res.error) {
          noteSearchError.value = String(res.error);
        }
      } catch (e) {
        noteSearchError.value = e.message || '检索私有笔记失败';
        showToast(noteSearchError.value);
      }
    }

    async function handleToggleNoteNoQuote(note) {
      if (!note || !note.note_id) return;
      const nextVal = !note.exclude_from_quote;
      try {
        await updateNoteRules(note.note_id, { exclude_from_quote: nextVal });
        note.exclude_from_quote = nextVal;
        showToast(nextVal ? '已设为「排除引用」（本人仍可检索）' : '已恢复允许引用');
      } catch (e) {
        showToast(e.message || '更新规则失败');
      }
    }

    async function handleExcludeNoteFromIndex(note) {
      if (!note || !note.note_id) return;
      if (!window.confirm(`确认将「${note.title}」设为排除索引？将立即从 Meilisearch 移除且不再返回。`)) return;
      try {
        await updateNoteRules(note.note_id, { exclude_from_index: true });
        store.notes = store.notes.filter((n) => n.note_id !== note.note_id);
        showToast('已排除索引并从检索中移除');
      } catch (e) {
        showToast(e.message || '排除索引失败');
      }
    }

    async function quoteNoteToInput(note) {
      if (!note || !note.note_id) return;
      try {
        const res = await fetchNoteForQuote(note.note_id);
        if (!res || !res.success || !res.note) {
          showToast((res && res.error) || '该笔记当前不可引用');
          return;
        }
        const live = res.note;
        const safeTitle = String(live.title || `Note #${live.note_id}`).replace(/[\[\]|]/g, ' ').slice(0, 60);
        const token = `[[kb:note:${live.note_id}|${safeTitle}]]`;
        promptInput.value = promptInput.value.trim()
          ? `${promptInput.value.trim()}\n\n${token}\n`
          : `${token}\n`;
        showFavoritesDrawer.value = false;
        showToast('已插入笔记引用标记（发送前将再次核验权限并展开正文）');
      } catch (e) {
        showToast(e.message || '该笔记已锁定或排除引用，无法引用');
      }
    }

    async function handleSearchEbooks() {
      ebookSearchError.value = '';
      try {
        const res = await searchEbooks({ q: ebookSearchQuery.value.trim(), limit: 20 });
        if (res && !res.success) {
          ebookSearchError.value = String(res.error || '电子书检索失败');
        }
      } catch (e) {
        ebookSearchError.value = e.message || '检索电子书失败';
        showToast(ebookSearchError.value);
      }
    }

    async function quoteEbookToInput(book) {
      if (!book || !book.book_id) return;
      try {
        const res = await fetchEbookForQuote(book.book_id);
        if (!res || !res.success || !res.book) {
          showToast((res && res.error) || '该书目当前不可引用');
          return;
        }
        const live = res.book;
        // 只插入引用标记：发送前 handleSendPrompt 会回源展开成完整书目行，
        // 这里再插一行书名会与展开结果重复。
        const token = `[[kb:ebook:${live.book_id}|${String(live.title || '电子书').replace(/[\[\]|]/g, ' ').slice(0, 60)}]]`;
        promptInput.value = promptInput.value.trim()
          ? `${promptInput.value.trim()}\n\n${token}\n`
          : `${token}\n`;
        showFavoritesDrawer.value = false;
        showToast('已插入电子书引用标记（发送前将再次核验）');
      } catch (e) {
        showToast(e.message || '引用电子书失败');
      }
    }

    async function handleSearchFavorites() {
      try {
        const targetBotId = favScope.value === 'current_bot' && store.activeBotId ? store.activeBotId : '';
        const res = await fetchFavorites({ q: favSearchQuery.value.trim(), botId: targetBotId, limit: 40 });
        favSearchEngine.value = res.engine || '';
      } catch (e) {
        showToast(e.message);
      }
    }

    function isFavoriteBotAlive(fav) {
      return Boolean(fav && fav.bot_id && store.bots.some((b) => b.bot_id === fav.bot_id));
    }

    function quoteFavoriteToInput(fav) {
      if (!fav) return;
      const meta = [fav.bot_name || fav.bot_id, fav.cwd].filter(Boolean).join(' · ');
      const quoteBlock = `【引用收藏：${fav.title}】${meta ? `（出处：${meta}）` : ''}\n${fav.content}\n\n`;
      promptInput.value = promptInput.value.trim()
        ? `${promptInput.value.trim()}\n\n${quoteBlock}`
        : quoteBlock;
      showFavoritesDrawer.value = false;
      showToast('已插入输入框，确认后发送');
    }

    async function jumpToFavoriteBot(fav) {
      if (!isFavoriteBotAlive(fav)) {
        showToast('原 Bot 已删除，收藏副本已独立保留');
        return;
      }
      showFavoritesDrawer.value = false;
      store.activeTab = 'bots';
      await openBot(fav.bot_id);
    }

    async function handleDeleteFavorite(fav) {
      if (!fav || !fav.id) return;
      if (!window.confirm(`确认取消收藏「${fav.title}」？`)) return;
      try {
        await deleteFavorite(fav.id);
        if (store.activeBotId) {
          await fetchBotFavorites(store.activeBotId).catch(() => {});
        }
        showToast('已取消收藏并从检索移除');
      } catch (e) {
        showToast(e.message);
      }
    }

    watch(
      () => activeTimeline.value.length,
      () => scrollToBottom()
    );

    watch(
      () => filteredBots.value,
      (list) => {
        if (isDesktop.value && store.activeTab === 'bots' && !store.activeBotId && list.length) {
          openBot(list[0].bot_id);
        }
      }
    );

    watch(
      () => store.wsState,
      (val) => {
        if (val === 'auth_required' && !store.nativeAuthInvalid) {
          showTokenModal.value = true;
        } else if (val === 'connected') {
          showTokenModal.value = false;
        }
      }
    );

    watch(
      () => store.token,
      () => {
        tokenInput.value = getPersistedManualToken();
      }
    );

    watch(
      showTokenModal,
      (opened) => {
        if (opened) {
          void loadWebAuthCapabilities();
        }
      }
    );

    let awaitingInitialCredential = false;
    let initialStartupInFlight = false;
    let hasCompletedInitialStartup = false;
    let stopCredentialListener = null;

    async function completeInitialStartup(attempt = 0) {
      if (initialStartupInFlight) return;
      if (!canStartInitialRequests()) {
        awaitingInitialCredential = true;
        return;
      }
      awaitingInitialCredential = false;
      initialStartupInFlight = true;
      const startEpoch = getCredentialEpoch();
      let retriedMidSwitch = false;
      try {
        connectWs();
        await refreshAll();
        if (getCredentialEpoch() !== startEpoch) {
          if (isPasskeySessionActive() && attempt < 1) {
            retriedMidSwitch = true;
            initialStartupInFlight = false;
            return completeInitialStartup(attempt + 1);
          }
          return;
        }
        if (!canStartInitialRequests()) {
          return;
        }
        const m = window.location.hash.match(/^#bot\/([^/]+)$/);
        if (m) {
          await openBot(m[1]);
        } else if (isDesktop.value && !store.activeBotId && filteredBots.value.length) {
          await openBot(filteredBots.value[0].bot_id);
        }
        hasCompletedInitialStartup = true;
      } finally {
        if (!retriedMidSwitch) {
          initialStartupInFlight = false;
        }
      }
    }

    onMounted(async () => {
      window.addEventListener('resize', handleResize);
      window.addEventListener('focus', handleVisibilityOrFocus);
      if (typeof document !== 'undefined' && document.addEventListener) {
        document.addEventListener('visibilitychange', handleVisibilityOrFocus);
      }
      refreshCurrentDayKey();
      scheduleNextDayRollover();
      if (!stopCredentialListener) {
        stopCredentialListener = onCredentialApplied((_, source) => {
          if (source === 'passkey') {
            if (!initialStartupInFlight && hasCompletedInitialStartup && canStartInitialRequests()) {
              connectWs();
              void refreshAll();
            }
            return;
          }
          if (awaitingInitialCredential && canStartInitialRequests()) {
            void completeInitialStartup();
          }
        });
      }
      await awaitNativeInitialToken();
      await resolveWebInitialPasskey();
      await completeInitialStartup();
      void loadWebAuthCapabilities();
    });

    const handleDocClickCloseMenu = () => {
      if (showSessionMenu.value) {
        showSessionMenu.value = false;
      }
    };

    onMounted(() => {
      window.addEventListener('resize', handleResize);
      document.addEventListener('click', handleDocClickCloseMenu);
    });

    onUnmounted(() => {
      if (stopCredentialListener) {
        stopCredentialListener();
        stopCredentialListener = null;
      }
      window.removeEventListener('resize', handleResize);
      window.removeEventListener('focus', handleVisibilityOrFocus);
      if (typeof document !== 'undefined' && document.removeEventListener) {
        document.removeEventListener('visibilitychange', handleVisibilityOrFocus);
        document.removeEventListener('click', handleDocClickCloseMenu);
      }
      if (midnightTimerId !== null) {
        clearTimeout(midnightTimerId);
        midnightTimerId = null;
      }
    });

    return {
      store,
      isDesktop,
      selectDesktopBot,
      copyBotId,
      showSessionMenu,
      activeSessions,
      activeSessionId,
      activeSessionObj,
      hasMoreSessions,
      totalSessionsCount,
      groupedSessions,
      runningSessionForActiveBot,
      canCancelCurrentSession,
      isViewingOtherSessionWhileBusy,
      canLoadOlderEvents,
      formatSessionTime,
      formatApprovalSessionTag,
      toggleSessionMenu,
      handleLoadMoreSessions,
      handleStartNewSession,
      handleSelectSession,
      handleLoadOlderEvents,
      showCreateDrawer,
      showPromptModal,
      promptEditBotName,
      promptEditText,
      promptEditHasSession,
      promptEditResetSession,
      savingPrompt,
      openPromptModal,
      applyEditInstructionTemplate,
      handleSaveSystemPrompt,
      showTokenModal,
      authMode,
      passkeyLoginEnabled,
      passwordLoginEnabled,
      loginUsername,
      loginPassword,
      loginError,
      loggingIn,
      tokenInput,
      promptInput,
      sending,
      streamEl,
      managerInput,
      managerSending,
      managerStreamEl,
      switchTab,
      handleSendManager,
      instructionTemplates,
      applyInstructionTemplate,
      form,
      dirEntries,
      dirLoading,
      creating,
      onlineNodes,
      filteredBots,
      activeBot,
      activeBotApprovals,
      activeTimeline,
      selectedNodePlatform,
      selectedNodeEngines,
      selectedEngineModels,
      availableReasoningEfforts,
      executionModeLabel,
      reasoningEffortLabel,
      reasoningEffortOptionLabel,
      statusLabel,
      openBot,
      backToList,
      onSwitchBot,
      openCreateDrawer,
      loadDirs,
      onPickDir,
      onNodeChange,
      onEngineChange,
      onModelSelectChange,
      handleCreateBot,
      handleSendPrompt,
      handleVoiceToggle,
      hasNativeVoice,
      voiceState,
      voiceTarget,
      handleCancel,
      cancelling,
      isActiveBotBusy,
      handleApproval,
      formatApprovalFullDetail,
      updatingApprovalMode,
      handleToggleApprovalMode,
      handleCycleExecutionMode,
      handleCycleReasoningEffort,
      handleResetSession,
      handleDeleteBot,
      handleSaveToken,
      handlePasskeyLogin,
      handlePasswordLogin,
      selectFavMode,
      selectedFavKeys,
      showCollectModal,
      collectMode,
      collectTargetId,
      collectTitle,
      collectContent,
      collectTags,
      collectNote,
      collectItems,
      savingFavorite,
      showFavoritesDrawer,
      favSearchQuery,
      favScope,
      favSearchEngine,
      isMessageCollected,
      toggleSelectFavMode,
      isSelectedFav,
      toggleSelectFavItem,
      openCollectForSingle,
      openCollectForSelected,
      copyMessageMarkdown,
      downloadMessageMarkdown,
      handleDownloadBotFile,
      handleStreamClick,
      handleSaveFavorite,
      openFavoritesDrawer,
      handleSearchFavorites,
      isFavoriteBotAlive,
      quoteFavoriteToInput,
      jumpToFavoriteBot,
      handleDeleteFavorite,
      kbDrawerTab,
      noteSearchQuery,
      noteSearchError,
      handleSearchNotes,
      ebookSearchQuery,
      ebookSearchError,
      handleSearchEbooks,
      quoteEbookToInput,
      handleToggleNoteNoQuote,
      handleExcludeNoteFromIndex,
      quoteNoteToInput,
      pendingAttachments,
      attachmentInputRef,
      handlePromptPaste,
      triggerAttachmentPicker,
      handleAttachmentFileSelect,
      removePendingAttachment,
      refreshAll,
      showToast,
      currentDayKey,
      refreshCurrentDayKey,
    };
  },
});

app.component('job-observation-card', {
  props: ['item', 'wsState', 'nodeStatus'],
  computed: {
    statusLabel() {
      return this.labelFor(this.item.job.status);
    },
    counters() {
      const names = {
        total: '总数', processed: '已处理', skipped: '已跳过',
        failed: '失败项', elapsed_seconds: '运行秒数', exit_code: '退出状态',
      };
      return Object.entries(this.item.job.counts || {}).map(([key, value]) => [names[key] || key, value]);
    },
    updatedText() {
      return this.item.updatedAt ? new Date(this.item.updatedAt).toLocaleString() : '';
    },
    connectionHint() {
      if (['completed', 'completed_with_issues', 'failed', 'cancelled'].includes(this.item.job.status)) return '';
      if (this.wsState !== 'connected') return '会话待同步';
      if (this.nodeStatus === 'offline') return '节点离线，显示最后已知状态';
      return '';
    },
  },
  methods: {
    labelFor(status) {
      return {
        waiting: '等待条件', running: '运行中', blocked: '暂时受阻',
        completed: '已完成', completed_with_issues: '已结束，有待处理项',
        failed: '失败', cancelled: '已取消',
      }[status] || '状态待同步';
    },
  },
  template: `
    <article class="job-observation-card">
      <header><strong>{{ item.job.title || '后台任务' }}</strong><span>{{ statusLabel }}</span></header>
      <p v-if="item.job.phase || item.job.message">{{ item.job.phase }} {{ item.job.message }}</p>
      <dl v-if="counters.length"><template v-for="[label, value] in counters" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></template></dl>
      <details v-if="item.job.children && item.job.children.length">
        <summary>子任务（{{ item.job.children.length }}）</summary>
        <ul><li v-for="child in item.job.children" :key="child.id">
          {{ child.title || child.id }} · {{ labelFor(child.status) }}<template v-if="child.message"> · {{ child.message }}</template>
        </li></ul>
      </details>
      <ul v-if="item.job.notes && item.job.notes.length"><li v-for="(note, i) in item.job.notes" :key="i">{{ note }}</li></ul>
      <p v-if="item.job.report" class="job-observation-report">节点产物 {{ item.job.report }}</p>
      <small>{{ updatedText }}<template v-if="connectionHint"> · {{ connectionHint }}</template></small>
    </article>
  `,
});

app.mount('#app');
