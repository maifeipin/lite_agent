"""
PC CLI HTTP REST 路由处理器 (features.pc_cli.routes).
复用宿主 RouteRegistry 与 BaseHTTPRequestHandler 鉴权体系。
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict
from urllib.parse import parse_qs, quote

from lite_agent.features.pc_cli.favorites import PcCliFavoritesService
from lite_agent.features.pc_cli.hub import PcCliHub, SESSION_UNSET
from lite_agent.features.pc_cli.manager import PcCliManager
from lite_agent.features.pc_cli.stats import collect_dashboard_stats

MAX_BODY_BYTES = 2 * 1024 * 1024  # 2MB
MAX_ATTACHMENT_BODY_BYTES = 4 * 1024 * 1024  # 4MB (~2.5MB binary base64)


def _send_json(handler: Any, status_code: int, data: Dict[str, Any]) -> None:
    handler.send_response(status_code)
    if hasattr(handler, "_send_cors_headers"):
        handler._send_cors_headers()
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.end_headers()
    handler.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))


def _read_body_json(handler: Any, max_bytes: int = MAX_BODY_BYTES) -> Dict[str, Any]:
    raw_len = handler.headers.get("Content-Length", "0")
    content_len = int(raw_len) if str(raw_len).isdigit() else 0
    if content_len <= 0:
        return {}
    if content_len > max_bytes:
        _send_json(handler, 413, {"error": f"请求体过大 ({content_len} > {max_bytes})"})
        raise ValueError("Payload too large")
    body = handler.rfile.read(content_len)
    return json.loads(body.decode("utf-8"))


def _strip_agent_prefix(path: str) -> str:
    if path.startswith("/agent/"):
        return path[6:]
    return path


def handle_get_nodes(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    _send_json(handler, 200, {"success": True, "nodes": hub.list_nodes()})


def handle_nodes_sub_dispatch(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    path = _strip_agent_prefix(parsed_url.path)
    m = re.match(r"^/api/v1/pc-cli/nodes/([^/]+)/dirs$", path)
    if not m or handler.command.upper() != "GET":
        _send_json(handler, 404, {"error": "Not found"})
        return
    node_id = m.group(1)
    qs = parse_qs(parsed_url.query)
    req_path = qs.get("path", [""])[0]
    ok, res = hub.list_node_dirs(node_id=node_id, path=req_path)
    _send_json(handler, 200 if ok else 400, {"success": ok, **res})


def handle_get_bots(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    qs = parse_qs(parsed_url.query)
    include_archived = qs.get("include_archived", ["0"])[0] in ("1", "true", "True")
    _send_json(handler, 200, {"success": True, "bots": hub.list_bots(include_archived=include_archived)})


def handle_post_bots(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    try:
        body = _read_body_json(handler)
    except ValueError:
        return
    except Exception as e:
        _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
        return
    raw_create_cwd = body.get("create_cwd_if_missing")
    if raw_create_cwd is not None and not isinstance(raw_create_cwd, bool):
        _send_json(handler, 400, {"success": False, "error": "create_cwd_if_missing 必须为布尔值"})
        return
    ok, res = hub.create_bot(
        name=str(body.get("name") or ""),
        node_id=str(body.get("node_id") or ""),
        engine=str(body.get("engine") or ""),
        cwd=str(body.get("cwd") or ""),
        approval_mode=str(body.get("approval_mode") or "auto"),
        execution_mode=str(body.get("execution_mode") or "agent"),
        reasoning_effort=str(body.get("reasoning_effort") or ""),
        model=body.get("model"),
        system_prompt=str(body.get("system_prompt") or ""),
        instruction_template=str(body.get("instruction_template") or ""),
        create_cwd_if_missing=raw_create_cwd is True,
        verify_cwd_on_online_node=True,
    )
    _send_json(handler, 201 if ok else 400, {"success": ok, **res})


def handle_bots_sub_dispatch(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    path = _strip_agent_prefix(parsed_url.path)
    method = handler.command.upper()
    m = re.match(r"^/api/v1/pc-cli/bots/([^/]+)(?:/(sessions|events|turns|cancel|attachments|files/download-ticket))?$", path)
    if not m:
        _send_json(handler, 404, {"error": "Not found"})
        return
    bot_id, action = m.group(1), m.group(2)

    if action is None:
        if method == "GET":
            bot = hub.repo.get_bot(bot_id)
            if not bot:
                _send_json(handler, 404, {"error": "Bot 不存在"})
            else:
                _send_json(handler, 200, {"success": True, "bot": bot})
        elif method == "PATCH":
            try:
                body = _read_body_json(handler)
            except ValueError:
                return
            except Exception as e:
                _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
                return
            raw_reset = body.get("reset_session")
            if raw_reset is not None and not isinstance(raw_reset, bool):
                _send_json(handler, 400, {"success": False, "error": "reset_session 必须为布尔值"})
                return
            raw_sp = body.get("system_prompt")
            if raw_sp is not None and not isinstance(raw_sp, str):
                _send_json(handler, 400, {"success": False, "error": "system_prompt 必须为字符串"})
                return
            raw_tpl = body.get("instruction_template")
            if raw_tpl is not None and not isinstance(raw_tpl, str):
                _send_json(handler, 400, {"success": False, "error": "instruction_template 必须为字符串"})
                return
            raw_cwd = body.get("cwd")
            if raw_cwd is not None and not isinstance(raw_cwd, str):
                _send_json(handler, 400, {"success": False, "error": "cwd 必须为字符串"})
                return
            raw_create_cwd = body.get("create_cwd_if_missing")
            if raw_create_cwd is not None and not isinstance(raw_create_cwd, bool):
                _send_json(handler, 400, {"success": False, "error": "create_cwd_if_missing 必须为布尔值"})
                return
            ok, res = hub.update_bot(
                bot_id,
                name=body.get("name"),
                cwd=raw_cwd,
                approval_mode=body.get("approval_mode"),
                execution_mode=body.get("execution_mode"),
                reasoning_effort=body.get("reasoning_effort"),
                model=body.get("model"),
                system_prompt=raw_sp,
                instruction_template=raw_tpl,
                archived=body.get("archived"),
                reset_session=raw_reset is True,
                create_cwd_if_missing=raw_create_cwd is True,
                verify_cwd_on_online_node=raw_cwd is not None,
            )
            _send_json(handler, 200 if ok else 400, {"success": ok, **res})
        elif method == "DELETE":
            ok, res = hub.delete_bot(bot_id)
            _send_json(handler, 200 if ok else 404, {"success": ok, **res})
        else:
            _send_json(handler, 405, {"error": "Method not allowed"})
        return

    if action == "sessions" and method == "GET":
        qs = parse_qs(parsed_url.query)
        try:
            limit = int(qs.get("limit", ["50"])[0] or "50")
            offset = int(qs.get("offset", ["0"])[0] or "0")
            if not 1 <= limit <= 200 or offset < 0:
                raise ValueError
        except ValueError:
            _send_json(handler, 400, {"error": "无效的会话分页参数"})
            return
        ok, res = hub.list_bot_sessions(bot_id, limit=limit, offset=offset)
        _send_json(handler, 200 if ok else 404, {"success": ok, **res})
        return

    if action == "events" and method == "GET":
        qs = parse_qs(parsed_url.query)
        try:
            after_seq = int(qs.get("after_seq", ["0"])[0] or "0")
            limit = int(qs.get("limit", ["200"])[0] or "200")
            raw_before = qs.get("before_seq", [None])[0]
            before_seq = int(raw_before) if raw_before not in (None, "") else None
            if not 0 <= after_seq <= 2**63 - 1 or not 1 <= limit <= 1000:
                raise ValueError
            if before_seq is not None and not 1 <= before_seq <= 2**63 - 1:
                raise ValueError
        except ValueError:
            _send_json(handler, 400, {"error": "无效的事件游标或分页大小"})
            return
        raw_sid = qs.get("session_id", [None])[0]
        session_id = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
        raw_tail = str(qs.get("tail", ["0"])[0] or "0").strip().lower()
        tail = raw_tail in ("1", "true", "yes")
        events = hub.repo.list_events(
            bot_id=bot_id,
            after_seq=after_seq,
            limit=limit,
            session_id=session_id,
            before_seq=before_seq,
            tail=tail,
        )
        _send_json(
            handler,
            200,
            {"success": True, "bot_id": bot_id, "session_id": session_id, "events": events},
        )
        return

    if action == "turns" and method == "POST":
        try:
            body = _read_body_json(handler)
        except ValueError:
            return
        except Exception as e:
            _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
            return
        req_session_id = body["session_id"] if "session_id" in body else SESSION_UNSET
        ok, res = hub.start_turn(
            bot_id=bot_id,
            prompt=str(body.get("prompt") or ""),
            input_source=str(body.get("input_source") or "text"),
            session_id=req_session_id,
        )
        _send_json(handler, 201 if ok else 400, {"success": ok, **res})
        return

    if action == "attachments" and method == "POST":
        try:
            body = _read_body_json(handler, max_bytes=MAX_ATTACHMENT_BODY_BYTES)
        except ValueError:
            return
        except Exception as e:
            _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
            return
        ok, res = hub.upload_bot_attachment(
            bot_id=bot_id,
            filename=str(body.get("filename") or ""),
            mime_type=str(body.get("mime_type") or ""),
            data_base64=str(body.get("data_base64") or ""),
        )
        _send_json(handler, 201 if ok else 400, {"success": ok, **res})
        return

    if action == "files/download-ticket" and method == "POST":
        try:
            body = _read_body_json(handler)
        except ValueError:
            return
        except Exception as e:
            _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
            return
        raw_path = body.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            _send_json(handler, 400, {"success": False, "error": "path 必须为非空字符串"})
            return
        ok, res = hub.request_bot_file_download(bot_id=bot_id, path=raw_path)
        _send_json(handler, 201 if ok else 400, {"success": ok, **res})
        return

    if action == "cancel" and method == "POST":
        expected_turn_id = None
        try:
            content_len = int(handler.headers.get("Content-Length") or "0")
        except (TypeError, ValueError):
            content_len = 0
        if content_len > 0:
            try:
                body = _read_body_json(handler)
            except ValueError:
                return
            except Exception as e:
                _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
                return
            raw_tid = body.get("expected_turn_id")
            if raw_tid is not None:
                if not isinstance(raw_tid, str) or not raw_tid.strip():
                    _send_json(handler, 400, {"error": "expected_turn_id 必须为非空字符串"})
                    return
                expected_turn_id = raw_tid.strip()
        ok, res = hub.cancel_turn(bot_id, expected_turn_id=expected_turn_id)
        _send_json(handler, 200 if ok else 400, {"success": ok, **res})
        return

    _send_json(handler, 405, {"error": "Method not allowed"})


def handle_download_artifact(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    """短效签名票据文件下载端点（支持浏览器/Android WebView 原生下载）。"""
    path = _strip_agent_prefix(parsed_url.path)
    m = re.match(r"^/api/v1/pc-cli/downloads/(dl_[a-f0-9]{12})$", path)
    if not m or handler.command.upper() != "GET":
        _send_json(handler, 404, {"error": "Not found"})
        return
    download_id = m.group(1)
    qs = parse_qs(parsed_url.query)
    ticket = str(qs.get("ticket", [""])[0] or "").strip()
    ok, entry = hub.resolve_download_ticket(download_id, ticket)
    if not ok:
        _send_json(handler, 403, {"success": False, **entry})
        return
    filename = str(entry.get("filename") or "download").replace("\r", "").replace("\n", "")
    ascii_fallback = re.sub(r'[^A-Za-z0-9._-]+', '_', filename) or "download"
    encoded_name = quote(filename, safe="")
    mime_type = str(entry.get("mime_type") or "application/octet-stream").replace("\r", "").replace("\n", "")
    try:
        with open(entry["file_path"], "rb") as fh:
            data = fh.read()
    except OSError:
        _send_json(handler, 404, {"success": False, "error": "临时文件已失效"})
        return
    handler.send_response(200)
    if hasattr(handler, "_send_cors_headers"):
        handler._send_cors_headers()
    handler.send_header("Content-Type", mime_type)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header(
        "Content-Disposition",
        f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_name}',
    )
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(data)


def handle_get_approvals(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    qs = parse_qs(parsed_url.query)
    bot_id = qs.get("bot_id", [None])[0]
    items = hub.repo.list_pending_approvals(bot_id=bot_id)
    _send_json(handler, 200, {"success": True, "approvals": items})


def handle_approvals_sub_dispatch(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    path = _strip_agent_prefix(parsed_url.path)
    m = re.match(r"^/api/v1/pc-cli/approvals/([^/]+)$", path)
    if not m or handler.command.upper() != "POST":
        _send_json(handler, 404, {"error": "Not found"})
        return
    approval_id = m.group(1)
    try:
        body = _read_body_json(handler)
    except ValueError:
        return
    except Exception as e:
        _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
        return
    ok, res = hub.resolve_approval(
        approval_id=approval_id,
        decision=str(body.get("decision") or ""),
        input_source=str(body.get("input_source") or "button"),
    )
    _send_json(handler, 200 if ok else 400, {"success": ok, **res})


def handle_get_models(handler: Any, parsed_url: Any, manager: PcCliManager) -> None:
    _send_json(handler, 200, {"success": True, **manager.list_models()})


def handle_get_stats(handler: Any, parsed_url: Any, hub: PcCliHub) -> None:
    qs = parse_qs(parsed_url.query)
    days = int(qs.get("days", ["7"])[0] or "7")
    _send_json(handler, 200, {"success": True, "stats": collect_dashboard_stats(hub, days=days)})


def handle_post_manager_chat(handler: Any, parsed_url: Any, manager: PcCliManager) -> None:
    try:
        body = _read_body_json(handler)
    except ValueError:
        return
    except Exception as e:
        _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
        return
    ok, res = manager.chat(
        message=str(body.get("message") or ""),
        model_name=str(body.get("model_name") or ""),
        history=body.get("history") if isinstance(body.get("history"), list) else None,
    )
    _send_json(handler, 200 if ok else 400, {"success": ok, **res})


def _require_favorites_owner(handler: Any, favorites: PcCliFavoritesService) -> bool:
    """个人知识库收藏严格限本人访问：拒绝 guest / edge 及非所有者 user:general 会话。"""
    if getattr(handler, "is_guest", False) or getattr(handler, "is_edge", False):
        _send_json(handler, 403, {"success": False, "error": "仅知识库所有者可访问个人收藏"})
        return False

    user_session = getattr(handler, "user_session", None)
    if isinstance(user_session, dict):
        username = str(user_session.get("username") or "").strip()
        if not username or username not in favorites.allowed_owners:
            _send_json(handler, 403, {"success": False, "error": "仅知识库所有者可访问个人收藏"})
            return False
    return True


def handle_get_favorites(handler: Any, parsed_url: Any, favorites: PcCliFavoritesService) -> None:
    if not _require_favorites_owner(handler, favorites):
        return
    qs = parse_qs(parsed_url.query)
    q = qs.get("q", [""])[0]
    bot_id = qs.get("bot_id", [None])[0] or None
    source_type = qs.get("source_type", [None])[0] or None
    try:
        limit = int(qs.get("limit", ["30"])[0] or "30")
    except Exception:
        limit = 30
    res = favorites.search_favorites(query=q, bot_id=bot_id, source_type=source_type, limit=limit)
    collected_keys = favorites.list_collected_source_keys(bot_id=bot_id) if bot_id else []
    _send_json(handler, 200, {"success": True, **res, "collected_keys": collected_keys})


def handle_post_favorites(
    handler: Any,
    parsed_url: Any,
    hub: PcCliHub,
    favorites: PcCliFavoritesService,
) -> None:
    if not _require_favorites_owner(handler, favorites):
        return
    try:
        body = _read_body_json(handler)
    except ValueError:
        return
    except Exception as e:
        _send_json(handler, 400, {"error": f"无效 JSON: {e}"})
        return

    bot_id = str(body.get("bot_id") or "").strip()
    bot = hub.repo.get_bot(bot_id) if bot_id else None
    bot_name = str(body.get("bot_name") or (bot.get("name") if bot else "") or "")
    node_id = str(body.get("node_id") or (bot.get("node_id") if bot else "") or "")
    cwd = str(body.get("cwd") or (bot.get("cwd") if bot else "") or "")

    ok, res = favorites.save_favorite(
        bot_id=bot_id,
        bot_name=bot_name,
        node_id=node_id,
        cwd=cwd,
        title=str(body.get("title") or ""),
        content=str(body.get("content") or ""),
        note=str(body.get("note") or ""),
        tags=body.get("tags"),
        items=body.get("items") if isinstance(body.get("items"), list) else None,
        append_to_id=body.get("append_to_id"),
    )
    status = 200 if (ok and (res.get("deduplicated") or res.get("appended"))) else (201 if ok else 400)
    _send_json(handler, status, {"success": ok, **res})


def handle_favorites_sub_dispatch(handler: Any, parsed_url: Any, favorites: PcCliFavoritesService) -> None:
    if not _require_favorites_owner(handler, favorites):
        return
    path = _strip_agent_prefix(parsed_url.path)
    method = handler.command.upper()
    if path == "/api/v1/pc-cli/favorites/rebuild" and method == "POST":
        ok, res = favorites.rebuild_meili_index()
        _send_json(handler, 200 if ok else 503, {"success": ok, **res})
        return

    m = re.match(r"^/api/v1/pc-cli/favorites/([^/]+)$", path)
    if not m:
        _send_json(handler, 404, {"error": "Not found"})
        return
    fav_id = m.group(1)
    if method == "GET":
        fav = favorites.get_favorite(fav_id)
        if not fav:
            _send_json(handler, 404, {"error": "收藏条目不存在"})
        else:
            _send_json(handler, 200, {"success": True, "favorite": fav})
    elif method == "DELETE":
        ok, res = favorites.delete_favorite(fav_id)
        _send_json(handler, 200 if ok else 404, {"success": ok, **res})
    else:
        _send_json(handler, 405, {"error": "Method not allowed"})
