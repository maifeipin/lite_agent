"""
Lite Agent 生产唯一主入口 (main.py)。
负责命令行参数解析、应用引导 (App Bootstrap)、通道挂载、信号捕获与生命周期优雅退出。
支持 --mode core (基础内核模式) 与 --mode full (完整生产模式)。
"""

import argparse
import logging
import os
import re
import signal
import sys
import threading
import time
from typing import Dict, Any, List

from lite_agent.agent import Agent
from lite_agent.app.bootstrap import create_app
from lite_agent.app.manifests import FULL_MODE_PLUGINS, CORE_MODE_PLUGINS
from lite_agent.core.constants import is_drill_mode
from lite_agent.core.skill_engine import SkillEngine

logger = logging.getLogger("main")

_EXTERNAL_IM_CHANNELS = ("feishu", "telegram", "dingtalk", "wecom", "wechat")


def _apply_runtime_env_overrides(config: Dict[str, Any], *, drill_mode: bool = False) -> Dict[str, Any]:
    """应用容器化与演练隔离相关的运行时环境变量覆写（不修改磁盘配置文件）。"""
    channels = config.setdefault("channels", {})
    if isinstance(channels, dict):
        api_cfg = channels.setdefault("api", {})
        if isinstance(api_cfg, dict):
            if os.environ.get("LITE_AGENT_API_HOST"):
                api_cfg["host"] = os.environ["LITE_AGENT_API_HOST"].strip()
            if os.environ.get("LITE_AGENT_API_PORT"):
                api_cfg["port"] = int(os.environ["LITE_AGENT_API_PORT"].strip())
        if drill_mode:
            for ch_name in _EXTERNAL_IM_CHANNELS:
                ch_cfg = channels.get(ch_name)
                if isinstance(ch_cfg, dict):
                    ch_cfg["enabled"] = False

    pc_cli_cfg = config.get("pc_cli")
    if isinstance(pc_cli_cfg, dict):
        if os.environ.get("LITE_AGENT_PC_CLI_WS_HOST"):
            pc_cli_cfg["ws_host"] = os.environ["LITE_AGENT_PC_CLI_WS_HOST"].strip()
        if os.environ.get("LITE_AGENT_PC_CLI_WS_PORT"):
            pc_cli_cfg["ws_port"] = int(os.environ["LITE_AGENT_PC_CLI_WS_PORT"].strip())
        if os.environ.get("LITE_AGENT_PC_CLI_DAEMON_TOKEN"):
            pc_cli_cfg["daemon_token"] = os.environ["LITE_AGENT_PC_CLI_DAEMON_TOKEN"].strip()

    if os.environ.get("LITE_AGENT_HTPASSWD_PATH"):
        ht_val = os.environ["LITE_AGENT_HTPASSWD_PATH"].strip()
        config["dashboard_htpasswd_path"] = ht_val
        if isinstance(channels, dict) and isinstance(channels.get("api"), dict):
            channels["api"]["dashboard_htpasswd_path"] = ht_val

    if os.environ.get("MAIL_STATEMENT_PARSER_DIR") or os.environ.get("LITE_AGENT_STATEMENT_DB_PATH"):
        billing_cfg = config.setdefault("billing", {})
        if isinstance(billing_cfg, dict):
            if os.environ.get("MAIL_STATEMENT_PARSER_DIR"):
                billing_cfg["script_dir"] = os.environ["MAIL_STATEMENT_PARSER_DIR"].strip()
            if os.environ.get("LITE_AGENT_STATEMENT_DB_PATH"):
                billing_cfg["statement_db_path"] = os.environ["LITE_AGENT_STATEMENT_DB_PATH"].strip()

    if drill_mode:
        hc_cfg = config.get("hedgedoc")
        if isinstance(hc_cfg, dict):
            hc_cfg["enabled"] = False
        # 隔离演练不携带生产 LLM 密钥：为缺失凭据的 endpoint/model 注入仅占位假密钥，
        # 既允许完整拉起本地 Dashboard/PC CLI Hub/数据库校验，又确保无真实外部凭据。
        llm_cfg = config.get("llm")
        if isinstance(llm_cfg, dict):
            for section in ("endpoints", "models"):
                entries = llm_cfg.get(section)
                if not isinstance(entries, dict):
                    continue
                for entry in entries.values():
                    if not isinstance(entry, dict):
                        continue
                    env_name = str(entry.get("api_key_env") or "").strip()
                    has_env_key = bool(env_name and os.environ.get(env_name, "").strip())
                    has_inline_key = bool(str(entry.get("api_key") or "").strip())
                    if not has_env_key and not has_inline_key:
                        entry["api_key"] = "drill-mode-disabled-no-outbound"

    return config


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lite Agent 运行时宿主",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--mode",
        choices=["core", "full"],
        default=None,
        help="运行模式: core (纯基础内核, 零业务插件与空工具集) 或 full (完整生产模式)",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="指定配置文件路径 (默认查找根目录 config.json 或 LITE_AGENT_CONFIG_FILE)",
    )
    parser.add_argument(
        "--plugins",
        type=str,
        default=None,
        help="显式指定启用的插件列表 (逗号分隔，如 'billing,todo'，空字符串 '' 表示禁用全部业务插件)",
    )
    return parser.parse_args()


