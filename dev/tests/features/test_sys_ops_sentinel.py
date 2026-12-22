"""Tests for Sentinel atomic state/baseline persistence under concurrent writes."""

from __future__ import annotations

import concurrent.futures
import json
from pathlib import Path

from lite_agent.features.sys_ops import security_service


def test_sentinel_concurrent_save_state_and_baseline(tmp_path: Path, monkeypatch):
    """Concurrent Sentinel runs must not race on a shared .tmp filename."""
    data_dir = tmp_path / "sentinel"
    baseline_file = data_dir / "baseline.json"
    state_file = data_dir / "state.json"

    monkeypatch.setattr(security_service, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(security_service, "BASELINE_FILE", str(baseline_file))
    monkeypatch.setattr(security_service, "STATE_FILE", str(state_file))

    def _worker(worker_id: int) -> None:
        sentinel = security_service.Sentinel()
        for idx in range(25):
            sentinel.state = {"worker": worker_id, "iter": idx, "throttles": {f"k{worker_id}": idx}}
            sentinel._save_state()
            sentinel.baseline = {"worker": worker_id, "iter": idx}
            sentinel._save_baseline()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_worker, i) for i in range(8)]
        for fut in futures:
            fut.result()

    assert state_file.is_file()
    assert baseline_file.is_file()
    loaded_state = json.loads(state_file.read_text(encoding="utf-8"))
    loaded_baseline = json.loads(baseline_file.read_text(encoding="utf-8"))
    assert "worker" in loaded_state and "iter" in loaded_state
    assert "worker" in loaded_baseline and "iter" in loaded_baseline
    # Ensure no leftover .tmp files remain after atomic replacement
    assert [p.name for p in data_dir.glob("*.tmp")] == []


def test_sentinel_throttle_signature_includes_message_and_prevents_false_green(tmp_path: Path, monkeypatch):
    """同模块/同级别不同异常不得互相吞掉；已知异常冷却期内不得返回假绿灯。"""
    data_dir = tmp_path / "sentinel"
    baseline_file = data_dir / "baseline.json"
    state_file = data_dir / "state.json"
    findings_file = data_dir / "findings.jsonl"
    data_dir.mkdir(parents=True)
    baseline_file.write_text(json.dumps({"persistence": {}}), encoding="utf-8")

    monkeypatch.setattr(security_service, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(security_service, "BASELINE_FILE", str(baseline_file))
    monkeypatch.setattr(security_service, "STATE_FILE", str(state_file))
    monkeypatch.setattr(security_service, "FINDINGS_FILE", str(findings_file))

    # 1. 同一模块/级别 ("persistence", "high") 下不同文件路径：先触发合法 cron，再出现新锚点仍须告警
    s1 = security_service.Sentinel()
    s1._add_finding("persistence", "high", "New persistence anchor created: /etc/cron.d/personal-sso-backup")
    s1._save_state()
    assert len(s1.findings) == 1

    s2 = security_service.Sentinel()
    s2._add_finding("persistence", "high", "New persistence anchor created: /etc/cron.d/personal-sso-backup")
    s2._add_finding("persistence", "high", "New persistence anchor created: /etc/cron.d/evil-backdoor")
    s2._save_state()
    assert len(s2.detected_findings) == 2
    assert len(s2.throttled_findings) == 1
    assert len(s2.findings) == 1
    assert "/etc/cron.d/evil-backdoor" in s2.findings[0]["message"]

    # 2. sentinel_scan 冷却期内仍有未消异常时，禁止返回 "✅ ... 未发现异常漂移"，且不触发 "[HIGH]" / "⚠️" 重复推送
    for method in (
        "scan_ssh_logs", "scan_user_drift", "scan_ssh_drift",
        "scan_ports", "scan_processes", "scan_log_tampering", "scan_secret_leaks",
    ):
        monkeypatch.setattr(security_service.Sentinel, method, lambda self: None)
    monkeypatch.setattr(
        security_service.Sentinel,
        "scan_persistence",
        lambda self: self._add_finding("persistence", "high", "New persistence anchor created: /etc/cron.d/personal-sso-backup"),
    )

    cooled_report = security_service.sentinel_scan(mode="quick")
    assert "未发现异常漂移" not in cooled_report
    assert "处于 4h 通知冷却期" in cooled_report
    assert "/etc/cron.d/personal-sso-backup" in cooled_report
    assert "⚠️" not in cooled_report
    assert "[HIGH]" not in cooled_report
    assert "High:" not in cooled_report

    # 3. bypass_throttle=True 可执行无节流只读差异扫描，且不修改 state.json / findings.jsonl
    state_before = state_file.read_text(encoding="utf-8")
    findings_before = findings_file.read_text(encoding="utf-8")
    unthrottled_report = security_service.sentinel_scan(mode="quick", bypass_throttle=True)
    assert "⚠️ Sentinel 扫描完成：发现 1 个异常" in unthrottled_report
    assert "/etc/cron.d/personal-sso-backup" in unthrottled_report
    assert state_file.read_text(encoding="utf-8") == state_before
    assert findings_file.read_text(encoding="utf-8") == findings_before


def test_sentinel_readonly_scan_never_writes_when_baseline_missing_and_rejects_update(tmp_path: Path, monkeypatch):
    """P2 回归：基线缺失时只读/无节流扫描绝不创建 baseline.json/state.json/findings.jsonl，且禁止与 update_baseline 同用。"""
    import pytest

    data_dir = tmp_path / "sentinel_missing"
    baseline_file = data_dir / "baseline.json"
    state_file = data_dir / "state.json"
    findings_file = data_dir / "findings.jsonl"
    fake_root = tmp_path / "proj"
    fake_root.mkdir(parents=True)
    (fake_root / ".env").write_text("SECRET=1\n", encoding="utf-8")

    monkeypatch.setattr(security_service, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(security_service, "BASELINE_FILE", str(baseline_file))
    monkeypatch.setattr(security_service, "STATE_FILE", str(state_file))
    monkeypatch.setattr(security_service, "FINDINGS_FILE", str(findings_file))
    monkeypatch.setattr(security_service, "PROJECT_ROOT", str(fake_root))

    for method in (
        "scan_ssh_logs", "scan_user_drift", "scan_ssh_drift",
        "scan_persistence", "scan_ports", "scan_processes", "scan_log_tampering",
    ):
        monkeypatch.setattr(security_service.Sentinel, method, lambda self: None)

    for kwargs in ({"bypass_throttle": True}, {"read_only": True}):
        out = security_service.sentinel_scan(mode="quick", **kwargs)
        assert "baseline.json 缺失" in out
        assert "未写入任何文件" in out
        assert not baseline_file.exists(), f"{kwargs} must NOT create baseline.json"
        assert not state_file.exists(), f"{kwargs} must NOT create state.json"
        assert not findings_file.exists(), f"{kwargs} must NOT create findings.jsonl"

    with pytest.raises(ValueError, match="禁止"):
        security_service.sentinel_scan(mode="quick", update_baseline=True, bypass_throttle=True)
    with pytest.raises(ValueError, match="禁止"):
        security_service.Sentinel().run_all(update_baseline=True, read_only=True)
    assert not baseline_file.exists()
