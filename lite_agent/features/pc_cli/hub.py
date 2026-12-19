"""
PC CLI 中枢协调核心 (features.pc_cli.hub).
负责维护在线 PC Daemon 会话、手机客户端订阅、Bot 生命周期、回合派发、事件落盘与广播、审批闭环。
"""

from __future__ import annotations

import base64
import hmac
import logging
import os
import posixpath
import ntpath
import re
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from lite_agent.features.pc_cli.contracts import (
    APPROVAL_MODES,
    ApprovalDecision,
    ApprovalType,
    BotStatus,
    EXECUTION_MODES,
    EventType,
    MAX_SYSTEM_PROMPT_CHARS,
    NodeStatus,
    REASONING_EFFORTS,
    SUPPORTED_ENGINES,
    TurnStatus,
    VALID_DECISIONS,
    is_valid_model_name,
    now_ms,
    resolve_bot_system_prompt,
)
from lite_agent.features.pc_cli.observations import observation_key, observation_snapshot
from lite_agent.features.pc_cli.repository import PcCliRepository

logger = logging.getLogger("features.pc_cli.hub")

SendFunc = Callable[[Dict[str, Any]], None]
SESSION_UNSET: Any = object()

# 心跳对账宽限：回合启动不足该时长时不因心跳未上报而收尾（避免与派发/握手竞态误杀）
HEARTBEAT_RECONCILE_GRACE_MS = 45_000