def load_config(config_override: str = None) -> dict:
    if config_override:
        os.environ["LITE_AGENT_CONFIG_FILE"] = config_override

    from lite_agent.core.constants import PROJECT_ROOT
    base_dir = PROJECT_ROOT
    config_path = os.environ.get("LITE_AGENT_CONFIG_FILE") or os.path.join(base_dir, "config.json")

    if not os.path.exists(config_path):
        print(f"❌ 找不到配置文件: {config_path}")
        print("💡 请复制 config/examples/agent.json 为 config.json 并修改相关配置")
        sys.exit(1)

    from lite_agent.core import config_loader
    return config_loader.load_config()


def session_cleanup_task(agent: Agent, interval: int = 300, stop_event: threading.Event = None):
    """后台定时清理过期会话的任务。"""
    while stop_event is None or not stop_event.is_set():
        try:
            if stop_event:
                if stop_event.wait(timeout=interval):
                    break
            else:
                time.sleep(interval)
            expired_keys = agent.session_mgr.cleanup_expired()
            if expired_keys:
                agent.cleanup_locks(expired_keys)
        except Exception as e:
            logger.warning(f"清理任务异常: {e}")


def _is_noop_enrich_output(text: str) -> bool:
    """识别 mail_llm_enrich 的纯空转输出（pending=0 且成功/降噪/失败/跳过全为 0）。

    仅当输出**完整等于**已知空转结构时才算空转（re.fullmatch，含数值边界）：
    “📋 待处理 pending 邮件: 0 封 (限量 N)” + “🏁 处理完成: ✅成功 0, 🔕降噪 0, ❌失败 0, ⏭️跳过 0”。
    末尾附带任何额外内容（如 `Error: database unavailable`）或任一计数非零，
    都不匹配、照常推送——异常通知不得被空转过滤吞掉。
    """
    if not isinstance(text, str):
        return False
    return re.fullmatch(
        r"📋 待处理 pending 邮件: 0 封 \(限量 \d+\)\s*"
        r"🏁 处理完成: ✅成功 0, 🔕降噪 0, ❌失败 0, ⏭️跳过 0\s*",
        text,
    ) is not None


