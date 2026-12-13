"""
PC CLI Phase 4 单元测试 (tests/test_pc_cli_phase4.py).
覆盖：
1. conf.d/llm.json 脱敏模型目录快照与请求级模型切换（拒绝未配置模型，不泄露 API Key）；
2. LLM 总管三权分立工具集：查进度、创建 Bot、强制发起授权删除/中止（绝不直接物理删除）；
3. 总体统计看板聚合 (nodes / bots / turns / manager_usage / pending_approvals)；
4. 宿主 PluginContext 配置投影与 Phase 4 路由注册。
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Dict, List

from lite_agent.app.bootstrap import create_app
from lite_agent.features.pc_cli.contracts import ApprovalType, TurnStatus
from lite_agent.features.pc_cli.hub import PcCliHub
from lite_agent.features.pc_cli.manager import PcCliManager
from lite_agent.features.pc_cli.repository import PcCliRepository
from lite_agent.features.pc_cli.stats import collect_dashboard_stats


_SAMPLE_LLM_CONFIG = {
    "llm": {
        "default": "flash",
        "models": {
            "flash": {
                "driver": "deepseek",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "sk-secret-do-not-leak",
                "model": "deepseek-v4-flash",
                "tags": ["fast"],
            },
            "gemini-pro": {
                "driver": "gemini_native",
                "api_key": "gm-secret-do-not-leak",
                "model": "gemini-2.5-pro",
                "tags": ["reasoning"],
            },
        },
    }
}


class _ScriptedGateway:
    """按轮次返回预编排工具调用与回复的假 LLMGateway。"""

    def __init__(self, responses: List[Dict[str, Any]]):
        self._responses = list(responses)
        self.called_models: List[str] = []

    def invoke_sync(self, messages, tools=None, **kwargs):
        self.called_models.append(str(kwargs.get("model") or ""))
        assert self._responses, "scripted responses exhausted"
        return self._responses.pop(0)


def test_manager_models_snapshot_redacted_and_validation():
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        gw = _ScriptedGateway([{"content": "ok", "usage_total": 42}])
        mgr = PcCliManager(hub=hub, config=_SAMPLE_LLM_CONFIG, gateway=gw)

        snap = mgr.list_models()
        names = [m["name"] for m in snap["models"]]
        assert "flash" in names and "gemini-pro" in names
        assert snap["default_model"] == "flash"
        # 绝不泄露 API Key 明文
        serialized = json.dumps(snap, ensure_ascii=False)
        assert "sk-secret-do-not-leak" not in serialized
        assert "gm-secret-do-not-leak" not in serialized

        # 未在 llm.json 配置的模型必须拒绝
        ok_bad, res_bad = mgr.chat("hi", model_name="unknown-model-xyz")
        assert ok_bad is False and "不在 conf.d/llm.json" in res_bad["error"]

        # 请求级切换至 gemini-pro
        ok_good, res_good = mgr.chat("hi", model_name="gemini-pro")
        assert ok_good is True
        assert res_good["model"] == "gemini-pro"
        assert gw.called_models == ["gemini-pro"]
    finally:
        hub.close()


def test_manager_create_bot_and_authorized_delete_flow():
    """核心安全测试：LLM 总管可创建 Bot，但删除 Bot 必须发起授权单，确认前 Bot 完好，确认后原子删除。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        def _daemon_send(msg):
            if msg.get("type") == "dir.list_request":
                hub.handle_daemon_dir_list_result(
                    {"req_id": msg["req_id"], "entries": []},
                    sender_node_id="mac1",
                    conn_id="c1",
                )

        hub.handle_daemon_hello("c1", _daemon_send, {"node_id": "mac1", "engines": ["codex", "agy"], "workspace_roots": ["/w"]})

        # 第 1 轮：LLM 调 create_bot；第 2 轮：回复创建完成
        gw_create = _ScriptedGateway([
            {
                "content": "",
                "usage_total": 100,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "function": {
                            "name": "create_bot",
                            "arguments": json.dumps({
                                "name": "mac-codex",
                                "node_id": "mac1",
                                "engine": "codex",
                                "cwd": "/w/proj",
                            }),
                        },
                    }
                ],
            },
            {"content": "已在 mac1 上创建 Bot mac-codex。", "usage_total": 80},
        ])
        mgr = PcCliManager(hub=hub, config=_SAMPLE_LLM_CONFIG, gateway=gw_create)
        ok1, res1 = mgr.chat("在 mac1 建一个 codex bot")
        assert ok1 is True
        bots = hub.list_bots()
        assert len(bots) == 1
        bot_id = bots[0]["bot_id"]

        # 第 2 次对话：用户要求删除该 Bot -> LLM 调用 request_delete_bot（严禁直接删除！）
        gw_del = _ScriptedGateway([
            {
                "content": "",
                "usage_total": 90,
                "tool_calls": [
                    {
                        "id": "call_del",
                        "function": {
                            "name": "request_delete_bot",
                            "arguments": json.dumps({"bot_id": bot_id, "reason": "临时测试完毕"}),
                        },
                    }
                ],
            },
            {"content": "已发起删除授权单，请在手机上确认。", "usage_total": 60},
        ])
        mgr.gateway = gw_del
        ok2, res2 = mgr.chat("删掉 mac-codex")
        assert ok2 is True
        assert len(res2["created_approvals"]) == 1
        appr = res2["created_approvals"][0]
        assert appr["approval_type"] == ApprovalType.BOT_DELETE.value
        assert appr["requested_by"] == "llm_manager"

        # 用户未确认前，Bot 必须完好存在！
        assert hub.repo.get_bot(bot_id) is not None

        # 用户在手机点击确认后，原子执行删除
        ok_approve, approve_res = hub.resolve_approval(appr["approval_id"], "allow_once")
        assert ok_approve is True and approve_res["executed"] is True
        assert hub.repo.get_bot(bot_id) is None

        # 验证统计看板准确汇总总管调用与消耗
        stats = collect_dashboard_stats(hub, days=7)
        assert stats["manager_usage"]["calls"] == 2
        assert stats["manager_usage"]["total_tokens"] == 330
    finally:
        hub.close()


