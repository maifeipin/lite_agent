"""Background jobs outlive CLI turns, survive disconnects, and escape host job limits."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest import mock

from lite_agent.features.pc_cli.daemon import background_job
from lite_agent.features.pc_cli.daemon._ws_client import StdlibWsClient
from lite_agent.features.pc_cli.daemon.adapters.agy_adapter import AgyCliAdapter
from lite_agent.features.pc_cli.daemon.background_job import _compose_snapshot, _supervise
from lite_agent.features.pc_cli.daemon.config import DaemonConfig
from lite_agent.features.pc_cli.daemon.job_observer import Outbox, _read, publish
from lite_agent.features.pc_cli.daemon.process_tree import build_subprocess_kwargs, kill_process_tree
from lite_agent.features.pc_cli.hub import PcCliHub
from lite_agent.features.pc_cli.observations import observation_snapshot
from lite_agent.features.pc_cli.repository import PcCliRepository
from lite_agent.features.pc_cli.ws_server import PcCliWsServer


def test_observer_survives_turn_timeout_transport_loss_and_hub_restart(tmp_path):
    async def scenario():
        repo_path = str(tmp_path / "hub.db")
        repo = PcCliRepository(repo_path)
        hub = PcCliHub(repo)
        bot = repo.create_bot(name="observer test", node_id="test-node", engine="agy", cwd=str(tmp_path))
        bot_id = bot["bot_id"]
        daemon_token, client_token = "local-test-daemon", "local-test-client"
        server = PcCliWsServer(hub, port=0, daemon_token=daemon_token, client_token=client_token)
        server.start()
        state = tmp_path / "observer.db"
        binding = ("test-node", bot_id, "demo")
        outbox = Outbox(state, binding)
        config = DaemonConfig(
            f"ws://127.0.0.1:{server.bound_port}/ws/pc-cli/daemon",
            daemon_token,
            "test-node",
            "test",
        )
        client_url = f"ws://127.0.0.1:{server.bound_port}/ws/pc-cli/client"
        task_file = tmp_path / "runner.json"

        def record():
            snap = _read(task_file)
            assert snap
            outbox.append(snap)

        runner = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            """import json,sys,time,pathlib
p=pathlib.Path(sys.argv[1])
for status,count in [('running',1), ('running',2), ('completed',3)]:
    t=p.with_suffix('.tmp')
    t.write_text(json.dumps({'title':'demo','status':status,'counts':{'processed':count,'total':3}}), encoding='utf-8')
    for k in range(5):
        try:
            t.replace(p)
            break
        except PermissionError:
            if k == 4:
                raise
            time.sleep(.02 * (k + 1))
    if count==1:
        while not p.with_suffix('.step2').exists():time.sleep(.01)
    if count==2:
        while not p.with_suffix('.step3').exists():time.sleep(.01)
