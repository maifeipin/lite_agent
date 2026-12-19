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
import os
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

ISSUER = "https://auth.maifeipin.com"
ORIGIN = "https://mail.maifeipin.com"
ROOT = "/api/v1/auth/passkey"
CALLBACK = ORIGIN + "/agent" + ROOT + "/callback"
FLOW = "__Host-mail-flow"
SESSION = "__Host-mail-session"
EVENT = "http://schemas.openid.net/event/backchannel-logout"
IDLE, LIFETIME, WINDOW = 900, 7200, 300
AUTH_TIME_SKEW = 5
START_RATE_LIMIT = 20
START_RATE_WINDOW = 60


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
        session_service=session_svc,
        context=context,
    )
    routes = [
        ("GET", ROOT + "/status", pilot.status),
        ("POST", ROOT + "/start", pilot.start),
        ("GET", ROOT + "/callback", pilot.callback),
        ("GET", ROOT + "/session", pilot.session_info),
        ("POST", ROOT + "/logout", pilot.logout),
        ("POST", "/backchannel-logout", pilot.backchannel),
    ]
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
        self.context = context
        if session_service is None:
            from lite_agent.services.user_session import UserSessionService
            session_service = UserSessionService(db_path=":memory:")
        self.session_service = session_service
        self.lock = threading.Lock()
        self.flows = {}
        self.start_hits = {}
        self.end_urls = {}
        self.generation = 0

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
                    require(h.headers.get("Origin") == ORIGIN)
                action(h, parsed)
            except (ValueError, KeyError, TypeError, self.jwt.PyJWTError):
                if action == self.callback:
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
            if len(hits) >= START_RATE_LIMIT or (ip not in self.start_hits and len(self.start_hits) >= 2048):
                return False
            hits.append(now)
            self.start_hits[ip] = hits
        return True

    def request(self, url, data=None):
        resp = self.http.request("GET" if data is None else "POST", url, data=data,
                                 timeout=5, follow_redirects=False, trust_env=False)
        resp.raise_for_status()
        return resp.json()

    def discover(self):
        doc = self.request(ISSUER + "/.well-known/openid-configuration")
        require(doc["issuer"] == ISSUER)
        return doc

    def verify(self, doc, token):
        header = self.jwt.get_unverified_header(token)
        alg = header["alg"]
        require(alg in ("RS256", "ES256", "EdDSA") and header.get("kid"))
        keys = self.request(endpoint(doc, "jwks_uri"))["keys"]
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
        reply(h, 200, {"enabled": True, "mode": self.mode})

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
        params = dict(client_id=self.client_id, redirect_uri=CALLBACK, response_type="code",
                      response_mode="query", scope="openid profile", state=state, nonce=nonce,
                      code_challenge=challenge, code_challenge_method="S256", prompt="login", max_age=0)
        reply(h, 303, location=url + "?" + urlencode(params), cookies=[cookie(FLOW, browser, WINDOW)])

    def callback(self, h, parsed):
        query = parse_qs(parsed.query, max_num_fields=16)
        browser = read_cookie(h, FLOW)
        with self.lock:
            self.prune()
            flow = self.flows.pop(browser, None)
        require(flow and "error" not in query and secrets.compare_digest(flow["state"], one(query, "state")))
        doc = self.discover()
        token = self.request(endpoint(doc, "token_endpoint"), dict(
            grant_type="authorization_code", code=one(query, "code"), redirect_uri=CALLBACK,
            client_id=self.client_id, client_secret=self.secret, code_verifier=flow["verifier"]))
        claims = self.verify(doc, token["id_token"])
        now_wall = time.time()
        require(claims["sub"] == self.owner and claims["nonce"] == flow["nonce"]
                and isinstance(claims["sid"], str) and claims["sid"]
                and claims.get("azp", self.client_id) == self.client_id
                and isinstance(claims["amr"], list) and "phr" in claims["amr"]
                and (flow["started"] - AUTH_TIME_SKEW) <= claims["auth_time"] <= (now_wall + AUTH_TIME_SKEW)
                and "events" not in claims)
        end = endpoint(doc, "end_session_endpoint")
        svc = self._sessions_svc(h)
        prev_tok = read_cookie(h, SESSION)
        csrf_token = secrets.token_urlsafe(32)
        # Strict privilege separation: pilot read-only sessions MUST NOT receive user:general
        session_scope = "user:general" if self.mode == "full" else "mail:pilot_read"
        # Hold self.lock across generation check, session creation, and end_url registration
        # so a concurrent sub-only global backchannel logout cannot race between check and insert.
        with self.lock:
            require(time.monotonic() < flow["until"] and flow["generation"] == self.generation)
            if prev_tok:
                svc.revoke_session(token=prev_tok, now=int(now_wall))
            created = svc.create_session(
                self.owner_username,
                device_id=f"oidc:{claims['sid'][:16]}",
                device_name="passkey-qr-browser",
                remember_me=False,
                scopes=[session_scope],
                access_ttl=LIFETIME,
                idle_ttl=IDLE,
                auth_method="oidc_passkey",
                idp_sid=claims["sid"],
                csrf_token=csrf_token,
                now=int(now_wall),
            )
            self.end_urls[created["session_id"]] = end
        dest = "/" if self.mode == "full" else "/passkey.html"
        reply(h, 303, location=dest, cookies=[
            cookie(FLOW, "", 0), cookie(SESSION, created["session_token"], LIFETIME)])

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
            ws = self._ws_server(h)
            if ws is not None and hasattr(ws, "kick_sessions"):
                ws.kick_sessions(session_ids=[session["session_id"]], auth_method="oidc_passkey")
        if end:
            location = end + "?" + urlencode({"client_id": self.client_id})
        elif session:
            try:
                end = endpoint(self.discover(), "end_session_endpoint")
                location = end + "?" + urlencode({"client_id": self.client_id})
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
            if ws is not None and hasattr(ws, "kick_sessions"):
                ws.kick_sessions(
                    session_ids=revoked_sids,
                    usernames=[self.owner_username],
                    auth_method="oidc_passkey",
                )
        reply(h, 200)