def test_dashboard_stats_aggregation():
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hub.handle_daemon_hello("c1", lambda _: None, {"node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/w"]})
        repo.upsert_node("win1", "Win", "win32", ["agy"], ["C:\\w"], status="offline")

        ok_b, b_res = hub.create_bot(name="b1", node_id="mac1", engine="codex", cwd="/w")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        ok_t1, t1 = hub.start_turn(bot_id, "task 1")
        assert ok_t1
        hub.handle_daemon_turn_finished(
            {"bot_id": bot_id, "turn_id": t1["turn"]["turn_id"], "status": TurnStatus.COMPLETED.value},
            sender_node_id="mac1",
            conn_id="c1",
        )

        ok_t2, t2 = hub.start_turn(bot_id, "task 2")
        assert ok_t2
        hub.handle_daemon_turn_finished(
            {"bot_id": bot_id, "turn_id": t2["turn"]["turn_id"], "status": TurnStatus.FAILED.value, "error": "boom"},
            sender_node_id="mac1",
            conn_id="c1",
        )

        stats = collect_dashboard_stats(hub, days=7)
        assert stats["nodes"] == {"total": 2, "online": 1, "offline": 1}
        assert stats["bots"]["active"] == 1
        assert stats["bots"]["error"] == 1
        assert stats["turns"]["total"] == 2
        assert stats["turns"]["completed"] == 1
        assert stats["turns"]["failed"] == 1
        assert stats["turns"]["success_rate"] == 50.0
        assert stats["turns"]["by_engine"]["codex"] == 2
    finally:
        hub.close()


def test_phase4_routes_registered_and_llm_projected():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = {
            **_SAMPLE_LLM_CONFIG,
            "pc_cli": {
                "enabled": True,
                "db_path": os.path.join(tmp, "pc_cli.db"),
                "start_ws_server": False,
            },
        }
        app = create_app(mode="full", config=cfg, agent=object())
        try:
            app.plugin_loader.load_plugin_by_entry("lite_agent.features.pc_cli", plugin_name="pc_cli")
            assert app.route_registry.match("GET", "/api/v1/pc-cli/models") is not None
            assert app.route_registry.match("GET", "/api/v1/pc-cli/stats") is not None
            assert app.route_registry.match("POST", "/api/v1/pc-cli/manager/chat") is not None
        finally:
            app.shutdown()


def test_turn_cancel_approval_bound_to_original_turn_id():
    """复核点 1：批准旧回合的中止审批单，绝不能误中止同一 Bot 后续新启动的回合。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hub.handle_daemon_hello("c1", lambda _: None, {"node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/w"]})
        ok_b, b_res = hub.create_bot(name="b1", node_id="mac1", engine="codex", cwd="/w")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        ok_t1, t1_res = hub.start_turn(bot_id, "turn 1")
        assert ok_t1
        t1_id = t1_res["turn"]["turn_id"]

        # 为 T1 创建中止授权单
        appr = repo.create_approval(
            bot_id=bot_id,
            turn_id=t1_id,
            tool_name="cancel_turn",
            summary="中止 T1",
            approval_type=ApprovalType.TURN_CANCEL.value,
            requested_by="llm_manager",
        )

        # T1 正常结束后，自动失效 T1 挂起的中止审批单；随后启动 T2
        hub.handle_daemon_turn_finished(
            {"bot_id": bot_id, "turn_id": t1_id, "status": TurnStatus.COMPLETED.value},
            sender_node_id="mac1",
            conn_id="c1",
        )
        assert repo.get_approval(appr["approval_id"])["decision"] == "expired"

        ok_t2, t2_res = hub.start_turn(bot_id, "turn 2")
        assert ok_t2
        t2_id = t2_res["turn"]["turn_id"]

        # 即使手动构造一条指向旧 T1 的 pending 审批单，批准时也必须被拒且 T2 保持运行
        stale_appr = repo.create_approval(
            bot_id=bot_id,
            turn_id=t1_id,
            tool_name="cancel_turn",
            summary="旧 T1 审批",
            approval_type=ApprovalType.TURN_CANCEL.value,
            requested_by="llm_manager",
        )
        ok_res, res_data = hub.resolve_approval(stale_appr["approval_id"], "allow_once")
        assert ok_res is False and res_data["executed"] is False
        assert repo.get_turn(t2_id)["status"] == TurnStatus.RUNNING.value
    finally:
        hub.close()


def test_get_bot_progress_reads_latest_beyond_1000_events():
    """复核点 3：超过 1,000 条事件后，get_bot_progress 仍返回真正最新的尾部事件。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hub.handle_daemon_hello("c1", lambda _: None, {"node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/w"]})
        ok_b, b_res = hub.create_bot(name="b_many", node_id="mac1", engine="codex", cwd="/w")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        for i in range(1, 1025):
            repo.append_event(bot_id=bot_id, turn_id="t1", event_type="text_delta", payload={"delta": f"chunk-{i}"})

        mgr = PcCliManager(hub=hub, config=_SAMPLE_LLM_CONFIG, gateway=None)
        res = mgr.execute_tool("get_bot_progress", {"bot_id": bot_id, "limit": 3}, [])
        texts = [e["payload"]["delta"] for e in res["recent_events"]]
        assert texts == ["chunk-1022", "chunk-1023", "chunk-1024"]
    finally:
        hub.close()


