"""Opt-in Pocket ID Passkey OIDC authentication for mail Dashboard.

Supports two strictly opt-in modes (both disabled by default):
  - MAIL_PASSKEY_PILOT=1 : Read-only single-mailbox pilot (/passkey.html)
  - MAIL_PASSKEY_FULL=1  : Full unified Dashboard session (/) sharing UserSessionService
                           across meetings, PC Bot, WebSocket, API, mail, billing, favorites & notes.

Legacy password login and independent machine credentials (EDGE_TOKEN, DAEMON_TOKEN, auth_token,
guest_token, meeting invite tokens) remain completely untouched.
"""
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

logger = logging.getLogger("features.review_meeting.mail_oidc")

ISSUER = "https://auth.maifeipin.com"
ORIGIN = "https://mail.maifeipin.com"
ROOT = "/api/v1/auth/passkey"
CALLBACK = ORIGIN + "/agent" + ROOT + "/callback"
ANDROID_CALLBACK = ORIGIN + "/agent/android/oauth2redirect"
POST_LOGOUT_REDIRECT = ORIGIN + "/login.html"
FLOW = "__Host-mail-flow"
SESSION = "__Host-mail-session"
EVENT = "http://schemas.openid.net/event/backchannel-logout"
IDLE, LIFETIME, OTP_LIFETIME, WINDOW = 900, 7200, 1800, 300
AUTH_TIME_SKEW = 5
START_RATE_LIMIT = 20
START_RATE_WINDOW = 60
START_MAX_TRACKED_IPS = 2048
DISCOVERY_CACHE_TTL = 300
JWKS_CACHE_TTL = 300
JWKS_MIN_REFRESH_GAP = 10
IDP_CHECK_INTERVAL = 15
IDP_OUTAGE_GRACE = 60


class FlowExpiredError(ValueError):
    """Raised when the one-time OIDC authorization flow is missing or expired."""


def _resolve_session_service(context, handler=None):
    srv = getattr(handler, "server", None) if handler is not None else None
    api_srv = getattr(srv, "api_server", None) if srv is not None else None
    for obj in (api_srv, getattr(context, "agent", None) if context is not None else None):
        svc = getattr(obj, "user_session_service", None) if obj is not None else None
        if svc is not None:
            return svc
    return None


def _resolve_ws_server(context, handler=None):
    srv = getattr(handler, "server", None) if handler is not None else None
    api_srv = getattr(srv, "api_server", None) if srv is not None else None
    for obj in (api_srv, getattr(context, "agent", None) if context is not None else None):
        ws = getattr(obj, "pc_cli_ws_server", None) if obj is not None else None
        if ws is not None:
            return ws
    return None


def register(context):
    pilot_on = os.environ.get("MAIL_PASSKEY_PILOT") == "1"
    full_on = os.environ.get("MAIL_PASSKEY_FULL") == "1"
    if not pilot_on and not full_on:
        return

    client_id = os.environ.get("MAIL_OIDC_CLIENT_ID", "").strip()
    secret = os.environ.get("MAIL_OIDC_CLIENT_SECRET", "").strip()
    owner_sub = os.environ.get("MAIL_OIDC_OWNER_SUB", "").strip()
    account = os.environ.get("MAIL_OIDC_ACCOUNT", "").strip()
    owner_username = os.environ.get("MAIL_OIDC_OWNER_USERNAME", "").strip()
    allow_remote_otp = os.environ.get("MAIL_OIDC_ALLOW_REMOTE_OTP", "").strip() == "1"
    cfg = getattr(context, "config", None) or {}
    if not owner_username and isinstance(cfg, dict):
        owner_username = str(cfg.get("owner_username") or "").strip()

    if not all((client_id, secret, owner_sub)):
        raise ValueError("Mail OIDC requires client credentials and owner subject")
    if full_on:
        if not owner_username:
            raise ValueError("MAIL_PASSKEY_FULL requires explicit MAIL_OIDC_OWNER_USERNAME")
    elif not account:
        raise ValueError("MAIL_PASSKEY_PILOT requires MAIL_OIDC_ACCOUNT")

    mode = "full" if full_on else "pilot"
    session_svc = _resolve_session_service(context)
    if session_svc is None:
        from lite_agent.services.user_session import UserSessionService
        session_db = os.environ.get("MAIL_OIDC_SESSION_DB", "").strip() or None
        session_svc = UserSessionService(db_path=session_db, config=cfg if isinstance(cfg, dict) else {})
        agent = getattr(context, "agent", None)
        if agent is not None:
            try:
                agent.user_session_service = session_svc
            except Exception:
                pass

    pilot = Pilot(
        client_id,
        secret,
        owner_sub,
        account,
        mode=mode,
        owner_username=owner_username or account or "owner",
        allow_remote_otp=allow_remote_otp,
        session_service=session_svc,
        context=context,
    )
    agent = getattr(context, "agent", None)
    if agent is not None:
        try:
            agent.mail_oidc_guard = pilot.authorize_oidc_session
        except Exception:
            pass
    routes = [
        ("GET", ROOT + "/status", pilot.status),
        ("POST", ROOT + "/start", pilot.start),
        ("GET", ROOT + "/callback", pilot.callback),
        ("GET", ROOT + "/session", pilot.session_info),
        ("POST", ROOT + "/logout", pilot.logout),
        ("POST", "/backchannel-logout", pilot.backchannel),
    ]
    if full_on:
        routes.extend([
            ("POST", ROOT + "/android/start", pilot.android_start),
            ("POST", ROOT + "/android/exchange", pilot.android_exchange),
        ])
    if account:
        routes.append(("GET", ROOT + "/inbox", pilot.inbox))
    for method, path, action in routes:
        context.register_route(method, path, pilot.wrap(action),
                               auth_required=False, cors_restricted=True)


