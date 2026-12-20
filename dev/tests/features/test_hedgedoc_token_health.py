"""HedgeDoc 机器账号 API Token 有效期巡检测试（60 / 30 / 7 天分级提醒与零密文泄露）。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from lite_agent.features.sys_ops.health_service import check_hedgedoc_token_status

SECRET_PART = "S" * 86
SAMPLE_TOKEN = f"hd2.KeyId123456.{SECRET_PART}"


def _mock_psycopg2(row):
    cur = MagicMock()
    cur.fetchone.return_value = row
    cur.__enter__.return_value = cur
    cur.__exit__.return_value = False

    conn = MagicMock()
    conn.cursor.return_value = cur
    fake_pg = SimpleNamespace(connect=MagicMock(return_value=conn))
    return fake_pg, conn, cur


def _base_cfg(api_token=SAMPLE_TOKEN):
    return {
        "hedgedoc": {
            "enabled": True,
            "api_token": api_token,
            "email": "liteagent@maifeipin.com",
        },
        "hedgedoc_notes": {
            "host": "172.20.0.2",
            "port": 5432,
            "database": "hedgedoc",
            "user": "hedgedoc",
            "password": "dummy",
        },
    }


@pytest.mark.parametrize(
    "delta_days,expected_status",
    [
        (120, "ok"),
        (60, "warn_60d"),
        (30, "warn_30d"),
        (7, "warn_7d"),
        (0, "expired"),
        (-3, "expired"),
    ],
)
def test_hedgedoc_token_expiry_thresholds(monkeypatch, delta_days, expected_status):
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    now = datetime(2026, 12, 20, 8, 0, 0, tzinfo=timezone.utc)
    valid_until = (now + timedelta(days=delta_days)).replace(tzinfo=None)
    fake_pg, conn, _cur = _mock_psycopg2(
        ("KeyId123456", "lite_agent-uploader", valid_until, None, "liteagent@maifeipin.com")
    )

    with patch.dict("sys.modules", {"psycopg2": fake_pg}):
        res = check_hedgedoc_token_status(config=_base_cfg(), now=now)

    assert res["status"] == expected_status
    assert res["key_id"] == "KeyId123456"
    assert SECRET_PART not in str(res)
    conn.set_session.assert_called_once_with(readonly=True, autocommit=True)
    conn.close.assert_called_once()


def test_hedgedoc_token_status_placeholder_and_not_found(monkeypatch):
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    res_ph = check_hedgedoc_token_status(config=_base_cfg(api_token="${HEDGEDOC_API_TOKEN}"))
    assert res_ph["status"] == "error"

    res_empty = check_hedgedoc_token_status(config=_base_cfg(api_token=""))
    assert res_empty["status"] == "error"

    fake_pg, _conn, _cur = _mock_psycopg2(None)
    with patch.dict("sys.modules", {"psycopg2": fake_pg}):
        res_nf = check_hedgedoc_token_status(config=_base_cfg())
    assert res_nf["status"] == "not_found"


def test_hedgedoc_token_status_disabled_or_legacy(monkeypatch):
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    assert check_hedgedoc_token_status(config={"hedgedoc": {"enabled": False}})["status"] == "disabled"
    assert (
        check_hedgedoc_token_status(config={"hedgedoc": {"enabled": True, "email": "bot"}})["status"]
        == "not_configured"
    )


def test_hedgedoc_token_rejects_malformed_format_without_db_username_fallback(monkeypatch):
    """错格式 Token 不得退化按 hedgedoc.email 查库误报健康，且不建立数据库连接。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    fake_pg, _conn, _cur = _mock_psycopg2(
        ("KeyId123456", "lite_agent-uploader", datetime(2028, 1, 1), None, "liteagent@maifeipin.com")
    )
    with patch.dict("sys.modules", {"psycopg2": fake_pg}):
        res = check_hedgedoc_token_status(config=_base_cfg(api_token="not-a-valid-hd2-token"))
    assert res["status"] == "error"
    assert "格式非法" in res["message"]
    fake_pg.connect.assert_not_called()