def test_create_bot_validates_cwd_roots_and_manager_requires_online():
    """复核点 5：Hub 校验 cwd 白名单根目录；AI 总管拒绝在离线节点建 Bot。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hub.handle_daemon_hello("c1", lambda _: None, {"node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/Users/dev"]})
        ok_bad, res_bad = hub.create_bot(name="bad", node_id="mac1", engine="codex", cwd="/etc/passwd")
        assert ok_bad is False and "白名单" in res_bad["error"]

        ok_trav, res_trav = hub.create_bot(name="trav", node_id="mac1", engine="codex", cwd="/Users/dev/../../etc")
        assert ok_trav is False and "白名单" in res_trav["error"]

        # 离线节点：AI 总管必须拒绝创建
        repo.upsert_node("off1", "Offline PC", "darwin", ["codex"], ["/Users/dev"], status="offline")
        mgr = PcCliManager(hub=hub, config=_SAMPLE_LLM_CONFIG, gateway=None)
        out = mgr.execute_tool(
            "create_bot",
            {"name": "x", "node_id": "off1", "engine": "codex", "cwd": "/Users/dev/app"},
            [],
        )
        assert out["ok"] is False and "不在线" in out["error"]
    finally:
        hub.close()


def test_daemon_ignores_stale_turn_cancel_for_previous_turn():
    """复核点 1：旧回合迟到的 turn.cancel 绝不得误拒当前新回合的挂起审批或中止新回合。"""
    import asyncio
    from lite_agent.features.pc_cli.daemon.config import DaemonConfig
    from lite_agent.features.pc_cli.daemon.daemon import PcCliDaemon

    class _SpyAdapter:
        def __init__(self):
            self.cancelled = []

        async def cancel_turn(self, bot_id: str, turn_id: str) -> None:
            self.cancelled.append((bot_id, turn_id))

    async def _run():
        spy = _SpyAdapter()
        cfg = DaemonConfig(hub_ws_url="ws://127.0.0.1:1/ws", daemon_token="t", node_id="n1", display_name="n1", workspace_roots=["/"])
        daemon = PcCliDaemon(cfg, adapters={"codex": spy})

        # 模拟当前活跃回合为 t2 且有一个挂起审批 appr_t2
        daemon._active_turns["b1"] = "t2"
        daemon._active_engines["b1"] = "codex"
        fut = asyncio.get_running_loop().create_future()
        daemon._pending_approvals["appr_t2"] = fut
        daemon._turn_approval_ids[("b1", "t2")] = {"appr_t2"}

        # 1) 迟到的旧回合 t1 中止消息必须被忽略，不能影响 t2 的审批与进程
        await daemon._dispatch(None, {"type": "turn.cancel", "bot_id": "b1", "turn_id": "t1"})
        assert not fut.done()
        assert spy.cancelled == []

        # 2) 匹配当前回合 t2 的中止消息才拒绝 t2 审批并中止 t2
        await daemon._dispatch(None, {"type": "turn.cancel", "bot_id": "b1", "turn_id": "t2"})
        assert fut.done() and fut.result() == "deny"
        assert spy.cancelled == [("b1", "t2")]

    asyncio.run(_run())


def test_turn_cancel_approval_distinguishes_requested_vs_forced_vs_confirmed():
    """复核点 2：中止审批严格区分 cancel_requested、hub_marked_cancelled 与 daemon_confirmed。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hub.handle_daemon_hello("c1", lambda _: None, {"node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/w"]})
        ok_b, b_res = hub.create_bot(name="b1", node_id="mac1", engine="codex", cwd="/w")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        # 1) 在线场景：下发中止请求，但 Daemon 尚未确认停止
        ok_t1, t1 = hub.start_turn(bot_id, "run1")
        assert ok_t1
        a1 = repo.create_approval(
            bot_id=bot_id,
            turn_id=t1["turn"]["turn_id"],
            tool_name="cancel_turn",
            summary="中止 run1",
            approval_type=ApprovalType.TURN_CANCEL.value,
            requested_by="llm_manager",
        )
        ok_r1, r1 = hub.resolve_approval(a1["approval_id"], "allow_once")
        assert ok_r1 is True
        assert r1["cancel_state"] == "cancel_requested"
        assert r1["cancel_requested"] is True
        assert r1["delivered"] is True
        assert r1["daemon_confirmed"] is False
        assert r1["executed"] is False

        # 2) 发送失败/离线场景：Hub 本地强制结束，delivered=False, hub_marked_cancelled=True, daemon_confirmed=False
        hub.handle_daemon_disconnect("mac1", "c1")
        a2 = repo.create_approval(
            bot_id=bot_id,
            turn_id=t1["turn"]["turn_id"],
            tool_name="cancel_turn",
            summary="离线强制中止 run1",
            approval_type=ApprovalType.TURN_CANCEL.value,
            requested_by="llm_manager",
        )
        ok_r2, r2 = hub.resolve_approval(a2["approval_id"], "allow_once")
        assert ok_r2 is True
        assert r2["cancel_state"] == "hub_marked_cancelled"
        assert r2["delivered"] is False
        assert r2["hub_marked_cancelled"] is True
        assert r2["daemon_confirmed"] is False
        assert r2["forced"] is True
    finally:
        hub.close()


