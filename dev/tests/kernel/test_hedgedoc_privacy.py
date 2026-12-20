"""v2 笔记上传权限与鉴权契约测试：

覆盖：
1. /api/v2 Bearer API Token 通道（与 Pocket ID OIDC 解耦，免 CSRF/本地密码登录）；
2. 私有上传 404 幂等收紧 + GET /permissions 复核 + 失败删除止损；
3. 公开只读必须同步删除 _LOGGED_IN 并复核全部组权限无任何可写组；
4. 共享只读与 owner 转交顺序（/api/v2 newOwner + permissions.owner）；
5. Token 错误、过期、空值、未展开占位符、非法 auth_mode 均严禁降级本地密码登录或 v1；
6. 历史 /api/private 本地会话通道向后兼容。
"""
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pytest

from lite_agent.core.utils.hedgedoc import (
    extract_hedgedoc_token_key_id,
    upload_to_hedgedoc,
)

CONFIG = {
    "enabled": True,
    "internal_url": "http://hedge.internal:3031",
    "public_url": "https://md.example",
    "email": "bot@example",
    "password": "secret",
}

VALID_HD2_TOKEN = "hd2.AbCdEfGhIjK." + ("x" * 86)

TOKEN_CONFIG = {
    "enabled": True,
    "internal_url": "http://hedge.internal:3031",
    "public_url": "https://md.example",
    "api_token": VALID_HD2_TOKEN,
    "email": "liteagent@maifeipin.com",
    "password": "legacy-password-must-never-be-used",
}


def _resp(status, payload=None):
    r = MagicMock()
    r.status_code = status
    r.content = b"{}" if payload is not None else b""
    r.json.return_value = payload if payload is not None else {}
    return r


def _session(
    create_status=201,
    delete_status=200,
    vis_status=200,
    verify_perms=None,
):
    session = MagicMock()
    if verify_perms is None:
        verify_perms = {"publiclyVisible": False, "sharedToGroups": []}

    def _get(url, **kwargs):
        if "csrf" in url:
            return _resp(200, {"token": "csrf"})
        if url.endswith("/metadata/permissions"):
            return _resp(200, verify_perms)
        return _resp(404, {})

    session.get.side_effect = _get
    session.post.side_effect = [
        _resp(200),  # login
        _resp(create_status, {"metadata": {"primaryAlias": "abc123"}}),  # create note
    ]
    session.delete.return_value = _resp(delete_status)
    session.put.return_value = _resp(vis_status)
    return session


def _v2_session(
    create_status=201,
    delete_status=404,
    vis_status=200,
    verify_perms=None,
    owner_ok=True,
    owner_status=500,
    share_ok=True,
    recheck_owner_resp=None,
):
    """构造 /api/v2 Bearer Token 会话 mock（默认 DELETE 返回 404 模拟服务端 owner-only 默认权限）。"""
    session = MagicMock()
    if verify_perms is None:
        verify_perms = {
            "owner": "liteagent@maifeipin.com",
            "publiclyVisible": False,
            "sharedToGroups": [],
        }
    perm_get_calls = {"count": 0}

    def _get(url, **kwargs):
        if url.endswith("/metadata/permissions"):
            perm_get_calls["count"] += 1
            if perm_get_calls["count"] >= 2 and recheck_owner_resp is not None:
                if callable(recheck_owner_resp) and not isinstance(recheck_owner_resp, MagicMock):
                    return recheck_owner_resp(url, kwargs)
                return recheck_owner_resp
            if callable(verify_perms):
                return _resp(200, verify_perms(url, kwargs))
            return _resp(200, verify_perms)
        if url.endswith("/me"):
            return _resp(200, {"username": "liteagent@maifeipin.com"})
        return _resp(404, {})

    def _put(url, **kwargs):
        if url.endswith("/permissions/owner"):
            if not owner_ok:
                if isinstance(owner_status, Exception):
                    raise owner_status
                return _resp(owner_status, {})
            new_owner = (kwargs.get("json") or {}).get("newOwner")
            return _resp(
                200,
                {
                    "primaryAlias": "abc123",
                    "permissions": {
                        "owner": new_owner,
                        "publiclyVisible": False,
                        "sharedToUsers": [],
                        "sharedToGroups": [],
                    },
                },
            )
        if "/permissions/users/" in url:
            if not share_ok:
                return _resp(500, {})
            username = unquote(url.rsplit("/", 1)[-1])
            can_edit = bool((kwargs.get("json") or {}).get("canEdit", False))
            return _resp(
                200,
                {"sharedToUsers": [{"username": username, "canEdit": can_edit}]},
            )
        if url.endswith("/permissions/visibility"):
            return _resp(vis_status, {"primaryAlias": "abc123", "permissions": verify_perms})
        return _resp(200, {})

    session.get.side_effect = _get
    session.post.return_value = _resp(create_status, {"metadata": {"primaryAlias": "abc123"}})
    session.delete.return_value = _resp(delete_status)
    session.put.side_effect = _put
    return session