""",
            str(task_file),
        )

        async def wait_for_count(count):
            for _ in range(400):
                snap = _read(task_file)
                if snap.get("counts", {}).get("processed") == count:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(f"worker did not reach {count}")

        client = None
        try:
            await wait_for_count(1)
            turn = repo.create_turn(bot_id=bot_id, prompt="observe")

            class SlowAgy(AgyCliAdapter):
                def build_args(self, **kwargs):
                    return [sys.executable, "-c", "import time; time.sleep(10)"]

            outcome = await SlowAgy(
                env=dict(os.environ),
                prefer_acp=False,
                inactivity_timeout_sec=2,
                turn_timeout_sec=0.15,
            ).run_turn(
                bot_id=bot_id,
                turn_id=turn["turn_id"],
                cwd=str(tmp_path),
                prompt="observe",
                native_session_id=None,
                approval_mode="auto",
                model=None,
                on_event=lambda *_: asyncio.sleep(0),
            )
            assert outcome.status == "failed"
            assert "超时" in outcome.error
            repo.finish_turn(turn["turn_id"], outcome.status, error_message=outcome.error)
            assert runner.returncode is None

            client = await StdlibWsClient.connect(client_url)
            await client.send_json({"type": "auth", "token": client_token})
            assert json.loads(await asyncio.wait_for(client.recv_text(), 2))["type"] == "auth.ok"
            await client.send_json({"type": "subscribe", "bot_id": bot_id})
            assert json.loads(await asyncio.wait_for(client.recv_text(), 2))["type"] == "subscribe.ok"
            record()
            await publish(config, bot_id, "demo", outbox)
            event = json.loads(await asyncio.wait_for(client.recv_text(), 2))["event"]
            assert event["event_type"] == "job_update"
            assert event["payload"]["counts"]["processed"] == 1
            cursor = event["seq_id"]

            await client.close()
            client = None
            server.stop()
            task_file.with_suffix(".step2").touch()
            await wait_for_count(2)
            record()
            try:
                await publish(config, bot_id, "demo", outbox)
            except OSError:
                pass
            else:
                raise AssertionError("publisher reached a stopped Hub")
            assert len(outbox.pending()) == 1
            task_file.with_suffix(".step3").touch()
            await wait_for_count(3)
            record()
            assert await asyncio.wait_for(runner.wait(), 3) == 0

            hub.close()
            repo = PcCliRepository(repo_path)
            hub = PcCliHub(repo)
            server = PcCliWsServer(hub, port=0, daemon_token=daemon_token, client_token=client_token)
            server.start()
            config.hub_ws_url = f"ws://127.0.0.1:{server.bound_port}/ws/pc-cli/daemon"
            outbox.db.close()
            outbox = Outbox(state, binding)
            await publish(config, bot_id, "demo", outbox)
            replay = repo.list_events(bot_id, after_seq=cursor)
            assert [r["payload"]["counts"]["processed"] for r in replay] == [2, 3]
            assert replay[-1]["payload"]["status"] == "completed"

            # Same outbox instance replaying an unacked event_id is deduplicated cleanly.
            outbox.db.execute("UPDATE snapshots SET sent=0 WHERE revision=3")
            outbox.db.commit()
            await publish(config, bot_id, "demo", outbox)
            assert len(repo.list_events(bot_id, after_seq=cursor)) == 2
            assert not outbox.pending()
            assert (
                hub.handle_job_observation(
                    {
                        "node_id": "other-node",
                        "bot_id": bot_id,
                        "job_id": "demo",
                        "revision": 4,
                        "snapshot": {"status": "running"},
                    }
                )
                == "not_owned"
            )
            assert (
                hub.handle_job_observation(
                    {
                        "node_id": "test-node",
                        "bot_id": bot_id,
                        "job_id": "demo",
                        "revision": 4,
                        "snapshot": {"status": "running"},
                    }
                )
                == "already_finished"
            )
        finally:
            if client:
                await client.close()
            if runner.returncode is None:
                runner.terminate()
                await runner.wait()
            outbox.db.close()
            server.stop()
            hub.close()

    asyncio.run(scenario())


def test_generic_non_ocr_job_end_to_end_subtasks_disconnect_and_catchup(tmp_path, monkeypatch):
    """End-to-end non-OCR archive/verify pipeline: subtasks, turn timeout, Hub outage, sequential catch-up."""

    async def scenario():
        repo_path = str(tmp_path / "e2e_hub.db")
        repo = PcCliRepository(repo_path)
        hub = PcCliHub(repo)
        bot = repo.create_bot(name="archive bot", node_id="build-node", engine="agy", cwd=str(tmp_path))
        bot_id = bot["bot_id"]
        server = PcCliWsServer(hub, port=0, daemon_token="d-tok", client_token="c-tok")
        server.start()
        ws_port = server.bound_port

        cfg_path = tmp_path / "daemon.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "hub_ws_url": f"ws://127.0.0.1:{ws_port}/ws/pc-cli/daemon",
                    "daemon_token": "d-tok",
                    "node_id": "build-node",
                    "workspace_roots": [str(tmp_path)],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.delenv("PC_CLI_DAEMON_TOKEN", raising=False)
        monkeypatch.delenv("PC_CLI_HUB_WS_URL", raising=False)
        monkeypatch.delenv("PC_CLI_NODE_ID", raising=False)

        artifact_out = tmp_path / "bundle-manifest.json"
        gate_pack = tmp_path / "allow_pack.flag"
        gate_verify = tmp_path / "allow_verify.flag"
        worker_script = tmp_path / "archive_worker.py"
        worker_script.write_text(
            f"""import json, os, pathlib, time
prog = pathlib.Path(os.environ['PC_CLI_JOB_PROGRESS_PATH'])
out = pathlib.Path({str(artifact_out)!r})
g_pack = pathlib.Path({str(gate_pack)!r})
g_verify = pathlib.Path({str(gate_verify)!r})

def emit(data):
    tmp = prog.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    for k in range(5):
        try:
            tmp.replace(prog)
            break
        except PermissionError:
            time.sleep(0.02 * (k + 1))