def test_multi_session_migration_idempotent_and_favorites_preserved():
    """多会话迁移验收：旧库含单条/追加收藏、可靠/缺失/冲突终态、已重置 Bot，连续启动两次完全幂等且收藏零破坏。"""
    import sqlite3
    from lite_agent.features.pc_cli.favorites import PcCliFavoritesService, make_message_source_key

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "legacy_multi.db")
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE cli_bots (
                bot_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                node_id TEXT NOT NULL,
                engine TEXT NOT NULL,
                cwd TEXT NOT NULL,
                approval_mode TEXT NOT NULL DEFAULT 'auto',
                execution_mode TEXT NOT NULL DEFAULT 'agent',
                reasoning_effort TEXT NOT NULL DEFAULT '',
                model TEXT,
                system_prompt TEXT NOT NULL DEFAULT '',
                native_session_id TEXT,
                status TEXT NOT NULL DEFAULT 'idle',
                last_summary TEXT NOT NULL DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE cli_turns (
                turn_id TEXT PRIMARY KEY,
                bot_id TEXT NOT NULL,
                prompt TEXT NOT NULL,
                input_source TEXT NOT NULL DEFAULT 'text',
                status TEXT NOT NULL DEFAULT 'queued',
                started_at INTEGER NOT NULL,
                finished_at INTEGER,
                error_message TEXT
            );
            CREATE TABLE cli_events (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL
            );
            -- b1 持有活跃 native_session_id = ns_b
            INSERT INTO cli_bots VALUES ('b1','Bot1','n1','codex','/w','auto','agent','',NULL,'','ns_b','idle','',0,1000,4000);
            -- b2 已重置（native_session_id = NULL），迁移后绝不可自动续接旧会话
            INSERT INTO cli_bots VALUES ('b2','Bot2','n1','codex','/w','auto','agent','',NULL,'',NULL,'idle','',0,1000,2000);

            -- b1: t1/t2 属于 ns_a；t3 属于 ns_b；t4 缺失 native；t5 冲突 native
            INSERT INTO cli_turns VALUES ('t1','b1','会话A首问','text','completed',1000,1100,NULL);
            INSERT INTO cli_turns VALUES ('t2','b1','会话A追问','text','completed',1200,1300,NULL);
            INSERT INTO cli_turns VALUES ('t3','b1','会话B首问','text','completed',2000,2100,NULL);
            INSERT INTO cli_turns VALUES ('t4','b1','早期无ID记录','text','completed',500,600,NULL);
            INSERT INTO cli_turns VALUES ('t5','b1','冲突记录','text','completed',700,800,NULL);
            INSERT INTO cli_turns VALUES ('t6','b2','已重置Bot旧对话','text','completed',1000,1100,NULL);

            INSERT INTO cli_events (seq_id, bot_id, turn_id, event_type, payload_json, created_at) VALUES
                (10, 'b1', 't1', 'assistant_message', '{"text":"A回答1"}', 1050),
                (11, 'b1', 't1', 'turn_status', '{"status":"completed","native_session_id":"ns_a"}', 1100),
                (12, 'b1', 't2', 'turn_status', '{"status":"completed","native_session_id":"ns_a"}', 1300),
                (20, 'b1', 't3', 'assistant_message', '{"text":"B回答1"}', 2050),
                (21, 'b1', 't3', 'turn_status', '{"status":"completed","native_session_id":"ns_b"}', 2100),
                (30, 'b1', 't4', 'turn_status', '{"status":"completed","native_session_id":null}', 600),
                (31, 'b1', 't5', 'turn_status', '{"status":"completed","native_session_id":"ns_x"}', 750),
                (32, 'b1', 't5', 'turn_status', '{"status":"completed","native_session_id":"ns_y"}', 800),
                (40, 'b2', 't6', 'turn_status', '{"status":"completed","native_session_id":"ns_old_b2"}', 1100);
            """
        )
        conn.commit()
        conn.close()

        # 先在旧库上写入收藏（单条 + 跨会话追加），验证迁移不碰来源键与收藏表
        fav_svc = PcCliFavoritesService(db_path=db_path)
        sk_a = make_message_source_key("b1", "t1", 10)
        sk_b = make_message_source_key("b1", "t3", 20)
        ok1, saved1 = fav_svc.save_favorite(
            bot_id="b1", bot_name="Bot1", title="排障记录", content="A回答1",
            items=[{"source_key": sk_a, "turn_id": "t1", "seq_id": 10, "role": "assistant", "text": "A回答1"}],
        )
        assert ok1 is True
        ok2, saved2 = fav_svc.save_favorite(
            bot_id="b1", bot_name="Bot1", title="排障记录", content="B回答1",
            items=[{"source_key": sk_b, "turn_id": "t3", "seq_id": 20, "role": "assistant", "text": "B回答1"}],
            append_to_id=saved1["favorite"]["id"],
        )
        assert ok2 is True and saved2["appended"] is True

        # 第一次启动触发迁移
        repo1 = PcCliRepository(db_path)
        try:
            assert os.path.exists(f"{db_path}.pre_sessions_migration.bak")
            s1_list = repo1.list_sessions("b1")
            assert len(s1_list) == 3  # ns_a, ns_b, 早期历史记录
            by_native = {s["native_session_id"]: s for s in s1_list}
            assert by_native["ns_a"]["turn_count"] == 2
            assert by_native["ns_a"]["read_only"] is False
            assert by_native["ns_b"]["turn_count"] == 1
            assert by_native["ns_b"]["is_active"] is True
            assert by_native[None]["title"] == "早期历史记录"
            assert by_native[None]["read_only"] is True
            assert by_native[None]["turn_count"] == 2  # t4 + t5

            b2 = repo1.get_bot("b2")
            assert b2["active_session_id"] is None  # 已重置绝不自动续接
            assert len(repo1.list_sessions("b2")) == 1
        finally:
            repo1.close()

        # 第二次启动必须完全幂等、不产生重复会话
        repo2 = PcCliRepository(db_path)
        try:
            s2_list = repo2.list_sessions("b1")
            assert [s["session_id"] for s in s2_list] == [s["session_id"] for s in s1_list]
            # 收藏来源键与去重规则零变化
            keys = fav_svc.list_collected_source_keys("b1")
            assert set(keys) == {sk_a, sk_b}
            ok_dup, dup = fav_svc.save_favorite(
                bot_id="b1", bot_name="Bot1", title="重复", content="A回答1",
                items=[{"source_key": sk_a, "turn_id": "t1", "seq_id": 10, "role": "assistant", "text": "A回答1"}],
            )
            assert ok_dup is True and dup["deduplicated"] is True
        finally:
            repo2.close()


def test_multi_session_resume_three_state_and_concurrency_guard():
    """验收：A 12 轮、B 5 轮，切回 A 发送带入 A 原生 ID 并变 13 轮置顶；并发只受理一个；只读会话拒发；离线不留空会话。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    sent_start_msgs = []
    try:
        def fake_send(msg):
            if msg.get("type") == "turn.start":
                sent_start_msgs.append(msg)

        hub.handle_daemon_hello("c1", fake_send, {"node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/w"]})
        ok_b, b_res = hub.create_bot(name="DevBot", node_id="mac1", engine="codex", cwd="/w")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        # 会话 A：12 轮
        ok_a1, res_a1 = hub.start_turn(bot_id, "A-1", session_id=None)
        assert ok_a1
        sid_a = res_a1["session_id"]
        hub.handle_daemon_turn_finished({"bot_id": bot_id, "turn_id": res_a1["turn"]["turn_id"], "status": "completed", "native_session_id": "native_A"}, "mac1", "c1")
        for i in range(2, 13):
            ok_ai, res_ai = hub.start_turn(bot_id, f"A-{i}", session_id=sid_a)
            assert ok_ai
            hub.handle_daemon_turn_finished({"bot_id": bot_id, "turn_id": res_ai["turn"]["turn_id"], "status": "completed", "native_session_id": "native_A"}, "mac1", "c1")

        # 会话 B：5 轮（显式 session_id=None 新建）
        ok_b1, res_b1 = hub.start_turn(bot_id, "B-1", session_id=None)
        assert ok_b1
        sid_b = res_b1["session_id"]
        assert sid_b != sid_a
        assert sent_start_msgs[-1]["native_session_id"] is None
        hub.handle_daemon_turn_finished({"bot_id": bot_id, "turn_id": res_b1["turn"]["turn_id"], "status": "completed", "native_session_id": "native_B"}, "mac1", "c1")
        for i in range(2, 6):
            ok_bi, res_bi = hub.start_turn(bot_id, f"B-{i}", session_id=sid_b)
            assert ok_bi
            hub.handle_daemon_turn_finished({"bot_id": bot_id, "turn_id": res_bi["turn"]["turn_id"], "status": "completed", "native_session_id": "native_B"}, "mac1", "c1")

        # 切回 A 发送第 13 轮
        ok_a13, res_a13 = hub.start_turn(bot_id, "A-13", session_id=sid_a)
        assert ok_a13
        assert sent_start_msgs[-1]["native_session_id"] == "native_A"

        # 双端并发：运行中时向 B 发送必须被拒绝
        ok_dup, dup_res = hub.start_turn(bot_id, "B-concurrent", session_id=sid_b)
        assert ok_dup is False
        assert "运行中" in dup_res["error"]

        hub.handle_daemon_turn_finished({"bot_id": bot_id, "turn_id": res_a13["turn"]["turn_id"], "status": "completed", "native_session_id": "native_A"}, "mac1", "c1")

        sessions = repo.list_sessions(bot_id)
        assert sessions[0]["session_id"] == sid_a  # A 置顶
        assert sessions[0]["turn_count"] == 13
        assert sessions[1]["session_id"] == sid_b
        assert sessions[1]["turn_count"] == 5

        # 统计口径验收：1 个 Bot、18 轮（A 13 + B 5）
        stats = collect_dashboard_stats(hub, days=7)
        assert stats["bots"]["total"] == 1
        assert stats["turns"]["total"] == 18

        # 节点离线时新建会话入队失败，绝不留空会话
        hub.handle_daemon_disconnect("mac1", "c1")
        ok_off, _ = hub.start_turn(bot_id, "offline-new", session_id=None)
        assert ok_off is False
        assert len(repo.list_sessions(bot_id)) == 2
    finally:
        hub.close()


