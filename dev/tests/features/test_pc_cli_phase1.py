"""
PC CLI Phase 1 单元与端到端联调测试 (tests/test_pc_cli_phase1.py).
覆盖：
1. 插件默认关闭与显式启用/清理生命周期；
2. SQLite 仓储、单调 seq_id 增量事件与审批原子 CAS；
3. Codex / AGY 适配器命令构建与 JSONL 解析；
4. 真实 loopback WebSocket 端到端闭环（Hub + PcCliWsServer + PcCliDaemon + 手机客户端订阅）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

import pytest

from lite_agent.app.bootstrap import create_app
from lite_agent.features.pc_cli.contracts import ApprovalType, BotStatus, NodeStatus, TurnStatus
from lite_agent.features.pc_cli.daemon._ws_client import StdlibWsClient
from lite_agent.features.pc_cli.daemon.adapters.agy_adapter import AgyCliAdapter, parse_agy_json_line, unwrap_agy_event
from lite_agent.features.pc_cli.daemon.adapters.base import BaseCliAdapter, EventCallback, TurnResult
from lite_agent.features.pc_cli.daemon.adapters.codex_adapter import (
    CodexCliAdapter,
    extract_codex_tool_payload,
    parse_codex_json_line,
)
from lite_agent.features.pc_cli.daemon.config import DaemonConfig
from lite_agent.features.pc_cli.daemon.daemon import PcCliDaemon
from lite_agent.features.pc_cli.daemon.env_probe import build_spawn_argv, is_path_within_roots, list_safe_dirs
from lite_agent.features.pc_cli.hub import PcCliHub
from lite_agent.features.pc_cli.repository import PcCliRepository
from lite_agent.features.pc_cli.ws_server import PcCliWsServer


class _FakeCliAdapter(BaseCliAdapter):
    """用于端到端测试的可控假 CLI 引擎。"""

    def __init__(self, delay: float = 0.02):
        self.delay = delay
        self.cancelled_keys: List[tuple[str, str]] = []
        self._cancel_events: Dict[tuple[str, str], asyncio.Event] = {}

    async def run_turn(
        self,
        *,
        bot_id: str,
        turn_id: str,
        cwd: str,
        prompt: str,
        native_session_id: Optional[str],
        approval_mode: str,
        model: Optional[str],
        on_event: EventCallback,
        on_approval=None,
        execution_mode: str = "agent",
        reasoning_effort: str = "",
    ) -> TurnResult:
        key = (bot_id, turn_id)
        cancel_ev = asyncio.Event()
        self._cancel_events[key] = cancel_ev

        await on_event("thinking", {"text": f"分析任务: {prompt}"})
        await on_event("tool_start", {"tool_id": "t1", "tool_name": "command_execution", "command": "pytest -q"})

        if prompt == "WAIT_FOR_CANCEL":
            try:
                await asyncio.wait_for(cancel_ev.wait(), timeout=5.0)
                return TurnResult(status="cancelled", native_session_id=native_session_id or "sess_fake_1")
            except asyncio.TimeoutError:
                return TurnResult(status="failed", error="cancel timeout")

        await asyncio.sleep(self.delay)
        await on_event("tool_end", {"tool_id": "t1", "tool_name": "command_execution", "output": "3 passed", "is_error": False})
        await on_event("assistant_message", {"text": f"已完成: {prompt}"})
        return TurnResult(
            status="completed",
            native_session_id=native_session_id or "sess_fake_1",
            final_text=f"已完成: {prompt}",
        )

    async def cancel_turn(self, bot_id: str, turn_id: str) -> None:
        key = (bot_id, turn_id)
        self.cancelled_keys.append(key)
        ev = self._cancel_events.get(key)
        if ev:
            ev.set()


def test_plugin_disabled_by_default():
    app = create_app(mode="full", config={})
    try:
        app.plugin_loader.load_plugin_by_entry("lite_agent.features.pc_cli", plugin_name="pc_cli")
        matched = app.route_registry.match("GET", "/api/v1/pc-cli/nodes") if hasattr(app.route_registry, "match") else None
        assert matched is None
    finally:
        app.shutdown()


def test_plugin_enabled_and_cleanup():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "pc_cli.db")
        app = create_app(
            mode="full",
            config={
                "pc_cli": {
                    "enabled": True,
                    "db_path": db_path,
                    "ws_host": "127.0.0.1",
                    "ws_port": 0,
                    "daemon_token": "test_daemon_tok",
                    "client_token": "test_client_tok",
                }
            },
        )
        try:
            app.plugin_loader.load_plugin_by_entry("lite_agent.features.pc_cli", plugin_name="pc_cli")
            assert "lite_agent.features.pc_cli" in app.loaded_plugins
            if hasattr(app.route_registry, "match"):
                assert app.route_registry.match("GET", "/api/v1/pc-cli/nodes") is not None
                assert app.route_registry.match("POST", "/api/v1/pc-cli/bots") is not None
        finally:
            app.shutdown()


def test_repository_events_and_approval_cas():
    repo = PcCliRepository(":memory:")
    try:
        repo.upsert_node("mac1", "Mac Studio", "darwin", ["codex", "agy"], ["/Users/dev"])
        bot = repo.create_bot(name="demo", node_id="mac1", engine="codex", cwd="/Users/dev/proj")
        ev1 = repo.append_event(bot_id=bot["bot_id"], turn_id="t1", event_type="user_message", payload={"text": "hi"})
        ev2 = repo.append_event(bot_id=bot["bot_id"], turn_id="t1", event_type="assistant_message", payload={"text": "ok"})
        assert ev2["seq_id"] > ev1["seq_id"]

        inc = repo.list_events(bot["bot_id"], after_seq=ev1["seq_id"])
        assert len(inc) == 1
        assert inc[0]["seq_id"] == ev2["seq_id"]

        appr = repo.create_approval(
            bot_id=bot["bot_id"],
            tool_name="delete_bot",
            summary="删除 demo",
            approval_type=ApprovalType.BOT_DELETE.value,
            requested_by="llm_manager",
        )
        ok1, res1 = repo.resolve_approval_cas(appr["approval_id"], "allow_once")
        ok2, res2 = repo.resolve_approval_cas(appr["approval_id"], "deny")
        assert ok1 is True and res1["decision"] == "allow_once"
        assert ok2 is False and res2["decision"] == "allow_once"
    finally:
        repo.close()


def test_codex_and_agy_parsers_and_args():
    codex = CodexCliAdapter(executable="codex", env={})
    c_new = codex.build_args(native_session_id=None, approval_mode="auto", model="o3")
    exec_idx = c_new.index("exec")
    assert c_new[exec_idx:exec_idx + 7] == [
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-c",
        'approval_policy="never"',
        "-c",
        'sandbox_mode="workspace-write"',
    ]
    assert "--full-auto" not in c_new
    assert c_new[-3:] == ["-m", "o3", "-"]
    c_res = codex.build_args(native_session_id="th_1", approval_mode="ask", model=None)
    res_idx = c_res.index("exec")
    assert c_res[res_idx:res_idx + 5] == ["exec", "resume", "--json", "--skip-git-repo-check", "--all"]
    assert c_res[-2:] == ["th_1", "-"]
    c_res_auto = codex.build_args(native_session_id="th_1", approval_mode="auto", model=None)
    assert 'approval_policy="never"' in c_res_auto and 'sandbox_mode="workspace-write"' in c_res_auto

    parsed = parse_codex_json_line('{"type":"thread.started","thread_id":"th_abc"}\n')
    assert parsed and parsed["thread_id"] == "th_abc"
    tool = extract_codex_tool_payload({"type": "command_execution", "id": "c1", "command": "ls", "exit_code": 0, "output": "a\nb"})
    assert tool and tool["tool_name"] == "command_execution" and tool["is_error"] is False
    assert extract_codex_tool_payload({"type": "error", "id": "item_0", "message": "deprecated config"}) is None

    agy = AgyCliAdapter(executable="agy", env={})
    conv_uuid = "12345678-1234-5678-1234-567812345678"
    agy_args = agy.build_args(cwd="/tmp/proj", native_session_id=conv_uuid, approval_mode="auto", model="gemini-pro")
    assert "--input-format" in agy_args and "text" in agy_args
    assert "--conversation" in agy_args and conv_uuid in agy_args
    assert "--add-dir" in agy_args and "/tmp/proj" in agy_args
    assert "--dangerously-skip-permissions" in agy_args and "--model" in agy_args
    assert parse_agy_json_line('{"conversation_id":"c1","text_delta":"hi"}')["text_delta"] == "hi"
    env_step = unwrap_agy_event({"event": "step_update", "step_update": {"text_delta": "hello", "step_index": 1}})
    assert env_step["text_delta"] == "hello"
    env_res = unwrap_agy_event({"event": "result", "result": {"finished_reason": "stop", "response": "done"}})
    assert env_res["response"] == "done"


def test_env_probe_path_safety():
    with tempfile.TemporaryDirectory() as tmp:
        sub = os.path.join(tmp, "proj_a")
        os.makedirs(sub)
        assert is_path_within_roots(sub, [tmp]) is True
        assert is_path_within_roots(os.path.dirname(tmp), [tmp]) is False

        ok, entries, err = list_safe_dirs(tmp, [tmp])
        assert ok is True and err == ""
        assert any(e["name"] == "proj_a" for e in entries)

        ok_bad, _, err_bad = list_safe_dirs(os.path.dirname(tmp), [tmp])
        assert ok_bad is False and "白名单" in err_bad


def test_end_to_end_ws_daemon_hub_and_client():
    """完整闭环：Hub + WS Server + Daemon (Fake Adapter) + Mobile WS Client。"""
    with tempfile.TemporaryDirectory() as tmp:
        proj_dir = os.path.join(tmp, "demo_repo")
        os.makedirs(proj_dir)

        repo = PcCliRepository(":memory:")
        hub = PcCliHub(repo=repo)
        ws_server = PcCliWsServer(
            hub=hub,
            host="127.0.0.1",
            port=0,
            daemon_token="secret_daemon_token",
            client_token="secret_client_token",
        )
        ws_server.start()

        async def _scenario():
            fake_codex = _FakeCliAdapter(delay=0.02)
            cfg = DaemonConfig(
                hub_ws_url=f"ws://127.0.0.1:{ws_server.bound_port}/ws/pc-cli/daemon",
                daemon_token="secret_daemon_token",
                node_id="win-test-1",
                display_name="Win Test PC",
                workspace_roots=[tmp],
                heartbeat_interval_sec=60.0,
            )
            daemon = PcCliDaemon(cfg, adapters={"codex": fake_codex, "agy": _FakeCliAdapter()})
            daemon_task = asyncio.create_task(daemon.run_once())

            # 等待节点上线
            for _ in range(50):
                if hub.is_node_online("win-test-1"):
                    break
                await asyncio.sleep(0.05)
            assert hub.is_node_online("win-test-1")

            # 目录安全查询（跨线程 RPC）
            ok_dir, dir_res = await asyncio.to_thread(hub.list_node_dirs, "win-test-1", tmp)
            assert ok_dir is True
            assert any(e["name"] == "demo_repo" for e in dir_res["entries"])

            # 创建 Bot
            ok_bot, bot_res = hub.create_bot(
                name="测试 Codex",
                node_id="win-test-1",
                engine="codex",
                cwd=proj_dir,
                approval_mode="auto",
            )
            assert ok_bot is True
            bot_id = bot_res["bot"]["bot_id"]

            # 手机端连接并首帧鉴权 + 订阅该 Bot
            client = await StdlibWsClient.connect(f"ws://127.0.0.1:{ws_server.bound_port}/ws/pc-cli/client")
            await client.send_json({"type": "auth", "token": "secret_client_token"})
            assert json.loads(await client.recv_text() or "{}")["type"] == "auth.ok"
            await client.send_json({"type": "subscribe", "bot_id": bot_id})
            assert json.loads(await client.recv_text() or "{}")["type"] == "subscribe.ok"

            # 下发回合
            ok_turn, turn_res = hub.start_turn(bot_id, "运行单测并汇报")
            assert ok_turn is True

            # 收集手机端收到的实时事件直到 turn_status completed
            received_types: List[str] = []
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(client.recv_text(), timeout=3.0)
                if not raw:
                    break
                msg = json.loads(raw)
                if msg.get("type") == "bot.event":
                    et = msg["event"]["event_type"]
                    received_types.append(et)
                    if et == "turn_status" and msg["event"]["payload"].get("status") == TurnStatus.COMPLETED.value:
                        break

            assert "thinking" in received_types
            assert "tool_start" in received_types
            assert "tool_end" in received_types
            assert "assistant_message" in received_types
            assert "turn_status" in received_types

            # 验证 native_session_id 已持久化供多轮续接
            bot_after = hub.repo.get_bot(bot_id)
            assert bot_after is not None
            assert bot_after["native_session_id"] == "sess_fake_1"
            assert bot_after["status"] == BotStatus.IDLE.value

            # 测试中止回合
            ok_t2, _ = hub.start_turn(bot_id, "WAIT_FOR_CANCEL")
            assert ok_t2 is True
            await asyncio.sleep(0.08)
            ok_c, _ = hub.cancel_turn(bot_id)
            assert ok_c is True
            for _ in range(40):
                b = hub.repo.get_bot(bot_id)
                if b and b["status"] == BotStatus.IDLE.value and len(fake_codex.cancelled_keys) == 1:
                    break
                await asyncio.sleep(0.05)
            assert len(fake_codex.cancelled_keys) == 1

            # 测试授权删除 Bot（bot_delete 审批单）
            del_appr = hub.repo.create_approval(
                bot_id=bot_id,
                tool_name="delete_bot",
                summary="AI 总管请求删除测试 Bot",
                approval_type=ApprovalType.BOT_DELETE.value,
                requested_by="llm_manager",
            )
            ok_res, res_data = hub.resolve_approval(del_appr["approval_id"], "allow_once")
            assert ok_res is True and res_data["executed"] is True
            assert hub.repo.get_bot(bot_id) is None

            await client.close()
            daemon.request_stop()
            await asyncio.wait_for(daemon_task, timeout=3.0)

        try:
            asyncio.run(_scenario())
        finally:
            ws_server.stop()
            hub.close()


def test_windows_cmd_fallback_rejected_and_model_validated():
    """复核点 1：无法拆包的 .cmd/.bat/.ps1 必须 fail-closed，且 model 参数拒绝 shell 元字符。"""
    with tempfile.TemporaryDirectory() as tmp:
        raw_cmd = os.path.join(tmp, "arbitrary.cmd")
        with open(raw_cmd, "w", encoding="utf-8") as f:
            f.write("@echo off\necho hi\n")
        with pytest.raises(ValueError, match="命令解释器"):
            build_spawn_argv(raw_cmd, ["--json"], env={}, platform="win32")

        ps1 = os.path.join(tmp, "script.ps1")
        with open(ps1, "w", encoding="utf-8") as f:
            f.write("Write-Host hi\n")
        with pytest.raises(ValueError, match="PowerShell"):
            build_spawn_argv(ps1, [], env={}, platform="win32")

    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        repo.upsert_node("win1", "Win", "win32", ["codex"], ["C:\\proj"])
        ok, res = hub.create_bot(name="bad", node_id="win1", engine="codex", cwd="C:\\proj", model="o3 & calc.exe")
        assert ok is False and "无效的模型名" in res["error"]
    finally:
        hub.close()


def test_daemon_ownership_and_late_event_rejected():
    """复核点 2 & 3：校验发送连接归属、跨节点隔离、已终结回合与已删除 Bot 迟到消息丢弃。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hub.handle_daemon_hello("conn_a1", lambda _: None, {"node_id": "node_a", "engines": ["codex"], "workspace_roots": ["/a"]})
        hub.handle_daemon_hello("conn_b1", lambda _: None, {"node_id": "node_b", "engines": ["codex"], "workspace_roots": ["/b"]})

        ok_bot, bot_res = hub.create_bot(name="botA", node_id="node_a", engine="codex", cwd="/a")
        assert ok_bot
        bot_id = bot_res["bot"]["bot_id"]

        ok_turn, turn_res = hub.start_turn(bot_id, "hello")
        assert ok_turn
        turn_id = turn_res["turn"]["turn_id"]

        # 1. 跨节点伪造事件必须被拒绝
        ev_spoof = hub.handle_daemon_event(
            {"bot_id": bot_id, "turn_id": turn_id, "event_type": "assistant_message", "payload": {"text": "hack"}},
            sender_node_id="node_b",
            conn_id="conn_b1",
        )
        assert ev_spoof is None

        # 2. 旧连接 conn_id 必须被拒绝
        ev_stale = hub.handle_daemon_event(
            {"bot_id": bot_id, "turn_id": turn_id, "event_type": "assistant_message", "payload": {"text": "old"}},
            sender_node_id="node_a",
            conn_id="conn_a_old",
        )
        assert ev_stale is None

        # 3. 合法归属连接完成回合后，迟到事件与二次 finished 必须被丢弃
        hub.handle_daemon_turn_finished(
            {"bot_id": bot_id, "turn_id": turn_id, "status": "completed", "native_session_id": "s1"},
            sender_node_id="node_a",
            conn_id="conn_a1",
        )
        events_before = hub.repo.list_events(bot_id)
        late_ev = hub.handle_daemon_event(
            {"bot_id": bot_id, "turn_id": turn_id, "event_type": "assistant_message", "payload": {"text": "late"}},
            sender_node_id="node_a",
            conn_id="conn_a1",
        )
        assert late_ev is None
        hub.handle_daemon_turn_finished(
            {"bot_id": bot_id, "turn_id": turn_id, "status": "failed", "error": "late_fail"},
            sender_node_id="node_a",
            conn_id="conn_a1",
        )
        assert hub.repo.get_bot(bot_id)["status"] == BotStatus.IDLE.value
        assert len(hub.repo.list_events(bot_id)) == len(events_before)

        # 4. 删除 Bot 后迟到消息不得写入孤立事件
        ok_t2, t2_res = hub.start_turn(bot_id, "second")
        assert ok_t2
        t2_id = t2_res["turn"]["turn_id"]
        hub.delete_bot(bot_id)
        hub.handle_daemon_turn_finished(
            {"bot_id": bot_id, "turn_id": t2_id, "status": "completed"},
            sender_node_id="node_a",
            conn_id="conn_a1",
        )
        assert hub.repo.list_events(bot_id) == []
    finally:
        hub.close()


