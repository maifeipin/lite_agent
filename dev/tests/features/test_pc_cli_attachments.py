"""PC CLI 输入框图片与音频附件上传回归测试（安全路径隔离、MIME 白名单、跨节点防护、端到端 Hub RPC）。"""
from __future__ import annotations

import base64
import os
import stat
import threading

import pytest

from lite_agent.features.pc_cli.daemon.daemon import _save_safe_attachment
from lite_agent.features.pc_cli.hub import PcCliHub
from lite_agent.features.pc_cli.repository import PcCliRepository


def test_save_safe_attachment_image_and_audio_and_security_guards(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake_png_bytes").decode("ascii")
    ok, info, err = _save_safe_attachment(
        cwd=str(ws),
        filename="../../evil/屏幕截图.png",
        mime_type="image/png",
        data_base64=png_b64,
        workspace_roots=[str(ws)],
    )
    assert ok, err
    assert info["kind"] == "image"
    assert info["path"].startswith(str(ws / ".pc_cli_attachments"))
    assert info["path"].endswith(".png")
    assert ".." not in os.path.basename(info["path"])
    assert stat.S_IMODE(os.stat(info["path"]).st_mode) == 0o600

    mp3_b64 = base64.b64encode(b"ID3fake_mp3_audio").decode("ascii")
    ok2, info2, err2 = _save_safe_attachment(
        cwd=str(ws),
        filename="voice_note.mp3",
        mime_type="audio/mpeg",
        data_base64=mp3_b64,
        workspace_roots=[str(ws)],
    )
    assert ok2, err2
    assert info2["kind"] == "audio"
    assert info2["path"].endswith(".mp3")

    # Reject outside workspace_roots
    ok_out, _, err_out = _save_safe_attachment(
        cwd=str(outside),
        filename="x.png",
        mime_type="image/png",
        data_base64=png_b64,
        workspace_roots=[str(ws)],
    )
    assert not ok_out and err_out

    # Reject disallowed MIME
    ok_mime, _, err_mime = _save_safe_attachment(
        cwd=str(ws),
        filename="run.sh",
        mime_type="application/x-sh",
        data_base64=base64.b64encode(b"#!/bin/sh").decode("ascii"),
        workspace_roots=[str(ws)],
    )
    assert not ok_mime and "不支持" in err_mime

    # Reject symlinked .pc_cli_attachments pointing outside workspace_roots
    ws_sym = tmp_path / "workspace_sym"
    ws_sym.mkdir()
    os.symlink(str(outside), str(ws_sym / ".pc_cli_attachments"))
    ok_sym, _, err_sym = _save_safe_attachment(
        cwd=str(ws_sym),
        filename="escape.png",
        mime_type="image/png",
        data_base64=png_b64,
        workspace_roots=[str(ws_sym)],
    )
    assert not ok_sym and "符号链接" in err_sym
    assert list(outside.iterdir()) == []

    # Reject symlinked ancestor directory between workspace root and bot cwd
    ws_anc = tmp_path / "workspace_anc"
    ws_anc.mkdir()
    outside_sub = outside / "bot_dir"
    outside_sub.mkdir()
    os.symlink(str(outside), str(ws_anc / "linked_parent"))
    ok_anc, _, err_anc = _save_safe_attachment(
        cwd=str(ws_anc / "linked_parent" / "bot_dir"),
        filename="escape2.png",
        mime_type="image/png",
        data_base64=png_b64,
        workspace_roots=[str(ws_anc)],
    )
    assert not ok_anc and err_anc
    assert list(outside_sub.iterdir()) == []


def test_http_route_dispatch_bots_attachments_returns_201(tmp_path):
    """Verify real HTTP route handler handle_bots_sub_dispatch accepts POST /api/v1/pc-cli/bots/{id}/attachments."""
    import io
    import json
    from urllib.parse import urlparse
    from lite_agent.features.pc_cli.routes import handle_bots_sub_dispatch

    db_path = tmp_path / "pc_cli_http.db"
    ws = tmp_path / "ws_http"
    ws.mkdir()
    repo = PcCliRepository(str(db_path))
    hub = PcCliHub(repo)
    try:
        conn_id = "conn_http_1"

        def fake_send(msg):
            if msg.get("type") == "attachment.upload_request":
                ok, info, err = _save_safe_attachment(
                    cwd=msg["cwd"],
                    filename=msg["filename"],
                    mime_type=msg["mime_type"],
                    data_base64=msg["data_base64"],
                    workspace_roots=[str(ws)],
                )
                threading.Thread(
                    target=hub.handle_daemon_attachment_upload_result,
                    args=({"req_id": msg["req_id"], **info, "error": err}, "mac-mini", conn_id),
                    daemon=True,
                ).start()
            return True

        hub.handle_daemon_hello(
            conn_id,
            fake_send,
            {
                "node_id": "mac-mini",
                "display_name": "Mac mini",
                "platform": "darwin",
                "engines": ["agy"],
                "workspace_roots": [str(ws)],
            },
        )
        ok_b, bres = hub.create_bot(name="HttpBot", node_id="mac-mini", engine="agy", cwd=str(ws))
        assert ok_b
        bot_id = bres["bot"]["bot_id"]

        payload = json.dumps({
            "filename": "shot.png",
            "mime_type": "image/png",
            "data_base64": base64.b64encode(b"\x89PNG\r\n\x1a\nhttp").decode("ascii"),
        }).encode("utf-8")

        class FakeHandler:
            command = "POST"
            headers = {"Content-Length": str(len(payload))}
            rfile = io.BytesIO(payload)
            wfile = io.BytesIO()
            status = None

            def send_response(self, code):
                self.status = code

            def send_header(self, k, v):
                pass

            def end_headers(self):
                pass

        h = FakeHandler()
        handle_bots_sub_dispatch(h, urlparse(f"/agent/api/v1/pc-cli/bots/{bot_id}/attachments"), hub)
        assert h.status == 201
        resp = json.loads(h.wfile.getvalue().decode("utf-8"))
        assert resp["success"] is True
        assert resp["kind"] == "image"
        assert os.path.isfile(resp["path"])
    finally:
        hub.close()


def test_hub_upload_bot_attachment_rpc_and_cross_node_guard(tmp_path):
    db_path = tmp_path / "pc_cli.db"
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = PcCliRepository(str(db_path))
    hub = PcCliHub(repo)
    try:
        sent_msgs = []
        conn_id = "conn_mac_1"

        def fake_send(msg):
            sent_msgs.append(msg)
            if msg.get("type") == "attachment.upload_request":
                req_id = msg["req_id"]
                # First try spoofed cross-node reply (must be ignored)
                hub.handle_daemon_attachment_upload_result(
                    {"req_id": req_id, "path": "/spoofed/evil.png", "kind": "image", "size": 1},
                    sender_node_id="evil-node",
                    conn_id="conn_evil",
                )
                # Then real node reply in background thread
                ok, info, err = _save_safe_attachment(
                    cwd=msg["cwd"],
                    filename=msg["filename"],
                    mime_type=msg["mime_type"],
                    data_base64=msg["data_base64"],
                    workspace_roots=[str(ws)],
                )
                threading.Thread(
                    target=hub.handle_daemon_attachment_upload_result,
                    args=({"req_id": req_id, **info, "error": err}, "mac-mini", conn_id),
                    daemon=True,
                ).start()
            return True

        hub.handle_daemon_hello(
            conn_id,
            fake_send,
            {
                "node_id": "mac-mini",
                "display_name": "Mac mini",
                "platform": "darwin",
                "engines": ["agy"],
                "workspace_roots": [str(ws)],
            },
        )
        ok_b, bres = hub.create_bot(name="TestBot", node_id="mac-mini", engine="agy", cwd=str(ws))
        assert ok_b
        bot_id = bres["bot"]["bot_id"]

        b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n12345").decode("ascii")
        ok, res = hub.upload_bot_attachment(bot_id, filename="clip.png", mime_type="image/png", data_base64=b64)
        assert ok, res
        assert res["kind"] == "image"
        assert res["path"].startswith(str(ws / ".pc_cli_attachments"))
        assert os.path.isfile(res["path"])
    finally:
        hub.close()
