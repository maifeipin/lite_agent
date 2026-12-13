/**
 * Node ESM 前端异步状态回归测试（直接导入真实 web_dashboard/mobile/store.js）。
 * 覆盖第一轮复核的 4 个前端核心场景：
 * 1. P1-1a: 多设备远端推送不抢占本机新会话草稿；
 * 2. P1-1b: 迟到 sendTurn HTTP 回执不覆盖用户已切换的目标会话；
 * 3. P1-3:  长会话断线漏收 >200 及 >2000 条且混有 WS 实时推送时，重开/重连零缺口、零重复；
 * 4. P2:    55 个历史会话分页加载、刷新首页不丢失第 55 条深页选中项。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

// ---- 最小浏览器环境 Mock ----
const storageMap = () => {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
    clear: () => m.clear(),
  };
};

globalThis.localStorage = storageMap();
globalThis.sessionStorage = storageMap();
globalThis.document = {
  visibilityState: 'visible',
  createElement: () => ({ style: {}, setAttribute: () => {}, appendChild: () => {} }),
  createTextNode: () => ({}),
  createComment: () => ({}),
  addEventListener: () => {},
  removeEventListener: () => {},
};
globalThis.window = {
  location: { protocol: 'http:', host: 'localhost:8000', search: '', hash: '' },
  addEventListener: () => {},
  removeEventListener: () => {},
};

const origSetInterval = globalThis.setInterval;
globalThis.setInterval = () => 0;

let mockWsInstance = null;
class MockWebSocket {
  static OPEN = 1;
  constructor(url) {
    this.url = url;
    this.readyState = MockWebSocket.OPEN;
    this.sent = [];
    mockWsInstance = this;
  }
  send(data) {
    this.sent.push(JSON.parse(data));
  }
  close() {
    this.readyState = 3;
  }
  emitMessage(obj) {
    if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) });
  }
}
globalThis.WebSocket = MockWebSocket;

let fetchHandler = async () => ({ ok: true, status: 200, json: async () => ({ success: true }) });
globalThis.fetch = async (url, opts = {}) => fetchHandler(String(url), opts);

const storeUrl = pathToFileURL(path.resolve('web_dashboard/mobile/store.js')).href;
const mod = await import(storeUrl);
const {
  store,
  saveToken,
  connectWs,
  setLocalActiveSession,
  fetchBotSessions,
  fetchSessionEventsInitial,
  fetchSessionEventsIncremental,
  getSessionEvents,
  getSessionCursor,
  sendTurn,
  getBotViewSeq,
} = mod;

async function runTests() {
  saveToken('tok_test_1', { source: 'manual' });
  connectWs();
  mockWsInstance.emitMessage({ type: 'auth.ok' });

  // =========================================================================
  // 场景 1：多设备远端推送不抢占本机新会话草稿 (P1-1a)
  // =========================================================================
  store.activeBotId = 'bot_1';
  setLocalActiveSession('bot_1', null, { newDraft: true });
  assert.equal(store.activeSessionByBot['bot_1'], null);

  fetchHandler = async () => ({
    ok: true,
    status: 200,
    json: async () => ({ success: true, sessions: [], active_session_id: 'sess_A', total: 1, has_more: false }),
  });

  // 远端向同 Bot 历史会话 sess_A 发送消息，通过 WS 推送到达本机
  mockWsInstance.emitMessage({
    type: 'bot.event',
    event: { seq_id: 101, bot_id: 'bot_1', turn_id: 't_remote', session_id: 'sess_A', event_type: 'user_message', payload: { text: '远端消息' }, created_at: 1000 },
  });
  mockWsInstance.emitMessage({
    type: 'bot.event',
    event: { seq_id: 102, bot_id: 'bot_1', turn_id: 't_remote', session_id: 'sess_A', event_type: 'text_delta', payload: { delta: '回复中' }, created_at: 1001 },
  });
  assert.equal(store.activeSessionByBot['bot_1'], null, '远端 WS 推送严禁抢占本机草稿态');
  console.log('PASS 1: remote WS events do not hijack local draft');

  // =========================================================================
  // 场景 2：迟到 HTTP 回执不覆盖用户切换 (P1-1b)
  // =========================================================================
  setLocalActiveSession('bot_1', null, { newDraft: true });
  const viewSeqAtSend = getBotViewSeq('bot_1');
  const draftKeyAtSend = store.draftKeyByBot['bot_1'];

  let resolveSendFetch;
  fetchHandler = async (url) => {
    if (url.includes('/turns')) {
      return new Promise((resolve) => {
        resolveSendFetch = () => resolve({
          ok: true,
          status: 201,
          json: async () => ({
            success: true,
            session_id: 'sess_NEW',
            session: { session_id: 'sess_NEW', bot_id: 'bot_1', title: '新问题', updated_at: 5000, turn_count: 1 },
            turn: { turn_id: 't_new', session_id: 'sess_NEW' },
            event: { seq_id: 200, bot_id: 'bot_1', turn_id: 't_new', session_id: 'sess_NEW', event_type: 'user_message', payload: { text: '新问题' }, created_at: 5000 },
          }),
        });
      });
    }
    return { ok: true, status: 200, json: async () => ({ success: true, events: [] }) };
  };

  const sendPromise = sendTurn('bot_1', '新问题', 'text', null, {
    expectedViewSeq: viewSeqAtSend,
    expectedDraftKey: draftKeyAtSend,
  });
  // 发送未返回前，用户切去浏览 sess_B
  setLocalActiveSession('bot_1', 'sess_B');
  resolveSendFetch();
  await sendPromise;

  assert.equal(store.activeSessionByBot['bot_1'], 'sess_B', '迟到 HTTP 回执严禁覆盖用户新切换的 sess_B');
  assert.equal(getSessionEvents('bot_1', 'sess_NEW').length, 1, '新会话缓存仍应正确写入首条事件');
  console.log('PASS 2: late sendTurn HTTP response does not override switched session');

  // =========================================================================
  // 场景 3：断线漏收 >2000 条 + WS 提前推送，重开缓存会话零缺口零重复 (P1-3)
  // =========================================================================
  const serverEventsA = [];
  for (let i = 1; i <= 2500; i++) {
    serverEventsA.push({
      seq_id: i,
      bot_id: 'bot_2',
      turn_id: `t_${Math.ceil(i / 10)}`,
      session_id: 'sess_LONG',
      event_type: i % 10 === 1 ? 'user_message' : 'text_delta',
      payload: i % 10 === 1 ? { text: `q-${i}` } : { delta: `d-${i}` },
      created_at: 10000 + i,
    });
  }

  let serverVisibleCount = 200;
  fetchHandler = async (url) => {
    const u = new URL(url, 'http://localhost');
    const afterSeq = Number(u.searchParams.get('after_seq') || 0);
    const tail = u.searchParams.get('tail') === '1';
    const limit = Number(u.searchParams.get('limit') || 200);
    const sliceAll = serverEventsA.slice(0, serverVisibleCount);
    let batch;
    if (tail && afterSeq === 0) {
      batch = sliceAll.slice(-limit);
    } else {
      batch = sliceAll.filter((e) => e.seq_id > afterSeq).slice(0, limit);
    }
    return { ok: true, status: 200, json: async () => ({ success: true, events: batch }) };
  };

  store.activeBotId = 'bot_2';
  setLocalActiveSession('bot_2', 'sess_LONG');
  // 首次打开：拉取 1..200
  await fetchSessionEventsInitial('bot_2', 'sess_LONG');
  assert.equal(getSessionEvents('bot_2', 'sess_LONG').length, 200);
  assert.equal(getSessionCursor('bot_2', 'sess_LONG').newestSeq, 200);

  // 断线期间服务端新增 201..2500，同时 WS 只推到了第 2500 条（制造跳步诱惑）
  serverVisibleCount = 2500;
  mockWsInstance.emitMessage({ type: 'bot.event', event: serverEventsA[2499] });
  // WS 严禁推进 REST 同步游标 newestSeq
  assert.equal(getSessionCursor('bot_2', 'sess_LONG').newestSeq, 200);

  // 重新进入该会话（调 fetchSessionEventsInitial）：应走增量连续追赶，跨 >10 页自动续拉补齐全部 2500 条
  await fetchSessionEventsInitial('bot_2', 'sess_LONG');
  const cachedLong = getSessionEvents('bot_2', 'sess_LONG');
  assert.equal(cachedLong.length, 2500, `期望完整 2500 条无缺口，实际 ${cachedLong.length}`);
  assert.equal(cachedLong[0].seq_id, 1);
  assert.equal(cachedLong[2499].seq_id, 2500);
  assert.equal(new Set(cachedLong.map((e) => e.seq_id)).size, 2500);
  console.log('PASS 3: gap-free catch-up across >2000 events with interleaved WS');

  // =========================================================================
  // 场景 4：55 个会话分页加载 & 刷新首页不丢失第 55 条选中项 (P2)
  // =========================================================================
  const all55 = Array.from({ length: 55 }, (_, idx) => ({
    session_id: `sess_${String(idx + 1).padStart(3, '0')}`,
    bot_id: 'bot_3',
    title: `会话 ${idx + 1}`,
    updated_at: 100000 - idx * 100,
    created_at: 100000 - idx * 100,
    turn_count: 1,
    is_active: idx === 0,
  }));

  fetchHandler = async (url) => {
    const u = new URL(url, 'http://localhost');
    const limit = Number(u.searchParams.get('limit') || 50);
    const offset = Number(u.searchParams.get('offset') || 0);
    const page = all55.slice(offset, offset + limit);
    return {
      ok: true,
      status: 200,
      json: async () => ({
        success: true,
        bot_id: 'bot_3',
        active_session_id: 'sess_001',
        sessions: page,
        total: 55,
        has_more: offset + page.length < 55,
      }),
    };
  };

  const p1 = await fetchBotSessions('bot_3', { limit: 50, offset: 0, append: false });
  assert.equal(p1.sessions.length, 50);
  assert.equal(p1.has_more, true);

  const p2 = await fetchBotSessions('bot_3', { limit: 50, offset: 50, append: true });
  assert.equal(p2.sessions.length, 55);
  assert.equal(p2.has_more, false);

  // 选中第 55 条后后台刷新首页（前 50 条），第 55 条必须保留不丢失
  setLocalActiveSession('bot_3', 'sess_055');
  const refreshed = await fetchBotSessions('bot_3', { limit: 50, offset: 0, append: false });
  assert.equal(refreshed.sessions.length, 55);
  assert.ok(refreshed.sessions.some((s) => s.session_id === 'sess_055'));
  assert.equal(store.activeSessionByBot['bot_3'], 'sess_055');
  console.log('PASS 4: 55 sessions pagination and deep-page selection preserved');

  // =========================================================================
  // 组件级回归（加载真实 app.js setup()，验证 P1-1 / P2-3 / P2-4）
  // =========================================================================
  const vueUrl = pathToFileURL(path.resolve('web_dashboard/mobile/vendor/vue.esm-browser.prod.js')).href;
  let appSrc = fs.readFileSync(path.resolve('web_dashboard/mobile/app.js'), 'utf-8');
  appSrc = appSrc
    .replace(/from '\.\/vendor\/vue\.esm-browser\.prod\.js';/, `from '${vueUrl}';`)
    .replace(/from '\.\/store\.js(?:\?v=\d+)?';/, `from '${storeUrl}';`)
    .replace(/app\.mount\('#app'\);/, 'globalThis.__TEST_APP_SETUP__ = app._component.setup;');

  const tmpAppUrl = `data:text/javascript;base64,${Buffer.from(appSrc, 'utf-8').toString('base64')}`;
  globalThis.window.confirm = () => true;
  globalThis.window.innerWidth = 1200;
  let revokedUrls = [];
  globalThis.URL.createObjectURL = () => `blob:mock-${Date.now()}-${Math.random()}`;
  globalThis.URL.revokeObjectURL = (u) => revokedUrls.push(u);

  // 可控异步 FileReader（用于模拟读文件中途切换凭证）
  let pendingFileReaderResolvers = [];
  globalThis.FileReader = class MockFileReader {
    readAsDataURL(file) {
      if (file._deferRead) {
        pendingFileReaderResolvers.push(() => {
          this.result = 'data:audio/mpeg;base64,ZmFrZQ==';
          if (this.onload) this.onload();
        });
      } else {
        this.result = 'data:audio/mpeg;base64,ZmFrZQ==';
        queueMicrotask(() => { if (this.onload) this.onload(); });
      }
    }
  };

  await import(tmpAppUrl);
  assert.equal(typeof globalThis.__TEST_APP_SETUP__, 'function');
  const vm = globalThis.__TEST_APP_SETUP__();

  // ---- 场景 5 (P1-1): 切换登录凭证彻底隔离草稿与附件，内部续期保留草稿 ----
  saveToken('cred_user_1', { source: 'manual' });
  store.bots = [{ bot_id: 'bot_iso', name: 'IsoBot', engine: 'codex', status: 'idle', running_turn_id: null, running_session_id: null }];
  store.activeBotId = 'bot_iso';
  store.sessionsMetaByBot['bot_iso'] = { loaded: true, failed: false, total: 1, hasMore: false, nextOffset: 1, activeSessionId: 'sess_A' };
  setLocalActiveSession('bot_iso', 'sess_A');

  vm.promptInput.value = '凭证1私密草稿';
  await vm.handleAttachmentFileSelect({ target: { files: [{ name: 'secret.mp3', type: 'audio/mpeg', size: 100 }], value: '' } });
  assert.equal(vm.promptInput.value, '凭证1私密草稿');
  assert.equal(vm.pendingAttachments.value.length, 1);

  // 普通内部续期（internalRefresh: true）必须保留草稿与附件
  saveToken('cred_user_1_refreshed', { source: 'manual', internalRefresh: true });
  assert.equal(vm.promptInput.value, '凭证1私密草稿');
  assert.equal(vm.pendingAttachments.value.length, 1);

  // 启动一个异步读文件任务，在读完前切换新凭证
  const deferredPromise = vm.handleAttachmentFileSelect({
    target: { files: [{ name: 'late.mp3', type: 'audio/mpeg', size: 100, _deferRead: true }], value: '' },
  });
  // 切换到凭证 2（非内部刷新）
  saveToken('cred_user_2', { source: 'manual' });
  await Promise.resolve();
  // 迟到文件读取完成，绝不可写回新凭证缓存
  for (const fn of pendingFileReaderResolvers.splice(0)) fn();
  await deferredPromise;

  store.bots = [{ bot_id: 'bot_iso', name: 'IsoBot', engine: 'codex', status: 'idle', running_turn_id: null, running_session_id: null }];
  store.activeBotId = 'bot_iso';
  setLocalActiveSession('bot_iso', 'sess_A');
  assert.equal(vm.promptInput.value, '', '切换凭证后绝不可读到上一凭证草稿');
  assert.equal(vm.pendingAttachments.value.length, 0, '切换凭证后绝不可读到上一凭证附件或迟到读取附件');
  console.log('PASS 5: credential switch clears drafts/attachments and drops late file reads');

  // ---- 场景 6 (P2-3): 新会话草稿 -> 回看历史 A -> 返回新会话，草稿与附件完整恢复；首发成功后新草稿空白 ----
  fetchHandler = async (url) => {
    if (url.includes('/events')) return { ok: true, status: 200, json: async () => ({ success: true, events: [] }) };
    if (url.includes('/attachments')) return { ok: true, status: 201, json: async () => ({ success: true, path: '/w/draft.mp3' }) };
    if (url.includes('/turns')) {
      return {
        ok: true,
        status: 201,
        json: async () => ({
          success: true,
          session_id: 'sess_CREATED',
          session: { session_id: 'sess_CREATED', bot_id: 'bot_iso', title: '草稿首问', updated_at: 9000, turn_count: 1 },
          turn: { turn_id: 't_c1', session_id: 'sess_CREATED' },
          event: { seq_id: 901, bot_id: 'bot_iso', turn_id: 't_c1', session_id: 'sess_CREATED', event_type: 'user_message', payload: { text: '草稿首问' }, created_at: 9000 },
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ success: true, sessions: [], active_session_id: null, total: 0, has_more: false }) };
  };

  store.sessionsMetaByBot['bot_iso'] = { loaded: true, failed: false, total: 1, hasMore: false, nextOffset: 1, activeSessionId: 'sess_A' };
  vm.handleStartNewSession(store.bots[0]);
  vm.promptInput.value = '草稿首问';
  await vm.handleAttachmentFileSelect({ target: { files: [{ name: 'draft.mp3', type: 'audio/mpeg', size: 100 }], value: '' } });
  assert.equal(vm.promptInput.value, '草稿首问');
  assert.equal(vm.pendingAttachments.value.length, 1);

  // 回看历史 A：A 不显示草稿和附件
  await vm.handleSelectSession(store.bots[0], 'sess_A');
  assert.equal(vm.promptInput.value, '');
  assert.equal(vm.pendingAttachments.value.length, 0);

  // 返回新会话：原草稿和附件完整恢复
  vm.handleStartNewSession(store.bots[0]);
  assert.equal(vm.promptInput.value, '草稿首问');
  assert.equal(vm.pendingAttachments.value.length, 1);

  // 首发成功后，再次点击新会话为空白草稿不带已发送内容
  await vm.handleSendPrompt();
  vm.handleStartNewSession(store.bots[0]);
  assert.equal(vm.promptInput.value, '');
  assert.equal(vm.pendingAttachments.value.length, 0);
  console.log('PASS 6: unsent draft survives history browsing and resets after successful send');

  // ---- 场景 7 (P2-4): 运行目标缺失时禁止发无回合约束的中止请求 ----
  const cancelRequests = [];
  fetchHandler = async (url, opts) => {
    if (url.includes('/cancel')) {
      cancelRequests.push({ url, body: opts && opts.body ? JSON.parse(opts.body) : null });
    }
    return { ok: true, status: 200, json: async () => ({ success: true, bots: store.bots }) };
  };

  // 1) 两者均缺
  store.bots = [{ bot_id: 'bot_iso', name: 'IsoBot', engine: 'codex', status: 'running', running_turn_id: null, running_session_id: null }];
  setLocalActiveSession('bot_iso', 'sess_A');
  assert.equal(vm.canCancelCurrentSession.value, false, '缺失运行回合标识时禁止中止');
  await vm.handleCancel();
  assert.equal(cancelRequests.length, 0, '缺失运行回合标识时绝不可发出 /cancel 请求');

  // 2) 只缺 running_session_id 且旧会话列表缓存声称 sess_A 有运行回合：绝不可用旧列表推断误杀 turn_B
  store.bots = [{ bot_id: 'bot_iso', name: 'IsoBot', engine: 'codex', status: 'running', running_turn_id: 'turn_B', running_session_id: null }];
  store.sessionsByBot['bot_iso'] = [{ session_id: 'sess_A', has_running_turn: true }];
  setLocalActiveSession('bot_iso', 'sess_A');
  assert.equal(vm.canCancelCurrentSession.value, false, '只缺 running_session_id 时禁止用历史缓存推断');
  await vm.handleCancel();
  assert.equal(cancelRequests.length, 0);

  // 3) 只缺 running_turn_id
  store.bots = [{ bot_id: 'bot_iso', name: 'IsoBot', engine: 'codex', status: 'running', running_turn_id: null, running_session_id: 'sess_A' }];
  setLocalActiveSession('bot_iso', 'sess_A');
  assert.equal(vm.canCancelCurrentSession.value, false, '只缺 running_turn_id 时禁止中止');
  await vm.handleCancel();
  assert.equal(cancelRequests.length, 0);

  // 4) 运行在 sess_A，但当前浏览 sess_B：目标不符禁止中止
  store.bots = [{ bot_id: 'bot_iso', name: 'IsoBot', engine: 'codex', status: 'running', running_turn_id: 'turn_live_1', running_session_id: 'sess_A' }];
  setLocalActiveSession('bot_iso', 'sess_B');
  assert.equal(vm.canCancelCurrentSession.value, false, '非运行会话禁止中止');
  await vm.handleCancel();
  assert.equal(cancelRequests.length, 0);

  // 5) 切回运行中会话 sess_A 且同一份 Bot 快照带齐 running_turn_id 与 running_session_id：允许并携带 expected_turn_id
  setLocalActiveSession('bot_iso', 'sess_A');
  assert.equal(vm.canCancelCurrentSession.value, true);
  // 跳过 400ms 防误触窗口
  await new Promise((r) => setTimeout(r, 420));
  await vm.handleCancel();
  assert.equal(cancelRequests.length, 1);
  assert.equal(cancelRequests[0].body.expected_turn_id, 'turn_live_1');
  console.log('PASS 7: cancel requires matched running session and running_turn_id from same bot snapshot');
  // ---- 场景 8: 真实 Vue 3 响应式回归 —— 先读取未初始化 Bot 的 activeSessionId，再切入历史会话必须触发 computed 更新 ----
  store.bots = [{ bot_id: 'bot_vue_react', name: 'ReactBot', engine: 'codex', status: 'idle', running_turn_id: null, running_session_id: null }];
  store.activeBotId = 'bot_vue_react';
  assert.equal(vm.activeSessionId.value, null);
  assert.equal(vm.activeTimeline.value.length, 0);
  store.eventsBySession['bot_vue_react::sess_hist_1'] = [
    { seq_id: 1, bot_id: 'bot_vue_react', turn_id: 't1', session_id: 'sess_hist_1', event_type: 'user_message', payload: { text: '历史提问' }, created_at: 1000 },
    { seq_id: 2, bot_id: 'bot_vue_react', turn_id: 't1', session_id: 'sess_hist_1', event_type: 'assistant_message', payload: { text: '历史回复' }, created_at: 1001 },
  ];
  setLocalActiveSession('bot_vue_react', 'sess_hist_1');
  assert.equal(vm.activeSessionId.value, 'sess_hist_1', 'Vue 3 computed 必须响应新增的 activeSessionByBot key');
  assert.equal(vm.activeTimeline.value.length, 2, '切入历史会话后 activeTimeline 必须立刻渲染历史消息');
  console.log('PASS 8: Vue 3 reactivity updates activeSessionId and activeTimeline from empty key');
}

try {
  await runTests();
  console.log('ALL MOBILE STORE & COMPONENT TESTS PASSED (8/8)');
} finally {
  globalThis.setInterval = origSetInterval;
}