def test_send_failure_rolls_back_turn_and_cancel_semantics():
    """复核点 3：WS 发送失败时 start_turn 立刻回滚，且在线中止返回 cancel_requested 语义。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        def _failing_send(_msg):
            raise ConnectionError("socket broken")

        hub.handle_daemon_hello("conn_broken", _failing_send, {"node_id": "n1", "engines": ["codex"], "workspace_roots": ["/p"]})
        ok_b, b_res = hub.create_bot(name="b1", node_id="n1", engine="codex", cwd="/p")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        ok_t, t_res = hub.start_turn(bot_id, "ping")
        assert ok_t is False and "失败" in t_res["error"]
        assert hub.repo.get_active_turn_for_bot(bot_id) is None

        # 替换为健康连接测试在线中止语义
        hub.handle_daemon_hello("conn_ok", lambda _: None, {"node_id": "n1", "engines": ["codex"], "workspace_roots": ["/p"]})
        ok_t2, _ = hub.start_turn(bot_id, "run")
        assert ok_t2 is True
        ok_c, c_res = hub.cancel_turn(bot_id)
        assert ok_c is True
        assert c_res["cancel_requested"] is True
        assert c_res["cancelled"] is False
    finally:
        hub.close()


def test_adapter_total_timeout_covers_post_stdout_hang():
    """复核点 4：子进程关闭 stdout 后仍挂起不退出时，总超时仍能强杀进程树并返回 failed。"""
    with tempfile.TemporaryDirectory() as tmp:
        # 使用真实 Python 子进程：关闭 stdout 后 sleep 30 秒
        class _HangingCodex(CodexCliAdapter):
            def build_args(self, **kwargs):
                return [sys.executable, "-c", "import sys, time; sys.stdout.close(); time.sleep(30)"]

        adapter = _HangingCodex(executable=sys.executable, env=dict(os.environ), inactivity_timeout_sec=10.0, turn_timeout_sec=0.6)

        async def _run():
            t0 = time.monotonic()
            res = await adapter.run_turn(
                bot_id="b_hang",
                turn_id="t_hang",
                cwd=tmp,
                prompt="hi",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
            elapsed = time.monotonic() - t0
            return res, elapsed

        res, elapsed = asyncio.run(_run())
        assert res.status == "failed"
        assert "超时" in (res.error or "")
        assert elapsed < 5.0


def test_ws_client_accepts_session_token_verifier():
    """Android App 注入的 UserSessionService sessionToken 应可直接通过 /ws/pc-cli/client 鉴权。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    ws_server = PcCliWsServer(
        hub=hub,
        host="127.0.0.1",
        port=0,
        daemon_token="dtok",
        client_token="static_ctok",
        client_token_verifier=lambda tok: tok == "valid_android_session_tok",
    )
    ws_server.start()
    try:
        async def _scenario():
            url = f"ws://127.0.0.1:{ws_server.bound_port}/ws/pc-cli/client"
            c_ok = await StdlibWsClient.connect(url)
            await c_ok.send_json({"type": "auth", "token": "valid_android_session_tok"})
            reply_ok = json.loads(await asyncio.wait_for(c_ok.recv_text(), timeout=3.0) or "{}")
            await c_ok.close()

            c_bad = await StdlibWsClient.connect(url)
            await c_bad.send_json({"type": "auth", "token": "wrong_tok"})
            reply_bad = json.loads(await asyncio.wait_for(c_bad.recv_text(), timeout=3.0) or "{}")
            await c_bad.close()
            return reply_ok, reply_bad

        r_ok, r_bad = asyncio.run(_scenario())
        assert r_ok == {"type": "auth.ok"}
        assert r_bad and r_bad.get("type") == "auth.error"
    finally:
        ws_server.stop()
        hub.close()