def _register_configured_cron_jobs(app, agent, config: dict):
    """从 config.json 的 cron_jobs 列表注册通用定时任务 (事务式)。

    契约:
    - 可重复执行: 相同定义 (同名 + 同时间表达式 + 同目标) 保留原 CronJob
      对象与执行状态, 不重建;
    - 同名不同定义 (含与非配置来源任务撞名): 立即报错, 不做热更新替换;
    - 任一项注册失败: 回滚本批新增任务 (不触碰既有任务), 向上抛出;
    - 注册后比对预期清单, 任一缺失即抛出, 阻止启动;
    - 本函数只登记任务不登记 handler; handler 由插件事务管理, 任务执行时
      经 get_handler 解析, 二者随宿主生命周期一致回收。
    """
    import json
    import subprocess
    from lite_agent.core.constants import PROJECT_ROOT
    root = config.get("project_root", PROJECT_ROOT)
    cron_srv = app.cron_service

    def _expand_times(job):
        """展开任务时间槽。展开后无时间槽即视为非法配置, 直接拒绝 (不静默丢失任务)。"""
        name = job["name"]

        def _int_field(value, field, minimum, maximum):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"Cron 作业 [{name}] time_range.{field} 必须是整数: {value!r}")
            if not minimum <= value <= maximum:
                raise ValueError(
                    f"Cron 作业 [{name}] time_range.{field} 超出范围 "
                    f"[{minimum}, {maximum}]: {value}"
                )
            return value

        if "time_range" in job and isinstance(job["time_range"], dict):
            tr = job["time_range"]
            start_h = _int_field(tr.get("start", 0), "start", 0, 23)
            end_h = _int_field(tr.get("end", 23), "end", 0, 23)
            minute = _int_field(tr.get("minute", 0), "minute", 0, 59)
            if start_h > end_h:
                raise ValueError(
                    f"Cron 作业 [{name}] time_range 起点 {start_h} 晚于终点 {end_h}, "
                    f"展开后无时间槽"
                )
            return [f"{h:02d}:{minute:02d}" for h in range(start_h, end_h + 1)]
        if "times" in job and isinstance(job["times"], list):
            times = list(job["times"])
            if not times:
                raise ValueError(f"Cron 作业 [{name}] times 为空列表, 展开后无时间槽")
            return times
        if "time" in job:
            return [job["time"]]
        raise ValueError(f"Cron 作业 [{name}] 缺少时间配置 (time/time_range/times)")

    def _definition_key(job):
        if "command" in job:
            return ("command", job["command"].format(root=root))
        return (
            "skill",
            job["skill"],
            json.dumps(job.get("kwargs", {}), sort_keys=True, ensure_ascii=False),
            bool(job.get("push_on_output", False)),
        )

    def _make_command_task(cmd):
        def _task():
            return subprocess.run(
                cmd, shell=True, capture_output=True, text=True, timeout=120
            ).stdout.strip() or "(无输出)"
        return _task

    def _make_skill_task(target, kw, job_name, push):
        def _task():
            # 1. 优先从 cron_service 的专属 job_handlers 获取
            handler = cron_srv.get_handler(target) if hasattr(cron_srv, "get_handler") else None
            if handler is not None:
                return handler(**kw) if kw else handler()
            # 2. 从 skill_engine 获取模型工具技能
            fn_name = target.split("::")[-1]
            engine = getattr(app, "skill_engine", None)
            tool_info = engine.get_tool(fn_name) if engine else None
            if tool_info and "func" in tool_info:
                text = tool_info["func"](**kw) if kw else tool_info["func"]()
                if push and text and not text.startswith("✅") and not text.startswith("(") \
                        and not (fn_name == "mail_llm_enrich" and _is_noop_enrich_output(text)):
                    from lite_agent.contracts.message import AgentResponse
                    from lite_agent.services.owner_delivery import send_owner_response
                    color = "red" if any(err in text for err in (
                        "✉️", "⚠️", "❌", "失败", "错误", "Error", "Exception"
                    )) else "blue"
                    send_owner_response(
                        getattr(agent, "channels", []) or [],
                        config.get("channels", {}) or {},
                        AgentResponse(text, title=job_name, color=color),
                    )
                return text
            raise RuntimeError(f"未找到指定的 Cron 技能: {target}")
        return _task

    # 1. 展开预期任务清单 (名称, 时间表达式, 定义指纹, 源配置)
    planned = []
    for job in config.get("cron_jobs", []):
        if "name" not in job:
            continue
        name = job["name"]
        if "command" not in job and "skill" not in job:
            raise ValueError(f"无效的 Cron 作业配置: [{name}] 缺少 command 或 skill 目标")
        times = _expand_times(job)
        def_key = _definition_key(job)
        for t in times:
            j_name = name if len(times) <= 1 else f"{name}#{t}"
            planned.append((j_name, t, def_key, job))

    # 2. 事务式注册: 同名同定义跳过, 同名冲突报错, 失败回滚本批新增
    added = []
    try:
        for j_name, t, def_key, job in planned:
            existing = next((j for j in cron_srv.jobs.values() if j.name == j_name), None)
            if existing is not None:
                prev = getattr(existing, "_config_def", None)
                if prev is None or prev != (t, def_key):
                    raise ValueError(
                        f"Cron 作业 [{j_name}] 同名定义冲突: 已存在 "
                        f"{'非配置来源' if prev is None else '不同定义的'}任务, "
                        f"不做热更新替换, 请更名或修正配置"
                    )
                continue  # 相同定义: 保留原 CronJob 对象与执行状态
            if "command" in job:
                func = _make_command_task(job["command"].format(root=root))
            else:
                func = _make_skill_task(job["skill"], job.get("kwargs", {}),
                                        job["name"], job.get("push_on_output", False))
            job_id = cron_srv.add_job(j_name, t, func)
            cron_srv.jobs[job_id]._config_def = (t, def_key)
            added.append(j_name)
    except Exception:
        for n in added:
            cron_srv.remove_job_by_name(n)
        raise

    # 3. 启动前清单比对: 预期任务缺失即阻止启动
    registered = {j.name for j in cron_srv.jobs.values()}
    missing = [j_name for j_name, _, _, _ in planned if j_name not in registered]
    if missing:
        raise RuntimeError(f"启动中止: 配置定时任务未全部注册, 缺失: {missing}")


