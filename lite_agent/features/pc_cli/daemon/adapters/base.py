"""
CLI 引擎统一适配器抽象基类 (daemon.adapters.base).
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

_T = TypeVar("_T")

MAX_OUTPUT_CHARS = 65536
VALID_EXECUTION_MODES = ("agent", "plan", "chat")
VALID_REASONING_EFFORTS = ("", "low", "medium", "high", "xhigh")

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]
ApprovalCallback = Callable[[Dict[str, Any]], Awaitable[str]]


def normalize_execution_mode(mode: Optional[str]) -> str:
    cleaned = str(mode or "agent").strip().lower()
    return cleaned if cleaned in VALID_EXECUTION_MODES else "agent"


def normalize_reasoning_effort(effort: Optional[str]) -> str:
    cleaned = str(effort or "").strip().lower()
    return cleaned if cleaned in VALID_REASONING_EFFORTS else ""


def apply_bot_system_prompt(
    prompt: str,
    system_prompt: Optional[str] = "",
    *,
    native_session_id: Optional[str] = None,
) -> str:
    """在会话首轮（无 native_session_id）时注入 Bot 专属角色/上下文/约束指令，续聊轮次不重复注入。"""
    sp = str(system_prompt or "").strip()
    if not sp or native_session_id:
        return prompt
    return f"<bot_instructions>\n{sp}\n</bot_instructions>\n\n{prompt}"


def apply_execution_mode_prompt(
    prompt: str,
    execution_mode: Optional[str] = "agent",
    reasoning_effort: Optional[str] = "",
    *,
    include_effort_hint: bool = False,
) -> str:
    """统一工作模式与思考深度的轻量提示词前缀抽象（跨引擎复用）。"""
    mode = normalize_execution_mode(execution_mode)
    effort = normalize_reasoning_effort(reasoning_effort)
    prefixes: list[str] = []
    if mode == "plan":
        prefixes.append("[模式: PLAN - 仅进行只读分析并给出清晰实施计划，不要修改文件或执行写入/副作用命令]")
    elif mode == "chat":
        prefixes.append("[模式: CHAT - 纯问答与讨论模式，不要修改文件或执行有副作用的命令]")
    if include_effort_hint and effort:
        prefixes.append(f"[思考深度: {effort} - 请按该深度进行推理与分析]")
    if not prefixes:
        return prompt
    return "\n".join(prefixes) + "\n\n" + prompt


def truncate_text(value: Any, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = value if isinstance(value, str) else str(value or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


class InactivityTimeoutError(asyncio.TimeoutError):
    """子进程连续超过 inactivity_timeout_sec 未产生任何新事件。"""


class PhaseTimeoutError(asyncio.TimeoutError):
    """RPC 建连/建会话等前置阶段超过单步 RPC 超时阈值。"""

    def __init__(self, phase: str, limit_sec: float) -> None:
        super().__init__(f"{phase} timed out after {limit_sec}s")
        self.phase = phase
        self.limit_sec = limit_sec


async def wait_with_inactivity(
    awaitable: Awaitable[_T],
    *,
    inactivity_timeout_sec: float,
    get_last_activity: Callable[[], float],
    is_paused: Optional[Callable[[], bool]] = None,
) -> _T:
    """等待异步任务完成；若非暂停期间连续超过 inactivity_timeout_sec 无活动则抛出 InactivityTimeoutError。"""
    task: asyncio.Task[_T] = asyncio.ensure_future(awaitable)
    try:
        while True:
            if task.done():
                return task.result()
            if is_paused and is_paused():
                wait_slice = min(max(inactivity_timeout_sec, 0.05), 1.0)
                await asyncio.wait({task}, timeout=wait_slice)
                continue
            elapsed_idle = time.monotonic() - get_last_activity()
            remaining = inactivity_timeout_sec - elapsed_idle
            if remaining <= 0:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                raise InactivityTimeoutError()
            await asyncio.wait({task}, timeout=remaining)
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        raise


def format_duration_brief(seconds: float) -> str:
    """将秒数格式化为紧凑易读的时长字符串（如 30m、33m17s、2h、0.6s）。"""
    val = max(0.0, float(seconds))
    if val < 10.0 and abs(val - round(val)) >= 0.05:
        return f"{val:.1f}s"
    sec = int(round(val))
    if sec >= 3600:
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        if m == 0 and s == 0:
            return f"{h}h"
        if s == 0:
            return f"{h}h{m}m"
        return f"{h}h{m}m{s}s"
    if sec >= 60:
        m, s = divmod(sec, 60)
        return f"{m}m" if s == 0 else f"{m}m{s}s"
    return f"{sec}s"


def format_turn_timeout_error(
    engine_label: str,
    *,
    kind: str,
    limit_sec: float,
    elapsed_sec: float,
    active_tool: Optional[str] = None,
    last_event: Optional[str] = None,
    phase: Optional[str] = None,
) -> str:
    """生成带根因与现场上下文的超时错误信息（保留'超时'/'已强制终止'关键词）。"""
    elapsed_str = format_duration_brief(elapsed_sec)
    limit_str = format_duration_brief(limit_sec)

    details: list[str] = []
    if kind == "inactivity":
        title = f"{engine_label} 静默超时已强制终止"
        details.append(f"连续 {limit_str} 无新事件")
        details.append(f"总耗时 {elapsed_str}")
    elif kind == "phase":
        title = f"{engine_label} 阶段超时已强制终止"
        if phase:
            details.append(f"阶段: {phase}")
        details.append(f"超时阈值 {limit_str}")
        details.append(f"总耗时 {elapsed_str}")
    else:
        title = f"{engine_label} 回合总超时已强制终止"
        details.append(f"超过上限 {limit_str}")
        details.append(f"总耗时 {elapsed_str}")
        if phase:
            details.append(f"阶段: {phase}")

    if active_tool:
        details.append(f"当前运行工具: {active_tool}")
    elif last_event:
        details.append(f"最后事件: {last_event}")
    elif kind != "phase" and not phase:
        details.append("尚未收到任何事件")

    return f"{title}（{'，'.join(details)}）"


@dataclass
class TurnResult:
    status: str  # "completed" | "cancelled" | "failed"
    native_session_id: Optional[str] = None
    final_text: str = ""
    error: Optional[str] = None


class BaseCliAdapter(ABC):
    """Codex / AGY 等 CLI 引擎的统一异步执行接口。"""

    @abstractmethod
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
        on_approval: Optional[ApprovalCallback] = None,
        execution_mode: str = "agent",
        reasoning_effort: str = "",
    ) -> TurnResult:
        """执行单个用户指令回合，实时回调事件流并返回最终状态。"""

    @abstractmethod
    async def cancel_turn(self, bot_id: str, turn_id: str) -> None:
        """中止指定回合的底层 CLI 子进程树。"""