def test_heartbeat_reconciles_turn_whose_finish_was_lost():
    """turn.finished 在断线重连窗口丢失时，后续心跳不再上报该回合，Hub 应在宽限期后自动收尾，避免 Bot 永久 running。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hello = {"node_id": "mac-1", "engines": ["agy"], "workspace_roots": ["/Users/demo"], "active_turns": []}
        hub.handle_daemon_hello("conn_1", lambda _: None, hello)
        ok_b, b_res = hub.create_bot(name="mac-agy", node_id="mac-1", engine="agy", cwd="/Users/demo")
        assert ok_b is True
        bot_id = b_res["bot"]["bot_id"]
        ok_t, t_res = hub.start_turn(bot_id, "重启中枢")
        assert ok_t is True
        turn_id = t_res["turn"]["turn_id"]
        hub._inflight_dispatches.pop(turn_id, None)

        # 宽限期内：心跳未上报也不收尾
        hub.handle_daemon_heartbeat("mac-1", {"active_turns": []}, conn_id="conn_1")
        assert hub.repo.get_active_turn_for_bot(bot_id) is not None

        # 心跳仍上报该回合：不收尾
        with hub.repo._lock:
            hub.repo._conn.execute("UPDATE cli_turns SET started_at = started_at - 120000 WHERE turn_id = ?", (turn_id,))
            hub.repo._conn.commit()
        hub.handle_daemon_heartbeat("mac-1", {"active_turns": [turn_id]}, conn_id="conn_1")
        assert hub.repo.get_active_turn_for_bot(bot_id) is not None

        # 旧连接迟到心跳绝不得误杀或篡改新连接已接管的回合
        hub.handle_daemon_hello("conn_2", lambda _: None, {**hello, "active_turns": [turn_id]})
        hub.handle_daemon_heartbeat("mac-1", {"active_turns": []}, conn_id="conn_1")
        assert hub.repo.get_active_turn_for_bot(bot_id) is not None
        assert hub._turn_conn_owners.get(turn_id) == "conn_2"

        # 超过宽限且当前活跃连接不再上报：收尾并解锁 Bot
        hub.handle_daemon_heartbeat("mac-1", {"active_turns": []}, conn_id="conn_2")
        assert hub.repo.get_active_turn_for_bot(bot_id) is None
        assert hub.repo.get_turn(turn_id)["status"] == TurnStatus.FAILED.value
        assert hub.repo.get_bot(bot_id)["status"] == BotStatus.ERROR.value
    finally:
        hub.close()


def test_daemon_routes_turn_finished_to_reconnected_ws(tmp_path):
    """回合执行期间中枢重启重连后，Daemon 应通过新连接 _current_ws 发送 turn.finished，避免落入已断开的旧 ws。"""
    import asyncio
    from lite_agent.features.pc_cli.daemon.config import DaemonConfig
    from lite_agent.features.pc_cli.daemon.daemon import PcCliDaemon
    from lite_agent.features.pc_cli.daemon.adapters.base import TurnResult

    class _SlowAdapter:
        async def run_turn(self, **kwargs):
            await kwargs["on_event"]("assistant_delta", {"text": "ok"})
            return TurnResult(status="completed", native_session_id="sess_1")

        async def cancel_turn(self, bot_id: str, turn_id: str) -> None:
            pass

    class _FakeWs:
        def __init__(self, fail: bool = False):
            self.fail = fail
            self.sent = []

        async def send_json(self, payload):
            if self.fail:
                raise ConnectionError("broken old ws")
            self.sent.append(payload)

    cfg = DaemonConfig(
        hub_ws_url="ws://127.0.0.1:9/ws",
        daemon_token="tok",
        node_id="mac-1",
        display_name="Mac",
        workspace_roots=[str(tmp_path)],
    )
    daemon = PcCliDaemon(cfg, adapters={"agy": _SlowAdapter()})
    old_ws = _FakeWs(fail=True)
    new_ws = _FakeWs(fail=False)
    daemon._current_ws = new_ws
    try:
        asyncio.run(
            daemon._run_turn_task(
                old_ws,
                {
                    "bot_id": "b1",
                    "turn_id": "t1",
                    "engine": "agy",
                    "cwd": str(tmp_path),
                    "prompt": "deploy",
                },
            )
        )
        types = [m["type"] for m in new_ws.sent]
        assert types == ["turn.event", "turn.finished"]
        assert new_ws.sent[-1]["status"] == "completed"
    finally:
        daemon.close()


def test_approval_during_disconnect_fails_closed_immediately(tmp_path):
    """回归 P1：断线重连窗口产生的新审批请求必须立即 fail-closed 返回 deny，绝不可回退已关闭旧 ws 静默挂起 7200s。"""
    import asyncio
    from lite_agent.features.pc_cli.daemon._ws_client import StdlibWsClient
    from lite_agent.features.pc_cli.daemon.adapters.base import TurnResult
    from lite_agent.features.pc_cli.daemon.config import DaemonConfig
    from lite_agent.features.pc_cli.daemon.daemon import PcCliDaemon

    decisions: list[str] = []

    class _ApprovalAdapter:
        async def run_turn(self, **kwargs):
            dec = await kwargs["on_approval"]({"approval_id": "appr_disc_1", "tool_name": "run_command"})
            decisions.append(dec)
            return TurnResult(status="completed", native_session_id="sess_disc")

        async def cancel_turn(self, bot_id: str, turn_id: str) -> None:
            pass

    cfg = DaemonConfig(
        hub_ws_url="ws://127.0.0.1:9/ws",
        daemon_token="tok",
        node_id="mac-1",
        display_name="Mac",
        workspace_roots=[str(tmp_path)],
        turn_timeout_sec=7200.0,
    )
    daemon = PcCliDaemon(cfg, adapters={"agy": _ApprovalAdapter()})
    # 使用真实 StdlibWsClient 已关闭实例（send_frame 对 _closed=True 静默返回、不抛异常）
    closed_real_ws = StdlibWsClient(reader=None, writer=None)  # type: ignore[arg-type]
    closed_real_ws._closed = True
    # 场景 A：run_once 管理模式下已断线（_ws_managed=True, _current_ws=None）
    daemon._ws_managed = True
    daemon._current_ws = None
    try:
        asyncio.run(
            asyncio.wait_for(
                daemon._run_turn_task(
                    closed_real_ws,
                    {"bot_id": "b1", "turn_id": "t_disc_a", "engine": "agy", "cwd": str(tmp_path), "prompt": "p"},
                ),
                timeout=1.0,
            )
        )
        assert decisions == ["deny"]
        assert daemon._pending_approvals == {}

        # 场景 B：send_json 发送瞬间连接刚好断开（send_frame 静默返回但 _closed 变为 True 且 _current_ws 清空）
        decisions.clear()

        class _MidSendClosingWs:
            def __init__(self):
                self._closed = False

            async def send_json(self, payload):
                if payload.get("type") == "turn.approval_request":
                    self._closed = True
                    daemon._current_ws = None

        closing_ws = _MidSendClosingWs()
        daemon._current_ws = closing_ws  # type: ignore[assignment]
        asyncio.run(
            asyncio.wait_for(
                daemon._run_turn_task(
                    closed_real_ws,
                    {"bot_id": "b1", "turn_id": "t_disc_b", "engine": "agy", "cwd": str(tmp_path), "prompt": "p"},
                ),
                timeout=1.0,
            )
        )
        assert decisions == ["deny"]
        assert daemon._pending_approvals == {}
    finally:
        daemon.close()


def test_heartbeat_uses_single_node_join_without_full_bot_scan():
    """回归 P2：心跳与握手对账通过单次 JOIN 查询当前节点活跃回合，不执行全量 list_bots 扫描。"""
    from unittest.mock import patch

    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hello1 = {"node_id": "mac-1", "engines": ["agy"], "workspace_roots": ["/Users/demo"], "active_turns": []}
        hello2 = {"node_id": "win-1", "engines": ["agy"], "workspace_roots": ["C:\\demo"], "active_turns": []}
        hub.handle_daemon_hello("c_mac", lambda _: None, hello1)
        hub.handle_daemon_hello("c_win", lambda _: None, hello2)

        _, b1 = hub.create_bot(name="mac-active", node_id="mac-1", engine="agy", cwd="/Users/demo")
        _, b2 = hub.create_bot(name="mac-idle", node_id="mac-1", engine="agy", cwd="/Users/demo")
        _, b3 = hub.create_bot(name="win-active", node_id="win-1", engine="agy", cwd="C:\\demo")
        ok1, t1 = hub.start_turn(b1["bot"]["bot_id"], "task 1")
        ok3, t3 = hub.start_turn(b3["bot"]["bot_id"], "task 3")
        assert ok1 and ok3

        mac_active = repo.list_active_turns_for_node("mac-1")
        assert [r["turn_id"] for r in mac_active] == [t1["turn"]["turn_id"]]
        assert mac_active[0]["bot_id"] == b1["bot"]["bot_id"]
        assert b2["bot"]["bot_id"] not in {r["bot_id"] for r in mac_active}
        assert t3["turn"]["turn_id"] not in {r["turn_id"] for r in mac_active}

        with patch.object(repo, "list_bots", side_effect=AssertionError("heartbeat must not scan all bots")):
            hub.handle_daemon_heartbeat("mac-1", {"active_turns": [t1["turn"]["turn_id"]]}, conn_id="c_mac")

        plan_rows = repo._conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT t.turn_id, t.bot_id, t.status, t.started_at, b.native_session_id
            FROM cli_turns t
            JOIN cli_bots b ON b.bot_id = t.bot_id
            WHERE b.node_id = ?
              AND t.status IN ('queued', 'running')
            ORDER BY t.started_at DESC
            """,
            ("mac-1",),
        ).fetchall()
        plan_details = " | ".join(str(r[-1]) for r in plan_rows)
        assert "idx_cli_bots_node_bot" in plan_details, plan_details
        assert "SCAN b" not in plan_details and "SCAN cli_bots" not in plan_details, plan_details
    finally:
        hub.close()