def test_upload_restricts_note_to_owner_before_returning_url():
    session = _session()
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 账单", CONFIG)
    assert url == "https://md.example/n/abc123"
    deleted_groups = [c.args[0] for c in session.delete.call_args_list]
    assert any("_EVERYONE" in u for u in deleted_groups)
    assert any("_LOGGED_IN" in u for u in deleted_groups)
    vis = session.put.call_args
    assert "visibility" in vis.args[0]
    assert vis.kwargs["json"] == {"publiclyVisible": False}
    assert any(c.args[0].endswith("/metadata/permissions") for c in session.get.call_args_list)
    session.request.assert_not_called()


def test_upload_deletes_note_and_fails_when_restriction_fails():
    session = _session(delete_status=500)
    session.request.return_value = _resp(204)  # 清理删除成功
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 账单", CONFIG)
    assert url == ""
    cleanup = [c for c in session.request.call_args_list if c.args[0] == "DELETE"]
    assert cleanup, "收紧失败必须删除笔记止损"
    assert "abc123" in cleanup[0].args[1]


def test_cleanup_success_reports_deleted(capsys):
    session = _session(delete_status=500)
    session.request.return_value = _resp(204)
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        upload_to_hedgedoc("# 账单", CONFIG)
    assert "已删除笔记并放弃上传" in capsys.readouterr().out


def test_cleanup_unconfirmed_is_reported_as_residue(capsys):
    """R4: 删除未确认时不得宣称已删除，必须留下可人工核查的残留信息。"""
    session = _session(delete_status=500)
    session.request.return_value = _resp(503)
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 账单", CONFIG)
    assert url == ""
    out = capsys.readouterr().out
    assert "可能残留" in out and "abc123" in out
    assert "已删除笔记" not in out


def test_cleanup_exception_is_reported_as_residue(capsys):
    session = _session(delete_status=500)
    session.request.side_effect = TimeoutError("slow")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        assert upload_to_hedgedoc("# 账单", CONFIG) == ""
    assert "可能残留" in capsys.readouterr().out


def test_v1_fallback_refused_when_v2_unavailable(capsys):
    """R3: v2 不可用时不得静默降级 v1 产出无法核验权限的公开链接。"""
    session = MagicMock()
    session.get.side_effect = ConnectionError("down")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 账单", CONFIG)
    assert url == ""
    assert not any("/new" in str(c) for c in session.post.call_args_list)
    assert "拒绝降级" in capsys.readouterr().out


def _public_session(verify_public=True, extra_groups=None, fallback_perms=None):
    """public=True 分支：put 全部成功，回读的权限 DTO 可配置。"""
    session = MagicMock()
    if fallback_perms is None:
        fallback_perms = {"publiclyVisible": False, "sharedToGroups": []}
    get_perm_calls = {"count": 0}

    def _get(url, **kwargs):
        if "csrf" in url:
            return _resp(200, {"token": "csrf"})
        get_perm_calls["count"] += 1
        if get_perm_calls["count"] == 1:
            groups = [{"groupName": "_EVERYONE", "canEdit": False}]
            if extra_groups:
                groups.extend(extra_groups)
            return _resp(200, {"publiclyVisible": verify_public, "sharedToGroups": groups})
        return _resp(200, fallback_perms)

    session.get.side_effect = _get
    session.post.side_effect = [
        _resp(200),  # login
        _resp(201, {"metadata": {"primaryAlias": "abc123"}}),  # create note
    ]
    session.delete.return_value = _resp(200)
    session.put.return_value = _resp(200, {})
    return session


