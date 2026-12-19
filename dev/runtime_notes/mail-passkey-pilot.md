# mail 陌生电脑扫码登录试点

本机分支 `codex/mail-passkey-login`。功能默认关闭，生产未切换。首轮仅让指定 Pocket ID 用户查看指定邮箱最近 20 封摘要。此会话不能调用原 Dashboard 管理 API、会审或 PC CLI。现有密码登录与设备令牌保持原状。不要在怀疑被监控的电脑上查看邮件。

## 隔离联调

1. 用独立测试实例、测试身份和副本数据库，在测试终端把正式域名解析至隔离 HTTPS 入口。不要把生产数据库或密钥复制到陌生电脑。以单进程运行，重启即清空本地会话。安装 `dev/requirements/mail-oidc.txt`，启用现有 review_meeting 插件，部署同一版本的 web_dashboard 静态目录。
2. 在 Pocket ID 为试点单独建保密客户端，要求重新认证，启用 Code + PKCE S256。精确登记回调 `https://mail.maifeipin.com/agent/api/v1/auth/passkey/callback`，注销回调 `https://mail.maifeipin.com/backchannel-logout`。核对发现文档中的同源端点、签名算法、auth_time、amr 含 phr 及 sid。用受控环境注入下列值，禁止提交到仓库。

| 环境变量 | 用途 |
|---|---|
| MAIL_PASSKEY_PILOT | `1` 启用只读邮件摘要试点（默认关闭） |
| MAIL_PASSKEY_FULL | `1` 启用完整 Dashboard 统一会话（需同时设置 `MAIL_OIDC_OWNER_USERNAME`，默认关闭） |
| MAIL_OIDC_OWNER_USERNAME | `MAIL_PASSKEY_FULL=1` 时映射的 Dashboard 本地用户名 |
| MAIL_OIDC_ALLOW_REMOTE_OTP | 默认关闭（仅接受 `amr=["phr"]`）；仅当 Pocket ID 已禁用 Email/Admin 一次性码且 Nginx 已 `403` 封死 `/api/one-time-access-email`、`/login/alternative/code`、`/api/one-time-access-token*` 且确需无蓝牙跨设备 `REMOTE_SIGN_IN` 时显式设为 `1`（30 分钟上限 / 15 分钟闲置） |
| MAIL_OIDC_CLIENT_ID、MAIL_OIDC_CLIENT_SECRET | 独立客户端 ID 与密钥 |
| MAIL_OIDC_OWNER_SUB | 从已核实的 https://auth.maifeipin.com 身份读取的唯一 sub |
| MAIL_OIDC_ACCOUNT | 本地 email_summaries 表的准确 account_name，人工确认归属 |
| MAIL_STATEMENT_DB_PATH | 隔离的 SQLite 邮件摘要库 |

3. 入口只接受 HTTPS，由受控 Nginx 覆盖 `Host`、`X-Forwarded-Proto` 与 `proxy_set_header X-Real-IP $remote_addr;`（防止客户端伪造 `X-Real-IP` 绕过应用层限流），剥离 `/agent` 前缀。回调路径禁记查询参数和 Referer，登录、回调、邮件和退出禁止缓存。限制登录频率。仅允许 IdP 来源访问精确注销路由，封禁其他别名、`edge` 共用后端和直接访问 `8887`。测试入口开放前检查 IP ACL 与 DNS，保留 auth 管理、注册和恢复路径限制。
4. 在无既有凭据的新浏览器打开 /login.html，点击「用手机扫码登录」，选择使用其他设备，用附近已注册的手机扫描系统二维码并验证。确认返回 /passkey.html、只显示已绑定邮箱，电脑未写入长期令牌。测试取消、错误账户、重放、掉线、无蓝牙、退出、浏览器后退、15 分钟闲置与 2 小时上限。需核实 Pocket ID 退出页实际完成注销，以及后台注销后下一次读取被拒、页面清空。
5. 用无 VPN 的新电脑与真实手机完成跨设备验收，包括国内网络。现有 auth 整站管理 ACL 在生产仍有效，放开最小登录端点及生产切换须另行授权。若出错，关闭开关并重启试点，撤销试点客户端会话，恢复配套静态页面和代理配置。

## 范围与后续

- `MAIL_PASSKEY_PILOT=1` 仅授予 `mail:pilot_read` 只读邮件摘要权限；`MAIL_PASSKEY_FULL=1` 授予与既有密码登录等价的 `user:general` 完整 Dashboard 权限（含会审、PC Bot、WebSocket、搜索、邮件、账单、收藏与笔记），仍受 15 分钟闲置、2 小时（`phr`）/ 30 分钟（显式开启 `otp` 或无 `sid` 临时会话）上限、15 秒 `introspect` 与 60 秒断连熔断保护。
- **高危操作 Step-up（`action_id + params_hash + 90s TTL + auth_time` 原子消费）尚未在本阶段实现**，当前与既有密码登录保持一致边界，已列入下一阶段独立迭代（含跨实例状态共享与旧密码入口退出计划）。不能将临时会话换成长效管理员令牌。测试中的模拟 IdP 与真实手机验收分别记录。

本机验证用 `python -m pytest dev/tests/features/test_mail_oidc.py` 和 `node dev/tests/frontend/test_mail_passkey.js`。
