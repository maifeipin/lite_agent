"""Publish a read-only snapshot of an existing background job to a Bot session.

Run this as a separate process with its own durable state file. It never starts,
stops, or writes to the observed job.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from lite_agent.features.pc_cli.daemon._ws_client import StdlibWsClient
from lite_agent.features.pc_cli.daemon.config import DaemonConfig, load_daemon_config
from lite_agent.features.pc_cli.observations import (
    TERMINAL_JOB_STATES,
    observation_key,
    observation_snapshot,
)


def _read(path: Path) -> dict:
    for attempt in range(3):
        try:
            if not path.exists() or path.stat().st_size > 128 * 1024:
                return {}
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (PermissionError, ValueError):
            if attempt < 2:
                time.sleep(0.02)
                continue
            return {}
        except OSError:
            return {}
    return {}


def _write_atomic(path: Path, snapshot: dict, *, retries: int = 5) -> None:
    encoded = json.dumps(observation_snapshot(snapshot), ensure_ascii=False)
    pending = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    attempts = max(1, int(retries))
    try:
        pending.write_text(encoded, encoding="utf-8")
        for attempt in range(attempts):
            try:
                pending.replace(path)
                return
            except PermissionError:
                if attempt == attempts - 1:
                    raise
                time.sleep(0.025 * (attempt + 1))
    finally:
        if pending.exists():
            try:
                pending.unlink()
            except OSError:
                pass


def _write_terminal_record(
    path: Path,
    *,
    binding: tuple[str, str, str],
    event_id: str,
    snapshot: dict,
    delivered: bool = False,
) -> None:
    """Persist an independent replayable terminal record without contending on snapshot.json."""
    record = {
        "node": observation_key(binding[0]),
        "bot": observation_key(binding[1]),
        "job": observation_key(binding[2]),
        "event_id": observation_key(event_id),
        "delivered": bool(delivered),
        "snapshot": observation_snapshot(snapshot),
    }
    raw = json.dumps(record, ensure_ascii=False).encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _read_terminal_record(path: Path) -> dict:
    raw = _read(path)
    if not raw:
        return {}
    try:
        snap = observation_snapshot(raw.get("snapshot"))
        if snap["status"] not in TERMINAL_JOB_STATES:
            return {}
        return {
            "node": observation_key(raw.get("node")),
            "bot": observation_key(raw.get("bot")),
            "job": observation_key(raw.get("job")),
            "event_id": observation_key(raw.get("event_id")),
            "delivered": bool(raw.get("delivered")),
            "snapshot": snap,
        }
    except (TypeError, ValueError):
        return {}


class Outbox:
    def __init__(self, path: Path, binding: tuple[str, str, str]):
        self.path = Path(path)
        self.binding = binding
        self.db = sqlite3.connect(self.path, timeout=10.0)
        self.db.execute("PRAGMA busy_timeout=5000")
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY CHECK(id=1), node TEXT, bot TEXT, job TEXT)"
            )
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS snapshots(
                    revision INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL,
                    sent INTEGER NOT NULL DEFAULT 0)"""
            )
            cols = {row[1] for row in self.db.execute("PRAGMA table_info(snapshots)").fetchall()}
            if "event_id" not in cols:
                self.db.execute("ALTER TABLE snapshots ADD COLUMN event_id TEXT NOT NULL DEFAULT ''")
            missing = self.db.execute("SELECT revision FROM snapshots WHERE event_id=''").fetchall()
            for (rev,) in missing:
                self.db.execute("UPDATE snapshots SET event_id=? WHERE revision=?", (uuid.uuid4().hex, rev))
            self.db.execute("INSERT OR IGNORE INTO binding VALUES(1,?,?,?)", binding)
            owner = self.db.execute("SELECT node,bot,job FROM binding WHERE id=1").fetchone()
            if owner != binding:
                self.db.close()
                raise ValueError("observer state belongs to a different job")
        self.reconcile_terminal()

    def append(self, snapshot: dict, *, event_id: str = "") -> None:
        payload = json.dumps(observation_snapshot(snapshot), ensure_ascii=False, sort_keys=True)
        eid = observation_key(event_id) if event_id else uuid.uuid4().hex
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if event_id:
                dup = self.db.execute("SELECT 1 FROM snapshots WHERE event_id=?", (eid,)).fetchone()
                if dup is not None:
                    return
            last = self.db.execute("SELECT payload FROM snapshots ORDER BY revision DESC LIMIT 1").fetchone()
            if last is None or last[0] != payload:
                self.db.execute(
                    "INSERT INTO snapshots(event_id, payload) VALUES (?, ?)",
                    (eid, payload),
                )

    def reconcile_terminal(self, terminal_path: Path | None = None, snapshot_path: Path | None = None) -> bool:
        """Backfill a durable terminal.json into SQLite outbox and snapshot.json once storage recovers."""
        t_path = terminal_path or (self.path.parent / "terminal.json")
        s_path = snapshot_path or (self.path.parent / "snapshot.json")
        rec = _read_terminal_record(t_path)
        if not rec or (rec["node"], rec["bot"], rec["job"]) != self.binding:
            return False
        snap = rec["snapshot"]
        eid = rec["event_id"]
        recovered = False
        if not rec["delivered"]:
            try:
                payload = json.dumps(snap, ensure_ascii=False, sort_keys=True)
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    existing = self.db.execute(
                        "SELECT revision, sent FROM snapshots WHERE event_id=?", (eid,)
                    ).fetchone()
                    if existing is None:
                        last = self.db.execute(
                            "SELECT payload FROM snapshots ORDER BY revision DESC LIMIT 1"
                        ).fetchone()
                        last_status = json.loads(last[0]).get("status") if last else None
                        if last_status not in TERMINAL_JOB_STATES:
                            self.db.execute(
                                "INSERT INTO snapshots(event_id, payload, sent) VALUES (?, ?, 0)",
                                (eid, payload),
                            )
                            recovered = True
                if existing is not None and existing[1] == 1:
                    self._mark_terminal_delivered_if_matching(existing[0])
            except (OSError, sqlite3.Error):
                pass
        cur_snap = _read(s_path)
        if s_path.parent.is_dir() and cur_snap.get("status") not in TERMINAL_JOB_STATES:
            try:
                _write_atomic(s_path, snap, retries=3)
            except OSError:
                pass
        return recovered

    def _mark_terminal_delivered_if_matching(self, revision: int) -> None:
        t_path = self.path.parent / "terminal.json"
        if not t_path.is_file():
            return
        row = self.db.execute("SELECT event_id FROM snapshots WHERE revision=?", (revision,)).fetchone()
        if not row:
            return
        rec = _read_terminal_record(t_path)
        if rec and rec["event_id"] == row[0] and not rec["delivered"]:
            try:
                _write_terminal_record(
                    t_path,
                    binding=self.binding,
                    event_id=rec["event_id"],
                    snapshot=rec["snapshot"],
                    delivered=True,
                )
            except OSError:
                pass

    def pending(self) -> list[tuple[int, str]]:
        self.reconcile_terminal()
        return self.db.execute(
            "SELECT revision,payload FROM snapshots WHERE sent=0 ORDER BY revision LIMIT 50"
        ).fetchall()

    def pending_entries(self) -> list[tuple[int, str, str]]:
        self.reconcile_terminal()
        rows = self.db.execute(
            "SELECT revision,event_id,payload FROM snapshots WHERE sent=0 ORDER BY revision LIMIT 50"
        ).fetchall()
        result: list[tuple[int, str, str]] = []
        for rev, eid, payload in rows:
            if not eid:
                eid = uuid.uuid4().hex
                with self.db:
                    self.db.execute("UPDATE snapshots SET event_id=? WHERE revision=?", (eid, rev))
            result.append((int(rev), str(eid), str(payload)))
        return result

    def acknowledge(self, revision: int) -> None:
        with self.db:
            self.db.execute("UPDATE snapshots SET sent=1 WHERE revision=?", (revision,))
        self._mark_terminal_delivered_if_matching(revision)

    def reject(self, revision: int) -> None:
        with self.db:
            self.db.execute("UPDATE snapshots SET sent=-1 WHERE revision=?", (revision,))

    def rebase_pending(self, remote_revision: int) -> None:
        """Shift all unsent snapshots above Hub's latest_revision without dropping any item."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            unsent = self.db.execute(
                "SELECT event_id, payload FROM snapshots WHERE sent=0 ORDER BY revision ASC"
            ).fetchall()
            if not unsent:
                return
            self.db.execute("DELETE FROM snapshots WHERE sent=0")
            max_kept_row = self.db.execute("SELECT COALESCE(MAX(revision), 0) FROM snapshots").fetchone()
            base = max(int(remote_revision), int(max_kept_row[0]) if max_kept_row else 0)
            for offset, (eid, payload) in enumerate(unsent, start=1):
                self.db.execute(
                    "INSERT INTO snapshots(revision, event_id, payload, sent) VALUES (?, ?, ?, 0)",
                    (base + offset, eid or uuid.uuid4().hex, payload),
                )


async def publish(config: DaemonConfig, bot_id: str, job_id: str, outbox: Outbox) -> None:
    ws = await StdlibWsClient.connect(
        config.hub_ws_url, headers={"Authorization": f"Bearer {config.daemon_token}"}
    )
    try:
        rebase_count = 0
        while True:
            batch = outbox.pending_entries()
            if not batch:
                return
            rebased_this_round = False
            for revision, event_id, payload in batch:
                await asyncio.wait_for(
                    ws.send_json(
                        {
                            "type": "job.observe",
                            "node_id": config.node_id,
                            "bot_id": bot_id,
                            "job_id": job_id,
                            "revision": revision,
                            "event_id": event_id,
                            "snapshot": json.loads(payload),
                        }
                    ),
                    timeout=10,
                )
                raw = await asyncio.wait_for(ws.recv_text(), timeout=10)
                ack = json.loads(raw or "{}")
                if ack.get("type") != "job.ack" or ack.get("revision") != revision:
                    raise ConnectionError("job observation not acknowledged")
                outcome = ack.get("outcome")
                if outcome == "rebase_required":
                    latest_rev = ack.get("latest_revision")
                    if rebase_count >= 2 or not isinstance(latest_rev, int) or latest_rev < 1:
                        raise ConnectionError("unable to rebase job observation sequence")
                    outbox.rebase_pending(latest_rev)
                    rebase_count += 1
                    rebased_this_round = True
                    break
                if outcome in {"stored", "already_seen", "already_finished"}:
                    outbox.acknowledge(revision)
                    continue
                if outcome in {"not_owned", "invalid"}:
                    outbox.reject(revision)
                raise ValueError(f"job observation rejected: {outcome}")
            if not rebased_this_round and len(batch) < 50:
                return
    finally:
        await ws.close()


async def observe(args: argparse.Namespace) -> None:
    config_path = ""
    if args.config:
        resolved_cfg = Path(args.config).resolve()
        if not resolved_cfg.is_file():
            raise SystemExit("PC CLI daemon config file does not exist")
        config_path = str(resolved_cfg)
    config = load_daemon_config(config_path)
    if not config.daemon_token:
        raise SystemExit("PC CLI daemon token is not configured")
    bot = observation_key(args.bot)
    job = observation_key(args.job)
    state = args.state.resolve()
    state.parent.mkdir(parents=True, exist_ok=True)
    outbox = Outbox(state, (config.node_id, bot, job))
    sibling_terminal = args.snapshot.resolve().parent / "terminal.json"
    try:
        while True:
            try:
                snapshot = _read(args.snapshot)
                if snapshot.get("status") not in TERMINAL_JOB_STATES and sibling_terminal.is_file():
                    term_rec = _read_terminal_record(sibling_terminal)
                    if term_rec and (term_rec["node"], term_rec["bot"], term_rec["job"]) == outbox.binding:
                        outbox.append(term_rec["snapshot"], event_id=term_rec["event_id"])
                        snapshot = term_rec["snapshot"]
                if snapshot:
                    outbox.append(snapshot)
                if outbox.pending():
                    await publish(config, bot, job, outbox)
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                ConnectionError,
                asyncio.TimeoutError,
                sqlite3.OperationalError,
            ) as error:
                print(f"observation pending ({type(error).__name__})", flush=True)
            await asyncio.sleep(args.interval)
    finally:
        outbox.db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="")
    parser.add_argument("--bot", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--interval", type=float, default=15)
    args = parser.parse_args()
    if not 2 <= args.interval <= 300:
        parser.error("--interval must be between 2 and 300 seconds")
    asyncio.run(observe(args))


if __name__ == "__main__":
    main()
