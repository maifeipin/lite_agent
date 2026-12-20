# -*- coding: utf-8 -*-
import os
import re
from typing import Optional, Tuple
from urllib.parse import quote

import requests

# PostgreSQL 的 text 类型不接受 0x00：抓取来的 HTML 转 Markdown 时常混入 NUL
# 等控制字符，直接入库会让 HedgeDoc 后端 500
# （invalid byte sequence for encoding "UTF8": 0x00）。
# 上传前统一清洗，保留换行与制表符。
_CONTROL_CHARS_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UNRESOLVED_PLACEHOLDER_RE = re.compile(r"\$\{[^}]*\}")
_HD2_TOKEN_RE = re.compile(r"^hd2\.([A-Za-z0-9_-]{11})\.([A-Za-z0-9_-]{86})$")

_API_PREFIX_V2 = "/api/v2"
_API_PREFIX_PRIVATE = "/api/private"


def extract_hedgedoc_token_key_id(token: str) -> str:
    """从 HedgeDoc v2 API Token (hd2.<keyId>.<secret>) 提取公开的 keyId。

    仅返回 11 位 keyId，绝不暴露 secret；格式不匹配时返回空字符串。
    """
    m = _HD2_TOKEN_RE.match(str(token or "").strip())
    return m.group(1) if m else ""


def resolve_hedgedoc_auth_mode(hc_config: dict) -> Tuple[str, str, str]:
    """解析 HedgeDoc 上传鉴权模式（Fail-Closed，供上传与健康巡检共用）。

    规则：
    1. 只要配置显式指定 auth_mode=api_token/token/v2，或配置字典中存在 "api_token" 键，
       或环境变量中存在 HEDGEDOC_API_TOKEN，则强制使用 /api/v2 Bearer Token 模式，
       绝不因 Token 缺失、空值、未展开占位符 (${...}) 或服务端 401/403 而降级到本地密码登录。
    2. 仅当上述条件均不满足（纯旧配置）或显式 auth_mode=local 时，才允许使用历史
       /api/private/auth/local/login 通道。
    """
    raw_mode = str(hc_config.get("auth_mode") or "").strip().lower()
    if raw_mode and raw_mode not in ("api_token", "token", "v2", "local"):
        return "invalid", "", f"不支持的 auth_mode={raw_mode!r}"

    env_has_token = "HEDGEDOC_API_TOKEN" in os.environ
    cfg_has_token = "api_token" in hc_config
    use_token_mode = (
        raw_mode in ("api_token", "token", "v2")
        or (raw_mode == "" and (env_has_token or cfg_has_token))
    )

    if not use_token_mode:
        return "local", "", ""

    if env_has_token:
        raw_token = str(os.environ.get("HEDGEDOC_API_TOKEN") or "").strip()
    else:
        raw_token = str(hc_config.get("api_token") or "").strip()

    if not raw_token:
        return "api_token", "", "API Token 为空或环境变量未注入"
    if _UNRESOLVED_PLACEHOLDER_RE.search(raw_token):
        return "api_token", "", "API Token 包含未展开占位符"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_token):
        return "api_token", "", "API Token 包含非法空白或控制字符"
    return "api_token", raw_token, ""


_resolve_auth_mode = resolve_hedgedoc_auth_mode


def _note_url(public_url: str, alias: str) -> str:
    """拼接笔记的公网访问地址。

    HedgeDoc v2 的笔记路由是 /n/{alias}；根路径 /{alias} 只是 v1 直链的
    兼容入口（frontend/src/app/(editor)/[id]/page.tsx 里 getNote 后判
    metadata.version !== 1 即 notFound），直接给 /{alias} 会得到
    "Page not found"。因此统一走 /n/。
    """
    return f"{public_url.rstrip('/')}/n/{alias}"