def _wait_for_exit_budget(budget_sec: float = 5.0) -> bool:
    """在 app.shutdown() 完成后，给在途非 daemon 线程与 ThreadPoolExecutor 工作线程留出有界排空窗口。

    返回 True 表示所有会阻塞 CPython 解释器退出的线程已排空，可安全执行 sys.exit(0)；
    返回 False 表示仍有阻塞在途任务（如未返回的 OCR/外部 HTTP），调用方应刷盘后 os._exit(0) 以守住 systemd 停机窗口。
    """
    import concurrent.futures.thread as _cft

    deadline = time.monotonic() + max(0.0, budget_sec)
    while True:
        main_t = threading.main_thread()
        blocking = [
            t for t in threading.enumerate()
            if t is not main_t and t.is_alive() and not t.daemon
        ]
        for t in list(getattr(_cft, "_threads_queues", {}).keys()):
            if t is not main_t and t.is_alive() and t not in blocking:
                blocking.append(t)
        if not blocking:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _graceful_exit(app, signum: int, total_budget_sec: float = 20.0) -> None:
    """统一的信号停机路径：从收到 SIGTERM/SIGINT 起按总预算计时，同时保持 cron -> lifecycle 清理顺序。"""
    budget = max(0.5, float(total_budget_sec))
    deadline = time.monotonic() + budget
    core_cleanup_done = False

    def _watchdog_exit() -> None:
        # 截止回调严禁执行任何可能阻塞在 stdout/stderr 管道上的 print/flush，直接退出：
        # 核心清理已完成 -> 0；核心清理未完成即耗尽预算 -> 124（区分强制超时与优雅退出）。
        os._exit(0 if core_cleanup_done else 124)

    watchdog = threading.Timer(budget, _watchdog_exit)
    watchdog.daemon = True
    watchdog.start()

    try:
        print(f"\n🛑 捕获信号 ({signum})，正在优雅停止 Lite Agent 宿主应用...")
        cron_budget = max(0.2, (deadline - time.monotonic()) * 0.5)
        try:
            failures = app.shutdown(timeout=cron_budget)
        except TypeError:
            failures = app.shutdown()
        core_cleanup_done = True
        if failures:
            print(f"⚠️ 部分资源清理异常: {failures}")

        drain_budget = max(0.0, min(5.0, deadline - time.monotonic()))
        if _wait_for_exit_budget(drain_budget):
            print("👋 Lite Agent 已安全退出。")
            sys.stdout.flush()
            sys.stderr.flush()
            sys.exit(0)

        # 保持 watchdog 在日志刷盘期间持续有效，避免管道满导致卡死
        print("⚠️ 部分在途线程池任务超出停机排空预算，已刷盘并立即退出以守住停机窗口。")
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)
    except SystemExit:
        raise
    except BaseException:
        watchdog.cancel()
        raise


