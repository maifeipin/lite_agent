// Meeting credentials are separate from the global API secret.
// Supports unified same-origin Passkey cookie sessions (window.__passkeyAuth)
// while keeping legacy password review_token flow untouched.
window.ReviewMeetingAPI = (() => {
    const legacyBase = 'https://edge.maifeipin.com';
    const isPasskeyMode = () => Boolean(window.__passkeyAuth && window.__passkeyAuth.active);
    const clear = () => {
        if (window.__passkeyAuth) {
            window.__passkeyAuth.active = false;
            window.__passkeyAuth.csrf = '';
        }
        sessionStorage.removeItem('review_token');
        sessionStorage.removeItem('review_token_expires_at');
        sessionStorage.removeItem('dashboard_auth');
        sessionStorage.removeItem('user_session_token');
        sessionStorage.removeItem('user_refresh_token');
        sessionStorage.removeItem('user_session_expires_at');
        sessionStorage.removeItem('pc_cli_token_source');
    };
    const request = async (path, options = {}) => {
        if (!/^\/agent\/api\/v1\/review-meetings(?:[/?]|$)/.test(path)) {
            throw new Error('会议凭据仅可用于会议接口');
        }
        if (window.__passkeyReady && !sessionStorage.getItem('dashboard_auth')) {
            await window.__passkeyReady;
        }
        if (isPasskeyMode()) {
            const method = String(options.method || 'GET').toUpperCase();
            const headers = new Headers(options.headers || {});
            headers.set('X-Mail-View', '1');
            if (method !== 'GET' && method !== 'HEAD' && window.__passkeyAuth.csrf) {
                headers.set('X-Mail-CSRF', window.__passkeyAuth.csrf);
            }
            const response = await fetch(path, {
                ...options,
                headers,
                credentials: 'same-origin',
                cache: 'no-store',
            });
            if (response.status === 401 || response.status === 403) {
                clear();
                window.location.replace('/login.html');
            }
            return response;
        }
        const token = sessionStorage.getItem('review_token');
        const expires = Number(sessionStorage.getItem('review_token_expires_at'));
        if (!token || !expires || Date.now() / 1000 >= expires) {
            clear();
            window.location.href = '/login.html';
            throw new Error('会议登录已过期，请重新登录');
        }
        const headers = new Headers(options.headers || {});
        headers.set('Authorization', `Bearer ${token}`);
        const response = await fetch(legacyBase + path, { ...options, headers, credentials: 'omit' });
        if (response.status === 401 || response.status === 403) {
            clear();
            window.location.href = '/login.html';
        }
        return response;
    };
    const showLogoutUnconfirmed = (retryFn) => {
        if (typeof document === 'undefined' || !document.body) return;
        document.body.innerHTML = '';
        const box = document.createElement('div');
        box.id = 'sso-logout-unconfirmed';
        box.style.cssText = 'position:fixed;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;padding:24px;background:#0a0b10;color:#f3f4f6;text-align:center;font-family:system-ui,sans-serif;z-index:99999;';
        const title = document.createElement('h1');
        title.textContent = '无法确认服务端退出成功';
        title.style.fontSize = '20px';
        const desc = document.createElement('p');
        desc.textContent = '当前页面敏感内容已清空，但网络或服务异常导致无法确认临时会话已在服务端撤销。请立即重试退出，并关闭所有浏览器窗口。';
        desc.style.cssText = 'max-width:460px;color:#fca5a5;line-height:1.6;';
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = '重试退出';
        btn.style.cssText = 'padding:10px 20px;border-radius:8px;border:0;background:#6366f1;color:#fff;cursor:pointer;font-size:15px;';
        btn.addEventListener('click', retryFn);
        box.append(title, desc, btn);
        document.body.appendChild(box);
    };
    const logout = async () => {
        if (isPasskeyMode()) {
            const csrf = window.__passkeyAuth.csrf || '';
            try {
                const resp = await fetch('/agent/api/v1/auth/passkey/logout', {
                    method: 'POST',
                    headers: { 'X-Mail-CSRF': csrf, 'X-Mail-View': '1' },
                    credentials: 'same-origin',
                    cache: 'no-store',
                });
                if (resp.status === 401) {
                    clear();
                    window.location.replace('/login.html');
                    return true;
                }
                if (!resp.ok) {
                    // 403 (e.g. CSRF/Origin failure) and 5xx do NOT prove server session was revoked.
                    throw new Error(`HTTP ${resp.status}`);
                }
                const data = await resp.json();
                const nextUrl = data && typeof data.next === 'string' ? data.next.trim() : '';
                if (!nextUrl || !(nextUrl.startsWith('/') || nextUrl.startsWith('https://'))) {
                    throw new Error('Invalid logout response');
                }
                clear();
                window.location.replace(nextUrl);
                return true;
            } catch (_) {
                // Keep csrf in memory for retry; clear visible content and NEVER pretend logout succeeded.
                if (typeof window !== 'undefined' && window.__passkeyAuth) {
                    window.__passkeyAuth.active = true;
                }
                showLogoutUnconfirmed(logout);
                return false;
            }
        }
        const userSessionToken = sessionStorage.getItem('user_session_token');
        const userRefreshToken = sessionStorage.getItem('user_refresh_token');
        try {
            if (userSessionToken || userRefreshToken) {
                try {
                    const headers = { 'Content-Type': 'application/json' };
                    if (userSessionToken) {
                        headers['Authorization'] = `Bearer ${userSessionToken}`;
                    }
                    const payload = {};
                    if (userSessionToken) payload.session_token = userSessionToken;
                    if (userRefreshToken) payload.refresh_token = userRefreshToken;
                    await fetch('/agent/api/v1/auth/logout', {
                        method: 'POST',
                        headers,
                        body: JSON.stringify(payload),
                    });
                } catch (_) {
                    // Best-effort revoke unified user session; always proceed to clear local state
                }
            }
            await request('/agent/api/v1/review-meetings/logout', {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
            });
        } finally {
            clear();
            window.location.href = '/login.html';
        }
    };
    return { fetch: request, logout };
})();
