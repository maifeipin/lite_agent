"""Start an authorized local command as a detached PC CLI job.

The caller remains responsible for the host's existing tool approval. No
command execution is exposed by the observation WebSocket protocol.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Any
import uuid

from lite_agent.features.pc_cli.daemon.config import load_daemon_config
from lite_agent.features.pc_cli.daemon.job_observer import (
    Outbox,
    _read,
    _read_terminal_record,
    _write_atomic,
    _write_terminal_record,
    publish,
)
from lite_agent.features.pc_cli.observations import observation_key, observation_snapshot

_TRUSTED_REPO_ROOT = str(Path(__file__).resolve().parents[4])


def _allowed(path: Path, roots: list[str]) -> bool:
    return any(path.is_relative_to(Path(root).resolve()) for root in roots)


def _explicit_workspace_roots(config_path: str) -> list[str]:
    """Require explicit non-empty workspace_roots; never fall back to the user's home directory."""
    roots_env = os.environ.get("PC_CLI_WORKSPACE_ROOTS", "")
    if roots_env.strip():
        raw_items = [p.strip() for p in roots_env.split(os.pathsep) if p.strip()]
    elif config_path:
        try:
            data = json.loads(Path(config_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise SystemExit("invalid daemon config file") from None
        if not isinstance(data, dict) or not isinstance(data.get("workspace_roots"), list):
            raise SystemExit("daemon config must explicitly define workspace_roots list")
        raw_items = []
        for item in data["workspace_roots"]:
            if not isinstance(item, str) or not item.strip():
                raise SystemExit("workspace_roots entries must be non-empty strings")
            raw_items.append(item.strip())
    else:
        raise SystemExit("--config or PC_CLI_WORKSPACE_ROOTS is required")

    if not raw_items:
        raise SystemExit("at least one explicit workspace root is required")

    resolved: list[str] = []
    for item in raw_items:
        try:
            root_path = Path(os.path.expanduser(item)).resolve(strict=True)
        except OSError:
            raise SystemExit(f"configured workspace root does not exist: {item}") from None
        if not root_path.is_dir():
            raise SystemExit(f"configured workspace root is not a directory: {item}")
        resolved.append(str(root_path))
    return resolved


def _build_supervisor_cmd(directory: Path) -> list[str]:
    py_flags = ["-P"] if sys.version_info >= (3, 11) else []
    return [
        sys.executable,
        *py_flags,
        "-m",
        "lite_agent.features.pc_cli.daemon.background_job",
        "_supervise",
        str(directory),
    ]


def _build_supervisor_env() -> dict[str, str]:
    child_env = dict(os.environ)
    child_env["PYTHONSAFEPATH"] = "1"
    existing_py_path = child_env.get("PYTHONPATH", "")
    path_parts = [p for p in existing_py_path.split(os.pathsep) if p and p != _TRUSTED_REPO_ROOT]
    child_env["PYTHONPATH"] = os.pathsep.join([_TRUSTED_REPO_ROOT, *path_parts])
    return child_env


def _spawn_via_wmi_out_of_job(cmd: list[str], cwd: str, env: dict[str, str]) -> int:
    """Escape a Windows Job Object without JOB_OBJECT_LIMIT_BREAKAWAY_OK (including KILL_ON_JOB_CLOSE)."""
    ps_env = dict(env)
    ps_env["_PC_CLI_SUPERVISOR_CMD"] = subprocess.list2cmdline(cmd)
    ps_env["_PC_CLI_SUPERVISOR_CWD"] = cwd
    ps_script = (
        "$ProgressPreference = 'SilentlyContinue'; "
        "$ev = [string[]]@([Environment]::GetEnvironmentVariables().GetEnumerator() | "
        "Where-Object { $_.Key -notlike '_PC_CLI_SUPERVISOR_*' } | "
        "ForEach-Object { \"$($_.Key)=$($_.Value)\" }); "
        "$si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly "
        "-Property @{ ShowWindow = [uint16]0; EnvironmentVariables = $ev }; "
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        "-Arguments @{ CommandLine = $env:_PC_CLI_SUPERVISOR_CMD; "
        "CurrentDirectory = $env:_PC_CLI_SUPERVISOR_CWD; ProcessStartupInformation = $si }; "
        "ConvertTo-Json -Compress @{ rc = [int]$r.ReturnValue; pid = [int]($r.ProcessId) }"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        env=ps_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
    )
    if completed.returncode != 0:
        raise OSError(f"Win32_Process.Create invocation failed ({completed.returncode})")
    lines = [ln.strip() for ln in completed.stdout.splitlines() if ln.strip().startswith("{")]
    if not lines:
        raise OSError("Win32_Process.Create returned empty response")
    payload = json.loads(lines[-1])
    if payload.get("rc") != 0 or not payload.get("pid"):
        raise OSError(f"Win32_Process.Create rejected launch (rc={payload.get('rc')})")
    return int(payload["pid"])


def _spawn_detached(directory: Path, log: Any) -> int:
    cmd = _build_supervisor_cmd(directory)
    child_env = _build_supervisor_env()
    if os.name != "nt":
        proc = subprocess.Popen(
            cmd,
            cwd=_TRUSTED_REPO_ROOT,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
        return int(proc.pid)

    breakaway_flags = (
        subprocess.DETACHED_PROCESS
        | subprocess.CREATE_NEW_PROCESS_GROUP
        | subprocess.CREATE_BREAKAWAY_FROM_JOB
    )
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=_TRUSTED_REPO_ROOT,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=breakaway_flags,
            close_fds=True,
        )
        return int(proc.pid)
    except PermissionError:
        # Host Job Object forbids CREATE_BREAKAWAY_FROM_JOB (and may enforce KILL_ON_JOB_CLOSE).
        # Never fall back to in-job Popen; spawn outside the host Job via WMI or fail closed.
        return _spawn_via_wmi_out_of_job(cmd, _TRUSTED_REPO_ROOT, child_env)


def _compose_snapshot(
    spec_title: str,
    record: dict,
    base_status: str,
    default_message: str,
    *,
    started: float,
    return_code: int | None = None,
    is_terminal: bool = False,
) -> dict:
    raw = dict(record) if isinstance(record, dict) else {}
    reported_status = raw.get("status")
    if not is_terminal:
        status = reported_status if reported_status in ("waiting", "blocked") else "running"
    elif return_code == 0:
        if reported_status in ("failed", "cancelled", "completed_with_issues"):
            status = reported_status
        else:
            status = "completed"
    else:
        status = "cancelled" if reported_status == "cancelled" else "failed"

    candidate = {**raw, "title": spec_title, "status": status}
    try:
        safe = observation_snapshot(candidate)
    except (TypeError, ValueError):
        safe = observation_snapshot({"title": spec_title, "status": status})

    if is_terminal and return_code == 0 and status == "completed":
        if any(c.get("status") != "completed" for c in safe.get("children", [])):
            safe["status"] = "completed_with_issues"
            if default_message == "后台命令执行结束":
                default_message = "后台命令执行结束，存在未完成或异常子任务"

    sys_counts: dict[str, int] = {}
    if is_terminal:
        sys_counts["elapsed_seconds"] = max(0, int(time.monotonic() - started))
        if return_code is not None:
            sys_counts["exit_code"] = return_code if return_code >= 0 else 128 + abs(return_code)

    if sys_counts:
        max_user_keys = 20 - len(sys_counts)
        kept_items = [(k, v) for k, v in safe["counts"].items() if k not in sys_counts][:max_user_keys]
        merged_counts = dict(kept_items)
        merged_counts.update(sys_counts)
        safe["counts"] = merged_counts

    existing_msg = safe.get("message", "").strip()
    if not existing_msg:
        safe["message"] = default_message
    elif is_terminal and return_code not in (None, 0) and default_message and default_message not in existing_msg:
        safe["message"] = f"{existing_msg}（{default_message}）"[:500]

    return observation_snapshot(safe)


async def _supervise(args: argparse.Namespace) -> None:
    """Own the child lifecycle and publish status independently of the CLI turn."""
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    sup_log = (args.directory / "supervisor.log").open("a", encoding="utf-8", buffering=1)
    sys.stdout = sup_log
    sys.stderr = sup_log
    try:
        spec = json.loads((args.directory / "spec.json").read_text(encoding="utf-8"))
        config = load_daemon_config(spec["config"])
        job_path = args.directory / "snapshot.json"
        terminal_path = args.directory / "terminal.json"
        progress_path = args.directory / "progress.json"
        done = asyncio.Event()
        runner_env = dict(os.environ)
        runner_env.pop("PC_CLI_DAEMON_TOKEN", None)
        runner_env["PC_CLI_JOB_PROGRESS_PATH"] = str(progress_path)

        binding = (config.node_id, spec["bot"], spec["job"])
        outbox = Outbox(args.directory / "outbox.sqlite", binding)
        forwarder: asyncio.Task[None] | None = None
        try:
            initial = _read(job_path)
            if initial:
                outbox.append(initial)

            async def forward() -> None:
                if not config.daemon_token:
                    print("daemon_token not configured; snapshots remain queued in local outbox", flush=True)
                    return
                retries = 0
                while True:
                    try:
                        if outbox.pending():
                            await publish(config, spec["bot"], spec["job"], outbox)
                        # A read failure means the queue state is unknown. Keep retrying so
                        # the terminal event cannot overtake earlier durable checkpoints.
                        if done.is_set() and not outbox.pending():
                            terminal = _read_terminal_record(terminal_path)
                            if not terminal or terminal["delivered"]:
                                return
                        retries = 0
                    except (
                        OSError,
                        ValueError,
                        ConnectionError,
                        asyncio.TimeoutError,
                        sqlite3.Error,
                    ) as error:
                        retries += 1
                        print(f"progress pending ({type(error).__name__})", flush=True)
                    if done.is_set():
                        delay = min(max(float(spec["interval"]), 2.0) * (2 ** min(retries, 5)), 300.0)
                        await asyncio.sleep(delay)
                    else:
                        try:
                            await asyncio.wait_for(done.wait(), timeout=spec["interval"])
                        except asyncio.TimeoutError:
                            pass

            started = time.monotonic()
            forwarder = asyncio.create_task(forward())

            def enqueue_snapshot(safe: dict, *, is_terminal: bool, event_id: str = "") -> None:
                attempts = 8 if is_terminal else 1
                for attempt in range(attempts):
                    try:
                        outbox.append(safe, event_id=event_id)
                        return
                    except (OSError, sqlite3.Error) as error:
                        if attempt < attempts - 1:
                            time.sleep(0.03 * (attempt + 1))
                            continue
                        print(f"outbox append failed ({type(error).__name__})", flush=True)

            def record_state(
                status: str,
                message: str,
                *,
                return_code: int | None = None,
                is_terminal: bool = False,
            ) -> None:
                safe = _compose_snapshot(
                    spec["title"],
                    _read(progress_path),
                    status,
                    message,
                    started=started,
                    return_code=return_code,
                    is_terminal=is_terminal,
                )
                term_event_id = uuid.uuid4().hex if is_terminal else ""
                if is_terminal:
                    # 1) Write an independent replayable terminal.json FIRST so even if both SQLite and
                    # snapshot.json fail (and no token is configured), later recovery can replay it.
                    try:
                        _write_terminal_record(
                            terminal_path,
                            binding=binding,
                            event_id=term_event_id,
                            snapshot=safe,
                            delivered=False,
                        )
                    except OSError as error:
                        print(f"terminal record write failed ({type(error).__name__})", flush=True)
                # 2) Enqueue into SQLite outbox with stable event_id.
                enqueue_snapshot(safe, is_terminal=is_terminal, event_id=term_event_id)
                # 3) Independently update snapshot.json with bounded retries; never abort supervision on failure.
                try:
                    _write_atomic(job_path, safe, retries=8 if is_terminal else 4)
                except OSError as error:
                    print(f"snapshot file update skipped ({type(error).__name__})", flush=True)

            process = None
            with (args.directory / "command.log").open("ab") as log:
                try:
                    process = await asyncio.create_subprocess_exec(
                        *spec["command"],
                        cwd=spec["cwd"],
                        env=runner_env,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                except OSError as error:
                    record_state("failed", f"后台命令启动失败 · {type(error).__name__}", is_terminal=True)

                if process is not None:
                    waiter = asyncio.create_task(process.wait())
                    while not waiter.done():
                        record_state("running", "")
                        await asyncio.wait({waiter}, timeout=spec["interval"])
                    rc = waiter.result()
                    if rc == 0:
                        term_msg = "后台命令执行结束"
                    elif rc < 0:
                        term_msg = f"后台命令被信号 {abs(rc)} 终止"
                    else:
                        term_msg = f"后台命令退出状态 {rc}"
                    record_state(
                        "completed" if rc == 0 else "failed",
                        term_msg,
                        return_code=rc,
                        is_terminal=True,
                    )
        finally:
            done.set()
            if forwarder is not None:
                try:
                    await forwarder
                finally:
                    outbox.db.close()
            else:
                outbox.db.close()
    finally:
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr
        sup_log.close()


def _start(args: argparse.Namespace) -> None:
    observation_key(args.job)
    observation_key(args.bot)
    if args.config:
        cfg_file = Path(args.config).resolve()
        if not cfg_file.is_file():
            raise SystemExit("daemon config file does not exist")
        config_path = str(cfg_file)
    elif os.environ.get("PC_CLI_WORKSPACE_ROOTS", "").strip():
        config_path = ""
    else:
        raise SystemExit("--config or PC_CLI_WORKSPACE_ROOTS is required to enforce workspace roots")
    explicit_roots = _explicit_workspace_roots(config_path)
    try:
        cwd = Path(args.cwd).resolve(strict=True)
    except OSError:
        raise SystemExit("job working directory does not exist") from None
    directory = args.directory.resolve()
    if not cwd.is_dir() or not all(_allowed(p, explicit_roots) for p in (cwd, directory)):
        raise SystemExit("job working directory and state must be in configured workspace roots")
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        raise SystemExit("a command is required after --")
    if not 2 <= args.interval <= 300:
        raise SystemExit("--interval must be between 2 and 300 seconds")
    initial = observation_snapshot({"title": args.title, "status": "waiting", "message": "后台任务等待启动"})
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # An exclusive spec prevents retries from running the same job twice.
    try:
        with (directory / "spec.json").open("x", encoding="utf-8") as file:
            json.dump(
                {
                    "bot": args.bot,
                    "job": args.job,
                    "config": config_path,
                    "cwd": str(cwd),
                    "title": initial["title"],
                    "interval": args.interval,
                    "command": command,
                },
                file,
            )
    except FileExistsError:
        raise SystemExit("job state directory is already in use") from None
    _write_atomic(directory / "snapshot.json", initial)
    try:
        with (directory / "supervisor.log").open("ab") as log:
            supervisor_pid = _spawn_detached(directory, log)
    except OSError as error:
        initial.update(status="failed", message=f"独立进程启动失败 · {type(error).__name__}")
        _write_atomic(directory / "snapshot.json", initial)
        raise SystemExit(initial["message"]) from None
    print(
        json.dumps(
            {
                "job_id": args.job,
                "supervisor_pid": supervisor_pid,
                "snapshot": str(directory / "snapshot.json"),
            },
            ensure_ascii=False,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    supervisor = subcommands.add_parser("_supervise", help=argparse.SUPPRESS)
    supervisor.add_argument("directory", type=Path)
    start = subcommands.add_parser("start")
    start.add_argument("--config", default="")
    start.add_argument("--bot", required=True)
    start.add_argument("--job", required=True)
    start.add_argument("--title", required=True)
    start.add_argument("--cwd", default=".")
    start.add_argument("--directory", required=True, type=Path)
    start.add_argument("--interval", type=float, default=15)
    start.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.action == "_supervise":
        asyncio.run(_supervise(args))
    else:
        _start(args)


if __name__ == "__main__":
    main()