def main():
    args = parse_args()

    # 1. 配置加载与优先级解析
    config = load_config(args.config)
    drill_mode = is_drill_mode()
    _apply_runtime_env_overrides(config, drill_mode=drill_mode)

    # 模式优先级: CLI 参数 > 环境变量 LITE_AGENT_MODE > config.app.mode > 默认 full
    mode = (
        args.mode
        or os.environ.get("LITE_AGENT_MODE")
        or (config.get("app", {}) or {}).get("mode")
        or "full"
    )

    if drill_mode:
        print("🧪 [DRILL_MODE] 演练安全隔离模式已启用：外部 IM 通道、定时 Cron、云备份上传与外部告警已全部禁用")
    print(f"🤖 正在启动 Lite Agent (模式: {mode.upper()})...")

    # 2. 模型配置校验 (仅在 full 模式或显式配置 llm 时执行强阻断；DRILL_MODE 允许无生产 API Key 启动)
    from lite_agent.core.model_config import validate_and_print
    if config.get("llm") and not validate_and_print(config):
        if drill_mode:
            print("⚠️ [DRILL_MODE] 隔离演练允许缺少外部 LLM API Key，跳过强阻断继续启动（仅验证本地服务与数据恢复）")
        else:
            sys.exit(1)

    # 3. 插件启用/禁用列表解析与合法性强校验
    known_plugins = {p["name"]: p for p in FULL_MODE_PLUGINS}
    plugins_cfg = config.get("plugins", {}) or {}
    disabled_list = plugins_cfg.get("disabled", [])

    # 校验 disabled 中的未知插件项
    for d in disabled_list:
        if d not in known_plugins:
            raise ValueError(f"配置错误: 未知禁用插件项 [{d}]，已知插件: {list(known_plugins.keys())}")

    # 解析 enabled 列表
    enabled_list = None
    if args.plugins is not None:
        raw_p = args.plugins.strip()
        enabled_list = [p.strip() for p in raw_p.split(",") if p.strip()] if raw_p else []
    elif "LITE_AGENT_PLUGINS" in os.environ:
        raw_p = os.environ["LITE_AGENT_PLUGINS"].strip()
        enabled_list = [p.strip() for p in raw_p.split(",") if p.strip()] if raw_p else []
    elif "enabled" in plugins_cfg:
        enabled_list = list(plugins_cfg["enabled"])

    if enabled_list is not None:
        for ep in enabled_list:
            if ep not in known_plugins:
                raise ValueError(f"配置错误: 未知启用插件项 [{ep}]，已知插件: {list(known_plugins.keys())}")
        if mode == "core" and len(enabled_list) > 0:
            raise ValueError(f"冲突错误: core 基础模式下禁止启用业务插件 (尝试启用: {enabled_list})")

    # 4. 技能引擎实例化：无论 core 还是 full 均从实例空工具集合开始，严禁盲扫
    skill_engine = SkillEngine(tools={}, auto_load=False)

    app = None
    try:
        # 5. 创建统一宿主应用 (生产环境初始化唯一的活体 Agent)
        app = create_app(mode=mode, config=config, skill_engine=skill_engine)

        # 6. 加载对应模式插件 (由启用的业务插件显式登记各自工具技能与路由)
        if mode == "full":
            disabled_set = set(disabled_list)
            if enabled_list is not None:
                manifest = [known_plugins[name] for name in enabled_list if name not in disabled_set]
            else:
                manifest = [p for p in FULL_MODE_PLUGINS if p["name"] not in disabled_set]
            print(f"📦 正在受控加载生产插件集合 ({len(manifest)} 个插件)...")
            app.plugin_loader.load_all(manifest)

        # 7. 取得应用拥有的唯一活体 Agent 实例
        agent = app.agent
        if agent is None:
            raise RuntimeError("应用启动失败: 生产运行时缺少活体 Agent 实例")
        agent.route_registry = app.route_registry

        # 8. 启动会话清理线程并登记到 lifecycle 优雅管理
        stop_cleanup = threading.Event()
        cleanup_thread = threading.Thread(
            target=session_cleanup_task,
            args=(agent, 300, stop_cleanup),
            daemon=True,
            name="SessionCleanupThread",
        )
        cleanup_thread.start()
        app.lifecycle.register_resource(
            "session_cleanup",
            lambda: (stop_cleanup.set(), cleanup_thread.join(timeout=2.0)),
        )

        # 9. 初始化并挂载通信通道
        channels = []

        # -- 飞书通道 --
        feishu_cfg = config.get("channels", {}).get("feishu", {})
        if feishu_cfg.get("enabled"):
            from lite_agent.channels.feishu import FeishuChannel
            feishu_channel = FeishuChannel(feishu_cfg, agent)
            feishu_channel.start()
            channels.append(feishu_channel)
            app.lifecycle.register_resource("feishu_channel", feishu_channel.stop)

        # -- Telegram 通道 --
        tg_cfg = config.get("channels", {}).get("telegram", {})
        if tg_cfg.get("enabled"):
            from lite_agent.channels.telegram import TelegramChannel
            tg_channel = TelegramChannel(tg_cfg, agent)
            tg_channel.start()
            channels.append(tg_channel)
            app.lifecycle.register_resource("telegram_channel", tg_channel.stop)

        # -- 钉钉通道 --
        ding_cfg = config.get("channels", {}).get("dingtalk", {})
        if ding_cfg.get("enabled"):
            from lite_agent.channels.dingtalk import DingTalkChannel
            ding_channel = DingTalkChannel(ding_cfg, agent)
            ding_channel.start()
            channels.append(ding_channel)
            app.lifecycle.register_resource("dingtalk_channel", ding_channel.stop)

        # -- 企业微信通道 --
        wecom_cfg = config.get("channels", {}).get("wecom", {})
        if wecom_cfg.get("enabled"):
            from lite_agent.channels.wecom import WeComChannel
            wecom_ch = WeComChannel(wecom_cfg, agent)
            wecom_ch.start()
            channels.append(wecom_ch)
            app.lifecycle.register_resource("wecom_channel", wecom_ch.stop)

        # -- 个人微信通道 --
        wx_channel = None
        wx_cfg = config.get("channels", {}).get("wechat", {})
        if wx_cfg.get("enabled"):
            from lite_agent.channels.wechat import WeChatChannel
            wx_channel = WeChatChannel(wx_cfg, agent)
            wx_channel.start()
            channels.append(wx_channel)
            app.lifecycle.register_resource("wechat_channel", wx_channel.stop)

        # -- API 开放通道 --
        api_server = None
        if config.get("channels", {}).get("api", {}).get("enabled"):
            from lite_agent.channels.api import ApiServer
            api_server = ApiServer(config.get("channels", {}), agent)
            api_server.start()
            app.lifecycle.register_resource("api_server", api_server.stop)

        agent.channels = channels

        if drill_mode:
            print("🧪 [DRILL_MODE] 跳过注册与启动全部定时任务 (Cron)")
        else:
            if mode == "full":
                # 注册通用配置级 cron 作业并启动 cron 引擎
                _register_configured_cron_jobs(app, agent, config)

            app.cron_service.start()

        print("✨ Lite Agent 启动就绪！按 Ctrl+C 优雅停止")

        # 10. 信号处理与优雅退出（信号处理器仅无锁记录信号编号，由主线程执行 shutdown，避免锁重入死锁）
        received_signal = 0

        def handle_signal(signum, frame):
            nonlocal received_signal
            if not received_signal:
                received_signal = signum

        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)

        # 卡死诊断：`kill -USR1 <pid>` 将全部线程栈输出到 stderr (journal)，不影响进程运行
        try:
            import faulthandler
            faulthandler.register(signal.SIGUSR1, all_threads=True)
        except (AttributeError, ValueError, RuntimeError):
            pass

        # 保持主线程存活，收到终止信号后由主线程按统一预算执行优雅退出
        while not received_signal:
            time.sleep(0.5)

        _graceful_exit(app, received_signal, total_budget_sec=20.0)
    except KeyboardInterrupt:
        print("\n🛑 捕获 Ctrl+C，正在退出...")
        if 'app' in locals() and app is not None:
            app.shutdown()
    except Exception as e:
        print(f"❌ Lite Agent 启动或运行异常: {e}，正在回滚释放已分配资源...")
        if 'app' in locals() and app is not None:
            app.shutdown()
        raise


if __name__ == "__main__":
    main()