class PcCliHub:
    """PC CLI 中枢业务核心。"""

    def __init__(
        self,
        repo: PcCliRepository,
        notifier: Optional[Callable[[str, str], None]] = None,
    ):
        self.repo = repo
        self.notifier = notifier
        self._lock = threading.RLock()
        # node_id -> (conn_id, send_fn)
        self._daemons: Dict[str, Tuple[str, SendFunc]] = {}
        # client_id -> (subscribed_bot_id_or_none, send_fn)
        self._clients: Dict[str, Tuple[Optional[str], SendFunc]] = {}
        # req_id -> (Event, response_holder)
        self._dir_waiters: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}
        # req_id -> (Event, attachment_upload_holder)
        self._attachment_waiters: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}
        # req_id -> (Event, file_download_holder)
        self._file_download_waiters: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}
        # download_id -> {file_path, filename, mime_type, size, ticket, expires_at, bot_id}
        self._download_tickets: Dict[str, Dict[str, Any]] = {}
        self._ephemeral_download_dir = self.repo.db_path == ":memory:"
        if self._ephemeral_download_dir:
            self._download_dir = tempfile.mkdtemp(prefix="pc_cli_downloads_")
        else:
            self._download_dir = os.path.join(
                os.path.dirname(os.path.abspath(self.repo.db_path)),
                "pc_cli_downloads",
            )
            os.makedirs(self._download_dir, exist_ok=True)
            # 启动时清理上次异常退出残留的临时下载文件
            self._cleanup_stale_download_files()
        self._download_cleanup_stop = threading.Event()
        self._download_cleanup_thread = threading.Thread(
            target=self._download_cleanup_loop,
            name="pc-cli-download-cleaner",
            daemon=True,
        )
        self._download_cleanup_thread.start()
        # approval_id -> (Event, ack_holder)
        self._approval_ack_waiters: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}
        # turn_id -> conn_id（绑定回合所属的 Daemon 连接，防跨连接串扰）
        self._turn_conn_owners: Dict[str, str] = {}
        # turn_id -> {"target_conn_id": str, "daemon_confirmed": bool, "daemon_prepared": bool, "reconciled_aborted": bool}
        self._inflight_dispatches: Dict[str, Dict[str, Any]] = {}
        # node_id -> set[capability]（记录在线 Daemon 支持的协议能力，如 turn_two_phase）
        self._daemon_capabilities: Dict[str, set[str]] = {}
        # turn_id -> conn_id（已通过 start_turn 派发校验、等待异步 turn.prepared 到达后立即下发 turn.commit 的回合）
        self._authorized_commits: Dict[str, str] = {}
        # 启动时重置所有节点状态为离线，等待真实 Daemon 重连上报
        self.repo.mark_all_nodes_offline()

    def close(self) -> None:
        self._download_cleanup_stop.set()
        if self._download_cleanup_thread.is_alive():
            self._download_cleanup_thread.join(timeout=1.5)
        with self._lock:
            self._daemons.clear()
            self._clients.clear()
            self._turn_conn_owners.clear()
            self._inflight_dispatches.clear()
            self._daemon_capabilities.clear()
            self._authorized_commits.clear()
            for ev, holder in self._dir_waiters.values():
                holder["error"] = "hub_closing"
                ev.set()
            self._dir_waiters.clear()
            for ev, holder in self._attachment_waiters.values():
                holder["error"] = "hub_closing"
                ev.set()
            self._attachment_waiters.clear()
            for ev, holder in self._file_download_waiters.values():
                holder["error"] = "hub_closing"
                ev.set()
            self._file_download_waiters.clear()
            for entry in list(self._download_tickets.values()):
                fp = entry.get("file_path")
                if fp:
                    try:
                        os.unlink(fp)
                    except OSError:
                        pass
            self._download_tickets.clear()
            if self._ephemeral_download_dir:
                shutil.rmtree(self._download_dir, ignore_errors=True)
            for ev, holder in self._approval_ack_waiters.values():
                holder["accepted"] = False
                holder["reason"] = "hub_closing"
                ev.set()
            self._approval_ack_waiters.clear()
        self.repo.close()

    # ------------------------------------------------------------------
    # Client Subscriptions (Mobile PWA)
    # ------------------------------------------------------------------
    def register_client(self, client_id: str, send_fn: SendFunc, bot_id: Optional[str] = None) -> None:
        with self._lock:
            self._clients[client_id] = (bot_id, send_fn)

    def update_client_subscription(self, client_id: str, bot_id: Optional[str]) -> None:
        with self._lock:
            if client_id in self._clients:
                _, fn = self._clients[client_id]
                self._clients[client_id] = (bot_id, fn)

    def unregister_client(self, client_id: str) -> None:
        with self._lock:
            self._clients.pop(client_id, None)

    def _broadcast_clients(self, message: Dict[str, Any], bot_id_filter: Optional[str] = None) -> None:
        with self._lock:
            targets = list(self._clients.items())
        for cid, (sub_bot, fn) in targets:
            if bot_id_filter is not None and sub_bot != bot_id_filter:
                continue
            try:
                fn(message)
            except Exception as e:
                logger.debug(f"向客户端 {cid} 推送失败: {e}")

    def _send_to_daemon_with_fn(
        self,
        node_id: str,
        message: Dict[str, Any],
        *,
        expected_conn_id: Optional[str] = None,
    ) -> Tuple[bool, Optional[SendFunc], bool]:
        with self._lock:
            entry = self._daemons.get(node_id)
            if not entry:
                return False, None, False
            if expected_conn_id is not None and entry[0] != expected_conn_id:
                return False, None, False
            _, send_fn = entry
        try:
            send_fn(message)
            return True, send_fn, False
        except BaseException as e:
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            # 若底层未显式证明写入前已中止（delivery_unknown=False），对 TimeoutError 等异常按投递结果未知处理
            unknown = bool(getattr(e, "delivery_unknown", isinstance(e, TimeoutError)))
            logger.warning(f"向节点 {node_id} 发送消息失败 (delivery_unknown={unknown}): {e}")
            return False, send_fn, unknown

    def _send_to_daemon(
        self,
        node_id: str,
        message: Dict[str, Any],
        *,
        expected_conn_id: Optional[str] = None,
    ) -> bool:
        sent, _, _ = self._send_to_daemon_with_fn(node_id, message, expected_conn_id=expected_conn_id)
        return sent

    def is_node_online(self, node_id: str) -> bool:
        with self._lock:
            return node_id in self._daemons

    # ------------------------------------------------------------------
    # Daemon Lifecycle Handlers
    # ------------------------------------------------------------------
    def handle_daemon_hello(self, conn_id: str, send_fn: SendFunc, payload: Dict[str, Any]) -> Dict[str, Any]:
        node_id = str(payload.get("node_id") or "").strip()
        if not node_id:
            raise ValueError("node_id 不能为空")
        display_name = str(payload.get("display_name") or node_id).strip()
        platform = str(payload.get("platform") or "unknown").strip()
        engines = [str(e) for e in (payload.get("engines") or []) if str(e) in SUPPORTED_ENGINES]
        workspace_roots = [str(p) for p in (payload.get("workspace_roots") or []) if str(p).strip()]
        engine_models = self._sanitize_engine_models(payload.get("engine_models"))

        raw_caps = payload.get("capabilities")
        caps = {str(c).strip() for c in raw_caps if str(c).strip()} if isinstance(raw_caps, list) else set()

        reconciled_events: List[Tuple[str, Dict[str, Any]]] = []
        with self._lock:
            node = self.repo.upsert_node(
                node_id=node_id,
                display_name=display_name,
                platform=platform,
                engines=engines,
                engine_models=engine_models,
                workspace_roots=workspace_roots,
                status=NodeStatus.ONLINE.value,
            )
            if isinstance(payload.get("active_turns"), list):
                reconciled_events = self._reconcile_node_active_turns_locked(
                    node_id, payload["active_turns"], new_conn_id=conn_id
                )
            else:
                # 兼容未上报 active_turns 的精简握手：仅迁移已完成派发的既有活跃回合，保留在途派发的旧连接归属以供 start_turn 拦截
                for active in self.repo.list_active_turns_for_node(node_id):
                    tid = active["turn_id"]
                    inflight_info = self._inflight_dispatches.get(tid)
                    inflight_conn = inflight_info.get("target_conn_id") if inflight_info else None
                    if inflight_conn is None or inflight_conn == conn_id:
                        self._turn_conn_owners[tid] = conn_id
            # 仅在对账完成后才注册新连接为可派发状态，防止新回合被握手快照误判为孤儿回合
            self._daemons[node_id] = (conn_id, send_fn)
            self._daemon_capabilities[node_id] = caps

        for bot_id, ev in reconciled_events:
            self._broadcast_clients({"type": "bot.event", "bot_id": bot_id, "event": ev}, bot_id_filter=bot_id)
        if reconciled_events:
            self._broadcast_clients({"type": "bots.updated", "bots": self.repo.list_bots()})
        self._broadcast_clients({"type": "nodes.updated", "nodes": self.repo.list_nodes()})
        logger.info(f"PC 节点上线: {node_id} ({platform}, engines={engines})")
        return node

    @staticmethod
    def _sanitize_engine_models(raw: Any) -> Dict[str, List[Dict[str, Any]]]:
        if not isinstance(raw, dict):
            return {}
        cleaned: Dict[str, List[Dict[str, Any]]] = {}
        for eng, items in raw.items():
            eng_name = str(eng or "").strip().lower()
            if eng_name not in SUPPORTED_ENGINES or not isinstance(items, list):
                continue
            out: List[Dict[str, Any]] = []
            seen: set[str] = set()
            for item in items[:50]:
                if isinstance(item, str):
                    mid = item.strip()
                    mname = mid
                    is_def = False
                    efforts: List[str] = []
                elif isinstance(item, dict):
                    mid = str(item.get("id") or item.get("slug") or "").strip()
                    mname = str(item.get("name") or item.get("display_name") or mid).strip()[:120]
                    is_def = bool(item.get("is_default"))
                    raw_effs = item.get("reasoning_efforts")
                    efforts = [
                        str(e).strip().lower()
                        for e in (raw_effs if isinstance(raw_effs, list) else [])
                        if str(e).strip().lower() in REASONING_EFFORTS and str(e).strip()
                    ]
                else:
                    continue
                if not mid or mid in seen or not is_valid_model_name(mid):
                    continue
                seen.add(mid)
                entry: Dict[str, Any] = {"id": mid, "name": mname or mid, "is_default": is_def}
                if efforts:
                    entry["reasoning_efforts"] = efforts
                out.append(entry)
            cleaned[eng_name] = out
        return cleaned

    def _reconcile_node_active_turns_locked(
        self,
        node_id: str,
        reported_active_turns: List[Any],
        *,
        new_conn_id: Optional[str] = None,
        min_age_ms: int = 0,
        err_msg: str = "守护进程已重启，原回合已中断",
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """调用方需已持有 self._lock：对账该节点孤儿活跃回合，返回待锁外广播的事件列表。

        min_age_ms > 0 时仅收尾启动已超过该时长的回合（心跳对账用，避免误杀刚派发的回合）。
        """
        reported_ids = {str(t) for t in reported_active_turns if t}
        reconciled_events: List[Tuple[str, Dict[str, Any]]] = []
        for active in self.repo.list_active_turns_for_node(node_id):
            bot_id = active["bot_id"]
            turn_id = active["turn_id"]
            if min_age_ms > 0 and now_ms() - int(active.get("started_at") or 0) < min_age_ms:
                continue
            inflight_info = self._inflight_dispatches.get(turn_id)
            if turn_id in reported_ids:
                if new_conn_id:
                    self._turn_conn_owners[turn_id] = new_conn_id
                if inflight_info is not None:
                    inflight_info["daemon_confirmed"] = True
                    inflight_info["reconciled_aborted"] = False
                continue
            # 显式识别正在向当前同一连接派发中的回合（握手快照生成时尚未派发，不应误判为孤儿）
            if new_conn_id and inflight_info is not None and inflight_info.get("target_conn_id") == new_conn_id:
                continue
            if inflight_info is not None:
                inflight_info["reconciled_aborted"] = True
            self._turn_conn_owners.pop(turn_id, None)
            self._authorized_commits.pop(turn_id, None)
            self.repo.finish_turn(turn_id, status=TurnStatus.FAILED.value, error_message=err_msg)
            self.repo.expire_pending_approvals(bot_id=bot_id)
            ev = self.repo.append_event(
                bot_id=bot_id,
                turn_id=turn_id,
                event_type=EventType.TURN_STATUS.value,
                payload={
                    "status": TurnStatus.FAILED.value,
                    "error": err_msg,
                    "native_session_id": active.get("native_session_id"),
                },
            )
            self.repo.set_bot_status(bot_id, BotStatus.ERROR.value, last_summary=err_msg)
            reconciled_events.append((bot_id, ev))
            logger.warning(f"节点 {node_id} 重连对账：已自动收尾孤儿回合 bot={bot_id} turn={turn_id}")
        return reconciled_events

    def _reconcile_node_active_turns(self, node_id: str, reported_active_turns: List[Any]) -> None:
        """Daemon 重连上线时对账活跃回合：若守护进程已重启，自动收尾孤儿 running 回合，避免 Bot 永久卡死。"""
        with self._lock:
            reconciled_events = self._reconcile_node_active_turns_locked(node_id, reported_active_turns)
        for bot_id, ev in reconciled_events:
            self._broadcast_clients({"type": "bot.event", "bot_id": bot_id, "event": ev}, bot_id_filter=bot_id)
        if reconciled_events:
            self._broadcast_clients({"type": "bots.updated", "bots": self.repo.list_bots()})

    def handle_daemon_disconnect(self, node_id: str, conn_id: str) -> None:
        removed = False
        with self._lock:
            entry = self._daemons.get(node_id)
            if entry and entry[0] == conn_id:
                self._daemons.pop(node_id, None)
                self._daemon_capabilities.pop(node_id, None)
                removed = True
            for tid, aconn in list(self._authorized_commits.items()):
                if aconn == conn_id:
                    self._authorized_commits.pop(tid, None)
        if removed:
            self.repo.mark_node_offline(node_id)
            expired_cnt = self.repo.expire_pending_approvals(node_id=node_id)
            if expired_cnt:
                logger.info(f"节点 {node_id} 断开，已自动失效 {expired_cnt} 条挂起审批单")
            self._broadcast_clients({"type": "nodes.updated", "nodes": self.repo.list_nodes()})
            logger.info(f"PC 节点下线: {node_id}")

    def _is_active_daemon_conn(self, node_id: str, conn_id: Optional[str]) -> bool:
        with self._lock:
            entry = self._daemons.get(node_id)
        if not entry:
            return False
        if conn_id is not None and entry[0] != conn_id:
            return False
        return True

    def _validate_daemon_turn_ownership(
        self,
        *,
        sender_node_id: Optional[str],
        conn_id: Optional[str],
        bot_id: str,
        turn_id: str,
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """强校验：发送连接仍活跃 + Bot 存在且归属该节点 + Turn 存在且未终结。"""
        if not bot_id or not turn_id or not sender_node_id:
            logger.warning(f"拒绝缺少归属字段的 Daemon 回合消息: node={sender_node_id} bot={bot_id} turn={turn_id}")
            return None
        if not self._is_active_daemon_conn(sender_node_id, conn_id):
            logger.warning(f"拒绝来自旧/非活跃连接的 Daemon 消息: node={sender_node_id} conn={conn_id}")
            return None
        if conn_id is not None:
            with self._lock:
                owner_conn = self._turn_conn_owners.get(turn_id)
            if owner_conn is not None and owner_conn != conn_id:
                logger.warning(
                    f"拒绝非回合归属连接的消息: node={sender_node_id} sender_conn={conn_id} owner_conn={owner_conn} turn={turn_id}"
                )
                return None
        bot = self.repo.get_bot(bot_id)
        if not bot:
            logger.info(f"忽略已删除 Bot 的迟到消息: bot={bot_id} turn={turn_id}")
            return None
        if bot["node_id"] != sender_node_id:
            logger.warning(f"拒绝跨节点越权消息: sender={sender_node_id} bot_owner={bot['node_id']} bot={bot_id}")
            return None
        turn = self.repo.get_turn(turn_id)
        if not turn or turn["bot_id"] != bot_id:
            logger.warning(f"拒绝不存在或不匹配的 Turn 消息: bot={bot_id} turn={turn_id}")
            return None
        if turn["status"] not in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value):
            logger.info(f"忽略已终结 Turn ({turn['status']}) 的迟到消息: bot={bot_id} turn={turn_id}")
            return None
        return bot, turn

    def handle_daemon_heartbeat(self, node_id: str, payload: Dict[str, Any], conn_id: Optional[str] = None) -> None:
        if not self._is_active_daemon_conn(node_id, conn_id):
            return
        self.repo.touch_node_heartbeat(node_id)
        # 心跳对账：turn.finished 若在断线重连窗口中丢失（旧连接发送被吞），Hub 侧回合/Bot 会永久停留 running。
        # 仅当心跳显式上报 active_turns 时对账，且只处理启动超过 HEARTBEAT_RECONCILE_GRACE_MS 的回合。
        reported = payload.get("active_turns") if isinstance(payload, dict) else None
        if not isinstance(reported, list):
            return
        with self._lock:
            if not self._is_active_daemon_conn(node_id, conn_id):
                return
            events = self._reconcile_node_active_turns_locked(
                node_id,
                reported,
                new_conn_id=conn_id,
                min_age_ms=HEARTBEAT_RECONCILE_GRACE_MS,
                err_msg="守护进程未再上报该回合（连接中断期间收尾事件丢失），已自动收尾",
            )
        for bot_id, ev in events:
            self._broadcast_clients({"type": "bot.event", "bot_id": bot_id, "event": ev}, bot_id_filter=bot_id)
        if events:
            self._broadcast_clients({"type": "bots.updated", "bots": self.repo.list_bots()})

    def handle_daemon_turn_prepared(
        self,
        payload: Dict[str, Any],
        sender_node_id: Optional[str] = None,
        conn_id: Optional[str] = None,
    ) -> None:
        """收到 Daemon 登记好待执行回合的 turn.prepared 回执：已授权则下发 turn.commit，否则立即下发 turn.cancel。"""
        bot_id = str(payload.get("bot_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        if not bot_id or not turn_id or not sender_node_id or not conn_id:
            return
        action = ""
        with self._lock:
            if not self._is_active_daemon_conn(sender_node_id, conn_id):
                return
            inflight_info = self._inflight_dispatches.get(turn_id)
            if inflight_info is not None and inflight_info.get("target_conn_id") == conn_id:
                if inflight_info.get("reconciled_aborted"):
                    action = "cancel"
                elif inflight_info.get("sync_committing"):
                    return
                else:
                    # start_turn 尚未进入派发后临界区，标记已收到 prepared，由 start_turn 在锁外同步下发 turn.commit
                    inflight_info["daemon_prepared"] = True
                    return
            else:
                auth_conn = self._authorized_commits.pop(turn_id, None)
                cur_turn = self.repo.get_turn(turn_id)
                owner_conn = self._turn_conn_owners.get(turn_id)
                turn_active = bool(
                    cur_turn
                    and cur_turn.get("bot_id") == bot_id
                    and cur_turn["status"] in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)
                    and owner_conn == conn_id
                )
                if auth_conn == conn_id and turn_active:
                    action = "commit"
                elif not turn_active:
                    action = "cancel"

        if action == "commit":
            self._commit_prepared_turn_async(sender_node_id, bot_id, turn_id, conn_id)
        elif action == "cancel":
            self._send_to_daemon(
                sender_node_id,
                {"type": "turn.cancel", "bot_id": bot_id, "turn_id": turn_id},
                expected_conn_id=conn_id,
            )

    def _commit_prepared_turn_async(self, node_id: str, bot_id: str, turn_id: str, conn_id: str) -> None:
        """异步收到 turn.prepared 后下发显式授权 turn.commit；若失败或超时未知则安全收尾并广播告警。"""
        sent, used_fn, unknown = self._send_to_daemon_with_fn(
            node_id,
            {"type": "turn.commit", "bot_id": bot_id, "turn_id": turn_id},
            expected_conn_id=conn_id,
        )
        if sent:
            return
        cancel_attempted = False
        cancel_dispatched = False
        if used_fn is not None:
            cancel_attempted = True
            try:
                used_fn({"type": "turn.cancel", "bot_id": bot_id, "turn_id": turn_id})
                cancel_dispatched = True
            except Exception as cancel_exc:
                logger.warning(f"异步授权失败后发送补偿 turn.cancel 失败 (turn={turn_id}): {cancel_exc}")
        if unknown:
            cancel_desc = (
                "已尝试发送取消指令，尚未获守护进程确认"
                if cancel_dispatched
                else ("尝试发送取消指令失败" if cancel_attempted else "未能发送取消指令")
            )
            err_msg = f"下发执行授权等待超时，投递结果未知（{cancel_desc}），请先确认执行状态后再决定是否重试"
        else:
            err_msg = "下发执行授权 turn.commit 失败，原指令未执行，请重试"

        failed_ev: Optional[Dict[str, Any]] = None
        with self._lock:
            cur = self.repo.get_turn(turn_id)
            owner_conn = self._turn_conn_owners.get(turn_id)
            if cur and cur["status"] in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value) and owner_conn == conn_id:
                self._turn_conn_owners.pop(turn_id, None)
                self.repo.finish_turn(turn_id, TurnStatus.FAILED.value, error_message=err_msg[:200])
                self.repo.expire_pending_approvals(turn_id=turn_id)
                if not self.repo.get_active_turn_for_bot(bot_id):
                    self.repo.set_bot_status(bot_id, BotStatus.ERROR.value, last_summary=err_msg[:200])
                failed_ev = self.repo.append_event(
                    bot_id=bot_id,
                    turn_id=turn_id,
                    event_type=EventType.TURN_STATUS.value,
                    payload={"status": TurnStatus.FAILED.value, "error": err_msg, "delivery_unknown": unknown},
                )
        if failed_ev is not None:
            self._emit_bot_summary(bot_id)
            self._broadcast_clients({"type": "bot.event", "event": failed_ev}, bot_id_filter=bot_id)

    def handle_daemon_dir_list_result(
        self,
        payload: Dict[str, Any],
        sender_node_id: Optional[str] = None,
        conn_id: Optional[str] = None,
    ) -> None:
        req_id = str(payload.get("req_id") or "")
        with self._lock:
            waiter = self._dir_waiters.get(req_id)
        if not waiter:
            return
        ev, holder = waiter
        expected_node = holder.get("_expected_node_id")
        if sender_node_id and expected_node and sender_node_id != expected_node:
            logger.warning(f"拒绝跨节点 dir.list_result: sender={sender_node_id} expected={expected_node}")
            return
        if sender_node_id and not self._is_active_daemon_conn(sender_node_id, conn_id):
            return
        holder["entries"] = payload.get("entries") or []
        if payload.get("error"):
            holder["error"] = str(payload["error"])
        ev.set()

    def handle_daemon_attachment_upload_result(
        self,
        payload: Dict[str, Any],
        sender_node_id: Optional[str] = None,
        conn_id: Optional[str] = None,
    ) -> None:
        req_id = str(payload.get("req_id") or "")
        with self._lock:
            waiter = self._attachment_waiters.get(req_id)
        if not waiter:
            return
        ev, holder = waiter
        expected_node = holder.get("_expected_node_id")
        if sender_node_id and expected_node and sender_node_id != expected_node:
            logger.warning(f"拒绝跨节点 attachment.upload_result: sender={sender_node_id} expected={expected_node}")
            return
        if sender_node_id and not self._is_active_daemon_conn(sender_node_id, conn_id):
            return
        if payload.get("error"):
            holder["error"] = str(payload["error"])
        else:
            holder["path"] = str(payload.get("path") or "")
            holder["filename"] = str(payload.get("filename") or "")
            holder["mime_type"] = str(payload.get("mime_type") or "")
            holder["kind"] = str(payload.get("kind") or "")
            holder["size"] = int(payload.get("size") or 0)
        ev.set()

    MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024  # 15 MiB
    DOWNLOAD_TICKET_TTL_SEC = 300  # 5 分钟短效签名下载票据
    DOWNLOAD_CLEANUP_INTERVAL_SEC = 60.0
    MAX_CACHED_DOWNLOADS = 64
    _SAFE_DOWNLOAD_TICKET_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

    def _cleanup_stale_download_files(self) -> int:
        removed = 0
        try:
            for name in os.listdir(self._download_dir):
                if not (name.startswith("dl_") and name.endswith(".bin")):
                    continue
                fp = os.path.join(self._download_dir, name)
                try:
                    if os.path.isfile(fp) and not os.path.islink(fp):
                        os.unlink(fp)
                        removed += 1
                except OSError:
                    pass
        except OSError:
            pass
        return removed

    def _download_cleanup_loop(self) -> None:
        while not self._download_cleanup_stop.wait(timeout=self.DOWNLOAD_CLEANUP_INTERVAL_SEC):
            try:
                with self._lock:
                    self._prune_expired_downloads_locked()
            except Exception:
                pass

    def _prune_expired_downloads_locked(self) -> None:
        now = time.time()
        expired_ids = [
            dl_id
            for dl_id, info in self._download_tickets.items()
            if now > float(info.get("expires_at") or 0)
        ]
        for dl_id in expired_ids:
            info = self._download_tickets.pop(dl_id, None)
            if info and info.get("file_path"):
                try:
                    os.unlink(info["file_path"])
                except OSError:
                    pass
        if len(self._download_tickets) > self.MAX_CACHED_DOWNLOADS:
            ordered = sorted(
                self._download_tickets.items(),
                key=lambda kv: float(kv[1].get("expires_at") or 0),
            )
            for dl_id, info in ordered[: len(self._download_tickets) - self.MAX_CACHED_DOWNLOADS]:
                self._download_tickets.pop(dl_id, None)
                if info and info.get("file_path"):
                    try:
                        os.unlink(info["file_path"])
                    except OSError:
                        pass

    def handle_daemon_file_download_result(
        self,
        payload: Dict[str, Any],
        sender_node_id: Optional[str] = None,
        conn_id: Optional[str] = None,
    ) -> None:
        req_id = str(payload.get("req_id") or "")
        with self._lock:
            waiter = self._file_download_waiters.get(req_id)
        if not waiter:
            return
        ev, holder = waiter
        expected_node = holder.get("_expected_node_id")
        if sender_node_id and expected_node and sender_node_id != expected_node:
            logger.warning(f"拒绝跨节点 file.download_result: sender={sender_node_id} expected={expected_node}")
            return
        if sender_node_id and not self._is_active_daemon_conn(sender_node_id, conn_id):
            return
        with self._lock:
            if holder.get("_done"):
                return
            if payload.get("error"):
                holder["error"] = str(payload["error"])
                holder["_done"] = True
                ev.set()
                return
            try:
                chunk_index = int(payload.get("chunk_index", 0))
                total_chunks = int(payload.get("total_chunks", 1))
                declared_size = int(payload.get("size", -1))
                if total_chunks < 1 or total_chunks > 32 or not (0 <= chunk_index < total_chunks):
                    raise ValueError("非法分片序号")
                if declared_size < 0 or declared_size > self.MAX_DOWNLOAD_BYTES:
                    raise ValueError("非法文件大小声明")
                raw_chunk = base64.b64decode(str(payload.get("data_base64") or ""), validate=True)
            except Exception as e:
                holder["error"] = f"下载分片解码失败: {e}"
                holder["_done"] = True
                ev.set()
                return
            chunks = holder.setdefault("chunks", {})
            # 固定首片声明的总片数、文件大小与文件名，防止后续分片篡改元数据
            if "total_chunks" not in holder:
                holder["total_chunks"] = total_chunks
                holder["declared_size"] = declared_size
                holder["filename"] = str(payload.get("filename") or "download")
                holder["mime_type"] = str(payload.get("mime_type") or "application/octet-stream")
            else:
                if (
                    holder["total_chunks"] != total_chunks
                    or holder["declared_size"] != declared_size
                    or (payload.get("filename") and str(payload.get("filename")) != holder["filename"])
                    or (payload.get("mime_type") and str(payload.get("mime_type")) != holder["mime_type"])
                ):
                    holder["error"] = "下载分片元数据不一致"
                    holder["_done"] = True
                    ev.set()
                    return
            if chunk_index in chunks:
                if chunks[chunk_index] != raw_chunk:
                    holder["error"] = "收到内容冲突的重复分片"
                    holder["_done"] = True
                    ev.set()
                    return
            else:
                new_total = int(holder.get("_received_bytes", 0)) + len(raw_chunk)
                if new_total > self.MAX_DOWNLOAD_BYTES or new_total > holder["declared_size"]:
                    holder["error"] = "下载文件实际字节数超过声明大小或上限"
                    holder["_done"] = True
                    ev.set()
                    return
                chunks[chunk_index] = raw_chunk
                holder["_received_bytes"] = new_total
            if len(chunks) == holder["total_chunks"]:
                expected_keys = set(range(holder["total_chunks"]))
                if set(chunks.keys()) != expected_keys or holder.get("_received_bytes") != holder["declared_size"]:
                    holder["error"] = "文件分片序号不连续或实际字节数与声明不符"
                holder["_done"] = True
                ev.set()

    def request_bot_file_download(
        self,
        bot_id: str,
        *,
        path: str,
        timeout: float = 30.0,
    ) -> Tuple[bool, Dict[str, Any]]:
        bot = self.repo.get_bot(bot_id)
        if not bot:
            return False, {"error": f"Bot '{bot_id}' 不存在"}
        node_id = str(bot.get("node_id") or "")
        if not self.is_node_online(node_id):
            return False, {"error": f"节点 '{node_id}' 当前不在线"}
        clean_path = str(path or "").strip()
        if not clean_path:
            return False, {"error": "文件路径不能为空"}

        req_id = f"dlreq_{uuid.uuid4().hex[:10]}"
        ev = threading.Event()
        holder: Dict[str, Any] = {"_expected_node_id": node_id, "chunks": {}, "_received_bytes": 0}
        with self._lock:
            self._prune_expired_downloads_locked()
            self._file_download_waiters[req_id] = (ev, holder)
        try:
            sent = self._send_to_daemon(
                node_id,
                {
                    "type": "file.download_request",
                    "req_id": req_id,
                    "bot_id": bot_id,
                    "cwd": str(bot.get("cwd") or ""),
                    "path": clean_path,
                },
            )
            if not sent:
                return False, {"error": f"向节点 '{node_id}' 请求下载文件失败"}
            if not ev.wait(timeout=timeout):
                return False, {"error": "从 PC 节点拉取文件超时（请确认本机 Daemon 已更新并在线）"}
            if holder.get("error"):
                return False, {"error": holder["error"]}
            total_chunks = int(holder.get("total_chunks") or 0)
            chunks = holder.get("chunks") or {}
            if total_chunks < 1 or set(chunks.keys()) != set(range(total_chunks)):
                return False, {"error": "文件分片接收不完整"}
            raw_bytes = b"".join(chunks[i] for i in range(total_chunks))
            if "declared_size" in holder and len(raw_bytes) != int(holder["declared_size"]):
                return False, {"error": "文件实际字节数与声明大小不一致"}
            download_id = f"dl_{uuid.uuid4().hex[:12]}"
            ticket = secrets.token_urlsafe(32)
            os.makedirs(self._download_dir, exist_ok=True)
            file_path = os.path.join(self._download_dir, f"{download_id}.bin")
            fd = os.open(file_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_bytes)
            filename = os.path.basename(str(holder.get("filename") or "download")) or "download"
            mime_type = str(holder.get("mime_type") or "application/octet-stream")
            expires_at = time.time() + self.DOWNLOAD_TICKET_TTL_SEC
            with self._lock:
                self._download_tickets[download_id] = {
                    "download_id": download_id,
                    "bot_id": bot_id,
                    "file_path": file_path,
                    "filename": filename,
                    "mime_type": mime_type,
                    "size": len(raw_bytes),
                    "ticket": ticket,
                    "expires_at": expires_at,
                }
                self._prune_expired_downloads_locked()
            return True, {
                "download_id": download_id,
                "bot_id": bot_id,
                "filename": filename,
                "mime_type": mime_type,
                "size": len(raw_bytes),
                "expires_in_sec": self.DOWNLOAD_TICKET_TTL_SEC,
                "download_url": f"/agent/api/v1/pc-cli/downloads/{download_id}?ticket={ticket}",
            }
        finally:
            with self._lock:
                self._file_download_waiters.pop(req_id, None)

    def resolve_download_ticket(self, download_id: str, ticket: str) -> Tuple[bool, Dict[str, Any]]:
        dl_id = str(download_id or "").strip()
        tok = str(ticket or "").strip()
        if not dl_id or not tok:
            return False, {"error": "缺少下载票据"}
        if not self._SAFE_DOWNLOAD_TICKET_RE.match(tok):
            return False, {"error": "下载票据无效"}
        with self._lock:
            self._prune_expired_downloads_locked()
            entry = self._download_tickets.get(dl_id)
            if not entry:
                return False, {"error": "下载链接不存在或已过期"}
            expected_tok = str(entry.get("ticket") or "")
            if not hmac.compare_digest(expected_tok.encode("ascii"), tok.encode("ascii")):
                return False, {"error": "下载票据无效"}
            if not os.path.isfile(str(entry.get("file_path") or "")):
                self._download_tickets.pop(dl_id, None)
                return False, {"error": "临时文件已失效"}
            return True, dict(entry)

    def handle_job_observation(self, message: Dict[str, Any]) -> str:
        raw_bot = str(message.get("bot_id") or "")[:100]
        raw_node = str(message.get("node_id") or "")[:100]
        raw_job = str(message.get("job_id") or "")[:100]
        try:
            bot_id = observation_key(message.get("bot_id"))
            node_id = observation_key(message.get("node_id"))
            job_id = observation_key(message.get("job_id"))
            raw_event_id = message.get("event_id")
            event_id = observation_key(raw_event_id) if raw_event_id not in (None, "") else ""
            revision = message.get("revision")
            if type(revision) is not int or not 1 <= revision <= 2**53 - 1:
                logger.warning("拒绝无效任务观察修订号: bot_id=%s node_id=%s job_id=%s", raw_bot, raw_node, raw_job)
                return "invalid"
            snapshot = observation_snapshot(message.get("snapshot"))
        except (ValueError, TypeError):
            logger.warning("拒绝非法任务观察载荷: bot_id=%s node_id=%s job_id=%s", raw_bot, raw_node, raw_job)
            return "invalid"
        outcome, event = self.repo.record_job_observation(
            bot_id=bot_id,
            node_id=node_id,
            job_id=job_id,
            revision=revision,
            snapshot=snapshot,
            event_id=event_id,
        )
        if outcome == "not_owned":
            logger.warning("拒绝越权任务观察上报: bot_id=%s node_id=%s job_id=%s", bot_id, node_id, job_id)
        if event:
            self._broadcast_clients({"type": "bot.event", "event": event}, bot_id_filter=bot_id)
        return outcome

    def acknowledge_job_observation(self, message: Dict[str, Any]) -> Dict[str, Any]:
        outcome = self.handle_job_observation(message)
        ack: Dict[str, Any] = {"type": "job.ack", "outcome": outcome, "revision": message.get("revision")}
        if outcome in ("already_seen", "rebase_required"):
            ack["latest_revision"] = self.repo.get_job_revision(
                str(message.get("bot_id") or ""), str(message.get("job_id") or "")
            )
        return ack

    def handle_daemon_event(
        self,
        payload: Dict[str, Any],
        sender_node_id: Optional[str] = None,
        conn_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        bot_id = str(payload.get("bot_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        event_type = str(payload.get("event_type") or "")
        event_payload = payload.get("payload") or {}
        if not event_type:
            return None
        with self._lock:
            if not self._validate_daemon_turn_ownership(
                sender_node_id=sender_node_id,
                conn_id=conn_id,
                bot_id=bot_id,
                turn_id=turn_id,
            ):
                return None
            inflight_info = self._inflight_dispatches.get(turn_id)
            if inflight_info is not None:
                inflight_info["daemon_confirmed"] = True

        ev = self.repo.append_event(
            bot_id=bot_id,
            turn_id=turn_id,
            event_type=event_type,
            payload=event_payload,
        )
        # 提取可读进度摘要更新 Bot 卡片
        summary = self._extract_summary(event_type, event_payload)
        if summary is not None:
            self.repo.set_bot_status(bot_id, BotStatus.RUNNING.value, last_summary=summary)
            self._emit_bot_summary(bot_id)

        self._broadcast_clients({"type": "bot.event", "event": ev}, bot_id_filter=bot_id)
        return ev

    def handle_daemon_approval_request(
        self,
        payload: Dict[str, Any],
        sender_node_id: Optional[str] = None,
        conn_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        bot_id = str(payload.get("bot_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        approval_id = str(payload.get("approval_id") or "") or None
        tool_name = str(payload.get("tool_name") or "tool")
        summary = str(payload.get("summary") or f"请求执行 {tool_name}")
        raw_req = payload.get("raw_request") or {}
        with self._lock:
            if not self._validate_daemon_turn_ownership(
                sender_node_id=sender_node_id,
                conn_id=conn_id,
                bot_id=bot_id,
                turn_id=turn_id,
            ):
                return None
            inflight_info = self._inflight_dispatches.get(turn_id)
            if inflight_info is not None:
                inflight_info["daemon_confirmed"] = True

        appr = self.repo.create_approval(
            approval_id=approval_id,
            bot_id=bot_id,
            turn_id=turn_id,
            tool_name=tool_name,
            summary=summary,
            raw_request=raw_req,
            approval_type=ApprovalType.CLI_TOOL.value,
            requested_by="daemon",
        )
        ev = self.repo.append_event(
            bot_id=bot_id,
            turn_id=turn_id,
            event_type=EventType.APPROVAL_REQUEST.value,
            payload=appr,
        )
        self.repo.set_bot_status(bot_id, BotStatus.WAITING_APPROVAL.value, last_summary=f"等待审批: {summary}")
        self._emit_bot_summary(bot_id)
        self._broadcast_clients({"type": "bot.event", "event": ev}, bot_id_filter=bot_id)
        self._notify(f"PC CLI 待审批 ({bot_id})", summary, kind="approval", bot_id=bot_id)
        return appr

    def handle_daemon_approval_ack(
        self,
        payload: Dict[str, Any],
        sender_node_id: Optional[str] = None,
        conn_id: Optional[str] = None,
    ) -> None:
        approval_id = str(payload.get("approval_id") or "")
        bot_id = str(payload.get("bot_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        with self._lock:
            waiter = self._approval_ack_waiters.get(approval_id)
        if not waiter:
            return
        ev, holder = waiter
        if sender_node_id and holder.get("_expected_node_id") != sender_node_id:
            return
        if sender_node_id and not self._is_active_daemon_conn(sender_node_id, conn_id):
            return
        if holder.get("_expected_bot_id") and bot_id and holder["_expected_bot_id"] != bot_id:
            return
        if holder.get("_expected_turn_id") and turn_id and holder["_expected_turn_id"] != turn_id:
            return
        holder["accepted"] = bool(payload.get("accepted"))
        if payload.get("reason"):
            holder["reason"] = str(payload["reason"])
        ev.set()

    def handle_daemon_turn_finished(
        self,
        payload: Dict[str, Any],
        sender_node_id: Optional[str] = None,
        conn_id: Optional[str] = None,
    ) -> None:
        bot_id = str(payload.get("bot_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        status = str(payload.get("status") or TurnStatus.COMPLETED.value)
        native_session_id = payload.get("native_session_id")
        error_msg = payload.get("error")
        with self._lock:
            owned = self._validate_daemon_turn_ownership(
                sender_node_id=sender_node_id,
                conn_id=conn_id,
                bot_id=bot_id,
                turn_id=turn_id,
            )
            if not owned:
                return
            bot, _turn = owned
            inflight_info = self._inflight_dispatches.get(turn_id)
            if inflight_info is not None:
                inflight_info["daemon_confirmed"] = True
            self._turn_conn_owners.pop(turn_id, None)
            self._authorized_commits.pop(turn_id, None)
            self.repo.finish_turn(turn_id, status=status, error_message=error_msg)
            self.repo.expire_pending_approvals(turn_id=turn_id)
            bot_status = BotStatus.ERROR.value if status == TurnStatus.FAILED.value else BotStatus.IDLE.value
            summary = (
                f"失败: {error_msg}" if status == TurnStatus.FAILED.value and error_msg
                else ("已中止" if status == TurnStatus.CANCELLED.value else None)
            )
            self.repo.set_bot_status(
                bot_id,
                bot_status,
                last_summary=summary,
                native_session_id=str(native_session_id) if native_session_id else None,
                session_id=_turn.get("session_id"),
            )
        ev = self.repo.append_event(
            bot_id=bot_id,
            turn_id=turn_id,
            event_type=EventType.TURN_STATUS.value,
            payload={"status": status, "error": error_msg, "native_session_id": native_session_id},
            session_id=_turn.get("session_id"),
        )
        self._emit_bot_summary(bot_id)
        self._broadcast_clients({"type": "bot.event", "event": ev}, bot_id_filter=bot_id)
        if status == TurnStatus.FAILED.value:
            logger.warning(f"回合失败 node={sender_node_id} bot={bot_id} turn={turn_id}: {error_msg}")
        if status in (TurnStatus.COMPLETED.value, TurnStatus.FAILED.value):
            bname = bot["name"] if bot else bot_id
            latest = self.repo.get_bot(bot_id)
            self._notify(
                f"Bot [{bname}] {status}",
                error_msg or (latest["last_summary"] if latest else ""),
                kind="complete",
                bot_id=bot_id,
            )

    # ------------------------------------------------------------------
    # Public Business Operations (REST / Manager)
    # ------------------------------------------------------------------
    def list_nodes(self) -> List[Dict[str, Any]]:
        return self.repo.list_nodes()

    def list_node_dirs(
        self,
        node_id: str,
        path: str = "",
        timeout: float = 5.0,
        *,
        create_if_missing: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        if not self.is_node_online(node_id):
            return False, {"error": f"节点 '{node_id}' 当前不在线"}
        req_id = f"dir_{uuid.uuid4().hex[:10]}"
        ev = threading.Event()
        holder: Dict[str, Any] = {"_expected_node_id": node_id}
        with self._lock:
            self._dir_waiters[req_id] = (ev, holder)
        try:
            req_msg: Dict[str, Any] = {"type": "dir.list_request", "req_id": req_id, "path": path}
            if create_if_missing:
                req_msg["create_if_missing"] = True
            sent = self._send_to_daemon(node_id, req_msg)
            if not sent:
                return False, {"error": f"向节点 '{node_id}' 发送目录查询失败"}
            if not ev.wait(timeout=timeout):
                return False, {"error": "查询 PC 目录超时"}
            if holder.get("error"):
                return False, {"error": holder["error"]}
            return True, {"node_id": node_id, "path": path, "entries": holder.get("entries", [])}
        finally:
            with self._lock:
                self._dir_waiters.pop(req_id, None)

    ALLOWED_ATTACHMENT_MIMES: Dict[str, Tuple[str, str]] = {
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
    MAX_ATTACHMENT_BASE64_LEN = 3_600_000  # ~2.5 MiB binary, safely below 4 MiB WS frame limit

    def upload_bot_attachment(
        self,
        bot_id: str,
        *,
        filename: str,
        mime_type: str,
        data_base64: str,
        timeout: float = 15.0,
    ) -> Tuple[bool, Dict[str, Any]]:
        bot = self.repo.get_bot(bot_id)
        if not bot:
            return False, {"error": f"Bot '{bot_id}' 不存在"}
        node_id = str(bot.get("node_id") or "")
        if not self.is_node_online(node_id):
            return False, {"error": f"节点 '{node_id}' 当前不在线"}
        mime = str(mime_type or "").split(";", 1)[0].strip().lower()
        if mime not in self.ALLOWED_ATTACHMENT_MIMES:
            return False, {"error": f"不支持的附件类型: {mime or 'unknown'}"}
        b64 = str(data_base64 or "").strip()
        if not b64 or len(b64) > self.MAX_ATTACHMENT_BASE64_LEN:
            return False, {"error": "附件为空或超过大小限制（单文件最大 2.5 MB）"}
        req_id = f"att_{uuid.uuid4().hex[:10]}"
        ev = threading.Event()
        holder: Dict[str, Any] = {"_expected_node_id": node_id}
        with self._lock:
            self._attachment_waiters[req_id] = (ev, holder)
        try:
            req_msg: Dict[str, Any] = {
                "type": "attachment.upload_request",
                "req_id": req_id,
                "bot_id": bot_id,
                "cwd": str(bot.get("cwd") or ""),
                "filename": str(filename or "attachment")[:120],
                "mime_type": mime,
                "data_base64": b64,
            }
            sent = self._send_to_daemon(node_id, req_msg)
            if not sent:
                return False, {"error": f"向节点 '{node_id}' 发送附件失败"}
            if not ev.wait(timeout=timeout):
                return False, {"error": "上传附件到 PC 节点超时（请确认本机 Daemon 已更新并在线）"}
            if holder.get("error"):
                return False, {"error": holder["error"]}
            return True, {
                "bot_id": bot_id,
                "node_id": node_id,
                "path": holder.get("path", ""),
                "filename": holder.get("filename", ""),
                "mime_type": holder.get("mime_type", mime),
                "kind": holder.get("kind", self.ALLOWED_ATTACHMENT_MIMES[mime][0]),
                "size": holder.get("size", 0),
            }
        finally:
            with self._lock:
                self._attachment_waiters.pop(req_id, None)

    def create_bot(
        self,
        *,
        name: str,
        node_id: str,
        engine: str,
        cwd: str,
        approval_mode: str = "auto",
        execution_mode: str = "agent",
        reasoning_effort: str = "",
        model: Optional[str] = None,
        system_prompt: str = "",
        instruction_template: str = "",
        create_cwd_if_missing: bool = False,
        verify_cwd_on_online_node: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        name = (name or "").strip()
        node_id = (node_id or "").strip()
        engine = (engine or "").strip().lower()
        cwd = (cwd or "").strip()
        approval_mode = (approval_mode or "auto").strip().lower()
        execution_mode = (execution_mode or "agent").strip().lower()
        reasoning_effort = (reasoning_effort or "").strip().lower()

        if not name:
            return False, {"error": "Bot 名称不能为空"}
        if engine not in SUPPORTED_ENGINES:
            return False, {"error": f"不支持的引擎 '{engine}'，仅支持 {SUPPORTED_ENGINES}"}
        if approval_mode not in APPROVAL_MODES:
            return False, {"error": f"不支持的审批模式 '{approval_mode}'，仅支持 {APPROVAL_MODES}"}
        if execution_mode not in EXECUTION_MODES:
            return False, {"error": f"不支持的工作模式 '{execution_mode}'，仅支持 {EXECUTION_MODES}"}
        if reasoning_effort not in REASONING_EFFORTS:
            return False, {"error": f"不支持的思考深度 '{reasoning_effort}'，仅支持 {REASONING_EFFORTS}"}
        if not cwd:
            return False, {"error": "工作目录 cwd 不能为空"}
        clean_model = (model or "").strip() or None
        if not is_valid_model_name(clean_model):
            return False, {"error": f"无效的模型名 '{clean_model}'，仅允许字母、数字及 . _ : / -"}
        sp_ok, resolved_sp, sp_err = resolve_bot_system_prompt(system_prompt, instruction_template)
        if not sp_ok:
            return False, {"error": sp_err}

        node = self.repo.get_node(node_id)
        if not node:
            return False, {"error": f"节点 '{node_id}' 不存在，请先启动该 PC 的守护进程"}
        if engine not in (node.get("engines") or []):
            return False, {"error": f"节点 '{node_id}' 未检测到引擎 '{engine}' (可用: {node['engines']})"}
        roots = node.get("workspace_roots") or []
        if roots and not self._is_cwd_in_roots(cwd, roots, platform=str(node.get("platform") or "")):
            return False, {"error": f"工作目录 '{cwd}' 不在节点 '{node_id}' 允许的白名单根目录内: {roots}"}
        if (verify_cwd_on_online_node or create_cwd_if_missing) and self.is_node_online(node_id):
            dir_ok, dir_res = self.list_node_dirs(
                node_id=node_id,
                path=cwd,
                create_if_missing=create_cwd_if_missing,
            )
            if not dir_ok:
                reason = str(dir_res.get("error") or "目录不可访问")
                hint = "请点选已有目录，或勾选「目录不存在时自动创建」" if not create_cwd_if_missing else "请检查路径权限或白名单"
                return False, {"error": f"工作目录校验失败 ({reason})，{hint}"}

        bot = self.repo.create_bot(
            name=name,
            node_id=node_id,
            engine=engine,
            cwd=cwd,
            approval_mode=approval_mode,
            execution_mode=execution_mode,
            reasoning_effort=reasoning_effort,
            model=clean_model,
            system_prompt=resolved_sp,
        )
        self._emit_bot_summary(bot["bot_id"])
        return True, {"bot": bot}

    def list_bots(self, include_archived: bool = False) -> List[Dict[str, Any]]:
        return self.repo.list_bots(include_archived=include_archived)

    def update_bot(self, bot_id: str, **kwargs: Any) -> Tuple[bool, Dict[str, Any]]:
        if "approval_mode" in kwargs and kwargs["approval_mode"] is not None:
            if kwargs["approval_mode"] not in APPROVAL_MODES:
                return False, {"error": f"不支持的审批模式: {kwargs['approval_mode']}"}
        if "execution_mode" in kwargs and kwargs["execution_mode"] is not None:
            em = str(kwargs["execution_mode"]).strip().lower()
            if em not in EXECUTION_MODES:
                return False, {"error": f"不支持的工作模式: {kwargs['execution_mode']}"}
            kwargs["execution_mode"] = em
        if "reasoning_effort" in kwargs and kwargs["reasoning_effort"] is not None:
            re_val = str(kwargs["reasoning_effort"]).strip().lower()
            if re_val not in REASONING_EFFORTS:
                return False, {"error": f"不支持的思考深度: {kwargs['reasoning_effort']}"}
            kwargs["reasoning_effort"] = re_val
        if "model" in kwargs and kwargs["model"] is not None:
            clean_model = str(kwargs["model"]).strip()
            if not is_valid_model_name(clean_model):
                return False, {"error": f"无效的模型名: {clean_model}"}
            kwargs["model"] = clean_model
        raw_tpl = kwargs.pop("instruction_template", None)
        create_cwd_if_missing = bool(kwargs.pop("create_cwd_if_missing", False))
        verify_cwd_on_online_node = bool(kwargs.pop("verify_cwd_on_online_node", False))
        if raw_tpl is not None or kwargs.get("system_prompt") is not None:
            sp_ok, resolved_sp, sp_err = resolve_bot_system_prompt(kwargs.get("system_prompt"), raw_tpl)
            if not sp_ok:
                return False, {"error": sp_err}
            kwargs["system_prompt"] = resolved_sp
        new_cwd: Optional[str] = None
        if "cwd" in kwargs and kwargs["cwd"] is not None:
            new_cwd = str(kwargs["cwd"]).strip()
            if not new_cwd:
                return False, {"error": "工作目录 cwd 不能为空"}
            kwargs["cwd"] = new_cwd
            with self._lock:
                existing_bot = self.repo.get_bot(bot_id)
                if not existing_bot:
                    return False, {"error": f"Bot '{bot_id}' 不存在"}
                if self.repo.get_active_turn_for_bot(bot_id):
                    return False, {"error": "当前回合运行中，请待结束或中止后再修改会话或工作目录"}
            node = self.repo.get_node(existing_bot["node_id"])
            roots = (node.get("workspace_roots") or []) if node else []
            if roots and not self._is_cwd_in_roots(new_cwd, roots, platform=str((node or {}).get("platform") or "")):
                return False, {"error": f"工作目录 '{new_cwd}' 不在节点 '{existing_bot['node_id']}' 允许的白名单根目录内: {roots}"}
            if (verify_cwd_on_online_node or create_cwd_if_missing) and self.is_node_online(existing_bot["node_id"]):
                dir_ok, dir_res = self.list_node_dirs(
                    node_id=existing_bot["node_id"],
                    path=new_cwd,
                    create_if_missing=create_cwd_if_missing,
                )
                if not dir_ok:
                    return False, {"error": f"工作目录校验失败 ({dir_res.get('error') or '目录不可访问'})"}
        with self._lock:
            if kwargs.get("reset_session") or new_cwd is not None:
                active = self.repo.get_active_turn_for_bot(bot_id)
                if active:
                    return False, {"error": "当前回合运行中，请待结束或中止后再修改会话或工作目录"}
            if new_cwd is not None:
                prev_bot = self.repo.get_bot(bot_id)
                if prev_bot and self._normalize_cwd_for_compare(prev_bot.get("cwd") or "", node_id=prev_bot.get("node_id")) != self._normalize_cwd_for_compare(new_cwd, node_id=prev_bot.get("node_id")):
                    # 工作目录变化后自动断开默认续接，避免新目录携带旧目录的 native_session_id
                    kwargs["reset_session"] = True
            bot = self.repo.update_bot(bot_id, **kwargs)
            if not bot:
                return False, {"error": f"Bot '{bot_id}' 不存在"}
        self._emit_bot_summary(bot_id)
        return True, {"bot": bot}

    def _normalize_cwd_for_compare(self, path_val: str, *, node_id: Optional[str] = None) -> str:
        raw = str(path_val or "").strip()
        if not raw:
            return ""
        node = self.repo.get_node(node_id) if node_id else None
        plat = str((node or {}).get("platform") or "").lower()
        is_win = plat.startswith("win") or (len(raw) >= 2 and raw[1] == ":") or ("\\" in raw)
        if is_win:
            norm = ntpath.normpath(raw.replace("/", "\\")).rstrip("\\").lower()
            return norm
        norm = posixpath.normpath(raw)
        return norm.rstrip("/") or "/"

    def delete_bot(self, bot_id: str) -> Tuple[bool, Dict[str, Any]]:
        bot = self.repo.get_bot(bot_id)
        if not bot:
            return False, {"error": f"Bot '{bot_id}' 不存在"}
        # 若有活跃回合，先尽力通知 Daemon 中止
        active = self.repo.get_active_turn_for_bot(bot_id)
        if active:
            with self._lock:
                owner_conn = self._turn_conn_owners.pop(active["turn_id"], None)
                self._authorized_commits.pop(active["turn_id"], None)
            if self.is_node_online(bot["node_id"]):
                self._send_to_daemon(
                    bot["node_id"],
                    {
                        "type": "turn.cancel",
                        "bot_id": bot_id,
                        "turn_id": active["turn_id"],
                    },
                    expected_conn_id=owner_conn,
                )
        self.repo.delete_bot(bot_id)
        self._broadcast_clients({"type": "bot.deleted", "bot_id": bot_id})
        return True, {"deleted": True, "bot_id": bot_id}

    def list_bot_sessions(
        self,
        bot_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[bool, Dict[str, Any]]:
        bot = self.repo.get_bot(bot_id)
        if not bot:
            return False, {"error": f"Bot '{bot_id}' 不存在"}
        safe_limit = max(1, min(int(limit or 50), 200))
        safe_offset = max(0, int(offset or 0))
        sessions = self.repo.list_sessions(bot_id, limit=safe_limit, offset=safe_offset)
        total = self.repo.count_sessions(bot_id)
        return True, {
            "bot_id": bot_id,
            "active_session_id": bot.get("active_session_id"),
            "sessions": sessions,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "has_more": (safe_offset + len(sessions)) < total,
        }

    def start_turn(
        self,
        bot_id: str,
        prompt: str,
        input_source: str = "text",
        session_id: Any = SESSION_UNSET,
    ) -> Tuple[bool, Dict[str, Any]]:
        prompt = (prompt or "").strip()
        if not prompt:
            return False, {"error": "指令内容 prompt 不能为空"}

        create_new_session = False
        explicit_session_id: Optional[str] = None
        if session_id is SESSION_UNSET:
            pass
        elif session_id is None:
            create_new_session = True
        elif isinstance(session_id, str):
            clean_sid = session_id.strip()
            if not clean_sid:
                return False, {"error": "session_id 不能为空字符串（新建会话请显式传 null）"}
            explicit_session_id = clean_sid
        else:
            return False, {"error": "session_id 必须为字符串或 null"}

        with self._lock:
            bot = self.repo.get_bot(bot_id)
            if not bot:
                return False, {"error": f"Bot '{bot_id}' 不存在"}
            daemon_entry = self._daemons.get(bot["node_id"])
            if not daemon_entry:
                return False, {"error": f"目标 PC 节点 '{bot['node_id']}' 当前不在线"}
            target_conn_id = daemon_entry[0]
            two_phase = "turn_two_phase" in self._daemon_capabilities.get(bot["node_id"], set())
            active = self.repo.get_active_turn_for_bot(bot_id)
            if active:
                return False, {"error": f"Bot 当前已有运行中的回合 ({active['turn_id']})，请等待完成或先中止"}

            target_native_session_id: Optional[str] = None
            if create_new_session:
                target_native_session_id = None
            elif explicit_session_id is not None:
                target_sess = self.repo.get_session(explicit_session_id)
                if not target_sess or target_sess["bot_id"] != bot_id:
                    return False, {"error": f"会话 '{explicit_session_id}' 不存在或不属于当前 Bot"}
                if target_sess.get("read_only"):
                    return False, {"error": "该历史记录为只读归档，请开启新会话继续对话"}
                sess_cwd = str(target_sess.get("cwd") or "").strip()
                if sess_cwd:
                    cur_cwd_norm = self._normalize_cwd_for_compare(bot.get("cwd") or "", node_id=bot.get("node_id"))
                    sess_cwd_norm = self._normalize_cwd_for_compare(sess_cwd, node_id=bot.get("node_id"))
                    if cur_cwd_norm != sess_cwd_norm:
                        return False, {
                            "error": f"无法恢复该历史会话：原会话目录 '{sess_cwd}' 与当前 Bot 目录 '{bot.get('cwd')}' 不一致，请切回原目录或开启新会话"
                        }
                target_native_session_id = target_sess.get("native_session_id")
            else:
                if bot.get("active_session_id"):
                    cur_sess = self.repo.get_session(bot["active_session_id"])
                    if cur_sess and cur_sess["bot_id"] == bot_id and not cur_sess.get("read_only"):
                        target_native_session_id = cur_sess.get("native_session_id")
                    else:
                        target_native_session_id = None
                else:
                    target_native_session_id = bot.get("native_session_id") or None

            try:
                turn, ev = self.repo.start_turn_atomic(
                    bot_id=bot_id,
                    prompt=prompt,
                    input_source=input_source,
                    summary=f"指令: {prompt[:80]}",
                    session_id=explicit_session_id,
                    create_new_session=create_new_session,
                )
            except ValueError as ve:
                return False, {"error": str(ve)}
            except Exception as e:
                return False, {"error": f"创建回合冲突（可能已有并发运行中的回合）: {e}"}
            turn_id = turn["turn_id"]
            self._turn_conn_owners[turn_id] = target_conn_id
            self._inflight_dispatches[turn_id] = {
                "target_conn_id": target_conn_id,
                "daemon_confirmed": False,
                "daemon_prepared": False,
                "reconciled_aborted": False,
            }

        sent = False
        delivery_unknown = False
        stage_sent_or_unknown = False
        used_send_fn: Optional[SendFunc] = None
        need_cancel_attempt = False
        marked_failed_here = False
        reconciled_aborted = False
        cur_turn: Optional[Dict[str, Any]] = None
        start_msg: Dict[str, Any] = {
            "type": "turn.start",
            "bot_id": bot_id,
            "turn_id": turn_id,
            "engine": bot["engine"],
            "cwd": bot["cwd"],
            "prompt": prompt,
            "native_session_id": target_native_session_id,
            "approval_mode": bot["approval_mode"],
            "execution_mode": bot.get("execution_mode") or "agent",
            "reasoning_effort": bot.get("reasoning_effort") or "",
            "model": bot.get("model"),
            "system_prompt": bot.get("system_prompt") or "",
        }
        if two_phase:
            start_msg["require_commit"] = True

        try:
            start_sent, used_send_fn, start_unknown = self._send_to_daemon_with_fn(
                bot["node_id"],
                start_msg,
                expected_conn_id=target_conn_id,
            )
            stage_sent_or_unknown = bool(start_sent or start_unknown)

            if not two_phase:
                sent = start_sent
                delivery_unknown = start_unknown
            else:
                # 两阶段节点：若 turn.start 发送失败/超时，Hub 绝不签发 turn.commit，守护进程必不启动 CLI（delivery_unknown=False）
                sent = start_sent
                delivery_unknown = False

            # 在同一临界区内原子判定 commit 归属：
            # - 若此时已收到 daemon_prepared，标记 sync_committing=True 并释放锁由本函数发送 turn.commit，随后再收尾；
            # - 若此时尚未收到 daemon_prepared，不释放锁直接弹出 _inflight_dispatches 并登记 _authorized_commits，
            #   彻底消除两次加锁之间 turn.prepared 到达导致的漏发窗口。
            need_sync_commit = False
            with self._lock:
                inflight_now = self._inflight_dispatches.get(turn_id) or {}
                cur_now = self.repo.get_turn(turn_id)
                if (
                    two_phase
                    and start_sent
                    and inflight_now.get("daemon_prepared")
                    and not inflight_now.get("reconciled_aborted")
                    and not inflight_now.get("daemon_confirmed")
                    and cur_now
                    and cur_now["status"] in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)
                    and self._turn_conn_owners.get(turn_id) == target_conn_id
                    and self._is_active_daemon_conn(bot["node_id"], target_conn_id)
                ):
                    need_sync_commit = True
                    inflight_now["sync_committing"] = True
                else:
                    inflight_info = self._inflight_dispatches.pop(turn_id, None) or {}
                    daemon_confirmed = bool(inflight_info.get("daemon_confirmed"))
                    daemon_prepared = bool(inflight_info.get("daemon_prepared"))
                    reconciled_aborted = bool(inflight_info.get("reconciled_aborted"))

                    cur_turn = cur_now
                    turn_still_active = bool(
                        cur_turn and cur_turn["status"] in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)
                    )
                    current_owner = self._turn_conn_owners.get(turn_id)
                    owner_conn_active = bool(
                        current_owner and self._is_active_daemon_conn(bot["node_id"], current_owner)
                    )

                    if reconciled_aborted:
                        dispatch_ok = False
                    elif daemon_confirmed:
                        dispatch_ok = (not turn_still_active) or owner_conn_active
                    else:
                        dispatch_ok = bool(sent and turn_still_active and owner_conn_active)

                    if dispatch_ok:
                        if two_phase and turn_still_active and not daemon_confirmed and current_owner:
                            self._authorized_commits[turn_id] = current_owner
                    else:
                        self._turn_conn_owners.pop(turn_id, None)
                        self._authorized_commits.pop(turn_id, None)
                        if turn_still_active:
                            self.repo.finish_turn(turn_id, TurnStatus.FAILED.value, error_message="派发失败")
                            self.repo.set_bot_status(bot_id, BotStatus.ERROR.value, last_summary="派发失败")
                            marked_failed_here = True
                        if (
                            (stage_sent_or_unknown or daemon_prepared)
                            and used_send_fn is not None
                            and (not daemon_confirmed or reconciled_aborted)
                        ):
                            need_cancel_attempt = True

            if need_sync_commit:
                commit_sent, commit_fn, commit_unknown = self._send_to_daemon_with_fn(
                    bot["node_id"],
                    {"type": "turn.commit", "bot_id": bot_id, "turn_id": turn_id},
                    expected_conn_id=target_conn_id,
                )
                sent = commit_sent
                delivery_unknown = commit_unknown
                if commit_fn is not None:
                    used_send_fn = commit_fn

                with self._lock:
                    inflight_info = self._inflight_dispatches.pop(turn_id, None) or {}
                    daemon_confirmed = bool(inflight_info.get("daemon_confirmed"))
                    reconciled_aborted = bool(inflight_info.get("reconciled_aborted"))

                    cur_turn = self.repo.get_turn(turn_id)
                    turn_still_active = bool(
                        cur_turn and cur_turn["status"] in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)
                    )
                    current_owner = self._turn_conn_owners.get(turn_id)
                    owner_conn_active = bool(
                        current_owner and self._is_active_daemon_conn(bot["node_id"], current_owner)
                    )

                    if reconciled_aborted:
                        dispatch_ok = False
                    elif daemon_confirmed:
                        dispatch_ok = (not turn_still_active) or owner_conn_active
                    else:
                        dispatch_ok = bool(sent and turn_still_active and owner_conn_active)

                    if not dispatch_ok:
                        self._turn_conn_owners.pop(turn_id, None)
                        self._authorized_commits.pop(turn_id, None)
                        if turn_still_active:
                            self.repo.finish_turn(turn_id, TurnStatus.FAILED.value, error_message="派发失败")
                            self.repo.set_bot_status(bot_id, BotStatus.ERROR.value, last_summary="派发失败")
                            marked_failed_here = True
                        if used_send_fn is not None and (not daemon_confirmed or reconciled_aborted):
                            need_cancel_attempt = True
        finally:
            with self._lock:
                self._inflight_dispatches.pop(turn_id, None)

        if not dispatch_ok:
            cancel_attempted = False
            cancel_dispatched = False
            if need_cancel_attempt and used_send_fn is not None:
                cancel_attempted = True
                try:
                    used_send_fn({"type": "turn.cancel", "bot_id": bot_id, "turn_id": turn_id})
                    cancel_dispatched = True
                except Exception as cancel_exc:
                    logger.warning(f"发送补偿 turn.cancel 失败 (turn={turn_id}): {cancel_exc}")
                    cancel_dispatched = False

            if delivery_unknown:
                if cancel_dispatched:
                    cancel_desc = "已尝试发送取消指令，尚未获守护进程确认"
                elif cancel_attempted:
                    cancel_desc = "尝试发送取消指令失败"
                else:
                    cancel_desc = "未能发送取消指令"
                if reconciled_aborted:
                    err_msg = f"派发超时且期间连接已重连，原指令投递结果未知（{cancel_desc}），请先确认执行状态后再决定是否重试"
                else:
                    err_msg = f"派发指令等待超时，投递结果未知（{cancel_desc}），请先确认执行状态后再决定是否重试"
            elif not sent and not reconciled_aborted:
                err_msg = "派发指令到 PC 节点失败"
            else:
                err_msg = "派发期间 PC 节点连接已切换或回合已中断，请重试"

            if marked_failed_here or delivery_unknown:
                with self._lock:
                    cur_after = self.repo.get_turn(turn_id)
                    if cur_after and cur_after["status"] == TurnStatus.FAILED.value:
                        self.repo.finish_turn(turn_id, TurnStatus.FAILED.value, error_message=err_msg[:200])
                        if not self.repo.get_active_turn_for_bot(bot_id):
                            self.repo.set_bot_status(bot_id, BotStatus.ERROR.value, last_summary=err_msg[:200])
                self._emit_bot_summary(bot_id)

            err_payload: Dict[str, Any] = {"error": err_msg}
            if delivery_unknown:
                err_payload["delivery_unknown"] = True
                err_payload["cancel_attempted"] = cancel_attempted
                err_payload["cancel_dispatched"] = cancel_dispatched
                err_payload["cancel_confirmed"] = False
            return False, err_payload

        self._emit_bot_summary(bot_id)
        self._broadcast_clients({"type": "bot.event", "event": ev}, bot_id_filter=bot_id)
        final_turn = cur_turn or turn
        session_obj = self.repo.get_session(final_turn.get("session_id") or "")
        return True, {
            "turn": final_turn,
            "event": ev,
            "session_id": final_turn.get("session_id"),
            "session": session_obj,
        }

    def cancel_turn(self, bot_id: str, expected_turn_id: Optional[str] = None) -> Tuple[bool, Dict[str, Any]]:
        bot = self.repo.get_bot(bot_id)
        if not bot:
            return False, {"error": f"Bot '{bot_id}' 不存在"}
        active = self.repo.get_active_turn_for_bot(bot_id)
        if not active:
            return False, {"error": "当前没有运行中的回合"}
        if expected_turn_id and active["turn_id"] != expected_turn_id:
            return False, {"error": f"目标回合 '{expected_turn_id}' 已结束，拒绝误中止新回合 ({active['turn_id']})"}
        self.repo.expire_pending_approvals(turn_id=active["turn_id"])
        with self._lock:
            owner_conn = self._turn_conn_owners.get(active["turn_id"])
            self._authorized_commits.pop(active["turn_id"], None)
        sent = self._send_to_daemon(
            bot["node_id"],
            {"type": "turn.cancel", "bot_id": bot_id, "turn_id": active["turn_id"]},
            expected_conn_id=owner_conn,
        )
        if not sent:
            with self._lock:
                self._turn_conn_owners.pop(active["turn_id"], None)
            self.repo.finish_turn(active["turn_id"], TurnStatus.CANCELLED.value, error_message="节点离线，本地强制标记中止")
            self.repo.set_bot_status(bot_id, BotStatus.IDLE.value, last_summary="已强制中止（未获 PC 确认）")
            self._emit_bot_summary(bot_id)
            return True, {
                "cancel_state": "hub_marked_cancelled",
                "cancel_requested": False,
                "delivered": False,
                "hub_marked_cancelled": True,
                "daemon_confirmed": False,
                "cancelled": True,
                "turn_id": active["turn_id"],
                "forced": True,
            }
        return True, {
            "cancel_state": "cancel_requested",
            "cancel_requested": True,
            "delivered": True,
            "hub_marked_cancelled": False,
            "daemon_confirmed": False,
            "cancelled": False,
            "turn_id": active["turn_id"],
            "forced": False,
        }

    def resolve_approval(
        self,
        approval_id: str,
        decision: str,
        input_source: str = "button",
    ) -> Tuple[bool, Dict[str, Any]]:
        if decision not in VALID_DECISIONS:
            return False, {"error": f"无效的审批决策 '{decision}'，仅支持 {VALID_DECISIONS}"}
        existing = self.repo.get_approval(approval_id)
        if not existing:
            return False, {"error": f"审批单 '{approval_id}' 不存在"}
        if existing["decision"] != ApprovalDecision.PENDING.value:
            return False, {"error": f"审批单 '{approval_id}' 已被处理 (状态: {existing['decision']})"}

        bot_id = existing["bot_id"]
        turn_id = existing.get("turn_id") or ""
        atype = existing["approval_type"]

        # cli_tool 审批必须校验 Bot 存在、回合仍活跃、且目标 PC 在线；否则直接失效拒绝
        if atype == ApprovalType.CLI_TOOL.value:
            bot = self.repo.get_bot(bot_id)
            turn = self.repo.get_turn(turn_id) if turn_id else None
            if (
                not bot
                or not turn
                or turn["status"] not in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)
                or not self.is_node_online(bot["node_id"])
            ):
                expired = self.repo.mark_approval_expired(approval_id)
                return False, {
                    "error": "目标 PC 不在线或回合已结束，审批单已失效",
                    "approval": expired,
                    "delivered": False,
                }

        # turn_cancel 审批必须校验绑定的原 turn_id 仍活跃，防止误中止同一 Bot 后续新回合
        if atype == ApprovalType.TURN_CANCEL.value:
            turn = self.repo.get_turn(turn_id) if turn_id else None
            if not turn or turn["bot_id"] != bot_id or turn["status"] not in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value):
                expired = self.repo.mark_approval_expired(approval_id)
                return False, {
                    "error": "原回合已结束，中止授权单已失效",
                    "approval": expired,
                    "executed": False,
                }

        ok, appr = self.repo.resolve_approval_cas(approval_id, decision, input_source=input_source)
        if not appr:
            return False, {"error": f"审批单 '{approval_id}' 不存在"}
        if not ok:
            return False, {"error": f"审批单 '{approval_id}' 已被处理 (状态: {appr['decision']})"}

        approved = decision in (ApprovalDecision.ALLOW_ONCE.value, ApprovalDecision.ALLOW_SESSION.value)

        if atype == ApprovalType.BOT_DELETE.value:
            if not approved:
                return True, {"approval": appr, "executed": False, "delivered": True}
            ok_del, del_res = self.delete_bot(bot_id)
            if not ok_del:
                return False, {"approval": appr, "executed": False, "error": del_res.get("error", "删除 Bot 失败")}
            return True, {"approval": appr, "executed": True, "delivered": True}

        if atype == ApprovalType.TURN_CANCEL.value:
            if not approved:
                return True, {"approval": appr, "executed": False, "delivered": False, "daemon_confirmed": False}
            ok_c, c_res = self.cancel_turn(bot_id, expected_turn_id=turn_id)
            if not ok_c:
                return False, {
                    "approval": appr,
                    "executed": False,
                    "delivered": False,
                    "daemon_confirmed": False,
                    "error": c_res.get("error", "中止回合失败"),
                }
            # 严格区分中止请求已发送 / Hub 本地强制结束 / Daemon 确认停止（此时均尚未收到 Daemon 终态）
            return True, {
                "approval": appr,
                "executed": False,
                **c_res,
            }

        # 默认 cli_tool：必须等待 Daemon 显式 turn.approval_ack 确认已命中挂起 Future
        bot = self.repo.get_bot(bot_id)
        if not bot:
            expired = self.repo.mark_approval_expired(approval_id)
            return False, {"error": "Bot 不存在，审批单已失效", "approval": expired, "delivered": False}

        ack_ev = threading.Event()
        ack_holder: Dict[str, Any] = {
            "_expected_node_id": bot["node_id"],
            "_expected_bot_id": bot_id,
            "_expected_turn_id": turn_id,
            "accepted": False,
        }
        with self._lock:
            self._approval_ack_waiters[approval_id] = (ack_ev, ack_holder)
        try:
            sent = self._send_to_daemon(
                bot["node_id"],
                {
                    "type": "turn.approval_decision",
                    "bot_id": bot_id,
                    "turn_id": turn_id,
                    "approval_id": approval_id,
                    "decision": decision,
                },
            )
            if not sent:
                expired = self.repo.mark_approval_expired(approval_id)
                return False, {
                    "error": "审批决策未能送达 PC 守护进程，审批单已失效",
                    "approval": expired,
                    "delivered": False,
                }
            acked = ack_ev.wait(timeout=3.0)
            if not acked or not ack_holder.get("accepted"):
                expired = self.repo.mark_approval_expired(approval_id)
                reason = ack_holder.get("reason") or ("等待引擎审批回执超时" if not acked else "引擎未接受审批")
                return False, {
                    "error": f"审批未被引擎确认接收 ({reason})，审批单已失效",
                    "approval": expired,
                    "delivered": False,
                }
        finally:
            with self._lock:
                self._approval_ack_waiters.pop(approval_id, None)

        # 收到真实回执后，在锁内二次校验回合仍活跃再置为 running，绝不覆盖并发终态
        with self._lock:
            latest_turn = self.repo.get_turn(turn_id) if turn_id else None
            turn_still_active = bool(
                latest_turn and latest_turn["status"] in (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)
            )
            ev = self.repo.append_event(
                bot_id=bot_id,
                turn_id=turn_id,
                event_type=EventType.APPROVAL_RESOLVED.value,
                payload={"approval_id": approval_id, "decision": decision, "input_source": input_source, "delivered": True},
            )
            if turn_still_active:
                self.repo.set_bot_status(bot_id, BotStatus.RUNNING.value, last_summary=f"守护进程已接收审批: {decision}")
        self._emit_bot_summary(bot_id)
        self._broadcast_clients({"type": "bot.event", "event": ev}, bot_id_filter=bot_id)
        return True, {"approval": appr, "delivered": True}

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _is_cwd_in_roots(cwd: str, roots: List[str], platform: str = "") -> bool:
        """按目标节点平台做规范化路径前缀校验，阻断越权目录与 `..` 穿越。"""
        is_win = platform == "win32" or (len(cwd) >= 2 and cwd[1] == ":")
        p_mod = ntpath if is_win else posixpath
        norm_cwd = p_mod.normpath(cwd)
        if ".." in norm_cwd.replace("\\", "/").split("/"):
            return False
        cmp_cwd = norm_cwd.lower() if is_win else norm_cwd
        for r in roots:
            norm_r = p_mod.normpath(r)
            cmp_r = norm_r.lower() if is_win else norm_r
            try:
                if p_mod.commonpath([cmp_cwd, cmp_r]) == cmp_r:
                    return True
            except ValueError:
                continue
        return False
    def _emit_bot_summary(self, bot_id: str) -> None:
        bots = self.repo.list_bots(include_archived=True)
        for b in bots:
            if b["bot_id"] == bot_id:
                self._broadcast_clients({"type": "bot.summary_updated", "bot": b})
                return

    @staticmethod
    def _extract_summary(event_type: str, payload: Dict[str, Any]) -> Optional[str]:
        if event_type == EventType.TOOL_START.value:
            name = payload.get("tool_name") or "tool"
            return f"执行工具: {name}"
        if event_type == EventType.ASSISTANT_MESSAGE.value:
            text = str(payload.get("text") or "").strip().replace("\n", " ")
            return text[:120] if text else None
        if event_type == EventType.ERROR.value:
            return f"错误: {str(payload.get('message') or '')[:100]}"
        return None

    def _notify(self, title: str, content: str, *, kind: str = "complete", bot_id: Optional[str] = None) -> None:
        if self.notifier:
            try:
                self.notifier(title, content, kind=kind, bot_id=bot_id)
            except TypeError:
                try:
                    self.notifier(title, content)
                except Exception as e:
                    logger.debug(f"发送提醒失败: {e}")
            except Exception as e:
                logger.debug(f"发送提醒失败: {e}")
