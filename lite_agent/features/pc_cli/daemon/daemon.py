"""
Win/Mac 本地 PC CLI 守护进程主程序 (daemon.daemon).
主动通过 WebSocket 连接 VPS 中枢，上报可用引擎、处理目录查询、按 bot_id 串行调度 CLI 回合与中止。
"""

from __future__ import annotations

import asyncio
import base64
import collections
import json
import logging
import mimetypes
import os
import re
import stat
import sys
import time
import uuid
from typing import Any, Dict, Optional, Tuple

from ._ws_client import StdlibWsClient
from .adapters.agy_adapter import AgyCliAdapter
from .adapters.base import BaseCliAdapter, apply_bot_system_prompt
from .adapters.codex_adapter import CodexCliAdapter
from .config import DaemonConfig
from .env_probe import (
    PinnedWorkspaceRoot,
    build_engine_env,
    close_pinned_roots,
    detect_available_engines,
    discover_engine_models,
    list_safe_dirs,
    open_safe_dir_fd,
    pin_workspace_roots,
    resolve_safe_cwd,
)

logger = logging.getLogger("pc_cli.daemon")

_ALLOWED_ATTACHMENT_MIMES: Dict[str, Tuple[str, str]] = {
    "image/png": ("image", "png"),
    "image/jpeg": ("image", "jpg"),
    "image/webp": ("image", "webp"),
    "image/gif": ("image", "gif"),
    "audio/mpeg": ("audio", "mp3"),
    "audio/mp3": ("audio", "mp3"),
    "audio/wav": ("audio", "wav"),
    "audio/x-wav": ("audio", "wav"),
    "audio/mp4": ("audio", "m4a"),
    "audio/m4a": ("audio", "m4a"),
    "audio/x-m4a": ("audio", "m4a"),
    "audio/ogg": ("audio", "ogg"),
    "audio/webm": ("audio", "webm"),
    "audio/aac": ("audio", "aac"),
    "audio/flac": ("audio", "flac"),
}
_MAX_ATTACHMENT_BYTES = 2_621_440  # 2.5 MiB
_MAX_STORED_ATTACHMENTS = 50
_MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024  # 15 MiB
_DOWNLOAD_CHUNK_RAW_BYTES = 1024 * 1024  # 1 MiB raw (~1.34 MiB base64 < 4 MiB WS frame limit)
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._\u4e00-\u9fff-]+")
_BLOCKED_DOWNLOAD_NAMES = frozenset({
    ".env",
    "daemon.json",
    "config.json",
    "credentials.json",
    "oauth_creds.json",
    "google_accounts.json",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "authorized_keys",
    "known_hosts",
    ".netrc",
    ".npmrc",
    ".pypirc",
})
_BLOCKED_DOWNLOAD_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".htpasswd",
    ".kdbx",
    ".jks",
    ".keystore",
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite3-wal",
    ".sqlite3-shm",
)
_BLOCKED_DOWNLOAD_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".kube", ".docker"})
_BACKUP_SUFFIX_RE = re.compile(r"(?:\.(?:bak(?:-[^./]+)?|old|orig|tmp|swp|swo|save|copy|backup)|~)+$", re.IGNORECASE)


def _is_blocked_secret_path(file_path: str) -> Optional[str]:
    norm = str(file_path or "").replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return "文件路径不能为空"
    for p in parts[:-1]:
        if p.lower() in _BLOCKED_DOWNLOAD_DIRS:
            return f"拒绝下载敏感目录内文件: {p}"
    raw_leaf = parts[-1]
    leaf = raw_leaf.lower()
    stripped_leaf = _BACKUP_SUFFIX_RE.sub("", leaf)
    for candidate in (leaf, stripped_leaf):
        if not candidate:
            continue
        if (
            candidate in _BLOCKED_DOWNLOAD_NAMES
            or candidate.startswith(".env.")
            or candidate.endswith(".env")
            or any(candidate.startswith(f"{name}.") for name in _BLOCKED_DOWNLOAD_NAMES)
        ):
            return f"拒绝下载敏感凭据或配置备份文件: {raw_leaf}"
        if any(candidate.endswith(suf) for suf in _BLOCKED_DOWNLOAD_SUFFIXES):
            return f"拒绝下载密钥、鉴权或数据库文件: {raw_leaf}"
    if len(parts) >= 2 and parts[-2].lower() == ".git" and stripped_leaf == "config":
        return "拒绝下载 .git/config"
    return None