emit({{
    'phase': '扫描文件',
    'message': '发现 4 个模块待归档',
    'counts': {{'total': 4, 'processed': 1}},
    'children': [
        {{'id': 'scan', 'title': '目录扫描', 'status': 'completed'}},
        {{'id': 'pack', 'title': '压缩归档', 'status': 'running'}},
        {{'id': 'verify', 'title': '哈希校验', 'status': 'waiting'}},
    ],
}})
while not g_pack.exists():
    time.sleep(0.02)

emit({{
    'phase': '哈希校验',
    'message': '归档完成，正在核对校验和',
    'counts': {{'total': 4, 'processed': 3}},
    'children': [
        {{'id': 'scan', 'title': '目录扫描', 'status': 'completed'}},
        {{'id': 'pack', 'title': '压缩归档', 'status': 'completed'}},
        {{'id': 'verify', 'title': '哈希校验', 'status': 'running'}},
    ],
}})
while not g_verify.exists():
    time.sleep(0.02)

out.write_text(json.dumps({{'files': 4, 'ok': True}}), encoding='utf-8')
emit({{
    'phase': '完成',
    'message': '4 个模块归档与校验全部通过',
    'report': out.name,
    'counts': {{'total': 4, 'processed': 4}},
    'children': [
        {{'id': 'scan', 'title': '目录扫描', 'status': 'completed'}},
        {{'id': 'pack', 'title': '压缩归档', 'status': 'completed'}},
        {{'id': 'verify', 'title': '哈希校验', 'status': 'completed'}},
    ],
}})
""",
            encoding="utf-8",
        )

        job_dir = tmp_path / "archive_job_state"
        try:
            cmd = [
                sys.executable,
                "-m",
                "lite_agent.features.pc_cli.daemon.background_job",
                "start",
                "--config",
                str(cfg_path),
                "--bot",
                bot_id,
                "--job",
                "archive-001",
                "--title",
                "构建产物归档校验",
                "--cwd",
                str(tmp_path),
                "--directory",
                str(job_dir),
                "--interval",
                "2",
                "--",
                sys.executable,
                str(worker_script),
            ]
            launched = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=15)
            assert json.loads(launched.stdout)["job_id"] == "archive-001"
            # Duplicate launch on same state directory is rejected.
            assert subprocess.run(cmd, capture_output=True, timeout=8).returncode != 0

            # Wait until Hub receives the stage-1 progress (processed == 1).
            stage1_seq = 0
            for _ in range(150):
                evs = repo.list_events(bot_id)
                if any(e["payload"].get("counts", {}).get("processed") == 1 for e in evs):
                    stage1_seq = evs[-1]["seq_id"]
                    break
                await asyncio.sleep(0.05)
            assert stage1_seq > 0

            # Simulate Hub outage / mobile disconnect while worker advances through pack & verify to completion.
            server.stop()
            hub.close()

            gate_pack.touch()
            await asyncio.sleep(2.3)  # Allow supervisor to sample stage-2 (processed == 3) while offline.
            gate_verify.touch()

            for _ in range(150):
                if _read(job_dir / "snapshot.json").get("status") == "completed":
                    break
                await asyncio.sleep(0.05)
            assert artifact_out.is_file()

            # Bring Hub back on the SAME port so the detached supervisor's exponential backoff flushes all queued updates.
            repo = PcCliRepository(repo_path)
            hub = PcCliHub(repo)
            server = PcCliWsServer(hub, port=ws_port, daemon_token="d-tok", client_token="c-tok")
            server.start()

            caught_up = []
            for _ in range(200):
                caught_up = repo.list_events(bot_id, after_seq=stage1_seq)
                if caught_up and caught_up[-1]["payload"].get("status") == "completed":
                    break
                await asyncio.sleep(0.05)

            assert caught_up, "Hub did not receive replayed progress after restart"
            processed_seq = [e["payload"]["counts"].get("processed") for e in caught_up if "processed" in e["payload"].get("counts", {})]
            assert 3 in processed_seq and processed_seq[-1] == 4
            final_payload = caught_up[-1]["payload"]
            assert final_payload["status"] == "completed"
            assert final_payload["message"] == "4 个模块归档与校验全部通过"
            assert final_payload["report"] == "bundle-manifest.json"
            assert final_payload["counts"]["exit_code"] == 0
            assert [c["status"] for c in final_payload["children"]] == ["completed", "completed", "completed"]
        finally:
            gate_pack.touch()
            gate_verify.touch()
            server.stop()
            hub.close()

    asyncio.run(scenario())


def test_outbox_state_loss_replays_all_queued_events_without_dropping_or_colliding(tmp_path):
    """Rebuilding local SQLite state preserves ALL queued intermediate events even across revision collisions."""

    async def scenario():
        repo = PcCliRepository(str(tmp_path / "hub.db"))
        hub = PcCliHub(repo)
        bot = repo.create_bot(name="rebase bot", node_id="node-1", engine="agy", cwd=str(tmp_path))
        bot_id = bot["bot_id"]
        server = PcCliWsServer(hub, port=0, daemon_token="tok-d", client_token="tok-c")
        server.start()
        try:
            cfg = DaemonConfig(f"ws://127.0.0.1:{server.bound_port}/ws/pc-cli/daemon", "tok-d", "node-1", "n1")
            box1 = Outbox(tmp_path / "state1.db", ("node-1", bot_id, "job-r"))
            for count in (1, 2, 3, 4, 5):
                box1.append({"title": "r", "status": "running", "counts": {"processed": count}})
            await publish(cfg, bot_id, "job-r", box1)
            box1.db.close()
            assert repo.get_job_revision(bot_id, "job-r") == 5
            cursor = repo.list_events(bot_id)[-1]["seq_id"]

            # Branch A: Rebuilt state db queues 3 events (rev 1..3 <= Hub latest_revision 5). All 3 MUST arrive in order.
            box2 = Outbox(tmp_path / "state2.db", ("node-1", bot_id, "job-r"))
            for count in (10, 20, 30):
                box2.append({"title": "r", "status": "running", "counts": {"processed": count}})
            await publish(cfg, bot_id, "job-r", box2)
            assert not box2.pending()
            box2.db.close()

            evs_a = repo.list_events(bot_id, after_seq=cursor)
            assert [e["payload"]["counts"]["processed"] for e in evs_a] == [10, 20, 30]
            assert repo.get_job_revision(bot_id, "job-r") == 8
            cursor = evs_a[-1]["seq_id"]

            # Branch B: Rebuilt state db queues 10 events (rev 1..10 > Hub latest_revision 8, colliding on 1..8).
            # None of 1..8 may be falsely marked already_seen; all 10 MUST arrive including terminal state.
            box3 = Outbox(tmp_path / "state3.db", ("node-1", bot_id, "job-r"))
            for count in range(101, 110):
                box3.append({"title": "r", "status": "running", "counts": {"processed": count}})
            box3.append({"title": "r", "status": "completed", "counts": {"processed": 110}})
            await publish(cfg, bot_id, "job-r", box3)
            assert not box3.pending()
            box3.db.close()

            evs_b = repo.list_events(bot_id, after_seq=cursor)
            assert [e["payload"]["counts"]["processed"] for e in evs_b] == list(range(101, 111))
            assert evs_b[-1]["payload"]["status"] == "completed"
            assert repo.get_job_revision(bot_id, "job-r") == 18

            # Poison / unauthorized entry is isolated (sent=-1) rather than blocking pending() forever.
            bad_box = Outbox(tmp_path / "bad.db", ("node-1", "missing-bot", "job-x"))
            bad_box.append({"title": "bad", "status": "running"})
            try:
                await publish(cfg, "missing-bot", "job-x", bad_box)
            except ValueError:
                pass
            else:
                raise AssertionError("expected ValueError on not_owned rejection")
            assert not bad_box.pending()
            bad_box.db.close()
        finally:
            server.stop()
            hub.close()

    asyncio.run(scenario())


def test_terminal_delivery_survives_snapshot_and_sqlite_failures_and_untrusted_cwd(tmp_path, monkeypatch):
    """Terminal state is persisted to replayable terminal.json (even without token) and backfilled once storage recovers."""

    async def scenario():
        repo = PcCliRepository(str(tmp_path / "hub.db"))
        hub = PcCliHub(repo)
        bot = repo.create_bot(name="resilient bot", node_id="n-res", engine="agy", cwd=str(tmp_path))
        bot_id = bot["bot_id"]
        server = PcCliWsServer(hub, port=0, daemon_token="tok-d", client_token="tok-c")
        server.start()
        try:
            # Case 1 (exact v4 review reproduction): NO token configured + BOTH SQLite append and snapshot.json replace fail on terminal!
            no_tok_cfg = tmp_path / "no_tok_cfg.json"
            no_tok_cfg.write_text(
                json.dumps({"node_id": "n-res", "workspace_roots": [str(tmp_path)]}),
                encoding="utf-8",
            )
            monkeypatch.delenv("PC_CLI_DAEMON_TOKEN", raising=False)
            monkeypatch.delenv("PC_CLI_HUB_WS_URL", raising=False)
            monkeypatch.delenv("PC_CLI_NODE_ID", raising=False)

            d_notok = tmp_path / "job_notok_fault"
            d_notok.mkdir()
            (d_notok / "spec.json").write_text(
                json.dumps(
                    {
                        "bot": bot_id,
                        "job": "job-notok-recover",
                        "config": str(no_tok_cfg),
                        "cwd": str(tmp_path),
                        "title": "无Token终态持久化与恢复补报",
                        "interval": 2,
                        "command": [sys.executable, "-c", "print('ok-notok')"],
                    }
                ),
                encoding="utf-8",
            )
            orig_append = Outbox.append

            def broken_terminal_append(self, snap, **kwargs):
                if snap.get("status") in ("completed", "failed"):
                    raise sqlite3.OperationalError("database is locked")
                return orig_append(self, snap, **kwargs)

            orig_write_atomic = background_job._write_atomic

            def broken_terminal_replace(path, snap, **kwargs):
                if snap.get("status") in ("completed", "failed"):
                    raise PermissionError("snapshot.json locked")
                return orig_write_atomic(path, snap, **kwargs)

            with (
                mock.patch.object(Outbox, "append", broken_terminal_append),
                mock.patch.object(background_job, "_write_atomic", broken_terminal_replace),
                mock.patch("lite_agent.features.pc_cli.daemon.background_job.time.sleep"),
            ):
                await _supervise(argparse.Namespace(directory=d_notok))

            # Supervisor exited while storage was broken: independent terminal.json MUST exist on disk!
            assert (d_notok / "terminal.json").is_file()
            assert json.loads((d_notok / "terminal.json").read_text(encoding="utf-8"))["snapshot"]["status"] == "completed"

            # Once storage recovers, reopening Outbox reconciles terminal.json into both snapshot.json and pending queue,
            # and publishing delivers the recovered terminal event to Hub!
            recovered_box = Outbox(d_notok / "outbox.sqlite", ("n-res", bot_id, "job-notok-recover"))
            assert _read(d_notok / "snapshot.json").get("status") == "completed"
            queued_statuses = [json.loads(p)["status"] for _, p in recovered_box.pending()]
            assert queued_statuses[-1] == "completed"

            live_cfg = DaemonConfig(
                f"ws://127.0.0.1:{server.bound_port}/ws/pc-cli/daemon", "tok-d", "n-res", "n-res"
            )
            terminal_path = d_notok / "terminal.json"
            original_terminal = terminal_path.read_bytes()
            orig_replace = type(terminal_path).replace

            def block_terminal_replace(source, target):
                if target == terminal_path:
                    raise PermissionError("terminal.json sharing lock")
                return orig_replace(source, target)

            with mock.patch.object(type(terminal_path), "replace", block_terminal_replace):
                await publish(live_cfg, bot_id, "job-notok-recover", recovered_box)
                assert not recovered_box.pending()
                assert terminal_path.read_bytes() == original_terminal
            assert not recovered_box.pending()
            recovered_box.db.close()
            assert json.loads((d_notok / "terminal.json").read_text(encoding="utf-8"))["delivered"] is True
            notok_events = [
                e for e in repo.list_events(bot_id) if e["payload"].get("job_id") == "job-notok-recover"
            ]
            assert notok_events and notok_events[-1]["payload"]["status"] == "completed"

            # Case 2: An unreadable outbox must drain in order once it recovers.
            cfg = tmp_path / "cfg.json"
            cfg.write_text(
                json.dumps(
                    {
                        "hub_ws_url": f"ws://127.0.0.1:{server.bound_port}/ws/pc-cli/daemon",
                        "daemon_token": "tok-d",
                        "node_id": "n-res",
                        "workspace_roots": [str(tmp_path)],
                    }
                ),
                encoding="utf-8",
            )
            d_fail = tmp_path / "job_io_fault"
            d_fail.mkdir()
            (d_fail / "spec.json").write_text(
                json.dumps(
                    {
                        "bot": bot_id,
                        "job": "job-fault",
                        "config": str(cfg),
                        "cwd": str(tmp_path),
                        "title": "终态容错",
                        "interval": 2,
                        "command": [sys.executable, "-c", "print('done')"],
                    }
                ),
                encoding="utf-8",
            )
            orig_pending = Outbox.pending
            blocked_reads = 0

            def temporarily_unreadable(box):
                nonlocal blocked_reads
                if box.path.parent == d_fail and blocked_reads < 2:
                    blocked_reads += 1
                    assert not any(
                        e["payload"].get("job_id") == "job-fault"
                        for e in repo.list_events(bot_id)
                    )
                    raise sqlite3.OperationalError("database is locked")
                return orig_pending(box)

            with (
                mock.patch.object(background_job, "_write_atomic", side_effect=PermissionError("locked")),
                mock.patch.object(Outbox, "append", broken_terminal_append),
                mock.patch.object(Outbox, "pending", temporarily_unreadable),
                mock.patch("lite_agent.features.pc_cli.daemon.background_job.time.sleep"),
            ):
                await asyncio.wait_for(_supervise(argparse.Namespace(directory=d_fail)), timeout=20)

            events = [
                e for e in repo.list_events(bot_id) if e["payload"].get("job_id") == "job-fault"
            ]
            assert blocked_reads == 2
            assert [e["payload"]["status"] for e in events] == ["running", "completed"]

            # Case 3: Untrusted caller working directory contains a trojan `lite_agent` package: supervisor must load trusted repo root.
            evil_cwd = tmp_path / "untrusted_work"
            (evil_cwd / "lite_agent").mkdir(parents=True)
            (evil_cwd / "lite_agent" / "__init__.py").write_text(
                "raise RuntimeError('HIJACKED_UNTRUSTED_PACKAGE')\n", encoding="utf-8"
            )
            safe_state = tmp_path / "safe_job_state"
            launcher_env = dict(os.environ)
            repo_root = str(Path(background_job.__file__).resolve().parents[4])
            launcher_env["PYTHONPATH"] = repo_root
            launcher_env["PYTHONSAFEPATH"] = "1"
            py_flags = ["-P"] if sys.version_info >= (3, 11) else []
            res = subprocess.run(
                [
                    sys.executable,
                    *py_flags,
                    "-m",
                    "lite_agent.features.pc_cli.daemon.background_job",
                    "start",
                    "--config",
                    str(cfg),
                    "--bot",
                    bot_id,
                    "--job",
                    "job-safe-cwd",
                    "--title",
                    "防同名包劫持",
                    "--cwd",
                    str(evil_cwd),
                    "--directory",
                    str(safe_state),
                    "--interval",
                    "2",
                    "--",
                    sys.executable,
                    *(["-P"] if sys.version_info >= (3, 11) else []),
                    "-c",
                    "import pathlib; print('CWD_NAME=' + pathlib.Path.cwd().name)",
                ],
                cwd=str(evil_cwd),
                env=launcher_env,
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            assert json.loads(res.stdout)["job_id"] == "job-safe-cwd"
            for _ in range(120):
                if _read(safe_state / "snapshot.json").get("status") == "completed":
                    break
                await asyncio.sleep(0.05)
            assert _read(safe_state / "snapshot.json").get("status") == "completed"
            assert "CWD_NAME=untrusted_work" in (safe_state / "command.log").read_text(encoding="utf-8")
        finally:
            server.stop()
            hub.close()

    asyncio.run(scenario())


def test_background_job_preserves_failures_caps_counts_and_requires_explicit_roots(tmp_path, monkeypatch):
    monkeypatch.delenv("PC_CLI_WORKSPACE_ROOTS", raising=False)

    def try_start(extra_args):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "lite_agent.features.pc_cli.daemon.background_job",
                "start",
                *extra_args,
                "--bot",
                "b1",
                "--job",
                "j0",
                "--title",
                "guard-check",
                "--cwd",
                str(tmp_path),
                "--directory",
                str(tmp_path / "s0"),
                "--",
                sys.executable,
                "-c",
                "print(1)",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )

    # 1) Missing --config, empty {} config (missing workspace_roots key), empty list [], blank item [""], and nonexistent root MUST all fail closed!
    assert try_start([]).returncode != 0
    for idx, bad_cfg_payload in enumerate(
        [
            {},
            {"node_id": "n1"},
            {"workspace_roots": []},
            {"workspace_roots": ["   "]},
            {"workspace_roots": [str(tmp_path / "does_not_exist")]},
        ]
    ):
        bad_cfg = tmp_path / f"bad_cfg_{idx}.json"
        bad_cfg.write_text(json.dumps(bad_cfg_payload), encoding="utf-8")
        res = try_start(["--config", str(bad_cfg)])
        assert res.returncode != 0, f"expected rejection for {bad_cfg_payload}, got stdout={res.stdout}"
        assert not (tmp_path / "s0" / "spec.json").exists()

    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"workspace_roots": [str(tmp_path)], "node_id": "n1"}), encoding="utf-8")

    d1 = tmp_path / "job_20_counts"
    d1.mkdir()
    (d1 / "spec.json").write_text(
        json.dumps(
            {
                "bot": "b1",
                "job": "j1",
                "config": str(cfg),
                "cwd": str(tmp_path),
                "title": "满额计数与失败保留",
                "interval": 2,
                "command": [
                    sys.executable,
                    "-c",
                    "import os,json,pathlib; pathlib.Path(os.environ['PC_CLI_JOB_PROGRESS_PATH']).write_text("
                    "json.dumps({'status':'failed','message':'3 items corrupted','counts':{f'k{i}':i for i in range(20)}}), encoding='utf-8')",
                ],
            }
        ),
        encoding="utf-8",
    )
    asyncio.run(_supervise(argparse.Namespace(directory=d1)))
    snap1 = _read(d1 / "snapshot.json")
    assert snap1["status"] == "failed"
    assert snap1["message"] == "3 items corrupted"
    assert len(snap1["counts"]) == 20
    assert snap1["counts"]["exit_code"] == 0
    assert "elapsed_seconds" in snap1["counts"]

    downgraded = _compose_snapshot(
        "子任务异常检查",
        {"children": [{"id": "step1", "status": "failed", "message": "disk full"}]},
        "completed",
        "后台命令执行结束",
        started=time.monotonic(),
        return_code=0,
        is_terminal=True,
    )
    assert downgraded["status"] == "completed_with_issues"

    sig_snap = _compose_snapshot(
        "信号终止检查",
        {},
        "failed",
        "后台命令被信号 9 终止",
        started=time.monotonic(),
        return_code=-9,
        is_terminal=True,
    )
    assert sig_snap["status"] == "failed"
    assert sig_snap["counts"]["exit_code"] == 137


def test_windows_kill_on_job_close_escape_and_secret_redaction(tmp_path, monkeypatch):
    redacted = observation_snapshot(
        {
            "title": "redaction",
            "status": "running",
            "message": "auth Bearer eyJhbGciOiJIUzI1NiJ9 dsn postgres://u:p@10.0.0.1/db key sk-abcdef1234567890",
        }
    )
    assert "eyJhbGci" not in redacted["message"]
    assert "postgres://" not in redacted["message"]
    assert "sk-abcdef" not in redacted["message"]

    # Unit assertion on all platforms: if Windows CREATE_BREAKAWAY_FROM_JOB raises PermissionError,
    # _spawn_detached MUST delegate to _spawn_via_wmi_out_of_job (never falling back to in-job Popen) and fail closed on error.
    with (
        mock.patch.object(background_job.os, "name", "nt"),
        mock.patch.object(background_job.subprocess, "DETACHED_PROCESS", 0x8, create=True),
        mock.patch.object(background_job.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True),
        mock.patch.object(background_job.subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000, create=True),
        mock.patch.object(background_job.subprocess, "Popen", side_effect=PermissionError("Access denied")) as popen_mock,
        mock.patch.object(background_job, "_spawn_via_wmi_out_of_job", return_value=42424) as wmi_mock,
    ):
        pid = background_job._spawn_detached(tmp_path / "dummy", None)
        assert pid == 42424
        assert popen_mock.call_count == 1
        assert wmi_mock.call_count == 1

    if os.name != "nt":
        # On POSIX, verify detached session survives kill_process_tree (SIGKILL on process group).
        async def posix_scenario():
            cfg = tmp_path / "cfg.json"
            cfg.write_text(json.dumps({"workspace_roots": [str(tmp_path)], "node_id": "n-pos"}), encoding="utf-8")
            monkeypatch.delenv("PC_CLI_DAEMON_TOKEN", raising=False)
            state_dir = tmp_path / "posix_detached"
            turn_script = tmp_path / "turn_runner.py"
            turn_script.write_text(
                f"""import subprocess, sys, time
