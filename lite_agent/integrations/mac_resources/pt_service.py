"""PT 只读检索业务层：调用本机 ptd CLI，串行执行、独立快照、服务端裁剪脱敏。

设计约束（来自 ptd-auto/README.md 与实测）：
- `ptd search --limit N` 的 N 是**站点数**，不是结果条数；每站最多返回约 100 条。
- `ptd download <序号>` 指向全局 `last-search.json`，并发会串单；因此本模块
  每次请求落独立 req_id 快照，并对 ptd 调用加进程内互斥锁。
- 结果中的 `link` 含 passkey 直链、`url` 为详情链接，二者都不得回传 VPS1。
- skill_engine 的 `_cap_tool_result` 上限 12000 字符，裁剪必须在服务端完成。

只读：本模块不调用 ptd download / reseed，也不修改 ptd 的站点配置。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

# ptd 调用不可并发：所有请求串行，且第二次进来时直接返回 busy，避免长队列。
_PTD_LOCK = threading.Lock()
_BUSY_TIMEOUT = 2.0
PTD_TIMEOUT = 300.0

DEFAULTS: Dict[str, Any] = {
    "host": "100.103.70.97",
    "port": 8710,
    "ptd_bin": "/Users/lilee/Projects/PT-Tools/ptd-auto/ptd",
    "snapshot_dir": os.path.join(
        os.path.expanduser("~"), ".local", "share", "lite_agent", "mac_resources", "snapshots"
    ),
    "max_snapshots": 20,
    "token": "",
}

_ENV_KEYS = {
    "host": "PT_MAC_RESOURCES_HOST",
    "port": "PT_MAC_RESOURCES_PORT",
    "ptd_bin": "PTD_BIN",
    "snapshot_dir": "PT_SNAPSHOT_DIR",
    "max_snapshots": "PT_MAX_SNAPSHOTS",
    "token": "PT_MAC_RESOURCES_TOKEN",
}

_SENSITIVE_QUERY = re.compile(
    r"(?i)([?&](?:passkey|authkey|pass|key|token|hash)=)[^&\s\"'<>]+"
)
_SITE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class InputError(Exception):
    """请求参数不合法（HTTP 400）。"""


class BusyError(Exception):
    """已有 ptd 搜索在运行（HTTP 503）。"""


class UpstreamError(Exception):
    """ptd CLI 执行失败（HTTP 502）。"""


def _load_cfg() -> Dict[str, Any]:
    try:
        from lite_agent.core.config_loader import load_config
        cfg = load_config() or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def get_config() -> Dict[str, Any]:
    """读取执行端配置：env > config.json["mac_resources"] > 默认值。不打印 token。"""
    cfg = _load_cfg()
    section = cfg.get("mac_resources") if isinstance(cfg.get("mac_resources"), dict) else {}
    out: Dict[str, Any] = {}
    for key, default in DEFAULTS.items():
        value = os.environ.get(_ENV_KEYS[key]) or section.get(key) or default
        if key in ("port", "max_snapshots"):
            try:
                value = int(value)
            except (TypeError, ValueError):
                value = default
        out[key] = value
    return out


def _scrub(text: Any) -> str:
    """兜底脱敏：任何字符串字段里带鉴权参数的 URL 都洗掉。"""
    if text is None:
        return ""
    return _SENSITIVE_QUERY.sub(r"\1<redacted>", str(text))[:600]


def _size_human(value: Any) -> str:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return ""


def _published(value: Any) -> str:
    try:
        ms = float(value)
        if ms <= 0:
            return ""
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _item_id(item: Dict[str, Any]) -> str:
    """稳定 hash：同一资源跨请求一致，供阶段 3 req_id + item_id 二次复核。

    必须同时包含 siteName 与 site：镜像/聚合站转载时 ptd 会保留相同的 site（原始发布站 id）
    与 id，只有 siteName（搜索所在站）不同。只用 site|id|title|size 会导致跨站撞号，
    使阶段 3 无法确定应推哪个站点的链接。
    """
    # 不含 seeders：做种数会随时间变化，不能作为跨快照的稳定身份
    raw = "|".join(
        str(item.get(k) or "") for k in ("siteName", "site", "id", "title", "size")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _public_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """白名单裁剪：显式不输出 url / link / raw。

    不输出 `site`：它是原始发布站 id，镜像/聚合站转载时与搜索所在站不同，
    容易让 LLM 与用户误判来源站。真实来源站以 `site_name` 表达。
    """
    out: Dict[str, Any] = {
        "item_id": _item_id(item),
        "site_name": _scrub(item.get("siteName")),
        "title": _scrub(item.get("title")),
        "sub_title": _scrub(item.get("subTitle")),
        "category": _scrub(item.get("category")),
        "size_bytes": item.get("size") if isinstance(item.get("size"), (int, float)) else None,
        "size": _size_human(item.get("size")),
        "seeders": item.get("seeders") if isinstance(item.get("seeders"), int) else None,
        "leechers": item.get("leechers") if isinstance(item.get("leechers"), int) else None,
        "completed": item.get("completed") if isinstance(item.get("completed"), int) else None,
        "published": _published(item.get("time")),
    }
    return {k: v for k, v in out.items() if v not in (None, "")}


def _validate(q: Any, site: Any, match: Any, limit: Any, top: Any) -> Tuple[str, str, Optional[re.Pattern], int, int]:
    query = str(q or "").strip()
    if not query or len(query) > 100:
        raise InputError("q 必须是 1-100 字符的搜索关键词")
    site_s = str(site or "").strip()
    if site_s and not _SITE_RE.match(site_s):
        raise InputError("site 只能是字母/数字/下划线/点/横线，长度 1-64")
    match_s = str(match or "").strip()
    if len(match_s) > 200:
        raise InputError("match 不能超过 200 字符")
    pattern = None
    if match_s:
        try:
            pattern = re.compile(match_s, re.IGNORECASE)
        except re.error as exc:
            raise InputError(f"match 不是合法正则：{exc}")
    try:
        limit_n = int(limit)
    except (TypeError, ValueError):
        limit_n = 8
    limit_n = max(1, min(limit_n, 18))  # ptd 当前 18 个在线站
    try:
        top_n = int(top)
    except (TypeError, ValueError):
        top_n = 10
    top_n = max(1, min(top_n, 30))
    return query, site_s, pattern, limit_n, top_n


def _save_snapshot(snapshot_dir: str, max_snapshots: int, payload: Dict[str, Any]) -> None:
    os.makedirs(snapshot_dir, mode=0o700, exist_ok=True)
    path = os.path.join(snapshot_dir, f"search_{payload['req_id']}.json")
    # 快照含原始 link（passkey），仅 Mac 本机可读；阶段 3 需按 req_id 复核。
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    try:
        files = sorted(
            (f for f in os.listdir(snapshot_dir) if f.startswith("search_") and f.endswith(".json")),
            key=lambda f: os.path.getmtime(os.path.join(snapshot_dir, f)),
            reverse=True,
        )
        for old in files[max_snapshots:]:
            os.unlink(os.path.join(snapshot_dir, old))
    except OSError:
        pass


def _summary(items: List[Dict[str, Any]], sites: List[str]) -> Dict[str, Any]:
    seeds = sorted(
        x["seeders"] for x in items if isinstance(x.get("seeders"), int)
    )
    def pct(p: float) -> Optional[int]:
        if not seeds:
            return None
        return seeds[min(len(seeds) - 1, int(len(seeds) * p))]
    by_site: Dict[str, int] = {}
    for x in items:
        # 只按 site_name（搜索所在站）统计：公开项已不再输出语义易误解的 site
        key = x.get("site_name") or "?"
        by_site[key] = by_site.get(key, 0) + 1
    return {
        # 基于实际返回结果的站点统计；某站 0 结果时不会计入（ptd 不回传空站详情）
        "sites_with_results": len(sites),
        "returned_sites": sorted(by_site),
        "by_site": dict(sorted(by_site.items(), key=lambda kv: -kv[1])),
        "seeders_min": seeds[0] if seeds else None,
        "seeders_median": pct(0.5),
        "seeders_p90": pct(0.9),
        "seeders_max": seeds[-1] if seeds else None,
    }


def run_search(q: str = "", site: str = "", match: str = "",
               limit: int = 8, top: int = 10) -> Dict[str, Any]:
    """只读检索 PT：返回脱敏后的 top-N 结构化结果与 req_id。"""
    query, site_s, pattern, limit_n, top_n = _validate(q, site, match, limit, top)
    cfg = get_config()
    ptd_bin = str(cfg["ptd_bin"])
    if not os.path.isfile(ptd_bin) or not os.access(ptd_bin, os.X_OK):
        raise UpstreamError(f"ptd CLI 不可用：{ptd_bin}")

    if not _PTD_LOCK.acquire(timeout=_BUSY_TIMEOUT):
        raise BusyError("已有 PT 搜索在执行，请稍后重试（本执行端串行）")
    try:
        started = time.time()
        cmd = [ptd_bin, "search", query, "--json", "--limit", str(limit_n)]
        if site_s:
            cmd += ["--site", site_s]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=PTD_TIMEOUT,
                cwd=os.path.dirname(ptd_bin) or None,
            )
        except subprocess.TimeoutExpired:
            raise UpstreamError(f"ptd 搜索超时（{int(PTD_TIMEOUT)}s）")
        if proc.returncode != 0:
            # ptd 报错日志偶发带出带 passkey 的直链，先脱敏再回传
            raise UpstreamError(
                f"ptd 退出码 {proc.returncode}：{_scrub((proc.stderr or '')[-400:])}"
            )
        try:
            raw_items = json.loads(proc.stdout)
        except (ValueError, TypeError):
            raise UpstreamError(f"ptd 输出不是 JSON：{_scrub((proc.stdout or '')[:200])}")
        if not isinstance(raw_items, list):
            raise UpstreamError("ptd 输出结构异常（非数组）")

        req_id = uuid.uuid4().hex[:12]
        # 按 siteName（搜索所在站）统计；镜像/聚合站转载时 site 相同而 siteName 不同，
        # 用 site 会把多个站错误压成一个。siteName 缺失时回退 site。
        searched_sites = sorted({
            str(x.get("siteName") or x.get("site") or "")
            for x in raw_items if isinstance(x, dict)
        })
        _save_snapshot(
            str(cfg["snapshot_dir"]), int(cfg["max_snapshots"]),
            {
                "req_id": req_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "query": query, "site": site_s, "match": str(match or ""),
                "searched_sites": searched_sites,
                "items": raw_items,
            },
        )

        public_all = [_public_item(x) for x in raw_items if isinstance(x, dict)]
        if pattern:
            # 中文 PT 站把剧名/中字标识常放在 subTitle，必须一起匹配
            public_all = [
                x for x in public_all
                if pattern.search(f"{x.get('title', '')} {x.get('sub_title', '')}")
            ]
        public_all.sort(key=lambda x: (x.get("seeders") or 0), reverse=True)
        top_items = public_all[:top_n]
        return {
            "success": True,
            "req_id": req_id,
            "query": query,
            "site": site_s,
            "match": str(match or ""),
            "total_raw": len(raw_items),
            "total_matched": len(public_all),
            "truncated": len(public_all) > len(top_items),
            "summary": _summary(public_all, searched_sites),
            "items": top_items,
            "elapsed_s": round(time.time() - started, 1),
            "engine": "mac-ptd-bridge",
        }
    finally:
        _PTD_LOCK.release()
