import os

# PACKAGE_ROOT is the root of the lite_agent package (/.../lite_agent)
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# PROJECT_ROOT is the root of the workspace repository (/.../lite_agent/..)
PROJECT_ROOT = os.path.dirname(PACKAGE_ROOT)

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def is_drill_mode() -> bool:
    """是否处于灾备演练安全隔离模式（DRILL_MODE=1 或 LITE_AGENT_DRILL_MODE=1）。"""
    for key in ("DRILL_MODE", "LITE_AGENT_DRILL_MODE"):
        val = os.environ.get(key)
        if val is not None and val.strip().lower() in _TRUTHY_ENV_VALUES:
            return True
    return False


def get_data_dir() -> str:
    """返回持久化数据根目录，优先读取 LITE_AGENT_DATA_DIR，默认 PROJECT_ROOT/data。"""
    override = (os.environ.get("LITE_AGENT_DATA_DIR") or "").strip()
    return override if override else os.path.join(PROJECT_ROOT, "data")


def get_outbound_proxy_url(default: str = "socks5h://127.0.0.1:18988") -> str:
    """返回出站代理地址，优先读取 OUTBOUND_PROXY_URL 环境变量，空字符串表示显式禁用代理。"""
    if "OUTBOUND_PROXY_URL" in os.environ:
        return os.environ["OUTBOUND_PROXY_URL"].strip()
    return default