cmd = [
    sys.executable, "-m", "lite_agent.features.pc_cli.daemon.background_job", "start",
    "--config", {str(cfg)!r}, "--bot", "b-det", "--job", "j-det", "--title", "POSIX脱离验证",
    "--cwd", {str(tmp_path)!r}, "--directory", {str(state_dir)!r}, "--interval", "2",
    "--", sys.executable, "-c", "import time; time.sleep(0.8); print('survived-posix-kill')",
]
subprocess.run(cmd, check=True, capture_output=True)
print("launched", flush=True)
time.sleep(15)
""",
                encoding="utf-8",
            )
            turn_env = dict(os.environ)
            repo_root = str(Path(background_job.__file__).resolve().parents[4])
            turn_env["PYTHONPATH"] = os.pathsep.join([p for p in (repo_root, turn_env.get("PYTHONPATH", "")) if p])
            kwargs = build_subprocess_kwargs(str(tmp_path), turn_env)
            turn_proc = await asyncio.create_subprocess_exec(sys.executable, str(turn_script), **kwargs)
            assert turn_proc.stdout is not None
            line = await asyncio.wait_for(turn_proc.stdout.readline(), timeout=8)
            assert line.decode("utf-8", "replace").strip() == "launched"
            await kill_process_tree(turn_proc)
            await turn_proc.wait()
            for _ in range(100):
                if _read(state_dir / "snapshot.json").get("status") == "completed":
                    break
                await asyncio.sleep(0.05)
            assert _read(state_dir / "snapshot.json").get("status") == "completed"

        asyncio.run(posix_scenario())
        return

    # Real Windows kernel test: assign launcher to a strict Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    # and NO JOB_OBJECT_LIMIT_BREAKAWAY_OK, then close the Job handle immediately after launch!
    import ctypes
    import ctypes.wintypes as wt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("r1", ctypes.c_ulonglong), ("w1", ctypes.c_ulonglong), ("o1", ctypes.c_ulonglong),
            ("r2", ctypes.c_ulonglong), ("w2", ctypes.c_ulonglong), ("o2", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    cfg = tmp_path / "win_cfg.json"
    cfg.write_text(json.dumps({"workspace_roots": [str(tmp_path)], "node_id": "n-win"}), encoding="utf-8")
    monkeypatch.delenv("PC_CLI_DAEMON_TOKEN", raising=False)
    state_dir = tmp_path / "win_job_escaped"
    host_runner = tmp_path / "host_in_strict_job.py"
    host_runner.write_text(
        f"""import subprocess, sys