def test_daemon_restart_reconciles_orphaned_turns():
    """Daemon 进程重启重连时 node.hello 携带空 active_turns，Hub 应自动收尾孤儿 running 回合，解锁 Bot。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hub.handle_daemon_hello(
            "conn_1",
            lambda _: None,
            {"node_id": "mac-1", "engines": ["agy"], "workspace_roots": ["/Users/demo"], "active_turns": []},
        )
        ok_b, b_res = hub.create_bot(name="mac-agy", node_id="mac-1", engine="agy", cwd="/Users/demo")
        assert ok_b is True
        bot_id = b_res["bot"]["bot_id"]

        ok_t, t_res = hub.start_turn(bot_id, "查看可用空间")
        assert ok_t is True
        turn_id = t_res["turn"]["turn_id"]

        # 模拟网络抖动但进程仍在跑：上报同一 turn_id，不应误杀
        hub.handle_daemon_hello(
            "conn_2",
            lambda _: None,
            {"node_id": "mac-1", "engines": ["agy"], "workspace_roots": ["/Users/demo"], "active_turns": [turn_id]},
        )
        assert hub.repo.get_active_turn_for_bot(bot_id)["turn_id"] == turn_id

        # 模拟 Daemon 进程重启：active_turns 为空，Hub 应自动收尾孤儿回合
        hub.handle_daemon_hello(
            "conn_3",
            lambda _: None,
            {"node_id": "mac-1", "engines": ["agy"], "workspace_roots": ["/Users/demo"], "active_turns": []},
        )
        assert hub.repo.get_active_turn_for_bot(bot_id) is None
        assert hub.repo.get_turn(turn_id)["status"] == TurnStatus.FAILED.value
        assert hub.repo.get_bot(bot_id)["status"] == BotStatus.ERROR.value

        # 解锁后应可立即下发新指令
        ok_t2, _ = hub.start_turn(bot_id, "重试查看空间")
        assert ok_t2 is True
    finally:
        hub.close()


def test_host_assembly_shares_user_session_service_with_pc_cli_ws():
    """复核 P1 #2：宿主装配 pc_cli 插件时，WS 必须与 REST 共享同一个基于配置路径的 UserSessionService，并用真实签发 Token 验通。"""
    from types import SimpleNamespace
    from lite_agent.services.user_session import UserSessionService

    with tempfile.TemporaryDirectory() as tmp:
        custom_session_db = os.path.join(tmp, "custom_auth.db")
        pc_cli_db = os.path.join(tmp, "pc_cli.db")
        fake_agent = SimpleNamespace(_config=None)  # 故意不传 _config，同时验证 plugins.py 配置投影生效
        app = create_app(
            mode="full",
            agent=fake_agent,
            config={
                "user_session_db": custom_session_db,
                "pc_cli": {
                    "enabled": True,
                    "db_path": pc_cli_db,
                    "ws_host": "127.0.0.1",
                    "ws_port": 0,
                    "daemon_token": "dtok_real",
                    "client_token": "static_ctok_real",
                },
            },
        )
        try:
            app.plugin_loader.load_plugin_by_entry("lite_agent.features.pc_cli", plugin_name="pc_cli")
            shared_svc = getattr(fake_agent, "user_session_service", None)
            ws_server = getattr(fake_agent, "pc_cli_ws_server", None)
            assert shared_svc is not None
            assert ws_server is not None
            assert os.path.abspath(shared_svc.db_path) == os.path.abspath(custom_session_db)

            # 模拟 REST 登录签发真实 session_token（写入同一自定义会话库）
            issued = UserSessionService(config={"user_session_db": custom_session_db}).create_session(
                username="tester",
                device_id="android-1",
                device_name="OnePlus",
            )
            real_token = issued["session_token"]

            async def _ws_auth(tok: str):
                url = f"ws://127.0.0.1:{ws_server.bound_port}/ws/pc-cli/client"
                cli = await StdlibWsClient.connect(url)
                await cli.send_json({"type": "auth", "token": tok})
                reply = json.loads(await asyncio.wait_for(cli.recv_text(), timeout=3.0) or "{}")
                await cli.close()
                return reply

            assert asyncio.run(_ws_auth(real_token)) == {"type": "auth.ok"}
            assert asyncio.run(_ws_auth("invalid_real_token")).get("type") == "auth.error"
        finally:
            app.shutdown()