def test_hedgedoc_token_rejects_owner_account_mismatch_and_missing_expected_user(monkeypatch):
    """Token 所属账号与预期机器账号不一致（如误用主账号 bot2@bot.com）时必须报错。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    valid_until = datetime(2028, 1, 1)
    fake_pg, _conn, _cur = _mock_psycopg2(
        ("KeyId123456", "main-account-token", valid_until, None, "bot2@bot.com")
    )
    with patch.dict("sys.modules", {"psycopg2": fake_pg}):
        res = check_hedgedoc_token_status(config=_base_cfg())
    assert res["status"] == "error"
    assert "不一致" in res["message"]
    assert SECRET_PART not in str(res)

    cfg_no_email = _base_cfg()
    cfg_no_email["hedgedoc"]["email"] = ""
    res_no_user = check_hedgedoc_token_status(config=cfg_no_email)
    assert res_no_user["status"] == "error"


def test_hedgedoc_token_db_exception_only_exposes_exception_type(monkeypatch):
    """数据库异常优先仅输出异常类型，绝不泄露含密码的 DSN 或凭据细节。"""
    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)

    class OperationalError(Exception):
        pass

    fake_pg = SimpleNamespace(
        connect=MagicMock(
            side_effect=OperationalError(
                "connection failed: postgresql://hedgedoc:TOP_SECRET_PW@172.20.0.2:5432/hedgedoc"
            )
        )
    )
    with patch.dict("sys.modules", {"psycopg2": fake_pg}):
        res = check_hedgedoc_token_status(config=_base_cfg())
    assert res["status"] == "error"
    assert "OperationalError" in res["message"]
    assert "TOP_SECRET_PW" not in res["message"]
    assert SECRET_PART not in res["message"]


def test_get_health_report_runs_token_check_without_backup_status_and_survives_exception(tmp_path):
    """即使 backup_status.json 不存在或 Token 巡检抛异常，get_health_report 仍正常运行不中断。"""
    from lite_agent.features.sys_ops import health_service

    with (
        patch("lite_agent.core.constants.PROJECT_ROOT", str(tmp_path)),
        patch.object(health_service, "ops_sys_status", return_value="load: 0.1"),
        patch.object(
            health_service,
            "check_hedgedoc_token_status",
            return_value={"status": "unknown", "message": "未配置只读库，无法核查"},
        ),
    ):
        report = health_service.get_health_report()
    assert "HedgeDoc 机器 Token**: ⚠️ 未配置只读库，无法核查" in report

    with (
        patch("lite_agent.core.constants.PROJECT_ROOT", str(tmp_path)),
        patch.object(health_service, "ops_sys_status", return_value="load: 0.1"),
        patch.object(
            health_service,
            "check_hedgedoc_token_status",
            side_effect=RuntimeError("sensitive_secret_detail"),
        ),
    ):
        report_err = health_service.get_health_report()
    assert "HedgeDoc 机器 Token**: ⚠️ 巡检异常 (RuntimeError)" in report_err
    assert "sensitive_secret_detail" not in report_err
    assert "系统负载与资源" in report_err


@pytest.mark.parametrize("auth_mode", ["api_token", "token", "v2", "unknown_mode"])
def test_explicit_api_token_mode_without_token_is_reported_as_error_in_health_report(
    monkeypatch, tmp_path, auth_mode
):
    """显式启用 api_token 模式（或非法 auth_mode）却未注入任何 Token 时，巡检必须报 error 并在健康报告中显式告警。"""
    from lite_agent.features.sys_ops import health_service

    monkeypatch.delenv("HEDGEDOC_API_TOKEN", raising=False)
    cfg = {
        "hedgedoc": {
            "enabled": True,
            "auth_mode": auth_mode,
            "email": "liteagent@maifeipin.com",
        }
    }
    res = check_hedgedoc_token_status(config=cfg)
    assert res["status"] == "error"

    with (
        patch("lite_agent.core.constants.PROJECT_ROOT", str(tmp_path)),
        patch.object(health_service, "ops_sys_status", return_value="load: 0.1"),
        patch.object(health_service, "load_config", return_value=cfg),
    ):
        report = health_service.get_health_report()
    assert "HedgeDoc 机器 Token**: ❌" in report