def _build_request_headers(
    session,
    base_url: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
    content_type: Optional[str] = None,
    need_csrf: bool = True,
) -> Optional[dict]:
    """按通道构造鉴权请求头：/api/v2 使用 Bearer Token（免 CSRF），/api/private 使用 CSRF。"""
    headers = {}
    if api_prefix == _API_PREFIX_V2:
        if not bearer_token:
            return None
        headers["Authorization"] = f"Bearer {bearer_token}"
    elif need_csrf:
        csrf_resp = session.get(f"{base_url}/api/private/csrf/token", timeout=5)
        if csrf_resp.status_code != 200:
            return None
        csrf = csrf_resp.json().get("token")
        if not csrf:
            return None
        headers["csrf-token"] = csrf

    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _get_note_permissions(
    session,
    base_url: str,
    alias: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> Optional[dict]:
    """回读单篇笔记的权限 DTO，用于幂等校验与 Fail-Closed 复核。"""
    try:
        headers = _build_request_headers(
            session,
            base_url,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
            need_csrf=False,
        )
        if headers is None:
            return None
        kwargs = {"timeout": 10}
        if headers:
            kwargs["headers"] = headers
        resp = session.get(
            f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions",
            **kwargs,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _parse_group_permissions(data: dict) -> Optional[dict]:
    """严格解析 sharedToGroups 为 {groupName: canEdit}；畸形结构返回 None。"""
    raw_groups = data.get("sharedToGroups")
    if not isinstance(raw_groups, list):
        return None
    parsed = {}
    for item in raw_groups:
        if not isinstance(item, dict):
            return None
        name = item.get("groupName")
        can_edit = item.get("canEdit")
        if not isinstance(name, str) or not name or not isinstance(can_edit, bool):
            return None
        parsed[name] = can_edit
    return parsed


def _restrict_note_to_owner(
    session,
    base_url: str,
    alias: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> bool:
    """把 v2 新笔记收紧为仅 owner 可见，并通过 GET 权限复核闭环。

    服务端默认权限配置为 owner-only (DEFAULT_EVERYONE=deny, DEFAULT_LOGGED_IN=deny)
    时，removeGroupPermission() 会因权限记录本就不存在而返回 404；因此对 DELETE
    接受 404，随后强制通过 GET /metadata/permissions 复核 publiclyVisible=False
    且无任何组权限（含 _EVERYONE/_LOGGED_IN），兼顾幂等与 Fail-Closed。
    """
    try:
        del_headers = _build_request_headers(
            session,
            base_url,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
            content_type=None,
            need_csrf=True,
        )
        if del_headers is None:
            return False
        for group in ("_EVERYONE", "_LOGGED_IN"):
            # DELETE 不能带 application/json 空体（NestJS/Fastify 400）
            resp = session.delete(
                f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions/groups/{group}",
                headers=del_headers,
                timeout=10,
            )
            if resp.status_code not in (200, 201, 204, 404):
                return False

        vis_headers = dict(del_headers)
        vis_headers["Content-Type"] = "application/json"
        vis_body = (
            {"newPubliclyVisible": False}
            if api_prefix == _API_PREFIX_V2
            else {"publiclyVisible": False}
        )
        vis = session.put(
            f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions/visibility",
            json=vis_body,
            headers=vis_headers,
            timeout=10,
        )
        if vis.status_code not in (200, 201, 204):
            return False

        # 强制 GET 复核：避免 DELETE 404 掩盖路由错误或残留组权限，同时对已安全笔记幂等放行
        perms = _get_note_permissions(
            session,
            base_url,
            alias,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
        )
        if perms is None:
            return False
        groups = _parse_group_permissions(perms)
        if groups is None:
            return False
        return perms.get("publiclyVisible") is False and len(groups) == 0
    except Exception:
        return False


def _share_note_readonly(
    session,
    base_url: str,
    alias: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> bool:
    """把【这一篇】笔记开放为匿名只读（并清除 _LOGGED_IN 防止普通登录用户编辑）。

    步骤：
      1. DELETE .../permissions/groups/_LOGGED_IN（404 视为已不存在，幂等）
      2. PUT    .../permissions/groups/_EVERYONE  {"canEdit": false}
      3. PUT    .../permissions/visibility        {"newPubliclyVisible": true} (v2) / {"publiclyVisible": true} (private)
      4. GET    .../permissions                   复核 publiclyVisible=True、_EVERYONE=False、
                                                  不含 _LOGGED_IN 且全部组权限均不可写。
    """
    try:
        del_headers = _build_request_headers(
            session,
            base_url,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
            content_type=None,
            need_csrf=True,
        )
        if del_headers is None:
            return False

        # 必须先清除 _LOGGED_IN，避免默认 _LOGGED_IN=write 导致公开只读笔记仍可被登录用户编辑
        rm_logged_in = session.delete(
            f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions/groups/_LOGGED_IN",
            headers=del_headers,
            timeout=10,
        )
        if rm_logged_in.status_code not in (200, 201, 204, 404):
            return False

        json_headers = dict(del_headers)
        json_headers["Content-Type"] = "application/json"

        group = session.put(
            f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions/groups/_EVERYONE",
            json={"canEdit": False},
            headers=json_headers,
            timeout=10,
        )
        if group.status_code not in (200, 201):
            return False

        vis_body = (
            {"newPubliclyVisible": True}
            if api_prefix == _API_PREFIX_V2
            else {"publiclyVisible": True}
        )
        vis = session.put(
            f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions/visibility",
            json=vis_body,
            headers=json_headers,
            timeout=10,
        )
        if vis.status_code not in (200, 201, 204):
            return False

        # 复核全部组权限：确认仅匿名只读且不存在任何可写组或 _LOGGED_IN 权限
        perms = _get_note_permissions(
            session,
            base_url,
            alias,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
        )
        if perms is None:
            return False
        groups = _parse_group_permissions(perms)
        if groups is None:
            return False
        return (
            perms.get("publiclyVisible") is True
            and groups.get("_EVERYONE") is False
            and "_LOGGED_IN" not in groups
            and all(can_edit is False for can_edit in groups.values())
        )
    except Exception:
        return False


def _share_note_with_user(
    session,
    base_url: str,
    alias: str,
    username: str,
    can_edit: bool = False,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> bool:
    """把单篇笔记共享给某个注册用户（默认只读），返回是否成功。"""
    try:
        if not username:
            return False
        headers = _build_request_headers(
            session,
            base_url,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
            content_type="application/json",
            need_csrf=True,
        )
        if headers is None:
            return False
        resp = session.put(
            f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions/users/{quote(username, safe='')}",
            json={"canEdit": bool(can_edit)},
            headers=headers,
            timeout=10,
        )
        if resp.status_code not in (200, 201):
            return False
        data = resp.json() if resp.content else {}
        return any(
            (u.get("username") or "").lower() == username.lower()
            and bool(u.get("canEdit", False)) is bool(can_edit)
            for u in (data.get("sharedToUsers") or [])
            if isinstance(u, dict)
        )
    except Exception:
        return False


def _get_current_api_username(
    session,
    base_url: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> str:
    """只读查询当前凭证对应的 HedgeDoc 用户名，用于转交异常回查时校验是否仍归原上传者。"""
    try:
        headers = _build_request_headers(
            session,
            base_url,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
            need_csrf=False,
        )
        if headers is None:
            return ""
        kwargs = {"timeout": 10}
        if headers:
            kwargs["headers"] = headers
        resp = session.get(f"{base_url}{api_prefix}/me", **kwargs)
        if resp.status_code != 200:
            return ""
        data = resp.json()
        return str(data.get("username") or "").strip() if isinstance(data, dict) else ""
    except Exception:
        return ""


def _inspect_note_owner_readonly(
    session,
    base_url: str,
    alias: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> Tuple[str, str]:
    """只读回查单篇笔记当前 owner。

    返回 (status, owner_username)：
      - ("ok", "<owner>") : HTTP 200 且解析到非空 owner 字符串
      - ("forbidden", "") : HTTP 401/403（私有笔记已失权，极可能已完成转交）
      - ("unknown", "")   : 其他 HTTP 状态、缺字段或网络/超时异常
    """
    try:
        headers = _build_request_headers(
            session,
            base_url,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
            need_csrf=False,
        )
        if headers is None:
            return "unknown", ""
        kwargs = {"timeout": 10}
        if headers:
            kwargs["headers"] = headers
        resp = session.get(
            f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions",
            **kwargs,
        )
        if resp.status_code in (401, 403):
            return "forbidden", ""
        if resp.status_code != 200:
            return "unknown", ""
        data = resp.json()
        if not isinstance(data, dict):
            return "unknown", ""
        cur_owner = str(data.get("owner") or "").strip()
        if not cur_owner:
            return "unknown", ""
        return "ok", cur_owner
    except Exception:
        return "unknown", ""


def _transfer_note_owner_status(
    session,
    base_url: str,
    alias: str,
    username: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> str:
    """尝试转交笔记所有者并返回明确三态，严禁把结果不明当成未写入。

    返回值：
      - "ok"      : HTTP 200/201 且响应 owner 与目标 username 一致
      - "rejected": 明确同步业务拒绝（HTTP 400 / 404 / 422 或缺少目标用户名），
                    仍须配合只读回查确认当前仍归真实上传者后才允许止损删除
      - "unknown" : 其余全部情况（所有 5xx、401/403/408/429、200/201 响应不符、
                    超时/网络异常），结果不确定：仅只读回查确认已归目标 owner 时
                    返回成功，否则一律保留笔记并告警，严禁删除
    """
    if not username:
        return "rejected"
    try:
        headers = _build_request_headers(
            session,
            base_url,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
            content_type="application/json",
            need_csrf=True,
        )
        if headers is None:
            return "unknown"
        payload = (
            {"newOwner": username}
            if api_prefix == _API_PREFIX_V2
            else {"owner": username}
        )
        resp = session.put(
            f"{base_url}{api_prefix}/notes/{alias}/metadata/permissions/owner",
            json=payload,
            headers=headers,
            timeout=10,
        )
        if resp.status_code in (200, 201):
            data = resp.json() if resp.content else {}
            if not isinstance(data, dict):
                return "unknown"
            perms = data.get("permissions")
            returned_owner = (
                perms.get("owner")
                if isinstance(perms, dict) and perms.get("owner")
                else data.get("owner")
            )
            if str(returned_owner or "").lower() == username.lower():
                return "ok"
            return "unknown"
        if resp.status_code in (400, 404, 422):
            return "rejected"
        return "unknown"
    except Exception:
        return "unknown"


def _transfer_note_owner(
    session,
    base_url: str,
    alias: str,
    username: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> bool:
    """兼容包装：仅当转交明确确认成功时返回 True。"""
    return (
        _transfer_note_owner_status(
            session,
            base_url,
            alias,
            username,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
        )
        == "ok"
    )


def _delete_note(
    session,
    base_url: str,
    alias: str,
    api_prefix: str = _API_PREFIX_PRIVATE,
    bearer_token: Optional[str] = None,
) -> bool:
    """尽力删除笔记（keepMedia=true 仅解除媒体关联），用于收紧权限失败后的止损。

    返回是否确认删除（204/200 成功，404 视为已不存在）；其余状态/异常返回 False，
    调用方必须如实上报残留风险，不得在未确认时宣称已删除。
    """
    try:
        headers = _build_request_headers(
            session,
            base_url,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
            content_type="application/json",
            need_csrf=True,
        )
        if headers is None:
            return False
        resp = session.request(
            "DELETE",
            f"{base_url}{api_prefix}/notes/{alias}",
            json={"keepMedia": True},
            headers=headers,
            timeout=10,
        )
        return resp.status_code in (200, 201, 204, 404)
    except Exception:
        return False


def _finalize_uploaded_note(
    session,
    target_url: str,
    public_url: str,
    primary_alias: str,
    public: bool,
    owner: str,
    share_readers,
    api_prefix: str,
    bearer_token: Optional[str] = None,
    uploader_username: str = "",
) -> str:
    """对刚创建的笔记执行权限收紧/公开、只读共享与 owner 转交。"""
    if public:
        if not _share_note_readonly(
            session,
            target_url,
            primary_alias,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
        ):
            # 公开设置未通过全组权限复核：退回收紧为仅本人可见；若收紧也失败则删除止损
            if _restrict_note_to_owner(
                session,
                target_url,
                primary_alias,
                api_prefix=api_prefix,
                bearer_token=bearer_token,
            ):
                print(
                    "⚠️ [HedgeDoc Uploader] 本篇公开设置失败，"
                    f"已退回仅本人可见：{_note_url(public_url, primary_alias)}"
                )
            else:
                if _delete_note(
                    session,
                    target_url,
                    primary_alias,
                    api_prefix=api_prefix,
                    bearer_token=bearer_token,
                ):
                    print("❌ [HedgeDoc Uploader] 本篇公开设置及回退收紧均失败，已删除笔记并放弃上传")
                else:
                    print(
                        "❌ [HedgeDoc Uploader] 本篇公开设置及回退收紧均失败，且删除未确认："
                        f"笔记 {primary_alias} 可能残留在 {target_url}，需人工核查清理"
                    )
                return ""
    elif not _restrict_note_to_owner(
        session,
        target_url,
        primary_alias,
        api_prefix=api_prefix,
        bearer_token=bearer_token,
    ):
        # 收紧失败 = 内容可能处于非 owner-only 状态，删除止损
        if _delete_note(
            session,
            target_url,
            primary_alias,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
        ):
            print("❌ [HedgeDoc Uploader] 无法收紧为仅本人可见，已删除笔记并放弃上传")
        else:
            print(
                "❌ [HedgeDoc Uploader] 无法收紧为仅本人可见，且删除未确认："
                f"笔记 {primary_alias} 可能残留在 {target_url}，需人工核查清理"
            )
        return ""

    # 额外共享只读（必须在转移 owner 之前，调用者还是 owner）
    for reader in share_readers:
        if not _share_note_with_user(
            session,
            target_url,
            primary_alias,
            reader,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
        ):
            print(
                "⚠️ [HedgeDoc Uploader] 共享只读失败："
                f"{reader} @ {_note_url(public_url, primary_alias)}"
            )

    # 转移 owner 放最后：转完原账号就没有 FULL 权限了
    if owner:
        transfer_state = _transfer_note_owner_status(
            session,
            target_url,
            primary_alias,
            owner,
            api_prefix=api_prefix,
            bearer_token=bearer_token,
        )
        if transfer_state != "ok":
            # 无论明确拒绝还是结果不确定，均先只读回查当前归属：
            # 1. 回查确认已归属目标 owner -> 返回成功 URL；
            # 2. 仅当明确拒绝 (rejected) 且回查确认当前仍归真实上传者时，才允许止损删除；
            # 3. 其余全部情况（所有 5xx/超时/401/403/408/429/响应不符/回查不确认）一律保留笔记并告警，严禁删除。
            recheck_state, observed_owner = _inspect_note_owner_readonly(
                session,
                target_url,
                primary_alias,
                api_prefix=api_prefix,
                bearer_token=bearer_token,
            )
            if recheck_state == "ok" and observed_owner.lower() == owner.lower():
                return _note_url(public_url, primary_alias)

            confirmed_rejected_and_uploader = False
            if transfer_state == "rejected" and recheck_state == "ok":
                expected_uploader = str(uploader_username or "").strip()
                if not expected_uploader:
                    expected_uploader = _get_current_api_username(
                        session,
                        target_url,
                        api_prefix=api_prefix,
                        bearer_token=bearer_token,
                    )
                if expected_uploader and observed_owner.lower() == expected_uploader.lower():
                    confirmed_rejected_and_uploader = True

            if api_prefix == _API_PREFIX_V2:
                if confirmed_rejected_and_uploader:
                    if _delete_note(
                        session,
                        target_url,
                        primary_alias,
                        api_prefix=api_prefix,
                        bearer_token=bearer_token,
                    ):
                        print(
                            f"❌ [HedgeDoc Uploader] API Token 模式下所有者转给 {owner} 被明确拒绝"
                            "（rejected），回查确认仍归原上传者并已删除孤立笔记"
                        )
                    else:
                        print(
                            f"❌ [HedgeDoc Uploader] API Token 模式下所有者转给 {owner} 被明确拒绝"
                            f"（rejected），且删除未确认：笔记 {primary_alias} "
                            f"可能残留在 {target_url}，需人工核查清理"
                        )
                else:
                    print(
                        f"❌ [HedgeDoc Uploader] API Token 模式下所有者转给 {owner} 结果未确认"
                        f"（{transfer_state}），为防止误删已转交或在途笔记已保留现场："
                        f"笔记 {primary_alias} @ {target_url}，请人工核查归属（未返回成功）"
                    )
                return ""

            # 历史 /api/private 模式：仅在明确拒绝且回查确认仍归原上传者时才尝试降级共享或止损删除
            if not confirmed_rejected_and_uploader:
                print(
                    f"❌ [HedgeDoc Uploader] 所有者转给 {owner} 结果未确认（{transfer_state}），"
                    f"已保留笔记 {primary_alias} @ {target_url} 供人工核查（未返回成功）"
                )
                return ""

            if _share_note_with_user(
                session,
                target_url,
                primary_alias,
                owner,
                api_prefix=api_prefix,
                bearer_token=bearer_token,
            ):
                print(
                    f"⚠️ [HedgeDoc Uploader] 所有者转给 {owner} 失败，"
                    "已改为共享只读（该账号无法在界面切换公开分享）"
                )
            else:
                if _delete_note(
                    session,
                    target_url,
                    primary_alias,
                    api_prefix=api_prefix,
                    bearer_token=bearer_token,
                ):
                    print(
                        f"❌ [HedgeDoc Uploader] 所有者转给 {owner} 失败，且共享只读也失败，"
                        "已删除孤立笔记并放弃上传"
                    )
                else:
                    print(
                        f"❌ [HedgeDoc Uploader] 所有者转给 {owner} 失败，共享只读亦失败且删除未确认："
                        f"笔记 {primary_alias} 可能残留在 {target_url}，需人工核查清理"
                    )
                return ""

    return _note_url(public_url, primary_alias)


def upload_to_hedgedoc(markdown_text: str, hc_config: dict, public: bool = False,
                       owner: str = "", share_readers=None) -> str:
    """上传 Markdown 文本至 HedgeDoc 并返回笔记 URL

    支持两种 HedgeDoc v2 鉴权通道（均拒绝静默降级至 v1）：
      1. 推荐：/api/v2 公开 API + 独立机器账号 Bearer API Token（配置 hedgedoc.api_token
         或环境变量 HEDGEDOC_API_TOKEN；无需本地密码登录，不依赖 CSRF/Session，
         且当 Token 缺失、空值、含未展开占位符或鉴权失败时严格 Fail-Closed，
         绝不回退到 /api/private/auth/local/login）；
      2. 兼容旧配置：/api/private + CSRF + 本地账号登录（仅当未配置 api_token 时启用）。

    权限策略（配合服务端默认 HD_NOTE_PERMISSIONS_DEFAULT_EVERYONE=deny /
    DEFAULT_LOGGED_IN=deny / DEFAULT_PUBLICLY_VISIBLE=false 消除创建后暴露窗口）：
      - public=False（默认）：删除 _EVERYONE/_LOGGED_IN 组权限并关闭 publiclyVisible，
        经 GET 权限复核确认无组权限；失败则删除止损；
      - public=True：先删除 _LOGGED_IN，再设 _EVERYONE=read 与 publiclyVisible=True，
        经 GET 复核确认无任何可写组且不含 _LOGGED_IN；
      - owner：所有权限设置完成后转交 owner；转交后原机器账号不再具备私有笔记访问权；
      - share_readers：额外共享只读账号列表（在转交 owner 前授予）。

    :param markdown_text: 待上传的完整内容
    :param hc_config: 从 config.json 中读取的 "hedgedoc" 配置字典
    :param public: 是否为这一篇单独开放匿名只读
    :param owner: 上传后把笔记所有者转给谁（留空则用 hc_config["owner"]）
    :param share_readers: 额外共享只读的账号（留空则用 hc_config["share_readers"]）
    :return: 成功返回笔记 URL（/n/{alias}），失败返回空字符串 ""
    """
    from lite_agent.core.constants import is_drill_mode
    if is_drill_mode():
        return ""
    if not hc_config or not hc_config.get("enabled"):
        return ""

    auth_mode, api_token, auth_err = _resolve_auth_mode(hc_config)
    if auth_mode == "invalid":
        print(f"❌ [HedgeDoc Uploader] 配置错误 ({auth_err})，已拒绝上传")
        return ""
    if auth_mode == "api_token" and auth_err:
        print(
            f"❌ [HedgeDoc Uploader] {auth_err}；"
            "已拒绝降级本地密码登录与 v1"
        )
        return ""

    owner = owner or (hc_config.get("owner") or "")
    if share_readers is None:
        share_readers = hc_config.get("share_readers") or []

    markdown_text = _CONTROL_CHARS_RE.sub("", markdown_text or "")

    s = requests.Session()
    public_url = hc_config.get("public_url", "https://md.maifeipin.com").rstrip('/')
    base_url = (os.environ.get("HEDGEDOC_INTERNAL_URL") or hc_config.get("internal_url", "http://127.0.0.1:3031")).rstrip('/')
    # HedgeDoc v2 后端通常在 3031 端口；如果配置了 3030，尝试连接 3031 或原地址
    candidate_urls = [base_url]
    if ":3030" in base_url:
        candidate_urls.insert(0, base_url.replace(":3030", ":3031"))

    if auth_mode == "api_token":
        for target_url in candidate_urls:
            try:
                note_headers = {
                    "Authorization": f"Bearer {api_token}",
                    "Content-Type": "text/markdown",
                }
                note_resp = s.post(
                    f"{target_url}{_API_PREFIX_V2}/notes",
                    data=markdown_text.encode("utf-8"),
                    headers=note_headers,
                    timeout=10,
                )
                if note_resp.status_code in (401, 403):
                    print(
                        f"❌ [HedgeDoc Uploader] API Token 鉴权失败 (HTTP {note_resp.status_code})，"
                        "已拒绝降级本地密码登录与 v1"
                    )
                    return ""
                if note_resp.status_code in (200, 201):
                    note_data = note_resp.json()
                    primary_alias = (
                        (note_data.get("metadata") or {}).get("primaryAlias")
                        if isinstance(note_data, dict)
                        else None
                    )
                    if primary_alias:
                        return _finalize_uploaded_note(
                            s,
                            target_url,
                            public_url,
                            primary_alias,
                            public=public,
                            owner=owner,
                            share_readers=share_readers,
                            api_prefix=_API_PREFIX_V2,
                            bearer_token=api_token,
                            uploader_username=str(hc_config.get("email") or "").strip(),
                        )
            except Exception:
                pass

        print(
            "❌ [HedgeDoc Uploader] 上传失败: v2 API Token 通道未成功；"
            "已拒绝降级本地密码登录与 v1"
        )
        return ""

    email = hc_config.get("email", "")
    password = hc_config.get("password", "")

    # 兼容旧配置：HedgeDoc v2 本地会话通道（仅当未配置 api_token 时使用）
    for target_url in candidate_urls:
        try:
            # 1. 获取 CSRF Token
            csrf_resp = s.get(f"{target_url}/api/private/csrf/token", timeout=5)
            if csrf_resp.status_code == 200:
                csrf_token = csrf_resp.json().get("token")
                if csrf_token:
                    headers = {
                        "csrf-token": csrf_token,
                        "Content-Type": "application/json"
                    }
                    # 2. 登录 v2
                    login_resp = s.post(
                        f"{target_url}/api/private/auth/local/login",
                        json={"username": email, "password": password},
                        headers=headers,
                        timeout=10
                    )
                    if login_resp.status_code in (200, 201):
                        # 3. 创建笔记 v2
                        note_headers = {
                            "csrf-token": csrf_token,
                            "Content-Type": "text/markdown"
                        }
                        note_resp = s.post(
                            f"{target_url}/api/private/notes",
                            data=markdown_text.encode("utf-8"),
                            headers=note_headers,
                            timeout=10
                        )
                        if note_resp.status_code in (200, 201):
                            note_data = note_resp.json()
                            primary_alias = (
                                (note_data.get("metadata") or {}).get("primaryAlias")
                                if isinstance(note_data, dict)
                                else None
                            )
                            if primary_alias:
                                return _finalize_uploaded_note(
                                    s,
                                    target_url,
                                    public_url,
                                    primary_alias,
                                    public=public,
                                    owner=owner,
                                    share_readers=share_readers,
                                    api_prefix=_API_PREFIX_PRIVATE,
                                    bearer_token=None,
                                    uploader_username=str(email or "").strip(),
                                )
        except Exception:
            pass

    # v1 回退已禁用：v1 没有权限收紧接口，/new 建出的笔记默认公开，
    # 与"仅登录账号可见"的上传契约冲突。v2 不可用/登录失败时如实报错，
    # 不得静默降级产出无法核验权限的链接。
    print("❌ [HedgeDoc Uploader] 上传失败: v2 鉴权或笔记创建未成功；"
          "v1 回退无法保证仅本人可见，已拒绝降级")
    return ""
