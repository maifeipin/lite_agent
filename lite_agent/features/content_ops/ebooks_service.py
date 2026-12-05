"""
个人知识库 · 电子书检索服务 (features.content_ops.ebooks_service).

只经 Mac 上已有的只读 Meilisearch 代理（Tailscale IP）查询 ebooks 索引，
不在 VPS1 复制书库、不查 SQLite、不写任何数据。与 note/favorite 共用
require_kb_owner 的所有者鉴权；技能层与本模块共享同一查询函数。

配置（按优先级）：
  env EBOOKS_MEILI_URL > config.json 的 ebooks.meili_url > 默认 Tailscale 代理
  env EBOOKS_MEILI_TOKEN > config.json 的 ebooks.token（可选，代理加固后启用）
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_EBOOKS_MEILI_URL = "http://100.103.70.97:7700"
EBOOKS_INDEX = "ebooks"
PREFLIGHT_TIMEOUT = 3.0
SEARCH_TIMEOUT = 5.0
MAX_LIMIT = 50
DEFAULT_LIMIT = 20

# 只回传这些字段：既有完整书目信息，又不把 raw_filenames 等无关长文本塞进 LLM 上下文
RETURN_FIELDS = [
    "book_id", "title", "author", "translator", "publisher", "isbn",
    "edition_norm", "edition_raw", "primary_format", "formats",
    "primary_size", "primary_source", "location_count", "tier",
    "llm_category", "rule_category", "has_audio", "audio_count",
    "is_boxset", "curated_source", "tags",
]


def _load_cfg() -> Dict[str, Any]:
    try:
        from lite_agent.core.config_loader import load_config
        cfg = load_config() or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _endpoint() -> Tuple[str, str]:
    """返回 (base_url, token)。配置只读，不打印 token。"""
    cfg = _load_cfg()
    ebooks_cfg = cfg.get("ebooks", {}) if isinstance(cfg.get("ebooks"), dict) else {}
    base = (
        os.environ.get("EBOOKS_MEILI_URL")
        or ebooks_cfg.get("meili_url")
        or DEFAULT_EBOOKS_MEILI_URL
    ).rstrip("/")
    token = (
        os.environ.get("EBOOKS_MEILI_TOKEN")
        or ebooks_cfg.get("token")
        or ""
    )
    return base, str(token).strip()


def _headers(token: str) -> Dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _request(path: str, method: str = "GET", data: Any = None,
             timeout: float = SEARCH_TIMEOUT) -> Tuple[bool, Any, str]:
    base, token = _endpoint()
    url = f"{base}{path}"
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, headers=_headers(token), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return True, (json.loads(raw) if raw else {}), ""
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        return False, {}, f"HTTP {e.code}: {detail}"
    except Exception as e:
        return False, {}, str(e)


def preflight() -> Dict[str, Any]:
    """短超时预检：代理是否在线、ebooks 索引文档数、是否配置了 Token。"""
    base, token = _endpoint()
    ok, health, err = _request("/health", timeout=PREFLIGHT_TIMEOUT)
    if not ok:
        return {
            "preflight_ok": False,
            "detail": f"电子书代理不可达（{base}）：{err}",
            "meili_configured": True,
            "documents": None,
        }
    ok2, stats, err2 = _request("/indexes/ebooks/stats", timeout=PREFLIGHT_TIMEOUT)
    if not ok2:
        return {
            "preflight_ok": False,
            "detail": f"代理在线但 ebooks 索引不可用：{err2}",
            "meili_configured": True,
            "documents": None,
        }
    return {
        "preflight_ok": True,
        "detail": f"电子书代理可用（{health.get('status', 'available')}）",
        "meili_configured": True,
        "documents": int(stats.get("numberOfDocuments") or 0),
        "token_enabled": bool(token),
    }


def _clean(item: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: item.get(k) for k in RETURN_FIELDS if item.get(k) not in (None, "", [], 0, False)}
    # 书名可能极长；LLM 上下文里保留可辨识前缀即可
    if isinstance(out.get("title"), str) and len(out["title"]) > 160:
        out["title"] = out["title"][:160] + "…"
    out.setdefault("book_id", item.get("book_id") or "")
    return out


def _build_filter(publisher: str, tier: str,
                  llm_category: str, primary_format: str) -> str:
    """只拼 Meilisearch filterableAttributes 内的字段。

    author 仅是可搜索字段（searchableAttributes），不在 filterableAttributes；
    传 author = "..." 会触发 HTTP 400，故作者改由 search_ebooks 并入 q 全文检索。
    """
    clauses = []
    for field, value in (
        ("publisher", publisher), ("tier", tier),
        ("llm_category", llm_category), ("primary_format", primary_format),
    ):
        value = str(value or "").strip()
        if not value:
            continue
        # Meilisearch filter 字符串用双引号包裹；转义内部反斜杠和双引号
        safe = value.replace("\\", "\\\\").replace('"', '\\"')
        clauses.append(f'{field} = "{safe}"')
    return " AND ".join(clauses)


def search_ebooks(q: str = "", limit: int = DEFAULT_LIMIT, author: str = "",
                  publisher: str = "", tier: str = "", llm_category: str = "",
                  primary_format: str = "") -> Dict[str, Any]:
    """检索电子书。返回 {"success", "items", "estimatedTotalHits", "engine"}。

    页面与 @skill 共用此函数；只读，limit 上限 MAX_LIMIT，字段白名单裁剪。
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    limit = max(1, min(limit, MAX_LIMIT))
    # author 不能进 filter（索引未设为 filterable），改为并入 q 全文检索；
    # 作者字段常带国籍前缀（如 "[英]大卫·休谟"），全文匹配比精确 = 召回更稳。
    terms = [str(q or "").strip(), str(author or "").strip()]
    query = " ".join(t for t in terms if t)
    payload: Dict[str, Any] = {
        "q": query,
        "limit": limit,
        "attributesToRetrieve": RETURN_FIELDS,
    }
    filter_expr = _build_filter(publisher, tier, llm_category, primary_format)
    if filter_expr:
        payload["filter"] = filter_expr

    ok, data, err = _request(
        f"/indexes/{EBOOKS_INDEX}/search", method="POST", data=payload,
        timeout=SEARCH_TIMEOUT,
    )
    if not ok:
        return {
            "success": False,
            "error": f"电子书检索失败：{err}",
            "items": [],
            "engine": "unavailable",
        }
    hits = data.get("hits") or []
    return {
        "success": True,
        "items": [_clean(h) for h in hits if isinstance(h, dict)],
        "estimatedTotalHits": int(data.get("estimatedTotalHits") or len(hits)),
        "query": query,
        "limit": limit,
        "engine": "mac-meilisearch-proxy",
    }


def get_ebook_citation(book_id: str) -> Dict[str, Any]:
    """按 book_id 取一条书目，供「引用到对话」时复核展示，避免前端用过期列表拼文本。"""
    bid = re.sub(r"[^A-Za-z0-9_.-]", "", str(book_id or ""))[:128]
    if not bid:
        return {"success": False, "error": "book_id 无效", "book": None}
    ok, data, err = _request(
        f"/indexes/{EBOOKS_INDEX}/documents/{urllib.parse.quote(bid)}",
        timeout=PREFLIGHT_TIMEOUT,
    )
    if not ok:
        return {"success": False, "error": f"取书失败：{err}", "book": None}
    return {"success": True, "book": _clean(data) if isinstance(data, dict) else {}}