sys.stdin.readline()
cmd = [
    sys.executable, "-m", "lite_agent.features.pc_cli.daemon.background_job", "start",
    "--config", {str(cfg)!r}, "--bot", "b-win", "--job", "j-win", "--title", "JobObject逃逸实测",
    "--cwd", {str(tmp_path)!r}, "--directory", {str(state_dir)!r}, "--interval", "2",
    "--", sys.executable, "-c", "import time; time.sleep(1.0); print('escaped-kill-on-job-close')",
]
res = subprocess.run(cmd, capture_output=True, text=True, check=True)
print(res.stdout.strip(), flush=True)
""",
        encoding="utf-8",
    )

    hJob = kernel32.CreateJobObjectW(None, None)
    assert hJob
    try:
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        assert kernel32.SetInformationJobObject(
            hJob, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        )
        host_env = dict(os.environ)
        repo_root = str(Path(background_job.__file__).resolve().parents[4])
        host_env["PYTHONPATH"] = os.pathsep.join([p for p in (repo_root, host_env.get("PYTHONPATH", "")) if p])
        proc = subprocess.Popen(
            [sys.executable, str(host_runner)],
            env=host_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert kernel32.AssignProcessToJobObject(hJob, int(proc._handle))
        out, err = proc.communicate("go\n", timeout=20)
        assert proc.returncode == 0, f"launcher failed inside strict Job Object: {err}"
        assert json.loads(out.strip())["job_id"] == "j-win"
    finally:
        # Closing hJob immediately kills every process still inside hJob!
        kernel32.CloseHandle(hJob)
        hJob = None

    snap = {}
    for _ in range(120):
        snap = _read(state_dir / "snapshot.json")
        if snap.get("status") == "completed":
            break
        time.sleep(0.05)
    assert snap.get("status") == "completed"
    assert "escaped-kill-on-job-close" in (state_dir / "command.log").read_text(encoding="utf-8")