def test_public_upload_opens_only_this_note_for_anonymous_read():
    """public=True：清除 _LOGGED_IN 并给本篇 _EVERYONE=read + publiclyVisible，返回 /n/ 链接。"""
    session = _public_session()
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 文章", CONFIG, public=True)
    assert url == "https://md.example/n/abc123"
    deleted = [c.args[0] for c in session.delete.call_args_list]
    assert any("_LOGGED_IN" in u for u in deleted), "公开只读必须同步删除 _LOGGED_IN"
    assert not any("_EVERYONE" in u for u in deleted), "公开分支不得删除 _EVERYONE"
    puts = [c.args[0] for c in session.put.call_args_list]
    assert any("_EVERYONE" in u for u in puts)
    assert any("visibility" in u for u in puts)
    session.request.assert_not_called()


def test_public_failure_falls_back_to_owner_only(capsys):
    """设置公开失败时退回 owner-only，并如实提示，不删笔记。"""
    session = _public_session(verify_public=False)
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 文章", CONFIG, public=True)
    assert url == "https://md.example/n/abc123"
    deleted = [c.args[0] for c in session.delete.call_args_list]
    assert any("_EVERYONE" in u for u in deleted), "退回 owner-only 需要清掉已加的 _EVERYONE 组权限"
    assert "本篇公开设置失败" in capsys.readouterr().out
    session.request.assert_not_called()


def test_public_rejects_logged_in_or_writable_group_and_falls_back(capsys):
    """P0: 公开只读复核若发现 _LOGGED_IN 仍存在或任意组可编辑，必须判定失败并回退私有。"""
    session = _public_session(
        verify_public=True,
        extra_groups=[{"groupName": "_LOGGED_IN", "canEdit": True}],
    )
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 文章", CONFIG, public=True)
    assert url == "https://md.example/n/abc123"
    assert "本篇公开设置失败" in capsys.readouterr().out
    deleted = [c.args[0] for c in session.delete.call_args_list]
    assert any("_EVERYONE" in u for u in deleted)


def test_public_fallback_restrict_failure_deletes_note(capsys):
    """公开失败且回退私有也失败时，必须删除笔记止损并返回空串。"""
    session = _public_session(
        verify_public=False,
        fallback_perms={"publiclyVisible": True, "sharedToGroups": [{"groupName": "_EVERYONE", "canEdit": False}]},
    )
    session.request.return_value = _resp(204)
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 文章", CONFIG, public=True)
    assert url == ""
    cleanup = [c for c in session.request.call_args_list if c.args[0] == "DELETE"]
    assert cleanup, "回退收紧也失败时必须删除止损"
    assert "均失败，已删除笔记并放弃上传" in capsys.readouterr().out


def test_nul_control_chars_are_stripped_before_upload():
    """HedgeDoc 后端 PostgreSQL 不接受 0x00，上传前必须清掉控制字符。"""
    session = _session()
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        upload_to_hedgedoc("a\x00b", CONFIG)
    create_call = [c for c in session.post.call_args_list if c.args[0].endswith("/notes")][0]
    assert create_call.kwargs["data"] == b"ab"


