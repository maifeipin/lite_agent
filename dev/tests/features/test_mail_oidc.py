"""No live credentials, network endpoints or user data are used."""
import base64
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit, urlencode

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from lite_agent.channels.api import ApiHandler
from lite_agent.features.review_meeting import mail_oidc as oidc
from lite_agent.services.routes import RouteRegistry

_OMIT = object()


class Socket:
    def __init__(self, data):
        self.data = data
        self.out = bytearray()

    def settimeout(self, _value):
        pass

    def makefile(self, *_args):
        return io.BytesIO(self.data)

    def sendall(self, data):
        self.out.extend(data)


class MailPilotTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'messages.db'
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE email_summaries(id,account_name,sender,subject,email_date,summary)")
        db.executemany("INSERT INTO email_summaries VALUES(1,?,'sender',?,123,'body')",
                       [('one', 'visible'), ('two', 'private')])
        db.commit()
        db.close()
        env = patch.dict(os.environ, MAIL_PASSKEY_PILOT='1', MAIL_OIDC_OWNER_SUB='owner',
                         MAIL_OIDC_CLIENT_ID='pilot', MAIL_OIDC_CLIENT_SECRET='fixture',
                         MAIL_OIDC_ACCOUNT='one', MAIL_STATEMENT_DB_PATH=str(path),
                         MAIL_OIDC_SESSION_DB=str(Path(tmp.name) / 'user_sessions.db'))
        env.start()
        self.addCleanup(env.stop)
        self.routes = RouteRegistry()
        self.ctx = SimpleNamespace(register_route=self.routes.register)
        self.server = SimpleNamespace(api_server=SimpleNamespace(route_registry=self.routes, config={}))
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.overrides = {}
        self.now = 0
        self.wall = int(time.time())
        clock = patch.object(
            oidc,
            "time",
            SimpleNamespace(time=lambda: self.wall, monotonic=lambda: self.now),
        )
        clock.start()
        self.addCleanup(clock.stop)
        us_clock = patch("lite_agent.services.user_session.time.time", side_effect=lambda: self.wall)
        us_clock.start()
        self.addCleanup(us_clock.stop)
        provider = patch.object(oidc.Pilot, 'request', self.provider)
        provider.start()
        self.addCleanup(provider.stop)
        intro = patch.object(oidc.Pilot, 'request_introspect', lambda *_a, **_kw: (200, {'active': True}))
        intro.start()
        self.addCleanup(intro.stop)
        mon = patch.object(oidc.Pilot, '_ensure_idp_monitor', lambda _self: None)
        mon.start()
        self.addCleanup(mon.stop)
        oidc.register(self.ctx)

    def sign(self, **claims):
        now = int(self.wall)
        body = dict(iss=oidc.ISSUER, iat=now, exp=now+120, aud=['pilot'], sid='abc', sub='owner')
        for k, v in claims.items():
            if v is _OMIT:
                body.pop(k, None)
            else:
                body[k] = v
        return jwt.encode(body, self.key, algorithm='ES256', headers={'kid': 'test'})

    def provider(self, url, data=None):
        if url.endswith('/openid-configuration'):
            return dict(issuer=oidc.ISSUER, authorization_endpoint=oidc.ISSUER+'/authorize',
                        token_endpoint=oidc.ISSUER+'/token', jwks_uri=oidc.ISSUER+'/keys',
                        end_session_endpoint=oidc.ISSUER+'/logout',
                        introspection_endpoint=oidc.ISSUER+'/introspect')
        if url.endswith('/keys'):
            key = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(self.key.public_key()))
            return {'keys': [dict(key, kid='test', alg='ES256')]}
        self.assertEqual(url, oidc.ISSUER+'/token')
        self.assertEqual(data['redirect_uri'], oidc.CALLBACK)
        digest = hashlib.sha256(data['code_verifier'].encode()).digest()
        self.assertEqual(base64.urlsafe_b64encode(digest).decode().rstrip('='), self.params['code_challenge'][0])
        claims = dict(nonce=self.params['nonce'][0], auth_time=int(self.wall), amr=['phr'])
        claims.update(self.overrides)
        return {'id_token': self.sign(**claims), 'access_token': 'pilot-idp-at-fixture'}

    def call(self, path, cookie='', method='GET', origin=oidc.ORIGIN, csrf='', form=None, headers=None):
        target = path if path.startswith('/') else '/agent'+oidc.ROOT+'/'+path
        body = urlencode(form or {})
        extra_hdrs = ''.join(f'{k}: {v}\r\n' for k, v in (headers or {}).items())
        raw = (f'{method} {target} HTTP/1.0\r\nHost: mail.maifeipin.com\r\n'
               f'X-Forwarded-Proto: https\r\nCookie: {cookie}\r\nOrigin: {origin}\r\n'
               f'X-Mail-CSRF: {csrf}\r\nX-Mail-View: 1\r\n{extra_hdrs}'
               f'Content-Type: application/x-www-form-urlencoded\r\nContent-Length: {len(body)}\r\n\r\n{body}')
        sock = Socket(raw.encode())
        ApiHandler(sock, ('127.0.0.1', 1), self.server)
        response = HTTPResponse(Socket(bytes(sock.out)))
        response.begin()
        return response

    def start(self):
        r = self.call('start', method='POST')
        self.assertEqual(r.status, 303)
        self.params = parse_qs(urlsplit(r.getheader('Location')).query)
        self.assertNotIn('prompt', self.params)
        for k, v in [('max_age', '300'), ('code_challenge_method', 'S256')]:
            self.assertEqual(self.params[k], [v])
        return 'callback?code=test&state='+self.params['state'][0], r.getheader('Set-Cookie').split(';')[0]

    def login(self):
        path, flow = self.start()
        r = self.call(path, flow)
        self.assertEqual(r.getheader('Location'), '/passkey.html')
        self.assertEqual(self.call(path, flow).getheader('Location'), '/login.html?passkey=expired')
        c = r.headers.get_all('Set-Cookie')[-1]
        for part in ('__Host-mail-session=', 'Secure', 'HttpOnly', 'SameSite=Lax', 'Path=/'):
            self.assertIn(part, c)
        return c.split(';')[0]

    def test_disabled_and_unmapped(self):
        with patch.dict(os.environ, MAIL_PASSKEY_PILOT='0'):
            oidc.register(self.ctx)  # duplicate registrations would raise
        with patch.dict(os.environ, MAIL_OIDC_OWNER_SUB=''):
            with self.assertRaises(ValueError):
                oidc.register(self.ctx)

    def test_login_read_and_logout(self):
        self.assertEqual(self.call('start', method='POST', origin='https://elsewhere.invalid').status, 403)
        self.assertEqual(self.call('inbox').status, 401)
        sid = self.login()
        response = self.call('inbox', sid)
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        data = json.loads(response.read())
        self.assertEqual([m['subject'] for m in data['emails']], ['visible'])
        self.assertEqual(self.call('logout', sid, 'POST').status, 403)
        self.assertEqual(self.call('logout', sid, 'POST', csrf=data['csrf']).status, 200)
        self.assertEqual(self.call('inbox', sid).status, 401)

    def test_callback_binding_and_ttl(self):
        path, flow = self.start()
        self.assertEqual(self.call(path).getheader('Location'), '/login.html?passkey=expired')
        self.now = 301
        self.assertEqual(self.call(path, flow).getheader('Location'), '/login.html?passkey=expired')

    def test_identity_constraints(self):
        for bad in [dict(sub='stranger'), dict(aud=['other']), dict(iss='https://other.invalid'),
                    dict(auth_time=1), dict(auth_time=int(self.wall) - oidc.AUTH_TIME_SKEW - 1),
                    dict(auth_time=int(self.wall) + oidc.AUTH_TIME_SKEW + 10),
                    dict(auth_time=True), dict(nonce='old'),
                    dict(sid=''), dict(sid=None), dict(sid=123),
                    dict(amr=['otp']), dict(amr=['pwd']), dict(amr=[]), dict(amr=['sms']), dict(exp=1)]:
            with self.subTest(bad=bad):
                self.overrides = bad
                r = self.call(*self.start())
                self.assertEqual(r.getheader('Location'), '/login.html?passkey=failed')

    def test_otp_remote_approval_opt_in_shorter_cap_and_fresh_auth_time(self):
        base_wall = self.wall
        route_handler = self.routes.match("GET", oidc.ROOT + "/session")["handler"]
        pilot = next(
            (cell.cell_contents if hasattr(cell.cell_contents, "idp_checks") else getattr(cell.cell_contents, "__self__", None))
            for cell in (route_handler.__closure__ or ())
            if hasattr(cell.cell_contents, "idp_checks") or hasattr(getattr(cell.cell_contents, "__self__", None), "idp_checks")
        )
        # 1. Default off: amr=['otp'] is rejected even with fresh auth_time
        self.assertFalse(pilot.allow_remote_otp)
        self.overrides = dict(amr=['otp'], auth_time=int(base_wall))
        self.assertEqual(self.call(*self.start()).getheader('Location'), '/login.html?passkey=failed')

        # 2. Explicit opt-in: stale auth_time before flow started is STILL rejected
        pilot.allow_remote_otp = True
        self.overrides = dict(amr=['otp'], auth_time=int(base_wall) - 30)
        self.assertEqual(self.call(*self.start()).getheader('Location'), '/login.html?passkey=failed')

        # 3. Explicit opt-in + fresh auth_time (approved after start): succeeds with 30m cap
        self.overrides = dict(amr=['otp'], auth_time=int(base_wall))
        path, flow = self.start()
        r = self.call(path, flow)
        self.assertEqual(r.getheader('Location'), '/passkey.html')
        c = r.headers.get_all('Set-Cookie')[-1]
        self.assertIn(f'Max-Age={oidc.OTP_LIFETIME}', c)
        sid = c.split(';', 1)[0]
        tok = sid.split('=', 1)[1]
        sess, _ = pilot._sessions_svc(None).verify_access_token(
            tok, required_scope=None, touch=False, now=int(base_wall)
        )
        self.assertEqual(sess['device_name'], 'remote-approved-browser')
        self.assertEqual(sess['expires_at'] - int(base_wall), oidc.OTP_LIFETIME)
        # Active keep-alive works up to 1780s, then expires at 1800s (shorter than 2h phr cap)
        for _ in range(3):
            for _ in range(29):
                self.now += 20
                self.wall = base_wall + self.now
                pilot.sweep_idp_liveness(force=True)
            self.assertEqual(self.call('inbox', sid).status, 200)
        self.now = oidc.OTP_LIFETIME + 1
        self.wall = base_wall + self.now
        self.assertEqual(self.call('inbox', sid).status, 401)

    def test_ephemeral_unremembered_session_without_sid_claim(self):
        # When user selects "Don't stay signed in" in Pocket ID, id_token omits `sid`.
        self.overrides = dict(sid=_OMIT, amr=['phr'])
        path, flow = self.start()
        r = self.call(path, flow)
        self.assertEqual(r.getheader('Location'), '/passkey.html')
        c = r.headers.get_all('Set-Cookie')[-1]
        self.assertIn(f'Max-Age={oidc.OTP_LIFETIME}', c)
        sid = c.split(';', 1)[0]
        self.assertEqual(self.call('session', sid).status, 200)
        # sub-only global backchannel logout must still revoke sid-less ephemeral sessions
        logout = self.sign(sid=_OMIT, events={oidc.EVENT: {}}, jti='global-ephem-1')
        self.assertEqual(
            self.call('/backchannel-logout', method='POST', form={'logout_token': logout}).status,
            200,
        )
        self.assertEqual(self.call('inbox', sid).status, 401)

    def test_start_rate_limit_evicts_oldest_ip_instead_of_global_dos(self):
        with patch.object(oidc, 'START_MAX_TRACKED_IPS', 3):
            for idx in range(1, 6):
                self.now += 1
                r = self.call('start', method='POST', headers={'X-Real-IP': f'198.51.100.{idx}'})
                self.assertEqual(r.status, 303, f"New legitimate IP #{idx} should not be DoS-blocked")

    def test_discovery_and_jwks_caching_and_kid_rotation(self):
        hits = {'disc': 0, 'jwks': 0}
        active_kid = {'kid': 'test'}
        active_key = {'key': self.key}
        orig_provider = self.provider

        def _counting_provider(url, data=None):
            if url.endswith('/openid-configuration'):
                hits['disc'] += 1
                return orig_provider(url, data)
            if url.endswith('/keys'):
                hits['jwks'] += 1
                jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(active_key['key'].public_key()))
                jwk.update(kid=active_kid['kid'], use='sig', alg='ES256')
                return {'keys': [jwk]}
            if url.endswith('/token'):
                now = int(self.wall)
                body = dict(iss=oidc.ISSUER, iat=now, exp=now + 120, aud=['pilot'], sid='abc',
                            sub='owner', nonce=self.params['nonce'][0], auth_time=now, amr=['phr'])
                tok = jwt.encode(body, active_key['key'], algorithm='ES256', headers={'kid': active_kid['kid']})
                return {'id_token': tok, 'access_token': 'idp-at-cache-1'}
            return orig_provider(url, data)

        with patch.object(oidc.Pilot, 'request', side_effect=_counting_provider):
            self.login()
            self.login()
            self.assertEqual(hits['disc'], 1)
            self.assertEqual(hits['jwks'], 1)
            # Rotate signing key to a new kid; verify triggers one forced JWKS refresh and succeeds
            active_key['key'] = ec.generate_private_key(ec.SECP256R1())
            active_kid['kid'] = 'test-v2'
            self.login()
            self.assertEqual(hits['jwks'], 2)

    def test_timeouts(self):
        # Mint both sessions at real wall clock so PyJWT iat/exp stay valid
        base_wall = self.wall
        sid = self.login()
        sid2 = self.login()
        # Simulate periodic 15s background introspect keep-alives so healthy sessions reach 15m idle / 2h caps
        for _ in range(59):
            self.now += 15
            self.wall = base_wall + self.now
            self.assertEqual(self.call('session', sid).status, 200)
        self.now = 899
        self.wall = base_wall + 899
        self.assertEqual(self.call('session', sid).status, 200)
        self.now = 900
        self.wall = base_wall + 900
        self.assertEqual(self.call('inbox', sid).status, 401)
        # Rewind clock to sid2 mint time and confirm 2h absolute cap even when actively used
        self.now = 0
        self.wall = base_wall
        route_handler = self.routes.match("GET", oidc.ROOT + "/session")["handler"]
        pilot = next(
            (c.cell_contents if hasattr(c.cell_contents, "idp_checks") else getattr(c.cell_contents, "__self__", None))
            for c in (route_handler.__closure__ or ())
            if hasattr(c.cell_contents, "idp_checks") or hasattr(getattr(c.cell_contents, "__self__", None), "idp_checks")
        )
        with pilot.lock:
            for chk in pilot.idp_checks.values():
                chk["last_ok_mono"] = 0
                chk["last_check_mono"] = 0
                chk["deadline_mono"] = None
        for step in range(1, 9):
            for _ in range(40):
                self.now += 20
                self.wall += 20
                pilot.sweep_idp_liveness(force=True)
            self.assertEqual(self.call('inbox', sid2).status, 200)
        self.now += 800
        self.wall += 800
        self.assertEqual(self.call('inbox', sid2).status, 401)

    def test_backchannel(self):
        sid = self.login()
        logout = self.sign(events={oidc.EVENT: {}}, jti='unique')
        def post(token):
            return self.call('/backchannel-logout', method='POST', form={'logout_token': token}).status
        self.assertEqual(post(logout[:-12]+'XXXXXXXXXXXX'), 403)
        self.assertEqual(self.call('session', sid).status, 200)
        self.assertEqual(post(logout), 200)
        self.assertEqual(post(logout), 403)
        self.assertEqual(self.call('inbox', sid).status, 401)


