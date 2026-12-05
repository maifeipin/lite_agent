'use strict';
/**
 * 桌面端 Dashboard 鉴权、SSE 断流与邮件沙箱预览针对性回归测试
 * 运行：node dev/tests/frontend/test_dashboard_auth_and_preview.js
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const MAIN_JS_PATH = path.resolve(__dirname, '../../../web_dashboard/main.js');
const mainSource = fs.readFileSync(MAIN_JS_PATH, 'utf8');

// Extract the top auth/SSE/preview section (up to "// ---- Global State ----") so we test the exact production code
const cutMarker = '// ---- Global State ----';
const cutIdx = mainSource.indexOf(cutMarker);
assert(cutIdx > 0, 'main.js must contain Global State marker');
const snippet = mainSource.slice(0, cutIdx);

function makeStream(chunks) {
    let i = 0;
    const enc = new TextEncoder();
    return {
        getReader() {
            return {
                async read() {
                    if (i >= chunks.length) return { value: undefined, done: true };
                    return { value: enc.encode(chunks[i++]), done: false };
                },
            };
        },
    };
}

async function runTests() {
    const store = new Map([
        ['dashboard_auth', 'ok'],
        ['user_session_token', 'tok_owner_123'],
    ]);
    const fetchCalls = [];
    let nextStreamChunks = [];

    const createdNodes = [];
    const makeEl = (tag) => {
        const attrs = {};
        const el = {
            tagName: tag.toUpperCase(),
            style: {},
            children: [],
            textContent: '',
            srcdoc: '',
            id: '',
            setAttribute(k, v) { attrs[k] = String(v); },
            getAttribute(k) { return attrs[k]; },
            appendChild(c) { this.children.push(c); return c; },
            addEventListener() {},
            remove() {},
            _attrs: attrs,
        };
        createdNodes.push(el);
        return el;
    };

    const baseFetch = async (url, init) => {
        fetchCalls.push({ url, init });
        return {
            ok: true,
            status: 200,
            body: makeStream(nextStreamChunks),
        };
    };

    const win = {
        location: { href: '/', pathname: '/' },
        fetch: baseFetch,
    };

    const sandbox = {
        window: win,
        document: {
            getElementById: () => null,
            createElement: makeEl,
            body: { appendChild() {} },
        },
        sessionStorage: {
            getItem: (k) => (store.has(k) ? store.get(k) : null),
            setItem: (k, v) => store.set(k, String(v)),
            removeItem: (k) => store.delete(k),
        },
        Headers,
        Request,
        AbortController,
        TextDecoder,
        Error,
        setTimeout,
        clearTimeout,
    };
    vm.createContext(sandbox);
    vm.runInContext(snippet, sandbox);

    // 1. Auth fetch wrapper attaches Bearer to /agent/api/* but NOT /agent/api/v1/auth
    await win.fetch('/agent/api/v1/sessions?limit=1');
    await win.fetch('/agent/api/v1/auth', { method: 'POST' });
    assert.strictEqual(fetchCalls[0].init.headers.get('Authorization'), 'Bearer tok_owner_123');
    assert.strictEqual(fetchCalls[1].init.headers, undefined);

    // 2. Email preview srcdoc injects strict CSP blocking all remote resources (including comment-swallow bypasses)
    const withCommentHead = sandbox.buildSandboxedEmailSrcdoc(
        '<!DOCTYPE html><!-- <head> --><html><head><title>Hi</title></head><body><img src="https://evil.example/pixel.gif"></body></html>'
    );
    assert(withCommentHead.includes("default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:;"));
    assert(withCommentHead.indexOf('Content-Security-Policy') < withCommentHead.indexOf('<!--'), 'CSP must precede HTML comments');

    const withMsoComment = sandbox.buildSandboxedEmailSrcdoc(
        '<!--[if mso]><head></head><![endif]--><body><img src="https://tracker.test/x.png"></body>'
    );
    assert(withMsoComment.includes("default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:;"));
    assert(withMsoComment.indexOf('Content-Security-Policy') < withMsoComment.indexOf('<!--'), 'CSP must precede MSO conditional comments');

    createdNodes.length = 0;
    sandbox.openSandboxedEmailPreview('<p>Mail body</p>');
    const iframe = createdNodes.find((n) => n.tagName === 'IFRAME');
    assert(iframe, 'must create sandboxed iframe');
    assert.strictEqual(iframe.getAttribute('sandbox'), '');
    assert.strictEqual(iframe.getAttribute('referrerpolicy'), 'no-referrer');
    assert(iframe.srcdoc.includes("default-src 'none'"));

    // 3. SSE complete frame dispatches onmessage and closes cleanly without onerror
    nextStreamChunks = ['data: {"status":"done","response":"ok"}\n\n'];
    await new Promise((resolve, reject) => {
        const received = [];
        let errored = false;
        const es = sandbox.createAuthEventSource('/agent/api/v1/task/stream?task_id=t1');
        es.onmessage = (e) => {
            received.push(e.data);
            es.close();
        };
        es.onerror = () => { errored = true; };
        setTimeout(() => {
            try {
                assert.strictEqual(received.length, 1);
                assert.strictEqual(JSON.parse(received[0]).status, 'done');
                assert.strictEqual(errored, false);
                resolve();
            } catch (err) {
                reject(err);
            }
        }, 30);
    });
    const sseCall = fetchCalls[fetchCalls.length - 1];
    assert.strictEqual(sseCall.init.headers.get('Authorization'), 'Bearer tok_owner_123');
    assert.strictEqual(sseCall.init.headers.get('Accept'), 'text/event-stream');

    // 4. SSE premature EOF with unterminated frame MUST discard incomplete frame and trigger onerror
    nextStreamChunks = ['data: {"status":"done","response":"truncated"}']; // no trailing \n\n
    await new Promise((resolve, reject) => {
        const received = [];
        let errorObj = null;
        const es = sandbox.createAuthEventSource('/agent/api/v1/task/stream?task_id=t2');
        es.onmessage = (e) => { received.push(e.data); };
        es.onerror = (err) => { errorObj = err; };
        setTimeout(() => {
            try {
                assert.strictEqual(received.length, 0, 'unterminated SSE frame must be discarded on EOF');
                assert(errorObj instanceof Error, 'premature EOF must invoke onerror');
                resolve();
            } catch (err) {
                reject(err);
            }
        }, 30);
    });

    console.log('Dashboard auth, sandboxed email preview CSP & SSE EOF tests: 4/4 scenarios passed');
}

runTests().catch((err) => {
    console.error(err);
    process.exit(1);
});
