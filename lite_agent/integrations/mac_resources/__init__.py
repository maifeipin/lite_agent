"""Mac 资源执行端：PT 只读检索的单一能力进程（在 Mac 本机独立启动）。

VPS1 不 import 本包；只通过 HTTP 调用 server.py 暴露的 /v1/pt/analyze。
"""
from lite_agent.integrations.mac_resources.pt_service import get_config, run_search

__all__ = ["get_config", "run_search"]
