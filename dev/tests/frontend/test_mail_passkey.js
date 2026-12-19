const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const read = name => fs.readFileSync(__dirname + '/../../../web_dashboard/' + name, 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
const element = () => ({
    hidden: true, children: [],
    append(child) { this.children.push(child); },
    replaceChildren() { this.children.length = 0; }
});

async function test() {
    const login = read('login.html');
    assert.match(login, /<form hidden id="passkey" action="\/agent\/api\/v1\/auth\/passkey\/start" method="post">/);
    for (const [enabled, mode] of [[false, 'pilot'], [true, 'pilot'], [true, 'full']]) {
        const label = {textContent: ''};
        const button = Object.assign(element(), {querySelector: () => label});
        vm.runInNewContext(login.match(/<script>([\s\S]*?)<\/script>/)[1], {
            fetch: async () => ({ok: enabled, json: async () => ({enabled, mode})}),
            document: {getElementById: id => id === 'passkey' ? button : {addEventListener() {}}},
            URLSearchParams, location: {search: ''}, sessionStorage: {getItem: () => null}
        });
        await tick();
        assert.equal(button.hidden, !enabled);
        if (enabled && mode === 'full') assert.match(label.textContent, /Dashboard/);
    }
    // Verify expired authorization flow renders clear re-scan message
    const errNode = {textContent: ''};
    const passkeyWrap = Object.assign(element(), {querySelector: () => ({textContent: ''})});
    vm.runInNewContext(login.match(/<script>([\s\S]*?)<\/script>/)[1], {
        fetch: async () => ({ok: false, json: async () => ({})}),
        document: {getElementById: id => id === 'passkey' ? passkeyWrap : (id === 'error-msg' ? errNode : {addEventListener() {}})},
        URLSearchParams, location: {search: '?passkey=expired'}, sessionStorage: {getItem: () => null}
    });
    await tick();
    assert.equal(errNode.textContent, '登录授权已过期，请重新发起手机扫码登录。');
    // Verify meeting_api.js uses same-origin cookie + CSRF in passkey mode (never edge.maifeipin.com)
    const meetingCalls = [];
    let meetingRedirect = '';
    const meetingWin = {
        __passkeyAuth: {active: true, csrf: 'csrf-tok-1'},
        __passkeyReady: Promise.resolve(true),
        location: {replace: url => { meetingRedirect = url; }, href: ''}
    };
    vm.runInNewContext(read('meeting_api.js'), {
        window: meetingWin,
        Headers,
        sessionStorage: {getItem: () => null, removeItem() {}},
        fetch: async (url, opt) => {
            meetingCalls.push({url, opt});
            return {ok: true, status: 200, json: async () => ({next: 'https://auth.maifeipin.com/api/oidc/end-session'})};
        }
    });
    await meetingWin.ReviewMeetingAPI.fetch('/agent/api/v1/review-meetings', {method: 'POST', body: '{}'});
    assert.equal(meetingCalls[0].url, '/agent/api/v1/review-meetings');
    assert.equal(meetingCalls[0].opt.credentials, 'same-origin');
    assert.equal(meetingCalls[0].opt.headers.get('X-Mail-CSRF'), 'csrf-tok-1');
    await meetingWin.ReviewMeetingAPI.logout();
    assert.equal(meetingCalls[1].url, '/agent/api/v1/auth/passkey/logout');
    assert.equal(meetingWin.__passkeyAuth.active, false);
    assert.equal(meetingRedirect, 'https://auth.maifeipin.com/api/oidc/end-session');

    // Verify logout 403 / malformed 200 / missing next do NOT redirect; only 401 redirects as already gone
    for (const [label, fakeResp] of [
        ['403', {ok: false, status: 403, json: async () => ({})}],
        ['500', {ok: false, status: 500, json: async () => ({})}],
        ['bad-json-200', {ok: true, status: 200, json: async () => { throw new SyntaxError('Unexpected'); }}],
        ['missing-next-200', {ok: true, status: 200, json: async () => ({})}],
        ['bad-scheme-200', {ok: true, status: 200, json: async () => ({next: 'javascript:alert(1)'})}],
    ]) {
        const appended = [];
        let failRedirect = '';
        const failWin = {
            __passkeyAuth: {active: true, csrf: 'csrf-tok-retry'},
            location: {replace: url => { failRedirect = url; }, href: ''}
        };
        const makeDomNode = (tag) => ({
            tag, id: '', textContent: '', style: {}, children: [], listeners: {},
            append(...items) { this.children.push(...items); },
            appendChild(item) { this.children.push(item); },
            addEventListener(ev, fn) { this.listeners[ev] = fn; }
        });
        const failDoc = {
            body: { innerHTML: 'sensitive-data', appendChild(n) { appended.push(n); } },
            createElement: makeDomNode
        };
        vm.runInNewContext(read('meeting_api.js'), {
            window: failWin,
            document: failDoc,
            Headers,
            sessionStorage: {getItem: () => null, removeItem() {}},
            fetch: async () => fakeResp
        });
        const logoutOk = await failWin.ReviewMeetingAPI.logout();
        assert.equal(logoutOk, false, `logout must fail-safe on ${label}`);
        assert.equal(failRedirect, '', `must not redirect on ${label}`);
        assert.equal(failDoc.body.innerHTML, '', `must clear DOM on ${label}`);
        assert.equal(appended[0].id, 'sso-logout-unconfirmed', `must show overlay on ${label}`);
        assert.equal(failWin.__passkeyAuth.active, true);
        assert.equal(failWin.__passkeyAuth.csrf, 'csrf-tok-retry');
    }
    let goneRedirect = '';
    const goneWin = {
        __passkeyAuth: {active: true, csrf: 'csrf-gone'},
        location: {replace: url => { goneRedirect = url; }, href: ''}
    };
    vm.runInNewContext(read('meeting_api.js'), {
        window: goneWin, Headers,
        sessionStorage: {getItem: () => null, removeItem() {}},
        fetch: async () => ({ok: false, status: 401, json: async () => ({})})
    });
    assert.equal(await goneWin.ReviewMeetingAPI.logout(), true);
    assert.equal(goneRedirect, '/login.html');

    // Verify emails.js / rss.js migrated off /agent/meili/; meetings.js, phone_apps.js, task_specs.js send X-Idle-Poll
    const emailsSrc = read('modules/emails.js');
    const rssSrc = read('modules/rss.js');
    const meetingsSrc = read('modules/meetings.js');
    const phoneAppsSrc = read('modules/phone_apps.js');
    const taskSpecsSrc = read('modules/task_specs.js');
    assert.doesNotMatch(emailsSrc, /\/agent\/meili\//);
    assert.doesNotMatch(rssSrc, /\/agent\/meili\//);
    assert.match(emailsSrc, /\/agent\/api\/v1\/search\/emails\/(stats|search)/);
    assert.match(rssSrc, /\/agent\/api\/v1\/search\/rss\/(stats|search)/);
    assert.match(meetingsSrc, /'X-Idle-Poll':\s*'1'/);
    assert.match(phoneAppsSrc, /'X-Idle-Poll':\s*'1'/);
    assert.match(taskSpecsSrc, /'X-Idle-Poll':\s*'1'/);
    assert.match(read('main.js'), /const healthOpts = \{[^}]*'X-Idle-Poll':\s*'1'/);

    // Verify mobile/store.js behavior in Passkey cookie mode (no auth frame, CSRF on POST, 4001 close stops loop)
    const { pathToFileURL } = require('node:url');
    const path = require('node:path');
    const makeStore = () => {
        const m = new Map();
        return {
            getItem: k => (m.has(k) ? m.get(k) : null),
            setItem: (k, v) => m.set(k, String(v)),
            removeItem: k => m.delete(k),
            clear: () => m.clear(),
        };
    };
    const origGlobals = {
        localStorage: globalThis.localStorage,
        sessionStorage: globalThis.sessionStorage,
        document: globalThis.document,
        window: globalThis.window,
        WebSocket: globalThis.WebSocket,
        fetch: globalThis.fetch,
        setInterval: globalThis.setInterval,
    };
    let wsInst = null;
    const storeFetchCalls = [];
    const timerDelays = [];
    try {
        globalThis.localStorage = makeStore();
        globalThis.sessionStorage = makeStore();
        globalThis.document = {
            visibilityState: 'visible',
            createElement: () => ({ style: {}, setAttribute() {}, appendChild() {} }),
            createTextNode: () => ({}),
            createComment: () => ({}),
            addEventListener() {},
            removeEventListener() {},
        };
        globalThis.window = {
            location: { protocol: 'https:', host: 'mail.maifeipin.com', search: '', hash: '' },
            addEventListener() {}, removeEventListener() {},
        };
        globalThis.setInterval = () => 0;
        globalThis.WebSocket = class FakeWs {
            static OPEN = 1;
            constructor(url) { this.url = url; this.readyState = 1; this.sent = []; wsInst = this; }
            send(d) { this.sent.push(JSON.parse(d)); }
            close() { this.readyState = 3; }
        };
        globalThis.fetch = async (url, opt = {}) => {
            storeFetchCalls.push({ url: String(url), opt });
            if (String(url).endsWith('/auth/passkey/session')) {
                return { ok: true, status: 200, json: async () => ({ enabled: true, mode: 'full', csrf: 'pk-csrf-9', ttl: 900 }) };
            }
            return { ok: true, status: 200, json: async () => ({ success: true, nodes: [], bots: [], approvals: [], bot: { bot_id: 'b1' } }) };
        };
        const storeMod = await import(pathToFileURL(path.resolve(__dirname, '../../../web_dashboard/mobile/store.js')).href + '?t=' + Date.now());
        assert.equal(await storeMod.ensurePasskeySession(), true);
        assert.equal(storeMod.isPasskeySessionActive(), true);
        await storeMod.createBot({ name: 'test-bot', node_id: 'n1', engine: 'codex', cwd: '/tmp' }).catch(() => {});
        const postCall = storeFetchCalls.find(c => c.opt && c.opt.method === 'POST');
        assert.ok(postCall, 'expected POST request from createBot');
        assert.equal(postCall.opt.credentials, 'same-origin');
        assert.equal(postCall.opt.headers['X-Mail-View'], '1');
        assert.equal(postCall.opt.headers['X-Mail-CSRF'], 'pk-csrf-9');
        storeMod.connectWs();
        assert.ok(wsInst && wsInst.url === 'wss://mail.maifeipin.com/ws/pc-cli/client');
        wsInst.onopen();
        assert.equal(wsInst.sent.length, 0, 'cookie WS must not send empty auth frame');
        wsInst.onmessage({ data: JSON.stringify({ type: 'auth.ok' }) });
        assert.equal(storeMod.store.wsState, 'connected');
        const origSetTimeout = globalThis.setTimeout;
        globalThis.setTimeout = (fn, ms, ...args) => { timerDelays.push(ms); return origSetTimeout(fn, ms, ...args); };
        try {
            wsInst.onclose({ code: 4001 });
        } finally {
            globalThis.setTimeout = origSetTimeout;
        }
        assert.equal(storeMod.store.wsState, 'auth_required');
        assert.equal(storeMod.isPasskeySessionActive(), false);
        assert.ok(!timerDelays.includes(1000), '4001 revoked close must not schedule WS reconnect');

        // Background fetches must carry X-Idle-Poll: 1; token mode WS must append ?auth=token
        storeFetchCalls.length = 0;
        storeMod.saveToken('tok-manual-check', { source: 'manual' });
        await storeMod.fetchBots({ background: true });
        await storeMod.fetchPendingApprovals(null, { background: true });
        assert.equal(storeFetchCalls[0].opt.headers['X-Idle-Poll'], '1');
        assert.equal(storeFetchCalls[1].opt.headers['X-Idle-Poll'], '1');
        storeMod.connectWs();
        assert.equal(wsInst.url, 'wss://mail.maifeipin.com/ws/pc-cli/client?auth=token');
    } finally {
        for (const [k, v] of Object.entries(origGlobals)) {
            if (v === undefined) delete globalThis[k];
            else globalThis[k] = v;
        }
    }

    const dom = {}, calls = [];
    let next, expire, poll;
    const payload = '<img src=x onerror=alert(1)>';
    vm.runInNewContext(read('passkey.js'), {
        document: {querySelector: id => dom[id] = element(), createElement: element},
        location: {replace: url => { next = url; }}, window: {addEventListener() {}},
        setTimeout: (fn, ms) => { expire = fn; assert.equal(ms, 900000); },
        setInterval: fn => { poll = fn; }, clearInterval() {}, clearTimeout() {}, AbortSignal,
        fetch: async (url, opt) => {
            calls.push({url, opt});
            return {ok: true, json: async () => ({emails: [{subject: payload}], csrf: 'ok', ttl: 900, next: '/login.html'})};
        }
    });
    await tick();
    assert.equal(dom['#messages'].children[0].children[1].textContent, payload);
    await poll();
    assert.match(calls.at(-1).url, /\/session$/);
    await expire();
    assert.equal(dom['#messages'].children.length, 0);
    assert.equal(calls.at(-1).opt.headers['X-Mail-CSRF'], 'ok');
    assert.equal(next, '/login.html');

    // Verify passkey.js does NOT redirect as logged out when logout returns 403
    const pDom = {};
    let pNext = '', pExpire;
    vm.runInNewContext(read('passkey.js'), {
        document: {querySelector: id => pDom[id] = element(), createElement: element},
        location: {replace: url => { pNext = url; }}, window: {addEventListener() {}},
        setTimeout: fn => { pExpire = fn; }, setInterval() {}, clearInterval() {}, clearTimeout() {}, AbortSignal,
        fetch: async (url) => {
            if (url.endsWith('/logout')) return {ok: false, status: 403, json: async () => ({})};
            return {ok: true, status: 200, json: async () => ({emails: [], csrf: 'c', ttl: 900})};
        }
    });
    await tick();
    await pExpire();
    assert.equal(pNext, '', 'passkey.js must not redirect on 403 logout');
    assert.match(pDom['#status'].textContent, /无法确认退出/);

    // Verify main.js fetch interceptor handles Request objects & full same-origin URLs without leaking cross-origin
    const mainSrc = read('main.js');
    const iifeEnd = mainSrc.indexOf('// Authenticated SSE stream helper');
    assert.ok(iifeEnd > 0, 'expected passkey bootstrap IIFE in main.js');
    const intercepted = [];
    const mainWin = {
        location: { origin: 'https://mail.maifeipin.com', pathname: '/', replace() {} },
        addEventListener() {},
        fetch: async (input, init) => {
            const u = typeof input === 'string' ? input : input.url;
            intercepted.push({ u, init });
            if (u.endsWith('/agent/api/v1/auth/passkey/session')) {
                return { ok: true, status: 200, json: async () => ({ csrf: 'csrf-main-1', ttl: 900 }) };
            }
            return { ok: true, status: 200, json: async () => ({ ok: true }) };
        }
    };
    vm.runInNewContext(mainSrc.slice(0, iifeEnd), {
        window: mainWin,
        document: { readyState: 'complete', getElementById: () => null, querySelector: () => null, createElement: element, addEventListener() {} },
        sessionStorage: { getItem: () => null, removeItem() {} },
        Headers, Request, URL,
        setTimeout: () => 1, setInterval: () => 1, clearTimeout() {}, clearInterval() {},
    });
    await mainWin.__passkeyReady;
    await mainWin.fetch('https://mail.maifeipin.com/agent/api/v1/pc-cli/favorites', { method: 'POST', body: '{}' });
    assert.equal(intercepted.at(-1).init.headers.get('X-Mail-CSRF'), 'csrf-main-1');
    assert.equal(intercepted.at(-1).init.headers.get('X-Mail-View'), '1');
    await mainWin.fetch(new Request('https://mail.maifeipin.com/agent/api/v1/pc-cli/favorites', { method: 'POST', body: '{}' }));
    assert.equal(intercepted.at(-1).init.headers.get('X-Mail-CSRF'), 'csrf-main-1');
    await mainWin.fetch('https://evil.example/agent/api/v1/pc-cli/favorites', { method: 'POST', body: '{}' });
    assert.equal(intercepted.at(-1).init.headers, undefined, 'cross-origin request must never receive CSRF headers');

    console.log('Mail Passkey entry, text rendering, session poll and expiry passed');
}
test().catch(err => { console.error(err); process.exitCode = 1; });