def require(ok):
    if not ok:
        raise ValueError("Rejected mail authentication")


def one(query, name):
    values = query.get(name, [])
    require(len(values) == 1 and values[0])
    return values[0]


def cookie(name, value, ttl):
    return f"{name}={value}; Max-Age={ttl}; Path=/; Secure; HttpOnly; SameSite=Lax"


def read_cookie(handler, name):
    jar = SimpleCookie()
    jar.load(handler.headers.get("Cookie", ""))
    return jar[name].value if name in jar else ""


def reply(h, status, data=None, *, location=None, cookies=()):
    body = json.dumps(data).encode() if data is not None else b""
    h.send_response(status)
    for name, value in (("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
                        ("Content-Type", "application/json"), ("Content-Length", str(len(body)))):
        h.send_header(name, value)
    if location:
        h.send_header("Location", location)
    for item in cookies:
        h.send_header("Set-Cookie", item)
    h.end_headers()
    h.wfile.write(body)


def endpoint(doc, key):
    url = doc[key]
    parts = urlsplit(url)
    require(parts.scheme == "https" and parts.netloc == urlsplit(ISSUER).netloc
            and parts.path.startswith("/") and not parts.fragment and not parts.query
            and "\\" not in url and not any(c.isspace() for c in url))
    return url


class Pilot:
    def __init__(
        self,
        client_id,
        secret,
        owner,
        account,
        *,
        mode="pilot",
        owner_username="owner",
        allow_remote_otp=False,
        session_service=None,
        context=None,
    ):
        import httpx
        import jwt
        self.http = httpx
        self.jwt = jwt
        self.client_id, self.secret = client_id, secret
        self.owner, self.account = owner, account
        self.mode = mode
        self.owner_username = owner_username
        self.allow_remote_otp = bool(allow_remote_otp)
        self.context = context
        if session_service is None:
            from lite_agent.services.user_session import UserSessionService
            session_service = UserSessionService(db_path=":memory:")
        self.session_service = session_service
        self.lock = threading.Lock()
        self.flows = {}
        self.start_hits = {}
        self.end_urls = {}
        self.idp_checks = {}
        self._discovery_cache = None
        self._jwks_cache = {}
        self._jwks_last_force_refresh = -JWKS_MIN_REFRESH_GAP
        self.idp_introspect_enabled = True
        self._monitor_started = False
        self._startup_cleanup_done = False
        self.generation = 0
        # Revoke any persisted oidc_passkey sessions from before process restart
        # because their in-memory IdP introspection access tokens are gone.
        self._revoke_stale_oidc_sessions_on_startup()

    def _revoke_stale_oidc_sessions_on_startup(self):
        svc = self._sessions_svc()
        if svc is None or not hasattr(svc, "_connection"):
            self._startup_cleanup_done = False
            logger.error("Startup OIDC cleanup unavailable: session service missing _connection; blocking all OIDC sessions")
            return False
        current_time = int(time.time())
        revoked_sids = []
        try:
            with svc._connection() as conn:
                with conn:
                    rows = conn.execute(
                        "SELECT DISTINCT session_id FROM user_sessions "
                        "WHERE auth_method = 'oidc_passkey' AND revoked_at IS NULL"
                    ).fetchall()
                    revoked_sids = [str(r["session_id"]) for r in rows]
                    for sid in revoked_sids:
                        conn.execute(
                            "UPDATE user_sessions SET revoked_at = ? "
                            "WHERE session_id = ? AND revoked_at IS NULL",
                            (current_time, sid),
                        )
                        conn.execute(
                            "UPDATE user_refresh_tokens SET revoked_at = ? "
                            "WHERE session_id = ? AND revoked_at IS NULL",
                            (current_time, sid),
                        )
        except Exception as exc:
            self._startup_cleanup_done = False
            logger.error(
                "Startup revocation of stale oidc_passkey sessions failed; blocking all OIDC sessions until cleanup succeeds: %s",
                exc,
            )
            return False
        self._startup_cleanup_done = True
        ws = self._ws_server()
        if revoked_sids and ws is not None and hasattr(ws, "kick_sessions"):
            ws.kick_sessions(session_ids=revoked_sids, auth_method="oidc_passkey")
        return True

    def authorize_oidc_session(self, session, token=None, *, svc=None, ws=None):
        """Shared runtime guard for API, review meetings, and WebSocket."""
        if not isinstance(session, dict) or session.get("auth_method") != "oidc_passkey":
            return True
        if not self._startup_cleanup_done:
            self._revoke_stale_oidc_sessions_on_startup()
            # Fail closed on the request that observes an uncleaned startup state.
            return False
        sid = str(session.get("session_id") or "")
        if not sid:
            return False
        ok = self._verify_idp_liveness(sid, svc=svc, ws=ws, force=False)
        if not ok and token:
            target_svc = svc or self._sessions_svc()
            if target_svc is not None:
                target_svc.revoke_session(token=token, now=int(time.time()))
        return ok

    def _sessions_svc(self, h=None):
        return _resolve_session_service(self.context, h) or self.session_service

    def _ws_server(self, h=None):
        return _resolve_ws_server(self.context, h)

    def wrap(self, action):
        def handle(h, parsed):
            h._quiet = True  # Never log authorization codes or state.
            try:
                require(h.headers.get("Host") == urlsplit(ORIGIN).netloc
                        and h.headers.get("X-Forwarded-Proto") == "https")
                if h.command == "POST" and action != self.backchannel:
                    origin = h.headers.get("Origin")
                    if action in (self.android_start, self.android_exchange):
                        require(origin is None or origin == ORIGIN)
                    else:
                        require(origin == ORIGIN)
                action(h, parsed)
            except FlowExpiredError:
                if action == self.callback:
                    reply(h, 303, location="/login.html?passkey=expired",
                          cookies=[cookie(FLOW, "", 0)])
                else:
                    reply(h, 403)
            except (ValueError, KeyError, TypeError, self.jwt.PyJWTError) as exc:
                if action == self.callback:
                    logger.warning("OIDC passkey callback rejected (%s)", type(exc).__name__)
                    reply(h, 303, location="/login.html?passkey=failed",
                          cookies=[cookie(FLOW, "", 0)])
                else:
                    reply(h, 403)
            except (self.http.HTTPError, sqlite3.Error, OSError):
                reply(h, 503, {"error": "temporarily unavailable"})
        return handle

    def prune(self):
        now = time.monotonic()
        self.flows = {k: v for k, v in self.flows.items() if now < v["until"]}
        cutoff = now - START_RATE_WINDOW
        self.start_hits = {
            ip: [t for t in hits if t > cutoff]
            for ip, hits in self.start_hits.items()
        }
        self.start_hits = {ip: hits for ip, hits in self.start_hits.items() if hits}

    def _check_start_rate_limit(self, h):
        client_addr = getattr(h, "client_address", None)
        ip = str(h.headers.get("X-Real-IP") or (client_addr[0] if client_addr else "unknown"))
        now = time.monotonic()
        with self.lock:
            self.prune()
            hits = self.start_hits.get(ip, [])
            if len(hits) >= START_RATE_LIMIT:
                return False
            if ip not in self.start_hits and len(self.start_hits) >= START_MAX_TRACKED_IPS:
                # Evict the stalest IP entry so spoofed/bursty sources cannot DoS new legitimate IPs.
                oldest_ip = min(self.start_hits, key=lambda k: self.start_hits[k][-1])
                self.start_hits.pop(oldest_ip, None)
            hits.append(now)
            self.start_hits[ip] = hits
        return True

    def request(self, url, data=None):
        resp = self.http.request("GET" if data is None else "POST", url, data=data,
                                 timeout=5, follow_redirects=False, trust_env=False)
        resp.raise_for_status()
        return resp.json()

    def request_introspect(self, url, access_token, timeout=5.0):
        resp = self.http.request(
            "POST",
            url,
            data={"token": access_token, "token_type_hint": "access_token"},
            auth=(self.client_id, self.secret),
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )
        data = resp.json() if resp.status_code == 200 else None
        return resp.status_code, data

    @staticmethod
    def _cancel_timer(entry):
        timer = entry.get("timer") if isinstance(entry, dict) else None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _hard_deadline(self, entry):
        base = float(entry["last_ok_mono"]) + IDP_OUTAGE_GRACE
        dl = entry.get("deadline_mono")
        return min(base, float(dl)) if dl is not None else base

    def _schedule_deadline_timer_locked(self, session_id, entry):
        self._cancel_timer(entry)
        hard_dl = self._hard_deadline(entry)
        delay = max(0.0, hard_dl - time.monotonic())
        expected_tok = entry.get("access_token")

        def _fire():
            should_revoke = False
            entry_copy = None
            with self.lock:
                cur = self.idp_checks.get(session_id)
                if cur is None or cur.get("access_token") != expected_tok:
                    return
                if time.monotonic() >= self._hard_deadline(cur):
                    should_revoke = True
                    entry_copy = dict(cur)
                else:
                    self._schedule_deadline_timer_locked(session_id, cur)
            if should_revoke and entry_copy is not None:
                self._revoke_idp_session(session_id, entry_copy)

        t = threading.Timer(delay, _fire)
        t.daemon = True
        entry["timer"] = t
        t.start()

    def _revoke_idp_session(self, session_id, entry, svc=None, ws=None):
        svc = svc or self._sessions_svc()
        ws = ws or self._ws_server()
        tok = entry.get("session_token") if isinstance(entry, dict) else None
        if tok and svc is not None:
            svc.revoke_session(token=tok, now=int(time.time()))
        with self.lock:
            old = self.idp_checks.pop(session_id, None)
            self.end_urls.pop(session_id, None)
        self._cancel_timer(old)
        self._cancel_timer(entry)
        if ws is not None and hasattr(ws, "kick_sessions"):
            ws.kick_sessions(session_ids=[session_id], auth_method="oidc_passkey")

    def _drop_in_memory_session(self, session_id):
        with self.lock:
            old = self.idp_checks.pop(session_id, None)
            self.end_urls.pop(session_id, None)
        self._cancel_timer(old)

    def _verify_idp_liveness(self, session_id, *, svc=None, ws=None, force=False):
        if not self._startup_cleanup_done:
            return False
        svc = svc or self._sessions_svc()
        now_mono = time.monotonic()
        now_wall = int(time.time())
        with self.lock:
            entry = self.idp_checks.get(session_id)
            if entry is None:
                # Fail closed if in-memory introspection state is missing.
                return False
            entry_copy = dict(entry)
            hard_dl = self._hard_deadline(entry)
            deadline = entry.get("deadline_mono")
            last_check = entry.get("last_check_mono", 0)

        # Promptly drop locally expired/revoked sessions without calling the IdP.
        expires_at_wall = entry_copy.get("expires_at_wall")
        if expires_at_wall is not None and now_wall >= int(expires_at_wall):
            self._drop_in_memory_session(session_id)
            return False
        local_tok = entry_copy.get("session_token")
        if local_tok and svc is not None:
            local_sess, _ = svc.verify_access_token(
                local_tok, required_scope=None, touch=False, now=now_wall
            )
            if not local_sess:
                self._drop_in_memory_session(session_id)
                return False

        # Enforce unconditional hard deadline before any I/O (covers first slow call & sweep gaps).
        if now_mono >= hard_dl:
            self._revoke_idp_session(session_id, entry_copy, svc=svc, ws=ws)
            return False
        if not force and deadline is None and (now_mono - last_check) < IDP_CHECK_INTERVAL:
            return True

        timeout = max(0.1, min(5.0, hard_dl - now_mono))
        attempt_started = now_mono
        try:
            status_code, data = self.request_introspect(
                entry_copy["introspect_url"],
                entry_copy["access_token"],
                timeout=timeout,
            )
        except Exception:
            now_after = time.monotonic()
            should_revoke = False
            with self.lock:
                cur = self.idp_checks.get(session_id)
                if cur is None or cur.get("access_token") != entry_copy["access_token"]:
                    return False
                if cur.get("deadline_mono") is None:
                    cur["deadline_mono"] = min(attempt_started + IDP_OUTAGE_GRACE, float(cur["last_ok_mono"]) + IDP_OUTAGE_GRACE)
                cur["last_check_mono"] = now_after
                should_revoke = now_after >= self._hard_deadline(cur)
                if not should_revoke:
                    self._schedule_deadline_timer_locked(session_id, cur)
            if should_revoke:
                self._revoke_idp_session(session_id, entry_copy, svc=svc, ws=ws)
                return False
            return True

        now_after = time.monotonic()
        if status_code == 200 and isinstance(data, dict) and data.get("active") is True:
            late_expired = False
            with self.lock:
                cur = self.idp_checks.get(session_id)
                if cur is None or cur.get("access_token") != entry_copy["access_token"]:
                    return False
                # Never allow a late response returning at/after hard deadline to resurrect the session.
                if now_after >= self._hard_deadline(cur):
                    late_expired = True
                else:
                    cur["deadline_mono"] = None
                    cur["last_ok_mono"] = now_after
                    cur["last_check_mono"] = now_after
                    self._schedule_deadline_timer_locked(session_id, cur)
            if late_expired:
                self._revoke_idp_session(session_id, entry_copy, svc=svc, ws=ws)
                return False
            return True

        if status_code in (401, 403) or status_code == 200:
            self._revoke_idp_session(session_id, entry_copy, svc=svc, ws=ws)
            return False

        # Transient 5xx / unexpected status shares the same absolute monotonic deadline.
        should_revoke = False
        with self.lock:
            cur = self.idp_checks.get(session_id)
            if cur is None or cur.get("access_token") != entry_copy["access_token"]:
                return False
            if cur.get("deadline_mono") is None:
                cur["deadline_mono"] = min(attempt_started + IDP_OUTAGE_GRACE, float(cur["last_ok_mono"]) + IDP_OUTAGE_GRACE)
            cur["last_check_mono"] = now_after
            should_revoke = now_after >= self._hard_deadline(cur)
            if not should_revoke:
                self._schedule_deadline_timer_locked(session_id, cur)
        if should_revoke:
            self._revoke_idp_session(session_id, entry_copy, svc=svc, ws=ws)
            return False
        return True

    def sweep_idp_liveness(self, *, force=False):
        with self.lock:
            sids = list(self.idp_checks.keys())
        if not sids:
            return
        if len(sids) == 1:
            self._verify_idp_liveness(sids[0], force=force)
            return
        with ThreadPoolExecutor(max_workers=min(8, len(sids))) as pool:
            list(pool.map(lambda sid: self._verify_idp_liveness(sid, force=force), sids))

    def _ensure_idp_monitor(self):
        with self.lock:
            if self._monitor_started:
                return
            self._monitor_started = True

        def _loop():
            while True:
                time.sleep(IDP_CHECK_INTERVAL)
                try:
                    self.sweep_idp_liveness(force=True)
                except Exception:
                    pass

        t = threading.Thread(target=_loop, name="mail-oidc-idp-monitor", daemon=True)
        t.start()

    def discover(self, *, force=False):
        now_mono = time.monotonic()
        if not force:
            with self.lock:
                cached = self._discovery_cache
                if cached is not None and now_mono < cached[0]:
                    return cached[1]
        doc = self.request(ISSUER + "/.well-known/openid-configuration")
        require(doc["issuer"] == ISSUER)
        # Only cache discovery docs that carry the required core endpoints so a transient
        # partial response cannot poison the cache.
        if all(doc.get(k) for k in ("authorization_endpoint", "token_endpoint", "jwks_uri", "introspection_endpoint")):
            with self.lock:
                self._discovery_cache = (time.monotonic() + DISCOVERY_CACHE_TTL, doc)
        return doc

    def _get_jwks(self, jwks_uri, *, force=False):
        now_mono = time.monotonic()
        with self.lock:
            cached = self._jwks_cache.get(jwks_uri)
            if not force and cached is not None and now_mono < cached[0]:
                return cached[1]
            if force and cached is not None and (now_mono - self._jwks_last_force_refresh) < JWKS_MIN_REFRESH_GAP:
                return cached[1]
        keys = self.request(jwks_uri)["keys"]
        refreshed_mono = time.monotonic()
        with self.lock:
            self._jwks_cache[jwks_uri] = (refreshed_mono + JWKS_CACHE_TTL, keys)
            if force:
                self._jwks_last_force_refresh = refreshed_mono
        return keys

    def verify(self, doc, token):
        header = self.jwt.get_unverified_header(token)
        alg = header["alg"]
        require(alg in ("RS256", "ES256", "EdDSA") and header.get("kid"))
        jwks_uri = endpoint(doc, "jwks_uri")
        keys = self._get_jwks(jwks_uri, force=False)
        candidates = [k for k in keys if k.get("kid") == header["kid"]
                      and k.get("use", "sig") == "sig" and k.get("alg", alg) == alg]
        if not candidates:
            keys = self._get_jwks(jwks_uri, force=True)
            candidates = [k for k in keys if k.get("kid") == header["kid"]
                          and k.get("use", "sig") == "sig" and k.get("alg", alg) == alg]
        require(len(candidates) == 1)
        key = self.jwt.PyJWK.from_dict(candidates[0])
        require(key.algorithm_name == alg)
        claims = self.jwt.decode(token, key, algorithms=[alg], issuer=ISSUER, audience=self.client_id,
                                 options={"require": ["exp", "iat", "iss", "aud"]})
        require(claims["aud"] in (self.client_id, [self.client_id]))
        return claims

    def status(self, h, parsed):
        from lite_agent.features.review_meeting.http_adapter import is_password_login_enabled
        cfg = getattr(self.context, "config", None) if self.context is not None else None
        if cfg is None:
            srv = getattr(h, "server", None)
            api_srv = getattr(srv, "api_server", None)
            cfg = getattr(api_srv, "config", None) if api_srv else None
        reply(h, 200, {
            "enabled": True,
            "mode": self.mode,
            "android_enabled": self.mode == "full",
            "password_login_enabled": is_password_login_enabled(cfg),
        })

    def start(self, h, parsed):
        if not self._check_start_rate_limit(h):
            return reply(h, 429, {"error": "too many login requests"})
        url = endpoint(self.discover(), "authorization_endpoint")
        browser, state, nonce, verifier = [secrets.token_urlsafe(32) for _ in range(4)]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        with self.lock:
            self.prune()
            require(len(self.flows) < 256)
            self.flows[browser] = dict(state=state, nonce=nonce, verifier=verifier,
                                       until=time.monotonic() + WINDOW, started=int(time.time()),
                                       generation=self.generation)
        # Omit prompt=login and use max_age=WINDOW instead of max_age=0: Pocket ID v3.2.0
        # treats any post-approval delay (>0s) after cross-device REMOTE_SIGN_IN as stale
        # under max_age=0 and flips reauthentication_required=1, trapping PCs without local
        # WebAuthn. Callback still strictly enforces auth_time >= flow["started"] - AUTH_TIME_SKEW
        # so a pre-existing IdP session cannot silently bypass login.
        params = dict(client_id=self.client_id, redirect_uri=CALLBACK, response_type="code",
                      response_mode="query", scope="openid profile", state=state, nonce=nonce,
                      code_challenge=challenge, code_challenge_method="S256", max_age=WINDOW)
        reply(h, 303, location=url + "?" + urlencode(params), cookies=[cookie(FLOW, browser, WINDOW)])

    @staticmethod
    def _android_body(h, parsed):
        require(not parsed.query and not h.headers.get("Cookie")
                and not h.headers.get("Authorization")
                and h.headers.get("Content-Type", "").split(";")[0] == "application/json")
        size = int(h.headers.get("Content-Length", "0"))
        require(0 < size <= 4096)
        data = json.loads(h.rfile.read(size).decode("utf-8"))
        require(isinstance(data, dict) and all(isinstance(v, str) for v in data.values()))
        return data

    def android_start(self, h, parsed):
        if not self._check_start_rate_limit(h):
            return reply(h, 429)
        challenge = self._android_body(h, parsed)["challenge"]
        require(re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge))
        doc = self.discover()
        auth_url = endpoint(doc, "authorization_endpoint")
        token_url = endpoint(doc, "token_endpoint")
        state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.lock:
            self.prune()
            require(len(self.flows) < 256)
            self.flows["android:" + state] = dict(
                nonce=nonce, challenge=challenge, until=time.monotonic() + WINDOW,
                started=int(time.time()), generation=self.generation)
        reply(h, 200, dict(clientId=self.client_id, authorization=auth_url, token=token_url,
                           nonce=nonce, state=state, maxAge=WINDOW))

    def android_exchange(self, h, parsed):
        data = self._android_body(h, parsed)
        verifier, code = data["verifier"], data["code"]
        require(code and re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier))
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        key = "android:" + data["state"]
        with self.lock:
            self.prune()
            flow = self.flows.get(key)
            require(flow and secrets.compare_digest(flow["challenge"], challenge))
            del self.flows[key]
        self._complete(h, flow, code, verifier, android=True)

    def callback(self, h, parsed):
        query = parse_qs(parsed.query, max_num_fields=16)
        browser = read_cookie(h, FLOW)
        with self.lock:
            self.prune()
            flow = self.flows.pop(browser, None) if ":" not in browser else None
        if not flow:
            raise FlowExpiredError("authorization flow missing or expired")
        require("error" not in query and secrets.compare_digest(flow["state"], one(query, "state")))
        self._complete(h, flow, one(query, "code"), flow["verifier"])

    def _complete(self, h, flow, code, verifier, *, android=False):
        doc = self.discover()
        token = self.request(endpoint(doc, "token_endpoint"), dict(
            grant_type="authorization_code", code=code, redirect_uri=ANDROID_CALLBACK if android else CALLBACK,
            client_id=self.client_id, client_secret=self.secret, code_verifier=verifier))
        claims = self.verify(doc, token["id_token"])
        now_wall = time.time()
        amr = claims.get("amr")
        auth_time = claims.get("auth_time")
        has_sid = "sid" in claims
        idp_sid = claims.get("sid") if has_sid else None
        require(claims["sub"] == self.owner and claims["nonce"] == flow["nonce"]
                and (not has_sid or (isinstance(idp_sid, str) and bool(idp_sid)))
                and claims.get("azp", self.client_id) == self.client_id
                and isinstance(amr, list)
                and isinstance(auth_time, (int, float)) and not isinstance(auth_time, bool)
                and (flow["started"] - AUTH_TIME_SKEW) <= auth_time <= (now_wall + AUTH_TIME_SKEW)
                and "events" not in claims)
        if "phr" in amr:
            session_lifetime = LIFETIME
            device_name = "passkey-android" if android else "passkey-qr-browser"
        elif not android and "otp" in amr and self.allow_remote_otp:
            # Explicit opt-in (MAIL_OIDC_ALLOW_REMOTE_OTP=1) for Pocket ID v3.2.0 Bluetooth-free
            # cross-device REMOTE_SIGN_IN. Only enable when Email/Admin one-time login codes are
            # disabled and 403-blocked. Enforce a stricter 30-minute absolute lifetime cap.
            session_lifetime = OTP_LIFETIME
            device_name = "remote-approved-browser"
        else:
            raise ValueError("unsupported amr")
        # Pocket ID omits the `sid` claim when the user selects "Don't stay signed in"
        # (ephemeral unremembered browser session). Keep it capped at OTP_LIFETIME (30 min)
        # while still enforcing 15s introspect, 15m idle timeout, and sub-only global BCL.
        if idp_sid is None:
            session_lifetime = min(session_lifetime, OTP_LIFETIME)
            device_id = f"oidc:ephem:{secrets.token_hex(6)}"
        else:
            device_id = f"oidc:{idp_sid[:16]}"
        end = endpoint(doc, "end_session_endpoint")
        # Require introspection_endpoint and access_token unconditionally so no unmonitored OIDC session can be minted.
        introspect_url = endpoint(doc, "introspection_endpoint")
        idp_access_token = token.get("access_token") if isinstance(token, dict) else None
        require(isinstance(idp_access_token, str) and bool(idp_access_token.strip()))
        if not self._startup_cleanup_done and not self._revoke_stale_oidc_sessions_on_startup():
            raise sqlite3.OperationalError("OIDC startup cleanup incomplete")
        svc = self._sessions_svc(h)
        prev_tok = None if android else read_cookie(h, SESSION)
        csrf_token = secrets.token_urlsafe(32)
        # Strict privilege separation: pilot read-only sessions MUST NOT receive user:general
        session_scope = "user:general" if self.mode == "full" else "mail:pilot_read"
        # Hold self.lock across generation check, session creation, and end_url registration
        # so a concurrent sub-only global backchannel logout cannot race between check and insert.
        with self.lock:
            if time.monotonic() >= flow["until"]:
                raise FlowExpiredError("authorization flow expired")
            require(flow["generation"] == self.generation)
            if prev_tok:
                prev_sess, _ = svc.verify_access_token(
                    prev_tok, required_scope=None, touch=False, now=int(now_wall)
                )
                svc.revoke_session(token=prev_tok, now=int(now_wall))
                if prev_sess and prev_sess.get("session_id"):
                    self._cancel_timer(self.idp_checks.pop(prev_sess["session_id"], None))
                    self.end_urls.pop(prev_sess["session_id"], None)
            created = svc.create_session(
                self.owner_username,
                device_id=device_id,
                device_name=device_name,
                remember_me=False,
                scopes=[session_scope],
                access_ttl=session_lifetime,
                idle_ttl=IDLE,
                auth_method="oidc_passkey",
                idp_sid=idp_sid,
                csrf_token=csrf_token,
                now=int(now_wall),
            )
            now_mono = time.monotonic()
            entry = {
                "access_token": idp_access_token,
                "introspect_url": introspect_url,
                "session_token": created["session_token"],
                "expires_at_wall": created["expires_at"],
                "last_ok_mono": now_mono,
                "last_check_mono": now_mono,
                "deadline_mono": None,
                "timer": None,
            }
            self.end_urls[created["session_id"]] = end
            self.idp_checks[created["session_id"]] = entry
            self._schedule_deadline_timer_locked(created["session_id"], entry)
        self._ensure_idp_monitor()
        if android:
            return reply(h, 200, dict(success=True, username=self.owner_username,
                                      session_id=created["session_id"], session_token=created["session_token"],
                                      expires_at=created["expires_at"], scopes=[session_scope]))
        dest = "/" if self.mode == "full" else "/passkey.html"
        reply(h, 303, location=dest, cookies=[
            cookie(FLOW, "", 0), cookie(SESSION, created["session_token"], session_lifetime)])

    def _current_session(self, h, *, touch=False):
        key = read_cookie(h, SESSION)
        if not key:
            return None, None
        svc = self._sessions_svc(h)
        required_scope = "user:general" if self.mode == "full" else "mail:pilot_read"
        session, _ = svc.verify_access_token(
            key, required_scope=required_scope, touch=touch, now=int(time.time())
        )
        if not session or session.get("auth_method") != "oidc_passkey":
            return None, None
        if not self.authorize_oidc_session(session, token=key, svc=svc, ws=self._ws_server(h)):
            return None, None
        return key, session

    def session_info(self, h, parsed):
        # Polling must never extend the idle deadline.
        require(h.headers.get("X-Mail-View") == "1")
        _, session = self._current_session(h, touch=False)
        if not session:
            return reply(h, 401)
        reply(h, 200, dict(
            enabled=True,
            mode=self.mode,
            username=session["username"],
            csrf=session["csrf_token"],
            ttl=session["ttl"],
            scopes=session["scopes"],
            has_review_access=True,
        ))

    def inbox(self, h, parsed):
        from lite_agent.integrations.mail.paths import get_statement_db_path
        require(h.headers.get("X-Mail-View") == "1")
        key, session = self._current_session(h, touch=False)
        if not session:
            return reply(h, 401)
        path = Path(get_statement_db_path()).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT sender, subject, email_date, summary FROM email_summaries "
                              "WHERE account_name = ? ORDER BY email_date DESC, id DESC LIMIT 20",
                              (self.account,)).fetchall()
        # Extend idle TTL only after read succeeds and session is still active
        _, refreshed = self._current_session(h, touch=True)
        if not refreshed or refreshed["session_id"] != session["session_id"]:
            return reply(h, 401)
        reply(h, 200, dict(emails=[dict(row) for row in rows], csrf=refreshed["csrf_token"], ttl=refreshed["ttl"]))

    def logout(self, h, parsed):
        key, session = self._current_session(h, touch=False)
        end = None
        if session:
            require(secrets.compare_digest(session.get("csrf_token") or "", h.headers.get("X-Mail-CSRF", "")))
            svc = self._sessions_svc(h)
            svc.revoke_session(token=key, now=int(time.time()))
            with self.lock:
                end = self.end_urls.pop(session["session_id"], None)
                old_chk = self.idp_checks.pop(session["session_id"], None)
            self._cancel_timer(old_chk)
            ws = self._ws_server(h)
            if ws is not None and hasattr(ws, "kick_sessions"):
                ws.kick_sessions(session_ids=[session["session_id"]], auth_method="oidc_passkey")
        logout_params = urlencode({
            "client_id": self.client_id,
            "post_logout_redirect_uri": POST_LOGOUT_REDIRECT,
        })
        if end:
            location = end + "?" + logout_params
        elif session:
            try:
                end = endpoint(self.discover(), "end_session_endpoint")
                location = end + "?" + logout_params
            except Exception:
                location = "/login.html"
        else:
            location = "/login.html"
        reply(h, 200, {"next": location}, cookies=[cookie(SESSION, "", 0), cookie(FLOW, "", 0)])

    def backchannel(self, h, parsed):
        length = int(h.headers.get("Content-Length", 0))
        require(0 < length <= 16384 and h.headers.get_content_type() == "application/x-www-form-urlencoded")
        token = one(parse_qs(h.rfile.read(length).decode(), max_num_fields=4), "logout_token")
        claims = self.verify(self.discover(), token)
        now_wall = time.time()
        require(claims["events"] == {EVENT: {}} and "nonce" not in claims
                and claims["iat"] >= now_wall - WINDOW and claims["jti"]
                and ("sid" in claims or "sub" in claims)
                and ("sub" not in claims or claims["sub"] == self.owner))
        sid = claims.get("sid")
        if "sid" in claims:
            require(isinstance(sid, str) and sid)
        svc = self._sessions_svc(h)
        ws = self._ws_server(h)
        if sid:
            accepted, revoked_sids = svc.apply_backchannel_logout(
                claims["jti"],
                int(claims["exp"]),
                idp_sid=sid,
                sid_block_ttl=LIFETIME,
                now=int(now_wall),
            )
            require(accepted)
            with self.lock:
                for rs in revoked_sids:
                    self.end_urls.pop(rs, None)
                    self._cancel_timer(self.idp_checks.pop(rs, None))
            if ws is not None and hasattr(ws, "kick_sessions"):
                ws.kick_sessions(session_ids=revoked_sids, idp_sids=[sid], auth_method="oidc_passkey")
        else:
            # sub-only global logout: atomically consume jti & revoke all oidc_passkey sessions
            with self.lock:
                accepted, revoked_sids = svc.apply_backchannel_logout(
                    claims["jti"],
                    int(claims["exp"]),
                    username=self.owner_username,
                    auth_method="oidc_passkey",
                    now=int(now_wall),
                )
                require(accepted)
                self.generation += 1
                self.end_urls.clear()
                old_checks = list(self.idp_checks.values())
                self.idp_checks.clear()
            for chk in old_checks:
                self._cancel_timer(chk)
            if ws is not None and hasattr(ws, "kick_sessions"):
                ws.kick_sessions(
                    session_ids=revoked_sids,
                    usernames=[self.owner_username],
                    auth_method="oidc_passkey",
                )
        reply(h, 200)