def test_multi_session_events_beyond_1000_and_manager_tools_and_approvals():
    """验收：A 超过 1000 条事件与 B 交错，按会话分页/总管进度隔离、三态派发、审批会话归属及防误杀。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    sent_msgs = []
    try:
        hub.handle_daemon_hello("c1", lambda m: sent_msgs.append(m), {"node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/w"]})
        ok_b, b_res = hub.create_bot(name="OpsBot", node_id="mac1", engine="codex", cwd="/w")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        ok_a, res_a = hub.start_turn(bot_id, "会话A排障", session_id=None)
        assert ok_a
        sid_a = res_a["session_id"]
        tid_a = res_a["turn"]["turn_id"]
        # 写入 1050 条属于 A 的事件
        for i in range(1050):
            repo.append_event(bot_id=bot_id, turn_id=tid_a, event_type="text_delta", payload={"delta": f"a-{i}"}, session_id=sid_a)
        hub.handle_daemon_turn_finished({"bot_id": bot_id, "turn_id": tid_a, "status": "completed", "native_session_id": "ns_a"}, "mac1", "c1")

        # 写入 Bot 级后台任务事件（turn_id == ""），验证按会话查询不吞掉
        repo.record_job_observation(
            bot_id=bot_id, node_id="mac1", job_id="job_1", revision=1,
            snapshot={"title": "索引任务", "status": "running", "counts": {"total": 10}},
            event_id="ev_job_1",
        )

        # 新建会话 B
        ok_b1, res_b1 = hub.start_turn(bot_id, "会话B巡检", session_id=None)
        assert ok_b1
        sid_b = res_b1["session_id"]
        tid_b = res_b1["turn"]["turn_id"]
        repo.append_event(bot_id=bot_id, turn_id=tid_b, event_type="assistant_message", payload={"text": "B专属内容"}, session_id=sid_b)

        # 1) 按会话 tail=1 + before_seq 向上翻页无遗漏、无重复、无 B 污染，且保留 Bot 级 job_update
        tail_a = repo.list_events(bot_id, limit=200, session_id=sid_a, tail=True)
        assert len(tail_a) == 200
        assert all(e["session_id"] in (sid_a, None) for e in tail_a)
        assert any(e["event_type"] == "job_update" for e in tail_a)
        older_a = repo.list_events(bot_id, before_seq=tail_a[0]["seq_id"], limit=200, session_id=sid_a)
        assert len(older_a) == 200
        assert older_a[-1]["seq_id"] < tail_a[0]["seq_id"]
        assert all(e["session_id"] in (sid_a, None) for e in older_a)

        # 2) 总管工具：list_bot_sessions（只读）、get_bot_progress(session_id=A) 超过 1000 条仍精确返回 A 最新 N 条且不混 B
        mgr = PcCliManager(hub=hub, config={})
        list_res = mgr.execute_tool("list_bot_sessions", {"bot_id": bot_id}, [])
        assert list_res["ok"] is True
        assert len(list_res["sessions"]) == 2

        prog_a = mgr.execute_tool("get_bot_progress", {"bot_id": bot_id, "session_id": sid_a, "limit": 10}, [])
        assert prog_a["session_id"] == sid_a
        assert prog_a["session_title"] == "会话A排障"
        assert len(prog_a["recent_events"]) == 10
        assert all(e["session_id"] == sid_a for e in prog_a["recent_events"])
        assert "会话B巡检" not in prog_a["session_summary"]

        # 3) 中止授权核对 session_id：当前运行的是 B，指定中止 A 必须拒绝；指定 B 则成功且审批单携带会话信息
        created_apprs = []
        bad_cancel = mgr.execute_tool("request_cancel_turn", {"bot_id": bot_id, "session_id": sid_a, "reason": "误杀测试"}, created_apprs)
        assert bad_cancel["ok"] is False
        ok_cancel = mgr.execute_tool("request_cancel_turn", {"bot_id": bot_id, "session_id": sid_b, "reason": "停止B"}, created_apprs)
        assert ok_cancel["ok"] is True
        appr_b = ok_cancel["approval"]
        assert appr_b["session_id"] == sid_b
        assert appr_b["session_title"] == "会话B巡检"

        # 结束 B，再启动 A；旧授权 appr_b 不可中止新回合 A
        hub.handle_daemon_turn_finished({"bot_id": bot_id, "turn_id": tid_b, "status": "completed", "native_session_id": "ns_b"}, "mac1", "c1")
        disp_a = mgr.execute_tool("dispatch_turn", {"bot_id": bot_id, "prompt": "总管续聊A", "session_id": sid_a}, [])
        assert disp_a["ok"] is True
        assert disp_a["session_id"] == sid_a
        assert sent_msgs[-1]["native_session_id"] == "ns_a"

        # 删除 Bot 授权明确说明涉及全部会话与保留收藏
        del_res = mgr.execute_tool("request_delete_bot", {"bot_id": bot_id, "reason": "清理"}, created_apprs)
        assert del_res["ok"] is True
        assert "全部 2 个历史会话" in del_res["approval"]["summary"]
        assert "独立收藏保留" in del_res["approval"]["summary"]
    finally:
        hub.close()


def test_agy_acp_explicit_resume_failure_does_not_fallback_to_session_new():
    """验收：AGY ACP 显式恢复历史会话失败时，必须报错并停止，绝不静默调用 session/new。"""
    import asyncio
    from lite_agent.features.pc_cli.daemon.adapters.agy_adapter import AgyCliAdapter

    called_methods = []

    class FakeRpc:
        def __init__(self, *args, **kwargs):
            self.last_rx_at = 0.0
            self.is_forwarding_notification = False

        def start(self):
            pass

        async def call(self, method, params, timeout=30.0):
            called_methods.append(method)
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/load":
                raise RuntimeError("session not found")
            if method == "session/new":
                raise AssertionError("显式恢复失败时严禁静默降级到 session/new")
            return {}

        async def stop(self):
            pass

    class FakeProc:
        returncode = None

    async def _run():
        import lite_agent.features.pc_cli.daemon.adapters.agy_adapter as agy_mod

        adapter = AgyCliAdapter(executable="agy", env={}, prefer_acp=True)
        orig_build = adapter.build_acp_args
        orig_exec = asyncio.create_subprocess_exec
        orig_rpc = agy_mod.StdioJsonRpcClient
        orig_kill = agy_mod.kill_process_tree

        async def fake_exec(*args, **kwargs):
            return FakeProc()

        async def fake_kill(_proc):
            pass

        events = []

        async def on_ev(etype, payload):
            events.append((etype, payload))

        adapter.build_acp_args = lambda **kw: ["agy", "acp"]
        asyncio.create_subprocess_exec = fake_exec
        agy_mod.StdioJsonRpcClient = FakeRpc
        agy_mod.kill_process_tree = fake_kill
        try:
            res = await adapter._run_acp_turn(
                bot_id="b1",
                turn_id="t1",
                cwd=".",
                prompt="继续刚才的工作",
                native_session_id="12345678-1234-1234-1234-123456789abc",
                approval_mode="auto",
                model=None,
                on_event=on_ev,
                on_approval=None,
            )
            assert res.status == "failed"
            assert "无法恢复历史会话" in (res.error or "")
            assert "session/load" in called_methods
            assert "session/new" not in called_methods
        finally:
            adapter.build_acp_args = orig_build
            asyncio.create_subprocess_exec = orig_exec
            agy_mod.StdioJsonRpcClient = orig_rpc
            agy_mod.kill_process_tree = orig_kill

    asyncio.run(_run())


def test_pre_migration_backup_captures_true_original_db_and_rejects_corrupt_bak():
    """返修验收 P1-5：备份在任何 DDL/DML 之前完成；任何已存在同名备份（仅 cwd/native/prompt 不同或损坏）均保留原件并中止迁移。"""
    import shutil
    import sqlite3

    def _init_legacy_db(path: str, *, cwd: str = "/current", native_sid: str = "ns1", prompt: str = "CURRENT") -> None:
        c = sqlite3.connect(path)
        c.executescript(
            f"""
            CREATE TABLE cli_bots (
                bot_id TEXT PRIMARY KEY, name TEXT NOT NULL, node_id TEXT NOT NULL, engine TEXT NOT NULL,
                cwd TEXT NOT NULL, approval_mode TEXT NOT NULL DEFAULT 'auto',
                execution_mode TEXT NOT NULL DEFAULT 'agent', reasoning_effort TEXT NOT NULL DEFAULT '',
                model TEXT, system_prompt TEXT NOT NULL DEFAULT '',
                native_session_id TEXT, status TEXT NOT NULL DEFAULT 'idle',
                last_summary TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            CREATE TABLE cli_turns (
                turn_id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, prompt TEXT NOT NULL,
                input_source TEXT NOT NULL DEFAULT 'text', status TEXT NOT NULL DEFAULT 'queued',
                started_at INTEGER NOT NULL, finished_at INTEGER, error_message TEXT
            );
            CREATE TABLE cli_events (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                event_type TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{{}}', created_at INTEGER NOT NULL
            );
            INSERT INTO cli_bots VALUES ('b1','Bot1','n1','codex','{cwd}','auto','agent','',NULL,'','{native_sid}','idle','',0,100,200);
            INSERT INTO cli_turns VALUES ('t1','b1','{prompt}','text','running',100,NULL,NULL);
            INSERT INTO cli_turns VALUES ('t2','b1','p2','text','running',200,NULL,NULL);
            INSERT INTO cli_events VALUES (1,'b1','t1','turn_status','{{"status":"completed","native_session_id":"{native_sid}"}}',150);
            """
        )
        c.commit()
        c.close()

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "orig_legacy.db")
        _init_legacy_db(db_path, cwd="/current", native_sid="ns1", prompt="CURRENT")
        bak_path = f"{db_path}.pre_sessions_migration.bak"

        # 1a) 仅 cwd 不同、仅 native_session_id 不同、仅 prompt 不同的同名旧备份，均必须保留原件并中止迁移
        for label, overrides, check_sql, expected_bak_val in [
            ("cwd_diff", {"cwd": "/stale"}, "SELECT cwd FROM cli_bots WHERE bot_id='b1'", "/stale"),
            ("native_diff", {"native_sid": "ns_stale"}, "SELECT native_session_id FROM cli_bots WHERE bot_id='b1'", "ns_stale"),
            ("prompt_diff", {"prompt": "UNRELATED"}, "SELECT prompt FROM cli_turns WHERE turn_id='t1'", "UNRELATED"),
        ]:
            _init_legacy_db(bak_path, **overrides)
            try:
                raised = False
                try:
                    PcCliRepository(db_path)
                except RuntimeError as exc:
                    raised = "已存在" in str(exc) or "备份" in str(exc)
                assert raised is True, f"{label} 应阻断迁移"
                chk_bak = sqlite3.connect(bak_path)
                try:
                    assert chk_bak.execute(check_sql).fetchone()[0] == expected_bak_val
                finally:
                    chk_bak.close()
                chk_orig = sqlite3.connect(db_path)
                try:
                    tables = {r[0] for r in chk_orig.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    assert "cli_sessions" not in tables
                finally:
                    chk_orig.close()
            finally:
                os.remove(bak_path)

        # 1b) 损坏的同名备份，同样必须明确报错并停止迁移，源库不被改写
        with open(bak_path, "wb") as f:
            f.write(b"not a valid sqlite file")
        try:
            raised = False
            try:
                PcCliRepository(db_path)
            except RuntimeError as exc:
                raised = "已存在" in str(exc) or "备份" in str(exc)
            assert raised is True
            chk_orig = sqlite3.connect(db_path)
            try:
                tables = {r[0] for r in chk_orig.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                assert "cli_sessions" not in tables
            finally:
                chk_orig.close()
        finally:
            os.remove(bak_path)

        # 2) 移走异常备份后正常启动：备份快照必须是升级前原始旧库，且迁移后 get_bot 正常可用
        repo = PcCliRepository(db_path)
        try:
            assert os.path.exists(bak_path)
            migrated_bot = repo.get_bot("b1")
            assert migrated_bot is not None and migrated_bot["cwd"] == "/current"

            restored_path = os.path.join(tmp, "restored_old.db")
            shutil.copy2(bak_path, restored_path)
            bak_conn = sqlite3.connect(restored_path)
            try:
                assert bak_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                bak_tables = {r[0] for r in bak_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                assert "cli_sessions" not in bak_tables
                bak_cols = {r[1] for r in bak_conn.execute("PRAGMA table_info(cli_turns)").fetchall()}
                assert "session_id" not in bak_cols
                assert bak_conn.execute("SELECT prompt FROM cli_turns WHERE turn_id='t1'").fetchone()[0] == "CURRENT"
                assert bak_conn.execute("SELECT cwd FROM cli_bots WHERE bot_id='b1'").fetchone()[0] == "/current"
                assert bak_conn.execute("SELECT native_session_id FROM cli_bots WHERE bot_id='b1'").fetchone()[0] == "ns1"
                assert bak_conn.execute("SELECT seq_id FROM cli_events WHERE turn_id='t1'").fetchone()[0] == 1
                running_cnt = bak_conn.execute("SELECT COUNT(*) FROM cli_turns WHERE status = 'running'").fetchone()[0]
                assert running_cnt == 2
            finally:
                bak_conn.close()
        finally:
            repo.close()

        # 3) 重复启动已迁移库：幂等跳过备份，不报错
        repo_again = PcCliRepository(db_path)
        try:
            assert repo_again.get_bot("b1")["cwd"] == "/current"
        finally:
            repo_again.close()


def test_cwd_change_resets_default_and_blocks_incompatible_session_resume():
    """返修验收 P1-6：修改 Bot cwd 自动断开默认续接，显式恢复旧目录会话被阻止；切回原目录可恢复。"""
    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    sent_starts = []
    try:
        hub.handle_daemon_hello("c1", lambda m: sent_starts.append(m) if m.get("type") == "turn.start" else None, {
            "node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/w1", "/w2"],
        })
        ok_b, b_res = hub.create_bot(name="CwdBot", node_id="mac1", engine="codex", cwd="/w1")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        ok_t1, t1 = hub.start_turn(bot_id, "in w1", session_id=None)
        assert ok_t1
        sid_w1 = t1["session_id"]
        hub.handle_daemon_turn_finished({"bot_id": bot_id, "turn_id": t1["turn"]["turn_id"], "status": "completed", "native_session_id": "ns_w1"}, "mac1", "c1")

        # 修改 cwd 到 /w2：自动断开默认续接
        ok_u, u_res = hub.update_bot(bot_id, cwd="/w2")
        assert ok_u
        assert u_res["bot"]["active_session_id"] is None
        assert u_res["bot"]["native_session_id"] is None

        # 显式恢复 /w1 的旧会话必须被拒绝
        ok_bad, bad_res = hub.start_turn(bot_id, "resume w1 in w2", session_id=sid_w1)
        assert ok_bad is False
        assert "目录" in bad_res["error"]

        # 切回 /w1 后可以恢复
        ok_back, _ = hub.update_bot(bot_id, cwd="/w1")
        assert ok_back
        ok_resume, _ = hub.start_turn(bot_id, "resume w1 ok", session_id=sid_w1)
        assert ok_resume is True
        assert sent_starts[-1]["native_session_id"] == "ns_w1"
    finally:
        hub.close()


def test_agy_non_acp_invalid_id_blocked_and_valid_id_passed():
    """返修验收 P1-6：AGY 非 ACP 路径遇到无效 UUID 直接失败，绝不省略 --conversation 新建对话；有效 UUID 正确透传。"""
    import asyncio
    from lite_agent.features.pc_cli.daemon.adapters.agy_adapter import AgyCliAdapter

    adapter = AgyCliAdapter(executable="agy", env={}, prefer_acp=False)
    valid_uuid = "12345678-1234-1234-1234-123456789abc"
    args_ok = adapter.build_args(cwd=".", native_session_id=valid_uuid, approval_mode="auto", execution_mode="agent")
    assert "--conversation" in args_ok and valid_uuid in args_ok

    async def _run():
        events = []

        async def on_ev(et, pl):
            events.append((et, pl))

        res = await adapter.run_turn(
            bot_id="b1", turn_id="t1", cwd=".", prompt="hi",
            native_session_id="not-a-valid-uuid", approval_mode="auto", model=None,
            on_event=on_ev, execution_mode="agent",
        )
        assert res.status == "failed"
        assert "无效" in (res.error or "")
        assert any(et == "error" for et, _ in events)

    asyncio.run(_run())


def test_http_cancel_route_expected_turn_id_and_51_plus_sessions_pagination():
    """返修验收 P1-4 & P2：普通中止接口校验 expected_turn_id 防误杀；55 个会话分页完整且稳定排序。"""
    import io
    import json
    from urllib.parse import urlparse
    from lite_agent.features.pc_cli.routes import handle_bots_sub_dispatch

    repo = PcCliRepository(":memory:")
    hub = PcCliHub(repo=repo)
    try:
        hub.handle_daemon_hello("c1", lambda _: None, {"node_id": "mac1", "engines": ["codex"], "workspace_roots": ["/w"]})
        ok_b, b_res = hub.create_bot(name="ManySessBot", node_id="mac1", engine="codex", cwd="/w")
        assert ok_b
        bot_id = b_res["bot"]["bot_id"]

        # 1) 创建 55 个会话验证分页
        created_sids = []
        for i in range(55):
            ok_t, res_t = hub.start_turn(bot_id, f"会话-{i+1}", session_id=None)
            assert ok_t
            created_sids.append(res_t["session_id"])
            hub.handle_daemon_turn_finished(
                {"bot_id": bot_id, "turn_id": res_t["turn"]["turn_id"], "status": "completed", "native_session_id": f"ns_{i+1}"},
                "mac1", "c1",
            )

        ok_p1, p1 = hub.list_bot_sessions(bot_id, limit=50, offset=0)
        assert ok_p1 and len(p1["sessions"]) == 50 and p1["total"] == 55 and p1["has_more"] is True
        ok_p2, p2 = hub.list_bot_sessions(bot_id, limit=50, offset=50)
        assert ok_p2 and len(p2["sessions"]) == 5 and p2["total"] == 55 and p2["has_more"] is False
        all_ids = [s["session_id"] for s in p1["sessions"]] + [s["session_id"] for s in p2["sessions"]]
        assert len(set(all_ids)) == 55

        # 2) 启动新回合，测试 HTTP /cancel 携带过期 expected_turn_id 被拒、携带正确 ID 成功
        ok_live, live_t = hub.start_turn(bot_id, "live-run", session_id=created_sids[0])
        assert ok_live
        live_tid = live_t["turn"]["turn_id"]

        class FakeHandler:
            def __init__(self, body_bytes: bytes):
                self.command = "POST"
                self.headers = {"Content-Length": str(len(body_bytes))}
                self.rfile = io.BytesIO(body_bytes)
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, code):
                self.status = code

            def send_header(self, k, v):
                pass

            def end_headers(self):
                pass

        h_stale = FakeHandler(json.dumps({"expected_turn_id": "turn_old_999"}).encode("utf-8"))
        handle_bots_sub_dispatch(h_stale, urlparse(f"/agent/api/v1/pc-cli/bots/{bot_id}/cancel"), hub)
        assert h_stale.status == 400
        assert repo.get_active_turn_for_bot(bot_id)["turn_id"] == live_tid

        h_ok = FakeHandler(json.dumps({"expected_turn_id": live_tid}).encode("utf-8"))
        handle_bots_sub_dispatch(h_ok, urlparse(f"/agent/api/v1/pc-cli/bots/{bot_id}/cancel"), hub)
        assert h_ok.status == 200
    finally:
        hub.close()