def _read_safe_file(
    cwd: str,
    req_path: str,
    workspace_roots: list[str],
    *,
    pinned_roots: list[PinnedWorkspaceRoot] | None = None,
) -> Tuple[bool, Dict[str, Any], bytes, str]:
    raw_path = str(req_path or "").strip()
    if not raw_path:
        return False, {}, b"", "文件路径不能为空"
    if "\x00" in raw_path:
        return False, {}, b"", "文件路径包含非法字符"
    if not os.path.isabs(raw_path):
        safe_cwd = resolve_safe_cwd(cwd, workspace_roots, pinned_roots=pinned_roots)
        if not safe_cwd:
            return False, {}, b"", "Bot 工作目录不在允许的白名单根目录内"
        target_path = os.path.normpath(os.path.join(safe_cwd, raw_path))
    else:
        target_path = os.path.normpath(raw_path)

    blocked_reason = _is_blocked_secret_path(target_path)
    if blocked_reason:
        return False, {}, b"", blocked_reason

    parent_dir = os.path.dirname(target_path)
    leaf_name = os.path.basename(target_path)
    if not parent_dir or not leaf_name or leaf_name in (".", ".."):
        return False, {}, b"", "无效的文件路径"

    use_dir_fd = (
        os.name == "posix"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
    )
    if use_dir_fd:
        ok_fd, dir_fd, _pinned_dir, fd_err = open_safe_dir_fd(
            parent_dir,
            workspace_roots,
            pinned_roots=pinned_roots,
        )
        if not ok_fd or dir_fd < 0:
            return False, {}, b"", fd_err or "文件路径不在允许的工作目录白名单内"
        try:
            open_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
            try:
                file_fd = os.open(leaf_name, open_flags, dir_fd=dir_fd)
            except OSError as e:
                return False, {}, b"", f"文件不存在或拒绝通过符号链接/特殊节点读取: {leaf_name} ({e})"
            try:
                st = os.fstat(file_fd)
                if not stat.S_ISREG(st.st_mode):
                    return False, {}, b"", "仅支持下载普通文件"
                if st.st_size > _MAX_DOWNLOAD_BYTES:
                    return (
                        False,
                        {},
                        b"",
                        f"文件过大（{st.st_size / (1024 * 1024):.1f} MB，上限 {_MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB）",
                    )
                with os.fdopen(file_fd, "rb") as fh:
                    file_fd = -1
                    raw = fh.read(_MAX_DOWNLOAD_BYTES + 1)
            finally:
                if file_fd >= 0:
                    os.close(file_fd)
        finally:
            os.close(dir_fd)
    else:
        # Windows 等无 dir_fd 平台：严格校验 realpath 归属白名单根目录且目标非符号链接
        if os.path.islink(target_path):
            return False, {}, b"", "拒绝通过符号链接读取文件"
        real_target = os.path.realpath(target_path)
        blocked_real = _is_blocked_secret_path(real_target)
        if blocked_real:
            return False, {}, b"", blocked_real
        in_root = False
        for root in workspace_roots:
            real_root = os.path.realpath(os.path.expanduser(root))
            try:
                if os.path.commonpath([real_root, real_target]) == real_root:
                    in_root = True
                    break
            except ValueError:
                continue
        if not in_root:
            return False, {}, b"", f"文件路径不在允许的工作目录白名单内: {raw_path}"
        if not os.path.isfile(real_target):
            return False, {}, b"", "文件不存在或不是普通文件"
        size = os.path.getsize(real_target)
        if size > _MAX_DOWNLOAD_BYTES:
            return (
                False,
                {},
                b"",
                f"文件过大（{size / (1024 * 1024):.1f} MB，上限 {_MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB）",
            )
        with open(real_target, "rb") as fh:
            raw = fh.read(_MAX_DOWNLOAD_BYTES + 1)

    if len(raw) > _MAX_DOWNLOAD_BYTES:
        return False, {}, b"", f"文件大小超出上限（{_MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB）"

    guessed_mime, _ = mimetypes.guess_type(leaf_name)
    if not guessed_mime:
        ext = os.path.splitext(leaf_name)[1].lower()
        guessed_mime = {
            ".md": "text/markdown; charset=utf-8",
            ".markdown": "text/markdown; charset=utf-8",
            ".log": "text/plain; charset=utf-8",
            ".yaml": "text/yaml; charset=utf-8",
            ".yml": "text/yaml; charset=utf-8",
            ".toml": "text/plain; charset=utf-8",
        }.get(ext, "application/octet-stream")
    elif guessed_mime.startswith("text/") and "charset=" not in guessed_mime:
        guessed_mime = f"{guessed_mime}; charset=utf-8"

    return True, {"filename": leaf_name, "mime_type": guessed_mime, "size": len(raw)}, raw, ""


