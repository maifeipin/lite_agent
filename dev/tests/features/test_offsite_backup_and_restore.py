"""合成数据端到端测试：Vaultwarden 同点归档、加密配置包、整批 manifest 发布与 bdpan 上传顺序。"""

import hashlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

from lite_agent.features.sys_ops import backup_service


def _extract_tar_compat(tf: tarfile.TarFile, dest: Path) -> None:
    """兼容 Python 3.9–3.11.3 与 3.11.4+/3.12+ 的 tar 安全解压辅助函数。"""
    if "filter" in inspect.signature(tf.extractall).parameters:
        tf.extractall(dest, filter="data")
    else:
        tf.extractall(dest)


def _make_sqlite_db(path: Path, table: str = "items", value: str = "hello") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, val TEXT)")
    con.execute(f"INSERT INTO {table} (val) VALUES (?)", (value,))
    con.commit()
    con.close()


def test_sanitize_env_file_strips_recovery_passphrase():
    raw = (
        "# prod env\n"
        "DEEPSEEK_API_KEY=ds-test-123\n"
        "BACKUP_CONFIG_PASSPHRASE=never-include-me\n"
        "export BACKUP_CONFIG_PASSPHRASE=\"also-strip-me\"\n"
        "ARK_API_KEY=ark-456\n"
    )
    sanitized = backup_service._sanitize_env_file_content(raw)
    assert "DEEPSEEK_API_KEY=ds-test-123" in sanitized
    assert "ARK_API_KEY=ark-456" in sanitized
    assert "BACKUP_CONFIG_PASSPHRASE" not in sanitized
    assert "never-include-me" not in sanitized
    assert "also-strip-me" not in sanitized


def test_vaultwarden_bundle_includes_attachments_sends_and_excludes_rsa_key(tmp_path: Path):
    vw_dir = tmp_path / "vw-data"
    _make_sqlite_db(vw_dir / "db.sqlite3", table="ciphers", value="vault-entry-1")
    att_file = vw_dir / "attachments" / "cipher-abc" / "receipt.txt"
    att_file.parent.mkdir(parents=True, exist_ok=True)
    att_file.write_text("encrypted-attachment-bytes", encoding="utf-8")

    send_file = vw_dir / "sends" / "send-xyz" / "payload.bin"
    send_file.parent.mkdir(parents=True, exist_ok=True)
    send_file.write_bytes(b"\x01\x02\x03send-data")

    rsa_key = vw_dir / "rsa_key.pem"
    rsa_key.write_text("-----BEGIN PRIVATE KEY-----\nDUMMY\n-----END PRIVATE KEY-----\n", encoding="utf-8")

    out_zip = tmp_path / "vaultwarden_20261209_210000.zip"
    res = backup_service._backup_vaultwarden_bundle(
        vw_data_dir=str(vw_dir),
        out_zip_path=str(out_zip),
        stop_for_consistency=False,
    )
    assert res["ok"] is True
    assert res["consistency_mode"] == "online_sqlite_backup"
    assert res["attachment_count"] == 1
    assert res["sends_count"] == 1
    assert [Path(p).name for p in res["rsa_key_files"]] == ["rsa_key.pem"]

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
        assert "db_backup.sqlite3" in names
        assert "attachments/cipher-abc/receipt.txt" in names
        assert "sends/send-xyz/payload.bin" in names
        # 私钥绝不能落入明文 vaultwarden zip
        assert "rsa_key.pem" not in names


