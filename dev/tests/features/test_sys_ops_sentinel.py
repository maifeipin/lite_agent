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
