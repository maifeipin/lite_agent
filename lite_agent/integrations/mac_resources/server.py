"""Mac 资源执行端 HTTP 服务：仅监听 Tailscale IP，Bearer Token 可选但默认限制来源。

暴露端点：
  GET  /health             健康检查（不含 token / 快照路径等敏感信息）
  POST /v1/pt/analyze      PT 只读检索，返回脱敏 top-N 结果

由 run_server.py 启动；VPS1 侧通过 skills/ops_pt_resources.py 调用。
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from lite_agent.integrations.mac_resources import pt_service

# 严格 Tailscale CGNAT 网段；仅用于 127.0.0.1 开发回退，非 loopback 绑定必须配 Token
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_loopback_bind(host: str) -> bool:
    try:
        return ipaddress.ip_address(str(host)).is_loopback
    except ValueError:
        return str(host) in ("localhost", "")


class Handler(BaseHTTPRequestHandler):
    server_version = "MacResources/0.1"
    protocol_version = "HTTP/1.1"

    def _cfg(self) -> Dict[str, Any]:
        return pt_service.get_config()

    def _authorized(self) -> bool:
        cfg = self._cfg()
        token = str(cfg.get("token") or "")
        if token:
            header = self.headers.get("Authorization", "")
            return hmac.compare_digest(header, f"Bearer {token}")
        # 无 Token：仅 loopback 绑定 + loopback/Tailscale 来源允许（开发回退）
        host = getattr(self.server, "bind_host", "")
        if not _is_loopback_bind(host):
            return False
        ip_raw = self.client_address[0] if self.client_address else ""
        try:
            ip = ipaddress.ip_address(ip_raw)
        except ValueError:
            return False
        return ip.is_loopback or ip in _TAILSCALE_NET

    def _send(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _deny(self) -> None:
        self._send(403, {"success": False, "error": "forbidden"})

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if not self._authorized():
            return self._deny()
        if path == "/health":
            cfg = self._cfg()
            return self._send(200, {
                "ok": True,
                "service": "mac-resources",
                "ptd_available": __import__("os").path.isfile(str(cfg["ptd_bin"])),
                "auth": "token" if cfg.get("token") else "tailscale-cidr",
                "ptd_busy": pt_service._PTD_LOCK.locked(),
            })
        return self._send(404, {"success": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if not self._authorized():
            return self._deny()
        if path != "/v1/pt/analyze":
            return self._send(404, {"success": False, "error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._send(400, {"success": False, "error": "invalid Content-Length"})
        if length <= 0 or length > 8192:
            return self._send(400, {"success": False, "error": "请求体必须小于 8KB"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._send(400, {"success": False, "error": "请求体不是合法 JSON"})
        if not isinstance(body, dict):
            return self._send(400, {"success": False, "error": "请求体必须是 JSON 对象"})

        try:
            result = pt_service.run_search(
                q=body.get("q", ""), site=body.get("site", ""), match=body.get("match", ""),
                limit=body.get("limit", 8), top=body.get("top", 10),
            )
        except pt_service.InputError as exc:
            return self._send(400, {"success": False, "error": str(exc)})
        except pt_service.BusyError as exc:
            return self._send(503, {"success": False, "error": str(exc)})
        except pt_service.UpstreamError as exc:
            return self._send(502, {"success": False, "error": str(exc)})
        except Exception as exc:  # 兜底：不把栈信息回传 VPS1
            return self._send(500, {"success": False, "error": f"执行端异常：{type(exc).__name__}"})
        return self._send(200, result)

    def log_message(self, fmt: str, *args: Any) -> None:
        # 不记录 Authorization 头；仅记录方法与路径状态码
        print("[mac-resources] " + (fmt % args))


def create_server(host: Optional[str] = None, port: Optional[int] = None) -> ThreadingHTTPServer:
    cfg = pt_service.get_config()
    bind_host = str(host or cfg["host"])
    if not _is_loopback_bind(bind_host) and not str(cfg.get("token") or ""):
        # fail-closed：绑定到 Tailscale/局域网却没配 Token，直接拒绝启动
        raise ValueError("非 loopback 绑定必须配置 Token（PT_MAC_RESOURCES_TOKEN / mac_resources.token）")
    httpd = ThreadingHTTPServer((bind_host, int(port or cfg["port"])), Handler)
    httpd.bind_host = bind_host
    return httpd
