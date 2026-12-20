"""
Sys Ops 系统资源、日志、定时任务与全面健康巡检业务服务 (features.sys_ops.health_service)。
从 skills/ops_sys.py, skills/ops_logs.py, skills/ops_crontab.py, skills/ops_self_check.py 迁入业务实现。
"""
import os
import sys
import subprocess
import re
import socket
import shlex
import time
import sqlite3
import json
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from lite_agent.core.config_loader import load_config


HEDGEDOC_TOKEN_WARN_DAYS = (60, 30, 7)


def check_hedgedoc_token_status(
    config: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """只读检查 HedgeDoc 机器账号 API Token 格式、归属账号与有效期（60 / 30 / 7 天分级告警）。

    通过 hd2.<keyId>.<secret> 的公开 keyId 以 PostgreSQL 只读事务查询 public.api_token，
    同时校验 Token 所属账号必须与预期机器账号 (hedgedoc.email) 一致；
    全程不打印、不返回任何 secret，数据库异常仅输出异常类型名以避免凭据泄露。
    """
    from lite_agent.core.utils.hedgedoc import (
        extract_hedgedoc_token_key_id,
        resolve_hedgedoc_auth_mode,
    )

    cfg = config if isinstance(config, dict) else (load_config() or {})
    hc_cfg = cfg.get("hedgedoc", {}) if isinstance(cfg.get("hedgedoc"), dict) else {}
    if not hc_cfg.get("enabled"):
        return {"status": "disabled", "message": "HedgeDoc 上传未启用"}

    auth_mode, raw_token, auth_err = resolve_hedgedoc_auth_mode(hc_cfg)
    if auth_mode == "invalid":
        return {
            "status": "error",
            "message": f"HedgeDoc 鉴权配置错误 ({auth_err}，已阻断上传)",
        }
    if auth_mode == "local":
        return {"status": "not_configured", "message": "未配置 HedgeDoc API Token（仍为旧模式）"}
    if auth_err:
        return {
            "status": "error",
            "message": f"HedgeDoc {auth_err}（已阻断上传）",
        }

    machine_username = str(hc_cfg.get("email") or "").strip()

    key_id = extract_hedgedoc_token_key_id(raw_token)
    if not key_id:
        return {
            "status": "error",
            "message": "HedgeDoc API Token 格式非法（应为 hd2.<11位keyId>.<86位secret>），禁止按用户名退化放行",
        }

    if not machine_username:
        return {
            "status": "error",
            "key_id": key_id,
            "message": "未配置预期机器账号 (hedgedoc.email)，无法核验 API Token 所属账号一致性",
        }

    notes_cfg = cfg.get("hedgedoc_notes", {}) if isinstance(cfg.get("hedgedoc_notes"), dict) else {}
    dsn = str(notes_cfg.get("dsn") or os.environ.get("HEDGEDOC_DB_DSN") or "").strip()
    host = str(notes_cfg.get("host") or os.environ.get("HEDGEDOC_DB_HOST") or "").strip()
    if not dsn and not host:
        return {
            "status": "unknown",
            "key_id": key_id,
            "message": "已配置 API Token，但未配置 hedgedoc_notes 只读库连接，无法核查归属与有效期",
        }

    conn = None
    try:
        import psycopg2

        connect_timeout = int(notes_cfg.get("connect_timeout") or 5)
        if dsn:
            conn = psycopg2.connect(
                dsn,
                connect_timeout=connect_timeout,
                options="-c default_transaction_read_only=on",
            )
        else:
            conn = psycopg2.connect(
                host=host,
                port=int(notes_cfg.get("port") or os.environ.get("HEDGEDOC_DB_PORT") or 5432),
                dbname=str(notes_cfg.get("database") or os.environ.get("HEDGEDOC_DB_NAME") or "hedgedoc").strip(),
                user=str(notes_cfg.get("user") or os.environ.get("HEDGEDOC_DB_USER") or "hedgedoc").strip(),
                password=str(notes_cfg.get("password") or os.environ.get("HEDGEDOC_DB_PASSWORD") or "").strip(),
                connect_timeout=connect_timeout,
                options="-c default_transaction_read_only=on",
            )
        conn.set_session(readonly=True, autocommit=True)

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT t.id, t.label, t.valid_until, t.last_used_at, u.username
                FROM api_token t
                INNER JOIN "user" u ON u.id = t.user_id
                WHERE t.id = %s
                LIMIT 1
                """,
                (key_id,),
            )
            row = cur.fetchone()

        if not row:
            return {
                "status": "not_found",
                "key_id": key_id,
                "message": f"HedgeDoc 数据库中未找到对应 API Token (keyId={key_id})，可能已吊销或过期被清理",
            }

        db_key_id, label, valid_until, last_used_at, username = row
        actual_username = str(username or "").strip()
        if actual_username.lower() != machine_username.lower():
            return {
                "status": "error",
                "key_id": str(db_key_id),
                "label": str(label or ""),
                "username": actual_username,
                "expected_username": machine_username,
                "message": (
                    f"HedgeDoc 机器 Token ({label}, keyId={db_key_id}) 所属账号 ({actual_username or 'empty'}) "
                    f"与预期机器账号 ({machine_username}) 不一致，存在权限错配风险"
                ),
            }

        if valid_until is None:
            return {
                "status": "error",
                "key_id": str(db_key_id),
                "message": f"HedgeDoc API Token ({db_key_id}) 缺少 valid_until 字段",
            }
        if valid_until.tzinfo is None:
            valid_until_utc = valid_until.replace(tzinfo=timezone.utc)
        else:
            valid_until_utc = valid_until.astimezone(timezone.utc)

        now_utc = (
            now.astimezone(timezone.utc)
            if (now is not None and now.tzinfo is not None)
            else (now.replace(tzinfo=timezone.utc) if now is not None else datetime.now(timezone.utc))
        )
        days_left = (valid_until_utc - now_utc).total_seconds() / 86400.0
        valid_until_iso = valid_until_utc.strftime("%Y-%m-%d")

        if days_left <= 0:
            status = "expired"
            msg = (
                f"HedgeDoc 机器 Token ({label}, keyId={db_key_id}, user={actual_username}) "
                f"已于 {valid_until_iso} 过期，请立即按维护窗口SOP轮换"
            )
        elif days_left <= HEDGEDOC_TOKEN_WARN_DAYS[2]:
            status = "warn_7d"
            msg = (
                f"HedgeDoc 机器 Token ({label}, keyId={db_key_id}) 仅剩 {days_left:.1f} 天"
                f"（到期 {valid_until_iso}，<=7天紧急提醒），请立即安排轮换"
            )
        elif days_left <= HEDGEDOC_TOKEN_WARN_DAYS[1]:
            status = "warn_30d"
            msg = (
                f"HedgeDoc 机器 Token ({label}, keyId={db_key_id}) 剩余 {days_left:.1f} 天"
                f"（到期 {valid_until_iso}，<=30天提醒），请近期安排轮换"
            )
        elif days_left <= HEDGEDOC_TOKEN_WARN_DAYS[0]:
            status = "warn_60d"
            msg = (
                f"HedgeDoc 机器 Token ({label}, keyId={db_key_id}) 剩余 {days_left:.1f} 天"
                f"（到期 {valid_until_iso}，<=60天预警）"
            )
        else:
            status = "ok"
            msg = (
                f"HedgeDoc 机器 Token ({label}, keyId={db_key_id}) 有效，"
                f"剩余 {int(days_left)} 天（到期 {valid_until_iso}）"
            )

        return {
            "status": status,
            "key_id": str(db_key_id),
            "label": str(label or ""),
            "username": actual_username,
            "valid_until": valid_until_utc.isoformat(),
            "days_left": round(days_left, 2),
            "last_used_at": last_used_at.isoformat() if hasattr(last_used_at, "isoformat") else None,
            "message": msg,
        }
    except Exception as e:
        return {
            "status": "error",
            "key_id": key_id,
            "message": f"检查 HedgeDoc API Token 有效期失败 ({type(e).__name__})",
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def ops_sys_status(detail: bool = False) -> str:
    """获取VPS系统状态，包括主机名、运行时间、系统负载、CPU使用率、内存和磁盘信息"""
    sections = []

    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = "(获取失败)"
    sections.append(f"主机名: {hostname}")

    try:
        r = subprocess.run(['uptime', '-p'], capture_output=True, text=True, timeout=5)
        uptime = r.stdout.strip() or r.stderr.strip() or "(获取失败)"
    except Exception as e:
        uptime = f"(获取失败: {e})"
    sections.append(f"运行时间: {uptime}")

    try:
        with open('/proc/loadavg', 'r') as f:
            loadavg = f.read().strip().split()
            load = f"{loadavg[0]} {loadavg[1]} {loadavg[2]}"
    except Exception:
        load = "(获取失败)"
    sections.append(f"系统负载: {load}")

    try:
        r = subprocess.run(['top', '-bn1'], capture_output=True, text=True, timeout=5)
        cpu_line = ""
        for line in r.stdout.splitlines():
            if 'Cpu(s)' in line or 'cpu(s)' in line.lower():
                cpu_line = line
                break
        if cpu_line:
            us_match = re.search(r'(\d+\.?\d*)\s*(?:us|用户)', cpu_line)
            sy_match = re.search(r'(\d+\.?\d*)\s*(?:sy|系统)', cpu_line)
            id_match = re.search(r'(\d+\.?\d*)\s*(?:id|空闲)', cpu_line)
            us = us_match.group(1) if us_match else "0.0"
            sy = sy_match.group(1) if sy_match else "0.0"
            idle = id_match.group(1) if id_match else "0.0"
            sections.append(f"CPU使用率: 用户 {us}%, 系统 {sy}%, 空闲 {idle}%")
        else:
            sections.append("CPU使用率: (解析失败)")
    except Exception as e:
        sections.append(f"CPU使用率: (获取失败: {e})")

    try:
        r = subprocess.run(['free', '-h'], capture_output=True, text=True, timeout=5)
        lines = r.stdout.splitlines()
        if len(lines) >= 2:
            mem_parts = lines[1].split()
            if len(mem_parts) >= 4:
                sections.append(f"内存使用: 总计 {mem_parts[1]}, 已用 {mem_parts[2]}, 空闲 {mem_parts[3]}")
    except Exception as e:
        sections.append(f"内存使用: (获取失败: {e})")

    try:
        r = subprocess.run(['df', '-h', '/'], capture_output=True, text=True, timeout=5)
        lines = r.stdout.splitlines()
        if len(lines) >= 2:
            disk_parts = lines[1].split()
            if len(disk_parts) >= 5:
                sections.append(f"根分区磁盘: 总计 {disk_parts[1]}, 已用 {disk_parts[2]} ({disk_parts[4]}), 空闲 {disk_parts[3]}")
    except Exception as e:
        sections.append(f"根分区磁盘: (获取失败: {e})")

    if detail:
        sections.append("\n--- 资源占用前5的进程 ---")
        try:
            r = subprocess.run(['ps', 'aux', '--sort=-%mem'], capture_output=True, text=True, timeout=5)
            lines = r.stdout.splitlines()
            sections.append("按内存占用排序:")
            for line in lines[:6]:
                sections.append(line)
        except Exception:
            pass

    return "\n".join(sections)


def ops_read_logs(log_path: str, keyword: str = '', lines: int = 50) -> str:
    """读取指定日志文件并支持按关键字过滤"""
    if not os.path.isabs(log_path):
        return f'❌ 拒绝访问: 请提供绝对路径 ({log_path})'
    if not os.path.exists(log_path):
        return f'❌ 文件不存在: {log_path}'
    if not os.path.isfile(log_path):
        return f'❌ 不是一个有效的文件: {log_path}'

    try:
        read_limit = max(lines * 10, 1000)
        r = subprocess.run(["tail", "-n", str(read_limit), log_path], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return f"❌ 读取失败: {r.stderr.strip()}"

        log_lines = r.stdout.splitlines()
        if keyword:
            keyword_lower = keyword.lower()
            filtered = [line for line in log_lines if keyword_lower in line.lower()]
        else:
            filtered = log_lines

        output_lines = filtered[-lines:]
        output = "\n".join(output_lines)
        if not output:
            return f"日志中没有找到包含关键字 '{keyword}' 的行" if keyword else f"日志文件为空: {log_path}"
        return output
    except subprocess.TimeoutExpired:
        return '❌ 读取超时'
    except Exception as e:
        return f'❌ 读取出错: {e}'


def ops_read_journal(service_name: str = '', keyword: str = '', lines: int = 50, unit: str = '', priority: str = '') -> str:
    """读取 systemd journal 日志。兼容历史 service_name/keyword 与 unit/priority 契约"""
    target_service = (service_name or unit or '').strip()
    if target_service:
        cleaned = target_service.replace('-', '').replace('_', '').replace('.', '').replace('@', '')
        if not cleaned.isalnum():
            return f'❌ 拒绝访问: 非法的服务名称 ({target_service})'

    import shutil
    from lite_agent.core.constants import get_data_dir

    if not shutil.which('journalctl'):
        log_file = os.path.join(get_data_dir(), 'logs', 'lite_agent.log')
        if os.path.isfile(log_file):
            try:
                with open(log_file, 'r', encoding='utf-8', errors='replace') as f:
                    all_lines = [ln.rstrip('\r\n') for ln in f]
                if keyword:
                    kw_lower = keyword.lower()
                    all_lines = [ln for ln in all_lines if kw_lower in ln.lower()]
                tail_lines = all_lines[-max(1, int(lines)):]
                return '\n'.join(tail_lines) if tail_lines else '无匹配日志'
            except Exception as e:
                return f'❌ 读取本地日志文件失败: {e}'
        return 'ℹ️ 当前环境无 systemd/journalctl，且未找到本地日志文件 (data/logs/lite_agent.log)'

    try:
        cmd = ['journalctl', '--no-pager', '-n', str(lines)]
        if target_service:
            cmd.extend(['-u', target_service])
        if priority:
            cmd.extend(['-p', priority])
        if keyword:
            cmd.extend(['--grep', keyword, '-i'])

        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        output = r.stdout.strip()
        if not output:
            if target_service and keyword:
                return f"服务 {target_service} 的日志中没有找到包含关键字 '{keyword}' 的行"
            elif target_service:
                return f"服务 {target_service} 目前没有可用的系统日志"
            elif keyword:
                return f"日志中没有找到包含关键字 '{keyword}' 的行"
            return '无匹配日志'
        return output
    except subprocess.TimeoutExpired:
        return '❌ 读取超时 (>10秒)'
    except Exception as e:
        return f'❌ 执行 journalctl 失败: {e}'


def ops_list_crontab() -> str:
    """查看当前用户的 crontab 定时任务列表"""
    try:
        r = subprocess.run(['crontab', '-l'], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            if "no crontab" in r.stderr.lower():
                return '当前用户没有配置 crontab 定时任务'
            return f'❌ 获取失败: {r.stderr.strip()}'
        return r.stdout.strip()
    except Exception as e:
        return f'❌ 获取失败: {e}'


def ops_run_script(script_path: str, args: str = '') -> str:
    """执行 VPS 上的指定白名单脚本文件"""
    if not os.path.isabs(script_path):
        return '❌ 拒绝访问: 请提供绝对路径'
    if not os.path.exists(script_path):
        return f'❌ 脚本不存在: {script_path}'

    ext = os.path.splitext(script_path)[1].lower()
    if ext == '.sh':
        cmd_list = ['bash', script_path]
    elif ext == '.py':
        cmd_list = ['python3', script_path]
    else:
        return f'❌ 安全拦截: 不支持的脚本类型 {ext}，仅支持执行 .sh 和 .py 脚本'

    if args:
        cmd_list.extend(shlex.split(args))

    try:
        r = subprocess.run(cmd_list, capture_output=True, text=True, timeout=60)
        output = r.stdout.strip()
        stderr = r.stderr.strip()
        if r.returncode != 0:
            return f"⚠️ 脚本执行出错 (代码 {r.returncode}):\n{stderr or output}"
        return output or "✅ 脚本执行成功，无输出内容。"
    except subprocess.TimeoutExpired:
        return "❌ 脚本执行超时 (已超过 60 秒)"
    except Exception as e:
        return f"❌ 脚本调用失败: {e}"


def _svc_name() -> str:
    try:
        from lite_agent.core import config_loader
        return config_loader.load_config().get('service_name', 'lite-agent')
    except Exception:
        return 'lite-agent'


def get_health_report() -> str:
    """生成系统全方位健康自检报告"""
    from lite_agent.core.version import get_build_sha
    report = [f"🏥 **Lite Agent 系统全方位健康自检报告** (Build: `{get_build_sha()}`)\n"]
    from lite_agent.core.constants import PROJECT_ROOT
    from lite_agent.core.sqlite_utils import connect_sqlite, safe_chromadb_sqlite_env
    base_dir = PROJECT_ROOT
    svc = _svc_name()

    # 1. 核心服务进程 (Agent 本身)
    pid = os.getpid()
    try:
        import psutil
        p = psutil.Process(pid)
        mem = p.memory_info().rss / 1024 / 1024
        uptime = time.time() - p.create_time()
        hours, rem = divmod(uptime, 3600)
        minutes, _ = divmod(rem, 60)
        report.append(f"🤖 **核心进程**: ✅ 正常运行 (PID: {pid})")
        report.append(f"   - 运行时长: {int(hours)}小时 {int(minutes)}分钟")
        report.append(f"   - 内存占用: {mem:.2f} MB")
    except ImportError:
        report.append(f"🤖 **核心进程**: ✅ 正常运行 (PID: {pid})")

    # 2. 网络连通性
    try:
        import urllib.request
        start = time.time()
        urllib.request.urlopen("https://api.deepseek.com/", timeout=3)
        delay = (time.time() - start) * 1000
        report.append(f"🌐 **外网连通性 (API接口)**: ✅ 正常 (延迟: {delay:.0f}ms)")
    except Exception as e:
        if "HTTP Error" in str(e):
            delay = (time.time() - start) * 1000
            report.append(f"🌐 **外网连通性 (API接口)**: ✅ 正常 (延迟: {delay:.0f}ms)")
        else:
            report.append(f"🌐 **外网连通性 (API接口)**: ⚠️ 连接异常 ({str(e)})")

    # 3. 配置文件解析验证
    config_path = os.path.join(base_dir, 'config.json')
    if os.path.exists(config_path):
        try:
            from lite_agent.core import config_loader
            cfg = config_loader.load_config() or {}
            llm_cfg = cfg.get('llm', {})
            default_key = llm_cfg.get('default')
            mc = llm_cfg.get('models', {}).get(default_key, {}) if default_key else {}
            default_model = mc.get('model', default_key or llm_cfg.get('model', 'unknown'))
            llm_key = mc.get('api_key', llm_cfg.get('api_key', ''))

            report.append(f"🧠 **当前配置的主模型 (Default Model)**: ✅ {default_model}")

            if llm_key and not llm_key.startswith('${'):
                report.append("🔑 **大模型 API 密钥**: ✅ 已配置")
            else:
                report.append("🔑 **大模型 API 密钥**: ❌ 配置异常 (未配置或环境变量未解析)")

            feishu = cfg.get('channels', {}).get('feishu', {}).get('enabled', False)
            dingtalk = cfg.get('channels', {}).get('dingtalk', {}).get('enabled', False)
            wecom = cfg.get('channels', {}).get('wecom', {}).get('enabled', False)
            wechat = cfg.get('channels', {}).get('wechat', {}).get('enabled', False)
            tg = cfg.get('channels', {}).get('telegram', {}).get('enabled', False)
            channels = []
            if feishu: channels.append("飞书")
            if dingtalk: channels.append("钉钉")
            if wecom: channels.append("企业微信")
            if wechat: channels.append("个人微信")
            if tg: channels.append("Telegram")
            report.append(f"📡 **启用的通讯通道**: ✅ {', '.join(channels) if channels else '无'}")

            try:
                from lite_agent.features.sys_ops.llm_ops_service import (
                    llm_check_balance,
                    get_today_usage_summary,
                )
                balance_text = llm_check_balance()
                report.append(f"💰 **大模型状态与余量**: \n{balance_text}")
                today_usage = get_today_usage_summary(config=cfg)
                if today_usage:
                    report.append(today_usage)
            except Exception as e:
                report.append(f"💰 **大模型状态与余量**: ❌ 查询失败 ({e})")
        except Exception as e:
            report.append(f"🔑 **配置文件解析**: ❌ 失败 ({e})")
    else:
        report.append("🔑 **配置文件**: ❌ 未找到 config.json")

    # 4. SQLite 会话数据库
    db_path = os.path.join(base_dir, 'data', 'sessions.db')
    if os.path.exists(db_path):
        size_kb = os.path.getsize(db_path) / 1024
        try:
            with connect_sqlite(db_path, close_on_exit=True) as conn:
                c = conn.cursor()
                c.execute("SELECT COUNT(*) FROM sessions")
                cnt = c.fetchone()[0]
            report.append(f"🗄️ **会话数据库 (SQLite)**: ✅ 读写正常 (大小: {size_kb:.1f} KB, 会话记录: {cnt}条)")
        except Exception as e:
            report.append(f"🗄️ **会话数据库 (SQLite)**: ❌ 读写异常 ({e})")
    else:
        report.append("🗄️ **会话数据库 (SQLite)**: ⚠️ 文件暂未创建 (暂无记录)")

    # 5. 记忆引擎 (ChromaDB)
    memory_path = os.path.join(base_dir, 'data', 'chroma')
    memory_db = os.path.join(base_dir, 'data', 'memory.db')

    try:
        with safe_chromadb_sqlite_env():
            import chromadb
            chromadb_available = True
    except ImportError:
        chromadb_available = False

    chroma_initialized = os.path.exists(memory_path) and os.path.isdir(memory_path)

    sqlite_stats = None
    if os.path.exists(memory_db):
        try:
            with connect_sqlite(memory_db, close_on_exit=True) as conn:
                c = conn.cursor()
                c.execute("SELECT COUNT(*) FROM memories")
                total = c.fetchone()[0]
                c.execute("SELECT type, COUNT(*) FROM memories GROUP BY type")
                types = c.fetchall()
            type_str = ", ".join(f"{t}:{c}" for t, c in types)
            sqlite_stats = (total, type_str)
        except Exception:
            pass

    if chromadb_available and chroma_initialized:
        db_size = sum(os.path.getsize(os.path.join(dp, f))
                      for dp, dn, filenames in os.walk(memory_path)
                      for f in filenames) / 1024 / 1024
        report.append(f"🧠 **长期记忆向量库 (Chroma)**: ✅ 正常 (占用: {db_size:.2f} MB)")
        if sqlite_stats:
            report.append(f"   - 记忆总数: {sqlite_stats[0]} ({sqlite_stats[1]})" if sqlite_stats[1] else f"   - 记忆总数: {sqlite_stats[0]}")
    elif chromadb_available and not chroma_initialized:
        report.append("🧠 **长期记忆向量库**: ⚠️ ChromaDB 已安装但等待首次写入激活（发送一条消息后自动初始化）")
    elif not chromadb_available and chroma_initialized:
        report.append("🧠 **长期记忆向量库**: ⚠️ 目录存在但 chromadb 包未安装 (pip install chromadb)")
    else:
        report.append("🧠 **长期记忆向量库**: ⚠️ 未安装 (pip install chromadb sentence-transformers)")

    # 5.5 记忆蒸馏任务状态检查
    try:
        r_distill = subprocess.run(
            ["journalctl", "-u", svc, "--since", "today", "-n", "2", "--grep", "蒸馏"],
            capture_output=True, text=True, timeout=5
        )
        if r_distill.stdout.strip():
            last_line = r_distill.stdout.strip().split('\n')[-1]
            status_text = last_line.split(':')[-1].strip() if ':' in last_line else last_line
            report.append(f"🧪 **记忆蒸馏复盘**: ✅ 运行正常 (最后日志: {status_text})")
        else:
            report.append("🧪 **记忆蒸馏复盘**: ⚠️ 今日暂无执行记录 (或未到触发时间)")
    except Exception as e:
        report.append(f"🧪 **记忆蒸馏复盘**: ⚠️ 日志读取异常 ({str(e)})")

    # 6. 系统底层守护进程
    try:
        r = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True, timeout=5)
        if r.stdout.strip() == 'active':
            report.append(f"⚙️ **Systemd 守护进程 ({svc})**: ✅ Active (作为系统级后台服务稳定运行中)")
        else:
            report.append(f"⚙️ **Systemd 守护进程 ({svc})**: ⚠️ 未激活 (当前可能为手动前台运行模式)")
    except Exception:
        report.append(f"⚙️ **Systemd 守护进程 ({svc})**: ⚠️ 状态检查失败")

    # 6.5 备份任务及云同步检查
    try:
        import glob
        backup_dir = os.path.join(base_dir, 'backup')
        status_file = os.path.join(base_dir, 'data', 'backup_status.json')

        status_loaded = False
        if os.path.exists(status_file):
            try:
                with open(status_file, "r", encoding="utf-8") as sf:
                    sdata = json.load(sf)

                last_time_str = sdata.get("last_backup_time")
                last_time = datetime.strptime(last_time_str, "%Y-%m-%d %H:%M:%S")
                ago = (datetime.now() - last_time).total_seconds() / 3600

                local_files = sdata.get("local_files") or sdata.get("backup_files", [])
                files_exist = True
                missing_files = []
                for lf in local_files:
                    if not os.path.exists(lf):
                        files_exist = False
                        missing_files.append(os.path.basename(lf))

                sync_info = sdata.get("baidu_pcs_sync", {})
                upload_status_file = os.path.join(base_dir, 'data', 'backup_upload_status.json')
                if os.path.exists(upload_status_file):
                    try:
                        with open(upload_status_file, 'r', encoding='utf-8') as uf:
                            udata = json.load(uf)
                        if isinstance(udata, dict):
                            cur_batch = str(sdata.get("backup_batch_id") or "")
                            up_batch = str(udata.get("backup_batch_id") or "")
                            if not cur_batch or not up_batch or cur_batch == up_batch:
                                sync_info = udata
                    except Exception:
                        pass
                sync_status = sync_info.get("status", "pending")
                sync_err = sync_info.get("error_message")

                local_desc = "✅ 已完成" if (ago < 25 and files_exist) else "⚠️ 异常"
                if not files_exist:
                    local_desc += f" (分卷丢失: {', '.join(missing_files)})"
                elif ago >= 25:
                    local_desc += f" (超24h未备份, {ago:.0f}h 前)"
                else:
                    local_desc += f" ({ago:.1f}h 前)"

                if sync_status == "success":
                    cloud_desc = "✅ 成功"
                elif sync_status in ("pending", "uploading"):
                    cloud_desc = "⏳ 进行中/等待"
                else:
                    cloud_desc = f"❌ 失败 ({sync_err})"

                report.append(f"💾 **数据备份**: {local_desc}")
                report.append(f"   - ☁️ **云端同步**: {cloud_desc}")

                try:
                    from lite_agent.features.sys_ops.backup_service import check_bdpan_auth_status
                    auth_info = check_bdpan_auth_status()
                    auth_st = auth_info.get("status")
                    auth_msg = auth_info.get("message") or ""
                    if auth_st == "ok":
                        report.append(f"   - 🔑 **网盘凭证**: ✅ {auth_msg}")
                    elif auth_st == "expiring_soon":
                        report.append(f"   - 🔑 **网盘凭证**: ⚠️ {auth_msg}")
                    elif auth_st == "expired":
                        report.append(f"   - 🔑 **网盘凭证**: ❌ {auth_msg}")
                    else:
                        report.append(f"   - 🔑 **网盘凭证**: ⚠️ {auth_msg}")
                except Exception:
                    pass

                checklist = sdata.get("backup_checklist") or sdata.get("checklist", {})
                checklist_desc = ", ".join(f"{k}: {v}" for k, v in checklist.items())
                report.append(f"   - 📋 **备份清单**: {checklist_desc}")

                status_loaded = True
            except Exception as je:
                print(f"Failed to parse backup_status.json in self check: {je}")

        if not status_loaded:
            backups = sorted(
                glob.glob(os.path.join(backup_dir, 'lite_agent_backup_*.zip')) +
                glob.glob(os.path.join(backup_dir, 'backup_*.zip')) +
                glob.glob(os.path.join(backup_dir, 'data_*.zip')),
                reverse=True
            )
            if backups:
                latest = backups[0]
                mtime = datetime.fromtimestamp(os.path.getmtime(latest))
                ago = (datetime.now() - mtime).total_seconds() / 3600
                if ago < 25:
                    report.append(f"💾 **数据备份**: ✅ 已完成 (最新: {os.path.basename(latest)}, {ago:.1f}h 前)")
                else:
                    report.append(f"💾 **数据备份**: ⚠️ 超过24h未备份 (最新: {os.path.basename(latest)}, {ago:.0f}h 前)")
            else:
                report.append("💾 **数据备份**: ⚠️ 暂无备份文件")
            report.append("   - ☁️ **云端同步**: ⚠️ 无法获取同步状态 (未找到状态文件)")

    except Exception as e:
        report.append(f"💾 **数据备份**: ⚠️ 检查失败 ({str(e)})")

    # 6.6 HedgeDoc 机器 API Token 状态检查（独立于 backup_status.json，异常不中断巡检）
    try:
        hd_tok = check_hedgedoc_token_status()
        hd_st = hd_tok.get("status")
        hd_msg = hd_tok.get("message") or ""
        if hd_st == "ok":
            report.append(f"📝 **HedgeDoc 机器 Token**: ✅ {hd_msg}")
        elif hd_st in ("warn_60d", "warn_30d", "warn_7d", "unknown"):
            report.append(f"📝 **HedgeDoc 机器 Token**: ⚠️ {hd_msg}")
        elif hd_st in ("expired", "not_found", "error"):
            report.append(f"📝 **HedgeDoc 机器 Token**: ❌ {hd_msg}")
    except Exception as e:
        report.append(f"📝 **HedgeDoc 机器 Token**: ⚠️ 巡检异常 ({type(e).__name__})")

    # 7. 技能模块加载状态
    try:
        skill_dir = os.path.join(base_dir, 'skills')
        skill_files = len([f for f in os.listdir(skill_dir) if f.startswith('ops_') and f.endswith('.py')])
        from lite_agent.core.skill_engine import _skill_registry
        skill_count = len(_skill_registry)
        report.append(f"🛠️ **技能引擎 (Skill Engine)**: ✅ 注册 {skill_count} 个工具 (来自 {skill_files} 个文件)")
    except Exception:
        pass

    # 8. 磁盘与负载概况
    report.append(f"\n💻 **系统负载与资源**:\n{ops_sys_status(detail=False)}")
    return "\n".join(report)


def ops_self_check() -> str:
    return get_health_report()
