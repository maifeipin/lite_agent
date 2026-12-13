"""
PC CLI LLM 总管模块 (features.pc_cli.manager).
- 复用 conf.d/llm.json 只读模型快照 (build_model_snapshot)，支持请求级模型切换，绝不修改配置文件。
- 三权分立工具集：
  1. 只读类：list_nodes / list_bots / get_bot_progress / get_dashboard_stats（直接执行）
  2. 创建/派发类：create_bot / dispatch_turn（经 Hub 白名单校验执行）
  3. 高危类：request_delete_bot / request_cancel_turn（严禁直接执行，强制生成 pending 审批单供手机确认）
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from lite_agent.core.model_management import build_model_snapshot
from lite_agent.features.pc_cli.contracts import ApprovalType
from lite_agent.features.pc_cli.hub import PcCliHub, SESSION_UNSET
from lite_agent.features.pc_cli.stats import collect_dashboard_stats

logger = logging.getLogger("features.pc_cli.manager")

_SYSTEM_PROMPT = (
    "你是 Lite Agent 多 PC CLI (Codex / AGY) 手机总管助理。\n"
    "职责：帮助用户查看在线 PC 节点、创建或调度 Bot、查询会话历史、汇总执行进度与统计看板。\n"
    "安全与工作流铁律：\n"
    "1. 你没有直接删除 Bot 或强杀回合的权限；若用户要求删除 Bot 或中止任务，"
    "必须调用 request_delete_bot 或 request_cancel_turn 发起授权单，并提醒用户在手机确认。\n"
    "2. request_delete_bot 会删除整个 Bot 及其全部历史会话（独立知识库收藏保留）；严禁将删除单个会话的要求映射为删除 Bot。\n"
    "3. 创建 Bot 前必须先调用 list_nodes 与 list_node_dirs 核对目标节点在线状态、可用引擎与真实存在的目录；"
    "严禁凭空编造不存在的子目录路径（如找不到合适子目录，直接使用白名单根目录或先向用户确认）。\n"
    "4. 每个 Bot 支持多会话：可用 list_bot_sessions 查看会话列表（只读，不改变默认派发目标）；"
    "若用户指定历史会话但同名或指代不清，先列候选向用户确认，绝不猜测或静默转投。\n"
    "5. 若用户的建 Bot 指令缺少关键上下文（目标任务、数据来源或工作目录不明确），先用 1~2 句简洁追问确认，再调用 create_bot。\n"
    "6. 回复简洁清晰，使用中文。"
)

MANAGER_TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_nodes",
            "description": "获取所有 PC 节点（Windows/macOS）在线状态、可用引擎及白名单工作根目录。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_node_dirs",
            "description": "浏览指定在线 PC 节点白名单内的真实存在子目录列表，创建 Bot 前用于核实工作目录存在性。",
            "parameters": {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "目标 PC 节点 ID"},
                    "path": {"type": "string", "description": "可选：要展开浏览的白名单目录绝对路径，留空则返回白名单根目录列表"},
                    "limit": {"type": "integer", "description": "返回目录条目上限，默认 50，最大 80"},
                },
                "required": ["node_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_bots",
            "description": "获取所有已创建的 PC CLI Bot 列表、所属节点、状态与最新进度摘要。",
            "parameters": {
                "type": "object",
                "properties": {
                    "include_archived": {"type": "boolean", "description": "是否包含已归档 Bot"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_bot_sessions",
            "description": "只读列出指定 Bot 的历史会话清单（含内部 session_id、标题、轮数、最近活动时间、运行中与当前激活标记），不会改变默认派发目标。",
            "parameters": {
                "type": "object",
                "properties": {
                    "bot_id": {"type": "string", "description": "Bot ID"},
                    "limit": {"type": "integer", "description": "返回会话上限，默认 20，最大 100"},
                    "offset": {"type": "integer", "description": "分页偏移量，默认 0"},
                },
                "required": ["bot_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_bot_progress",
            "description": "获取指定 Bot 某个会话最近若干条事件日志，用于汇总进度或定位报错。未指定 session_id 时优先查运行中回合所属会话，其次查服务端激活会话。",
            "parameters": {
                "type": "object",
                "properties": {
                    "bot_id": {"type": "string", "description": "Bot ID"},
                    "session_id": {"type": "string", "description": "可选：指定要查询的会话 ID"},
                    "limit": {"type": "integer", "description": "返回最近条数，默认 20"},
                },
                "required": ["bot_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_dashboard_stats",
            "description": "获取总体看板统计（节点在线数、Bot 状态分布、近 N 天回合成功率、待审批数与总管消耗）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "统计天数，默认 7"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_bot",
            "description": "在指定在线 PC 上创建一个新的 Codex 或 AGY Bot。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Bot 名称"},
                    "node_id": {"type": "string", "description": "目标 PC 节点 ID"},
                    "engine": {"type": "string", "enum": ["codex", "agy"], "description": "CLI 引擎"},
                    "cwd": {"type": "string", "description": "目标 PC 工作目录绝对路径"},
                    "approval_mode": {"type": "string", "enum": ["auto", "ask"], "description": "权限模式，默认 auto"},
                    "execution_mode": {"type": "string", "enum": ["agent", "plan", "chat"], "description": "工作模式：agent(读写执行)/plan(规划，Codex 只读沙箱、AGY 拒绝提权)/chat(问答，Codex 只读沙箱、AGY 拒绝提权)，默认 agent"},
                    "reasoning_effort": {"type": "string", "enum": ["", "low", "medium", "high", "xhigh"], "description": "可选思考深度，留空跟随 CLI 默认"},
                    "model": {"type": "string", "description": "可选 CLI 模型覆盖"},
                    "instruction_template": {
                        "type": "string",
                        "enum": ["", "general_dev", "readonly_audit", "bill_analyst", "ops_debugger", "rss_meili_digest"],
                        "description": "可选内置角色约束模板（通用开发规范/只读巡检/账单查询/安全运维排障/RSS与聚合情报专家），留空不套用",
                    },
                    "system_prompt": {
                        "type": "string",
                        "description": "可选 Bot 专属角色定义、上下文说明与约束规则（Markdown 文本，会话首轮自动注入，与目录自带 AGENTS.md 互补）",
                    },
                },
                "required": ["name", "node_id", "engine", "cwd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dispatch_turn",
            "description": "向指定空闲 Bot 下发一条执行指令。session_id 省略时沿用服务端当前激活会话（无激活会话则新建）；显式传 null 表示开启新会话；传具体 session_id 表示续聊该历史会话。",
            "parameters": {
                "type": "object",
                "properties": {
                    "bot_id": {"type": "string", "description": "目标 Bot ID"},
                    "prompt": {"type": "string", "description": "下发给 CLI 的指令文本"},
                    "session_id": {
                        "type": ["string", "null"],
                        "description": "可选：省略沿用当前激活会话；传 null 显式新建会话；传具体 session_id 续聊该历史会话",
                    },
                },
                "required": ["bot_id", "prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_delete_bot",
            "description": "【高危授权】发起删除整个 Bot 及其全部历史会话的审批单（独立收藏保留；不会直接删除，需用户在手机确认后执行）。严禁用于单会话删除请求。",
            "parameters": {
                "type": "object",
                "properties": {
                    "bot_id": {"type": "string", "description": "拟删除的 Bot ID"},
                    "reason": {"type": "string", "description": "删除原因说明"},
                },
                "required": ["bot_id", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_cancel_turn",
            "description": "【高危授权】发起中止指定 Bot 当前运行回合的审批单（需用户在手机确认后执行）。若指定 session_id 且与实际运行回合所属会话不符则拒绝。",
            "parameters": {
                "type": "object",
                "properties": {
                    "bot_id": {"type": "string", "description": "目标 Bot ID"},
                    "reason": {"type": "string", "description": "中止原因说明"},
                    "session_id": {"type": "string", "description": "可选：核对要中止的会话 ID，避免误杀其他会话"},
                },
                "required": ["bot_id", "reason"],
            },
        },
    },
]


def _serialize_tool_output(out: Dict[str, Any], max_chars: int = 8000) -> str:
    """按条目优雅裁剪过大的工具返回结果，确保回传给模型的 content 始终是合法 JSON。"""
    raw = json.dumps(out, ensure_ascii=False)
    if len(raw) <= max_chars:
        return raw

    trimmed = dict(out)
    for list_key in ("entries", "recent_events", "sessions", "bots", "nodes"):
        items = trimmed.get(list_key)
        if isinstance(items, list) and items:
            cur = list(items)
            trimmed["total_count"] = trimmed.get("total_entries", len(cur))
            trimmed["truncated"] = True
            while cur and len(json.dumps({**trimmed, list_key: cur}, ensure_ascii=False)) > max_chars:
                cur = cur[: max(0, len(cur) // 2 if len(cur) > 1 else 0)]
            trimmed[list_key] = cur
            candidate = json.dumps(trimmed, ensure_ascii=False)
            if len(candidate) <= max_chars:
                return candidate

    base_obj = {"ok": bool(out.get("ok", True)), "truncated": True, "preview": ""}
    best = json.dumps(base_obj, ensure_ascii=False)
    if len(best) > max_chars:
        return "{}"[:max_chars]

    lo, hi = 0, min(len(raw), max_chars)
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = json.dumps({**base_obj, "preview": raw[:mid]}, ensure_ascii=False)
        if len(cand) <= max_chars:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


class PcCliManager:
    """复用 conf.d/llm.json 模型切换与受控三权分立工具集的 AI 总管。"""

    def __init__(
        self,
        *,
        hub: PcCliHub,
        config: Dict[str, Any],
        gateway: Optional[Any] = None,
        router: Optional[Any] = None,
        default_model: str = "",
    ):
        self.hub = hub
        self.config = config or {}
        self.gateway = gateway
        self.router = router or getattr(gateway, "router", None)
        self.default_model = default_model

    def list_models(self) -> Dict[str, Any]:
        """返回 conf.d/llm.json 脱敏模型目录快照（只读，不含 API Key）。"""
        snap = build_model_snapshot(self.config)
        models = snap.get("models") or []
        available_names = {m["name"] for m in models}
        defaults = snap.get("defaults") or {}
        configured_default = self.default_model if (not available_names or self.default_model in available_names) else ""
        default_name = configured_default or defaults.get("default_model") or (models[0]["name"] if models else "")
        return {
            "models": models,
            "default_model": default_name,
            "apply_scope": "请求级切换，不修改 conf.d/llm.json",
        }

    def execute_tool(self, name: str, args: Dict[str, Any], created_approvals: List[Dict[str, Any]]) -> Dict[str, Any]:
        """执行单个受控工具；高危删除/中止强制走审批单，绝不直接执行。"""
        if name == "list_nodes":
            return {"nodes": self.hub.list_nodes()}

        if name == "list_node_dirs":
            node_id = str(args.get("node_id") or "").strip()
            path = str(args.get("path") or "").strip()
            try:
                limit = max(1, min(int(args.get("limit") or 50), 80))
            except (TypeError, ValueError):
                limit = 50
            ok, res = self.hub.list_node_dirs(node_id=node_id, path=path)
            if not ok:
                return {"ok": False, **res}
            entries = list(res.get("entries") or [])
            return {
                "ok": True,
                "node_id": res.get("node_id", node_id),
                "path": res.get("path", path),
                "entries": entries[:limit],
                "total_entries": len(entries),
                "truncated": len(entries) > limit,
            }

        if name == "list_bots":
            return {"bots": self.hub.list_bots(include_archived=bool(args.get("include_archived", False)))}

        if name == "list_bot_sessions":
            bot_id = str(args.get("bot_id") or "").strip()
            try:
                limit = max(1, min(int(args.get("limit") or 20), 100))
            except (TypeError, ValueError):
                limit = 20
            try:
                offset = max(0, int(args.get("offset") or 0))
            except (TypeError, ValueError):
                offset = 0
            ok, res = self.hub.list_bot_sessions(bot_id, limit=limit, offset=offset)
            return {"ok": ok, **res}

        if name == "get_bot_progress":
            bot_id = str(args.get("bot_id") or "").strip()
            bot = self.hub.repo.get_bot(bot_id)
            if not bot:
                return {"error": f"Bot '{bot_id}' 不存在"}
            limit = max(1, min(int(args.get("limit") or 20), 100))
            req_sid = str(args.get("session_id") or "").strip() if args.get("session_id") is not None else ""
            target_session: Optional[Dict[str, Any]] = None

            if req_sid:
                target_session = self.hub.repo.get_session(req_sid)
                if not target_session or target_session["bot_id"] != bot_id:
                    return {"error": f"会话 '{req_sid}' 不存在或不属于 Bot '{bot_id}'"}
            else:
                active_turn = self.hub.repo.get_active_turn_for_bot(bot_id)
                if active_turn and active_turn.get("session_id"):
                    target_session = self.hub.repo.get_session(active_turn["session_id"])
                elif bot.get("active_session_id"):
                    target_session = self.hub.repo.get_session(bot["active_session_id"])

            if target_session:
                sid = target_session["session_id"]
                recent = self.hub.repo.list_recent_events(bot_id, limit=limit, session_id=sid)
                sess_summary = self.hub.repo.get_session_last_summary(bot_id, sid)
                bot_view = dict(bot)
                bot_view["last_summary"] = sess_summary
                return {
                    "bot": bot_view,
                    "session_id": sid,
                    "session_title": target_session.get("title") or "",
                    "session_summary": sess_summary,
                    "session": target_session,
                    "recent_events": recent,
                }

            # 无激活会话时，仅在存在未迁移旧事件时保留兼容回退并显式标注，否则明确返回无激活会话
            all_sessions = self.hub.repo.list_sessions(bot_id, limit=5)
            if not all_sessions:
                legacy_recent = self.hub.repo.list_recent_events(bot_id, limit=limit)
                if legacy_recent:
                    return {
                        "bot": bot,
                        "session_id": None,
                        "session_title": "",
                        "session_summary": bot.get("last_summary") or "",
                        "legacy_unmigrated": True,
                        "recent_events": legacy_recent,
                    }
            return {
                "bot": {**bot, "last_summary": ""},
                "session_id": None,
                "session_title": "",
                "session_summary": "",
                "notice": "当前 Bot 没有激活会话（已重置或尚未发送消息），可先调用 list_bot_sessions 查看历史会话。",
                "recent_events": [],
            }

        if name == "get_dashboard_stats":
            days = int(args.get("days") or 7)
            return collect_dashboard_stats(self.hub, days=days)

        if name == "create_bot":
            node_id = str(args.get("node_id") or "").strip()
            cwd = str(args.get("cwd") or "").strip()
            if not self.hub.is_node_online(node_id):
                return {"ok": False, "error": f"目标 PC 节点 '{node_id}' 当前不在线，无法创建 Bot"}
            if not cwd:
                return {"ok": False, "error": "工作目录 cwd 不能为空"}
            dir_ok, dir_res = self.hub.list_node_dirs(node_id=node_id, path=cwd)
            if not dir_ok:
                reason = str(dir_res.get("error") or "目录不可访问")
                return {
                    "ok": False,
                    "error": f"目标节点目录校验未通过 ({reason})，请先调用 list_node_dirs 选择真实存在的目录后再创建 Bot",
                }
            ok, res = self.hub.create_bot(
                name=str(args.get("name") or ""),
                node_id=node_id,
                engine=str(args.get("engine") or ""),
                cwd=cwd,
                approval_mode=str(args.get("approval_mode") or "auto"),
                execution_mode=str(args.get("execution_mode") or "agent"),
                reasoning_effort=str(args.get("reasoning_effort") or ""),
                model=args.get("model"),
                system_prompt=str(args.get("system_prompt") or ""),
                instruction_template=str(args.get("instruction_template") or ""),
            )
            return {"ok": ok, **res}

        if name == "dispatch_turn":
            req_session_id = args["session_id"] if "session_id" in args else SESSION_UNSET
            ok, res = self.hub.start_turn(
                bot_id=str(args.get("bot_id") or ""),
                prompt=str(args.get("prompt") or ""),
                input_source="llm_manager",
                session_id=req_session_id,
            )
            if ok:
                sess = res.get("session") or {}
                turn = res.get("turn") or {}
                return {
                    "ok": True,
                    "bot_id": str(args.get("bot_id") or ""),
                    "session_id": res.get("session_id") or turn.get("session_id"),
                    "session_title": sess.get("title") or "",
                    "turn_id": turn.get("turn_id"),
                    **res,
                }
            return {"ok": False, **res}

        if name == "request_delete_bot":
            bot_id = str(args.get("bot_id") or "")
            reason = str(args.get("reason") or "AI 总管建议清理").strip()
            bot = self.hub.repo.get_bot(bot_id)
            if not bot:
                return {"ok": False, "error": f"Bot '{bot_id}' 不存在"}
            sessions = self.hub.repo.list_sessions(bot_id, limit=200)
            sess_count = len(sessions)
            scope_note = f"将删除该 Bot 下的全部 {sess_count} 个历史会话与日志（已保存的独立收藏保留）"
            appr = self.hub.repo.create_approval(
                bot_id=bot_id,
                turn_id=None,
                tool_name="delete_bot",
                summary=f"删除 Bot [{bot['name']}] ({bot['node_id']}/{bot['engine']}，{scope_note}): {reason}",
                raw_request={"bot_id": bot_id, "reason": reason, "session_count": sess_count},
                approval_type=ApprovalType.BOT_DELETE.value,
                requested_by="llm_manager",
            )
            created_approvals.append(appr)
            self.hub._broadcast_clients({"type": "approval.created", "approval": appr})
            self.hub._notify(f"AI 总管发起删除授权 ({bot['name']})", appr["summary"], kind="approval", bot_id=bot_id)
            return {"ok": True, "status": "pending_approval", "approval": appr}

        if name == "request_cancel_turn":
            bot_id = str(args.get("bot_id") or "")
            reason = str(args.get("reason") or "AI 总管建议中止").strip()
            req_sid = str(args.get("session_id") or "").strip() if args.get("session_id") is not None else ""
            bot = self.hub.repo.get_bot(bot_id)
            if not bot:
                return {"ok": False, "error": f"Bot '{bot_id}' 不存在"}
            active = self.hub.repo.get_active_turn_for_bot(bot_id)
            if not active:
                return {"ok": False, "error": "该 Bot 当前没有运行中的回合"}
            active_sid = active.get("session_id") or ""
            if req_sid and req_sid != active_sid:
                return {
                    "ok": False,
                    "error": f"指定会话 '{req_sid}' 与当前实际运行回合所属会话 '{active_sid or '未知'}' 不符，拒绝发起误中止授权",
                }
            sess = self.hub.repo.get_session(active_sid) if active_sid else None
            sess_title = (sess.get("title") or "") if sess else ""
            sess_tag = f" [会话: {sess_title[:24]} ({active_sid[-6:]})]" if active_sid else ""
            appr = self.hub.repo.create_approval(
                bot_id=bot_id,
                turn_id=active["turn_id"],
                tool_name="cancel_turn",
                summary=f"中止 Bot [{bot['name']}]{sess_tag} 当前回合: {reason}",
                raw_request={
                    "bot_id": bot_id,
                    "turn_id": active["turn_id"],
                    "session_id": active_sid or None,
                    "session_title": sess_title,
                    "reason": reason,
                },
                approval_type=ApprovalType.TURN_CANCEL.value,
                requested_by="llm_manager",
            )
            created_approvals.append(appr)
            self.hub._broadcast_clients({"type": "approval.created", "approval": appr})
            self.hub._notify(f"AI 总管发起中止授权 ({bot['name']})", appr["summary"], kind="approval", bot_id=bot_id)
            return {"ok": True, "status": "pending_approval", "approval": appr}

        return {"ok": False, "error": f"未授权的工具: {name}"}

    def chat(
        self,
        message: str,
        *,
        model_name: str = "",
        history: Optional[List[Dict[str, str]]] = None,
        max_tool_rounds: int = 4,
    ) -> Tuple[bool, Dict[str, Any]]:
        message = (message or "").strip()
        if not message:
            return False, {"error": "消息不能为空"}
        if self.gateway is None:
            return False, {"error": "宿主未配置 LLMGateway，无法启用 AI 总管"}

        catalog = self.list_models()
        available_names = {m["name"] for m in catalog["models"]}
        selected_model = (model_name or "").strip() or catalog["default_model"]
        if available_names and selected_model not in available_names:
            return False, {"error": f"模型 '{selected_model}' 不在 conf.d/llm.json 已配置目录中"}

        messages: List[Dict[str, Any]] = [{"role": "system", "content": _SYSTEM_PROMPT}]
        for h in (history or [])[-12:]:
            role = h.get("role")
            content = str(h.get("content") or "")
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": message})

        tool_trace: List[Dict[str, Any]] = []
        created_approvals: List[Dict[str, Any]] = []
        total_tokens = 0
        final_reply = ""

        # 宿主模型网关规范 (D03): 真实 Agent 的 LLMGateway.router 为 None，
        # 需显式从宿主 Router（或真实 LLMGateway 缺少 router 时基于配置构建的 ModelRouter）解析 invoker 与 provider，并纳入统一异常捕获
        try:
            invoker = None
            provider = ""
            router = self.router or getattr(self.gateway, "router", None)
            if router is None and self.config and type(self.gateway).__name__ == "LLMGateway":
                from lite_agent.core.model_router import ModelRouter

                router = ModelRouter(self.config)
                self.router = router
            if router is not None:
                if hasattr(router, "get_invoker"):
                    try:
                        invoker = router.get_invoker(selected_model, timeout=60.0)
                    except TypeError:
                        invoker = router.get_invoker(selected_model)
                if hasattr(router, "get_driver"):
                    provider = router.get_driver(selected_model) or ""
                elif invoker is not None and hasattr(invoker, "provider"):
                    provider = getattr(invoker, "provider", "") or ""
        except Exception as e:
            return False, {"error": f"调用模型 '{selected_model}' 失败: {e}"}

        invoke_kwargs: Dict[str, Any] = {
            "tools": MANAGER_TOOLS_SCHEMA,
            "model": selected_model,
            "role": "pc_cli_manager",
        }
        if invoker is not None:
            invoke_kwargs["invoker"] = invoker
        if provider:
            invoke_kwargs["provider"] = provider

        for _ in range(max(1, min(max_tool_rounds, 6))):
            try:
                res = self.gateway.invoke_sync(messages, **invoke_kwargs)
            except Exception as e:
                return False, {"error": f"调用模型 '{selected_model}' 失败: {e}"}

            total_tokens += int(res.get("usage_total") or 0)
            content = str(res.get("content") or "")
            tool_calls = res.get("tool_calls") or []

            if not tool_calls:
                final_reply = content
                break

            normalized_tool_calls: List[Dict[str, Any]] = []
            parsed_calls: List[Tuple[str, str, Dict[str, Any]]] = []
            for idx, tc in enumerate(tool_calls):
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tname = str(fn.get("name") or tc.get("name") or "")
                tc_id = str(tc.get("id") or f"call_{idx}_{tname}")
                raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments")
                if isinstance(raw_args, str):
                    args_str = raw_args
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                    except Exception:
                        parsed_args = {}
                elif isinstance(raw_args, dict):
                    parsed_args = raw_args
                    args_str = json.dumps(raw_args, ensure_ascii=False)
                else:
                    parsed_args = {}
                    args_str = "{}"

                norm_tc: Dict[str, Any] = {
                    "id": tc_id,
                    "type": "function",
                    "function": {
                        "name": tname,
                        "arguments": args_str,
                    },
                }
                provider_metadata = tc.get("provider_metadata")
                if isinstance(provider_metadata, dict) and provider_metadata:
                    norm_tc["provider_metadata"] = dict(provider_metadata)
                normalized_tool_calls.append(norm_tc)
                parsed_calls.append((tc_id, tname, parsed_args))

            messages.append({
                "role": "assistant",
                "content": content,
                "tool_calls": normalized_tool_calls,
            })

            for tc_id, tname, parsed_args in parsed_calls:
                out = self.execute_tool(tname, parsed_args, created_approvals)
                tool_trace.append({"tool": tname, "args": parsed_args, "result": out})
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": tname,
                    "content": _serialize_tool_output(out, max_chars=8000),
                })
        else:
            final_reply = "已执行完受控工具轮次，请查看上方工具执行记录与待审批卡片。"

        self.hub.repo.record_manager_usage(
            model_name=selected_model,
            tokens_used=total_tokens,
            tool_calls=len(tool_trace),
        )
        return True, {
            "reply": final_reply,
            "model": selected_model,
            "tool_trace": tool_trace,
            "created_approvals": created_approvals,
            "usage_total": total_tokens,
        }
