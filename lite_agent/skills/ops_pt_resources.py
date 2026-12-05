"""
Skills PT Resources (skills.ops_pt_resources).
PT 只读检索技能薄入口；实际执行在 Mac 本机 integrations/mac_resources/。

只读：guest_ok=False，side_effect=False。不暴露下载直链，也不提供下载/辅种。
阶段 3 的写操作需另行确认后开启。
"""
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from lite_agent.core.skill_engine import skill

DEFAULT_GATEWAY_URL = "http://100.103.70.97:8710"
MAX_RESULT_CHARS = 11000  # skill_engine _cap_tool_result 为 12000，留余量


def _cfg() -> dict:
    try:
        from lite_agent.core.config_loader import load_config
        cfg = load_config() or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _endpoint() -> tuple:
    cfg = _cfg()
    section = cfg.get("mac_resources") if isinstance(cfg.get("mac_resources"), dict) else {}
    url = (
        os.environ.get("PT_MAC_GATEWAY_URL")
        or section.get("gateway_url")
        or DEFAULT_GATEWAY_URL
    ).rstrip("/")
    token = (
        os.environ.get("PT_MAC_GATEWAY_TOKEN")
        or section.get("token")
        or ""
    )
    try:
        timeout = float(os.environ.get("PT_MAC_GATEWAY_TIMEOUT") or section.get("timeout") or 120)
    except (TypeError, ValueError):
        timeout = 120.0
    return url, str(token).strip(), timeout


def _fetch(payload: dict) -> dict:
    url, token, timeout = _endpoint()
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{url}/v1/pt/analyze",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        try:
            parsed = json.loads(detail)
        except ValueError:
            parsed = {"error": detail}
        return {
            "success": False,
            "status": exc.code,
            "error": parsed.get("error") or f"Mac 执行端 HTTP {exc.code}",
        }
    except Exception as exc:
        return {"success": False, "error": f"Mac 执行端不可达：{exc}"}


@skill(
    name="search_pt_resources",
    description=(
        "在 Mac 的 PT 站搜索影视/软件等资源并解析结果，只读。"
        "返回标题、原始站点、搜索站、大小、做种数、字幕描述和 req_id；"
        "下载直链已脱敏。支持按站点、剧名正则精确过滤。不做下载或辅种。"
    ),
    params={
        "q": {"type": "string", "description": "搜索关键词，如剧名 'Slow Horses' 或 ' ubuntu 24.04 '"},
        "site": {"type": "string", "description": "限定站点 id，留空则搜索默认 8 个在线站", "default": ""},
        "match": {"type": "string", "description": "对标题做正则过滤，如 'slow.horses.*s06'（点号可通配）", "default": ""},
        "limit": {"type": "integer", "description": "搜索站点数，1-18（不是结果条数）", "default": 8},
        "top": {"type": "integer", "description": "返回条数，1-30，按做种数排序", "default": 10},
    },
    tags=["pt", "search", "readonly"],
    guest_ok=False,
    guard_keywords=["PT", "种子", "做种", "搜片", "搜电影", "找剧", "辅种", "磁力"],
    guard_prompt="检索 PT 资源请调用 search_pt_resources；不要臆测站点、大小或做种数。",
    guard_threshold=1,
    side_effect=False,
)
def search_pt_resources(q: str = "", site: str = "", match: str = "",
                        limit: int = 8, top: int = 10) -> str:
    result = _fetch({"q": q, "site": site, "match": match, "limit": limit, "top": top})
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if len(text) > MAX_RESULT_CHARS:
        # 服务端已按 top-N 裁剪；这里只做兜底，避免触发引擎的 12000 字符拦腰截断。
        items = result.get("items") or []
        while items and len(text) > MAX_RESULT_CHARS:
            items.pop()
            result["items"] = items
            result["truncated"] = True
            text = json.dumps(result, ensure_ascii=False, indent=2)
    return text


__all__ = ["search_pt_resources"]
