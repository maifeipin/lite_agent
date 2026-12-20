"""
PC CLI 独立异步 WebSocket 服务 (features.pc_cli.ws_server).
基于 Python 标准库 asyncio 实现 RFC 6455 WebSocket 协议，零第三方依赖。
提供两个端点：
- /ws/pc-cli/daemon : Win/Mac 本地守护进程接入（Bearer DAEMON_TOKEN 鉴权）
- /ws/pc-cli/client : 手机端 PWA 实时订阅（首帧 auth 或 Bearer CLIENT_TOKEN 鉴权）
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import struct
import threading
import time
import uuid
from http.cookies import SimpleCookie
from typing import Any, Callable, Dict, Iterable, Optional, Set, Tuple

from lite_agent.features.pc_cli.hub import PcCliHub

logger = logging.getLogger("features.pc_cli.ws_server")

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_FRAME_BYTES = 4 * 1024 * 1024  # 4MB 单帧上限


class _WsConnection:
    """RFC 6455 服务端连接封装。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, loop: asyncio.AbstractEventLoop):
        self.reader = reader
        self.writer = writer
        self.loop = loop
        self._closed = False
        self._write_lock = asyncio.Lock()

    async def send_frame(
        self,
        opcode: int,
        payload: bytes,
        *,
        send_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        if self._closed:
            if send_state is not None:
                err = ConnectionError("WebSocket 连接已关闭")
                err.delivery_unknown = False  # type: ignore[attr-defined]
                raise err
            return
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        async with self._write_lock:
            if self._closed:
                if send_state is not None:
                    err = ConnectionError("WebSocket 连接已关闭")
                    err.delivery_unknown = False  # type: ignore[attr-defined]
                    raise err
                return
            if send_state is not None:
                with send_state["lock"]:
                    if send_state["phase"] == "aborted":
                        return
                    send_state["phase"] = "writing"
            self.writer.write(bytes(header) + payload)
            await self.writer.drain()

    async def send_json(
        self,
        data: Dict[str, Any],
        *,
        send_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        await self.send_frame(0x1, raw, send_state=send_state)

    def send_json_threadsafe(
        self,
        data: Dict[str, Any],
        wait_timeout: float = 0.0,
        *,
        abort_on_timeout: bool = True,
    ) -> None:
        if self._closed or self.loop.is_closed():
            if wait_timeout > 0:
                err = ConnectionError("WebSocket 连接已关闭")
                err.delivery_unknown = False  # type: ignore[attr-defined]
                raise err
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self.loop:
            if wait_timeout > 0:
                err = RuntimeError("禁止在 WebSocket 事件循环线程内同步阻塞等待 send_json_threadsafe")
                err.delivery_unknown = False  # type: ignore[attr-defined]
                raise err
            self.loop.create_task(self.send_json(data))
            return
        send_state: Optional[Dict[str, Any]] = (
            {"lock": threading.Lock(), "phase": "queued"}
            if (wait_timeout > 0 and abort_on_timeout)
            else None
        )
        fut = asyncio.run_coroutine_threadsafe(self.send_json(data, send_state=send_state), self.loop)
        if wait_timeout > 0:
            try:
                fut.result(timeout=wait_timeout)
            except BaseException as e:
                fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                if send_state is not None:
                    with send_state["lock"]:
                        if send_state["phase"] == "queued":
                            send_state["phase"] = "aborted"
                            unknown = False
                        else:
                            unknown = True
                else:
                    unknown = True
                if not hasattr(e, "delivery_unknown"):
                    e.delivery_unknown = unknown  # type: ignore[attr-defined]
                raise

    async def recv_text(self) -> Optional[str]:
        """读取完整文本消息（支持分片、自动回复 ping、处理 close）。连接关闭返回 None。"""
        fragments: list[bytes] = []
        while not self._closed:
            try:
                head = await self.reader.readexactly(2)
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                return None

            b1, b2 = head[0], head[1]
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F

            if length == 126:
                ext = await self.reader.readexactly(2)
                length = struct.unpack("!H", ext)[0]
            elif length == 127:
                ext = await self.reader.readexactly(8)
                length = struct.unpack("!Q", ext)[0]

            if length > _MAX_FRAME_BYTES:
                await self.close(1009, "Message too big")
                return None

            mask_key = await self.reader.readexactly(4) if masked else b""
            data = await self.reader.readexactly(length) if length > 0 else b""
            if masked and data:
                data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # Close
                await self.close(1000)
                return None
            if opcode == 0x9:  # Ping
                await self.send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x0):  # Text or continuation
                fragments.append(data)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        try:
            payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
            self.writer.write(bytes([0x88, len(payload)]) + payload)
            await self.writer.drain()
        except Exception:
            pass
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


def _parse_http_request(raw_header: bytes) -> Tuple[str, str, Dict[str, str]]:
    lines = raw_header.decode("iso-8859-1", errors="replace").split("\r\n")
    if not lines or not lines[0]:
        raise ValueError("Empty HTTP request")
    parts = lines[0].split(" ")
    if len(parts) < 2:
        raise ValueError("Malformed HTTP request line")
    method, target = parts[0].upper(), parts[1]
    path = target.split("?", 1)[0]
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return method, path, headers


def _extract_query_param(raw_header: bytes, name: str) -> str:
    from urllib.parse import parse_qs

    lines = raw_header.decode("iso-8859-1", errors="replace").split("\r\n")
    if not lines or not lines[0]:
        return ""
    parts = lines[0].split(" ")
    if len(parts) < 2 or "?" not in parts[1]:
        return ""
    qs = parse_qs(parts[1].split("?", 1)[1], max_num_fields=16)
    vals = qs.get(name) or []
    return str(vals[0]) if vals else ""


def _extract_bearer(headers: Dict[str, str]) -> str:
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _extract_cookie(headers: Dict[str, str], name: str = "__Host-mail-session") -> str:
    raw = headers.get("cookie", "")
    if not raw:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return ""
    return jar[name].value if name in jar else ""


class PcCliWsServer:
    """运行在后台线程中的异步 WebSocket 服务。"""

    def __init__(
        self,
        hub: PcCliHub,
        *,
        host: str = "127.0.0.1",
        port: int = 8889,
        daemon_token: str = "",
        client_token: str = "",
        client_token_verifier: Optional[Callable[[str], bool]] = None,
        session_info_resolver: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
        allowed_origins: Optional[Iterable[str]] = None,
        recheck_interval: float = 15.0,
        outage_grace_sec: float = 60.0,
    ):
        self.hub = hub
        self.host = host
        self.port = port
        self.daemon_token = daemon_token
        self.client_token = client_token
        self.client_token_verifier = client_token_verifier
        self.session_info_resolver = session_info_resolver
        self.allowed_origins: Set[str] = {
            str(o).strip().rstrip("/") for o in (allowed_origins or ("https://mail.maifeipin.com",)) if str(o).strip()
        }
        self.recheck_interval = max(1.0, float(recheck_interval))
        self.outage_grace_sec = max(5.0, float(outage_grace_sec))
        self.bound_port: int = port

        self._clients_lock = threading.Lock()
        self._active_clients: Dict[str, Dict[str, Any]] = {}

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[asyncio.base_events.Server] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._start_error: Optional[Exception] = None

    def start(self, timeout: float = 5.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._run_loop, name="pc-cli-ws-server", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=timeout):
            raise TimeoutError("pc_cli WebSocket 服务启动超时")
        if self._start_error:
            raise self._start_error

    def stop(self, timeout: float = 3.0) -> None:
        loop = self._loop
        if loop and not loop.is_closed():
            async def _shutdown():
                if self._server:
                    self._server.close()
                    await self._server.wait_closed()
                tasks = [t for t in asyncio.all_tasks(loop) if t is not asyncio.current_task()]
                for t in tasks:
                    t.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)

            try:
                fut = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
                fut.result(timeout=timeout)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            server = loop.run_until_complete(
                asyncio.start_server(self._handle_tcp, host=self.host, port=self.port)
            )
            self._server = server
            if server.sockets:
                self.bound_port = server.sockets[0].getsockname()[1]
            self._ready.set()
            logger.info(f"pc_cli WebSocket 服务已启动: ws://{self.host}:{self.bound_port}")
            loop.run_forever()
        except Exception as e:
            self._start_error = e
            self._ready.set()
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _reject_http(self, writer: asyncio.StreamWriter, status: int, reason: str) -> None:
        resp = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Length: 0\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("iso-8859-1")
        try:
            writer.write(resp)
            await writer.drain()
        finally:
            writer.close()

    async def _handle_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            writer.close()
            return

        try:
            method, path, headers = _parse_http_request(raw_hdr)
        except Exception:
            await self._reject_http(writer, 400, "Bad Request")
            return

        if method != "GET" or headers.get("upgrade", "").lower() != "websocket":
            await self._reject_http(writer, 426, "Upgrade Required")
            return

        ws_key = headers.get("sec-websocket-key", "")
        if not ws_key:
            await self._reject_http(writer, 400, "Missing Sec-WebSocket-Key")
            return

        # 归一化 Nginx 透传路径
        norm_path = path
        if norm_path.startswith("/agent/"):
            norm_path = norm_path[6:]

        explicit_token_mode = _extract_query_param(raw_hdr, "auth") == "token"

        if norm_path == "/ws/pc-cli/daemon":
            if not self.daemon_token:
                await self._reject_http(writer, 503, "Daemon Token Not Configured")
                return
            supplied = _extract_bearer(headers)
            if not supplied or not hmac.compare_digest(supplied, self.daemon_token):
                await self._reject_http(writer, 401, "Unauthorized")
                return
            role = "daemon"
        elif norm_path == "/ws/pc-cli/client":
            if not self.client_token and self.client_token_verifier is None and self.session_info_resolver is None:
                await self._reject_http(writer, 503, "Client Token Not Configured")
                return
            cookie_tok = "" if explicit_token_mode else _extract_cookie(headers)
            if cookie_tok:
                origin = headers.get("origin", "").strip().rstrip("/")
                if not origin or origin not in self.allowed_origins:
                    await self._reject_http(writer, 403, "Forbidden Origin")
                    return
            role = "client"
        else:
            await self._reject_http(writer, 404, "Not Found")
            return

        # 完成 RFC 6455 握手
        accept = base64.b64encode(hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        writer.write(handshake)
        await writer.drain()

        assert self._loop is not None
        conn = _WsConnection(reader, writer, self._loop)
        if role == "daemon":
            await self._serve_daemon(conn)
        else:
            bearer_tok = _extract_bearer(headers)
            cookie_tok = "" if explicit_token_mode else _extract_cookie(headers)
            pre_auth_token = bearer_tok or cookie_tok
            pre_session = (
                await asyncio.to_thread(self._resolve_client_auth, pre_auth_token)
                if pre_auth_token
                else None
            )
            await self._serve_client(
                conn,
                pre_authed=(pre_session is not None),
                auth_token=pre_auth_token if pre_session is not None else "",
                session_meta=pre_session,
                cookie_authed=bool(not bearer_tok and cookie_tok and pre_session is not None),
            )

    def _resolve_client_auth(self, token: str) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        if self.client_token and hmac.compare_digest(token, self.client_token):
            return {"static": True}
        if self.session_info_resolver is not None:
            try:
                info = self.session_info_resolver(token)
                if isinstance(info, dict):
                    return info
            except Exception:
                return None
        if self.client_token_verifier is not None:
            try:
                if bool(self.client_token_verifier(token)):
                    return {"static": False}
            except Exception:
                return None
        return None

    def _verify_client_token(self, token: str) -> bool:
        return self._resolve_client_auth(token) is not None

    def kick_sessions(
        self,
        *,
        session_ids: Optional[Iterable[str]] = None,
        idp_sids: Optional[Iterable[str]] = None,
        usernames: Optional[Iterable[str]] = None,
        auth_method: Optional[str] = None,
        code: int = 4001,
        reason: str = "session_revoked",
    ) -> int:
        """立即断开匹配的浏览器客户端 WebSocket（不影响 /ws/pc-cli/daemon 与静态机器连接）。"""
        sid_set = {str(s) for s in (session_ids or ()) if s}
        idp_set = {str(s) for s in (idp_sids or ()) if s}
        user_set = {str(u) for u in (usernames or ()) if u}
        if not (sid_set or idp_set or user_set):
            return 0
        to_close: list[_WsConnection] = []
        with self._clients_lock:
            for meta in self._active_clients.values():
                if meta.get("static"):
                    continue
                if auth_method and meta.get("auth_method") != auth_method:
                    continue
                matched = (
                    (sid_set and meta.get("session_id") in sid_set)
                    or (idp_set and meta.get("idp_sid") in idp_set)
                    or (user_set and meta.get("username") in user_set)
                )
                if matched:
                    to_close.append(meta["conn"])
        loop = self._loop
        if loop and not loop.is_closed():
            for conn in to_close:
                try:
                    asyncio.run_coroutine_threadsafe(conn.close(code, reason), loop)
                except Exception:
                    pass
        return len(to_close)

    async def _serve_daemon(self, conn: _WsConnection) -> None:
        conn_id = f"dconn_{uuid.uuid4().hex[:10]}"
        node_id: Optional[str] = None
        bg_tasks: set[asyncio.Task[Any]] = set()
        try:
            while True:
                raw = await conn.recv_text()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "job.observe" and node_id is None:
                    await conn.send_json(self.hub.acknowledge_job_observation(msg))
                elif mtype == "node.hello":
                    node = self.hub.handle_daemon_hello(
                        conn_id,
                        lambda d: conn.send_json_threadsafe(
                            d,
                            wait_timeout=3.0,
                            abort_on_timeout=(d.get("type") != "turn.cancel"),
                        ),
                        msg,
                    )
                    node_id = node["node_id"]
                    await conn.send_json({"type": "hub.hello_ack", "node_id": node_id})
                elif not node_id:
                    await conn.send_json({"type": "error", "error": "must send node.hello first"})
                    break
                elif mtype == "node.heartbeat":
                    self.hub.handle_daemon_heartbeat(node_id, msg, conn_id=conn_id)
                elif mtype == "turn.prepared":
                    t = asyncio.create_task(
                        asyncio.to_thread(
                            self.hub.handle_daemon_turn_prepared,
                            msg,
                            sender_node_id=node_id,
                            conn_id=conn_id,
                        )
                    )
                    bg_tasks.add(t)
                    t.add_done_callback(bg_tasks.discard)
                elif mtype == "turn.event":
                    self.hub.handle_daemon_event(msg, sender_node_id=node_id, conn_id=conn_id)
                elif mtype == "turn.approval_request":
                    self.hub.handle_daemon_approval_request(msg, sender_node_id=node_id, conn_id=conn_id)
                elif mtype == "turn.approval_ack":
                    self.hub.handle_daemon_approval_ack(msg, sender_node_id=node_id, conn_id=conn_id)
                elif mtype == "turn.finished":
                    self.hub.handle_daemon_turn_finished(msg, sender_node_id=node_id, conn_id=conn_id)
                elif mtype == "dir.list_result":
                    self.hub.handle_daemon_dir_list_result(msg, sender_node_id=node_id, conn_id=conn_id)
                elif mtype == "attachment.upload_result":
                    self.hub.handle_daemon_attachment_upload_result(msg, sender_node_id=node_id, conn_id=conn_id)
                elif mtype == "file.download_result":
                    self.hub.handle_daemon_file_download_result(msg, sender_node_id=node_id, conn_id=conn_id)
        finally:
            if bg_tasks:
                await asyncio.gather(*list(bg_tasks), return_exceptions=True)
            if node_id:
                self.hub.handle_daemon_disconnect(node_id, conn_id)
            await conn.close()

    async def _serve_client(
        self,
        conn: _WsConnection,
        pre_authed: bool,
        auth_token: str = "",
        session_meta: Optional[Dict[str, Any]] = None,
        cookie_authed: bool = False,
    ) -> None:
        client_id = f"cli_{uuid.uuid4().hex[:10]}"
        authed = pre_authed
        hub_registered = False
        meta = session_meta or {}
        token_in_use = auth_token
        recheck_task: Optional[asyncio.Task[Any]] = None

        async def _recheck_loop() -> None:
            first_failure: Optional[float] = None
            while not conn._closed:
                await asyncio.sleep(self.recheck_interval)
                if conn._closed:
                    return
                if self.session_info_resolver is None:
                    return
                attempt_started = time.monotonic()
                try:
                    still_valid = await asyncio.to_thread(self.session_info_resolver, token_in_use)
                except Exception:
                    if first_failure is None:
                        first_failure = attempt_started
                    if time.monotonic() - first_failure >= self.outage_grace_sec:
                        await conn.close(4001, "session_check_timeout")
                        return
                    continue
                if still_valid is None:
                    await conn.close(4001, "session_revoked")
                    return
                first_failure = None

        try:
            if not authed:
                raw = await asyncio.wait_for(conn.recv_text(), timeout=10.0)
                if raw is None:
                    return
                msg = json.loads(raw)
                token_in_use = str(msg.get("token") or "")
                resolved = (
                    await asyncio.to_thread(self._resolve_client_auth, token_in_use)
                    if msg.get("type") == "auth"
                    else None
                )
                if resolved is None:
                    await conn.send_json({"type": "auth.error", "error": "Unauthorized"})
                    return
                meta = resolved
                authed = True

            with self._clients_lock:
                self._active_clients[client_id] = {
                    "conn": conn,
                    "static": bool(meta.get("static")),
                    "session_id": meta.get("session_id"),
                    "idp_sid": meta.get("idp_sid"),
                    "username": meta.get("username"),
                    "auth_method": meta.get("auth_method"),
                }
            if not meta.get("static") and self.session_info_resolver is not None and token_in_use:
                try:
                    still_valid = await asyncio.to_thread(self.session_info_resolver, token_in_use)
                except Exception:
                    still_valid = None
                if not isinstance(still_valid, dict) or conn._closed:
                    if not conn._closed:
                        if not pre_authed:
                            await conn.send_json({"type": "auth.error", "error": "Unauthorized"})
                        await conn.close(4001, "session_revoked")
                    return
                meta = still_valid
                with self._clients_lock:
                    if client_id in self._active_clients:
                        self._active_clients[client_id].update(
                            {
                                "session_id": meta.get("session_id"),
                                "idp_sid": meta.get("idp_sid"),
                                "username": meta.get("username"),
                                "auth_method": meta.get("auth_method"),
                            }
                        )
                recheck_task = asyncio.create_task(_recheck_loop())
            elif conn._closed:
                return

            self.hub.register_client(client_id, conn.send_json_threadsafe, bot_id=None)
            hub_registered = True
            if not pre_authed or cookie_authed:
                await conn.send_json({"type": "auth.ok"})
            while True:
                raw = await conn.recv_text()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if msg.get("type") == "auth":
                    # Prevent silent identity mismatch if a token client hit a cookie-authenticated socket.
                    supplied_tok = str(msg.get("token") or "")
                    if cookie_authed and (not supplied_tok or not hmac.compare_digest(supplied_tok, token_in_use)):
                        await conn.send_json({"type": "auth.error", "error": "Credential mismatch"})
                        await conn.close(4001, "credential_mismatch")
                        break
                    await conn.send_json({"type": "auth.ok"})
                elif msg.get("type") == "subscribe":
                    bot_id = msg.get("bot_id")
                    self.hub.update_client_subscription(client_id, str(bot_id) if bot_id else None)
                    await conn.send_json({"type": "subscribe.ok", "bot_id": bot_id})
                elif msg.get("type") == "ping":
                    await conn.send_json({"type": "pong"})
        except asyncio.TimeoutError:
            pass
        finally:
            if recheck_task is not None:
                recheck_task.cancel()
                try:
                    await recheck_task
                except (asyncio.CancelledError, Exception):
                    pass
            with self._clients_lock:
                self._active_clients.pop(client_id, None)
            if hub_registered:
                self.hub.unregister_client(client_id)
            await conn.close()
