# Mac 资源执行端（PT 只读检索）

在 **Mac 本机**启动的单一能力 HTTP 执行端。VPS1 不 import 本包，只通过 HTTP 调用。
对应技能：`lite_agent/skills/ops_pt_resources.py`（`search_pt_resources`）。

## 为什么存在

- PT 的重逻辑（Chrome 原生通信桥 `com.ptd.native`、站点 cookie、ptd CLI）都在 Mac 上，不复制到 VPS1。
- `ptd download <序号>` 指向全局 `last-search.json`，并发会串单；执行端串行调用并落独立 `req_id` 快照。
- `skill_engine._cap_tool_result` 上限 12000 字符，因此裁剪与脱敏在服务端完成。

## 启动

```bash
cd /Users/lilee/Projects/lite_agent
python3 -m lite_agent.integrations.mac_resources.run_server
# 或指定：--host 127.0.0.1 --port 8711
```

前置：`ptd` 原生通信桥在线（`cd /Users/lilee/Projects/PT-Tools/ptd-auto && ./ptd status`）。

## 配置（env > config.json["mac_resources"] > 默认值）

| 用途 | 环境变量 | config.json 键 | 默认值 |
|---|---|---|---|
| 监听地址 | `PT_MAC_RESOURCES_HOST` | `host` | `100.103.70.97`（Tailscale IP） |
| 端口 | `PT_MAC_RESOURCES_PORT` | `port` | `8710` |
| 访问 Token | `PT_MAC_RESOURCES_TOKEN` | `token` | 空 |
| ptd 路径 | `PTD_BIN` | `ptd_bin` | `/Users/lilee/Projects/PT-Tools/ptd-auto/ptd` |
| 快照目录 | `PT_SNAPSHOT_DIR` | `snapshot_dir` | `~/.local/share/lite_agent/mac_resources/snapshots` |
| 保留快照数 | `PT_MAX_SNAPSHOTS` | `max_snapshots` | `20` |

**鉴权 fail-closed**：非 loopback 绑定（如默认 Tailscale IP）**必须配置 Token**，否则拒绝启动；
无 Token 仅允许绑定 `127.0.0.1` 做本机开发，且来源用严格的 `ipaddress.ip_network("100.64.0.0/10")`
判断（不再用 `ip.startswith("100.")`）。

**推荐两端统一走 `config.json["mac_resources"]["token"]`**，避免 Mac 侧 `PT_MAC_RESOURCES_TOKEN`
与 VPS1 侧 `PT_MAC_GATEWAY_TOKEN` 两个环境变量名配错；env 仅作覆盖用。
VPS1 侧地址用 `PT_MAC_GATEWAY_URL`（或 `config.json["mac_resources"]["gateway_url"]`，
默认 `http://100.103.70.97:8710`），HTTP 超时默认 **120s**（`PT_MAC_GATEWAY_TIMEOUT` 可覆盖）。

> 快照含原始 `link`（带 passkey），权限 0600，只留在 Mac 本机；不对外暴露快照读取端点。

## 接口

`GET /health` → `{"ok": true, "service": "mac-resources", "ptd_available": bool, "auth": "token"|"tailscale-cidr", "ptd_busy": bool}`

`POST /v1/pt/analyze`

```json
{"q": "Slow Horses", "site": "hhanclub", "match": "slow.horses.*s06", "limit": 8, "top": 10}
```

- `limit` 是**搜索站点数**（1–18），不是结果条数；`top` 是返回条数（1–30，按做种排序）。
- `match` 是对 **`title + sub_title`** 的正则（忽略大小写），点号可当通配符；
  中文剧名和「中字」标识常只在 `sub_title`，所以两者都扫。
- 返回 `req_id / total_raw / total_matched / truncated / summary / items`。
- `items` 白名单字段：`item_id, site_name, title, sub_title, category, size, size_bytes, seeders, leechers, completed, published`。
  **不含 `url` / `link` / `raw`**，且所有字符串兜底洗掉 `passkey/authkey/token` 等查询参数。
  也不含 `site`：它是**原始发布站 id**，镜像/聚合站转载时与搜索所在站不同，
  容易误判来源站；真实来源站以 `site_name`（搜索所在站）表达。
- `item_id` 哈希输入为 `siteName|site|id|title|size`（不含 seeders）：跨站唯一，
  同一资源在镜像/聚合站转载时不会撞号，供阶段 3 `req_id + item_id` 二次复核。

错误码：400 参数错误 / 403 鉴权失败 / 503 已有搜索在执行 / 502 ptd 失败 / 500 执行端异常。

## 已知边界

- `summary.sites_with_results` 只统计**有返回结果**的站点；ptd 不回传空站详情，所以某站 0 条时不会计入。
- 标题里的分辨率/字幕/季集是从标题文本与 `subTitle` 解析，站点并不保证准确。
- **下载 / 辅种不在此阶段**：阶段 3 需凭 `req_id + item_id` 在 Mac 端复核标题与大小后再推送 qB，
  并校验快照 `created_at`（超过 24 小时应要求重新搜索）。