def _save_safe_attachment(
    cwd: str,
    filename: str,
    mime_type: str,
    data_base64: str,
    workspace_roots: list[str],
    *,
    pinned_roots: list[PinnedWorkspaceRoot] | None = None,
) -> Tuple[bool, Dict[str, Any], str]:
    safe_cwd = resolve_safe_cwd(cwd, workspace_roots, pinned_roots=pinned_roots)
    if not safe_cwd:
        return False, {}, "Bot 工作目录不在允许的白名单根目录内"
    mime = str(mime_type or "").split(";", 1)[0].strip().lower()
    if mime not in _ALLOWED_ATTACHMENT_MIMES:
        return False, {}, f"不支持的附件类型: {mime or 'unknown'}"
    kind, ext = _ALLOWED_ATTACHMENT_MIMES[mime]
    try:
        raw = base64.b64decode(str(data_base64 or ""), validate=True)
    except Exception:
        return False, {}, "附件 base64 数据无效"
    if not raw or len(raw) > _MAX_ATTACHMENT_BYTES:
        return False, {}, f"附件大小超出限制（最大 {_MAX_ATTACHMENT_BYTES // (1024 * 1024):.1f} MB）"

    base_name = os.path.basename(str(filename or kind))
    stem = os.path.splitext(base_name)[0]
    safe_stem = _SAFE_STEM_RE.sub("_", stem).strip("._")[:50] or kind
    ts = time.strftime("%Y%m%d_%H%M%S")
    final_name = f"{ts}_{uuid.uuid4().hex[:8]}_{safe_stem}.{ext}"
    attach_dir = os.path.join(safe_cwd, ".pc_cli_attachments")
    final_path = os.path.join(attach_dir, final_name)

    use_dir_fd = os.name == "posix" and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd and os.unlink in os.supports_dir_fd
    if not use_dir_fd:
        # 对齐 env_probe.ensure_safe_dir：无 POSIX dir_fd + O_NOFOLLOW 的平台（如 Windows）保持 fail-closed，避免字符串路径 TOCTOU
        return False, {}, "当前平台暂不支持附件上传落盘（仅支持具备 dir_fd/O_NOFOLLOW 隔离能力的 POSIX 节点）"

    ok_fd, attach_fd, pinned_attach_dir, fd_err = open_safe_dir_fd(
        cwd,
        workspace_roots,
        pinned_roots=pinned_roots,
        create_leaf=".pc_cli_attachments",
    )
    if not ok_fd or attach_fd < 0:
        return False, {}, fd_err or "附件目录路径校验失败"
    final_path = os.path.join(pinned_attach_dir, final_name)
    file_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        fd = os.open(final_name, file_flags, 0o600, dir_fd=attach_fd)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        # Prune oldest regular files strictly via pinned attach_fd (TOCTOU-free)
        try:
            regular_entries = []
            for name in os.listdir(attach_fd):
                if name.startswith("."):
                    continue
                try:
                    st = os.stat(name, dir_fd=attach_fd, follow_symlinks=False)
                except OSError:
                    continue
                if (st.st_mode & 0o170000) == 0o100000:  # S_ISREG
                    regular_entries.append((st.st_mtime, name))
            regular_entries.sort(reverse=True)
            for _, old_name in regular_entries[_MAX_STORED_ATTACHMENTS:]:
                try:
                    os.unlink(old_name, dir_fd=attach_fd)
                except OSError:
                    pass
        except OSError:
            pass
    finally:
        os.close(attach_fd)

    return True, {"path": final_path, "filename": final_name, "mime_type": mime, "kind": kind, "size": len(raw)}, ""


