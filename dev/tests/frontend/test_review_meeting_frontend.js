// Run with: node tests/frontend/test_review_meeting_frontend.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('web_dashboard/meeting_api.js', 'utf8');
const values = new Map();
const calls = [];
let status = 200;
const context = {
    window: { location: { href: '' } }, Headers, Date,
    sessionStorage: {
        getItem: k => values.get(k) ?? null,
        setItem: (k, v) => values.set(k, v), removeItem: k => values.delete(k),
    },
    fetch: async (url, options) => { calls.push({ url, options }); return { status }; },
};
vm.runInNewContext(source, context);
const api = context.window.ReviewMeetingAPI;
function login() {
    values.set('review_token', 'temporary-host-session');
    values.set('review_token_expires_at', String(Date.now() / 1000 + 3600));
    values.set('dashboard_auth', 'ok');
}
(async () => {
    login();
    await api.fetch('/agent/api/v1/review-meetings?since=0', { credentials: 'include' });
    assert.equal(calls[0].url, 'https://edge.maifeipin.com/agent/api/v1/review-meetings?since=0');
    assert.equal(calls[0].options.credentials, 'omit');
    assert.equal(calls[0].options.headers.get('Authorization'), 'Bearer temporary-host-session');
    await assert.rejects(api.fetch('/agent/api/v1/chat'));
    assert.equal(calls.length, 1, 'scoped token must never be sent to global API');
    values.set('review_token_expires_at', '1');
    await assert.rejects(api.fetch('/agent/api/v1/review-meetings'));
    assert.equal(calls.length, 1, 'expired token must not be sent');
    assert.equal(values.has('review_token'), false);
    assert.equal(context.window.location.href, '/login.html');
    login(); status = 401;
    await api.fetch('/agent/api/v1/review-meetings');
    assert.equal(values.has('review_token'), false, '401 clears stale credentials');
    login(); status = 200;
    await api.logout();
    const logout = calls.at(-1);
    assert.equal(logout.url, 'https://edge.maifeipin.com/agent/api/v1/review-meetings/logout');
    assert.equal(logout.options.method, 'POST');
    assert.equal(logout.options.body, '{}');
    assert.equal(values.has('review_token'), false);

    // 场景 6：主页登录后附带 user_session_token，即便中途切为手动 Token 直连，退出时仍必须撤销统一会话并清理 sessionStorage
    login();
    values.set('user_session_token', 'sess-tok-123');
    values.set('pc_cli_token_source', 'manual');
    status = 200;
    const beforeCount = calls.length;
    await api.logout();
    const logoutCalls = calls.slice(beforeCount);
    assert.equal(logoutCalls.length, 2);
    assert.equal(logoutCalls[0].url, '/agent/api/v1/auth/logout');
    assert.equal(logoutCalls[0].options.method, 'POST');
    assert.equal(logoutCalls[0].options.headers['Authorization'], 'Bearer sess-tok-123');
    assert.equal(JSON.parse(logoutCalls[0].options.body).session_token, 'sess-tok-123');
    assert.equal(logoutCalls[1].url, 'https://edge.maifeipin.com/agent/api/v1/review-meetings/logout');
    assert.equal(values.has('user_session_token'), false);
    assert.equal(values.has('pc_cli_token_source'), false);
    assert.equal(values.has('review_token'), false);

    // 场景 7：携带 user_refresh_token 退出时同步撤销并清理刷新凭证
    login();
    values.set('user_session_token', 'sess-tok-456');
    values.set('user_refresh_token', 'rt-tok-456');
    values.set('user_session_expires_at', '9999999999');
    const before7 = calls.length;
    await api.logout();
    const logout7 = calls.slice(before7);
    const body7 = JSON.parse(logout7[0].options.body);
    assert.equal(body7.session_token, 'sess-tok-456');
    assert.equal(body7.refresh_token, 'rt-tok-456');
    assert.equal(values.has('user_refresh_token'), false);
    assert.equal(values.has('user_session_expires_at'), false);

    // 场景 8~10：PC CLI store.js 在途刷新凭证切换保护 (P1) 与 WS 有界重连 (P2)
    const { pathToFileURL } = require('node:url');
    const makeStorage = () => {
        const m = new Map();
        return {
            getItem: k => (m.has(k) ? m.get(k) : null),
            setItem: (k, v) => m.set(k, String(v)),
            removeItem: k => m.delete(k),
            clear: () => m.clear(),
        };
    };
    globalThis.sessionStorage = makeStorage();
    globalThis.localStorage = makeStorage();
    globalThis.document = { addEventListener: () => {}, createElement: () => ({}), visibilityState: 'visible' };
    globalThis.window = {
        location: { protocol: 'https:', host: 'mail.maifeipin.com' },
        // store.js 模块顶层即注册 online 事件，import 时就需要这两个方法
        addEventListener: () => {},
        removeEventListener: () => {},
    };
    // store.js 顶层 setInterval 用于前台轮询，Node 下会阻止进程退出；测试不需要它
    globalThis.setInterval = () => 0;

    const sockets = [];
    globalThis.WebSocket = class FakeWebSocket {
        constructor(url) {
            this.url = url;
            this.sent = [];
            this.closed = false;
            sockets.push(this);
        }
        send(raw) { this.sent.push(JSON.parse(raw)); }
        close() {
            if (this.closed) return;
            this.closed = true;
            if (this.onclose) this.onclose();
        }
    };

    sessionStorage.setItem('user_session_token', 'sess-old');
    sessionStorage.setItem('user_refresh_token', 'rt-old');
    sessionStorage.setItem('pc_cli_token_source', 'session');

    let pendingResolve = null;
    let refreshCount = 0;
    globalThis.fetch = async (url, opts) => {
        if (url === '/agent/api/v1/auth/refresh') {
            refreshCount += 1;
            if (pendingResolve === 'defer') {
                return await new Promise(r => { pendingResolve = r; });
            }
            return {
                ok: true, status: 200,
                json: async () => ({
                    success: true,
                    session_token: `sess-rot-${refreshCount}`,
                    refresh_token: `rt-rot-${refreshCount}`,
                    access_token_expires_at: Math.floor(Date.now() / 1000) + 3600,
                }),
            };
        }
        return { ok: true, status: 200, json: async () => ({ success: true, bots: [], nodes: [] }) };
    };

    const storeMod = await import(pathToFileURL(fs.realpathSync('web_dashboard/mobile/store.js')).href);

    // 8a: 在途刷新等待期间切换为手动 Token，旧刷新返回 200 不得覆盖手动 Token
    pendingResolve = 'defer';
    const p8a = storeMod.refreshWebSession();
    while (typeof pendingResolve !== 'function') await new Promise(r => setTimeout(r, 1));
    const resolve8a = pendingResolve;
    storeMod.saveToken('manual-override');
    resolve8a({
        ok: true, status: 200,
        json: async () => ({ success: true, session_token: 'stale-sess', refresh_token: 'stale-rt' }),
    });
    assert.equal(await p8a, false);
    assert.equal(storeMod.store.token, 'manual-override');
    assert.equal(sessionStorage.getItem('pc_cli_token_source'), 'manual');

    // 8b: 在途刷新等待期间重新登录新会话，旧刷新返回 401 不得清空新会话的 refresh_token
    storeMod.saveToken('sess-v1', { source: 'session', refreshToken: 'rt-v1' });
    pendingResolve = 'defer';
    const p8b = storeMod.refreshWebSession();
    while (typeof pendingResolve !== 'function') await new Promise(r => setTimeout(r, 1));
    const resolve8b = pendingResolve;
    storeMod.saveToken('sess-v2', { source: 'session', refreshToken: 'rt-v2' });
    resolve8b({ ok: false, status: 401, json: async () => ({ error: 'revoked' }) });
    assert.equal(await p8b, false);
    assert.equal(storeMod.store.token, 'sess-v2');
    assert.equal(sessionStorage.getItem('user_refresh_token'), 'rt-v2');

    // 9: WebSocket 持续拒绝新令牌时最多刷新 1 次即停止在 auth_required，绝不死循环
    pendingResolve = null;
    refreshCount = 0;
    sockets.length = 0;
    storeMod.saveToken('ws-tok-0', { source: 'session', refreshToken: 'ws-rt-0' });
    storeMod.connectWs();
    assert.equal(sockets.length, 1);
    sockets[0].onopen();
    assert.equal(sockets[0].sent[0].token, 'ws-tok-0');
    sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
    await new Promise(r => setTimeout(r, 10));
    assert.equal(refreshCount, 1, 'first auth.error triggers one refresh');
    assert.equal(sockets.length, 2, 'reconnects once with rotated token');
    sockets[1].onopen();
    assert.equal(sockets[1].sent[0].token, 'sess-rot-1');
    sockets[1].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
    await new Promise(r => setTimeout(r, 10));
    assert.equal(refreshCount, 1, 'second consecutive auth.error must NOT refresh again');
    assert.equal(storeMod.store.wsState, 'auth_required');
    assert.equal(sockets.length, 2);

    // 10: WS 发送旧令牌后若并发刷新已更新 store.token，收到 auth.error 时直接重连且不重复调用 /auth/refresh
    refreshCount = 0;
    sockets.length = 0;
    storeMod.saveToken('ws-stale-tok', { source: 'session', refreshToken: 'ws-rt-10' });
    storeMod.connectWs();
    sockets[0].onopen();
    assert.equal(sockets[0].sent[0].token, 'ws-stale-tok');
    // 模拟并发 REST 刷新已更新当前令牌（内部刷新不重置 _wsWebRefreshAttempts）
    await storeMod.refreshWebSession();
    assert.equal(refreshCount, 1);
    assert.equal(storeMod.store.token, 'sess-rot-1');
    sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
    await new Promise(r => setTimeout(r, 10));
    assert.equal(refreshCount, 1, 'must reuse already-rotated token without extra /auth/refresh');
    assert.equal(sockets.length, 2);
    sockets[1].onopen();
    assert.equal(sockets[1].sent[0].token, 'sess-rot-1');

    // 11a: REST 请求 (sendTurn POST) 在途期间切换凭证，旧请求返回 401 时严禁用新凭证重放原 POST
    let turnPostHeaders = [];
    let deferTurnResp = null;
    globalThis.fetch = async (url, opts) => {
        if (url.endsWith('/turns')) {
            turnPostHeaders.push((opts.headers || {}).Authorization);
            if (deferTurnResp === 'defer') {
                return await new Promise(r => { deferTurnResp = r; });
            }
            return { ok: true, status: 200, json: async () => ({ success: true, turn: { turn_id: 't1' } }) };
        }
        if (url === '/agent/api/v1/auth/refresh') {
            if (pendingResolve === 'defer') {
                return await new Promise(r => { pendingResolve = r; });
            }
            return {
                ok: true, status: 200,
                json: async () => ({ success: true, session_token: 'sess-after', refresh_token: 'rt-after' }),
            };
        }
        return { ok: true, status: 200, json: async () => ({ success: true }) };
    };
    storeMod.saveToken('cred-A', { source: 'session', refreshToken: 'rt-A' });
    storeMod.store.wsState = 'connected';
    deferTurnResp = 'defer';
    const turnPromiseA = storeMod.sendTurn('bot_1', 'sensitive action');
    while (typeof deferTurnResp !== 'function') await new Promise(r => setTimeout(r, 1));
    const finishTurnA = deferTurnResp;
    // 在途切换到凭证 B
    storeMod.saveToken('cred-B', { source: 'session', refreshToken: 'rt-B' });
    finishTurnA({ ok: false, status: 401, json: async () => ({ error: 'expired' }) });
    await assert.rejects(turnPromiseA, /登录凭证已变更/);
    assert.equal(turnPostHeaders.length, 1, 'old POST must NEVER be replayed under credential B');
    assert.equal(turnPostHeaders[0], 'Bearer cred-A');
    assert.equal(storeMod.store.wsState, 'connected', 'stale 401 must not pollute new credential wsState');

    // 11b: 临期主动刷新等待期间切换凭证，恢复后立即终止原 POST，不得使用新凭证发出
    turnPostHeaders = [];
    deferTurnResp = null;
    pendingResolve = 'defer';
    storeMod.saveToken('cred-C', {
        source: 'session',
        refreshToken: 'rt-C',
        expiresAt: Math.floor(Date.now() / 1000) + 10, // < 90s leeway -> triggers proactive refresh
    });
    const turnPromiseC = storeMod.sendTurn('bot_1', 'proactive window action');
    while (typeof pendingResolve !== 'function') await new Promise(r => setTimeout(r, 1));
    const finishRefreshC = pendingResolve;
    storeMod.saveToken('cred-D');
    finishRefreshC({
        ok: true, status: 200,
        json: async () => ({ success: true, session_token: 'sess-C2', refresh_token: 'rt-C2' }),
    });
    await assert.rejects(turnPromiseC, /登录凭证已变更/);
    assert.equal(turnPostHeaders.length, 0, 'aborted proactive refresh must not send POST with new credential');
    assert.equal(storeMod.store.token, 'cred-D');

    // 12: 凭证 A 发出 fetchBots() 后切到凭证 B 并先显示 B 的列表，随后 A 的 200 响应迟到，严禁覆盖 B 的列表
    let resolveBotsA = null;
    globalThis.fetch = async (url, opts) => {
        const auth = (opts.headers || {}).Authorization;
        if (url.endsWith('/bots') && auth === 'Bearer cred-list-A') {
            return await new Promise(r => { resolveBotsA = r; });
        }
        if (url.endsWith('/bots') && auth === 'Bearer cred-list-B') {
            return {
                ok: true, status: 200,
                json: async () => ({ success: true, bots: [{ bot_id: 'bot_B', name: 'Bot B', status: 'idle' }] }),
            };
        }
        return { ok: true, status: 200, json: async () => ({ success: true }) };
    };
    storeMod.saveToken('cred-list-A');
    const pendingBotsA = storeMod.fetchBots();
    while (typeof resolveBotsA !== 'function') await new Promise(r => setTimeout(r, 1));
    // 切换到凭证 B 并率先完成 B 的列表加载
    storeMod.saveToken('cred-list-B');
    await storeMod.fetchBots();
    assert.deepEqual(storeMod.store.bots.map(b => b.bot_id), ['bot_B']);
    // 随后凭证 A 的 200 响应迟到
    resolveBotsA({
        ok: true, status: 200,
        json: async () => ({ success: true, bots: [{ bot_id: 'bot_A', name: 'Bot A', status: 'idle' }] }),
    });
    await assert.rejects(pendingBotsA, /登录凭证已变更/);
    assert.equal(storeMod.store.token, 'cred-list-B');
    assert.deepEqual(storeMod.store.bots.map(b => b.bot_id), ['bot_B'], 'late 200 from A must not overwrite B list');
    assert.equal(storeMod.store.loadingBots, false);

    // 13: 显式切换凭证 (A -> 无效 B) 时必须立即清空旧 Bot、历史事件、选中项、游标与加载态；而内部自动续期则保留它们
    globalThis.fetch = async (url, opts) => {
        if (url === '/agent/api/v1/auth/refresh') {
            return {
                ok: true, status: 200,
                json: async () => ({ success: true, session_token: 'cred-A-refreshed', refresh_token: 'rt-A-2' }),
            };
        }
        const auth = (opts.headers || {}).Authorization;
        if (auth === 'Bearer cred-state-A' || auth === 'Bearer cred-A-refreshed') {
            if (url.endsWith('/bots')) {
                return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'bot_A', status: 'idle' }] }) };
            }
            if (url.includes('/events')) {
                return { ok: true, status: 200, json: async () => ({ success: true, events: [{ seq_id: 7, event_type: 'user_message', payload: { text: 'secret A' } }] }) };
            }
            return { ok: true, status: 200, json: async () => ({ success: true, nodes: [{ node_id: 'nA' }] }) };
        }
        return { ok: false, status: 403, json: async () => ({ error: 'forbidden' }) };
    };
    storeMod.saveToken('cred-state-A', { source: 'session', refreshToken: 'rt-A-1' });
    await storeMod.fetchBots();
    storeMod.store.activeBotId = 'bot_A';
    storeMod.setLocalActiveSession('bot_A', 'sess_A');
    await storeMod.fetchEventsIncremental('bot_A');
    assert.equal(storeMod.store.bots.length, 1);
    assert.equal(storeMod.getSessionEvents('bot_A', 'sess_A').length, 1);
    assert.equal(storeMod.getSessionCursor('bot_A', 'sess_A').newestSeq, 7);

    // 同一会话内部自动续期必须保留已加载状态与游标
    assert.equal(await storeMod.refreshWebSession(), true);
    assert.equal(storeMod.store.token, 'cred-A-refreshed');
    assert.equal(storeMod.store.bots.length, 1);
    assert.equal(storeMod.store.activeBotId, 'bot_A');
    assert.equal(storeMod.getSessionEvents('bot_A', 'sess_A').length, 1);
    assert.equal(storeMod.getSessionCursor('bot_A', 'sess_A').newestSeq, 7);

    // 显式切换到无效凭证 B（B 鉴权失败 403），绝不可残留 A 的任何数据或卡在 loading 态
    storeMod.store.loadingBots = true;
    storeMod.store.loadingEvents = true;
    storeMod.saveToken('cred-invalid-B');
    assert.deepEqual(storeMod.store.bots, []);
    assert.equal(storeMod.store.activeBotId, null);
    assert.deepEqual(storeMod.store.eventsByBot, {});
    assert.deepEqual(storeMod.store.historySyncSeqByBot, {});
    assert.deepEqual(storeMod.store.eventsBySession, {});
    assert.deepEqual(storeMod.store.sessionCursorByKey, {});
    assert.equal(storeMod.store.loadingBots, false);
    assert.equal(storeMod.store.loadingEvents, false);
    await assert.rejects(storeMod.fetchBots(), /鉴权失败/);
    assert.deepEqual(storeMod.store.bots, []);
    assert.equal(storeMod.store.wsState, 'auth_required');

    // 14: 真实加载 app.js 验证：密码登录请求在途期间用户切到「Token 直连」并保存，迟到的密码登录成功响应不得覆盖手动 Token
    let resolveLogin = null;
    globalThis.fetch = async (url) => {
        if (url === '/agent/api/v1/auth') {
            return await new Promise(r => { resolveLogin = r; });
        }
        return { ok: true, status: 200, json: async () => ({ success: true, bots: [], nodes: [], approvals: [], models: [] }) };
    };
    globalThis.window.location.search = '';
    globalThis.window.location.hash = '';
    globalThis.window.innerWidth = 1280;
    globalThis.window.addEventListener = () => {};
    globalThis.window.removeEventListener = () => {};
    let capturedSetup = null;
    globalThis.__testCreateAppStub = (comp) => ({
        // app.js 在 mount 前会注册全局组件（job-observation-card），stub 需支持链式调用
        component() { return this; },
        mount() {
            capturedSetup = comp.setup();
            return capturedSetup;
        },
    });
    const vueStubCode = `
      export const ref = (v) => ({ value: v });
      export const reactive = (v) => v;
      export const computed = (opt) => typeof opt === 'function'
        ? { get value() { return opt(); } }
        : { get value() { return opt.get(); }, set value(v) { if (opt.set) opt.set(v); } };
      export const watch = () => {};
      export const onMounted = () => {};
      export const onUnmounted = () => {};
      export const nextTick = (fn) => Promise.resolve().then(fn);
      export const createApp = (...args) => globalThis.__testCreateAppStub(...args);
    `;
    const vueStubUrl = 'data:text/javascript;base64,' + Buffer.from(vueStubCode).toString('base64');
    const storeAbsUrl = pathToFileURL(fs.realpathSync('web_dashboard/mobile/store.js')).href;
    const rawAppJs = fs.readFileSync('web_dashboard/mobile/app.js', 'utf8')
        .replace("'./vendor/vue.esm-browser.prod.js'", JSON.stringify(vueStubUrl))
        .replace(/from '\.\/store\.js\?v=\d+'/, `from ${JSON.stringify(storeAbsUrl)}`);
    const appMod = await import('data:text/javascript;base64,' + Buffer.from(rawAppJs).toString('base64'));

    capturedSetup.loginUsername.value = 'admin';
    capturedSetup.loginPassword.value = 'secret';
    const pendingPwdLogin = capturedSetup.handlePasswordLogin();
    while (typeof resolveLogin !== 'function') await new Promise(r => setTimeout(r, 1));
    // 用户在密码请求等待期间切到「Token 直连」并保存
    capturedSetup.tokenInput.value = 'manual-token-kept';
    capturedSetup.handleSaveToken();
    assert.equal(capturedSetup.loggingIn.value, false, 'switching to manual token unlocks loggingIn immediately');
    resolveLogin({
        ok: true, status: 200,
        json: async () => ({ success: true, session_token: 'late-pwd-session', refresh_token: 'late-pwd-rt' }),
    });
    await pendingPwdLogin;
    assert.equal(storeMod.store.token, 'manual-token-kept', 'late password login 200 must NOT overwrite manual token');
    assert.equal(sessionStorage.getItem('pc_cli_token_source'), 'manual');

    // 15: Android bridge 原生续期在途期间用户保存 manual-new，迟到的 applyNativeToken 回调（含配对 reqId 与双参回调）严禁覆盖手动 Token
    const bridgePosts = [];
    globalThis.window.AndroidPcCliVoiceChannel = {
        postMessage: (raw) => bridgePosts.push(JSON.parse(raw)),
    };
    sockets.length = 0;
    storeMod.saveToken('native-old', { source: 'native' });
    storeMod.connectWs();
    assert.equal(sockets.length, 1);
    sockets[0].onopen();
    sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
    assert.equal(bridgePosts.length, 1);
    assert.equal(bridgePosts[0].action, 'refreshAuth');
    assert.ok(bridgePosts[0].reqId, 'refreshAuth must carry paired reqId');
    // 等待原生续期期间，用户在界面中手动保存 manual-new
    storeMod.saveToken('manual-new');
    assert.equal(storeMod.store.token, 'manual-new');
    // 旧原生续期回调迟到（先带 reqId 回调、再跟一次无 reqId 回调）
    storeMod.applyNativeToken('late-native', true, bridgePosts[0].reqId);
    storeMod.applyNativeToken('late-native', true);
    assert.equal(storeMod.store.token, 'manual-new', 'late native refresh callback must NOT overwrite manual-new');
    assert.equal(localStorage.getItem('pc_cli_client_token'), 'manual-new');

    // 15b: 「旧连接请求续期 → 4.5 秒兜底超时 → 用户保存 manual-new → 旧续期回调迟到」两条桥接形态均必须拒绝
    const realSetTimeout = globalThis.setTimeout;
    const realClearTimeout = globalThis.clearTimeout;
    let fallbackTimeoutFn = null;
    globalThis.setTimeout = (fn, ms, ...rest) => {
        if (ms === 4500) {
            fallbackTimeoutFn = fn;
            return 999001;
        }
        return realSetTimeout(fn, ms, ...rest);
    };
    globalThis.clearTimeout = (id) => {
        if (id === 999001) {
            fallbackTimeoutFn = null;
            return;
        }
        return realClearTimeout(id);
    };
    try {
        // 子路径 A：带配对 reqId 的迟到回调
        bridgePosts.length = 0;
        sockets.length = 0;
        storeMod.saveToken('native-timeout-A', { source: 'native' });
        storeMod.connectWs();
        sockets[0].onopen();
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        const reqIdA = bridgePosts[0].reqId;
        assert.equal(typeof fallbackTimeoutFn, 'function');
        // 触发 4.5s 兜底超时
        fallbackTimeoutFn();
        assert.equal(storeMod.store.wsState, 'auth_required');
        // 随后用户保存 manual-after-timeout-A
        storeMod.saveToken('manual-after-timeout-A');
        // 旧续期回调迟到（带 reqIdA）
        storeMod.applyNativeToken('late-native-A', true, reqIdA);
        assert.equal(storeMod.store.token, 'manual-after-timeout-A', 'paired reqId callback after timeout+switch must be rejected');

        // 子路径 B：兼容旧版 APK 无 reqId 双参回调（超时 → 切换 → 迟到双参回调）
        bridgePosts.length = 0;
        sockets.length = 0;
        storeMod.saveToken('native-timeout-B', { source: 'native' });
        storeMod.connectWs();
        sockets[0].onopen();
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        assert.equal(typeof fallbackTimeoutFn, 'function');
        fallbackTimeoutFn();
        assert.equal(storeMod.store.wsState, 'auth_required');
        storeMod.saveToken('manual-after-timeout-B');
        storeMod.applyNativeToken('late-native-B', true);
        assert.equal(storeMod.store.token, 'manual-after-timeout-B', 'legacy 2-arg callback after timeout+switch must be rejected');

        // 子路径 C：仅超时未切换凭证，迟到续期回调同样必须被拒绝
        bridgePosts.length = 0;
        sockets.length = 0;
        storeMod.saveToken('native-timeout-C', { source: 'native' });
        storeMod.connectWs();
        sockets[0].onopen();
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        const reqIdC = bridgePosts[0].reqId;
        fallbackTimeoutFn();
        assert.equal(storeMod.store.wsState, 'auth_required');
        storeMod.applyNativeToken('late-native-C', true, reqIdC);
        assert.equal(storeMod.store.token, 'native-timeout-C');
        assert.equal(storeMod.store.wsState, 'auth_required');

        // 子路径 D：A 续期超时 → 用户切换到 B → B 又发起新一轮续期 → 此时 A 的迟到无 ID 双参回调（或旧 reqId 回调）绝不可被认成 B 的响应，随后 B 的配对 reqId 正常生效
        bridgePosts.length = 0;
        sockets.length = 0;
        storeMod.saveToken('native-chain-A', { source: 'native' });
        storeMod.connectWs();
        sockets[0].onopen();
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        const reqIdChainA = bridgePosts[0].reqId;
        fallbackTimeoutFn();
        assert.equal(storeMod.store.wsState, 'auth_required');
        // 切换到 B，B 连接后也收到 auth.error 并发起新一轮续期
        storeMod.saveToken('native-chain-B', { source: 'native' });
        storeMod.connectWs();
        assert.equal(sockets.length, 2);
        sockets[1].onopen();
        sockets[1].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        assert.equal(bridgePosts.length, 2);
        const reqIdChainB = bridgePosts[1].reqId;
        assert.notEqual(reqIdChainA, reqIdChainB);
        // 此时 A 的无 ID 迟到双参回调与旧 reqId 回调先后到达，均必须被丢弃且不得破坏 B 的在途续期
        storeMod.applyNativeToken('late-from-A-no-id', true);
        storeMod.applyNativeToken('late-from-A-old-id', true, reqIdChainA);
        assert.equal(storeMod.store.token, 'native-chain-B', 'unattributed / stale A callbacks must NOT overwrite B');
        // 随后 B 的真实配对响应到达，正常更新并重连
        storeMod.applyNativeToken('fresh-for-B', true, reqIdChainB);
        assert.equal(storeMod.store.token, 'fresh-for-B');
        assert.equal(sockets.length, 3);
    } finally {
        globalThis.setTimeout = realSetTimeout;
        globalThis.clearTimeout = realClearTimeout;
        delete globalThis.window.AndroidPcCliVoiceChannel;
    }

    // 16: auth.ok 后等待 subscribe.ok 期间若切换凭证导致订阅等待器返回 false，严禁继续调用 fetchEventsIncremental 拉取旧 Bot 历史
    let eventsFetchCalls = [];
    globalThis.fetch = async (url, opts) => {
        if (url.includes('/events')) {
            eventsFetchCalls.push({ url, auth: (opts.headers || {}).Authorization });
        }
        return { ok: true, status: 200, json: async () => ({ success: true, bots: [], nodes: [], approvals: [], events: [] }) };
    };
    globalThis.WebSocket.OPEN = 1;
    sockets.length = 0;
    storeMod.saveToken('sub-cred-A');
    storeMod.store.activeBotId = 'bot_sub_old';
    storeMod.connectWs();
    sockets[0].readyState = 1;
    sockets[0].onopen();
    sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });
    assert.equal(sockets[0].sent.at(-1).type, 'subscribe');
    assert.equal(sockets[0].sent.at(-1).bot_id, 'bot_sub_old');
    // 尚未收到 subscribe.ok 时切换到新凭证 B（清理订阅等待器并 resolve(false)）
    storeMod.saveToken('sub-cred-B');
    await new Promise(r => setTimeout(r, 10));
    assert.equal(eventsFetchCalls.length, 0, 'cancelled subscribe waiter on auth.ok must NOT fetch old bot events');

    // 17: 全新 Android WebView 实例（_userExplicitOverride === false）下：
    //   (a) refreshAuth 4.5s 超时 → 带 reqId 迟到响应先被拒并清理待决记录 → 紧随其后的无 ID 注入仍必须被拒绝，严禁覆盖 auth_required
    //   (b) refreshAuth 按时成功后，后续主动预检产生的无 ID 热更新仍正常生效
    localStorage.clear();
    sessionStorage.clear();
    let freshTimeoutFn = null;
    globalThis.setTimeout = (fn, ms, ...rest) => {
        if (ms === 4500) {
            freshTimeoutFn = fn;
            return 999002;
        }
        return realSetTimeout(fn, ms, ...rest);
    };
    globalThis.clearTimeout = (id) => {
        if (id === 999002) {
            freshTimeoutFn = null;
            return;
        }
        return realClearTimeout(id);
    };
    try {
        const freshPosts = [];
        globalThis.window.AndroidPcCliVoiceChannel = {
            postMessage: (raw) => freshPosts.push(JSON.parse(raw)),
        };

        // (a) 超时且用户未手动切换凭证（_userExplicitOverride === false）时，先拒带 ID、再拒延迟无 ID 注入
        sockets.length = 0;
        const freshTimeoutMod = await import(`${storeAbsUrl}?fresh_android=1`);
        freshTimeoutMod.applyNativeToken('android-boot-tok', true);
        assert.equal(freshTimeoutMod.store.token, 'android-boot-tok');
        assert.equal(sockets.length, 1);
        sockets[0].onopen();
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        assert.equal(freshPosts.length, 1);
        const timedOutReqId = freshPosts[0].reqId;
        assert.equal(typeof freshTimeoutFn, 'function');
        freshTimeoutFn();
        assert.equal(freshTimeoutMod.store.wsState, 'auth_required');

        // 1) 带配对 reqId 的迟到回调先到达：被拒收并清理 _inflightNativeRefresh / _unsettledNativeRefreshIds
        freshTimeoutMod.applyNativeToken('late-compose-tok', true, timedOutReqId);
        assert.equal(freshTimeoutMod.store.token, 'android-boot-tok');
        assert.equal(freshTimeoutMod.store.wsState, 'auth_required');

        // 2) 稍后无 ID 注入（例如 Compose 观察器交错或外部无 ID 调用）到达：在未手动切换凭证情况下仍必须被拒绝！
        freshTimeoutMod.applyNativeToken('late-compose-tok', true);
        freshTimeoutMod.applyNativeToken('any-unpaired-after-timeout', true);
        assert.equal(freshTimeoutMod.store.token, 'android-boot-tok', 'delayed unpaired injection after timeout must NOT overwrite token');
        assert.equal(freshTimeoutMod.store.wsState, 'auth_required', 'delayed unpaired injection after timeout must NOT clear auth_required');
        assert.equal(sockets.length, 1, 'no reconnect socket may be opened by rejected unpaired injection');

        // 用户显式手动录入新 Token 后可立即恢复连接
        freshTimeoutMod.saveToken('user-explicit-recovery', { userInitiated: true });
        freshTimeoutMod.connectWs();
        assert.equal(freshTimeoutMod.store.token, 'user-explicit-recovery');
        assert.equal(sockets.length, 2);

        // (b) 正常未超时续期路径：带 reqId 续期成功并 auth.ok 后，后续 15 分钟主动预检的无 ID 新令牌可无缝热更新
        freshPosts.length = 0;
        sockets.length = 0;
        localStorage.clear();
        sessionStorage.clear();
        const freshHappyMod = await import(`${storeAbsUrl}?fresh_android=2`);
        freshHappyMod.applyNativeToken('boot-happy-tok', true);
        assert.equal(sockets.length, 1);
        sockets[0].onopen();
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        const happyReqId = freshPosts[0].reqId;
        freshHappyMod.applyNativeToken('renewed-happy-tok', true, happyReqId);
        assert.equal(freshHappyMod.store.token, 'renewed-happy-tok');
        assert.equal(sockets.length, 2);
        sockets[1].readyState = 1;
        sockets[1].onopen();
        sockets[1].onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });
        assert.equal(freshHappyMod.store.wsState, 'connected');
        // 后续主动预检注入全新 Token：热更新 store.token 且不断开已连接 WS
        freshHappyMod.applyNativeToken('proactive-hot-tok', true);
        assert.equal(freshHappyMod.store.token, 'proactive-hot-tok');
        assert.equal(freshHappyMod.store.wsState, 'connected');
        assert.equal(sockets.length, 2);
    } finally {
        globalThis.setTimeout = realSetTimeout;
        globalThis.clearTimeout = realClearTimeout;
        delete globalThis.window.AndroidPcCliVoiceChannel;
    }

    // 19: PC CLI 回复卡片外底部时间戳格式化与模板挂载契约（桌面 + 移动端）
    const refNow = new Date(2026, 11, 13, 18, 30, 0);
    const sameDayTs = new Date(2026, 11, 13, 7, 5, 9).getTime();
    const crossDayTs = new Date(2026, 11, 12, 23, 18, 4).getTime();
    const crossYearTs = new Date(2025, 0, 2, 9, 3, 7).getTime();
    assert.equal(appMod.formatMessageTimestamp(sameDayTs, refNow), '07:05:09');
    assert.equal(appMod.formatMessageTimestamp(crossDayTs, refNow), '12-12 23:18:04');
    assert.equal(appMod.formatMessageTimestamp(crossYearTs, refNow), '2025-01-02 09:03:07');
    assert.equal(appMod.formatFullMessageTimestamp(sameDayTs), '2026-12-13 07:05:09');
    assert.equal(appMod.formatMessageTimestamp(0, refNow), '');
    assert.equal(appMod.getLocalDayKey(refNow), '2026-12-13');

    storeMod.store.activeBotId = 'bot_ts_test';
    storeMod.setLocalActiveSession('bot_ts_test', 'sess_ts');
    storeMod.store.eventsBySession['bot_ts_test::sess_ts'] = [
        { seq_id: 1, bot_id: 'bot_ts_test', turn_id: 't1', session_id: 'sess_ts', event_type: 'user_message', payload: { text: 'hi' }, created_at: sameDayTs },
        { seq_id: 2, bot_id: 'bot_ts_test', turn_id: 't1', session_id: 'sess_ts', event_type: 'assistant_message', payload: { text: 'today reply' }, created_at: sameDayTs },
        { seq_id: 3, bot_id: 'bot_ts_test', turn_id: 't1', session_id: 'sess_ts', event_type: 'assistant_message', payload: { text: 'old reply' }, created_at: crossYearTs },
    ];
    capturedSetup.currentDayKey.value = '2026-12-13';
    let timelineItems = capturedSetup.activeTimeline.value;
    assert.equal(timelineItems.length, 3);
    assert.equal(timelineItems[0].kind, 'user');
    assert.equal(timelineItems[0].timeText, undefined, 'user bubble should not carry assistant timestamp');
    assert.equal(timelineItems[1].kind, 'assistant');
    assert.equal(timelineItems[1].timeText, '07:05:09', 'same-day assistant reply shows HH:mm:ss');
    assert.equal(timelineItems[2].timeText, '2025-01-02 09:03:07');
    assert.equal(timelineItems[2].fullTimeText, '2025-01-02 09:03:07');

    // 跨午夜响应式刷新：无新消息到达时，日期标记推进到次日应自动从 HH:mm:ss 切换为 MM-DD HH:mm:ss
    capturedSetup.currentDayKey.value = '2026-12-14';
    timelineItems = capturedSetup.activeTimeline.value;
    assert.equal(timelineItems[1].timeText, '12-13 07:05:09', 'cross-midnight rollover updates HH:mm:ss to MM-DD HH:mm:ss');

    const mobileHtml = fs.readFileSync('web_dashboard/mobile/index.html', 'utf8');
    const timeSpanMatches = mobileHtml.match(/class="msg-time"/g) || [];
    assert.equal(timeSpanMatches.length, 2, 'both desktop and mobile assistant cards must render .msg-time outside .msg-assistant');

    // 20: PC CLI 长 MD 原文复制 / 导出 .md 与 file:// 附件下载链接契约（桌面 + 移动端）
    assert.equal(appMod.parseFileUrlToPath('file:///Users/lilee/Projects/my%20report.md#L10-L20'), '/Users/lilee/Projects/my report.md');
    assert.equal(appMod.parseFileUrlToPath('file:///C:/Projects/out.pdf'), 'C:/Projects/out.pdf');
    assert.equal(appMod.parseFileUrlToPath('https://example.com/a.md'), '');
    const mdName = appMod.buildMarkdownFilename('运维助手/1', sameDayTs);
    assert.ok(mdName.startsWith('运维助手_1_20261213_070509') && mdName.endsWith('.md'), mdName);
    assert.equal((mobileHtml.match(/copyMessageMarkdown\(item\)/g) || []).length, 2, 'desktop + mobile copy MD button');
    assert.equal((mobileHtml.match(/downloadMessageMarkdown\(item\)/g) || []).length, 2, 'desktop + mobile download .md button');
    assert.equal((mobileHtml.match(/@click="handleStreamClick"/g) || []).length, 2, 'desktop + mobile file download click delegation');

    // Android WebView 原生保存桥接契约：存在 AndroidPcCliVoiceChannel 时导出 .md 走 saveTextFile
    const androidSaveCalls = [];
    globalThis.window.AndroidPcCliVoiceChannel = {
        postMessage: (raw) => androidSaveCalls.push(JSON.parse(raw)),
    };
    try {
        capturedSetup.downloadMessageMarkdown({ rawText: '# Android MD', createdAt: sameDayTs });
        assert.equal(androidSaveCalls.length, 1);
        assert.equal(androidSaveCalls[0].action, 'saveTextFile');
        assert.equal(androidSaveCalls[0].content, '# Android MD');
        assert.ok(androidSaveCalls[0].filename.endsWith('.md'));
    } finally {
        delete globalThis.window.AndroidPcCliVoiceChannel;
    }

    const ktPath = 'app/android/app/src/main/java/com/liteagent/mobile/ui/pcbots/PcBotsScreen.kt';
    if (fs.existsSync(ktPath)) {
        const ktSrc = fs.readFileSync(ktPath, 'utf8');
        assert.ok(ktSrc.includes('setDownloadListener'), 'Android WebView must register DownloadListener');
        assert.ok(ktSrc.includes('"saveTextFile"'), 'Android bridge must handle saveTextFile for .md export');
    }

    // 21: Android Pocket ID 原生凭据仅内存隔离、手动 Token 隔离、HTTP 401 + WS auth.error 并发、403 与 401 行为验证
    localStorage.clear();
    sessionStorage.clear();
    // (a) 模拟旧版 APK 遗留的未标记 localStorage 原生凭据，在存在 AndroidPcCliVoiceChannel 时启动即清除且不读取
    localStorage.setItem('pc_cli_client_token', 'legacy-leaked-pocket-id-tok');
    sessionStorage.setItem('pc_cli_token_source', 'manual');
    const nativeBridgePosts = [];
    globalThis.window.AndroidPcCliVoiceChannel = {
        postMessage: (raw) => nativeBridgePosts.push(JSON.parse(raw)),
    };
    try {
        sockets.length = 0;
        const pocketMod = await import(`${storeAbsUrl}?pocket_iso=1`);
        assert.equal(pocketMod.store.token, '', 'unmarked legacy native residue must be purged on startup');
        assert.equal(localStorage.getItem('pc_cli_client_token'), null, 'legacy residue must be removed from localStorage');
        assert.equal(pocketMod.getPersistedManualToken(), '');

        // 原生注入 Pocket ID 短期凭据：仅保存在 JS 内存，严禁写入 localStorage / sessionStorage
        pocketMod.applyNativeToken('pocket-id-short-tok-1', true);
        assert.equal(pocketMod.store.token, 'pocket-id-short-tok-1');
        assert.equal(localStorage.getItem('pc_cli_client_token'), null, 'Pocket ID native token MUST NOT persist to localStorage');
        assert.equal(sessionStorage.getItem('pc_cli_token_source'), null, 'Pocket ID native token MUST NOT write sessionStorage');
        assert.equal(pocketMod.getPersistedManualToken(), '');
        assert.equal(sockets.length, 1);

        // 也验证模块加载前通过 window.__pcCliPendingNativeToken 内存注入同样不落盘
        globalThis.window.__pcCliPendingNativeToken = { token: 'pending-mem-tok', refreshedOk: true };
        const pendingMod = await import(`${storeAbsUrl}?pocket_iso=2`);
        assert.equal(pendingMod.store.token, 'pending-mem-tok');
        assert.equal(localStorage.getItem('pc_cli_client_token'), null);
        assert.equal(globalThis.window.__pcCliPendingNativeToken, undefined);

        // (b) 手动 Token 模式：独立保留 localStorage 持久化；鉴权失败不请求原生续期，也不被 mismatch/unpaired 回调覆盖
        nativeBridgePosts.length = 0;
        sockets.length = 0;
        pocketMod.saveToken('manual-wrong-tok', { source: 'manual', userInitiated: true });
        assert.equal(pocketMod.store.token, 'manual-wrong-tok');
        assert.equal(localStorage.getItem('pc_cli_client_token'), 'manual-wrong-tok');
        assert.equal(localStorage.getItem('pc_cli_manual_token_persisted'), '1');
        assert.equal(pocketMod.getPersistedManualToken(), 'manual-wrong-tok');

        // 手动 Token 遇到 WS auth.error 与 HTTP 401 时，绝不触发 AndroidPcCliVoiceChannel refreshAuth
        pocketMod.connectWs();
        sockets[0].onopen();
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        assert.equal(nativeBridgePosts.length, 0, 'manual token WS failure must NOT post refreshAuth');
        assert.equal(pocketMod.store.wsState, 'auth_required');

        globalThis.fetch = async () => ({ ok: false, status: 401, json: async () => ({ error: 'unauthorized' }) });
        await assert.rejects(pocketMod.fetchBots(), /鉴权失败/);
        assert.equal(nativeBridgePosts.length, 0, 'manual token HTTP 401 must NOT post refreshAuth');

        // 即使有未配对的原生注入或失败回调到达，也绝不覆盖当前手动 Token
        pocketMod.applyNativeToken('should-not-replace-manual', true);
        pocketMod.applyNativeToken('should-not-replace-on-false', false, 'nonexistent_req', 'mismatch');
        assert.equal(pocketMod.store.token, 'manual-wrong-tok');
        assert.equal(localStorage.getItem('pc_cli_client_token'), 'manual-wrong-tok');

        // 重载后，显式标记的手动 Token 应保留（区别于历史未标记原生残留）
        const reloadManualMod = await import(`${storeAbsUrl}?pocket_iso=3`);
        assert.equal(reloadManualMod.store.token, 'manual-wrong-tok');
        assert.equal(reloadManualMod.getPersistedManualToken(), 'manual-wrong-tok');

        // (c) 并发 HTTP 401 + WS auth.error（正向与反向）共用同一个 pending 请求，禁止提前清除状态或丢弃成功回调
        localStorage.clear();
        sessionStorage.clear();
        nativeBridgePosts.length = 0;
        sockets.length = 0;
        const concMod = await import(`${storeAbsUrl}?pocket_iso=4`);
        concMod.applyNativeToken('native-conc-1', true);
        assert.equal(sockets.length, 1);
        sockets[0].onopen();
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });
        assert.equal(concMod.store.wsState, 'connected');

        let botsCalls = 0;
        globalThis.fetch = async (url, opts) => {
            const auth = (opts.headers || {}).Authorization;
            if (url.endsWith('/bots')) {
                botsCalls += 1;
                if (auth === 'Bearer native-conc-1') {
                    return { ok: false, status: 401, json: async () => ({ error: 'expired' }) };
                }
                if (auth === 'Bearer native-conc-2') {
                    return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b_ok', status: 'idle' }] }) };
                }
            }
            return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], approvals: [] }) };
        };

        // 1) HTTP 401 先触发原生续期，在回调未到达前 WS 收到 auth.error
        const pendingFetch = concMod.fetchBots();
        await new Promise(r => setTimeout(r, 10));
        assert.equal(nativeBridgePosts.length, 1);
        assert.equal(nativeBridgePosts[0].action, 'refreshAuth');
        assert.equal(nativeBridgePosts[0].failedToken, 'native-conc-1');
        const concReqId = nativeBridgePosts[0].reqId;

        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        assert.equal(nativeBridgePosts.length, 1, 'concurrent WS auth.error MUST share existing pending refresh');
        assert.notEqual(concMod.store.wsState, 'auth_required', 'concurrent WS auth.error MUST NOT clear pending or flip auth_required');

        // 原生续期成功返回 -> HTTP 重试成功、WS 使用新令牌重连、且新令牌仍不写入 localStorage
        concMod.applyNativeToken('native-conc-2', true, concReqId, 'renewed');
        const botsRes = await pendingFetch;
        assert.equal(botsRes.length, 1);
        assert.equal(botsRes[0].bot_id, 'b_ok');
        assert.equal(concMod.store.token, 'native-conc-2');
        assert.equal(localStorage.getItem('pc_cli_client_token'), null);
        assert.equal(sockets.length, 2);
        sockets[1].onopen();
        assert.equal(sockets[1].sent[0].token, 'native-conc-2');
        sockets[1].onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });

        // 2) 反向顺序：WS auth.error 先触发，随后 HTTP 401 并发到达，共用同一个 pending 请求
        nativeBridgePosts.length = 0;
        globalThis.fetch = async (url, opts) => {
            const auth = (opts.headers || {}).Authorization;
            if (url.endsWith('/bots') && auth === 'Bearer native-conc-2') {
                return { ok: false, status: 401, json: async () => ({ error: 'expired' }) };
            }
            if (url.endsWith('/bots') && auth === 'Bearer native-conc-3') {
                return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b_ok_3', status: 'idle' }] }) };
            }
            return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], approvals: [] }) };
        };
        sockets[1].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
        assert.equal(nativeBridgePosts.length, 1);
        const revReqId = nativeBridgePosts[0].reqId;
        const pendingRevFetch = concMod.fetchBots();
        await new Promise(r => setTimeout(r, 10));
        assert.equal(nativeBridgePosts.length, 1, 'concurrent HTTP 401 MUST join WS pending refresh');
        concMod.applyNativeToken('native-conc-3', true, revReqId, 'renewed');
        const revBots = await pendingRevFetch;
        assert.equal(revBots[0].bot_id, 'b_ok_3');
        assert.equal(concMod.store.token, 'native-conc-3');
        assert.equal(localStorage.getItem('pc_cli_client_token'), null);

        // (d) 原生模式下：普通权限不足 403 不得清除会话或触发 refreshAuth；明确 invalid 401 清理内存会话且不弹网页 Token 框
        nativeBridgePosts.length = 0;
        globalThis.fetch = async () => ({ ok: false, status: 403, json: async () => ({ error: '普通权限不足' }) });
        await assert.rejects(concMod.fetchBots(), /普通权限不足/);
        assert.equal(nativeBridgePosts.length, 0, 'HTTP 403 in native mode must NOT trigger refreshAuth');
        assert.equal(concMod.store.token, 'native-conc-3', 'HTTP 403 must NOT clear native session token');
        assert.notEqual(concMod.store.wsState, 'auth_required', 'HTTP 403 must NOT force web login modal');

        // 明确 invalid 401
        globalThis.fetch = async () => ({ ok: false, status: 401, json: async () => ({ error: 'revoked' }) });
        const invFetch = concMod.fetchBots();
        await new Promise(r => setTimeout(r, 10));
        assert.equal(nativeBridgePosts.length, 1);
        concMod.applyNativeToken('', false, nativeBridgePosts[0].reqId, 'invalid');
        await assert.rejects(invFetch, /会话已过期/);
        assert.equal(concMod.store.token, '');
        assert.equal(concMod.store.wsState, 'auth_required');
        assert.equal(concMod.store.nativeAuthInvalid, true);
        assert.equal(localStorage.getItem('pc_cli_client_token'), null);

        // (e) HTTP 401 原生续期 pending 期间收到迟到的 WS auth.ok，不得清除 pending 状态、定时器或丢弃成功回调
        localStorage.clear();
        sessionStorage.clear();
        nativeBridgePosts.length = 0;
        sockets.length = 0;
        const authOkMod = await import(`${storeAbsUrl}?pocket_iso=5`);
        authOkMod.applyNativeToken('native-authok-1', true);
        assert.equal(sockets.length, 1);
        sockets[0].onopen();
        globalThis.fetch = async (url, opts) => {
            const auth = (opts.headers || {}).Authorization;
            if (url.endsWith('/bots') && auth === 'Bearer native-authok-1') {
                return { ok: false, status: 401, json: async () => ({ error: 'expired' }) };
            }
            if (url.endsWith('/bots') && auth === 'Bearer native-authok-2') {
                return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b_authok', status: 'idle' }] }) };
            }
            return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], approvals: [] }) };
        };
        const pendingBeforeAuthOk = authOkMod.fetchBots();
        await new Promise(r => setTimeout(r, 10));
        assert.equal(nativeBridgePosts.length, 1);
        const authOkReqId = nativeBridgePosts[0].reqId;

        // 迟到的 WS auth.ok 在原生续期 pending 期间到达
        sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });
        // 原生续期随后成功返回新令牌：绝不得因为中间收到 auth.ok 而被丢弃
        authOkMod.applyNativeToken('native-authok-2', true, authOkReqId, 'renewed');
        const authOkBots = await pendingBeforeAuthOk;
        assert.equal(authOkBots[0].bot_id, 'b_authok');
        assert.equal(authOkMod.store.token, 'native-authok-2');
        assert.equal(sockets.length, 2);
        sockets[1].onopen();
        assert.equal(sockets[1].sent[0].token, 'native-authok-2');

        // (f) transient_failure 保留原生凭据、不进入 auth_required，允许网络恢复后同一 Token 有限次重试并成功，超出上限后停止循环
        localStorage.clear();
        sessionStorage.clear();
        nativeBridgePosts.length = 0;
        sockets.length = 0;
        const origSetTimeoutTrans = globalThis.setTimeout;
        globalThis.setTimeout = (fn, ms, ...rest) => {
            // 抑制 2s+ 的 WS 自动重连定时器防止测试进程挂起或干扰手工步骤，4500ms 兜底定时器照常交由测试控制
            if (ms >= 1000 && ms !== 4500) return 999888;
            return origSetTimeoutTrans(fn, ms, ...rest);
        };
        try {
            const transMod = await import(`${storeAbsUrl}?pocket_iso=6`);
            transMod.applyNativeToken('native-trans-1', true);
            sockets[0].onopen();
            sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });

            globalThis.fetch = async (url, opts) => {
                const auth = (opts.headers || {}).Authorization;
                if (url.endsWith('/bots') && auth === 'Bearer native-trans-1') {
                    return { ok: false, status: 401, json: async () => ({ error: 'expired' }) };
                }
                if (url.endsWith('/bots') && auth === 'Bearer native-trans-2') {
                    return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b_trans_ok', status: 'idle' }] }) };
                }
                return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], approvals: [] }) };
            };

            // 1) 第 1 次遇到临时网络故障 -> 保留 native-trans-1，不进入 auth_required
            const transFetch1 = transMod.fetchBots();
            await new Promise(r => setTimeout(r, 10));
            assert.equal(nativeBridgePosts.length, 1);
            transMod.applyNativeToken('native-trans-1', false, nativeBridgePosts[0].reqId, 'transient_failure');
            await assert.rejects(transFetch1, /网络暂时不可用/);
            assert.equal(transMod.store.token, 'native-trans-1', 'transient_failure must preserve native token');
            assert.notEqual(transMod.store.wsState, 'auth_required', 'transient_failure must NOT enter auth_required');
            assert.equal(transMod.store.nativeAuthInvalid, false);

            // 2) 网络恢复后，同一 Token 可再次发起续期并成功拿到 native-trans-2
            const transFetch2 = transMod.fetchBots();
            await new Promise(r => setTimeout(r, 10));
            assert.equal(nativeBridgePosts.length, 2, 'same token MUST be allowed to retry refresh after transient_failure');
            transMod.applyNativeToken('native-trans-2', true, nativeBridgePosts[1].reqId, 'renewed');
            const transBotsOk = await transFetch2;
            assert.equal(transBotsOk[0].bot_id, 'b_trans_ok');
            assert.equal(transMod.store.token, 'native-trans-2');

            // 3) 连续 transient_failure 达到上限 (3 次) 后停止无界重试，避免死循环
            nativeBridgePosts.length = 0;
            globalThis.fetch = async () => ({ ok: false, status: 401, json: async () => ({ error: 'expired' }) });
            for (let attempt = 0; attempt < 3; attempt++) {
                const p = transMod.fetchBots();
                await new Promise(r => setTimeout(r, 10));
                assert.equal(nativeBridgePosts.length, attempt + 1);
                transMod.applyNativeToken('native-trans-2', false, nativeBridgePosts[attempt].reqId, 'transient_failure');
                await assert.rejects(p, /网络暂时不可用/);
            }
            const blockedFetch = transMod.fetchBots();
            await assert.rejects(blockedFetch, /网络暂时不可用/);
            assert.equal(nativeBridgePosts.length, 3, 'bounded transient retries must cap at MAX_NATIVE_TRANSIENT_RETRIES');
            transMod.saveToken('', { source: 'native' });

            // 4) 达到上限后 WS 重连收到 auth.error：保持 disconnected，禁止进入 auth_required；触发 online 后重置计数并受控重连、可恢复续期
            const origAddWinListener = globalThis.window.addEventListener;
            const winListeners = {};
            globalThis.window.addEventListener = (type, fn) => {
                (winListeners[type] ||= []).push(fn);
            };
            try {
                localStorage.clear();
                sessionStorage.clear();
                nativeBridgePosts.length = 0;
                sockets.length = 0;
                const capMod = await import(`${storeAbsUrl}?pocket_iso=7`);
                capMod.applyNativeToken('native-cap-1', true);
                assert.equal(sockets.length, 1);
                sockets[0].onopen();
                sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });

                globalThis.fetch = async () => ({ ok: false, status: 401, json: async () => ({ error: 'expired' }) });
                for (let attempt = 0; attempt < 3; attempt++) {
                    const p = capMod.fetchBots();
                    await new Promise(r => setTimeout(r, 10));
                    assert.equal(nativeBridgePosts.length, attempt + 1);
                    capMod.applyNativeToken('native-cap-1', false, nativeBridgePosts[attempt].reqId, 'transient_failure');
                    await assert.rejects(p, /网络暂时不可用/);
                }
                assert.equal(capMod.store.wsState, 'disconnected');

                // 达到上限后 WS 收到 auth.error：不得触发新 refreshAuth，也不得进入 auth_required
                capMod.connectWs();
                assert.equal(sockets.length, 2);
                sockets[1].onopen();
                sockets[1].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
                assert.equal(nativeBridgePosts.length, 3, 'capped WS auth.error must NOT post refreshAuth');
                assert.equal(capMod.store.wsState, 'disconnected', 'capped WS auth.error must stay disconnected, never auth_required');
                assert.equal(capMod.store.token, 'native-cap-1', 'capped WS auth.error must preserve native token');
                assert.equal(capMod.store.nativeAuthInvalid, false);

                // 网络恢复触发 online 事件（连续触发两次验证不重复建连）：重置计数、受控重连、并允许重新续期成功
                assert.ok(Array.isArray(winListeners.online) && winListeners.online.length > 0);
                winListeners.online.forEach(fn => fn());
                winListeners.online.forEach(fn => fn());
                assert.equal(sockets.length, 3, 'online recovery opens exactly one controlled reconnect socket');

                globalThis.fetch = async (url, opts) => {
                    if (url.endsWith('/bots') && (opts.headers || {}).Authorization === 'Bearer native-cap-2') {
                        return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b_cap_recovered', status: 'idle' }] }) };
                    }
                    return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], approvals: [] }) };
                };
                sockets[2].onopen();
                sockets[2].onmessage({ data: JSON.stringify({ type: 'auth.error' }) });
                assert.equal(nativeBridgePosts.length, 4, 'online recovery must reset transient cap and allow refreshAuth again');
                capMod.applyNativeToken('native-cap-2', true, nativeBridgePosts[3].reqId, 'renewed');
                assert.equal(capMod.store.token, 'native-cap-2');
                assert.equal(sockets.length, 4);
                sockets[3].onopen();
                sockets[3].onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });
                assert.equal(capMod.store.wsState, 'connected');
                const recoveredBots = await capMod.fetchBots();
                assert.equal(recoveredBots[0].bot_id, 'b_cap_recovered');
                capMod.saveToken('', { source: 'native' });
            } finally {
                globalThis.window.addEventListener = origAddWinListener;
            }
        } finally {
            globalThis.setTimeout = origSetTimeoutTrans;
        }
    } finally {
        delete globalThis.window.AndroidPcCliVoiceChannel;
        delete globalThis.window.__pcCliPendingNativeToken;
    }

    // 22: 原生 WebView 启动时主动拉取首屏令牌（awaitNativeInitialToken）与跳过无意义 /passkey/session 探测
    localStorage.clear();
    sessionStorage.clear();
    const initBridgePosts = [];
    const initFetchCalls = [];
    const origFetchBeforeInit = globalThis.fetch;
    globalThis.window.AndroidPcCliVoiceChannel = {
        postMessage: (raw) => initBridgePosts.push(JSON.parse(raw)),
    };
    try {
        sockets.length = 0;
        // (a) 首屏尚无 token 时，awaitNativeInitialToken 向原生发 requestAuthSnapshot，收到令牌后立即唤醒，且 ensurePasskeySession 不打 /passkey/session
        const initMod = await import(`${storeAbsUrl}?pocket_iso=8`);
        assert.equal(initMod.store.token, '');
        globalThis.fetch = async (url, opts = {}) => {
            initFetchCalls.push({ url: String(url), auth: (opts.headers || {}).Authorization || '' });
            if (String(url).endsWith('/bots')) {
                return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b_init_ok', status: 'idle' }] }) };
            }
            return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], approvals: [] }) };
        };

        const waitBoot = initMod.awaitNativeInitialToken(1000);
        assert.equal(initBridgePosts.length, 1);
        assert.equal(initBridgePosts[0].action, 'requestAuthSnapshot');
        initMod.applyNativeToken('native-boot-tok-1', true);
        const resolvedBootTok = await waitBoot;
        assert.equal(resolvedBootTok, 'native-boot-tok-1');
        assert.equal(initMod.store.token, 'native-boot-tok-1');
        assert.equal(localStorage.getItem('pc_cli_client_token'), null);

        await initMod.ensurePasskeySession({ force: true });
        assert.equal(
            initFetchCalls.filter((c) => c.url.includes('/passkey/session')).length,
            0,
            'native WebView must NOT probe /auth/passkey/session'
        );
        const firstBots = await initMod.fetchBots();
        assert.equal(firstBots[0].bot_id, 'b_init_ok');
        assert.equal(initFetchCalls.at(-1).auth, 'Bearer native-boot-tok-1');

        // (b) 尚无登录会话时，原生返回 snapshot_empty：立即结束启动等待，且不误入 auth_required
        localStorage.clear();
        sessionStorage.clear();
        initBridgePosts.length = 0;
        initFetchCalls.length = 0;
        sockets.length = 0;
        const emptyMod = await import(`${storeAbsUrl}?pocket_iso=9`);
        const waitEmpty = emptyMod.awaitNativeInitialToken(1000);
        assert.equal(initBridgePosts.length, 1);
        assert.equal(initBridgePosts[0].action, 'requestAuthSnapshot');
        emptyMod.applyNativeToken('', false, '', 'snapshot_empty');
        const resolvedEmpty = await waitEmpty;
        assert.equal(resolvedEmpty, '');
        assert.equal(emptyMod.store.token, '');
        assert.notEqual(emptyMod.store.wsState, 'auth_required', 'snapshot_empty must NOT trigger premature auth_required modal');
        await emptyMod.ensurePasskeySession({ force: true });
        assert.equal(initFetchCalls.filter((c) => c.url.includes('/passkey/session')).length, 0);

        // (c) 原生未在超时窗口内响应时，awaitNativeInitialToken 兜底超时安全返回空串，不阻塞首屏渲染
        const timeoutRes = await emptyMod.awaitNativeInitialToken(15);
        assert.equal(timeoutRes, '');

        // (d) app.js 启动序列与 index.html 资源版本契约
        const rawMobileApp = fs.readFileSync('web_dashboard/mobile/app.js', 'utf8');
        const idxAwait = rawMobileApp.indexOf('await awaitNativeInitialToken();');
        const idxResolveWeb = rawMobileApp.indexOf('await resolveWebInitialPasskey();', idxAwait);
        const idxComplete = rawMobileApp.indexOf('await completeInitialStartup();', idxResolveWeb);
        assert.ok(idxAwait > 0 && idxResolveWeb > idxAwait && idxComplete > idxResolveWeb, 'app.js must run awaitNativeInitialToken -> resolveWebInitialPasskey -> completeInitialStartup');
        assert.ok(rawMobileApp.includes("from './store.js?v=29'"), 'app.js must reference bumped store.js?v=29');
        assert.ok(mobileHtml.includes('./app.js?v=39'), 'index.html must reference bumped app.js?v=39');
    } finally {
        globalThis.fetch = origFetchBeforeInit;
        delete globalThis.window.AndroidPcCliVoiceChannel;
        delete globalThis.window.__pcCliPendingNativeToken;
    }

    // 23: 完整 app.js 启动编排端到端回归（真实 Vue 3 reactive/watch + onMounted + store.js）
    const realVueUrl = pathToFileURL(fs.realpathSync('web_dashboard/mobile/vendor/vue.esm-browser.prod.js')).href;
    const vueMountedWrapperCode = `
      import * as realVue from ${JSON.stringify(realVueUrl)};
      export const { ref, reactive, computed, watch, nextTick, createApp } = realVue;
      export const onMounted = (fn) => {
        if (typeof globalThis.__testPushMountedHook === 'function') globalThis.__testPushMountedHook(fn);
      };
      export const onUnmounted = (fn) => {
        if (typeof globalThis.__testPushUnmountedHook === 'function') globalThis.__testPushUnmountedHook(fn);
      };
    `;
    const vueMountedWrapperUrl = 'data:text/javascript;base64,' + Buffer.from(vueMountedWrapperCode).toString('base64');
    const rawMobileAppSource = fs.readFileSync('web_dashboard/mobile/app.js', 'utf8');

    const origFetchStartup = globalThis.fetch;
    const origSetTimeoutStartup = globalThis.setTimeout;
    const origAddDocListenerStartup = globalThis.document.addEventListener;
    const origRemoveDocListenerStartup = globalThis.document.removeEventListener;
    const origAddWinListenerStartup = globalThis.window.addEventListener;
    const origRemoveWinListenerStartup = globalThis.window.removeEventListener;
    globalThis.window.innerWidth = 1280;
    globalThis.window.location.search = '';
    globalThis.window.location.hash = '';

    const bootMobileApp = async (tag) => {
        const mountedHooks = [];
        const unmountedHooks = [];
        const docListeners = {};
        globalThis.document.addEventListener = (evt, fn) => {
            (docListeners[evt] ||= []).push(fn);
        };
        globalThis.document.removeEventListener = () => {};
        globalThis.window.addEventListener = () => {};
        globalThis.window.removeEventListener = () => {};
        globalThis.__testPushMountedHook = (fn) => mountedHooks.push(fn);
        globalThis.__testPushUnmountedHook = (fn) => unmountedHooks.push(fn);
        const modStoreUrl = `${storeAbsUrl}?app_boot=${tag}`;
        const isolatedStore = await import(modStoreUrl);
        const patchedApp = rawMobileAppSource
            .replace("'./vendor/vue.esm-browser.prod.js'", JSON.stringify(vueMountedWrapperUrl))
            .replace(/from '\.\/store\.js\?v=\d+'/, `from ${JSON.stringify(modStoreUrl)}`)
            .replace("app.mount('#app');", 'globalThis.__TEST_BOOT_APP_SETUP__ = app._component.setup;');
        await import('data:text/javascript;base64,' + Buffer.from(patchedApp).toString('base64'));
        const vm = globalThis.__TEST_BOOT_APP_SETUP__();
        return {
            vm,
            storeMod: isolatedStore,
            docListeners,
            runMounted: () => Promise.all(mountedHooks.map((fn) => fn())),
            cleanup: () => { unmountedHooks.forEach((fn) => { try { fn(); } catch (_) {} }); },
        };
    };

    const makeAuthMockFetch = (expectedToken, fetchLog) => async (url, opts = {}) => {
        const urlStr = String(url);
        const auth = (opts && opts.headers && opts.headers.Authorization) || '';
        fetchLog.push({ url: urlStr, auth });
        if (auth !== `Bearer ${expectedToken}`) {
            return { ok: false, status: 401, json: async () => ({ error: 'unauthorized' }) };
        }
        if (urlStr.includes('/nodes')) return { ok: true, status: 200, json: async () => ({ success: true, nodes: [{ node_id: 'n1', status: 'online' }] }) };
        if (urlStr.includes('/bots')) return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b1', status: 'idle' }] }) };
        if (urlStr.includes('/approvals')) return { ok: true, status: 200, json: async () => ({ success: true, approvals: [] }) };
        if (urlStr.includes('/models')) return { ok: true, status: 200, json: async () => ({ success: true, models: ['gpt-5.4'], default_model: 'gpt-5.4' }) };
        return { ok: true, status: 200, json: async () => ({ success: true, sessions: [], active_session_id: null, total: 0, has_more: false, events: [] }) };
    };

    try {
        // 23(a): 原生正常启动（requestAuthSnapshot 及时注入令牌）-> 首屏全量鉴权加载，仅建立 1 次 WS，零关闭重连
        {
            localStorage.clear();
            sessionStorage.clear();
            sockets.length = 0;
            const bridgePosts = [];
            const fetchLog = [];
            globalThis.window.AndroidPcCliVoiceChannel = { postMessage: (raw) => bridgePosts.push(JSON.parse(raw)) };
            globalThis.fetch = makeAuthMockFetch('native-ok-23a', fetchLog);
            const appCtx = await bootMobileApp('23a');
            try {
                const mountedP = appCtx.runMounted();
                await Promise.resolve();
                assert.equal(bridgePosts.length, 1);
                assert.equal(bridgePosts[0].action, 'requestAuthSnapshot');
                assert.equal(fetchLog.length, 0, 'no fetch before native initial token resolves');

                appCtx.storeMod.applyNativeToken('native-ok-23a', true);
                await mountedP;
                await new Promise((r) => setTimeout(r, 15));

                assert.equal(sockets.length, 1, 'normal native startup must create exactly 1 WebSocket');
                assert.equal(sockets[0].closed, false, 'the single startup WebSocket must NOT be closed/replaced');
                assert.equal(fetchLog.filter((c) => c.url.includes('/passkey/session')).length, 0);
                for (const pathPart of ['/nodes', '/bots', '/approvals', '/models']) {
                    const hit = fetchLog.find((c) => c.url.includes(pathPart));
                    assert.ok(hit, `expected startup call to ${pathPart}`);
                    assert.equal(hit.auth, 'Bearer native-ok-23a');
                }
                assert.deepEqual(appCtx.storeMod.store.models, ['gpt-5.4']);
                assert.equal(appCtx.vm.showTokenModal.value, false);
                assert.equal(localStorage.getItem('pc_cli_client_token'), null);
            } finally {
                appCtx.cleanup();
                delete globalThis.window.AndroidPcCliVoiceChannel;
            }
        }

        // 23(b): 原生返回 snapshot_empty -> 业务请求数为 0、WS 建连数为 0、保持非 auth_required 且不弹登录框；迟到凭据到达后完整初始化（含 models）且仅 1 次 WS
        {
            localStorage.clear();
            sessionStorage.clear();
            sockets.length = 0;
            const bridgePosts = [];
            const fetchLog = [];
            globalThis.window.AndroidPcCliVoiceChannel = { postMessage: (raw) => bridgePosts.push(JSON.parse(raw)) };
            globalThis.fetch = makeAuthMockFetch('late-empty-tok-23b', fetchLog);
            const appCtx = await bootMobileApp('23b');
            try {
                const mountedP = appCtx.runMounted();
                await Promise.resolve();
                appCtx.storeMod.applyNativeToken('', false, '', 'snapshot_empty');
                await mountedP;
                await new Promise((r) => setTimeout(r, 15));

                assert.equal(fetchLog.length, 0, 'snapshot_empty MUST NOT send /nodes, /bots, /approvals, /models, or /passkey/session');
                assert.equal(sockets.length, 0, 'snapshot_empty MUST NOT open WebSocket');
                assert.notEqual(appCtx.storeMod.store.wsState, 'auth_required');
                assert.equal(appCtx.vm.showTokenModal.value, false, 'snapshot_empty must NOT open web login modal');

                // 可见性事件同样不得触发未认证请求
                for (const visHandler of (appCtx.docListeners.visibilitychange || [])) {
                    visHandler();
                }
                await Promise.resolve();
                assert.equal(fetchLog.length, 0, 'visibilitychange while waiting must NOT send unauthenticated requests');
                assert.equal(sockets.length, 0);

                // 迟到的有效原生凭据到达 -> 自动完成唯一一次完整初始化（含 models）与单次 WS 建连
                appCtx.storeMod.applyNativeToken('late-empty-tok-23b', true);
                await new Promise((r) => setTimeout(r, 25));

                assert.equal(sockets.length, 1, 'late credential after snapshot_empty must open exactly 1 WebSocket');
                assert.equal(sockets[0].closed, false);
                assert.equal(fetchLog.length > 0, true);
                assert.ok(fetchLog.every((c) => c.auth === 'Bearer late-empty-tok-23b'), 'all late-init requests must carry Bearer token');
                for (const pathPart of ['/nodes', '/bots', '/approvals', '/models']) {
                    assert.ok(fetchLog.some((c) => c.url.includes(pathPart)), `late init must fetch ${pathPart}`);
                }
                assert.deepEqual(appCtx.storeMod.store.models, ['gpt-5.4']);
                assert.equal(appCtx.vm.showTokenModal.value, false);
                assert.equal(localStorage.getItem('pc_cli_client_token'), null);
            } finally {
                appCtx.cleanup();
                delete globalThis.window.AndroidPcCliVoiceChannel;
            }
        }

        // 23(c): 原生请求超过 2 秒超时 -> 与 snapshot_empty 相同保护（0 请求、0 WS、不入 auth_required、不弹框）；迟到凭据到达后完整初始化
        {
            localStorage.clear();
            sessionStorage.clear();
            sockets.length = 0;
            const bridgePosts = [];
            const fetchLog = [];
            let timeout2000Cb = null;
            globalThis.window.AndroidPcCliVoiceChannel = { postMessage: (raw) => bridgePosts.push(JSON.parse(raw)) };
            globalThis.fetch = makeAuthMockFetch('late-timeout-tok-23c', fetchLog);
            globalThis.setTimeout = (fn, ms, ...rest) => {
                if (ms === 2000) {
                    timeout2000Cb = fn;
                    return 998002;
                }
                return origSetTimeoutStartup(fn, ms, ...rest);
            };
            const appCtx = await bootMobileApp('23c');
            try {
                const mountedP = appCtx.runMounted();
                await Promise.resolve();
                assert.equal(typeof timeout2000Cb, 'function', 'awaitNativeInitialToken must arm 2000ms timer');
                timeout2000Cb();
                await mountedP;
                await new Promise((r) => setTimeout(r, 15));

                assert.equal(fetchLog.length, 0, 'timeout MUST NOT send unauthenticated business requests');
                assert.equal(sockets.length, 0, 'timeout MUST NOT open WebSocket');
                assert.notEqual(appCtx.storeMod.store.wsState, 'auth_required');
                assert.equal(appCtx.vm.showTokenModal.value, false);

                // 恢复定时器后交付迟到有效凭据
                appCtx.storeMod.applyNativeToken('late-timeout-tok-23c', true);
                await new Promise((r) => setTimeout(r, 25));

                assert.equal(sockets.length, 1);
                assert.equal(sockets[0].closed, false);
                assert.ok(fetchLog.every((c) => c.auth === 'Bearer late-timeout-tok-23c'));
                for (const pathPart of ['/nodes', '/bots', '/approvals', '/models']) {
                    assert.ok(fetchLog.some((c) => c.url.includes(pathPart)), `late init after timeout must fetch ${pathPart}`);
                }
                assert.deepEqual(appCtx.storeMod.store.models, ['gpt-5.4']);
                assert.equal(appCtx.vm.showTokenModal.value, false);
            } finally {
                appCtx.cleanup();
                globalThis.setTimeout = origSetTimeoutStartup;
                delete globalThis.window.AndroidPcCliVoiceChannel;
            }
        }

        // 23(d): 原生环境但用户已明确选择手动持久化 Token -> 启动直接建连并加载（不触发 requestAuthSnapshot）
        {
            localStorage.clear();
            sessionStorage.clear();
            localStorage.setItem('pc_cli_client_token', 'manual-kept-23d');
            localStorage.setItem('pc_cli_manual_token_persisted', '1');
            sockets.length = 0;
            const bridgePosts = [];
            const fetchLog = [];
            globalThis.window.AndroidPcCliVoiceChannel = { postMessage: (raw) => bridgePosts.push(JSON.parse(raw)) };
            globalThis.fetch = makeAuthMockFetch('manual-kept-23d', fetchLog);
            const appCtx = await bootMobileApp('23d');
            try {
                await appCtx.runMounted();
                await new Promise((r) => setTimeout(r, 15));

                assert.equal(bridgePosts.filter((p) => p.action === 'requestAuthSnapshot').length, 0);
                assert.equal(sockets.length, 1);
                assert.equal(sockets[0].closed, false);
                for (const pathPart of ['/nodes', '/bots', '/approvals', '/models']) {
                    assert.ok(fetchLog.some((c) => c.url.includes(pathPart) && c.auth === 'Bearer manual-kept-23d'));
                }
                assert.equal(appCtx.vm.showTokenModal.value, false);
            } finally {
                appCtx.cleanup();
                delete globalThis.window.AndroidPcCliVoiceChannel;
            }
        }

        // 23(e): 浏览器独立使用（无原生 Bridge 且未登录）-> 保留原有初始化与 auth_required 弹窗行为
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            sockets.length = 0;
            const fetchLog = [];
            globalThis.fetch = async (url) => {
                fetchLog.push({ url: String(url) });
                return { ok: false, status: 401, json: async () => ({ error: 'unauthorized' }) };
            };
            const appCtx = await bootMobileApp('23e');
            try {
                await appCtx.runMounted();
                await new Promise((r) => setTimeout(r, 25));

                assert.ok(fetchLog.some((c) => c.url.includes('/passkey/session')), 'standalone browser must still probe /passkey/session');
                assert.ok(fetchLog.some((c) => c.url.includes('/bots')), 'standalone browser keeps existing startup flow');
                assert.equal(appCtx.storeMod.store.wsState, 'auth_required');
                assert.equal(appCtx.vm.showTokenModal.value, true, 'standalone browser preserves web login modal');
            } finally {
                appCtx.cleanup();
            }
        }

        // 24(a): Web 端已通过 Pocket ID Cookie 登录且浏览器残留旧 localStorage Token -> 自动清理旧 Token 并以 Cookie 模式建连/拉取（零 401/403）
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            localStorage.setItem('pc_cli_client_token', '3hcutR92RuafodYzFyzqpBQq');
            localStorage.setItem('pc_cli_manual_token_persisted', '1');
            sockets.length = 0;
            const fetchLog = [];
            globalThis.fetch = async (url, opts = {}) => {
                const u = String(url);
                const hdrs = (opts && opts.headers) || {};
                const auth = hdrs.Authorization || '';
                fetchLog.push({ url: u, auth, credentials: opts.credentials || '', mailView: hdrs['X-Mail-View'] || '' });
                if (u.endsWith('/auth/passkey/session')) {
                    if (auth) {
                        return { ok: false, status: 403, json: async () => ({ error: 'unexpected bearer' }) };
                    }
                    return { ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', csrf: 'pk-csrf-24a', ttl: 900 }) };
                }
                if (auth) {
                    return { ok: false, status: 403, json: async () => ({ error: 'stale bearer must not be sent' }) };
                }
                if (u.includes('/nodes')) return { ok: true, status: 200, json: async () => ({ success: true, nodes: [{ node_id: 'n1', status: 'online' }] }) };
                if (u.includes('/bots')) return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b1', status: 'idle' }] }) };
                if (u.includes('/approvals')) return { ok: true, status: 200, json: async () => ({ success: true, approvals: [] }) };
                if (u.includes('/models')) return { ok: true, status: 200, json: async () => ({ success: true, models: ['gpt-5.4'], default_model: 'gpt-5.4' }) };
                return { ok: true, status: 200, json: async () => ({ success: true, sessions: [], active_session_id: null, total: 0, has_more: false, events: [] }) };
            };
            const appCtx = await bootMobileApp('24a');
            try {
                await appCtx.runMounted();
                await new Promise((r) => setTimeout(r, 25));

                assert.equal(appCtx.storeMod.store.token, '', 'stale legacy token must be deactivated in current runtime');
                assert.equal(localStorage.getItem('pc_cli_client_token'), '3hcutR92RuafodYzFyzqpBQq', 'shared localStorage token must be preserved across tabs');
                assert.equal(localStorage.getItem('pc_cli_manual_token_persisted'), '1');
                assert.ok(appCtx.storeMod.getCredentialEpoch() >= 1, 'identity switch must bump credentialEpoch');
                assert.equal(appCtx.storeMod.isPasskeySessionActive(), true);
                assert.equal(sockets.length, 1);
                assert.equal(sockets[0].url, 'wss://mail.maifeipin.com/ws/pc-cli/client', 'must connect Cookie WS without ?auth=token');
                assert.ok(fetchLog.filter((c) => c.auth).length === 0, 'must NOT send any stale Authorization Bearer request');
                for (const pathPart of ['/nodes', '/bots', '/approvals', '/models']) {
                    const hit = fetchLog.find((c) => c.url.includes(pathPart));
                    assert.ok(hit && hit.credentials === 'same-origin' && hit.mailView === '1', `${pathPart} must use Passkey cookie`);
                }
                assert.equal(appCtx.vm.showTokenModal.value, false);
            } finally {
                appCtx.cleanup();
            }
        }

        // 24(b): 同标签页残留 sessionStorage[pc_cli_token_source=manual] + 旧 localStorage Token，登录后依然自动切回 Passkey Cookie
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            localStorage.setItem('pc_cli_client_token', 'stale-same-tab-token');
            localStorage.setItem('pc_cli_manual_token_persisted', '1');
            sessionStorage.setItem('pc_cli_token_source', 'manual');
            sockets.length = 0;
            const fetchLog = [];
            globalThis.fetch = async (url, opts = {}) => {
                const u = String(url);
                const hdrs = (opts && opts.headers) || {};
                fetchLog.push({ url: u, auth: hdrs.Authorization || '' });
                if (u.endsWith('/auth/passkey/session')) {
                    return { ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', csrf: 'pk-csrf-24b', ttl: 900 }) };
                }
                if (hdrs.Authorization) return { ok: false, status: 403, json: async () => ({}) };
                return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], bots: [], approvals: [], models: [] }) };
            };
            const appCtx = await bootMobileApp('24b');
            try {
                await appCtx.runMounted();
                await new Promise((r) => setTimeout(r, 25));
                assert.equal(localStorage.getItem('pc_cli_client_token'), 'stale-same-tab-token', 'must preserve shared localStorage');
                assert.equal(sessionStorage.getItem('pc_cli_token_source'), 'manual', 'must not mutate persisted session marker');
                assert.equal(appCtx.storeMod.store.token, '');
                assert.equal(appCtx.storeMod.isPasskeySessionActive(), true);
                assert.equal(await appCtx.storeMod.ensurePasskeySession({ force: true }), true, 'suspended manual marker must allow subsequent Passkey re-probe');
                assert.equal(sockets[0].url, 'wss://mail.maifeipin.com/ws/pc-cli/client');
                assert.equal(fetchLog.filter((c) => c.auth).length, 0);
            } finally {
                appCtx.cleanup();
            }
        }

        // 24(c): 直接调用 store.js 时，残留 localStorage Token 触发 403 与 WS auth.error，可无感切回 Passkey 并重试成功
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            localStorage.setItem('pc_cli_client_token', 'stale-direct-token');
            sockets.length = 0;
            const directMod = await import(`${storeAbsUrl}?direct_fallback_24c=1`);
            let passkeyReady = false;
            const seenUrls = [];
            globalThis.fetch = async (url, opts = {}) => {
                const u = String(url);
                const hdrs = (opts && opts.headers) || {};
                const auth = hdrs.Authorization || '';
                seenUrls.push({ url: u, auth });
                if (u.endsWith('/auth/passkey/session')) {
                    return passkeyReady
                        ? { ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', csrf: 'pk-csrf-24c', ttl: 900 }) }
                        : { ok: false, status: 401, json: async () => ({}) };
                }
                if (auth) {
                    return { ok: false, status: 403, json: async () => ({ error: 'Forbidden' }) };
                }
                if (opts.credentials === 'same-origin' && hdrs['X-Mail-View'] === '1') {
                    return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'bot_pk_ok' }] }) };
                }
                return { ok: false, status: 401, json: async () => ({}) };
            };
            directMod.connectWs();
            assert.equal(sockets.length, 1);
            assert.equal(sockets[0].url, 'wss://mail.maifeipin.com/ws/pc-cli/client?auth=token');
            sockets[0].onopen();
            passkeyReady = true;
            sockets[0].onmessage({ data: JSON.stringify({ type: 'auth.error', error: 'Unauthorized' }) });
            const bots = await directMod.fetchBots();
            await new Promise((r) => setTimeout(r, 20));
            assert.equal(bots[0].bot_id, 'bot_pk_ok');
            assert.equal(directMod.isPasskeySessionActive(), true);
            assert.ok(sockets.some((s) => s.url === 'wss://mail.maifeipin.com/ws/pc-cli/client'), 'WS must reconnect in Cookie mode');
        }

        // 24(d): 无 Passkey 会话（/passkey/session 返回 401）时，Web 端有效静态 localStorage Token 保持保留不误删
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            localStorage.setItem('pc_cli_client_token', 'valid-static-web-tok');
            localStorage.setItem('pc_cli_manual_token_persisted', '1');
            sockets.length = 0;
            const fetchLog = [];
            globalThis.fetch = async (url, opts = {}) => {
                const u = String(url);
                const auth = (opts && opts.headers && opts.headers.Authorization) || '';
                fetchLog.push({ url: u, auth });
                if (u.endsWith('/auth/passkey/session')) {
                    return { ok: false, status: 401, json: async () => ({ error: 'unauthorized' }) };
                }
                if (auth === 'Bearer valid-static-web-tok') {
                    return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], bots: [], approvals: [], models: [] }) };
                }
                return { ok: false, status: 401, json: async () => ({}) };
            };
            const appCtx = await bootMobileApp('24d');
            try {
                await appCtx.runMounted();
                await new Promise((r) => setTimeout(r, 25));
                assert.equal(localStorage.getItem('pc_cli_client_token'), 'valid-static-web-tok');
                assert.equal(sockets[0].url, 'wss://mail.maifeipin.com/ws/pc-cli/client?auth=token');
                assert.ok(fetchLog.some((c) => c.url.includes('/bots') && c.auth === 'Bearer valid-static-web-tok'));
            } finally {
                appCtx.cleanup();
            }
        }

        // 24(e): 关闭密码登录且启用 Pocket ID 时，打开 Web 鉴权弹窗自动切换至 Pocket ID 登录，且点击跳顶层窗口登录
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            sockets.length = 0;
            let topNavigated = '';
            const origTopDesc = Object.getOwnPropertyDescriptor(globalThis.window, 'top');
            Object.defineProperty(globalThis.window, 'top', {
                configurable: true,
                value: { location: { assign: (url) => { topNavigated = String(url); } } },
            });
            globalThis.fetch = async (url) => {
                const u = String(url);
                if (u.endsWith('/auth/passkey/status')) {
                    return { ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', password_login_enabled: false }) };
                }
                return { ok: false, status: 401, json: async () => ({ error: 'unauthorized' }) };
            };
            const appCtx = await bootMobileApp('24e');
            try {
                await appCtx.runMounted();
                await new Promise((r) => setTimeout(r, 30));
                assert.equal(appCtx.vm.showTokenModal.value, true);
                assert.equal(appCtx.vm.passkeyLoginEnabled.value, true);
                assert.equal(appCtx.vm.passwordLoginEnabled.value, false);
                assert.equal(appCtx.vm.authMode.value, 'passkey');
                appCtx.vm.handlePasskeyLogin();
                assert.equal(topNavigated, '/login.html', 'iframe Pocket ID login must navigate top window');
            } finally {
                appCtx.cleanup();
                if (origTopDesc) Object.defineProperty(globalThis.window, 'top', origTopDesc);
                else delete globalThis.window.top;
            }
        }

        // 24(f): 切换身份必须更新凭据代次与清理旧状态，丢弃并发迟到 200/401/403 响应，且禁止跨身份自动重试写请求
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            localStorage.setItem('pc_cli_client_token', 'stale-concurrent-tok');
            sockets.length = 0;
            const modF = await import(`${storeAbsUrl}?concurrent_epoch_24f=1`);
            const epochBefore = modF.getCredentialEpoch();
            modF.store.bots = [{ bot_id: 'old_token_bot' }];
            modF.store.nodes = [{ node_id: 'old_token_node' }];
            modF.store.wsState = 'disconnected';

            let releaseLateNodes200;
            let releaseLateApprovals401;
            const postWithCookieCalls = [];
            globalThis.fetch = async (url, opts = {}) => {
                const u = String(url);
                const hdrs = (opts && opts.headers) || {};
                const auth = hdrs.Authorization || '';
                const method = String((opts && opts.method) || 'GET').toUpperCase();
                if (u.endsWith('/auth/passkey/session')) {
                    return { ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', csrf: 'pk-csrf-24f', ttl: 900 }) };
                }
                if (auth) {
                    if (u.includes('/nodes')) {
                        return await new Promise((resolve) => {
                            releaseLateNodes200 = () => resolve({
                                ok: true, status: 200, json: async () => ({ success: true, nodes: [{ node_id: 'late_bearer_node' }] }),
                            });
                        });
                    }
                    if (u.includes('/approvals')) {
                        return await new Promise((resolve) => {
                            releaseLateApprovals401 = () => resolve({
                                ok: false, status: 401, json: async () => ({ error: 'late 401' }),
                            });
                        });
                    }
                    return { ok: false, status: 403, json: async () => ({ error: 'Forbidden' }) };
                }
                if (method !== 'GET' && u.includes('/bots')) {
                    postWithCookieCalls.push({ url: u, method, csrf: hdrs['X-Mail-CSRF'] || '' });
                    return { ok: true, status: 201, json: async () => ({ success: true, bot: { bot_id: 'should_not_create' } }) };
                }
                if (u.includes('/bots')) {
                    return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'passkey_bot_1' }] }) };
                }
                return { ok: true, status: 200, json: async () => ({ success: true }) };
            };

            const lateNodesP = modF.fetchNodes().catch((e) => e);
            const lateApprovalsP = modF.fetchPendingApprovals().catch((e) => e);
            // 通过触发 fetchBots() 403 完成身份切换（旧 bots/nodes 状态清零，代次递增，并重发读请求）
            const botsRes = await modF.fetchBots();
            assert.ok(modF.getCredentialEpoch() > epochBefore, 'identity switch MUST bump credentialEpoch');
            assert.equal(botsRes[0].bot_id, 'passkey_bot_1');
            assert.deepEqual(modF.store.nodes, [], 'old Bearer nodes state must be cleared on switch');
            assert.equal(modF.store.wsState, 'disconnected');

            // 放行切换前已发出的迟到 200 /nodes 与迟到 401 /approvals：二者均必须被丢弃，既不污染状态也不把界面推回 auth_required
            while (typeof releaseLateNodes200 !== 'function' || typeof releaseLateApprovals401 !== 'function') {
                await new Promise((r) => setTimeout(r, 2));
            }
            releaseLateNodes200();
            releaseLateApprovals401();
            const lateNodesErr = await lateNodesP;
            const lateApprovalsErr = await lateApprovalsP;
            assert.ok(lateNodesErr instanceof Error && /凭证已变更/.test(lateNodesErr.message), 'late 200 from old identity must be discarded');
            assert.ok(lateApprovalsErr instanceof Error && /凭证已变更/.test(lateApprovalsErr.message), 'late 401 from old identity must be discarded');
            assert.deepEqual(modF.store.nodes, [], 'late 200 from old identity MUST NOT overwrite new identity state');
            assert.notEqual(modF.store.wsState, 'auth_required', 'late 401 from old identity MUST NOT revert recovered wsState');

            // 验证写请求（POST /bots）在刚切换身份时严禁自动用新身份重放
            const modWrite = await import(`${storeAbsUrl}?write_guard_24f=1`);
            localStorage.setItem('pc_cli_client_token', 'stale-write-tok');
            const writeErr = await modWrite.createBot({ name: 'wbot', node_id: 'n1', engine: 'codex', cwd: '/tmp' }).catch((e) => e);
            assert.ok(writeErr instanceof Error && /Pocket ID/.test(writeErr.message), 'write mutation must abort instead of auto-retrying across identities');
            assert.equal(postWithCookieCalls.length, 0, 'POST mutation MUST NOT be auto-retried under switched Passkey identity');
        }

        // 24(g): 弱网下 /auth/passkey/session 探测短超时立即放行启动并保留原 Token，迟到响应不篡改状态
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            localStorage.setItem('pc_cli_client_token', 'valid-token-slow-net');
            localStorage.setItem('pc_cli_manual_token_persisted', '1');
            sockets.length = 0;
            const modTimeout = await import(`${storeAbsUrl}?weak_net_timeout_24g=1`);
            let aborted = false;
            let resolveHungProbe;
            globalThis.fetch = async (url, opts = {}) => {
                const u = String(url);
                if (u.endsWith('/auth/passkey/session')) {
                    if (opts && opts.signal && typeof opts.signal.addEventListener === 'function') {
                        opts.signal.addEventListener('abort', () => { aborted = true; });
                    }
                    // 刻意忽略 abort，模拟底层 mock/环境延迟 120ms 返回，验证超时后也不得篡改状态
                    return await new Promise((resolve) => {
                        resolveHungProbe = () => resolve({
                            ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', csrf: 'late-csrf-ignored', ttl: 900 }),
                        });
                        setTimeout(resolveHungProbe, 120);
                    });
                }
                return { ok: true, status: 200, json: async () => ({ success: true }) };
            };
            const startedAt = Date.now();
            const ok = await modTimeout.resolveWebInitialPasskey(25);
            const elapsed = Date.now() - startedAt;
            assert.equal(ok, false);
            assert.ok(elapsed < 100, `Passkey probe timeout must unblock quickly (took ${elapsed}ms)`);
            assert.equal(aborted, true, 'timeout must abort underlying fetch request');
            assert.equal(modTimeout.store.token, 'valid-token-slow-net', 'existing token must remain active on probe timeout');
            assert.equal(modTimeout.isPasskeySessionActive(), false);
            await new Promise((r) => setTimeout(r, 140));
            assert.equal(modTimeout.store.token, 'valid-token-slow-net', 'late resolved ignored fetch must not mutate active token');
            assert.equal(modTimeout.isPasskeySessionActive(), false);
        }

        // 24(h): 首屏请求途中才切回 Pocket ID（即使不走 WS），app.js 必须按新代次重跑完整初始化（含 models）
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            localStorage.setItem('pc_cli_client_token', 'stale-mid-startup-tok');
            sockets.length = 0;
            let passkeyProbeCount = 0;
            const cookieRequests = [];
            globalThis.fetch = async (url, opts = {}) => {
                const u = String(url);
                const hdrs = (opts && opts.headers) || {};
                const auth = hdrs.Authorization || '';
                if (u.endsWith('/auth/passkey/session')) {
                    passkeyProbeCount += 1;
                    // 第 1 次（首屏 resolveWebInitialPasskey）暂未返回有效会话，第 2 次（refreshAll 403 回退）恢复有效会话
                    if (passkeyProbeCount === 1) {
                        return { ok: false, status: 401, json: async () => ({}) };
                    }
                    return { ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', csrf: 'pk-csrf-24h', ttl: 900 }) };
                }
                if (auth) {
                    return { ok: false, status: 403, json: async () => ({ error: 'Forbidden' }) };
                }
                if (opts.credentials === 'same-origin' && hdrs['X-Mail-View'] === '1') {
                    cookieRequests.push(u);
                    if (u.includes('/nodes')) return { ok: true, status: 200, json: async () => ({ success: true, nodes: [{ node_id: 'n_24h', status: 'online' }] }) };
                    if (u.includes('/bots')) return { ok: true, status: 200, json: async () => ({ success: true, bots: [{ bot_id: 'b_24h', status: 'idle' }] }) };
                    if (u.includes('/approvals')) return { ok: true, status: 200, json: async () => ({ success: true, approvals: [] }) };
                    if (u.includes('/models')) return { ok: true, status: 200, json: async () => ({ success: true, models: ['gpt-5.4-recovered'], default_model: 'gpt-5.4-recovered' }) };
                }
                return { ok: true, status: 200, json: async () => ({ success: true, sessions: [], active_session_id: null, total: 0, has_more: false, events: [] }) };
            };
            const appCtx = await bootMobileApp('24h');
            try {
                await appCtx.runMounted();
                await new Promise((r) => setTimeout(r, 40));
                assert.equal(appCtx.storeMod.isPasskeySessionActive(), true);
                for (const pathPart of ['/nodes', '/bots', '/approvals', '/models']) {
                    assert.ok(cookieRequests.some((u) => u.includes(pathPart)), `mid-startup recovery must refetch ${pathPart}`);
                }
                assert.deepEqual(appCtx.storeMod.store.models, ['gpt-5.4-recovered'], 'models list must be populated without relying on WS');
            } finally {
                appCtx.cleanup();
            }
        }

        // 24(i): 无旧 Token 的干净浏览器下 ensurePasskeySession() 弱网挂起也受有限超时约束，不会卡死首屏
        {
            localStorage.clear();
            sessionStorage.clear();
            delete globalThis.window.AndroidPcCliVoiceChannel;
            sockets.length = 0;
            const modCleanTimeout = await import(`${storeAbsUrl}?clean_probe_timeout_24i=1`);
            let aborted = false;
            globalThis.fetch = async (url, opts = {}) => {
                if (String(url).endsWith('/auth/passkey/session')) {
                    if (opts && opts.signal && typeof opts.signal.addEventListener === 'function') {
                        opts.signal.addEventListener('abort', () => { aborted = true; });
                    }
                    return await new Promise((resolve) => setTimeout(() => resolve({
                        ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', csrf: 'late-clean-csrf' }),
                    }), 120));
                }
                return { ok: false, status: 401, json: async () => ({}) };
            };
            const t0 = Date.now();
            const ok = await modCleanTimeout.ensurePasskeySession({ force: true, timeoutMs: 25 });
            const dt = Date.now() - t0;
            assert.equal(ok, false);
            assert.ok(dt < 100, `clean ensurePasskeySession must time out promptly (took ${dt}ms)`);
            assert.equal(aborted, true);
            assert.equal(modCleanTimeout.isPasskeySessionActive(), false);
            await new Promise((r) => setTimeout(r, 140));
            assert.equal(modCleanTimeout.isPasskeySessionActive(), false, 'timed-out clean probe must not activate session late');
        }
    } finally {
        globalThis.fetch = origFetchStartup;
        globalThis.setTimeout = origSetTimeoutStartup;
        globalThis.document.addEventListener = origAddDocListenerStartup;
        globalThis.document.removeEventListener = origRemoveDocListenerStartup;
        globalThis.window.addEventListener = origAddWinListenerStartup;
        globalThis.window.removeEventListener = origRemoveWinListenerStartup;
        delete globalThis.__testPushMountedHook;
        delete globalThis.__testPushUnmountedHook;
        delete globalThis.__TEST_BOOT_APP_SETUP__;
    }

    console.log('Meeting & PC CLI session frontend: 24 scenarios passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
