"""启动 Mac 资源执行端（在 Mac 本机手动/由 launchd 启动，VPS1 不 import）。

    python3 -m lite_agent.integrations.mac_resources.run_server

配置：env PT_MAC_RESOURCES_HOST/PORT/TOKEN 或 config.json["mac_resources"]。
"""
from __future__ import annotations

import argparse

from lite_agent.integrations.mac_resources import pt_service
from lite_agent.integrations.mac_resources.server import create_server


def main() -> None:
    cfg = pt_service.get_config()
    parser = argparse.ArgumentParser(description="Mac 资源执行端（PT 只读检索）")
    parser.add_argument("--host", default=str(cfg["host"]))
    parser.add_argument("--port", type=int, default=int(cfg["port"]))
    args = parser.parse_args()

    httpd = create_server(args.host, args.port)
    auth = "token" if cfg.get("token") else "tailscale-cidr"
    print(f"[mac-resources] listening on http://{args.host}:{args.port}  auth={auth}", flush=True)
    print(f"[mac-resources] ptd={cfg['ptd_bin']}  snapshots={cfg['snapshot_dir']}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("[mac-resources] stopped", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