def test_timeout_error_distinguishes_inactivity_turn_and_active_tool():
    """AGY/Codex 超时报错应区分静默超时与回合总超时，并携带当前运行工具/阶段上下文。"""
    from lite_agent.features.pc_cli.daemon.adapters.base import (
        format_duration_brief,
        format_turn_timeout_error,
    )

    assert format_duration_brief(1800) == "30m"
    assert format_duration_brief(1997.26) == "33m17s"
    assert format_duration_brief(7200) == "2h"
    assert format_duration_brief(0.6) == "0.6s"

    msg_inactivity = format_turn_timeout_error(
        "agy",
        kind="inactivity",
        limit_sec=1800,
        elapsed_sec=1997,
        active_tool="run_command",
    )
    assert "agy 静默超时已强制终止" in msg_inactivity
    assert "连续 30m 无新事件" in msg_inactivity
    assert "总耗时 33m17s" in msg_inactivity
    assert "当前运行工具: run_command" in msg_inactivity

    with tempfile.TemporaryDirectory() as tmp:
        # 1. AGY 静默超时：先发出 run_command ACTIVE 事件，然后沉默超过 inactivity_timeout_sec
        class _SilentToolAgy(AgyCliAdapter):
            def build_args(self, **kwargs):
                code = (
                    "import json, sys, time; "
                    "print(json.dumps({'event': 'step_update', 'step_update': "
                    "{'step_index': 1, 'tool_name': 'run_command', 'state': 'ACTIVE'}}), flush=True); "
                    "time.sleep(10)"
                )
                return [sys.executable, "-c", code]

        agy_inactivity = _SilentToolAgy(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=0.8,
            turn_timeout_sec=5.0,
        )
        res_inact = asyncio.run(
            agy_inactivity.run_turn(
                bot_id="b_inact",
                turn_id="t_inact",
                cwd=tmp,
                prompt="scan",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert res_inact.status == "failed"
        assert "静默超时已强制终止" in (res_inact.error or "")
        assert "当前运行工具: run_command" in (res_inact.error or "")

        # 2. AGY 回合总超时：持续输出事件不触发静默超时，但超过 turn_timeout_sec
        class _ChattySlowAgy(AgyCliAdapter):
            def build_args(self, **kwargs):
                code = (
                    "import json, sys, time\n"
                    "for i in range(50):\n"
                    "    print(json.dumps({'event': 'step_update', 'step_update': {'text_delta': 'x'}}), flush=True)\n"
                    "    time.sleep(0.1)\n"
                )
                return [sys.executable, "-c", code]

        agy_turn = _ChattySlowAgy(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=3.0,
            turn_timeout_sec=0.9,
        )
        res_turn = asyncio.run(
            agy_turn.run_turn(
                bot_id="b_turn",
                turn_id="t_turn",
                cwd=tmp,
                prompt="chatty",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert res_turn.status == "failed"
        assert "回合总超时已强制终止" in (res_turn.error or "")
        assert "最后事件: text_delta" in (res_turn.error or "")

        # 3. Codex 关闭 stdout 后卡在进程退出，命中 turn_timeout_sec 应指明“阶段: 等待进程退出”
        class _WaitExitCodex(CodexCliAdapter):
            def build_args(self, **kwargs):
                code = (
                    "import os, sys, time\n"
                    "sys.stdout.close()\n"
                    "try:\n"
                    "    os.close(1)\n"
                    "except OSError:\n"
                    "    pass\n"
                    "time.sleep(10)\n"
                )
                return [sys.executable, "-c", code]

        codex_wait = _WaitExitCodex(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=5.0,
            turn_timeout_sec=1.2,
        )
        res_wait = asyncio.run(
            codex_wait.run_turn(
                bot_id="b_wait",
                turn_id="t_wait",
                cwd=tmp,
                prompt="hi",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert res_wait.status == "failed"
        assert "回合总超时已强制终止" in (res_wait.error or "")
        assert "阶段: 等待进程退出" in (res_wait.error or "")


def test_rpc_timeout_distinguishes_turn_budget_and_inactivity():
    """AGY ACP 与 Codex app-server 应区分握手期耗尽回合总预算 vs 阶段超时，并支持静默超时。"""
    with tempfile.TemporaryDirectory() as tmp:
        # 1. AGY ACP：initialize 挂起，turn_timeout_sec=0.8 < 30s，必须报回合总超时并保留阶段 initialize
        class _HangingInitAcp(AgyCliAdapter):
            def build_acp_args(self, **kwargs):
                return [sys.executable, "-c", "import time; time.sleep(10)"]

        acp_budget = _HangingInitAcp(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=5.0,
            turn_timeout_sec=0.8,
            prefer_acp=True,
        )
        res_acp_budget = asyncio.run(
            acp_budget.run_turn(
                bot_id="b_acp_init",
                turn_id="t_acp_init",
                cwd=tmp,
                prompt="hi",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert res_acp_budget.status == "failed"
        assert "agy acp 回合总超时已强制终止" in (res_acp_budget.error or "")
        assert "阶段: initialize" in (res_acp_budget.error or "")
        assert "阶段超时" not in (res_acp_budget.error or "")

        # 2. AGY ACP：建连完成后 session/prompt 期间发出 tool_call(run_command) 后静默，应触发静默超时
        class _SilentToolAcp(AgyCliAdapter):
            def build_acp_args(self, **kwargs):
                code = (
                    "import json, sys, time\n"
                    "for line in sys.stdin:\n"
                    "    msg = json.loads(line)\n"
                    "    m = msg.get('method')\n"
                    "    mid = msg.get('id')\n"
                    "    if m == 'initialize':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
                    "    elif m == 'session/new':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': '11111111-1111-1111-1111-111111111111'}}), flush=True)\n"
                    "    elif m == 'session/prompt':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'tool_call', 'toolCallId': 'tc1', 'title': 'run_command'}}}), flush=True)\n"
                    "        time.sleep(10)\n"
                )
                return [sys.executable, "-c", code]

        acp_inact = _SilentToolAcp(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=0.8,
            turn_timeout_sec=6.0,
            prefer_acp=True,
        )
        res_acp_inact = asyncio.run(
            acp_inact.run_turn(
                bot_id="b_acp_inact",
                turn_id="t_acp_inact",
                cwd=tmp,
                prompt="scan",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert res_acp_inact.status == "failed"
        assert "agy acp 静默超时已强制终止" in (res_acp_inact.error or "")
        assert "当前运行工具: run_command" in (res_acp_inact.error or "")

        # 3. Codex app-server：initialize 挂起，turn_timeout_sec=0.8 < 30s，必须报回合总超时并保留阶段 initialize
        class _HangingInitCodexRpc(CodexCliAdapter):
            def build_app_server_args(self):
                return [sys.executable, "-c", "import time; time.sleep(10)"]

        codex_budget = _HangingInitCodexRpc(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=5.0,
            turn_timeout_sec=0.8,
            prefer_app_server=True,
        )
        res_codex_budget = asyncio.run(
            codex_budget.run_turn(
                bot_id="b_codex_init",
                turn_id="t_codex_init",
                cwd=tmp,
                prompt="hi",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert res_codex_budget.status == "failed"
        assert "codex app-server 回合总超时已强制终止" in (res_codex_budget.error or "")
        assert "阶段: initialize" in (res_codex_budget.error or "")
        assert "阶段超时" not in (res_codex_budget.error or "")

        # 4. Codex app-server：turn/start 后发出 item/started 通知再静默超过 inactivity_timeout_sec，应触发静默超时并记录最后事件
        class _SilentCodexRpc(CodexCliAdapter):
            def build_app_server_args(self):
                code = (
                    "import json, sys, time\n"
                    "for line in sys.stdin:\n"
                    "    msg = json.loads(line)\n"
                    "    m = msg.get('method')\n"
                    "    mid = msg.get('id')\n"
                    "    if m == 'initialize':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
                    "    elif m == 'thread/start':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'thread': {'id': 'th_1'}}}), flush=True)\n"
                    "    elif m == 'turn/start':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'turn': {'id': 'tr_1'}}}), flush=True)\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'method': 'item/started', 'params': {'item': {'id': 'i1'}}}), flush=True)\n"
                    "        time.sleep(10)\n"
                )
                return [sys.executable, "-c", code]

        codex_inact = _SilentCodexRpc(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=0.8,
            turn_timeout_sec=6.0,
            prefer_app_server=True,
        )
        res_codex_inact = asyncio.run(
            codex_inact.run_turn(
                bot_id="b_codex_inact",
                turn_id="t_codex_inact",
                cwd=tmp,
                prompt="hi",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert res_codex_inact.status == "failed"
        assert "codex app-server 静默超时已强制终止" in (res_codex_inact.error or "")
        assert "最后事件: item/started" in (res_codex_inact.error or "")


def test_rpc_timeout_edge_cases_forwarding_exit_phase_and_approval():
    """验证事件转发慢不误判静默、Codex提前退出/取消、单步RPC阶段超时、审批跨过静默期继续完成。"""
    with tempfile.TemporaryDirectory() as tmp:
        # 1. 事件转发阻塞 0.6s > inactivity_timeout_sec=0.25s，子进程每 40ms 持续输出，不应误报静默超时
        class _FastCodexSlowForward(CodexCliAdapter):
            def build_app_server_args(self, **_kwargs):
                code = (
                    "import json, sys, time\n"
                    "for line in sys.stdin:\n"
                    "    msg = json.loads(line)\n"
                    "    m = msg.get('method')\n"
                    "    mid = msg.get('id')\n"
                    "    if m == 'initialize':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
                    "    elif m == 'thread/start':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'thread': {'id': 'th_fwd'}}}), flush=True)\n"
                    "    elif m == 'turn/start':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'turn': {'id': 'tr_fwd'}}}), flush=True)\n"
                    "        for i in range(4):\n"
                    "            print(json.dumps({'jsonrpc': '2.0', 'method': 'item/agentMessage/delta', 'params': {'delta': f'{i}'}}), flush=True)\n"
                    "            time.sleep(0.04)\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}}), flush=True)\n"
                    "        break\n"
                )
                return [sys.executable, "-c", code]

        fwd_adapter = _FastCodexSlowForward(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=0.25,
            turn_timeout_sec=8.0,
            prefer_app_server=True,
        )
        first_blocked = False

        async def _slow_event(etype, _payload):
            nonlocal first_blocked
            if etype == "text_delta" and not first_blocked:
                first_blocked = True
                await asyncio.sleep(0.6)

        res_fwd = asyncio.run(
            fwd_adapter.run_turn(
                bot_id="b_fwd",
                turn_id="t_fwd",
                cwd=tmp,
                prompt="hi",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=_slow_event,
            )
        )
        assert res_fwd.status == "completed"
        assert res_fwd.final_text == "0123"

        # 2. Codex turn/start 后立即以退出码 17 退出，应立刻报提前退出而非等到静默超时
        class _CrashAfterStartCodex(CodexCliAdapter):
            def build_app_server_args(self, **_kwargs):
                code = (
                    "import json, sys\n"
                    "for line in sys.stdin:\n"
                    "    msg = json.loads(line)\n"
                    "    m = msg.get('method')\n"
                    "    mid = msg.get('id')\n"
                    "    if m == 'initialize':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
                    "    elif m == 'thread/start':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'thread': {'id': 'th_crash'}}}), flush=True)\n"
                    "    elif m == 'turn/start':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'turn': {'id': 'tr_crash'}}}), flush=True)\n"
                    "        sys.exit(17)\n"
                )
                return [sys.executable, "-c", code]

        crash_adapter = _CrashAfterStartCodex(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=5.0,
            turn_timeout_sec=10.0,
            prefer_app_server=True,
        )
        t0 = time.monotonic()
        res_crash = asyncio.run(
            crash_adapter.run_turn(
                bot_id="b_crash",
                turn_id="t_crash",
                cwd=tmp,
                prompt="hi",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert time.monotonic() - t0 < 3.0
        assert res_crash.status == "failed"
        assert "退出码 17" in (res_crash.error or "")
        assert "静默超时" not in (res_crash.error or "")

        # 3. Codex turn/start 后由用户主动 cancel_turn，进程被终止后应保留 cancelled 状态
        class _CancelableCodex(CodexCliAdapter):
            def build_app_server_args(self, **_kwargs):
                code = (
                    "import json, sys, time\n"
                    "for line in sys.stdin:\n"
                    "    msg = json.loads(line)\n"
                    "    m = msg.get('method')\n"
                    "    mid = msg.get('id')\n"
                    "    if m == 'initialize':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
                    "    elif m == 'thread/start':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'thread': {'id': 'th_can'}}}), flush=True)\n"
                    "    elif m == 'turn/start':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'turn': {'id': 'tr_can'}}}), flush=True)\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'method': 'item/agentMessage/delta', 'params': {'delta': 'started'}}), flush=True)\n"
                    "        time.sleep(10)\n"
                )
                return [sys.executable, "-c", code]

        cancel_adapter = _CancelableCodex(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=5.0,
            turn_timeout_sec=10.0,
            prefer_app_server=True,
        )

        async def _run_and_cancel():
            started = asyncio.Event()

            async def _on_ev(etype, _p):
                if etype == "text_delta":
                    started.set()

            task = asyncio.create_task(
                cancel_adapter.run_turn(
                    bot_id="b_can",
                    turn_id="t_can",
                    cwd=tmp,
                    prompt="hi",
                    native_session_id=None,
                    approval_mode="auto",
                    model=None,
                    on_event=_on_ev,
                )
            )
            await asyncio.wait_for(started.wait(), timeout=3.0)
            await cancel_adapter.cancel_turn("b_can", "t_can")
            return await task

        res_cancel = asyncio.run(_run_and_cancel())
        assert res_cancel.status == "cancelled"

        # 4. 真实触发单步 RPC 阶段超时（rpc_phase_timeout_sec=0.4 < turn_timeout_sec=5.0）
        class _HangingPhaseAcp(AgyCliAdapter):
            def build_acp_args(self, **_kwargs):
                return [sys.executable, "-c", "import time; time.sleep(10)"]

        phase_adapter = _HangingPhaseAcp(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=5.0,
            turn_timeout_sec=5.0,
            prefer_acp=True,
        )
        phase_adapter.rpc_phase_timeout_sec = 0.4
        res_phase = asyncio.run(
            phase_adapter.run_turn(
                bot_id="b_phase",
                turn_id="t_phase",
                cwd=tmp,
                prompt="hi",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
            )
        )
        assert res_phase.status == "failed"
        assert "agy acp 阶段超时已强制终止" in (res_phase.error or "")
        assert "阶段: initialize" in (res_phase.error or "")
        assert "超时阈值 0.4s" in (res_phase.error or "")

        # 5. 审批等待 0.6s 跨过 inactivity_timeout_sec=0.25s 后放行，回合正常完成
        class _ApprovalSlowAcp(AgyCliAdapter):
            def build_acp_args(self, **_kwargs):
                code = (
                    "import json, sys\n"
                    "prompt_id = None\n"
                    "for line in sys.stdin:\n"
                    "    msg = json.loads(line)\n"
                    "    m = msg.get('method')\n"
                    "    mid = msg.get('id')\n"
                    "    if m == 'initialize':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
                    "    elif m == 'session/new':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': '22222222-2222-2222-2222-222222222222'}}), flush=True)\n"
                    "    elif m == 'session/prompt':\n"
                    "        prompt_id = mid\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': 99, 'method': 'session/request_permission', 'params': {'toolCall': {'title': 'run_command'}, 'options': [{'kind': 'allow_once', 'optionId': 'ok'}]}}), flush=True)\n"
                    "    elif mid == 99 and prompt_id is not None:\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'text': 'approved_done'}}}}), flush=True)\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': prompt_id, 'result': {'stopReason': 'end_turn'}}), flush=True)\n"
                    "        break\n"
                )
                return [sys.executable, "-c", code]

        appr_adapter = _ApprovalSlowAcp(
            executable=sys.executable,
            env=dict(os.environ),
            inactivity_timeout_sec=0.25,
            turn_timeout_sec=8.0,
            prefer_acp=True,
        )

        async def _slow_approval(_req):
            await asyncio.sleep(0.6)
            return "allow_once"

        res_appr = asyncio.run(
            appr_adapter.run_turn(
                bot_id="b_appr",
                turn_id="t_appr",
                cwd=tmp,
                prompt="run",
                native_session_id=None,
                approval_mode="ask",
                model=None,
                on_event=lambda _t, _p: asyncio.sleep(0),
                on_approval=_slow_approval,
            )
        )
        assert res_appr.status == "completed"
        assert res_appr.final_text == "approved_done"


def test_bot_file_download_ticket_end_to_end_and_security(tmp_path):
    """验证 PC CLI 附件下载全链路：白名单沙箱、敏感凭据拦截、多分片回传、短效签名票据及 HTTP 响应头。"""
    import asyncio
    import base64
    import io
    import json
    import threading
    from urllib.parse import urlparse
    from lite_agent.features.pc_cli import routes
    from lite_agent.features.pc_cli.daemon.daemon import (
        _DOWNLOAD_CHUNK_RAW_BYTES,
        _read_safe_file,
    )
    from lite_agent.features.pc_cli.daemon.env_probe import close_pinned_roots, pin_workspace_roots

    ws_root = tmp_path / "workspace"
    ws_root.mkdir()
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret outside", encoding="utf-8")

    # 构造正常文件（含 >1MB 多分片文件）与多种敏感/越权路径
    report_md = ws_root / "长报告 2026.md"
    report_md.write_text("# 标题\n正文内容\n", encoding="utf-8")
    big_bin = ws_root / "bundle.bin"
    big_payload = (b"PC_CLI_CHUNK_DATA_" * 70000)  # ~1.26 MB (> 1 MiB chunk size)
    big_bin.write_bytes(big_payload)

    (ws_root / ".env").write_text("SECRET=1", encoding="utf-8")
    (ws_root / "daemon.json").write_text("{}", encoding="utf-8")
    (ws_root / "config.json.bak-20261206041900").write_text('{"api":"secret"}', encoding="utf-8")
    (ws_root / "private.key").write_text("KEY", encoding="utf-8")
    (ws_root / "cert.pem.bak").write_text("CERT", encoding="utf-8")
    (ws_root / "pc_cli.db").write_bytes(b"SQLite format 3\x00")
    ssh_dir = ws_root / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "id_ed25519").write_text("SSHKEY", encoding="utf-8")
    escape_link = ws_root / "escape.txt"
    escape_link.symlink_to(outside_file)
    fifo_path = ws_root / "trap.fifo"
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo_path)

    pinned = pin_workspace_roots([str(ws_root)])
    try:
        # 1. 安全边界校验
        ok_md, info_md, raw_md, err_md = _read_safe_file(
            str(ws_root), str(report_md), [str(ws_root)], pinned_roots=pinned
        )
        assert ok_md and err_md == ""
        assert info_md["filename"] == "长报告 2026.md"
        assert "text/markdown" in info_md["mime_type"]
        assert raw_md == report_md.read_bytes()

        for bad_target in (
            str(outside_file),
            str(ws_root / ".." / "outside.txt"),
            str(escape_link),
            str(ws_root / ".env"),
            str(ws_root / "daemon.json"),
            str(ws_root / "config.json.bak-20261206041900"),
            str(ws_root / "private.key"),
            str(ws_root / "cert.pem.bak"),
            str(ws_root / "pc_cli.db"),
            str(ssh_dir / "id_ed25519"),
        ):
            ok_bad, _, _, err_bad = _read_safe_file(
                str(ws_root), bad_target, [str(ws_root)], pinned_roots=pinned
            )
            assert ok_bad is False and err_bad, f"should block {bad_target}"

        # POSIX FIFO 命名管道：必须 O_NONBLOCK 立即拒绝，绝不阻塞
        if hasattr(os, "mkfifo"):
            t0 = time.monotonic()
            ok_fifo, _, _, err_fifo = _read_safe_file(
                str(ws_root), str(fifo_path), [str(ws_root)], pinned_roots=pinned
            )
            assert ok_fifo is False and "普通文件" in err_fifo
            assert time.monotonic() - t0 < 0.5

        # 2. Hub + Daemon 多分片端到端下载 + 跨节点伪造拦截 + 短效签名票据 HTTP 路由
        repo = PcCliRepository(":memory:")
        hub = PcCliHub(repo=repo)
        try:
            def _mock_daemon_send(msg):
                if msg.get("type") != "file.download_request":
                    return
                ok_f, f_info, f_raw, f_err = _read_safe_file(
                    msg["cwd"], msg["path"], [str(ws_root)], pinned_roots=pinned
                )
                # 先注入一次跨节点伪造回包，应被忽略
                hub.handle_daemon_file_download_result(
                    {"req_id": msg["req_id"], "error": "spoofed"},
                    sender_node_id="evil-node",
                    conn_id="c_evil",
                )
                if not ok_f:
                    hub.handle_daemon_file_download_result(
                        {"req_id": msg["req_id"], "error": f_err},
                        sender_node_id="mac-1",
                        conn_id="c_mac",
                    )
                    return
                total_chunks = max(1, (len(f_raw) + _DOWNLOAD_CHUNK_RAW_BYTES - 1) // _DOWNLOAD_CHUNK_RAW_BYTES)
                for idx in range(total_chunks):
                    chunk = f_raw[idx * _DOWNLOAD_CHUNK_RAW_BYTES:(idx + 1) * _DOWNLOAD_CHUNK_RAW_BYTES]
                    hub.handle_daemon_file_download_result(
                        {
                            "req_id": msg["req_id"],
                            "filename": f_info["filename"],
                            "mime_type": f_info["mime_type"],
                            "size": len(f_raw),
                            "chunk_index": idx,
                            "total_chunks": total_chunks,
                            "data_base64": base64.b64encode(chunk).decode("ascii"),
                        },
                        sender_node_id="mac-1",
                        conn_id="c_mac",
                    )

            hub.handle_daemon_hello(
                "c_mac",
                _mock_daemon_send,
                {"node_id": "mac-1", "engines": ["agy"], "workspace_roots": [str(ws_root)], "active_turns": []},
            )
            ok_b, b_res = hub.create_bot(name="mac-bot", node_id="mac-1", engine="agy", cwd=str(ws_root))
            assert ok_b is True
            bot_id = b_res["bot"]["bot_id"]

            class _FakeHandler:
                def __init__(self, method: str, body: bytes = b""):
                    self.command = method
                    self.headers = {"Content-Length": str(len(body))}
                    self.rfile = io.BytesIO(body)
                    self.wfile = io.BytesIO()
                    self.status_code = 0
                    self.resp_headers: dict[str, str] = {}

                def send_response(self, code: int):
                    self.status_code = code

                def send_header(self, k: str, v: str):
                    self.resp_headers[k] = v

                def end_headers(self):
                    pass

            # POST 申请多分片大文件下载票据
            post_body = json.dumps({"path": str(big_bin)}).encode("utf-8")
            h_post = _FakeHandler("POST", post_body)
            routes.handle_bots_sub_dispatch(
                h_post,
                urlparse(f"/agent/api/v1/pc-cli/bots/{bot_id}/files/download-ticket"),
                hub,
            )
            assert h_post.status_code == 201
            ticket_resp = json.loads(h_post.wfile.getvalue().decode("utf-8"))
            assert ticket_resp["success"] is True
            assert ticket_resp["filename"] == "bundle.bin"
            assert ticket_resp["size"] == len(big_payload)
            dl_url = ticket_resp["download_url"]
            assert dl_url.startswith("/agent/api/v1/pc-cli/downloads/dl_")

            # GET 有效票据下载：校验二进制字节完整与安全响应头
            h_get = _FakeHandler("GET")
            routes.handle_download_artifact(h_get, urlparse(dl_url), hub)
            assert h_get.status_code == 200
            assert h_get.wfile.getvalue() == big_payload
            assert "attachment;" in h_get.resp_headers.get("Content-Disposition", "")
            assert h_get.resp_headers.get("X-Content-Type-Options") == "nosniff"
            assert h_get.resp_headers.get("Cache-Control") == "no-store"

            # GET 篡改票据与非 ASCII 票据：必须 403 拒绝且不抛 TypeError
            for bad_tok in ("wrong_token", "中文票据🔥"):
                h_bad = _FakeHandler("GET")
                routes.handle_download_artifact(
                    h_bad,
                    urlparse(f"/agent/api/v1/pc-cli/downloads/{ticket_resp['download_id']}?ticket={bad_tok}"),
                    hub,
                )
                assert h_bad.status_code == 403

            # 票据过期：返回 403 且清理临时文件
            dl_id = ticket_resp["download_id"]
            temp_bin = hub._download_tickets[dl_id]["file_path"]
            assert os.path.isfile(temp_bin)
            hub._download_tickets[dl_id]["expires_at"] = time.time() - 5
            h_exp = _FakeHandler("GET")
            routes.handle_download_artifact(h_exp, urlparse(dl_url), hub)
            assert h_exp.status_code == 403
            assert not os.path.exists(temp_bin)

            # 分片元数据不一致：后续分片篡改 total_chunks 必须拒绝
            def _tampered_daemon_send(msg):
                if msg.get("type") != "file.download_request":
                    return
                hub.handle_daemon_file_download_result(
                    {
                        "req_id": msg["req_id"],
                        "filename": "a.txt",
                        "mime_type": "text/plain",
                        "size": 10,
                        "chunk_index": 0,
                        "total_chunks": 2,
                        "data_base64": base64.b64encode(b"12345").decode("ascii"),
                    },
                    sender_node_id="mac-1",
                    conn_id="c_mac",
                )
                hub.handle_daemon_file_download_result(
                    {
                        "req_id": msg["req_id"],
                        "filename": "a.txt",
                        "mime_type": "text/plain",
                        "size": 10,
                        "chunk_index": 1,
                        "total_chunks": 3,
                        "data_base64": base64.b64encode(b"67890").decode("ascii"),
                    },
                    sender_node_id="mac-1",
                    conn_id="c_mac",
                )

            hub._daemons["mac-1"] = ("c_mac", _tampered_daemon_send)
            ok_tamper, res_tamper = hub.request_bot_file_download(bot_id, path=str(report_md))
            assert ok_tamper is False and "不一致" in res_tamper["error"]

            # 分片 mime_type 不一致：后续分片篡改 mime_type 也必须拒绝
            def _tampered_mime_send(msg):
                if msg.get("type") != "file.download_request":
                    return
                hub.handle_daemon_file_download_result(
                    {
                        "req_id": msg["req_id"],
                        "filename": "a.txt",
                        "mime_type": "text/plain",
                        "size": 10,
                        "chunk_index": 0,
                        "total_chunks": 2,
                        "data_base64": base64.b64encode(b"12345").decode("ascii"),
                    },
                    sender_node_id="mac-1",
                    conn_id="c_mac",
                )
                hub.handle_daemon_file_download_result(
                    {
                        "req_id": msg["req_id"],
                        "filename": "a.txt",
                        "mime_type": "text/html",
                        "size": 10,
                        "chunk_index": 1,
                        "total_chunks": 2,
                        "data_base64": base64.b64encode(b"67890").decode("ascii"),
                    },
                    sender_node_id="mac-1",
                    conn_id="c_mac",
                )

            hub._daemons["mac-1"] = ("c_mac", _tampered_mime_send)
            ok_mime_tamper, res_mime_tamper = hub.request_bot_file_download(bot_id, path=str(report_md))
            assert ok_mime_tamper is False and "不一致" in res_mime_tamper["error"]
        finally:
            hub.close()

        # 3. 异常重启启动清理 + API 访问日志票据脱敏
        persist_dir = tmp_path / "persist_hub"
        dl_dir = persist_dir / "pc_cli_downloads"
        dl_dir.mkdir(parents=True)
        stale_bin = dl_dir / "dl_deadbeef1234.bin"
        stale_bin.write_bytes(b"orphan")
        persist_repo = PcCliRepository(str(persist_dir / "pc_cli.db"))
        persist_hub = PcCliHub(repo=persist_repo)
        try:
            assert not stale_bin.exists(), "startup must purge orphan dl_*.bin files"
        finally:
            persist_hub.close()

        from lite_agent.channels.api import _redact_log_text
        redacted = _redact_log_text('GET /agent/api/v1/pc-cli/downloads/dl_1234567890ab?ticket=secret_tok_999 HTTP/1.1')
        assert "secret_tok_999" not in redacted and "ticket=***" in redacted

        # 4. 真实 WebSocket 环回传输（PcCliWsServer + PcCliDaemon 多分片 >1MB）
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _s:
            _s.bind(("127.0.0.1", 0))
            ws_port = _s.getsockname()[1]
        ws_repo = PcCliRepository(":memory:")
        ws_hub = PcCliHub(repo=ws_repo)
        ws_server = PcCliWsServer(
            hub=ws_hub,
            host="127.0.0.1",
            port=ws_port,
            daemon_token="dl-daemon-tok",
            client_token="dl-client-tok",
        )
        ws_server.start()
        daemon_cfg = DaemonConfig(
            hub_ws_url=f"ws://127.0.0.1:{ws_port}/ws/pc-cli/daemon",
            daemon_token="dl-daemon-tok",
            node_id="mac-ws",
            display_name="Mac WS",
            workspace_roots=[str(ws_root)],
            heartbeat_interval_sec=30.0,
        )
        ws_daemon = PcCliDaemon(daemon_cfg, adapters={"agy": object()})  # type: ignore[dict-item]
        daemon_thread = threading.Thread(target=lambda: asyncio.run(ws_daemon.run_forever()), daemon=True)
        daemon_thread.start()
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline and not ws_hub.is_node_online("mac-ws"):
                time.sleep(0.05)
            assert ws_hub.is_node_online("mac-ws")
            ok_wb, wb_res = ws_hub.create_bot(name="ws-bot", node_id="mac-ws", engine="agy", cwd=str(ws_root))
            assert ok_wb is True
            ok_dl, dl_res = ws_hub.request_bot_file_download(wb_res["bot"]["bot_id"], path=str(big_bin))
            assert ok_dl is True, dl_res
            assert dl_res["size"] == len(big_payload)
            ok_tk, tk_entry = ws_hub.resolve_download_ticket(
                dl_res["download_id"], dl_res["download_url"].split("ticket=", 1)[1]
            )
            assert ok_tk is True
            assert open(tk_entry["file_path"], "rb").read() == big_payload
        finally:
            ws_daemon.request_stop()
            daemon_thread.join(timeout=3.0)
            ws_daemon.close()
            ws_server.stop()
            ws_hub.close()
    finally:
        close_pinned_roots(pinned)


def test_ws_server_revokes_session_during_auth_registration_window():
    """验证动态会话首次鉴权通过后、写入 _active_clients 前被吊销时，登记后立即复验必须拦住并关闭 4001。"""
    import base64
    import socket

    def _read_ws_http_101(sock: socket.socket) -> bytearray:
        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(4096)
            assert chunk, f"EOF before HTTP 101: {bytes(raw)!r}"
            raw.extend(chunk)
        idx = raw.index(b"\r\n\r\n")
        status_line = bytes(raw[:idx]).split(b"\r\n", 1)[0]
        assert status_line.startswith(b"HTTP/1.1 101 "), f"unexpected HTTP status: {status_line!r}"
        return bytearray(raw[idx + 4 :])

    def _read_ws_frame(sock: socket.socket, buf: bytearray) -> tuple[int, bytes]:
        def _ensure(n: int) -> None:
            while len(buf) < n:
                chunk = sock.recv(max(256, n - len(buf)))
                assert chunk, f"EOF inside WebSocket frame (have {len(buf)}, need {n})"
                buf.extend(chunk)

        _ensure(2)
        opcode = buf[0] & 0x0F
        masked = (buf[1] & 0x80) != 0
        length = buf[1] & 0x7F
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

    def _send_masked_text(sock: socket.socket, text: str) -> None:
        raw = text.encode("utf-8")
        mask = b"\x11\x22\x33\x44"
        assert len(raw) < 126
        header = bytes([0x81, 0x80 | len(raw)]) + mask
        sock.sendall(header + bytes(b ^ mask[i % 4] for i, b in enumerate(raw)))

    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    state = {"cookie_revoked": False, "token_revoked": False, "kick_before_reg": []}

    ws_server: PcCliWsServer | None = None

    def _window_resolver(tok: str) -> Optional[Dict[str, Any]]:
        if tok == "cookie-window":
            if state["cookie_revoked"]:
                return None
            # 模拟首次鉴权刚通过但连接尚未写入 _active_clients 时，吊销与 kick_sessions 发生在该窗口内
            state["cookie_revoked"] = True
            kicked = ws_server.kick_sessions(session_ids=["sid-win-cookie"], auth_method="oidc_passkey")  # type: ignore[union-attr]
            state["kick_before_reg"].append(("cookie", kicked))
            return {
                "static": False,
                "session_id": "sid-win-cookie",
                "idp_sid": "idp-win-1",
                "username": "owner",
                "auth_method": "oidc_passkey",
            }
        if tok == "token-window":
            if state["token_revoked"]:
                return None
            state["token_revoked"] = True
            kicked = ws_server.kick_sessions(session_ids=["sid-win-token"], auth_method="oidc_passkey")  # type: ignore[union-attr]
            state["kick_before_reg"].append(("token", kicked))
            return {
                "static": False,
                "session_id": "sid-win-token",
                "idp_sid": "idp-win-2",
                "username": "owner",
                "auth_method": "oidc_passkey",
            }
        if tok == "cookie-healthy":
            return {
                "static": False,
                "session_id": "sid-healthy",
                "idp_sid": "idp-ok",
                "username": "owner",
                "auth_method": "oidc_passkey",
            }
        return None

    ws_server = PcCliWsServer(
        hub=hub,
        host="127.0.0.1",
        port=0,
        client_token="static-client-tok",
        session_info_resolver=_window_resolver,
        allowed_origins={"https://mail.maifeipin.com"},
        recheck_interval=60.0,
    )
    ws_server.start()
    hub_register_calls: List[str] = []
    orig_register_client = hub.register_client

    def _tracked_register(cid: str, send_fn: Any, bot_id: Optional[str] = None) -> None:
        hub_register_calls.append(cid)
        orig_register_client(cid, send_fn, bot_id=bot_id)

    hub.register_client = _tracked_register  # type: ignore[method-assign]
    try:
        # 1. Cookie 预鉴权在「初始校验通过 -> 登记前」窗口被吊销：绝不发 auth.ok，直接关闭 4001 且未注册到 Hub
        s_cookie = socket.create_connection(("127.0.0.1", ws_server.bound_port), timeout=3.0)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        s_cookie.sendall(
            (
                "GET /ws/pc-cli/client HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{ws_server.bound_port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n"
                "Cookie: __Host-mail-session=cookie-window\r\n"
                "Origin: https://mail.maifeipin.com\r\n\r\n"
            ).encode("ascii")
        )
        c_buf = _read_ws_http_101(s_cookie)
        op, payload = _read_ws_frame(s_cookie, c_buf)
        assert op == 0x8, f"expected immediate close frame 0x8 instead of opcode={op:#x}, payload={payload!r}"
        assert len(payload) >= 2 and int.from_bytes(payload[:2], "big") == 4001
        s_cookie.close()

        # 2. 首帧 Token 鉴权在「初始校验通过 -> 登记前」窗口被吊销：返回 auth.error 并关闭 4001，绝不发 auth.ok
        s_tok = socket.create_connection(("127.0.0.1", ws_server.bound_port), timeout=3.0)
        ws_key2 = base64.b64encode(os.urandom(16)).decode("ascii")
        s_tok.sendall(
            (
                "GET /ws/pc-cli/client?auth=token HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{ws_server.bound_port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key2}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
        )
        t_buf = _read_ws_http_101(s_tok)
        _send_masked_text(s_tok, json.dumps({"type": "auth", "token": "token-window"}))
        op1, p1 = _read_ws_frame(s_tok, t_buf)
        assert op1 == 0x1 and json.loads(p1.decode("utf-8"))["type"] == "auth.error"
        op2, p2 = _read_ws_frame(s_tok, t_buf)
        assert op2 == 0x8 and len(p2) >= 2 and int.from_bytes(p2[:2], "big") == 4001
        s_tok.close()

        assert ("cookie", 0) in state["kick_before_reg"]
        assert ("token", 0) in state["kick_before_reg"]
        assert hub_register_calls == [], f"revoked connections must NEVER register to hub: {hub_register_calls}"

        # 3. 正常动态会话 + 静态 Token 首帧协议均完整保持可用，且收到 auth.ok 后踢出必命中
        s_ok = socket.create_connection(("127.0.0.1", ws_server.bound_port), timeout=3.0)
        ws_key3 = base64.b64encode(os.urandom(16)).decode("ascii")
        s_ok.sendall(
            (
                "GET /ws/pc-cli/client HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{ws_server.bound_port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key3}\r\nSec-WebSocket-Version: 13\r\n"
                "Cookie: __Host-mail-session=cookie-healthy\r\n"
                "Origin: https://mail.maifeipin.com\r\n\r\n"
            ).encode("ascii")
        )
        ok_buf = _read_ws_http_101(s_ok)
        ok_op, ok_p = _read_ws_frame(s_ok, ok_buf)
        assert ok_op == 0x1 and json.loads(ok_p.decode("utf-8")) == {"type": "auth.ok"}
        assert ws_server.kick_sessions(session_ids=["sid-healthy"], auth_method="oidc_passkey") == 1
        cl_op, cl_p = _read_ws_frame(s_ok, ok_buf)
        assert cl_op == 0x8 and int.from_bytes(cl_p[:2], "big") == 4001
        s_ok.close()

        s_static = socket.create_connection(("127.0.0.1", ws_server.bound_port), timeout=3.0)
        ws_key4 = base64.b64encode(os.urandom(16)).decode("ascii")
        s_static.sendall(
            (
                "GET /ws/pc-cli/client?auth=token HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{ws_server.bound_port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key4}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
        )
        st_buf = _read_ws_http_101(s_static)
        _send_masked_text(s_static, json.dumps({"type": "auth", "token": "static-client-tok"}))
        st_op, st_p = _read_ws_frame(s_static, st_buf)
        assert st_op == 0x1 and json.loads(st_p.decode("utf-8")) == {"type": "auth.ok"}
        s_static.close()

        cleanup_deadline = time.time() + 2.0
        while time.time() < cleanup_deadline:
            with ws_server._clients_lock:
                ws_empty = (ws_server._active_clients == {})
            with hub._lock:
                hub_empty = (hub._clients == {})
            if ws_empty and hub_empty:
                break
            time.sleep(0.01)
        with ws_server._clients_lock:
            assert ws_server._active_clients == {}
        with hub._lock:
            assert hub._clients == {}
    finally:
        ws_server.stop()
        hub.close()