class FullDashboardUnifiedAuthTest(unittest.TestCase):
    """End-to-end tests for unified Passkey cookie SSO across Dashboard modules."""

    def setUp(self):
        from lite_agent.services.user_session import UserSessionService
        from lite_agent.features.pc_cli.hub import PcCliHub
        from lite_agent.features.pc_cli.repository import PcCliRepository
        from lite_agent.features.pc_cli.ws_server import PcCliWsServer
        from lite_agent.features.review_meeting import http_adapter

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        if os.name == "nt":
            # Release sqlite connection cycles before Windows removes fixture files.
            import gc
            self.addCleanup(gc.collect)
        self.tmp_dir = Path(tmp.name)
        self.session_db = self.tmp_dir / "user_sessions.db"
        self.review_db = self.tmp_dir / "review_meetings.db"
        self.user_sessions = UserSessionService(db_path=str(self.session_db))

        self.wall = int(time.time())
        self.now = 0
        p1 = patch.object(oidc, "time", SimpleNamespace(time=lambda: self.wall, monotonic=lambda: self.now))
        p2 = patch("lite_agent.services.user_session.time.time", side_effect=lambda: self.wall)
        p3 = patch.dict(
            os.environ,
            MAIL_PASSKEY_PILOT="0",
            MAIL_PASSKEY_FULL="1",
            MAIL_OIDC_CLIENT_ID="mail-full",
            MAIL_OIDC_CLIENT_SECRET="fixture-secret",
            MAIL_OIDC_OWNER_SUB="owner-sub-1",
            MAIL_OIDC_OWNER_USERNAME="owner_user",
            EDGE_TOKEN="edge-machine-secret-123456",
            REVIEW_MEETING_DB=str(self.review_db),
        )
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)

        repo = PcCliRepository(db_path=str(self.tmp_dir / "pc_cli.db"))
        self.addCleanup(repo.close)
        self.hub = PcCliHub(repo)
        self.ws_server = PcCliWsServer(
            hub=self.hub,
            host="127.0.0.1",
            port=0,
            daemon_token="daemon-secret-123456",
            session_info_resolver=lambda tok: self.user_sessions.verify_access_token(
                tok, required_scope="user:general", touch=False
            )[0],
            allowed_origins=("https://mail.maifeipin.com",),
            recheck_interval=30.0,
        )
        self.ws_server.start()
        self.addCleanup(self.ws_server.stop)

        self.routes = RouteRegistry()
        self.agent = SimpleNamespace(
            user_session_service=self.user_sessions,
            pc_cli_ws_server=self.ws_server,
        )
        self.ctx = SimpleNamespace(
            register_route=self.routes.register,
            config={"review_dashboard_origin": "https://mail.maifeipin.com", "owner_username": "owner_user"},
            agent=self.agent,
        )
        self.api_server = SimpleNamespace(
            route_registry=self.routes,
            config=self.ctx.config,
            auth_token="static-admin-secret-123456",
            user_session_service=self.user_sessions,
            pc_cli_ws_server=self.ws_server,
            agent=self.agent,
            port=8887,
        )
        self.server = SimpleNamespace(api_server=self.api_server)

        self.key = ec.generate_private_key(ec.SECP256R1())
        self.overrides = {}
        prov = patch.object(oidc.Pilot, "request", self.provider)
        prov.start()
        self.addCleanup(prov.stop)
        intro = patch.object(oidc.Pilot, "request_introspect", lambda *_a, **_kw: (200, {"active": True}))
        intro.start()
        self.addCleanup(intro.stop)
        mon = patch.object(oidc.Pilot, "_ensure_idp_monitor", lambda _self: None)
        mon.start()
        self.addCleanup(mon.stop)

        self.routes.register(
            "POST",
            "/api/report",
            lambda h, _p: h._send_json({"ok": True, "edge": bool(getattr(h, "is_edge", False))}),
            auth_required=True,
        )

        # Real SQLite-backed statements/email_summaries for _handle_mail_recent & _handle_billing_summary
        self.statement_db = self.tmp_dir / "statements.db"
        sdb = sqlite3.connect(self.statement_db)
        sdb.executescript(
            """
            CREATE TABLE email_summaries(
                id INTEGER PRIMARY KEY,
                account_name TEXT,
                uid TEXT,
                sender TEXT,
                subject TEXT,
                email_date INTEGER,
                importance TEXT,
                category TEXT,
                summary TEXT,
                processed INTEGER
            );
            INSERT INTO email_summaries VALUES(1, 'one', 'u1', 'boss@example.invalid', 'RealMail', 1700000000, 'high', 'work', 'sum', 1);
            CREATE TABLE statements(
                id INTEGER PRIMARY KEY,
                bank_code TEXT,
                card_number TEXT,
                due_date TEXT,
                total_due REAL,
                currency TEXT,
                is_paid INTEGER,
                statement_date TEXT,
                statement_month TEXT
            );
            INSERT INTO statements VALUES(1, 'CMB', '1234', '2026-12-30', 123.45, 'CNY', 0, '2026-12-10', '2026-12');
            """
        )
        sdb.commit()
        sdb.close()

        # Real loopback mock Meilisearch to prove master_key stays strictly server-side
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        self.meili_requests = []
        meili_log = self.meili_requests

        class _MeiliHandler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                pass

            def do_GET(self):
                meili_log.append(("GET", self.path, self.headers.get("Authorization"), b""))
                body = json.dumps({"numberOfDocuments": 42}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b""
                meili_log.append(("POST", self.path, self.headers.get("Authorization"), raw))
                body = json.dumps({"hits": [{"id": "rss-1", "title": "fixture"}], "estimatedTotalHits": 1}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.meili_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MeiliHandler)
        meili_port = self.meili_srv.server_address[1]
        self.meili_thread = threading.Thread(target=self.meili_srv.serve_forever, daemon=True)
        self.meili_thread.start()
        self.addCleanup(self.meili_srv.server_close)
        self.addCleanup(self.meili_srv.shutdown)

        self.extra_env = patch.dict(
            os.environ,
            MAIL_STATEMENT_DB_PATH=str(self.statement_db),
            MEILI_URL=f"http://127.0.0.1:{meili_port}",
            MEILI_MASTER_KEY="meili-master-fixture-key",
        )
        self.extra_env.start()
        self.addCleanup(self.extra_env.stop)

        # Real PcCliFavoritesService + routes
        from lite_agent.features.pc_cli.favorites import PcCliFavoritesService
        from lite_agent.features.pc_cli import routes as pc_cli_routes

        self.archive_db = self.tmp_dir / "output_archive.db"
        self.favorites = PcCliFavoritesService(
            config={
                "owner_username": "owner_user",
                "output_delivery": {"sqlite": {"path": str(self.archive_db)}},
                "meilisearch": {"url": "http://127.0.0.1:1"},
            }
        )
        self.routes.register(
            "GET",
            "/api/v1/pc-cli/favorites",
            lambda h, u: pc_cli_routes.handle_get_favorites(h, u, self.favorites),
            auth_required=True,
        )
        self.routes.register(
            "POST",
            "/api/v1/pc-cli/favorites",
            lambda h, u: pc_cli_routes.handle_post_favorites(h, u, self.hub, self.favorites),
            auth_required=True,
        )

        # Real HedgeDocNotesService + kb_routes
        from lite_agent.features.content_ops import kb_routes
        from lite_agent.features.content_ops.hedgedoc_notes import HedgeDocNotesService

        class _FakeSource:
            def fetch_live_statuses(self, ids):
                return {int(i): {"exists": True, "is_locked": False, "tags": []} for i in ids}

        class _FakeNotesMeili:
            def search(self, query="", limit=20, folder_path=None):
                return True, [{"note_id": 7, "title": "FixtureNote", "folder_path": "inbox"}], ""

        self.notes_svc = HedgeDocNotesService(
            db_path=str(self.tmp_dir / "notes_archive.db"),
            config={"owner_username": "owner_user"},
            source=_FakeSource(),
            meili=_FakeNotesMeili(),
        )
        self.routes.register(
            "GET",
            "/api/v1/kb/notes",
            lambda h, u: kb_routes.handle_get_notes(h, u, self.notes_svc),
            auth_required=True,
        )

        # Real review_meeting API mounted exactly as in production
        def _meeting_dispatch(h, parsed):
            req_path = parsed.path[6:] if parsed.path.startswith("/agent/") else parsed.path
            http_adapter.handle_review_meeting_api(h, h.command.upper(), req_path, parsed.query)

        self.routes.register("ALL", "/api/v1/review-meetings", _meeting_dispatch, is_prefix=True, auth_required=False)

        self.http_adapter = http_adapter
        oidc.register(self.ctx)

    def sign(self, **claims):
        now = int(self.wall)
        body = dict(iss=oidc.ISSUER, iat=now, exp=now + 120, aud=["mail-full"], sid="sid-1", sub="owner-sub-1")
        body.update(claims)
        return jwt.encode(body, self.key, algorithm="ES256", headers={"kid": "test"})

    def provider(self, url, data=None):
        if url.endswith("/openid-configuration"):
            return dict(
                issuer=oidc.ISSUER,
                authorization_endpoint=oidc.ISSUER + "/authorize",
                token_endpoint=oidc.ISSUER + "/token",
                jwks_uri=oidc.ISSUER + "/keys",
                end_session_endpoint=oidc.ISSUER + "/logout",
                introspection_endpoint=oidc.ISSUER + "/introspect",
            )
        if url.endswith("/keys"):
            key = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(self.key.public_key()))
            return {"keys": [dict(key, kid="test", alg="ES256")]}
        claims = dict(nonce=self.params["nonce"][0], auth_time=int(self.wall), amr=["phr"])
        claims.update(self.overrides)
        return {"id_token": self.sign(**claims), "access_token": "full-idp-at-fixture"}

    def call(self, path, *, cookie="", bearer="", method="GET", origin=oidc.ORIGIN, csrf="", sec_fetch="", extra_headers=None, body_obj=None, form=None):
        if form is not None:
            body = urlencode(form)
            ctype = "application/x-www-form-urlencoded"
        elif body_obj is not None:
            body = json.dumps(body_obj)
            ctype = "application/json"
        elif method == "POST":
            body = "{}"
            ctype = "application/json"
        else:
            body = ""
            ctype = "application/json"
        lines = [
            f"{method} {path} HTTP/1.0",
            "Host: mail.maifeipin.com",
            "X-Forwarded-Proto: https",
        ]
        if cookie:
            lines.append(f"Cookie: {cookie}")
        if bearer:
            lines.append(f"Authorization: Bearer {bearer}")
        if origin is not None:
            lines.append(f"Origin: {origin}")
        if csrf:
            lines.append(f"X-Mail-CSRF: {csrf}")
        if sec_fetch:
            lines.append(f"Sec-Fetch-Site: {sec_fetch}")
        for k, v in (extra_headers or {}).items():
            lines.append(f"{k}: {v}")
        lines.append("X-Mail-View: 1")
        lines.append(f"Content-Type: {ctype}")
        lines.append(f"Content-Length: {len(body.encode('utf-8'))}")
        raw = ("\r\n".join(lines) + "\r\n\r\n" + body).encode("utf-8")
        sock = Socket(raw)
        ApiHandler(sock, ("127.0.0.1", 1), self.server)
        response = HTTPResponse(Socket(bytes(sock.out)))
        response.begin()
        return response

    def start_flow(self):
        r = self.call("/agent/api/v1/auth/passkey/start", method="POST")
        self.assertEqual(r.status, 303)
        self.params = parse_qs(urlsplit(r.getheader("Location")).query)
        flow = r.getheader("Set-Cookie").split(";")[0]
        return f"/agent/api/v1/auth/passkey/callback?code=c&state={self.params['state'][0]}", flow

    def android_flow(self, *, origin=None):
        verifier = "a" * 64
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        r = self.call("/agent/api/v1/auth/passkey/android/start", method="POST",
                      body_obj={"challenge": challenge}, origin=origin)
        self.assertEqual(r.status, 200)
        start = json.loads(r.read())
        self.assertNotIn("secret", start)
        self.params = {"nonce": [start["nonce"]]}
        return dict(state=start["state"], code="fixture", verifier=verifier)

    def exchange(self, body, *, origin=None, **kwargs):
        return self.call("/agent/api/v1/auth/passkey/android/exchange", method="POST",
                         body_obj=body, origin=origin, **kwargs)

    def test_android_bearer(self):
        # Native Android clients omit Origin; evil Origin must still be rejected; Web start still requires Origin
        verifier = "a" * 64
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(
            self.call("/agent/api/v1/auth/passkey/android/start", method="POST",
                      body_obj={"challenge": challenge}, origin="https://evil.example.com").status,
            403,
        )
        self.assertEqual(
            self.call("/agent/api/v1/auth/passkey/android/start", method="POST",
                      body_obj={"challenge": challenge}, origin="null").status,
            403,
        )
        self.assertEqual(
            self.call("/agent/api/v1/auth/passkey/start", method="POST", origin=None).status,
            403,
        )

        body = self.android_flow(origin=None)
        self.assertEqual(self.exchange(body, origin="https://evil.example.com").status, 403)
        self.assertEqual(self.exchange(body, origin="null").status, 403)
        self.assertEqual(self.exchange(dict(body, state="wrong")).status, 403)
        self.assertEqual(self.exchange(dict(body, verifier="b" * 64)).status, 403)
        self.assertEqual(self.exchange(body, cookie="other=test").status, 403)
        r = self.exchange(body, origin=None)
        self.assertEqual(r.status, 200)
        self.assertIsNone(r.getheader("Set-Cookie"))
        data = json.loads(r.read())
        self.assertEqual(data["scopes"], ["user:general"])
        self.assertNotIn("refresh_token", data)
        self.assertEqual(self.exchange(body).status, 403)
        token = data["session_token"]
        self.assertEqual(self.call("/agent/api/v1/mail/recent", bearer=token).status, 200)
        self.user_sessions.revoke_session(token=token)
        self.assertEqual(self.call("/agent/api/v1/mail/recent", bearer=token).status, 401)
        self.assertEqual(self.exchange(self.android_flow(origin=oidc.ORIGIN), origin=oidc.ORIGIN).status, 200)

    def test_android_fail_closed(self):
        for claims in (dict(amr=["otp"]), dict(sub="stranger"), dict(nonce="incorrect")):
            self.overrides = claims
            self.assertEqual(self.exchange(self.android_flow()).status, 403)
        body = self.android_flow()
        self.now += oidc.WINDOW + 1
        self.assertEqual(self.exchange(body).status, 403)

    def test_password_login_switch_in_status_and_auth(self):
        st_default = json.loads(self.call("/agent/api/v1/auth/passkey/status").read())
        self.assertTrue(st_default["enabled"])
        self.assertEqual(st_default["mode"], "full")
        self.assertTrue(st_default["android_enabled"])
        self.assertTrue(st_default["password_login_enabled"])

        with patch.dict(os.environ, {"AUTH_PASSWORD_LOGIN_ENABLED": "0"}):
            st_off = json.loads(self.call("/agent/api/v1/auth/passkey/status").read())
            self.assertFalse(st_off["password_login_enabled"])
            self.assertFalse(self.http_adapter.is_password_login_enabled({}))

        with patch.dict(os.environ, {"AUTH_PASSWORD_LOGIN_ENABLED": "1"}):
            self.assertTrue(self.http_adapter.is_password_login_enabled({"password_login_enabled": False}))
        self.assertFalse(self.http_adapter.is_password_login_enabled({"password_login_enabled": False}))
        self.assertTrue(self.http_adapter.is_password_login_enabled({}))

    def full_login(self, sid="sid-1"):
        self.overrides = {"sid": sid}
        cb, flow = self.start_flow()
        r = self.call(cb, cookie=flow)
        self.assertEqual(r.status, 303)
        self.assertEqual(r.getheader("Location"), "/")
        sess_cookie = r.headers.get_all("Set-Cookie")[-1].split(";")[0]
        info = json.loads(self.call("/agent/api/v1/auth/passkey/session", cookie=sess_cookie).read())
        self.assertEqual(info["mode"], "full")
        self.assertEqual(info["username"], "owner_user")
        return sess_cookie, info["csrf"]

    def test_requires_explicit_owner_username(self):
        with patch.dict(os.environ, MAIL_OIDC_OWNER_USERNAME=""):
            empty_ctx = SimpleNamespace(register_route=RouteRegistry().register, config={}, agent=self.agent)
            with self.assertRaises(ValueError):
                oidc.register(empty_ctx)

    def test_shared_identity_csrf_edge_and_review_admin(self):
        sess_cookie, csrf = self.full_login()
        tok = sess_cookie.split("=", 1)[1]

        # 1. Real module handlers all succeed under the same Passkey cookie identity
        mail_resp = self.call("/agent/api/v1/mail/recent", cookie=sess_cookie)
        self.assertEqual(mail_resp.status, 200)
        self.assertEqual(json.loads(mail_resp.read())["emails"][0]["subject"], "RealMail")

        bill_resp = self.call("/agent/api/v1/billing/summary", cookie=sess_cookie)
        self.assertEqual(bill_resp.status, 200)
        bill_data = json.loads(bill_resp.read())
        self.assertEqual(bill_data["unpaid_count"], 1)
        self.assertAlmostEqual(bill_data["total_unpaid_cny"], 123.45)

        notes_resp = self.call("/agent/api/v1/kb/notes?q=test", cookie=sess_cookie)
        self.assertEqual(notes_resp.status, 200)
        self.assertEqual(json.loads(notes_resp.read())["items"][0]["note_id"], 7)

        # Real favorites POST (with CSRF) -> GET returns persisted SQLite row
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=sess_cookie, sec_fetch="cross-site").status, 403)
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=sess_cookie, sec_fetch="same-site").status, 403)
        self.assertEqual(self.call("/agent/api/v1/review-meetings", cookie=sess_cookie, sec_fetch="same-site").status, 403)
        self.assertEqual(self.call("/agent/api/v1/pc-cli/favorites", cookie=sess_cookie, method="POST").status, 403)
        self.assertEqual(
            self.call("/agent/api/v1/pc-cli/favorites", cookie=sess_cookie, method="POST", csrf="wrong").status, 403
        )
        self.assertEqual(
            self.call(
                "/agent/api/v1/pc-cli/favorites",
                cookie=sess_cookie,
                method="POST",
                origin="https://evil.invalid",
                csrf=csrf,
            ).status,
            403,
        )
        fav_post = self.call(
            "/agent/api/v1/pc-cli/favorites",
            cookie=sess_cookie,
            method="POST",
            csrf=csrf,
            body_obj={"title": "RealFav", "content": "Saved via unified SSO"},
        )
        self.assertIn(fav_post.status, (200, 201))
        fav_get = self.call("/agent/api/v1/pc-cli/favorites", cookie=sess_cookie)
        self.assertEqual(fav_get.status, 200)
        fav_titles = [it.get("title") for it in json.loads(fav_get.read()).get("favorites", [])]
        self.assertIn("RealFav", fav_titles)

        # Real review_meeting API list under cookie session
        mtg_resp = self.call("/agent/api/v1/review-meetings", cookie=sess_cookie)
        self.assertEqual(mtg_resp.status, 200)
        self.assertIn("meetings", json.loads(mtg_resp.read()))

        # Real Meilisearch proxy: allowlisted indexes only, master key stays server-side
        self.meili_requests.clear()
        s_stats = self.call("/agent/api/v1/search/emails/stats", cookie=sess_cookie)
        self.assertEqual(s_stats.status, 200)
        self.assertEqual(s_stats.getheader("Cache-Control"), "no-store")
        self.assertEqual(json.loads(s_stats.read())["numberOfDocuments"], 42)
        s_search = self.call(
            "/agent/api/v1/search/rss/search",
            cookie=sess_cookie,
            method="POST",
            csrf=csrf,
            body_obj={"q": "fixture", "limit": 5},
        )
        self.assertEqual(s_search.status, 200)
        self.assertEqual(json.loads(s_search.read())["hits"][0]["id"], "rss-1")
        self.assertEqual(self.meili_requests[0][:3], ("GET", "/indexes/emails/stats", "Bearer meili-master-fixture-key"))
        self.assertEqual(self.meili_requests[1][:3], ("POST", "/indexes/rss/search", "Bearer meili-master-fixture-key"))
        self.assertEqual(self.call("/agent/api/v1/search/other/stats", cookie=sess_cookie).status, 404)
        self.assertEqual(self.call("/agent/api/v1/search/emails/stats").status, 401)
        self.assertEqual(self.call("/agent/api/v1/search/emails/stats", bearer="edge-machine-secret-123456").status, 403)

        # 3. review_admin accepts BOTH unified Bearer token AND cookie+CSRF (P1 bugfix)
        def _fake_handler(method="GET", headers=None):
            return SimpleNamespace(server=self.server, command=method, headers=headers or {})

        self.assertTrue(self.http_adapter.review_admin(_fake_handler(headers={"Authorization": f"Bearer {tok}"})))
        self.assertTrue(
            self.http_adapter.review_admin(_fake_handler(headers={"Cookie": sess_cookie}))
        )
        self.assertFalse(
            self.http_adapter.review_admin(
                _fake_handler(method="POST", headers={"Cookie": sess_cookie, "Origin": oidc.ORIGIN})
            )
        )
        self.assertTrue(
            self.http_adapter.review_admin(
                _fake_handler(
                    method="POST",
                    headers={"Cookie": sess_cookie, "Origin": oidc.ORIGIN, "X-Mail-CSRF": csrf},
                )
            )
        )

        # 4. Machine credentials stay independent and strictly scoped
        self.assertEqual(self.call("/api/report", bearer="edge-machine-secret-123456", method="POST").status, 200)
        self.assertEqual(self.call("/agent/api/v1/mail/recent", bearer="edge-machine-secret-123456").status, 403)
        self.assertEqual(self.call("/agent/api/v1/pc-cli/favorites", bearer="edge-machine-secret-123456").status, 403)
        self.assertEqual(self.call("/agent/api/v1/mail/recent", bearer="static-admin-secret-123456").status, 200)

    def test_pilot_scope_cannot_access_full_dashboard_or_ws(self):
        import socket as std_socket

        # Mint a pilot read-only session (scope=mail:pilot_read)
        created = self.user_sessions.create_session(
            "owner_user",
            device_id="oidc:pilot-dev",
            device_name="passkey-qr-browser",
            remember_me=False,
            scopes=["mail:pilot_read"],
            access_ttl=oidc.LIFETIME,
            idle_ttl=oidc.IDLE,
            auth_method="oidc_passkey",
            idp_sid="sid-pilot-only",
            csrf_token="pilot-csrf-1",
            now=int(self.wall),
        )
        pilot_cookie = f"__Host-mail-session={created['session_token']}"

        for path in (
            "/agent/api/v1/mail/recent",
            "/agent/api/v1/billing/summary",
            "/agent/api/v1/pc-cli/favorites",
            "/agent/api/v1/kb/notes",
            "/agent/api/v1/search/emails/stats",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.call(path, cookie=pilot_cookie).status, 403)

        # review_meeting admin endpoint also rejects pilot-only cookie
        self.assertEqual(self.call("/agent/api/v1/review-meetings", cookie=pilot_cookie).status, 403)

        # WS server does NOT grant auth.ok to pilot-only cookie
        s = std_socket.create_connection(("127.0.0.1", self.ws_server.bound_port), timeout=2)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        s.sendall(
            (
                "GET /ws/pc-cli/client HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.ws_server.bound_port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n"
                f"Cookie: {pilot_cookie}\r\nOrigin: {oidc.ORIGIN}\r\n\r\n"
            ).encode("ascii")
        )
        head = s.recv(4096)
        self.assertIn(b"101", head)
        s.settimeout(0.25)
        with self.assertRaises(std_socket.timeout):
            s.recv(256)
        s.close()

    def test_idle_poll_does_not_extend_timeout_and_active_request_does(self):
        base_wall = self.wall
        poll_cookie, _ = self.full_login(sid="sid-poll")
        active_cookie, _ = self.full_login(sid="sid-active")

        self.wall = base_wall + 800
        self.assertEqual(
            self.call("/agent/api/v1/review-meetings", cookie=poll_cookie, extra_headers={"X-Idle-Poll": "1"}).status,
            200,
        )
        self.assertEqual(
            self.call("/agent/api/v1/mail/recent", cookie=poll_cookie, extra_headers={"X-Idle-Poll": "1"}).status,
            200,
        )
        # Active non-poll request extends sid-active past the original 900s deadline
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=active_cookie).status, 200)

        self.wall = base_wall + 901
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=poll_cookie).status, 401)
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=active_cookie).status, 200)

    def test_atomic_bcl_rollback_and_sid_race_guard(self):
        # 1. Mid-transaction failure rolls back jti so retry succeeds
        from contextlib import closing
        cookie_r, _ = self.full_login(sid="sid-atomic")
        with closing(sqlite3.connect(self.session_db)) as conn:
            conn.execute(
                """
                CREATE TRIGGER fail_session_revoke BEFORE UPDATE ON user_sessions
                BEGIN
                    SELECT RAISE(ABORT, 'simulated failure');
                END
                """
            )
            conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.user_sessions.apply_backchannel_logout(
                "jti-rollback-1", int(self.wall) + 120, idp_sid="sid-atomic", now=int(self.wall)
            )
        with closing(sqlite3.connect(self.session_db)) as conn:
            conn.execute("DROP TRIGGER fail_session_revoke")
            conn.commit()
        accepted, revoked = self.user_sessions.apply_backchannel_logout(
            "jti-rollback-1", int(self.wall) + 120, idp_sid="sid-atomic", now=int(self.wall)
        )
        self.assertTrue(accepted)
        self.assertEqual(len(revoked), 1)
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=cookie_r).status, 401)
        # Replay now rejected
        self.assertEqual(
            self.user_sessions.apply_backchannel_logout(
                "jti-rollback-1", int(self.wall) + 120, idp_sid="sid-atomic", now=int(self.wall)
            ),
            (False, []),
        )

        # 2. In-flight login callback arriving AFTER sid-specific BCL is blocked by oidc_revoked_sids
        self.overrides = {"sid": "sid-race"}
        cb_race, flow_race = self.start_flow()
        logout_race = self.sign(events={oidc.EVENT: {}}, sid="sid-race", jti="jti-race-1")
        self.assertEqual(
            self.call("/backchannel-logout", method="POST", form={"logout_token": logout_race}).status, 200
        )
        self.overrides = {"sid": "sid-race"}
        self.assertEqual(self.call(cb_race, cookie=flow_race).getheader("Location"), "/login.html?passkey=failed")

    def test_sid_logout_preserves_inflight_and_persists_jti_replay(self):
        from lite_agent.services.user_session import UserSessionService

        cookie_a, _ = self.full_login(sid="sid-a")
        cookie_b, _ = self.full_login(sid="sid-b")
        cb_inflight, flow_inflight = self.start_flow()

        # sid-specific backchannel logout revokes ONLY sid-a; inflight login succeeds
        logout_a = self.sign(events={oidc.EVENT: {}}, sid="sid-a", jti="jti-persisted-1")
        self.assertEqual(
            self.call("/backchannel-logout", method="POST", form={"logout_token": logout_a}).status, 200
        )
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=cookie_a).status, 401)
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=cookie_b).status, 200)
        self.assertEqual(self.call(cb_inflight, cookie=flow_inflight).getheader("Location"), "/")

        # Simulate restart: fresh UserSessionService on same SQLite DB still rejects replayed jti
        fresh_svc = UserSessionService(db_path=str(self.session_db))
        self.assertFalse(fresh_svc.mark_logout_jti("jti-persisted-1", int(self.wall) + 60, now=int(self.wall)))

        # sub-only global logout kills sid-b and invalidates inflight login
        cb_inflight2, flow_inflight2 = self.start_flow()
        logout_global = self.sign(events={oidc.EVENT: {}}, jti="jti-global-1")
        payload_claims = dict(events={oidc.EVENT: {}}, jti="jti-global-1")
        logout_global = jwt.encode(
            dict(iss=oidc.ISSUER, iat=int(self.wall), exp=int(self.wall) + 120, aud=["mail-full"], sub="owner-sub-1", **payload_claims),
            self.key,
            algorithm="ES256",
            headers={"kid": "test"},
        )
        self.assertEqual(
            self.call("/backchannel-logout", method="POST", form={"logout_token": logout_global}).status, 200
        )
        self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=cookie_b).status, 401)
        self.assertEqual(self.call(cb_inflight2, cookie=flow_inflight2).getheader("Location"), "/login.html?passkey=failed")

    def test_ws_cookie_origin_cswsh_and_kick_keeps_daemon(self):
        import socket as std_socket

        sess_cookie, csrf = self.full_login(sid="sid-ws")
        port = self.ws_server.bound_port

        def _ws_upgrade(path, headers):
            s = std_socket.create_connection(("127.0.0.1", port), timeout=3)
            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = [
                f"GET {path} HTTP/1.1",
                f"Host: 127.0.0.1:{port}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                "Sec-WebSocket-Version: 13",
            ]
            for k, v in headers.items():
                req.append(f"{k}: {v}")
            s.sendall(("\r\n".join(req) + "\r\n\r\n").encode("ascii"))
            head = s.recv(4096)
            return s, head

        # Bad origin with cookie -> CSWSH 403
        s_bad, head_bad = _ws_upgrade("/ws/pc-cli/client", {"Cookie": sess_cookie, "Origin": "https://evil.invalid"})
        self.assertIn(b"403", head_bad)
        s_bad.close()

        # Valid origin with cookie -> 101 and immediate server auth.ok; daemon with DAEMON_TOKEN -> 101
        s_cli, head_cli = _ws_upgrade("/ws/pc-cli/client", {"Cookie": sess_cookie, "Origin": oidc.ORIGIN})
        self.assertIn(b"101", head_cli)
        # Note: WS auth.ok text frame may arrive in same packet after \r\n\r\n or in next recv
        rest = head_cli.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in head_cli else b""
        auth_frame = rest if rest else s_cli.recv(256)
        self.assertTrue(len(auth_frame) >= 2 and auth_frame[0] == 0x81)
        plen = auth_frame[1] & 0x7F
        self.assertEqual(json.loads(auth_frame[2 : 2 + plen].decode("utf-8")), {"type": "auth.ok"})

        s_dae, head_dae = _ws_upgrade("/ws/pc-cli/daemon", {"Authorization": "Bearer daemon-secret-123456"})
        self.assertIn(b"101", head_dae)
        time.sleep(0.1)

        # Unified logout kicks browser WS (close code 4001) without closing daemon WS
        self.assertEqual(
            self.call("/agent/api/v1/auth/passkey/logout", cookie=sess_cookie, method="POST", csrf=csrf).status, 200
        )
        frame = s_cli.recv(64)
        self.assertTrue(len(frame) >= 4 and frame[0] == 0x88)
        close_code = int.from_bytes(frame[2:4], "big")
        self.assertEqual(close_code, 4001)
        s_cli.close()

        # Daemon connection remains alive (no close frame received)
        s_dae.settimeout(0.2)
        with self.assertRaises(std_socket.timeout):
            s_dae.recv(64)
        s_dae.close()

    def test_start_rate_limit(self):
        for _ in range(oidc.START_RATE_LIMIT):
            r = self.call("/agent/api/v1/auth/passkey/start", method="POST")
            self.assertEqual(r.status, 303)
        r_lim = self.call("/agent/api/v1/auth/passkey/start", method="POST")
        self.assertEqual(r_lim.status, 429)

    def test_ws_token_mode_and_auth_frame_mismatch(self):
        import socket as std_socket

        sess_cookie, _ = self.full_login(sid="sid-ws-mix")
        port = self.ws_server.bound_port

        def _ws_upgrade(path, headers):
            s = std_socket.create_connection(("127.0.0.1", port), timeout=3)
            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = [
                f"GET {path} HTTP/1.1",
                f"Host: 127.0.0.1:{port}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                "Sec-WebSocket-Version: 13",
            ]
            for k, v in headers.items():
                req.append(f"{k}: {v}")
            s.sendall(("\r\n".join(req) + "\r\n\r\n").encode("ascii"))
            return s, s.recv(4096)

        def _send_client_text(sock, text):
            raw = text.encode("utf-8")
            mask = b"\x01\x02\x03\x04"
            header = bytearray([0x81, 0x80 | len(raw)]) + mask
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
            sock.sendall(bytes(header) + masked)

        # 1. Explicit ?auth=token ignores Cookie completely (no Origin check failure, no auto auth.ok)
        s_tok, head_tok = _ws_upgrade(
            "/ws/pc-cli/client?auth=token",
            {"Cookie": sess_cookie, "Origin": "https://evil.invalid"},
        )
        self.assertIn(b"101", head_tok)
        s_tok.settimeout(0.25)
        with self.assertRaises(std_socket.timeout):
            s_tok.recv(256)
        s_tok.close()

        # 2. Cookie-authenticated socket rejects mismatched {type: 'auth', token: ...} with auth.error + 4001
        s_mis, head_mis = _ws_upgrade("/ws/pc-cli/client", {"Cookie": sess_cookie, "Origin": oidc.ORIGIN})
        self.assertIn(b"101", head_mis)
        rest = head_mis.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in head_mis else b""
        if not rest:
            _ = s_mis.recv(256)  # consume initial auth.ok
        _send_client_text(s_mis, json.dumps({"type": "auth", "token": "different-legacy-token"}))
        s_mis.settimeout(2.0)
        buf = b""
        for _ in range(3):
            chunk = s_mis.recv(512)
            if not chunk:
                break
            buf += chunk
            if b"Credential mismatch" in buf:
                break
        self.assertIn(b"Credential mismatch", buf)
        s_mis.close()

    def test_global_logout_concurrent_with_callback_leaves_no_live_session(self):
        import threading

        cb_conc, flow_conc = self.start_flow()
        self.overrides = {"sid": "sid-conc-race"}
        entered = threading.Event()
        orig_create = self.user_sessions.create_session

        def _slow_create(*args, **kwargs):
            entered.set()
            time.sleep(0.08)
            return orig_create(*args, **kwargs)

        logout_tok = jwt.encode(
            dict(
                iss=oidc.ISSUER,
                iat=int(self.wall),
                exp=int(self.wall) + 120,
                aud=["mail-full"],
                sub="owner-sub-1",
                events={oidc.EVENT: {}},
                jti="jti-conc-global-1",
            ),
            self.key,
            algorithm="ES256",
            headers={"kid": "test"},
        )
        results = {}

        def _run_cb():
            results["cb"] = self.call(cb_conc, cookie=flow_conc)

        def _run_bcl():
            entered.wait(timeout=2.0)
            results["bcl"] = self.call("/backchannel-logout", method="POST", form={"logout_token": logout_tok})

        with patch.object(self.user_sessions, "create_session", side_effect=_slow_create):
            t_cb = threading.Thread(target=_run_cb)
            t_bcl = threading.Thread(target=_run_bcl)
            t_cb.start()
            t_bcl.start()
            t_cb.join(timeout=5.0)
            t_bcl.join(timeout=5.0)

        self.assertEqual(results["bcl"].status, 200)
        cb_resp = results["cb"]
        if cb_resp.getheader("Location") == "/":
            new_cookie = [
                c.split(";")[0]
                for c in (cb_resp.headers.get_all("Set-Cookie") or [])
                if c.startswith("__Host-mail-session=")
            ][0]
            # Even if callback finished first while holding lock, global logout immediately followed and revoked it.
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=new_cookie).status, 401)
        else:
            self.assertEqual(cb_resp.getheader("Location"), "/login.html?passkey=failed")

    def test_logout_includes_post_logout_redirect_uri(self):
        sess_cookie, csrf = self.full_login(sid="sid-rp-logout")
        resp = self.call("/agent/api/v1/auth/passkey/logout", cookie=sess_cookie, method="POST", csrf=csrf)
        self.assertEqual(resp.status, 200)
        next_url = json.loads(resp.read())["next"]
        qs = parse_qs(urlsplit(next_url).query)
        self.assertEqual(qs["client_id"], ["mail-full"])
        self.assertEqual(qs["post_logout_redirect_uri"], [oidc.POST_LOGOUT_REDIRECT])

    def test_idp_introspect_revocation_outage_and_restart_fail_closed(self):
        # Enable introspection_endpoint + access_token on local mock provider
        def _prov_with_introspect(url, data=None):
            if url.endswith("/openid-configuration"):
                return dict(
                    issuer=oidc.ISSUER,
                    authorization_endpoint=oidc.ISSUER + "/authorize",
                    token_endpoint=oidc.ISSUER + "/token",
                    jwks_uri=oidc.ISSUER + "/keys",
                    end_session_endpoint=oidc.ISSUER + "/logout",
                    introspection_endpoint=oidc.ISSUER + "/introspect",
                )
            if url.endswith("/keys"):
                key = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(self.key.public_key()))
                return {"keys": [dict(key, kid="test", alg="ES256")]}
            return {"id_token": self.sign(nonce=self.params["nonce"][0], auth_time=int(self.wall), amr=["phr"], sid=self.overrides.get("sid", "sid-i1")), "access_token": "idp-at-fixture-1"}

        state = {"mode": "active"}

        def _introspect(url, access_token, timeout=5.0):
            if state["mode"] == "error":
                raise OSError("idp unreachable")
            if state["mode"] == "inactive":
                return 200, {"active": False}
            return 200, {"active": True}

        base_wall = self.wall
        with patch.object(oidc.Pilot, "request", side_effect=_prov_with_introspect), \
             patch.object(oidc.Pilot, "request_introspect", side_effect=_introspect), \
             patch.object(oidc.Pilot, "_ensure_idp_monitor", lambda _self: None):
            # 1. Immediate {"active": false} revokes session even without Back-Channel Logout
            c1, _ = self.full_login(sid="sid-intro-inactive")
            state["mode"] = "active"
            self.now += 16
            self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c1).status, 200)
            state["mode"] = "inactive"
            self.now += 16
            self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c1).status, 401)
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=c1).status, 401)

            # 2. Monotonic 60s outage deadline revokes session fail-closed
            c2, _ = self.full_login(sid="sid-intro-outage")
            c2_start = self.now
            state["mode"] = "error"
            self.now = c2_start + 16
            self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c2).status, 200)
            self.now = c2_start + 59
            self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c2).status, 200)
            self.now = c2_start + 60
            self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c2).status, 401)
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=c2).status, 401)

            # 3. Late {"active": true} arriving AFTER 60s outage deadline (60.8s) MUST NOT resurrect session
            c_late, _ = self.full_login(sid="sid-intro-late")
            late_start = self.now
            state["mode"] = "error"
            self.now = late_start + 16
            self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c_late).status, 200)
            self.now = late_start + 59  # deadline is now 1s away

            def _late_active(url, access_token, timeout=5.0):
                self.now += 1.8  # returns at 60.8s since last_ok_mono
                return 200, {"active": True}

            with patch.object(oidc.Pilot, "request_introspect", side_effect=_late_active):
                self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c_late).status, 401)
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=c_late).status, 401)

            # 4. Replacing cookie cleans old in-memory idp_checks; local idle expiry prunes without IdP call
            route_handler = self.routes.match("GET", "/api/v1/auth/passkey/session")["handler"]
            pilot = None
            for cell in (route_handler.__closure__ or ()):
                val = cell.cell_contents
                if hasattr(val, "idp_checks"):
                    pilot = val
                elif hasattr(val, "__self__") and hasattr(val.__self__, "idp_checks"):
                    pilot = val.__self__
            self.assertIsNotNone(pilot)
            state["mode"] = "active"
            c_rep1, _ = self.full_login(sid="sid-replace-1")
            cb2, flow2 = self.start_flow()
            self.overrides = {"sid": "sid-replace-2"}
            self.assertEqual(self.call(cb2, cookie=f"{flow2}; {c_rep1}").getheader("Location"), "/")
            self.assertEqual(len(pilot.idp_checks), 1)
            calls_before = []
            def _count_introspect(url, access_token, timeout=5.0):
                calls_before.append(access_token)
                return 200, {"active": True}
            # Advance wall past 15m idle TTL -> sweep prunes idp_checks without calling IdP
            self.wall += oidc.IDLE + 1
            with patch.object(oidc.Pilot, "request_introspect", side_effect=_count_introspect):
                pilot.sweep_idp_liveness(force=True)
            self.assertEqual(len(pilot.idp_checks), 0)
            self.assertEqual(calls_before, [])

            # 5. Concurrent sweep checks multiple sessions in parallel (not serially)
            import threading
            self.wall = base_wall
            self.full_login(sid="sid-par-1")
            self.full_login(sid="sid-par-2")
            barrier = threading.Barrier(2, timeout=2.0)

            def _barrier_introspect(url, access_token, timeout=5.0):
                barrier.wait()
                return 200, {"active": True}

            with patch.object(oidc.Pilot, "request_introspect", side_effect=_barrier_introspect):
                pilot.sweep_idp_liveness(force=True)

            # 6. Real service restart (fresh register() on SAME SQLite DB) revokes old OIDC sessions
            #    while preserving password sessions and EDGE_TOKEN machine credentials
            import socket as std_socket
            c_old, _ = self.full_login(sid="sid-pre-restart")
            pw_sess = self.user_sessions.create_session(
                "owner_user", scopes=["user:general"], auth_method="password", now=int(self.wall)
            )
            s_old = std_socket.create_connection(("127.0.0.1", self.ws_server.bound_port), timeout=2)
            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            s_old.sendall(
                (
                    "GET /ws/pc-cli/client HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.ws_server.bound_port}\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n"
                    f"Cookie: {c_old}\r\nOrigin: {oidc.ORIGIN}\r\n\r\n"
                ).encode("ascii")
            )
            def _read_ws_http_101(sock):
                raw = bytearray()
                while b"\r\n\r\n" not in raw:
                    chunk = sock.recv(4096)
                    self.assertTrue(chunk, "EOF before HTTP 101 headers")
                    raw.extend(chunk)
                idx = raw.index(b"\r\n\r\n")
                status_line = bytes(raw[:idx]).split(b"\r\n", 1)[0]
                self.assertTrue(status_line.startswith(b"HTTP/1.1 101 "), f"unexpected status line: {status_line!r}")
                return bytearray(raw[idx + 4 :])

            def _read_ws_frame(sock, buf):
                def _ensure(n):
                    while len(buf) < n:
                        chunk = sock.recv(max(256, n - len(buf)))
                        self.assertTrue(chunk, f"EOF inside WebSocket frame (have {len(buf)}, need {n})")
                        buf.extend(chunk)

                _ensure(2)
                b0, b1 = buf[0], buf[1]
                opcode = b0 & 0x0F
                masked = (b1 & 0x80) != 0
                length = b1 & 0x7F
                pos = 2
                if length == 126:
                    _ensure(4)
                    length = int.from_bytes(buf[2:4], "big")
                    pos = 4
                elif length == 127:
                    _ensure(10)
                    length = int.from_bytes(buf[2:10], "big")
                    pos = 10
                mask_bytes = b""
                if masked:
                    _ensure(pos + 4)
                    mask_bytes = bytes(buf[pos : pos + 4])
                    pos += 4
                _ensure(pos + length)
                payload = bytes(buf[pos : pos + length])
                del buf[: pos + length]
                if masked:
                    payload = bytes(b ^ mask_bytes[i % 4] for i, b in enumerate(payload))
                return opcode, payload

            ws_buf = _read_ws_http_101(s_old)
            op_init, payload_init = _read_ws_frame(s_old, ws_buf)
            self.assertEqual(op_init, 0x1)
            self.assertEqual(json.loads(payload_init.decode("utf-8")), {"type": "auth.ok"})
            fresh_routes = RouteRegistry()
            fresh_ctx = SimpleNamespace(
                register_route=fresh_routes.register,
                config=self.ctx.config,
                agent=self.agent,
            )
            oidc.register(fresh_ctx)
            # Re-point server routes temporarily to fresh restarted registration
            self.api_server.route_registry = fresh_routes
            try:
                self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c_old).status, 401)
            finally:
                self.api_server.route_registry = self.routes
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=c_old).status, 401)
            self.assertEqual(self.call("/agent/api/v1/review-meetings", cookie=c_old).status, 403)
            self.assertEqual(self.call("/agent/api/v1/mail/recent", bearer=pw_sess["session_token"]).status, 200)
            self.assertEqual(self.call("/api/report", bearer="edge-machine-secret-123456", method="POST").status, 200)
            s_old.settimeout(2.0)
            while True:
                op_next, payload_next = _read_ws_frame(s_old, ws_buf)
                if op_next == 0x8:
                    self.assertGreaterEqual(len(payload_next), 2)
                    self.assertEqual(int.from_bytes(payload_next[:2], "big"), 4001)
                    break
            s_old.close()

    def test_startup_cleanup_failure_blocks_all_oidc_keeps_password_and_edge(self):
        from contextlib import closing
        c_old, _ = self.full_login(sid="sid-cleanup-fail")
        pw_sess = self.user_sessions.create_session(
            "owner_user", scopes=["user:general"], auth_method="password", now=int(self.wall)
        )
        with closing(sqlite3.connect(self.session_db)) as conn:
            conn.execute(
                "CREATE TRIGGER fail_startup_revoke BEFORE UPDATE ON user_sessions "
                "BEGIN SELECT RAISE(ABORT, 'db locked'); END"
            )
            conn.commit()
        fresh_routes = RouteRegistry()
        fresh_agent = SimpleNamespace(
            user_session_service=self.user_sessions,
            pc_cli_ws_server=self.ws_server,
        )
        fresh_ctx = SimpleNamespace(
            register_route=fresh_routes.register,
            config=self.ctx.config,
            agent=fresh_agent,
        )
        try:
            with self.assertLogs("features.review_meeting.mail_oidc", level="ERROR"):
                oidc.register(fresh_ctx)
            prev_reg, prev_agent = self.api_server.route_registry, self.api_server.agent
            self.api_server.route_registry = fresh_routes
            self.api_server.agent = fresh_agent
            try:
                self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c_old).status, 401)
                self.assertEqual(
                    self.call("/agent/api/v1/mail/recent", cookie=c_old, extra_headers={"X-Idle-Poll": "1"}).status,
                    401,
                )
                self.assertEqual(self.call("/agent/api/v1/review-meetings", cookie=c_old).status, 403)
                # Password & machine tokens stay completely unaffected (use X-Idle-Poll to avoid test trigger on touch)
                self.assertEqual(
                    self.call("/agent/api/v1/mail/recent", bearer=pw_sess["session_token"], extra_headers={"X-Idle-Poll": "1"}).status,
                    200,
                )
                self.api_server.route_registry = prev_reg
                self.assertEqual(self.call("/api/report", bearer="edge-machine-secret-123456", method="POST").status, 200)
            finally:
                self.api_server.route_registry = prev_reg
                self.api_server.agent = prev_agent
        finally:
            with closing(sqlite3.connect(self.session_db)) as conn:
                conn.execute("DROP TRIGGER IF EXISTS fail_startup_revoke")
                conn.commit()

    def test_slow_2s_checks_cut_off_at_60s_across_all_routes(self):
        c_slow, _ = self.full_login(sid="sid-slow-60s")
        calls = []

        def _slow_fail(url, access_token, timeout=5.0):
            calls.append(self.now)
            self.now += 2.0
            raise OSError("slow network outage")

        with patch.object(oidc.Pilot, "request_introspect", side_effect=_slow_fail):
            self.now += 16
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=c_slow).status, 200)
            # At t=57 (57+2s=59s < 60s), still allowed
            self.now = 57.0
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=c_slow).status, 200)
            # At exact 60.0s (even with zero extra slow calls), ALL routes reject immediately
            self.now = 60.0
            self.assertEqual(self.call("/agent/api/v1/auth/passkey/session", cookie=c_slow).status, 401)
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=c_slow).status, 401)
            self.assertEqual(self.call("/agent/api/v1/review-meetings", cookie=c_slow).status, 403)

    def test_missing_introspection_endpoint_or_access_token_rejects_login(self):
        def _no_introspect_ep(url, data=None):
            if url.endswith("/openid-configuration"):
                return dict(
                    issuer=oidc.ISSUER,
                    authorization_endpoint=oidc.ISSUER + "/authorize",
                    token_endpoint=oidc.ISSUER + "/token",
                    jwks_uri=oidc.ISSUER + "/keys",
                    end_session_endpoint=oidc.ISSUER + "/logout",
                )
            return self.provider(url, data)

        def _no_access_token(url, data=None):
            res = self.provider(url, data)
            if url.endswith("/token"):
                res.pop("access_token", None)
            return res

        for label, fn in (("missing_endpoint", _no_introspect_ep), ("missing_token", _no_access_token)):
            with self.subTest(case=label):
                with patch.object(oidc.Pilot, "request", side_effect=fn):
                    cb, flow = self.start_flow()
                    resp = self.call(cb, cookie=flow)
                    self.assertEqual(resp.getheader("Location"), "/login.html?passkey=failed")
        from contextlib import closing
        with closing(sqlite3.connect(self.session_db)) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM user_sessions WHERE auth_method = 'oidc_passkey'").fetchone()[0]
        self.assertEqual(cnt, 0)

    def test_missing_guard_denies_oidc_keeps_password_and_edge(self):
        c_old, _ = self.full_login(sid="sid-guard-off")
        tok_old = c_old.split("=", 1)[1]
        pw_sess = self.user_sessions.create_session(
            "owner_user", scopes=["user:general"], auth_method="password", now=int(self.wall)
        )
        # Simulate disabling Passkey (no mail_oidc_guard registered on agent/api_server)
        prev_guard = getattr(self.agent, "mail_oidc_guard", None)
        delattr(self.agent, "mail_oidc_guard")
        try:
            self.assertEqual(self.call("/agent/api/v1/mail/recent", cookie=c_old).status, 401)
            self.assertEqual(self.call("/agent/api/v1/mail/recent", bearer=tok_old).status, 401)
            self.assertEqual(self.call("/agent/api/v1/review-meetings", cookie=c_old).status, 403)
            self.assertFalse(
                self.http_adapter.review_admin(
                    SimpleNamespace(server=self.server, command="GET", headers={"Authorization": f"Bearer {tok_old}"})
                )
            )
            self.assertEqual(self.call("/agent/api/v1/mail/recent", bearer=pw_sess["session_token"]).status, 200)
            self.assertEqual(self.call("/api/report", bearer="edge-machine-secret-123456", method="POST").status, 200)
        finally:
            if prev_guard is not None:
                self.agent.mail_oidc_guard = prev_guard

    def test_ws_slow_resolver_does_not_block_daemon_event_loop(self):
        import socket as std_socket
        import threading
        from lite_agent.features.pc_cli.ws_server import PcCliWsServer

        entered = threading.Event()
        release = threading.Event()

        def _slow_resolver(tok):
            entered.set()
            release.wait(timeout=2.0)
            return {"static": False, "session_id": "slow-s1", "username": "owner_user", "auth_method": "oidc_passkey"}

        srv = PcCliWsServer(
            hub=self.hub,
            host="127.0.0.1",
            port=0,
            daemon_token="daemon-slow-test-123",
            session_info_resolver=_slow_resolver,
            allowed_origins=(oidc.ORIGIN,),
            recheck_interval=1.0,
        )
        srv.start()
        self.addCleanup(srv.stop)

        def _upgrade(path, headers):
            s = std_socket.create_connection(("127.0.0.1", srv.bound_port), timeout=2.0)
            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = [
                f"GET {path} HTTP/1.1",
                f"Host: 127.0.0.1:{srv.bound_port}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                "Sec-WebSocket-Version: 13",
            ]
            req.extend(f"{k}: {v}" for k, v in headers.items())
            s.sendall(("\r\n".join(req) + "\r\n\r\n").encode("ascii"))
            return s, s.recv(4096)

        s_dae, head_dae = _upgrade("/ws/pc-cli/daemon", {"Authorization": "Bearer daemon-slow-test-123"})
        self.assertIn(b"101", head_dae)
        s_cli, head_cli = _upgrade(
            "/ws/pc-cli/client",
            {"Cookie": "__Host-mail-session=slow-cookie-token", "Origin": oidc.ORIGIN},
        )
        self.assertIn(b"101", head_cli)
        self.assertTrue(entered.wait(timeout=1.5), "slow resolver did not start")

        # While slow resolver is blocked, Daemon Ping must receive Pong promptly (< 0.4s)
        t0 = time.monotonic()
        s_dae.sendall(b"\x89\x80\x01\x02\x03\x04")  # masked empty Ping
        s_dae.settimeout(0.5)
        pong = s_dae.recv(16)
        elapsed = time.monotonic() - t0
        release.set()
        s_dae.close()
        s_cli.close()
        self.assertTrue(len(pong) >= 2 and pong[0] == 0x8A, f"expected Pong frame, got {pong!r}")
        self.assertLess(elapsed, 0.4, f"WS event loop blocked by slow resolver ({elapsed:.3f}s)")