def _owner_session(owner_ok=True, share_ok=True, owner_status=400):
    """私有上传 + owner 转移：put 按 URL 分流，能配置失败。"""
    session = MagicMock()

    def _get(url, **kwargs):
        if "csrf" in url:
            return _resp(200, {"token": "csrf"})
        return _resp(200, {"owner": "bot@example", "publiclyVisible": False, "sharedToGroups": []})

    def _put(url, **kwargs):
        if url.endswith("/permissions/owner"):
            if not owner_ok:
                return _resp(owner_status, {})
            return _resp(200, {"owner": (kwargs.get("json") or {}).get("owner")})
        if "/permissions/users/" in url:
            if not share_ok:
                return _resp(500, {})
            username = unquote(url.rsplit("/", 1)[-1])
            return _resp(200, {"sharedToUsers": [{"username": username, "canEdit": False}]})
        return _resp(200, {"publiclyVisible": False})

    session.get.side_effect = _get
    session.put.side_effect = _put
    session.post.side_effect = [
        _resp(200),  # login
        _resp(201, {"metadata": {"primaryAlias": "abc123"}}),  # create note
    ]
    session.delete.return_value = _resp(200)
    return session


def test_owner_is_transferred_after_note_is_locked_down():
    """配置 hedgedoc.owner 时：先收紧/共享，最后才转 owner（转完就没 FULL 了）。"""
    session = _owner_session()
    cfg = dict(CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 文章", cfg)
    assert url == "https://md.example/n/abc123"
    puts = [c.args[0] for c in session.put.call_args_list]
    assert puts[-1].endswith("/permissions/owner")
    assert session.put.call_args.kwargs["json"] == {"owner": "bot2@bot.com"}
    vis_idx = next(i for i, u in enumerate(puts) if "visibility" in u)
    assert vis_idx < len(puts) - 1, "必须先把笔记设成私有，再转 owner"
    deleted = [c.args[0] for c in session.delete.call_args_list]
    assert any("_EVERYONE" in u for u in deleted)


def test_owner_transfer_failure_falls_back_to_readonly_share(capsys):
    """转 owner 失败时退化为共享只读，并说明该账号无法在界面切换公开。"""
    session = _owner_session(owner_ok=False)
    cfg = dict(CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 文章", cfg)
    assert url == "https://md.example/n/abc123"
    assert any("/permissions/users/" in c.args[0] for c in session.put.call_args_list)
    assert "无法在界面切换公开分享" in capsys.readouterr().out


def test_share_readers_granted_before_owner_transfer():
    """额外只读账号必须在转 owner 之前授权（之后原账号已无 FULL）。"""
    session = _owner_session()
    cfg = dict(CONFIG, owner="bot2@bot.com", share_readers=["reader@example.com"])
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        upload_to_hedgedoc("# 文章", cfg)
    puts = [c.args[0] for c in session.put.call_args_list]
    reader_idx = next(i for i, u in enumerate(puts) if "/permissions/users/" in u)
    owner_idx = next(i for i, u in enumerate(puts) if u.endswith("/permissions/owner"))
    assert reader_idx < owner_idx


def test_upload_without_owner_config_keeps_ownership():
    """没配 owner 时不做转移，保持原行为（仅收紧为 owner-only）。"""
    session = _owner_session()
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        upload_to_hedgedoc("# 账单", CONFIG)
    assert not any(c.args[0].endswith("/permissions/owner") for c in session.put.call_args_list)


# ======================================================================
# /api/v2 Bearer API Token 通道测试（Pocket ID OIDC 独立机器凭证）
# ======================================================================


def test_v2_api_token_private_upload_idempotent_404_and_owner_transfer():
    """/api/v2 私有上传：免 CSRF/local 登录；DELETE 404 经 GET 复核幂等放行；newPubliclyVisible + newOwner + permissions.owner。"""
    session = _v2_session(delete_status=404)
    cfg = dict(TOKEN_CONFIG, owner="bot2@bot.com", share_readers=["reader@example.com"])
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 私有报告", cfg)
    assert url == "https://md.example/n/abc123"

    # 绝不访问 CSRF 或 local/login
    assert not any("/api/private/" in c.args[0] for c in session.get.call_args_list)
    assert not any("/api/private/" in c.args[0] for c in session.post.call_args_list)

    # 创建走 /api/v2/notes + Bearer Token
    post_call = session.post.call_args
    assert post_call.args[0] == "http://hedge.internal:3031/api/v2/notes"
    assert post_call.kwargs["headers"]["Authorization"] == f"Bearer {VALID_HD2_TOKEN}"
    assert post_call.kwargs["headers"]["Content-Type"] == "text/markdown"

    # DELETE 两个特殊组，不带 Content-Type
    del_calls = session.delete.call_args_list
    assert [c.args[0] for c in del_calls] == [
        "http://hedge.internal:3031/api/v2/notes/abc123/metadata/permissions/groups/_EVERYONE",
        "http://hedge.internal:3031/api/v2/notes/abc123/metadata/permissions/groups/_LOGGED_IN",
    ]
    for dc in del_calls:
        assert "Content-Type" not in dc.kwargs["headers"]
        assert dc.kwargs["headers"]["Authorization"] == f"Bearer {VALID_HD2_TOKEN}"

    # PUT 顺序：visibility(newPubliclyVisible=False) -> share_readers -> owner(newOwner)
    put_calls = session.put.call_args_list
    assert put_calls[0].args[0].endswith("/api/v2/notes/abc123/metadata/permissions/visibility")
    assert put_calls[0].kwargs["json"] == {"newPubliclyVisible": False}
    assert put_calls[1].args[0].endswith("/api/v2/notes/abc123/metadata/permissions/users/reader%40example.com")
    assert put_calls[1].kwargs["json"] == {"canEdit": False}
    assert put_calls[2].args[0].endswith("/api/v2/notes/abc123/metadata/permissions/owner")
    assert put_calls[2].kwargs["json"] == {"newOwner": "bot2@bot.com"}

    # GET 权限复核必须带 Bearer Token
    get_call = session.get.call_args
    assert get_call.args[0] == "http://hedge.internal:3031/api/v2/notes/abc123/metadata/permissions"
    assert get_call.kwargs["headers"]["Authorization"] == f"Bearer {VALID_HD2_TOKEN}"
    session.request.assert_not_called()


def test_v2_private_upload_deletes_note_if_get_permissions_detects_residual_group():
    """即使 DELETE 返回 404，若 GET /permissions 仍看到 _EVERYONE/_LOGGED_IN 或公开，必须删除止损。"""
    session = _v2_session(
        delete_status=404,
        verify_perms={
            "publiclyVisible": False,
            "sharedToGroups": [{"groupName": "_LOGGED_IN", "canEdit": True}],
        },
    )
    session.request.return_value = _resp(204)
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 机密账单", TOKEN_CONFIG)
    assert url == ""
    cleanup = [c for c in session.request.call_args_list if c.args[0] == "DELETE"]
    assert len(cleanup) == 1
    assert cleanup[0].args[1] == "http://hedge.internal:3031/api/v2/notes/abc123"
    assert cleanup[0].kwargs["json"] == {"keepMedia": True}
    assert cleanup[0].kwargs["headers"]["Authorization"] == f"Bearer {VALID_HD2_TOKEN}"


def test_v2_public_upload_clears_logged_in_and_verifies_all_groups():
    """/api/v2 public=True：先删 _LOGGED_IN，设 _EVERYONE=read + newPubliclyVisible=True，GET 全组复核通过。"""
    session = _v2_session(
        delete_status=404,
        verify_perms={
            "publiclyVisible": True,
            "sharedToGroups": [{"groupName": "_EVERYONE", "canEdit": False}],
        },
    )
    cfg = dict(TOKEN_CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 公开文章", cfg, public=True)
    assert url == "https://md.example/n/abc123"
    assert [c.args[0] for c in session.delete.call_args_list] == [
        "http://hedge.internal:3031/api/v2/notes/abc123/metadata/permissions/groups/_LOGGED_IN"
    ]
    put_calls = session.put.call_args_list
    assert put_calls[0].args[0].endswith("/api/v2/notes/abc123/metadata/permissions/groups/_EVERYONE")
    assert put_calls[0].kwargs["json"] == {"canEdit": False}
    assert put_calls[1].args[0].endswith("/api/v2/notes/abc123/metadata/permissions/visibility")
    assert put_calls[1].kwargs["json"] == {"newPubliclyVisible": True}
    assert put_calls[2].args[0].endswith("/api/v2/notes/abc123/metadata/permissions/owner")
    assert put_calls[2].kwargs["json"] == {"newOwner": "bot2@bot.com"}


def test_v2_public_upload_rejects_logged_in_readonly_group_too():
    """/api/v2 public=True：只要 _LOGGED_IN 仍残留（哪怕 canEdit=False），也必须回退私有。"""
    calls = {"n": 0}

    def _perms(_url, _kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "publiclyVisible": True,
                "sharedToGroups": [
                    {"groupName": "_EVERYONE", "canEdit": False},
                    {"groupName": "_LOGGED_IN", "canEdit": False},
                ],
            }
        return {"publiclyVisible": False, "sharedToGroups": []}

    session = _v2_session(delete_status=200, verify_perms=_perms)
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 公开文章", TOKEN_CONFIG, public=True)
    assert url == "https://md.example/n/abc123"
    assert any("_EVERYONE" in c.args[0] for c in session.delete.call_args_list)


@pytest.mark.parametrize(
    "bad_cfg,env_token",
    [
        (dict(TOKEN_CONFIG, api_token=""), None),
        (dict(TOKEN_CONFIG, api_token="   "), None),
        (dict(TOKEN_CONFIG, api_token=None), None),
        (dict(TOKEN_CONFIG, api_token="${HEDGEDOC_API_TOKEN}"), None),
        (dict(TOKEN_CONFIG, api_token="hd2.bad token\nwithspace"), None),
        (dict(CONFIG, auth_mode="api_token"), None),
        (dict(CONFIG, auth_mode="unknown_mode"), None),
        (CONFIG, ""),
        (CONFIG, "${HEDGEDOC_API_TOKEN}"),
    ],
)
def test_bad_or_missing_token_never_falls_back_to_local_login(
    monkeypatch, capsys, bad_cfg, env_token
):
    """P0: 空 Token、占位符未展开、空环境变量、非法模式绝不触发 local/login 或 HTTP 请求。"""
    if env_token is None:
        monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("HEDGEDOC_API_TOKEN", env_token)

    session = MagicMock()
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 账单", bad_cfg)

    assert url == ""
    session.get.assert_not_called()
    session.post.assert_not_called()
    out = capsys.readouterr().out
    assert VALID_HD2_TOKEN not in out


@pytest.mark.parametrize("status_code", [401, 403])
def test_invalid_or_expired_token_http_reject_never_falls_back_to_local_login(
    monkeypatch, capsys, status_code
):
    """P0: 服务端对错误/过期 Token 返回 401/403 时，绝不回退 /api/private/auth/local/login 且不泄露明文 Token。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = MagicMock()
    session.post.return_value = _resp(status_code, {"message": "Unauthorized"})
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 账单", TOKEN_CONFIG)

    assert url == ""
    assert len(session.post.call_args_list) == 1
    assert session.post.call_args.args[0].endswith("/api/v2/notes")
    assert not any("local/login" in c.args[0] for c in session.post.call_args_list)
    session.get.assert_not_called()
    out = capsys.readouterr().out
    assert f"HTTP {status_code}" in out
    assert VALID_HD2_TOKEN not in out


def test_env_token_overrides_config_and_extracts_key_id(monkeypatch):
    """HEDGEDOC_API_TOKEN 环境变量优先于 config，且 extract_hedgedoc_token_key_id 仅返回 keyId。"""
    env_tok = "hd2.EnvKeyId_01." + ("y" * 86)
    monkeypatch.setenv("HEDGEDOC_API_TOKEN", env_tok)
    assert extract_hedgedoc_token_key_id(env_tok) == "EnvKeyId_01"
    assert extract_hedgedoc_token_key_id("invalid-token") == ""

    session = _v2_session(delete_status=404)
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 环境变量 Token", CONFIG)
    assert url == "https://md.example/n/abc123"
    assert session.post.call_args.kwargs["headers"]["Authorization"] == f"Bearer {env_tok}"
    assert not any("local/login" in c.args[0] for c in session.post.call_args_list)


@pytest.mark.parametrize("reject_status", [400, 404, 422])
def test_v2_owner_transfer_explicit_reject_rechecks_uploader_then_deletes(
    monkeypatch, capsys, reject_status
):
    """仅当明确拒绝 (400/404/422) 且只读回查确认仍归真实上传者时，才允许删除孤立笔记并返回空串。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = _v2_session(delete_status=404, owner_ok=False, owner_status=reject_status)
    session.request.return_value = _resp(204)
    cfg = dict(TOKEN_CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 私有报告", cfg)
    assert url == ""
    assert not any("/permissions/users/" in c.args[0] for c in session.put.call_args_list)
    perm_gets = [c for c in session.get.call_args_list if c.args[0].endswith("/metadata/permissions")]
    assert len(perm_gets) == 2, "即使 4xx 明确拒绝，删除前仍须只读回查确认归属真实上传者"
    cleanup = [c for c in session.request.call_args_list if c.args[0] == "DELETE"]
    assert len(cleanup) == 1
    assert cleanup[0].args[1] == "http://hedge.internal:3031/api/v2/notes/abc123"
    assert "rejected" in capsys.readouterr().out


@pytest.mark.parametrize(
    "recheck_resp",
    [
        _resp(403, {"message": "Forbidden"}),
        _resp(503, {}),
        _resp(200, {"owner": "unexpected-third-party", "publiclyVisible": False, "sharedToGroups": []}),
        _resp(200, {"publiclyVisible": False, "sharedToGroups": []}),
    ],
)
def test_v2_owner_transfer_explicit_reject_without_uploader_confirm_preserves_note(
    monkeypatch, capsys, recheck_resp
):
    """即使收到 404/400，若只读回查未能确认仍归真实上传者，也严禁删除，保留现场并告警。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = _v2_session(
        delete_status=404,
        owner_ok=False,
        owner_status=404,
        recheck_owner_resp=recheck_resp,
    )
    cfg = dict(TOKEN_CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 私有报告", cfg)
    assert url == ""
    session.request.assert_not_called()
    out = capsys.readouterr().out
    assert "abc123" in out and "已保留现场" in out
    assert VALID_HD2_TOKEN not in out


@pytest.mark.parametrize(
    "uncertain_status",
    [
        500,
        501,
        502,
        503,
        504,
        401,
        403,
        408,
        429,
        TimeoutError("read timed out"),
        ConnectionError("connection reset"),
    ],
)
def test_v2_owner_transfer_any_5xx_or_uncertain_never_deletes_even_if_recheck_shows_uploader(
    monkeypatch, capsys, uncertain_status
):
    """所有 5xx、401/403/408/429、超时/网络异常均为结果不确定：即使回查仍见原上传者也严禁删除，保留并告警。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = _v2_session(
        delete_status=404,
        owner_ok=False,
        owner_status=uncertain_status,
        recheck_owner_resp=_resp(
            200,
            {"owner": "liteagent@maifeipin.com", "publiclyVisible": False, "sharedToGroups": []},
        ),
    )
    cfg = dict(TOKEN_CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 私有报告", cfg)
    assert url == ""
    session.request.assert_not_called()
    out = capsys.readouterr().out
    assert "unknown" in out and "abc123" in out and "已保留现场" in out
    assert VALID_HD2_TOKEN not in out


@pytest.mark.parametrize("uncertain_status", [500, 502, 403, TimeoutError("read timed out")])
def test_v2_owner_transfer_uncertain_recheck_confirms_already_transferred(
    monkeypatch, uncertain_status
):
    """5xx/403/超时等结果不确定时，若只读回查确认已归属目标 owner，应不删除并正常返回 URL。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = _v2_session(
        delete_status=404,
        owner_ok=False,
        owner_status=uncertain_status,
        recheck_owner_resp=_resp(
            200,
            {"owner": "bot2@bot.com", "publiclyVisible": True, "sharedToGroups": []},
        ),
    )
    cfg = dict(TOKEN_CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 公开报告", cfg)
    assert url == "https://md.example/n/abc123"
    session.request.assert_not_called()


def test_v2_owner_transfer_failure_unconfirmed_cleanup_reports_residue(monkeypatch, capsys):
    """明确拒绝且回查确认原上传者后，若止损删除未确认（503），必须返回空串并报告残留 alias。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = _v2_session(delete_status=404, owner_ok=False, owner_status=404)
    session.request.return_value = _resp(503)
    cfg = dict(TOKEN_CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 私有报告", cfg)
    assert url == ""
    out = capsys.readouterr().out
    assert "可能残留" in out and "abc123" in out
    assert "已删除孤立笔记" not in out


def test_v2_owner_transfer_mismatched_response_owner_preserves_and_alerts(monkeypatch, capsys):
    """owner 接口返回 200 但响应 owner 与目标不符视为结果不确定：回查未见目标 owner 时保留现场并告警，不误删。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = _v2_session(delete_status=404)
    orig_put = session.put.side_effect

    def _mismatched_put(url, **kwargs):
        if url.endswith("/permissions/owner"):
            return _resp(
                200,
                {
                    "primaryAlias": "abc123",
                    "permissions": {
                        "owner": "liteagent@maifeipin.com",
                        "publiclyVisible": False,
                        "sharedToUsers": [],
                        "sharedToGroups": [],
                    },
                },
            )
        return orig_put(url, **kwargs)

    session.put.side_effect = _mismatched_put
    cfg = dict(TOKEN_CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 私有报告", cfg)
    assert url == ""
    session.request.assert_not_called()
    out = capsys.readouterr().out
    assert "abc123" in out and "已保留现场" in out


def test_legacy_owner_transfer_and_share_both_fail_deletes_note(monkeypatch, capsys):
    """旧模式下 owner 转交明确拒绝且回查确认仍归原上传者，若只读共享亦失败则删除止损并返回空串。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = _owner_session(owner_ok=False, share_ok=False, owner_status=400)
    session.request.return_value = _resp(204)
    cfg = dict(CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 文章", cfg)
    assert url == ""
    cleanup = [c for c in session.request.call_args_list if c.args[0] == "DELETE"]
    assert len(cleanup) == 1
    assert "且共享只读也失败" in capsys.readouterr().out


def test_legacy_owner_transfer_500_preserves_note_without_delete_or_false_success(monkeypatch, capsys):
    """旧模式下 owner 转交返回 500（结果不确定）时，不误删、不误报成功，保留现场并告警。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    session = _owner_session(owner_ok=False, share_ok=True, owner_status=500)
    cfg = dict(CONFIG, owner="bot2@bot.com")
    with patch("lite_agent.core.utils.hedgedoc.requests") as rq:
        rq.Session.return_value = session
        url = upload_to_hedgedoc("# 文章", cfg)
    assert url == ""
    session.request.assert_not_called()
    assert "已保留笔记" in capsys.readouterr().out


def test_smart_deliver_reports_upload_failure_instead_of_below_threshold():
    """A2 链路1回归：触发强制上传且正文<=2500字时，上传失败不得误报“未达上传阈值”。"""
    from lite_agent.features.content_ops import content_service

    sample = {
        "success": True,
        "title": "短公众号文章",
        "markdown": "这是一篇含图或强制上传的短文内容。",
        "imageCount": 2,
        "url": "https://mp.weixin.qq.com/s/demo",
    }
    with patch.object(content_service, "_upload_to_hedgedoc", return_value=""):
        out = content_service._smart_deliver(sample, force_hedgedoc=True, auto_upload=True)
    assert "HedgeDoc 上传失败" in out
    assert "未达上传阈值" not in out
    assert "存档链接" not in out

    # 未触发上传时仍保持原提示
    short_plain = {"success": True, "title": "纯短文", "markdown": "普通短文", "imageCount": 0, "url": "https://example.com"}
    with patch.object(content_service, "_force_upload_for", return_value=False):
        out_plain = content_service._smart_deliver(short_plain, force_hedgedoc=False, auto_upload=True)
    assert "未达上传阈值" in out_plain