class PcCliDaemon:
    """运行在 Windows / macOS 本机的轻量守护进程。"""

    def __init__(
        self,
        config: DaemonConfig,
        *,
        adapters: Optional[Dict[str, BaseCliAdapter]] = None,
    ):
        self.config = config
        self.env = build_engine_env(config.extra_path)
        self._custom_adapters = adapters is not None
        self.adapters: Dict[str, BaseCliAdapter] = adapters or {
            "codex": CodexCliAdapter(
                executable=config.codex_bin,
                env=self.env,
                inactivity_timeout_sec=config.inactivity_timeout_sec,
                turn_timeout_sec=config.turn_timeout_sec,
            ),
            "agy": AgyCliAdapter(
                executable=config.agy_bin,
                env=self.env,
                inactivity_timeout_sec=config.inactivity_timeout_sec,
                turn_timeout_sec=config.turn_timeout_sec,
            ),
        }
        self._bot_locks: Dict[str, asyncio.Lock] = {}
        self._active_tasks: Dict[str, asyncio.Task[Any]] = {}
        self._active_turns: Dict[str, str] = {}  # bot_id -> turn_id
        self._active_engines: Dict[str, str] = {}  # bot_id -> engine
        self._pending_approvals: Dict[str, asyncio.Future[str]] = {}  # approval_id -> Future[decision]
        self._turn_approval_ids: Dict[tuple[str, str], set[str]] = {}  # (bot_id, turn_id) -> set[approval_id]
        self._staged_commits: Dict[str, asyncio.Future[bool]] = {}  # turn_id -> Future[committed]
        self._committed_turns: set[str] = set()  # 已收到 turn.commit、尚未收尾的 turn_id
        self._cancelled_turn_ids: "collections.OrderedDict[str, None]" = collections.OrderedDict()
        self._current_ws: Optional[StdlibWsClient] = None
        self._ws_managed: bool = False
        self._stop_event = asyncio.Event()
        # 在载入配置时一次性固定白名单根目录身份（路径 + st_dev/st_ino + POSIX dir_fd），目录探测与执行前校验共用
        self._pinned_roots: list[PinnedWorkspaceRoot] = pin_workspace_roots(config.workspace_roots)

    def close(self) -> None:
        close_pinned_roots(self._pinned_roots)

    def __del__(self) -> None:
        try:
            close_pinned_roots(self._pinned_roots)
        except Exception:
            pass

    def _snapshot_active_turns(self) -> list[str]:
        return list(dict.fromkeys([*self._active_turns.values(), *self._committed_turns]))

    @staticmethod
    def _is_ws_usable(candidate: Optional[StdlibWsClient]) -> bool:
        if candidate is None:
            return False
        if getattr(candidate, "_closed", False):
            return False
        writer = getattr(candidate, "writer", None)
        if writer is not None and hasattr(writer, "is_closing") and writer.is_closing():
            return False
        return True

    def _resolve_turn_ws(self, fallback_ws: StdlibWsClient) -> Optional[StdlibWsClient]:
        if self._current_ws is not None:
            return self._current_ws if self._is_ws_usable(self._current_ws) else None
        if self._ws_managed:
            return None
        return fallback_ws if self._is_ws_usable(fallback_ws) else None

    @staticmethod
    async def _safe_send_json(ws: Optional[StdlibWsClient], payload: Dict[str, Any]) -> None:
        if ws is None:
            return
        try:
            await ws.send_json(payload)
        except Exception:
            pass

    def request_stop(self) -> None:
        self._stop_event.set()

    def _get_bot_lock(self, bot_id: str) -> asyncio.Lock:
        lock = self._bot_locks.get(bot_id)
        if lock is None:
            lock = asyncio.Lock()
            self._bot_locks[bot_id] = lock
        return lock

    async def run_forever(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                await self.run_once()
                backoff = 1.0
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"与中枢连接断开 ({e})，{backoff:.1f}s 后重连...")
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, 30.0)

    async def run_once(self) -> None:
        if not self.config.daemon_token:
            raise ValueError("未配置 PC_CLI_DAEMON_TOKEN，拒绝连接中枢")
        self._ws_managed = True
        ws = await StdlibWsClient.connect(
            self.config.hub_ws_url,
            headers={"Authorization": f"Bearer {self.config.daemon_token}"},
        )
        hb_task: Optional[asyncio.Task[Any]] = None
        try:
            engines = (
                list(self.adapters.keys())
                if self._custom_adapters
                else detect_available_engines(self.config.codex_bin, self.config.agy_bin, self.env)
            )
            engine_models = (
                {}
                if self._custom_adapters
                else discover_engine_models(engines, self.env)
            )
            await ws.send_json({
                "type": "node.hello",
                "node_id": self.config.node_id,
                "display_name": self.config.display_name,
                "platform": sys.platform,
                "engines": engines,
                "engine_models": engine_models,
                "workspace_roots": self.config.workspace_roots,
                "active_turns": self._snapshot_active_turns(),
                "capabilities": ["turn_two_phase"],
            })
            self._current_ws = ws

            async def _heartbeat() -> None:
                while not self._stop_event.is_set():
                    await asyncio.sleep(self.config.heartbeat_interval_sec)
                    await ws.send_json({
                        "type": "node.heartbeat",
                        "node_id": self.config.node_id,
                        "active_turns": self._snapshot_active_turns(),
                    })

            hb_task = asyncio.create_task(_heartbeat())
            while not self._stop_event.is_set():
                recv_task = asyncio.create_task(ws.recv_text())
                stop_task = asyncio.create_task(self._stop_event.wait())
                done, pending = await asyncio.wait(
                    {recv_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if stop_task in done:
                    break
                raw = recv_task.result()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                await self._dispatch(ws, msg)
        finally:
            if self._current_ws is ws:
                self._current_ws = None
            # 断线时释放所有挂起中的审批等待与待提交阶段锁，默认拒绝（fail-closed）
            for aid, fut in list(self._pending_approvals.items()):
                if not fut.done():
                    fut.set_result("deny")
            self._pending_approvals.clear()
            self._turn_approval_ids.clear()
            for tid, cfut in list(self._staged_commits.items()):
                if not cfut.done():
                    cfut.set_result(False)
            self._staged_commits.clear()
            if hb_task:
                hb_task.cancel()
            await ws.close()

    async def _dispatch(self, ws: StdlibWsClient, msg: Dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "dir.list_request":
            req_id = str(msg.get("req_id") or "")
            req_path = str(msg.get("path") or "")
            create_if_missing = bool(msg.get("create_if_missing"))
            ok, entries, err = list_safe_dirs(
                req_path,
                self.config.workspace_roots,
                create_if_missing=create_if_missing,
                pinned_roots=self._pinned_roots,
            )
            await ws.send_json({
                "type": "dir.list_result",
                "req_id": req_id,
                "entries": entries if ok else [],
                "error": err if not ok else "",
            })
        elif mtype == "attachment.upload_request":
            req_id = str(msg.get("req_id") or "")
            ok, info, err = _save_safe_attachment(
                cwd=str(msg.get("cwd") or ""),
                filename=str(msg.get("filename") or ""),
                mime_type=str(msg.get("mime_type") or ""),
                data_base64=str(msg.get("data_base64") or ""),
                workspace_roots=self.config.workspace_roots,
                pinned_roots=self._pinned_roots,
            )
            await ws.send_json({
                "type": "attachment.upload_result",
                "req_id": req_id,
                "path": info.get("path", "") if ok else "",
                "filename": info.get("filename", "") if ok else "",
                "mime_type": info.get("mime_type", "") if ok else "",
                "kind": info.get("kind", "") if ok else "",
                "size": info.get("size", 0) if ok else 0,
                "error": err if not ok else "",
            })
        elif mtype == "file.download_request":
            req_id = str(msg.get("req_id") or "")
            ok, info, raw, err = await asyncio.to_thread(
                _read_safe_file,
                str(msg.get("cwd") or ""),
                str(msg.get("path") or ""),
                self.config.workspace_roots,
                pinned_roots=self._pinned_roots,
            )
            if not ok:
                await ws.send_json({
                    "type": "file.download_result",
                    "req_id": req_id,
                    "error": err or "读取文件失败",
                })
                return
            total_size = len(raw)
            total_chunks = max(1, (total_size + _DOWNLOAD_CHUNK_RAW_BYTES - 1) // _DOWNLOAD_CHUNK_RAW_BYTES)
            for idx in range(total_chunks):
                start = idx * _DOWNLOAD_CHUNK_RAW_BYTES
                chunk = raw[start:start + _DOWNLOAD_CHUNK_RAW_BYTES]
                await ws.send_json({
                    "type": "file.download_result",
                    "req_id": req_id,
                    "filename": info["filename"],
                    "mime_type": info["mime_type"],
                    "size": total_size,
                    "chunk_index": idx,
                    "total_chunks": total_chunks,
                    "data_base64": base64.b64encode(chunk).decode("ascii"),
                })
        elif mtype == "turn.start":
            bot_id = str(msg.get("bot_id") or "")
            turn_id = str(msg.get("turn_id") or "")
            require_commit = bool(msg.get("require_commit"))
            commit_fut: Optional[asyncio.Future[bool]] = None
            if require_commit and turn_id:
                commit_fut = asyncio.get_running_loop().create_future()
                if turn_id in self._cancelled_turn_ids:
                    self._cancelled_turn_ids.pop(turn_id, None)
                    commit_fut.set_result(False)
                else:
                    self._staged_commits[turn_id] = commit_fut
            task = asyncio.create_task(self._run_turn_task(ws, msg, commit_fut=commit_fut))
            self._active_tasks[bot_id] = task
            if require_commit and turn_id and commit_fut is not None and not commit_fut.done():
                await ws.send_json({
                    "type": "turn.prepared",
                    "bot_id": bot_id,
                    "turn_id": turn_id,
                })
        elif mtype == "turn.commit":
            req_tid = str(msg.get("turn_id") or "")
            cfut = self._staged_commits.get(req_tid)
            if cfut and not cfut.done():
                if req_tid in self._cancelled_turn_ids:
                    self._cancelled_turn_ids.pop(req_tid, None)
                    cfut.set_result(False)
                else:
                    if req_tid:
                        self._committed_turns.add(req_tid)
                    cfut.set_result(True)
        elif mtype == "turn.cancel":
            bot_id = str(msg.get("bot_id") or "")
            req_tid = str(msg.get("turn_id") or "")
            if req_tid:
                self._cancelled_turn_ids[req_tid] = None
                while len(self._cancelled_turn_ids) > 256:
                    self._cancelled_turn_ids.popitem(last=False)
                self._committed_turns.discard(req_tid)
                cfut = self._staged_commits.get(req_tid)
                if cfut and not cfut.done():
                    cfut.set_result(False)
            active_tid = self._active_turns.get(bot_id)
            if not active_tid:
                return
            # 强校验 turn_id：旧回合的迟到 cancel 绝不得影响当前新回合的审批与子进程
            if req_tid and req_tid != active_tid:
                logger.info(f"忽略旧回合迟到中止指令: bot={bot_id} req_turn={req_tid} active_turn={active_tid}")
                return
            for aid in list(self._turn_approval_ids.get((bot_id, active_tid), ())):
                fut = self._pending_approvals.get(aid)
                if fut and not fut.done():
                    fut.set_result("deny")
            engine = self._active_engines.get(bot_id)
            if engine and engine in self.adapters:
                await self.adapters[engine].cancel_turn(bot_id, active_tid)
        elif mtype == "turn.approval_decision":
            bot_id = str(msg.get("bot_id") or "")
            turn_id = str(msg.get("turn_id") or "")
            approval_id = str(msg.get("approval_id") or "")
            decision = str(msg.get("decision") or "deny")
            fut = self._pending_approvals.get(approval_id)
            active_tid = self._active_turns.get(bot_id)
            if fut and not fut.done() and (not turn_id or active_tid == turn_id):
                fut.set_result(decision)
                await ws.send_json({
                    "type": "turn.approval_ack",
                    "bot_id": bot_id,
                    "turn_id": turn_id or active_tid or "",
                    "approval_id": approval_id,
                    "accepted": True,
                })
            else:
                await ws.send_json({
                    "type": "turn.approval_ack",
                    "bot_id": bot_id,
                    "turn_id": turn_id,
                    "approval_id": approval_id,
                    "accepted": False,
                    "reason": "approval_not_pending_on_daemon",
                })

    async def _run_turn_task(
        self,
        ws: StdlibWsClient,
        msg: Dict[str, Any],
        *,
        commit_fut: Optional[asyncio.Future[bool]] = None,
    ) -> None:
        bot_id = str(msg.get("bot_id") or "")
        turn_id = str(msg.get("turn_id") or "")
        engine = str(msg.get("engine") or "")
        cwd = str(msg.get("cwd") or "")
        prompt = str(msg.get("prompt") or "")
        native_session_id = msg.get("native_session_id")
        approval_mode = str(msg.get("approval_mode") or "auto")
        execution_mode = str(msg.get("execution_mode") or "agent")
        reasoning_effort = str(msg.get("reasoning_effort") or "")
        model = msg.get("model")
        system_prompt = str(msg.get("system_prompt") or "")
        effective_prompt = apply_bot_system_prompt(
            prompt,
            system_prompt,
            native_session_id=str(native_session_id) if native_session_id else None,
        )

        try:
            # 两阶段授权：在收到 Hub 显式 turn.commit 前严禁抢锁或启动底层 CLI（即便事件循环已多次切换）
            if commit_fut is not None:
                try:
                    committed = await asyncio.wait_for(commit_fut, timeout=15.0)
                except asyncio.TimeoutError:
                    committed = False
                finally:
                    self._staged_commits.pop(turn_id, None)
                if not committed:
                    await self._safe_send_json(ws, {
                        "type": "turn.finished",
                        "bot_id": bot_id,
                        "turn_id": turn_id,
                        "status": "cancelled",
                    })
                    return

            if engine not in self.adapters:
                await self._safe_send_json(ws, {
                    "type": "turn.finished",
                    "bot_id": bot_id,
                    "turn_id": turn_id,
                    "status": "failed",
                    "error": f"不支持的引擎: {engine}",
                })
                return

            safe_cwd = resolve_safe_cwd(
                cwd,
                self.config.workspace_roots,
                pinned_roots=self._pinned_roots,
            )
            if not safe_cwd:
                await self._safe_send_json(ws, {
                    "type": "turn.finished",
                    "bot_id": bot_id,
                    "turn_id": turn_id,
                    "status": "failed",
                    "error": f"工作目录不存在或不在允许的白名单内: {cwd}",
                })
                return

            lock = self._get_bot_lock(bot_id)
            async with lock:
                if turn_id and turn_id in self._cancelled_turn_ids:
                    self._cancelled_turn_ids.pop(turn_id, None)
                    await self._safe_send_json(ws, {
                        "type": "turn.finished",
                        "bot_id": bot_id,
                        "turn_id": turn_id,
                        "status": "cancelled",
                    })
                    return
                self._active_turns[bot_id] = turn_id
                self._active_engines[bot_id] = engine
                try:
                    async def _on_event(event_type: str, payload: Dict[str, Any]) -> None:
                        target_ws = self._resolve_turn_ws(ws)
                        if target_ws is not None:
                            await self._safe_send_json(target_ws, {
                                "type": "turn.event",
                                "bot_id": bot_id,
                                "turn_id": turn_id,
                                "event_type": event_type,
                                "payload": payload,
                            })

                    async def _on_approval(req: Dict[str, Any]) -> str:
                        target_ws = self._resolve_turn_ws(ws)
                        if target_ws is None:
                            logger.warning(f"审批请求拒绝（当前无可用中枢连接）: bot={bot_id} turn={turn_id}")
                            return "deny"
                        aid = str(req.get("approval_id") or f"appr_{uuid.uuid4().hex[:12]}")
                        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
                        self._pending_approvals[aid] = fut
                        turn_key = (bot_id, turn_id)
                        self._turn_approval_ids.setdefault(turn_key, set()).add(aid)
                        try:
                            try:
                                await target_ws.send_json({
                                    "type": "turn.approval_request",
                                    "bot_id": bot_id,
                                    "turn_id": turn_id,
                                    "approval_id": aid,
                                    "tool_name": str(req.get("tool_name") or "tool"),
                                    "summary": str(req.get("summary") or "请求执行敏感操作"),
                                    "raw_request": req.get("raw_request") or {},
                                })
                            except Exception as send_err:
                                logger.warning(f"审批请求发送失败，默认拒绝: bot={bot_id} turn={turn_id} err={send_err}")
                                return "deny"
                            # 发送期间连接若已关闭（StdlibWsClient.send_frame 对已关闭连接静默返回）或已切换，立即 fail-closed
                            if not fut.done() and (
                                not self._is_ws_usable(target_ws)
                                or (self._ws_managed and self._current_ws is not target_ws)
                            ):
                                logger.warning(f"审批请求发送窗口连接已断开，默认拒绝: bot={bot_id} turn={turn_id}")
                                return "deny"
                            return await asyncio.wait_for(fut, timeout=self.config.turn_timeout_sec)
                        except asyncio.TimeoutError:
                            return "deny"
                        finally:
                            self._pending_approvals.pop(aid, None)
                            ids = self._turn_approval_ids.get(turn_key)
                            if ids:
                                ids.discard(aid)
                                if not ids:
                                    self._turn_approval_ids.pop(turn_key, None)

                    result = await self.adapters[engine].run_turn(
                        bot_id=bot_id,
                        turn_id=turn_id,
                        cwd=safe_cwd,
                        prompt=effective_prompt,
                        native_session_id=str(native_session_id) if native_session_id else None,
                        approval_mode=approval_mode,
                        model=str(model) if model else None,
                        on_event=_on_event,
                        on_approval=_on_approval,
                        execution_mode=execution_mode,
                        reasoning_effort=reasoning_effort,
                    )
                    if result.status == "failed":
                        logger.warning(f"回合执行失败 bot={bot_id} turn={turn_id} engine={engine}: {result.error}")
                    await self._safe_send_json(self._resolve_turn_ws(ws), {
                        "type": "turn.finished",
                        "bot_id": bot_id,
                        "turn_id": turn_id,
                        "status": result.status,
                        "native_session_id": result.native_session_id,
                        "error": result.error,
                    })
                except Exception as e:
                    logger.warning(f"回合执行异常 bot={bot_id} turn={turn_id} engine={engine}: {e}")
                    await self._safe_send_json(self._resolve_turn_ws(ws), {
                        "type": "turn.finished",
                        "bot_id": bot_id,
                        "turn_id": turn_id,
                        "status": "failed",
                        "error": str(e),
                    })
                finally:
                    if self._active_turns.get(bot_id) == turn_id:
                        self._active_turns.pop(bot_id, None)
                        self._active_engines.pop(bot_id, None)
        finally:
            if turn_id:
                self._staged_commits.pop(turn_id, None)
                self._committed_turns.discard(turn_id)
            if self._active_tasks.get(bot_id) is asyncio.current_task():
                self._active_tasks.pop(bot_id, None)
