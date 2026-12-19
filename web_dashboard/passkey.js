'use strict';
const root = '/agent/api/v1/auth/passkey/';
const messages = document.querySelector('#messages');
const note = document.querySelector('#status');
const refresh = document.querySelector('#refresh');
const exit = document.querySelector('#exit');
let csrf, expiry, poll, closed = false;

async function request(path, options = {}) {
    const res = await fetch(root + path, {
        headers: {'X-Mail-View': '1'}, cache: 'no-store', redirect: 'error',
        signal: AbortSignal.timeout(8000), ...options
    });
    if (res.status === 401 || res.status === 403) {
        messages.replaceChildren();
        location.replace('/login.html');
        return null;
    }
    if (!res.ok) throw new Error('Request failed');
    return res.json();
}

function arm(data) {
    csrf = data.csrf;
    exit.disabled = false;
    clearTimeout(expiry);
    expiry = setTimeout(logout, data.ttl * 1000);
}

async function logout() {
    closed = true;
    clearTimeout(expiry);
    clearInterval(poll);
    messages.replaceChildren();
    refresh.disabled = exit.disabled = true;
    note.textContent = '正在退出…';
    try {
        const res = await fetch(root + 'logout', {
            method: 'POST',
            headers: {'X-Mail-View': '1', 'X-Mail-CSRF': csrf || ''},
            cache: 'no-store',
            redirect: 'error',
            signal: AbortSignal.timeout(8000),
        });
        if (res.status === 401) {
            location.replace('/login.html');
            return;
        }
        if (!res.ok) throw new Error('Logout failed');
        const result = await res.json();
        const nextUrl = result && typeof result.next === 'string' ? result.next.trim() : '';
        if (!nextUrl || !(nextUrl.startsWith('/') || nextUrl.startsWith('https://'))) {
            throw new Error('Invalid logout response');
        }
        location.replace(nextUrl);
    } catch {
        note.textContent = '无法确认退出，请重试并关闭所有无痕窗口。';
        exit.disabled = false;
    }
}

async function load() {
    refresh.disabled = true;
    try {
        const data = await request('inbox');
        if (closed) return;
        arm(data);
        messages.replaceChildren();
        note.textContent = data.emails.length ? '' : '暂无邮件';
        for (const mail of data.emails) {
            const item = document.createElement('article');
            for (const [tag, value] of [['small', [mail.sender, mail.email_date].filter(Boolean).join(' · ')],
                ['h2', mail.subject || '无主题'], ['p', mail.summary]]) {
                const node = document.createElement(tag);
                node.textContent = value || '';
                item.append(node);
            }
            messages.append(item);
        }
    } catch {
        messages.replaceChildren();
        note.textContent = '暂时无法读取邮件，请重试。';
    } finally {
        refresh.disabled = closed;
    }
}

async function check() {
    try {
        const result = await request('session');
        if (!closed) arm(result);
    } catch {
        messages.replaceChildren();
        note.textContent = '无法确认会话，请刷新。';
    }
}

refresh.onclick = load;
exit.onclick = logout;
window.addEventListener('pagehide', () => messages.replaceChildren());
window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
check().then(() => {
    if (csrf && !closed) {
        poll = setInterval(check, 30000);
        load();
    } else if (!closed) {
        refresh.disabled = false;
    }
});
