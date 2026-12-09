"""Tests for DRILL_MODE safety gate, container env overrides, and no-systemd fallback."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from lite_agent.cli import _apply_runtime_env_overrides
from lite_agent.core.constants import get_data_dir, get_outbound_proxy_url, is_drill_mode
from lite_agent.features.sys_ops import backup_service, bypy_service, health_service
from lite_agent.integrations import notifications


def test_drill_mode_env_parsing(monkeypatch):
    monkeypatch.delenv("DRILL_MODE", raising=False)
    monkeypatch.delenv("LITE_AGENT_DRILL_MODE", raising=False)
    assert is_drill_mode() is False

    monkeypatch.setenv("DRILL_MODE", "1")
    assert is_drill_mode() is True

    monkeypatch.delenv("DRILL_MODE", raising=False)
    monkeypatch.setenv("LITE_AGENT_DRILL_MODE", "true")
    assert is_drill_mode() is True


def test_apply_runtime_env_overrides_disables_external_im_in_drill_mode(monkeypatch):
    monkeypatch.setenv("LITE_AGENT_API_HOST", "0.0.0.0")
    monkeypatch.setenv("LITE_AGENT_API_PORT", "18887")
    monkeypatch.setenv("LITE_AGENT_PC_CLI_WS_HOST", "0.0.0.0")
    monkeypatch.setenv("LITE_AGENT_PC_CLI_WS_PORT", "18889")
    monkeypatch.setenv("LITE_AGENT_PC_CLI_DAEMON_TOKEN", "drill-token-xyz")
    monkeypatch.setenv("LITE_AGENT_HTPASSWD_PATH", "/app/data/dashboard.htpasswd")

    cfg = {
        "channels": {
            "api": {"enabled": True, "host": "127.0.0.1", "port": 8887},
            "feishu": {"enabled": True},
            "telegram": {"enabled": True},
            "dingtalk": {"enabled": True},
            "wecom": {"enabled": True},
            "wechat": {"enabled": True},
        },
        "pc_cli": {"enabled": True, "ws_host": "127.0.0.1", "ws_port": 8889, "daemon_token": "prod-token"},
    }
    _apply_runtime_env_overrides(cfg, drill_mode=True)

    assert cfg["channels"]["api"]["enabled"] is True
    assert cfg["channels"]["api"]["host"] == "0.0.0.0"
    assert cfg["channels"]["api"]["port"] == 18887
    for ch in ("feishu", "telegram", "dingtalk", "wecom", "wechat"):
        assert cfg["channels"][ch]["enabled"] is False
    assert cfg["pc_cli"]["ws_host"] == "0.0.0.0"
    assert cfg["pc_cli"]["ws_port"] == 18889
    assert cfg["pc_cli"]["daemon_token"] == "drill-token-xyz"
    assert cfg["dashboard_htpasswd_path"] == "/app/data/dashboard.htpasswd"


def test_drill_mode_blocks_alerts_and_cloud_uploads(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DRILL_MODE", "1")

    with patch("urllib.request.urlopen") as mock_open:
        assert notifications.send_im_alert("test", "body") is False
        mock_open.assert_not_called()

    assert "DRILL_MODE" in bypy_service.bypy_mkdir("/backup")
    assert "DRILL_MODE" in bypy_service.bypy_syncup(str(tmp_path), "/backup")

    ok, detail = backup_service._bdpan_sync_dir(str(tmp_path))
    assert ok is False
    assert "DRILL_MODE" in detail
    assert "DRILL_MODE" in backup_service.do_backup_and_sync()


def test_outbound_proxy_and_data_dir_env_helpers(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("OUTBOUND_PROXY_URL", raising=False)
    assert get_outbound_proxy_url() == "socks5h://127.0.0.1:18988"

    monkeypatch.setenv("OUTBOUND_PROXY_URL", "")
    assert get_outbound_proxy_url() == ""

    monkeypatch.setenv("OUTBOUND_PROXY_URL", "socks5h://proxy:18988")
    assert get_outbound_proxy_url() == "socks5h://proxy:18988"

    monkeypatch.setenv("LITE_AGENT_DATA_DIR", str(tmp_path))
    assert get_data_dir() == str(tmp_path)


def test_ops_read_journal_falls_back_to_local_log_without_journalctl(monkeypatch, tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    (log_dir / "lite_agent.log").write_text(
        "line 1 info\nline 2 ERROR boom\nline 3 ok\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LITE_AGENT_DATA_DIR", str(tmp_path))

    with patch("shutil.which", return_value=None):
        out = health_service.ops_read_journal(keyword="error", lines=10)
    assert out == "line 2 ERROR boom"


def test_drill_mode_blocks_cron_and_smtp(monkeypatch):
    from lite_agent.integrations.smtp.client import SMTPClient, send_email_delivery
    from lite_agent.services.cron import CronService

    monkeypatch.setenv("DRILL_MODE", "1")

    cron_ran = []
    cron = CronService()
    jid = cron.add_job("test_job", "08:00", lambda: cron_ran.append(True), enabled=True)
    assert cron.jobs[jid].enabled is False
    cron.start()
    assert cron.running is False
    assert cron._thread is None
    manual_msg = cron.run_job_manually(jid)
    assert "DRILL_MODE" in manual_msg
    assert cron_ran == []

    called = []
    client = SMTPClient("smtp.example.com", 465, "user@example.com", "secret")
    ok = client.send(
        "to@example.com",
        "subject",
        "body",
        sender_conn_factory=lambda _c: called.append(True),
    )
    assert ok is False
    assert called == []

    delivery_cfg = {
        "email_delivery": {"enabled": True, "recipient": "to@example.com"},
        "smtp": {"host": "smtp.example.com", "port": 465, "username": "u@example.com", "password": "p"},
    }
    res = send_email_delivery(
        delivery_cfg,
        "title",
        "body",
        sender_factory=lambda _c: called.append(True),
    )
    assert res == ""
    assert called == []

    from lite_agent.core.utils.hedgedoc import upload_to_hedgedoc
    with patch("requests.Session") as mock_sess:
        hc_url = upload_to_hedgedoc(
            "# drill note",
            {"enabled": True, "internal_url": "http://127.0.0.1:3031"},
        )
        assert hc_url == ""
        mock_sess.assert_not_called()


def test_billing_statement_db_env_override(monkeypatch, tmp_path: Path):
    import sys
    from types import SimpleNamespace

    if "fcntl" not in sys.modules and sys.platform == "win32":
        monkeypatch.setitem(
            sys.modules,
            "fcntl",
            SimpleNamespace(LOCK_EX=2, LOCK_UN=8, flock=lambda *_a, **_k: None),
        )
    from lite_agent.features.billing.service import get_billing_env
    from lite_agent.integrations.mail.paths import get_statement_db_path

    parser_dir = str(tmp_path / "parser")
    stmt_db = str(tmp_path / "mail-parser" / "statements.db")
    monkeypatch.setenv("MAIL_STATEMENT_PARSER_DIR", parser_dir)
    monkeypatch.setenv("MAIL_STATEMENT_DB_PATH", stmt_db)
    monkeypatch.setenv("LITE_AGENT_STATEMENT_DB_PATH", stmt_db)

    cfg = {
        "billing": {
            "script_dir": "/home/liteagent/mail-statement-parser",
            "statement_db_path": "/home/liteagent/mail-statement-parser/statements.db",
        },
        "hedgedoc": {"enabled": True},
    }
    _apply_runtime_env_overrides(cfg, drill_mode=True)
    assert cfg["billing"]["script_dir"] == parser_dir
    assert cfg["billing"]["statement_db_path"] == stmt_db
    assert cfg["hedgedoc"]["enabled"] is False

    env = get_billing_env(cfg)
    assert env["script_dir"] == parser_dir
    assert env["stmt_db"] == stmt_db
    assert get_statement_db_path() == str((tmp_path / "mail-parser" / "statements.db").resolve())


def test_api_serves_static_dashboard_when_web_dist_dir_configured(monkeypatch, tmp_path: Path):
    import urllib.error
    import urllib.request
    from types import SimpleNamespace
    from lite_agent.channels.api import ApiServer
    from lite_agent.core.skill_engine import SkillEngine
    from lite_agent.services.cron import CronService

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><body>LiteAgentDashboard</body></html>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

    fake_agent = SimpleNamespace(
        _config={
            "user_session_db": str(tmp_path / "sessions.db"),
            "task_specs": {"db_path": str(tmp_path / "task_specs.db")},
        },
        skill_engine=SkillEngine(tools={}, auto_load=False),
        ledger=None,
        route_registry=None,
        cron=CronService(),
    )
    monkeypatch.setenv("LITE_AGENT_WEB_DIST_DIR", str(dist))
    srv = ApiServer({"api": {"enabled": True, "host": "127.0.0.1", "port": 0, "auth_token": "tok"}}, agent=fake_agent)
    srv.start()
    try:
        port = srv.server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            assert resp.status == 200
            assert "LiteAgentDashboard" in resp.read().decode("utf-8")
            assert "text/html" in resp.headers.get("Content-Type", "")

        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/../secret.txt", timeout=5)
            assert False, "path traversal should be rejected"
        except urllib.error.HTTPError as exc:
            assert exc.code in (401, 403, 404)
    finally:
        srv.stop()


def test_drill_mode_injects_dummy_llm_api_key_when_missing(monkeypatch):
    from lite_agent.cli import _apply_runtime_env_overrides

    monkeypatch.delenv("MISSING_DRILL_KEY_ENV", raising=False)
    monkeypatch.setenv("PRESENT_KEY_ENV", "real-test-key")
    cfg = {
        "llm": {
            "models": {
                "flash": {"driver": "deepseek", "api_key_env": "MISSING_DRILL_KEY_ENV"},
                "with_env": {"driver": "openai", "api_key_env": "PRESENT_KEY_ENV"},
                "with_inline": {"driver": "openai", "api_key": "inline-key"},
            },
            "endpoints": {
                "ep1": {"driver": "ark", "api_key_env": "MISSING_DRILL_KEY_ENV"},
            },
        }
    }
    _apply_runtime_env_overrides(cfg, drill_mode=True)
    assert cfg["llm"]["models"]["flash"]["api_key"] == "drill-mode-disabled-no-outbound"
    assert "api_key" not in cfg["llm"]["models"]["with_env"]
    assert cfg["llm"]["models"]["with_inline"]["api_key"] == "inline-key"
    assert cfg["llm"]["endpoints"]["ep1"]["api_key"] == "drill-mode-disabled-no-outbound"