def test_encrypted_config_bundle_and_manifest_roundtrip(monkeypatch, tmp_path: Path):
    base_dir = tmp_path / "lite_agent"
    (base_dir / "conf.d").mkdir(parents=True)
    (base_dir / "data").mkdir(parents=True)
    (base_dir / "config.json").write_text('{"app": {"mode": "full"}}', encoding="utf-8")
    (base_dir / "conf.d" / "llm.json").write_text('{"default_model": "flash"}', encoding="utf-8")
    (base_dir / "conf.d" / "llm.json.example").write_text('{"example": true}', encoding="utf-8")
    (base_dir / "conf.d" / ".switch-model.lock").write_text("", encoding="utf-8")
    (base_dir / "data" / "dashboard.htpasswd").write_text("admin:$apr1$dummy\n", encoding="utf-8")
    (base_dir / ".env").write_text(
        "LLM_PROD_KEY=prod-only-val\nBACKUP_CONFIG_PASSPHRASE=top-secret-passphrase\n",
        encoding="utf-8",
    )

    rsa_key = tmp_path / "vw-data" / "rsa_key.pem"
    rsa_key.parent.mkdir(parents=True)
    rsa_key.write_text("RSA_PRIVATE_KEY_CONTENT", encoding="utf-8")

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    enc_path = backup_dir / "config_enc_20261209_210000.tar.gz.enc"

    monkeypatch.setenv("BACKUP_CONFIG_PASSPHRASE", "top-secret-passphrase")
    enc_res = backup_service._create_encrypted_config_bundle(
        base_dir=str(base_dir),
        out_enc_path=str(enc_path),
        htpasswd_path=str(base_dir / "data" / "dashboard.htpasswd"),
        env_files=[str(base_dir / ".env")],
        vw_secret_files=[str(rsa_key)],
    )
    assert enc_res["ok"] is True
    raw_cipher = enc_path.read_bytes()
    assert b"prod-only-val" not in raw_cipher
    assert b"RSA_PRIVATE_KEY_CONTENT" not in raw_cipher

    # 正确口令解密并校验内容完整性 + 恢复口令已剔除
    openssl_bin = backup_service._find_openssl_bin()
    dec_tar = tmp_path / "decrypted.tar.gz"
    env_ok = os.environ.copy()
    env_ok["BACKUP_CONFIG_PASSPHRASE"] = "top-secret-passphrase"
    dec_run = subprocess.run(
        [
            openssl_bin, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "100000",
            "-md", "sha256", "-in", str(enc_path), "-out", str(dec_tar),
            "-pass", "env:BACKUP_CONFIG_PASSPHRASE",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env_ok,
    )
    assert dec_run.returncode == 0, dec_run.stderr

    extract_dir = tmp_path / "extracted"
    with tarfile.open(dec_tar, "r:gz") as tf:
        _extract_tar_compat(tf, extract_dir)
    assert (extract_dir / "config.json").is_file()
    assert (extract_dir / "conf.d" / "llm.json").is_file()
    assert not (extract_dir / "conf.d" / "llm.json.example").exists()
    assert not (extract_dir / "conf.d" / ".switch-model.lock").exists()
    assert (extract_dir / "dashboard.htpasswd").read_text(encoding="utf-8").startswith("admin:")
    assert (extract_dir / "vw-secrets" / "rsa_key.pem").read_text(encoding="utf-8") == "RSA_PRIVATE_KEY_CONTENT"
    env_restored = (extract_dir / "env" / "00_env").read_text(encoding="utf-8")
    assert "LLM_PROD_KEY=prod-only-val" in env_restored
    assert "BACKUP_CONFIG_PASSPHRASE" not in env_restored
    assert "top-secret-passphrase" not in env_restored

    # 错误口令必须解密失败
    env_bad = os.environ.copy()
    env_bad["BACKUP_CONFIG_PASSPHRASE"] = "wrong-passphrase"
    bad_run = subprocess.run(
        [
            openssl_bin, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "100000",
            "-md", "sha256", "-in", str(enc_path), "-out", str(tmp_path / "bad.tar.gz"),
            "-pass", "env:BACKUP_CONFIG_PASSPHRASE",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env_bad,
    )
    assert bad_run.returncode != 0

    # 生成整批 manifest 并核对 SHA-256
    core_zip = backup_dir / "data_20261209_210000.zip"
    core_zip.write_bytes(b"synthetic-core-zip")
    manifest_path = backup_service._build_and_publish_manifest(
        backup_dir=str(backup_dir),
        batch_id="20261209_210000",
        artifacts={"core": str(core_zip), "config_enc": str(enc_path)},
        base_dir=str(base_dir),
        billing_dir=str(tmp_path),
        vw_consistency_mode="stopped_snapshot",
        vw_attachment_count=1,
        vw_sends_count=0,
        config_enc_included=enc_res["included"],
    )
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    assert manifest["batch_id"] == "20261209_210000"
    assert manifest["artifacts"]["core"]["sha256"] == hashlib.sha256(b"synthetic-core-zip").hexdigest()
    assert manifest["artifacts"]["config_enc"]["sha256"] == hashlib.sha256(raw_cipher).hexdigest()


def test_bdpan_sync_publishes_manifest_last_and_skips_when_archive_fails(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("DRILL_MODE", raising=False)
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    (backup_dir / "data_20261209_210000.zip").write_bytes(b"core")
    (backup_dir / "vaultwarden_20261209_210000.zip").write_bytes(b"vw")
    (backup_dir / "config_enc_20261209_210000.tar.gz.enc").write_bytes(b"enc")
    (backup_dir / "manifest_20261209_210000.json").write_text('{"batch_id":"20261209_210000"}', encoding="utf-8")

    fake_bdpan = tmp_path / "bdpan"
    fake_bdpan.write_text("", encoding="utf-8")
    monkeypatch.setattr(backup_service, "_BDPAN_BIN", str(fake_bdpan))
    monkeypatch.setattr(backup_service, "_BDPAN_SYNC_LOG", str(tmp_path / "bdpan_sync.log"))

    uploaded_order = []

    def _fake_run_ok(cmd, **kwargs):
        if len(cmd) >= 2 and cmd[1] == "ls" and "--json" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if len(cmd) >= 4 and cmd[1] == "upload":
            uploaded_order.append(Path(cmd[2]).name)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(backup_service.subprocess, "run", _fake_run_ok)
    ok, _ = backup_service._bdpan_sync_dir(str(backup_dir))
    assert ok is True
    assert uploaded_order[-1] == "manifest_20261209_210000.json"
    assert set(uploaded_order[:-1]) == {
        "data_20261209_210000.zip",
        "vaultwarden_20261209_210000.zip",
        "config_enc_20261209_210000.tar.gz.enc",
    }

    # 当任一归档失败时，绝不上传 manifest（使用独立新批次与去重日志目录，避免命中上一场景的已上传去重清单）
    backup_dir_fail = tmp_path / "backup_fail"
    backup_dir_fail.mkdir()
    (backup_dir_fail / "data_20261209_220000.zip").write_bytes(b"core-2")
    (backup_dir_fail / "vaultwarden_20261209_220000.zip").write_bytes(b"vw-2")
    (backup_dir_fail / "config_enc_20261209_220000.tar.gz.enc").write_bytes(b"enc-2")
    (backup_dir_fail / "manifest_20261209_220000.json").write_text('{"batch_id":"20261209_220000"}', encoding="utf-8")
    uploaded_fail = []

    def _fake_run_fail(cmd, **kwargs):
        if len(cmd) >= 2 and cmd[1] == "ls" and "--json" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if len(cmd) >= 4 and cmd[1] == "upload":
            name = Path(cmd[2]).name
            uploaded_fail.append(name)
            if name.startswith("config_enc_"):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="network error")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(backup_service.subprocess, "run", _fake_run_fail)
    monkeypatch.setattr(backup_service.time, "sleep", lambda _s: None)
    ok2, _ = backup_service._bdpan_sync_dir(str(backup_dir_fail))
    assert ok2 is False
    assert "manifest_20261209_220000.json" not in uploaded_fail


def test_vaultwarden_stop_failure_aborts_without_online_fallback(monkeypatch, tmp_path: Path):
    vw_dir = tmp_path / "vw-data"
    _make_sqlite_db(vw_dir / "db.sqlite3", table="ciphers", value="v1")
    out_zip = tmp_path / "vw.zip"

    calls = []

    def _fake_run(cmd, **kwargs):
        calls.append(cmd[:2])
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "stop"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="permission denied")
        if cmd[:2] == ["docker", "start"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="vaultwarden\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(backup_service.subprocess, "run", _fake_run)
    res = backup_service._backup_vaultwarden_bundle(
        vw_data_dir=str(vw_dir),
        out_zip_path=str(out_zip),
        container_name="vaultwarden",
        stop_for_consistency=True,
    )
    assert res["ok"] is False
    assert res["consistency_mode"] == "stop_failed"
    assert not out_zip.exists()
    # 已标记 needs_restart，stop 非零时仍尝试确认拉起避免半停机状态
    assert ["docker", "start"] in calls


def test_vaultwarden_inspect_failure_does_not_fallback_to_online_read(monkeypatch, tmp_path: Path):
    vw_dir = tmp_path / "vw-data"
    _make_sqlite_db(vw_dir / "db.sqlite3", table="ciphers", value="v1")
    out_zip = tmp_path / "vw.zip"

    def _fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Got permission denied while trying to connect to the Docker daemon socket")
        raise AssertionError(f"should not run after unknown inspect: {cmd}")

    monkeypatch.setattr(backup_service.subprocess, "run", _fake_run)
    res = backup_service._backup_vaultwarden_bundle(
        vw_data_dir=str(vw_dir),
        out_zip_path=str(out_zip),
        container_name="vaultwarden",
        stop_for_consistency=True,
    )
    assert res["ok"] is False
    assert res["consistency_mode"] == "inspect_failed"
    assert not out_zip.exists()


def test_vaultwarden_stop_timeout_still_attempts_restart(monkeypatch, tmp_path: Path):
    vw_dir = tmp_path / "vw-data"
    _make_sqlite_db(vw_dir / "db.sqlite3", table="ciphers", value="v1")
    out_zip = tmp_path / "vw.zip"
    calls = []

    def _fake_run(cmd, **kwargs):
        calls.append(cmd[:2])
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "stop"]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
        if cmd[:2] == ["docker", "start"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="vaultwarden\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(backup_service.subprocess, "run", _fake_run)
    res = backup_service._backup_vaultwarden_bundle(
        vw_data_dir=str(vw_dir),
        out_zip_path=str(out_zip),
        container_name="vaultwarden",
        stop_for_consistency=True,
    )
    assert res["ok"] is False
    assert res["consistency_mode"] == "stop_timeout"
    assert ["docker", "start"] in calls
    assert not out_zip.exists()


def test_encrypted_config_bundle_fails_when_missing_required_config_or_htpasswd(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("BACKUP_CONFIG_PASSPHRASE", "pass-req-check")

    # 场景 A：缺少 config.json（有 conf.d 和 dashboard.htpasswd）
    base_a = tmp_path / "base_a"
    (base_a / "conf.d").mkdir(parents=True)
    (base_a / "data").mkdir(parents=True)
    (base_a / "conf.d" / "llm.json").write_text("{}", encoding="utf-8")
    (base_a / "data" / "dashboard.htpasswd").write_text("admin:x\n", encoding="utf-8")
    enc_a = tmp_path / "enc_a.tar.gz.enc"
    res_a = backup_service._create_encrypted_config_bundle(
        base_dir=str(base_a),
        out_enc_path=str(enc_a),
        htpasswd_path=str(base_a / "data" / "dashboard.htpasswd"),
    )
    assert res_a["ok"] is False
    assert "config.json" in res_a["error"]
    assert not enc_a.exists()

    # 场景 B：缺少 dashboard.htpasswd（有 config.json 和 conf.d）
    base_b = tmp_path / "base_b"
    (base_b / "conf.d").mkdir(parents=True)
    (base_b / "config.json").write_text("{}", encoding="utf-8")
    (base_b / "conf.d" / "llm.json").write_text("{}", encoding="utf-8")
    enc_b = tmp_path / "enc_b.tar.gz.enc"
    res_b = backup_service._create_encrypted_config_bundle(
        base_dir=str(base_b),
        out_enc_path=str(enc_b),
        htpasswd_path=str(tmp_path / "missing.htpasswd"),
    )
    assert res_b["ok"] is False
    assert "dashboard.htpasswd" in res_b["error"]
    assert not enc_b.exists()


def test_encrypted_config_bundle_uses_top_level_dashboard_htpasswd_path_and_blocks_missing_explicit_env(monkeypatch, tmp_path: Path):
    """验证与登录端一致的顶层 dashboard_htpasswd_path 取件，以及显式 BACKUP_ENV_FILES 缺失时阻断发布。"""
    monkeypatch.setenv("BACKUP_CONFIG_PASSPHRASE", "pass-login-align")
    monkeypatch.delenv("LITE_AGENT_HTPASSWD_PATH", raising=False)

    custom_ht = tmp_path / "nginx_conf_d" / "dashboard.htpasswd"
    custom_ht.parent.mkdir(parents=True)
    custom_ht.write_text("admin:$apr1$login_aligned\n", encoding="utf-8")

    prod_env = tmp_path / "lite_agent.env"
    prod_env.write_text("SERVICE_KEY=ok\nBACKUP_CONFIG_PASSPHRASE=pass-login-align\n", encoding="utf-8")

    base = tmp_path / "base"
    (base / "conf.d").mkdir(parents=True)
    (base / "config.json").write_text(
        json.dumps({"app": {"mode": "full"}, "dashboard_htpasswd_path": str(custom_ht)}),
        encoding="utf-8",
    )
    (base / "conf.d" / "llm.json").write_text("{}", encoding="utf-8")

    # 1. 不传 htpasswd_path 参数，仅靠顶层 config.json 的 dashboard_htpasswd_path 完成加密与解密还原
    monkeypatch.setenv("BACKUP_ENV_FILES", str(prod_env))
    enc_ok = tmp_path / "config_enc_ok.tar.gz.enc"
    res_ok = backup_service._create_encrypted_config_bundle(
        base_dir=str(base),
        out_enc_path=str(enc_ok),
    )
    assert res_ok["ok"] is True
    assert "dashboard.htpasswd" in res_ok["included"]

    openssl_bin = backup_service._find_openssl_bin()
    dec_tar = tmp_path / "dec_ok.tar.gz"
    env_run = os.environ.copy()
    env_run["BACKUP_CONFIG_PASSPHRASE"] = "pass-login-align"
    dec = subprocess.run(
        [
            openssl_bin, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "100000",
            "-md", "sha256", "-in", str(enc_ok), "-out", str(dec_tar),
            "-pass", "env:BACKUP_CONFIG_PASSPHRASE",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env_run,
    )
    assert dec.returncode == 0, dec.stderr
    ext = tmp_path / "ext_ok"
    with tarfile.open(dec_tar, "r:gz") as tf:
        _extract_tar_compat(tf, ext)
    assert (ext / "dashboard.htpasswd").read_text(encoding="utf-8").strip() == "admin:$apr1$login_aligned"

    # 2. 移除显式列入 BACKUP_ENV_FILES 的环境文件 -> 加密包必须失败，阻断新 manifest 发布且保住上一批
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    prev_core = backup_dir / "data_20261210_010000.zip"
    prev_vw = backup_dir / "vaultwarden_20261210_010000.zip"
    prev_enc = backup_dir / "config_enc_20261210_010000.tar.gz.enc"
    prev_core.write_bytes(b"core1")
    prev_vw.write_bytes(b"vw1")
    prev_enc.write_bytes(enc_ok.read_bytes())
    prev_m = Path(
        backup_service._build_and_publish_manifest(
            backup_dir=str(backup_dir),
            batch_id="20261210_010000",
            artifacts={"core": str(prev_core), "vaultwarden": str(prev_vw), "config_enc": str(prev_enc)},
            base_dir=str(base),
            billing_dir=str(tmp_path),
        )
    )

    prod_env.unlink()
    enc_fail = backup_dir / "config_enc_20261210_020000.tar.gz.enc"
    res_fail = backup_service._create_encrypted_config_bundle(
        base_dir=str(base),
        out_enc_path=str(enc_fail),
    )
    assert res_fail["ok"] is False
    assert "missing explicit env file(s)" in res_fail["error"]
    assert not enc_fail.exists()
    assert not (backup_dir / "manifest_20261210_020000.json").exists()
    protected = backup_service._collect_latest_manifest_referenced_files(str(backup_dir))
    assert {prev_m.name, prev_core.name, prev_vw.name, prev_enc.name}.issubset(protected)


def test_manifest_writes_tz_aware_created_at_and_cross_tz_age_check(tmp_path: Path):
    """验证新清单写入带 UTC 偏移的 created_at，且拉取端跨时区计算旧/新清单年龄均准确触发 24h 阈值。"""
    import shutil
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    backup_dir = tmp_path / "b"
    backup_dir.mkdir()
    f = backup_dir / "data_20261210_050000.zip"
    f.write_bytes(b"ok")
    m_path = Path(
        backup_service._build_and_publish_manifest(
            backup_dir=str(backup_dir),
            batch_id="20261210_050000",
            artifacts={"core": str(f)},
            base_dir=str(tmp_path),
            billing_dir=str(tmp_path),
        )
    )
    m = json.loads(m_path.read_text(encoding="utf-8"))
    parsed_dt = datetime.fromisoformat(m["created_at"])
    assert parsed_dt.tzinfo is not None, f"created_at must include UTC offset: {m['created_at']}"

    # 跨时区阈值测试：模拟拉取端 TZ=UTC，源端为 Asia/Shanghai (+08:00) 的旧版无偏移清单
    tz_sh = timezone(timedelta(hours=8))
    now_sh = datetime.now(tz_sh)
    fresh_naive = (now_sh - timedelta(hours=23, minutes=30)).strftime("%Y-%m-%dT%H:%M:%S")
    stale_naive = (now_sh - timedelta(hours=24, minutes=30)).strftime("%Y-%m-%dT%H:%M:%S")

    check_code = (
        "import json, sys\n"
        "from datetime import datetime, timedelta, timezone\n"
        "from zoneinfo import ZoneInfo\n"
        "try:\n"
        "    tz = ZoneInfo(sys.argv[3])\n"
        "except Exception:\n"
        "    tz = timezone(timedelta(hours=8)) if sys.argv[3] == 'Asia/Shanghai' else timezone.utc\n"
        "m = json.load(open(sys.argv[1], 'r', encoding='utf-8'))\n"
        "dt = datetime.fromisoformat(m['created_at'].replace('Z', '+00:00'))\n"
        "if dt.tzinfo is None: dt = dt.replace(tzinfo=tz)\n"
        "age = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 3600.0\n"
        "sys.exit(6 if age > float(sys.argv[2]) else 0)\n"
    )
    fresh_m = tmp_path / "fresh.json"
    stale_m = tmp_path / "stale.json"
    fresh_m.write_text(json.dumps({"created_at": fresh_naive}), encoding="utf-8")
    stale_m.write_text(json.dumps({"created_at": stale_naive}), encoding="utf-8")

    env_utc = os.environ.copy()
    env_utc["TZ"] = "UTC"
    r_fresh = subprocess.run([sys.executable, "-c", check_code, str(fresh_m), "24", "Asia/Shanghai"], env=env_utc)
    r_stale = subprocess.run([sys.executable, "-c", check_code, str(stale_m), "24", "Asia/Shanghai"], env=env_utc)
    assert r_fresh.returncode == 0
    assert r_stale.returncode == 6


def test_backup_upload_failure_sends_high_priority_email_and_respects_drill_mode(monkeypatch):
    from lite_agent.integrations.smtp.client import SMTPClient

    sent_calls = []

    def _fake_smtp_send(self, *, recipient, subject, text, html=None, sender_conn_factory=None):
        sent_calls.append((recipient, subject, text))
        return True

    im_calls = []
    monkeypatch.setattr(
        "lite_agent.integrations.notifications.send_im_alert",
        lambda title, text, color="yellow", dedup_key=None: im_calls.append((title, text, color, dedup_key)) or True,
    )
    monkeypatch.setattr(SMTPClient, "send", _fake_smtp_send)
    monkeypatch.setattr(
        backup_service,
        "load_config",
        lambda: {
            "output_delivery": {
                "email": {
                    "enabled": True,
                    "recipient": "ops@example.com",
                    "host": "smtp.example.com",
                    "port": 465,
                    "username": "bot@example.com",
                    "password": "dummy",
                }
            }
        },
    )

    # 生产模式：走真实 send_email_delivery 签名与路由，触发高优告警邮件并附带 bdpan 重新授权指引
    monkeypatch.delenv("DRILL_MODE", raising=False)
    ok = backup_service._notify_backup_upload_failure("20261210_030000", "需要 --auth-confirmed 授权")
    assert ok is True
    assert len(sent_calls) == 1
    assert sent_calls[0][0] == "ops@example.com"
    assert "[高优告警]" in sent_calls[0][1]
    assert "bdpan login --auth-confirmed" in sent_calls[0][2]

    # DRILL_MODE=1：严禁外发告警邮件
    monkeypatch.setenv("DRILL_MODE", "1")
    ok_drill = backup_service._notify_backup_upload_failure("20261210_030000", "network error")
    assert ok_drill is False
    assert len(sent_calls) == 1


def test_bdpan_sync_rejects_not_exist_error_blocks_manifest_and_alerts_once(tmp_path: Path, monkeypatch):
    import types
    from lite_agent.integrations.smtp.client import SMTPClient

    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    (backup_dir / "data_20261210_030000.zip").write_bytes(b"zip-bytes")
    (backup_dir / "manifest_20261210_030000.json").write_text("{}", encoding="utf-8")

    upload_status_file = tmp_path / "data" / "backup_upload_status.json"
    log_file = tmp_path / "data" / "bdpan_sync.log"

    upload_targets = []

    def _fake_run(cmd, **kwargs):
        if cmd[1] == "ls" and "--json" in cmd:
            return types.SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if cmd[1] == "upload":
            upload_targets.append(os.path.basename(cmd[2]))
            return types.SimpleNamespace(returncode=1, stdout="", stderr="remote directory does not exist")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    sent_calls = []

    def _fake_smtp_send(self, *, recipient, subject, text, html=None, sender_conn_factory=None):
        sent_calls.append((recipient, subject, text))
        return True

    monkeypatch.delenv("DRILL_MODE", raising=False)
    monkeypatch.setattr(
        "lite_agent.integrations.notifications.send_im_alert",
        lambda *a, **kw: True,
    )
    monkeypatch.setattr(backup_service, "_BDPAN_SYNC_LOG", str(log_file))
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/bdpan" if name == "bdpan" else None)
    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr(SMTPClient, "send", _fake_smtp_send)
    monkeypatch.setattr(
        backup_service,
        "load_config",
        lambda: {
            "output_delivery": {
                "email": {
                    "enabled": True,
                    "recipient": "ops@example.com",
                    "host": "smtp.example.com",
                    "port": 465,
                    "username": "bot@example.com",
                    "password": "dummy",
                }
            }
        },
    )

    # 通过真实 _ASYNC_UPLOAD_SCRIPT 链路触发 _bdpan_sync_dir -> 状态落盘 -> 告警邮件
    script = backup_service._ASYNC_UPLOAD_SCRIPT
    script = script.replace("__BASE_DIR__", repr(str(Path(__file__).resolve().parents[3])))
    script = script.replace("__BACKUP_DIR__", repr(str(backup_dir)))
    script = script.replace("__UPLOAD_STATUS_FILE__", repr(str(upload_status_file)))
    script = script.replace("__BATCH_ID__", repr("20261210_030000"))
    script = script.replace("__LOG_FILE__", repr(str(log_file)))
    exec(compile(script, "<async_upload_test>", "exec"), {"__name__": "__main__"})

    # 1. "remote directory does not exist" 绝不能被当作已存在跳过，且不得发布 manifest
    assert "data_20261210_030000.zip" in upload_targets
    assert "manifest_20261210_030000.json" not in upload_targets
    # 2. 批次状态必须写入 failed
    status_data = json.loads(upload_status_file.read_text(encoding="utf-8"))
    assert status_data["backup_batch_id"] == "20261210_030000"
    assert status_data["status"] == "failed"
    assert "does not exist" in (status_data.get("error_message") or "")
    # 3. 高优告警邮件恰好发送一次
    assert len(sent_calls) == 1
    assert "[高优告警]" in sent_calls[0][1]

    # 4. 正向校验：明确的"文件已存在"仍应按跳过处理，并放行 manifest 发布
    upload_targets_ok = []

    def _fake_run_exists(cmd, **kwargs):
        if cmd[1] == "ls" and "--json" in cmd:
            return types.SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if cmd[1] == "upload":
            fname = os.path.basename(cmd[2])
            upload_targets_ok.append(fname)
            if fname.startswith("data_"):
                return types.SimpleNamespace(returncode=1, stdout="", stderr="目标文件已存在")
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run_exists)
    ok_exists, _ = backup_service._bdpan_sync_dir(str(backup_dir))
    assert ok_exists is True
    assert "manifest_20261210_030000.json" in upload_targets_ok


def test_do_backup_and_sync_popen_failure_marks_failed_and_alerts_once(tmp_path: Path, monkeypatch):
    from lite_agent.integrations.smtp.client import SMTPClient

    data_dir = tmp_path / "data"
    backup_dir = tmp_path / "backup"
    data_dir.mkdir()
    backup_dir.mkdir()
    (data_dir / "backup_status.json").write_text(
        json.dumps({"backup_batch_id": "20261210_030500", "status": "ok"}),
        encoding="utf-8",
    )
    log_file = data_dir / "bdpan_sync.log"

    sent_calls = []

    def _fake_smtp_send(self, *, recipient, subject, text, html=None, sender_conn_factory=None):
        sent_calls.append((recipient, subject, text))
        return True

    def _fake_popen(*args, **kwargs):
        raise OSError("spawn failed")

    monkeypatch.delenv("DRILL_MODE", raising=False)
    monkeypatch.setattr(
        "lite_agent.integrations.notifications.send_im_alert",
        lambda *a, **kw: True,
    )
    monkeypatch.setattr(backup_service, "_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(backup_service, "_BDPAN_SYNC_LOG", str(log_file))
    monkeypatch.setattr(backup_service, "do_backup", lambda: "✅ 本地备份成功")
    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr(SMTPClient, "send", _fake_smtp_send)
    monkeypatch.setattr(
        backup_service,
        "load_config",
        lambda: {
            "output_delivery": {
                "email": {
                    "enabled": True,
                    "recipient": "ops@example.com",
                    "host": "smtp.example.com",
                    "port": 465,
                    "username": "bot@example.com",
                    "password": "dummy",
                }
            }
        },
    )

    msg = backup_service.do_backup_and_sync()
    assert "后台上传启动失败" in msg

    upload_status = json.loads((data_dir / "backup_upload_status.json").read_text(encoding="utf-8"))
    assert upload_status["backup_batch_id"] == "20261210_030500"
    assert upload_status["status"] == "failed"
    assert "spawn failed" in (upload_status.get("error_message") or "")

    assert len(sent_calls) == 1
    assert "[高优告警]" in sent_calls[0][1]
    assert "spawn failed" in sent_calls[0][2]

    log_text = log_file.read_text(encoding="utf-8")
    assert "后台进程启动失败" in log_text
    assert "ALERT_EMAIL: sent" in log_text


def test_do_backup_and_sync_mkstemp_failure_marks_failed_and_alerts_once(tmp_path: Path, monkeypatch):
    from lite_agent.integrations.smtp.client import SMTPClient

    data_dir = tmp_path / "data"
    backup_dir = tmp_path / "backup"
    data_dir.mkdir()
    backup_dir.mkdir()
    (data_dir / "backup_status.json").write_text(
        json.dumps({"backup_batch_id": "20261210_031000", "status": "ok"}),
        encoding="utf-8",
    )
    log_file = data_dir / "bdpan_sync.log"

    sent_calls = []

    def _fake_smtp_send(self, *, recipient, subject, text, html=None, sender_conn_factory=None):
        sent_calls.append((recipient, subject, text))
        return True

    import tempfile as _real_tempfile
    _orig_mkstemp = _real_tempfile.mkstemp

    def _fake_mkstemp(*args, **kwargs):
        if kwargs.get("prefix") == "bdpan_async_":
            raise PermissionError("tmp dir read-only")
        return _orig_mkstemp(*args, **kwargs)

    monkeypatch.delenv("DRILL_MODE", raising=False)
    monkeypatch.setattr(
        "lite_agent.integrations.notifications.send_im_alert",
        lambda *a, **kw: True,
    )
    monkeypatch.setattr(backup_service, "_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(backup_service, "_BDPAN_SYNC_LOG", str(log_file))
    monkeypatch.setattr(backup_service, "do_backup", lambda: "✅ 本地备份成功")
    monkeypatch.setattr("tempfile.mkstemp", _fake_mkstemp)
    monkeypatch.setattr(SMTPClient, "send", _fake_smtp_send)
    monkeypatch.setattr(
        backup_service,
        "load_config",
        lambda: {
            "output_delivery": {
                "email": {
                    "enabled": True,
                    "recipient": "ops@example.com",
                    "host": "smtp.example.com",
                    "port": 465,
                    "username": "bot@example.com",
                    "password": "dummy",
                }
            }
        },
    )

    msg = backup_service.do_backup_and_sync()
    assert "后台上传启动失败" in msg

    upload_status = json.loads((data_dir / "backup_upload_status.json").read_text(encoding="utf-8"))
    assert upload_status["backup_batch_id"] == "20261210_031000"
    assert upload_status["status"] == "failed"
    assert "tmp dir read-only" in (upload_status.get("error_message") or "")

    assert len(sent_calls) == 1
    assert "[高优告警]" in sent_calls[0][1]
    assert "tmp dir read-only" in sent_calls[0][2]

    log_text = log_file.read_text(encoding="utf-8")
    assert "后台进程启动失败" in log_text
    assert "ALERT_EMAIL: sent" in log_text


def test_prune_old_archives_rotates_webmusic_subdir_while_preserving_manifest_refs(tmp_path: Path):
    backup_dir = tmp_path / "backup"
    media_dir = backup_dir / "webmusic_media"
    media_dir.mkdir(parents=True)

    old_dump = media_dir / "webmusic_postgres_20260901_030000.dump"
    prev_manifest_dump = media_dir / "webmusic_postgres_20261210_053734.dump"
    new_dump = media_dir / "webmusic_postgres_20261211_030000.dump"
    for p in (old_dump, prev_manifest_dump, new_dump):
        p.write_bytes(b"dump-bytes")

    # 模拟最新已发布 manifest 仍引用 prev_manifest_dump（例如新批次降级未发布 manifest）
    (backup_dir / "manifest_20261210_053734.json").write_text(
        json.dumps(
            {
                "batch_id": "20261210_053734",
                "artifacts": {
                    "webmusic_media": {
                        "filename": prev_manifest_dump.name,
                        "relpath": f"webmusic_media/{prev_manifest_dump.name}",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    protected = backup_service._collect_latest_manifest_referenced_files(str(backup_dir))
    backup_service._prune_old_archives(
        str(media_dir),
        ("webmusic_postgres_",),
        {new_dump.name} | protected,
    )

    assert not old_dump.exists()
    assert prev_manifest_dump.exists()
    assert new_dump.exists()


def test_do_backup_degraded_run_rotates_webmusic_with_60min_window_and_manifest_guard(tmp_path: Path, monkeypatch):
    import time
    import types

    data_dir = tmp_path / "data"
    backup_dir = tmp_path / "backup"
    media_dir = backup_dir / "webmusic_media"
    data_dir.mkdir(parents=True)
    media_dir.mkdir(parents=True)

    now = time.time()
    old_dump = media_dir / "webmusic_postgres_20260901_030000.dump"
    prev_manifest_dump = media_dir / "webmusic_postgres_20261210_053734.dump"
    recent_other_dump = media_dir / "webmusic_postgres_20261211_025500.dump"
    for p in (old_dump, prev_manifest_dump, recent_other_dump):
        p.write_bytes(b"dump-bytes")

    # old_dump 与 prev_manifest_dump 均超过 60 分钟，recent_other_dump 在 60 分钟窗口内
    os.utime(old_dump, (now - 7200, now - 7200))
    os.utime(prev_manifest_dump, (now - 86400, now - 86400))
    os.utime(recent_other_dump, (now - 300, now - 300))

    # 上一份已发布 manifest 仍引用 prev_manifest_dump
    (backup_dir / "manifest_20261210_053734.json").write_text(
        json.dumps(
            {
                "batch_id": "20261210_053734",
                "artifacts": {
                    "webmusic_media": {
                        "filename": prev_manifest_dump.name,
                        "relpath": f"webmusic_media/{prev_manifest_dump.name}",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    def _fake_subprocess_run(cmd, **kwargs):
        # 仅让 webmusic_media pg_dump 成功写入 stdout，其余外部依赖返回失败制造降级批次（不发布新 manifest）
        if isinstance(cmd, list) and "pg_dump" in cmd:
            stdout_handle = kwargs.get("stdout")
            if stdout_handle is not None:
                stdout_handle.write(b"PGDMP-new-batch-bytes")
                stdout_handle.flush()
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return types.SimpleNamespace(returncode=1, stdout="", stderr="degraded in test")

    monkeypatch.delenv("DRILL_MODE", raising=False)
    monkeypatch.setattr(
        "lite_agent.integrations.notifications.send_im_alert",
        lambda *a, **kw: True,
    )
    monkeypatch.setattr(backup_service, "_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(backup_service, "_BILLING_DIR", str(tmp_path / "missing_billing"))
    monkeypatch.setattr(backup_service, "_VAULTWARDEN_DATA", str(tmp_path / "missing_vw"))
    monkeypatch.setattr(backup_service, "_backup_vaultwarden_bundle", lambda *a, **kw: {"ok": False, "error": "degraded in test"})
    monkeypatch.setattr(backup_service, "_create_encrypted_config_bundle", lambda *a, **kw: {"ok": False, "skipped": False, "error": "missing passphrase"})
    monkeypatch.setattr(backup_service, "_create_meili_dump", lambda *a, **kw: None)
    monkeypatch.setattr(backup_service, "_backup_mongodb", lambda *a, **kw: None)
    monkeypatch.setattr(backup_service, "_backup_hedgedoc", lambda *a, **kw: [])
    monkeypatch.setattr(backup_service, "_backup_halo", lambda *a, **kw: None)
    monkeypatch.setattr("subprocess.run", _fake_subprocess_run)

    result_msg = backup_service.do_backup()
    assert "降级" in result_msg or "失败" in result_msg or "完成" in result_msg

    # 降级批次未发布新 manifest，但本批 webmusic dump 已生成
    status_data = json.loads((data_dir / "backup_status.json").read_text(encoding="utf-8"))
    assert status_data["manifest_file"] is None
    assert status_data["backup_checklist"]["webmusic_media_postgres"] == "OK"
    batch_id = status_data["backup_batch_id"]
    new_dump = media_dir / f"webmusic_postgres_{batch_id}.dump"

    # 验收：超龄且未被引用的 old_dump 被删；本批 dump、上一份 manifest 引用的 dump、60 分钟内近期 dump 均保留
    assert not old_dump.exists()
    assert new_dump.exists()
    assert prev_manifest_dump.exists()
    assert recent_other_dump.exists()


def test_manifest_preserves_nested_webmusic_relpath_and_separate_hedgedoc_keys(tmp_path: Path):
    backup_dir = tmp_path / "backup"
    (backup_dir / "webmusic_media").mkdir(parents=True)
    core_p = backup_dir / "data_20261210_030000.zip"
    hd_db = backup_dir / "hedgedoc_db_20261210_030000.zip"
    hd_up = backup_dir / "hedgedoc_uploads_20261210_030000.zip"
    wm_p = backup_dir / "webmusic_media" / "webmusic_20261210.zip"
    for p, content in ((core_p, b"core"), (hd_db, b"hddb"), (hd_up, b"hdup"), (wm_p, b"wm")):
        p.write_bytes(content)

    m_path = backup_service._build_and_publish_manifest(
        backup_dir=str(backup_dir),
        batch_id="20261210_030000",
        artifacts={
            "core": str(core_p),
            "hedgedoc_db": str(hd_db),
            "hedgedoc_uploads": str(hd_up),
            "webmusic_media": str(wm_p),
        },
        base_dir=str(tmp_path),
        billing_dir=str(tmp_path),
    )
    manifest = json.loads(Path(m_path).read_text(encoding="utf-8"))
    arts = manifest["artifacts"]
    assert arts["hedgedoc_db"]["relpath"] == "hedgedoc_db_20261210_030000.zip"
    assert arts["hedgedoc_uploads"]["relpath"] == "hedgedoc_uploads_20261210_030000.zip"
    assert arts["webmusic_media"]["relpath"] == "webmusic_media/webmusic_20261210.zip"
    assert arts["webmusic_media"]["filename"] == "webmusic_20261210.zip"


def test_vaultwarden_exception_after_stop_still_restarts_container(monkeypatch, tmp_path: Path):
    import tempfile as _tempfile

    vw_dir = tmp_path / "vw-data"
    _make_sqlite_db(vw_dir / "db.sqlite3", table="ciphers", value="v1")
    out_zip = tmp_path / "vw.zip"

    calls = []

    def _fake_run(cmd, **kwargs):
        calls.append(cmd[:2])
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] in (["docker", "stop"], ["docker", "start"]):
            return subprocess.CompletedProcess(cmd, 0, stdout="vaultwarden\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(backup_service.subprocess, "run", _fake_run)
    monkeypatch.setattr(_tempfile, "mkdtemp", lambda **kwargs: (_ for _ in ()).throw(OSError("simulated disk full")))
    res = backup_service._backup_vaultwarden_bundle(
        vw_data_dir=str(vw_dir),
        out_zip_path=str(out_zip),
        container_name="vaultwarden",
        stop_for_consistency=True,
    )
    assert res["ok"] is False
    assert "simulated disk full" in res["error"]
    assert ["docker", "stop"] in calls
    assert ["docker", "start"] in calls


def test_vaultwarden_restart_failure_marks_batch_failed(monkeypatch, tmp_path: Path):
    vw_dir = tmp_path / "vw-data"
    _make_sqlite_db(vw_dir / "db.sqlite3", table="ciphers", value="v1")
    out_zip = tmp_path / "vw.zip"

    def _fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "stop"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="vaultwarden\n", stderr="")
        if cmd[:2] == ["docker", "start"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="daemon unavailable")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(backup_service.subprocess, "run", _fake_run)
    res = backup_service._backup_vaultwarden_bundle(
        vw_data_dir=str(vw_dir),
        out_zip_path=str(out_zip),
        container_name="vaultwarden",
        stop_for_consistency=True,
    )
    assert res["ok"] is False
    assert res.get("restart_failed") is True
    assert "docker start vaultwarden failed" in res["error"]


def test_core_staging_excludes_dashboard_htpasswd(tmp_path: Path):
    base_dir = tmp_path / "lite_agent"
    data_dir = base_dir / "data"
    _make_sqlite_db(data_dir / "pc_cli.db", table="nodes", value="n1")
    (data_dir / "dashboard.htpasswd").write_text("admin:$apr1$secret\n", encoding="utf-8")
    (data_dir / "extra.htpasswd").write_text("u:$apr1$x\n", encoding="utf-8")
    (data_dir / "notes.txt").write_text("keep-me", encoding="utf-8")

    tree_dir = tmp_path / "tree"
    tree_dir.mkdir()
    ok, snaps, failed, non_db = backup_service._stage_core_backup_tree(
        base_dir=str(base_dir),
        billing_dir=str(tmp_path / "no_billing"),
        tree_dir=str(tree_dir),
    )
    assert ok is True
    assert failed == []
    assert "data/pc_cli.db" in snaps
    assert "data/notes.txt" in non_db
    assert "data/dashboard.htpasswd" not in non_db
    assert "data/extra.htpasswd" not in non_db
    assert not (tree_dir / "data" / "dashboard.htpasswd").exists()
    assert not (tree_dir / "data" / "extra.htpasswd").exists()


def test_two_batch_atomic_publish_pull_and_restore_end_to_end(monkeypatch, tmp_path: Path):
    """两批次端到端测试：第一批拉取+还原全通过；第二批加密失败不发布清单且不删旧件，current 仍可还原。"""
    import shutil

    bash_bin = shutil.which("bash") or (
        r"C:\Program Files\Git\bin\bash.exe" if os.path.exists(r"C:\Program Files\Git\bin\bash.exe") else None
    )
    assert bash_bin, "bash is required for pull/restore script end-to-end verification"

    repo_root = Path(__file__).resolve().parents[3]
    pull_script = repo_root / "scripts" / "pull_offsite_backup.sh"
    restore_script = repo_root / "scripts" / "restore_from_backup.sh"

    # 1. 构造合成生产数据与 Vaultwarden（含附件 + rsa_key.pem）
    prod_base = tmp_path / "prod_base"
    _make_sqlite_db(prod_base / "data" / "pc_cli.db", table="nodes", value="node-1")
    (prod_base / "data" / "dashboard.htpasswd").write_text("admin:$apr1$hash123\n", encoding="utf-8")
    (prod_base / "config.json").write_text('{"app": {"mode": "full"}}', encoding="utf-8")
    (prod_base / "conf.d").mkdir(parents=True)
    (prod_base / "conf.d" / "llm.json").write_text('{"default_model": "flash"}', encoding="utf-8")
    (prod_base / ".env").write_text(
        "PROD_API_KEY=real-key\nBACKUP_CONFIG_PASSPHRASE=batch-secret-pass\n",
        encoding="utf-8",
    )

    vw_dir = tmp_path / "prod_vw"
    _make_sqlite_db(vw_dir / "db.sqlite3", table="ciphers", value="cipher-1")
    att = vw_dir / "attachments" / "cipher-1" / "invoice.txt"
    att.parent.mkdir(parents=True)
    att.write_text("attachment-payload-v1", encoding="utf-8")
    (vw_dir / "rsa_key.pem").write_text("VW_RSA_PRIVATE_KEY_V1", encoding="utf-8")

    remote_backup_dir = tmp_path / "remote_backup"
    remote_backup_dir.mkdir()

    def _pack_core_zip(out_zip: Path) -> None:
        stage = tmp_path / f"core_stage_{out_zip.stem}"
        stage.mkdir()
        ok, _, failed, _ = backup_service._stage_core_backup_tree(
            base_dir=str(prod_base),
            billing_dir=str(tmp_path / "empty_billing"),
            tree_dir=str(stage),
        )
        assert ok and not failed
        with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for root, _, files in os.walk(stage):
                for fn in sorted(files):
                    full = Path(root) / fn
                    rel = full.relative_to(stage).as_posix()
                    zf.write(full, arcname=rel)

    # ---- Batch 1: 完整成功 ----
    b1 = "20261210_010000"
    core1 = remote_backup_dir / f"data_{b1}.zip"
    vw1 = remote_backup_dir / f"vaultwarden_{b1}.zip"
    enc1 = remote_backup_dir / f"config_enc_{b1}.tar.gz.enc"
    _pack_core_zip(core1)
    with zipfile.ZipFile(core1, "r") as zf:
        assert "data/dashboard.htpasswd" not in zf.namelist()

    vw1_res = backup_service._backup_vaultwarden_bundle(
        vw_data_dir=str(vw_dir), out_zip_path=str(vw1), stop_for_consistency=False
    )
    assert vw1_res["ok"] is True

    monkeypatch.setenv("BACKUP_CONFIG_PASSPHRASE", "batch-secret-pass")
    enc1_res = backup_service._create_encrypted_config_bundle(
        base_dir=str(prod_base),
        out_enc_path=str(enc1),
        htpasswd_path=str(prod_base / "data" / "dashboard.htpasswd"),
        env_files=[str(prod_base / ".env")],
        vw_secret_files=vw1_res["rsa_key_files"],
    )
    assert enc1_res["ok"] is True

    manifest1 = Path(
        backup_service._build_and_publish_manifest(
            backup_dir=str(remote_backup_dir),
            batch_id=b1,
            artifacts={"core": str(core1), "vaultwarden": str(vw1), "config_enc": str(enc1)},
            base_dir=str(prod_base),
            billing_dir=str(tmp_path),
            vw_consistency_mode=vw1_res["consistency_mode"],
            vw_attachment_count=vw1_res["attachment_count"],
            vw_sends_count=vw1_res["sends_count"],
            config_enc_included=enc1_res["included"],
        )
    )
    assert manifest1.is_file()

    # 准备本地 mock ssh / scp / sqlite3（使真实 bash 脚本可在无远端主机环境下端到端执行）
    shim_bin = tmp_path / "shim_bin"
    shim_bin.mkdir()
    (shim_bin / "ssh").write_bytes((
        "#!/usr/bin/env bash\n"
        "# 最后参数是远端命令\n"
        "cmd=\"${!#}\"\n"
        "exec bash -c \"$cmd\"\n"
    ).encode("utf-8"))
    (shim_bin / "scp").write_bytes((
        "#!/usr/bin/env bash\n"
        "args=(\"$@\")\n"
        "n=${#args[@]}\n"
        "src=\"${args[$((n-2))]}\"\n"
        "dst=\"${args[$((n-1))]}\"\n"
        "src=\"${src#*:}\"\n"
        "cp -f \"$src\" \"$dst\"\n"
    ).encode("utf-8"))
    (shim_bin / "sqlite3").write_bytes((
        "#!/usr/bin/env bash\n"
        f"exec \"{sys.executable}\" -c 'import sqlite3,sys; con=sqlite3.connect(sys.argv[1]); "
        "print(\"\\n\".join(str(r[0]) for r in con.execute(sys.argv[2]).fetchall())); con.close()' \"$1\" \"$2\"\n"
    ).encode("utf-8"))
    for p in (shim_bin / "ssh", shim_bin / "scp", shim_bin / "sqlite3"):
        try:
            os.chmod(p, 0o755)
        except Exception:
            pass

    def _to_posix(p: Path) -> str:
        s = str(p).replace("\\", "/")
        if len(s) >= 2 and s[1] == ":":
            return f"/{s[0].lower()}{s[2:]}"
        return s

    script_env = os.environ.copy()
    script_env["PATH"] = f"{_to_posix(shim_bin)}:{script_env.get('PATH', '')}" if os.name != "nt" else f"{shim_bin};{script_env.get('PATH', '')}"
    script_env["PYTHON_BIN"] = _to_posix(Path(sys.executable)) if os.name == "nt" else sys.executable
    script_env["BACKUP_CONFIG_PASSPHRASE"] = "batch-secret-pass"
    # Windows Git Bash 需要 MSYS=winsymlinks:nativestrict 或 fallback，若宿主机无符号链接权限则校验非链接路径
    dest_dir = tmp_path / "mac_offsite"

    # 若当前环境支持 os.symlink（Linux/macOS/Windows 开发者模式），验证完整 pull + restore
    can_symlink = True
    try:
        test_link = tmp_path / "_symlink_probe"
        os.symlink(str(prod_base), str(test_link))
        test_link.unlink()
    except OSError:
        can_symlink = False

    if can_symlink:
        pull_run1 = subprocess.run(
            [
                bash_bin, _to_posix(pull_script),
                "--remote", "mock-vps1",
                "--remote-dir", _to_posix(remote_backup_dir),
                "--dest", _to_posix(dest_dir),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=script_env,
        )
        assert pull_run1.returncode == 0, f"pull1 failed: {pull_run1.stdout}\n{pull_run1.stderr}"
        current_dir = dest_dir / "current"
        assert (current_dir / ".verified").is_file()
        assert (current_dir / f"manifest_{b1}.json").is_file()

        restore1 = tmp_path / "restore_b1"
        rest_run1 = subprocess.run(
            [
                bash_bin, _to_posix(restore_script),
                "--manifest", _to_posix(current_dir / f"manifest_{b1}.json"),
                "--target", _to_posix(restore1),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=script_env,
        )
        assert rest_run1.returncode == 0, f"restore1 failed: {rest_run1.stdout}\n{rest_run1.stderr}"
        assert (restore1 / "data" / "dashboard.htpasswd").read_text(encoding="utf-8").startswith("admin:")
        assert (restore1 / "vw-data" / "attachments" / "cipher-1" / "invoice.txt").read_text(encoding="utf-8") == "attachment-payload-v1"
        assert (restore1 / "vw-data" / "rsa_key.pem").read_text(encoding="utf-8") == "VW_RSA_PRIVATE_KEY_V1"
        restored_env = (restore1 / "env" / "00_env").read_text(encoding="utf-8")
        assert "PROD_API_KEY=real-key" in restored_env
        assert "BACKUP_CONFIG_PASSPHRASE" not in restored_env

    # ---- Batch 2: 故意让加密失败（缺少口令） -> 不发布 manifest_2，且清理不能删 Batch 1 文件 ----
    b2 = "20261210_020000"
    core2 = remote_backup_dir / f"data_{b2}.zip"
    vw2 = remote_backup_dir / f"vaultwarden_{b2}.zip"
    _pack_core_zip(core2)
    vw2_res = backup_service._backup_vaultwarden_bundle(
        vw_data_dir=str(vw_dir), out_zip_path=str(vw2), stop_for_consistency=False
    )
    assert vw2_res["ok"] is True

    monkeypatch.delenv("BACKUP_CONFIG_PASSPHRASE", raising=False)
    monkeypatch.setenv("BACKUP_CONFIG_PASSPHRASE_FILE", str(tmp_path / "missing_passphrase"))
    enc2_res = backup_service._create_encrypted_config_bundle(
        base_dir=str(prod_base),
        out_enc_path=str(remote_backup_dir / f"config_enc_{b2}.tar.gz.enc"),
    )
    assert enc2_res["ok"] is False and enc2_res.get("skipped") is True
    assert not (remote_backup_dir / f"manifest_{b2}.json").exists()

    # 模拟 do_backup 清理旧件：受保护清单必须保住 Batch 1 全部归档
    protected = backup_service._collect_latest_manifest_referenced_files(str(remote_backup_dir))
    assert {manifest1.name, core1.name, vw1.name, enc1.name}.issubset(protected)
    backup_service._prune_old_archives(str(remote_backup_dir), ("data_",), {core2.name} | protected)
    backup_service._prune_old_archives(str(remote_backup_dir), ("vaultwarden_",), {vw2.name} | protected)
    assert core1.is_file() and vw1.is_file() and enc1.is_file() and manifest1.is_file()

    if can_symlink:
        pull_run2 = subprocess.run(
            [
                bash_bin, _to_posix(pull_script),
                "--remote", "mock-vps1",
                "--remote-dir", _to_posix(remote_backup_dir),
                "--dest", _to_posix(dest_dir),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=script_env,
        )
        assert pull_run2.returncode == 0, f"pull2 failed: {pull_run2.stdout}\n{pull_run2.stderr}"
        restore2 = tmp_path / "restore_after_b2_fail"
        rest_run2 = subprocess.run(
            [
                bash_bin, _to_posix(restore_script),
                "--manifest", _to_posix(dest_dir / "current" / f"manifest_{b1}.json"),
                "--target", _to_posix(restore2),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=script_env,
        )
        assert rest_run2.returncode == 0, f"restore2 failed: {rest_run2.stdout}\n{rest_run2.stderr}"
        assert (restore2 / "vw-data" / "attachments" / "cipher-1" / "invoice.txt").read_text(encoding="utf-8") == "attachment-payload-v1"


def test_backup_upload_failure_im_primary_with_unconfigured_smtp_and_failure_detail_capture(tmp_path: Path, monkeypatch):
    """IM 主告警在 SMTP 未配置时仍返回成功并区分日志；适配器线程安全返回脱敏原因且不改全局 logger 级别。"""
    from concurrent.futures import ThreadPoolExecutor
    import logging
    import urllib.error
    from lite_agent.integrations import notifications

    log_file = tmp_path / "data" / "bdpan_sync.log"
    upload_status_file = tmp_path / "data" / "backup_upload_status.json"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir(parents=True)
    (backup_dir / "data_20261221_030000.zip").write_bytes(b"zip")

    monkeypatch.delenv("DRILL_MODE", raising=False)
    for k in ("LITE_AGENT_SMTP_ENABLED", "LITE_AGENT_SMTP_HOST", "LITE_AGENT_SMTP_USER", "LITE_AGENT_SMTP_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(backup_service, "_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(backup_service, "_BDPAN_SYNC_LOG", str(log_file))
    monkeypatch.setattr(
        backup_service,
        "load_config",
        lambda: {"output_delivery": {"email": {"enabled": True, "recipient": "ops@example.com"}}},
    )

    # 1. IM 成功 + SMTP 未配置：_notify_backup_upload_failure 返回 True，日志精确区分 ALERT_IM: sent 与 ALERT_EMAIL: skipped_not_configured
    im_sent = []
    monkeypatch.setattr(
        "lite_agent.integrations.notifications.send_im_alert",
        lambda title, text, color="yellow", dedup_key=None: im_sent.append((title, color, dedup_key)) or True,
    )
    ok_im, log_lines = backup_service._run_notify_with_log(
        backup_service._notify_backup_upload_failure,
        "20261221_030000",
        "HTTP 504 Gateway Timeout",
    )
    assert ok_im is True
    assert im_sent == [("[高优告警] 异地备份上传失败 (20261221_030000)", "red", "backup_upload_fail:20261221_030000")]
    assert "ALERT_IM: sent" in log_lines
    assert "ALERT_EMAIL: skipped_not_configured" in log_lines

    # 2. 真实适配器 send_im_alert_with_reason：并发失败时绝不改全局 logger 级别，且脱敏 token 后写入 bdpan_sync.log
    monkeypatch.setattr(
        notifications,
        "send_im_alert",
        notifications._DEFAULT_SEND_IM_ALERT,
    )
    monkeypatch.setattr(
        notifications.urllib.request,
        "urlopen",
        lambda *a, **kw: (_ for _ in ()).throw(
            urllib.error.URLError("Connection refused Bearer super-secret-token-123 ?token=abc")
        ),
    )
    notif_logger = logging.getLogger("lite_agent.integrations.notifications")
    prev_level = notif_logger.level
    notif_logger.setLevel(logging.WARNING)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(
                    lambda idx: notifications.send_im_alert_with_reason(f"t{idx}", "body"),
                    range(8),
                )
            )
        assert notif_logger.level == logging.WARNING
        for ok_r, reason_r in results:
            assert ok_r is False
            assert "URLError" in reason_r
            assert "super-secret-token-123" not in reason_r
            assert "abc" not in reason_r
            assert "[REDACTED]" in reason_r

        monkeypatch.setattr(backup_service, "_bdpan_sync_dir", lambda _d: (False, "HTTP 504"))
        monkeypatch.setattr(
            backup_service,
            "check_bdpan_auth_status",
            lambda: {"status": "ok", "needs_warning": False},
        )
        async_script = backup_service._ASYNC_UPLOAD_SCRIPT
        async_script = async_script.replace("__BASE_DIR__", repr(str(Path(__file__).resolve().parents[3])))
        async_script = async_script.replace("__BACKUP_DIR__", repr(str(backup_dir)))
        async_script = async_script.replace("__UPLOAD_STATUS_FILE__", repr(str(upload_status_file)))
        async_script = async_script.replace("__BATCH_ID__", repr("20261221_030000"))
        async_script = async_script.replace("__LOG_FILE__", repr(str(log_file)))

        script_file = tmp_path / "bdpan_async_test_upload.py"
        script_file.write_text(async_script, encoding="utf-8")
        exec(
            compile(async_script, str(script_file), "exec"),
            {"__name__": "__main__", "__file__": str(script_file)},
        )
        assert not script_file.exists(), "异步上传脚本执行完成后必须自清理"
        assert notif_logger.level == logging.WARNING
        log_text = log_file.read_text(encoding="utf-8")
        assert "ALERT_IM: failed (URLError:" in log_text
        assert "super-secret-token-123" not in log_text
        assert "ALERT_EMAIL: skipped_not_configured" in log_text
    finally:
        notif_logger.setLevel(prev_level)


def test_hedgedoc_root_config_backup_degradation_and_end_to_end_restore(monkeypatch, tmp_path: Path):
    """P1 回归：root 侧加密归档需同时收齐 Compose + .env；缺项/篡改/陈旧单独报降级；端到端可解密还原。"""
    import shutil
    from datetime import datetime, timedelta

    bash_bin = shutil.which("bash") or (
        r"C:\Program Files\Git\bin\bash.exe" if os.path.exists(r"C:\Program Files\Git\bin\bash.exe") else None
    )
    assert bash_bin, "bash is required for root config backup & restore verification"

    def _to_posix(p: Path) -> str:
        s = str(p).replace("\\", "/")
        if len(s) >= 2 and s[1] == ":":
            return f"/{s[0].lower()}{s[2:]}"
        return s

    repo_root = Path(__file__).resolve().parents[3]
    root_script = repo_root / "scripts" / "backup_hedgedoc_config_root.sh"
    restore_script = repo_root / "scripts" / "restore_from_backup.sh"

    hd_dir = tmp_path / "app_hedgedoc"
    hd_dir.mkdir()
    compose_src = hd_dir / "docker-compose.yml"
    env_src = hd_dir / ".env"
    compose_src.write_text("services:\n  app:\n    env_file: .env\n", encoding="utf-8")

    base_dir = tmp_path / "lite_agent"
    backup_dir = base_dir / "backup"
    root_cfg_dir = tmp_path / "root_hedgedoc_config"
    (base_dir / "data").mkdir(parents=True)
    backup_dir.mkdir(parents=True)
    root_cfg_dir.mkdir(parents=True)
    try:
        os.chmod(root_cfg_dir, 0o750)
    except Exception:
        pass
    (base_dir / "conf.d").mkdir(parents=True)
    (base_dir / "config.json").write_text('{"app":{"mode":"full"}}', encoding="utf-8")
    (base_dir / "conf.d" / "llm.json").write_text('{"default_model":"flash"}', encoding="utf-8")
    (base_dir / "data" / "dashboard.htpasswd").write_text("admin:$apr1$x\n", encoding="utf-8")
    _make_sqlite_db(base_dir / "data" / "pc_cli.db", table="nodes", value="ok")

    pass_file = tmp_path / "hedgedoc_backup.pass"
    pass_file.write_text("root-only-hd-passphrase\n", encoding="utf-8")
    try:
        os.chmod(pass_file, 0o600)
    except Exception:
        pass

    env = os.environ.copy()
    env["PYTHON_BIN"] = _to_posix(Path(sys.executable)) if os.name == "nt" else sys.executable
    env["HEDGEDOC_BACKUP_PASSPHRASE"] = "root-only-hd-passphrase"

    # 1) 缺 .env 时 root 脚本必须 Fail-Closed 退出，绝不产出残缺归档
    fail_run = subprocess.run(
        [
            bash_bin, _to_posix(root_script),
            "--compose", _to_posix(compose_src),
            "--env-file", _to_posix(env_src),
            "--output-dir", _to_posix(root_cfg_dir),
            "--passphrase-file", _to_posix(pass_file),
            "--owner", "",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
    )
    assert fail_run.returncode != 0
    assert list(root_cfg_dir.glob("hedgedoc_config_enc_*")) == []
    assert list(backup_dir.glob("hedgedoc_config_enc_*")) == []

    # 2) 齐备 Compose + .env 后运行 root 脚本：生成密文与已校验 .meta.json 到独立只读目录
    env_src.write_text("HD_DATABASE_PASSWORD=super-hd-secret\nHD_AUTH_SESSION_SECRET=sess-xyz\n", encoding="utf-8")
    ok_run = subprocess.run(
        [
            bash_bin, _to_posix(root_script),
            "--compose", _to_posix(compose_src),
            "--env-file", _to_posix(env_src),
            "--output-dir", _to_posix(root_cfg_dir),
            "--passphrase-file", _to_posix(pass_file),
            "--owner", "",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
    )
    assert ok_run.returncode == 0, ok_run.stderr
    enc_files = sorted(root_cfg_dir.glob("hedgedoc_config_enc_*.tar.gz.enc"))
    meta_files = sorted(root_cfg_dir.glob("hedgedoc_config_enc_*.meta.json"))
    assert len(enc_files) == 1 and len(meta_files) == 1
    assert list(root_cfg_dir.glob(".staging_*")) == []
    assert b"super-hd-secret" not in enc_files[0].read_bytes()

    # 3) _verify_hedgedoc_root_config_backup 正常通过，且缺项 / 篡改 / 陈旧必报错
    v_ok = backup_service._verify_hedgedoc_root_config_backup(str(root_cfg_dir))
    assert v_ok["ok"] is True
    assert set(v_ok["included"]) == {"hedgedoc/docker-compose.yml", "hedgedoc/.env"}
    assert v_ok.get("archive_sha256")

    orig_meta = meta_files[0].read_text(encoding="utf-8")
    meta_missing_env = json.loads(orig_meta)
    meta_missing_env["included"] = ["hedgedoc/docker-compose.yml"]
    meta_files[0].write_text(json.dumps(meta_missing_env), encoding="utf-8")
    v_miss = backup_service._verify_hedgedoc_root_config_backup(str(root_cfg_dir))
    assert v_miss["ok"] is False and "hedgedoc/.env" in v_miss["reason"]

    meta_files[0].write_text(orig_meta, encoding="utf-8")
    v_stale = backup_service._verify_hedgedoc_root_config_backup(
        str(root_cfg_dir), now=datetime.now().astimezone() + timedelta(hours=30)
    )
    assert v_stale["ok"] is False and "stale" in v_stale["reason"]

    # 4) do_backup() 验证 hedgedoc_config 纳入 manifest 且缺项时单独报 hedgedoc_config Failed + hedgedoc Degraded
    hd_tmp = tmp_path / "hd_stage"
    hd_tmp.mkdir()
    db_sql = hd_tmp / "hedgedoc_db.sql"
    db_sql.write_text("-- sql\n", encoding="utf-8")
    unchanged_mk = hd_tmp / backup_service._HEDGEDOC_UPLOADS_UNCHANGED_MARKER
    unchanged_mk.write_text("unchanged\n", encoding="utf-8")
    up_meta = hd_tmp / backup_service._HEDGEDOC_UPLOADS_META_FILE
    up_meta.write_text(json.dumps({"mode": "unchanged"}), encoding="utf-8")

    real_subprocess_run = subprocess.run

    def _fake_zip_or_openssl(cmd, **kwargs):
        if isinstance(cmd, list) and cmd:
            if cmd[0] == "zip":
                cwd = kwargs.get("cwd") or "."
                with zipfile.ZipFile(cmd[2], "w") as zf:
                    for root, _, fns in os.walk(cwd):
                        for fn in fns:
                            full = Path(root) / fn
                            zf.write(full, arcname=full.relative_to(cwd).as_posix())
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if "openssl" in os.path.basename(cmd[0]).lower():
                return real_subprocess_run(cmd, **kwargs)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unused")

    vw_dir = tmp_path / "vw_data"
    _make_sqlite_db(vw_dir / "db.sqlite3", table="ciphers", value="ok")
    orig_vw_bundle = backup_service._backup_vaultwarden_bundle

    monkeypatch.setenv("BACKUP_CONFIG_PASSPHRASE", "tier1-pass")
    monkeypatch.setenv("LITE_AGENT_HTPASSWD_PATH", str(base_dir / "data" / "dashboard.htpasswd"))
    monkeypatch.delenv("HEDGEDOC_CONFIG_BACKUP_DIR", raising=False)
    monkeypatch.setattr(backup_service, "_BASE_DIR", str(base_dir))
    monkeypatch.setattr(backup_service, "_BILLING_DIR", str(tmp_path / "no_billing"))
    monkeypatch.setattr(backup_service, "_VAULTWARDEN_DATA", str(vw_dir))
    monkeypatch.setattr(backup_service, "_HEDGEDOC_CONFIG_BACKUP_DIR", str(root_cfg_dir))
    monkeypatch.setattr(
        backup_service,
        "_backup_vaultwarden_bundle",
        lambda vw_data_dir, out_zip_path, **kw: orig_vw_bundle(
            vw_data_dir=vw_data_dir, out_zip_path=out_zip_path, stop_for_consistency=False
        ),
    )
    monkeypatch.setattr(backup_service, "_create_meili_dump", lambda *a, **kw: None)
    monkeypatch.setattr(backup_service, "_backup_mongodb", lambda *a, **kw: None)
    monkeypatch.setattr(backup_service, "_backup_halo", lambda *a, **kw: None)
    monkeypatch.setattr(backup_service, "_backup_hedgedoc", lambda *a, **kw: [str(db_sql), str(unchanged_mk), str(up_meta)])
    monkeypatch.setattr(backup_service, "_safe_symlink", shutil.copy2)
    monkeypatch.setattr(backup_service.subprocess, "run", _fake_zip_or_openssl)

    do_backup_out = backup_service.do_backup()
    assert "hedgedoc_config: ✅ OK" in do_backup_out
    staged_enc = sorted(backup_dir.glob("hedgedoc_config_enc_*.tar.gz.enc"))
    assert len(staged_enc) == 1
    assert staged_enc[0].read_bytes() == enc_files[0].read_bytes()
    assert list(backup_dir.glob("hedgedoc_config_enc_*.meta.json")) == []
    assert sorted(root_cfg_dir.glob("*")) == sorted([enc_files[0], meta_files[0]])
    manifests = sorted(backup_dir.glob("manifest_*.json"))
    assert len(manifests) == 1
    manifest_data = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert "hedgedoc_config" in manifest_data["artifacts"]
    assert manifest_data["artifacts"]["hedgedoc_config"]["relpath"] == staged_enc[0].name
    assert set(manifest_data["hedgedoc_config_included"]) == {"hedgedoc/docker-compose.yml", "hedgedoc/.env"}

    # 5) 端到端还原：restore_from_backup.sh --manifest 解密并恢复 hedgedoc/docker-compose.yml 与 hedgedoc/.env
    shim_bin = tmp_path / "shim_sqlite"
    shim_bin.mkdir()
    (shim_bin / "sqlite3").write_bytes((
        "#!/usr/bin/env bash\n"
        f"exec \"{sys.executable}\" -c 'import sqlite3,sys; con=sqlite3.connect(sys.argv[1]); "
        "print(\"\\n\".join(str(r[0]) for r in con.execute(sys.argv[2]).fetchall())); con.close()' \"$1\" \"$2\"\n"
    ).encode("utf-8"))
    try:
        os.chmod(shim_bin / "sqlite3", 0o755)
    except Exception:
        pass
    rest_env = os.environ.copy()
    rest_env["PATH"] = f"{_to_posix(shim_bin)}:{rest_env.get('PATH', '')}" if os.name != "nt" else f"{shim_bin};{rest_env.get('PATH', '')}"
    rest_env["PYTHON_BIN"] = _to_posix(Path(sys.executable)) if os.name == "nt" else sys.executable
    rest_env["BACKUP_CONFIG_PASSPHRASE"] = "tier1-pass"
    rest_env["HEDGEDOC_BACKUP_PASSPHRASE"] = "root-only-hd-passphrase"

    restore_target = tmp_path / "restored_full_site"
    rest_run = real_subprocess_run(
        [
            bash_bin, _to_posix(restore_script),
            "--manifest", _to_posix(manifests[0]),
            "--require-hedgedoc-config",
            "--target", _to_posix(restore_target),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=rest_env,
    )
    assert rest_run.returncode == 0, f"restore failed:\n{rest_run.stdout}\n{rest_run.stderr}"
    assert (restore_target / "hedgedoc" / "docker-compose.yml").read_text(encoding="utf-8") == compose_src.read_text(encoding="utf-8")
    assert (restore_target / "hedgedoc" / ".env").read_text(encoding="utf-8") == env_src.read_text(encoding="utf-8")

    # 6) 缺 root 配置包时 do_backup() 必须单独报 hedgedoc_config 失败且 hedgedoc 降级（即使旧密文仍在 backup_dir 也不能误信）
    enc_files[0].unlink()
    meta_files[0].unlink()
    hd_tmp.mkdir(exist_ok=True)
    db_sql.write_text("-- sql\n", encoding="utf-8")
    unchanged_mk.write_text("unchanged\n", encoding="utf-8")
    up_meta.write_text(json.dumps({"mode": "unchanged"}), encoding="utf-8")
    degraded_out = backup_service.do_backup()
    assert degraded_out.startswith("⚠️")
    assert "hedgedoc_config: ⚠️ Failed" in degraded_out
    assert "hedgedoc: ⚠️ Degraded (config missing/failed)" in degraded_out

