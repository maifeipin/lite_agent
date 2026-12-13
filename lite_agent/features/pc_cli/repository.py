"""
PC CLI SQLite 持久化仓储 (features.pc_cli.repository).
管理 pc_nodes、cli_bots、cli_turns、cli_events（带单调递增 seq_id 供断线续传）与 cli_approvals。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from typing import Any, Dict, List, Optional, Tuple

from lite_agent.features.pc_cli.observations import TERMINAL_JOB_STATES
from lite_agent.features.pc_cli.contracts import (
    ApprovalDecision,
    ApprovalType,
    BotStatus,
    NodeStatus,
    TurnStatus,
    now_ms,
)


def _make_session_title(prompt: str, max_len: int = 80) -> str:
    text = " ".join(str(prompt or "").split()).strip()
    if not text:
        return "新会话"
    return text[:max_len]


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pc_nodes (
    node_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'unknown',
    engines_json TEXT NOT NULL DEFAULT '[]',
    engine_models_json TEXT NOT NULL DEFAULT '{}',
    workspace_roots_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'offline',
    last_seen_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cli_bots (
    bot_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    node_id TEXT NOT NULL,
    engine TEXT NOT NULL,
    cwd TEXT NOT NULL,
    approval_mode TEXT NOT NULL DEFAULT 'auto',
    execution_mode TEXT NOT NULL DEFAULT 'agent',
    reasoning_effort TEXT NOT NULL DEFAULT '',
    model TEXT,
    system_prompt TEXT NOT NULL DEFAULT '',
    native_session_id TEXT,
    active_session_id TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    last_summary TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cli_bots_node_bot ON cli_bots(node_id, bot_id);

CREATE TABLE IF NOT EXISTS cli_sessions (
    session_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    native_session_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    read_only INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cli_sessions_bot_updated ON cli_sessions(bot_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_cli_sessions_bot_native ON cli_sessions(bot_id, native_session_id);

CREATE TABLE IF NOT EXISTS cli_turns (
    turn_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    session_id TEXT,
    prompt TEXT NOT NULL,
    input_source TEXT NOT NULL DEFAULT 'text',
    status TEXT NOT NULL DEFAULT 'queued',
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_cli_turns_bot_status ON cli_turns(bot_id, status);

CREATE TABLE IF NOT EXISTS cli_events (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cli_events_bot_seq ON cli_events(bot_id, seq_id);

CREATE TABLE IF NOT EXISTS cli_job_observations (
    bot_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL,
    PRIMARY KEY (bot_id, job_id)
);

CREATE TABLE IF NOT EXISTS cli_job_observation_events (
    bot_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    PRIMARY KEY (bot_id, job_id, event_id)
);

CREATE TABLE IF NOT EXISTS cli_approvals (
    approval_id TEXT PRIMARY KEY,
    approval_type TEXT NOT NULL DEFAULT 'cli_tool',
    requested_by TEXT NOT NULL DEFAULT 'daemon',
    bot_id TEXT NOT NULL,
    turn_id TEXT,
    tool_name TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    raw_request_json TEXT NOT NULL DEFAULT '{}',
    decision TEXT NOT NULL DEFAULT 'pending',
    input_source TEXT NOT NULL DEFAULT 'button',
    created_at INTEGER NOT NULL,
    decided_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_cli_approvals_pending ON cli_approvals(decision, bot_id);

CREATE TABLE IF NOT EXISTS cli_manager_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_name TEXT NOT NULL,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cli_manager_usage_created ON cli_manager_usage(created_at);
"""


class PcCliRepository:
    """线程安全的 SQLite 仓储封装。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            try:
                # 在任何 DDL / DML 变更之前检测旧库迁移并完成一致性备份（失败直接终止，绝不静默继续）
                if self._needs_pre_migration_backup():
                    self._backup_db_before_migration()
            except Exception:
                self.close()
                raise
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(_SCHEMA_SQL)
            self._ensure_column("pc_nodes", "engine_models_json", "TEXT NOT NULL DEFAULT '{}'")
            self._ensure_column("cli_bots", "execution_mode", "TEXT NOT NULL DEFAULT 'agent'")
            self._ensure_column("cli_bots", "reasoning_effort", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("cli_bots", "system_prompt", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("cli_bots", "active_session_id", "TEXT")
            self._ensure_column("cli_turns", "session_id", "TEXT")
            self._ensure_column("cli_sessions", "read_only", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column("cli_sessions", "cwd", "TEXT NOT NULL DEFAULT ''")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cli_turns_session_started ON cli_turns(session_id, started_at ASC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cli_sessions_bot_updated ON cli_sessions(bot_id, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cli_sessions_bot_native ON cli_sessions(bot_id, native_session_id)"
            )
            # 兼容旧库迁移：先将同一 Bot 多余的历史活跃回合收敛为 failed，再建部分唯一索引
            self._conn.execute(
                """
                UPDATE cli_turns
                SET status = 'failed',
                    finished_at = COALESCE(finished_at, ?),
                    error_message = COALESCE(error_message, 'migration_dedup_stale_active_turn')
                WHERE status IN ('queued', 'running')
                  AND rowid NOT IN (
                      SELECT MAX(rowid) FROM cli_turns
                      WHERE status IN ('queued', 'running')
                      GROUP BY bot_id
                  )
                """,
                (now_ms(),),
            )
            self._conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_cli_turns_one_active_per_bot
                ON cli_turns(bot_id) WHERE status IN ('queued', 'running')
                """
            )
            self._conn.commit()
            self._migrate_sessions_if_needed()

    def _needs_pre_migration_backup(self) -> bool:
        """在执行任何建表/改表之前，以只读方式判断持久化旧库是否需要迁移前快照备份。"""
        if self.db_path == ":memory:" or not os.path.exists(self.db_path):
            return False
        try:
            if os.path.getsize(self.db_path) == 0:
                return False
        except OSError:
            return False
        tables = {
            r["name"]
            for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "cli_turns" not in tables:
            return False
        turn_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(cli_turns)").fetchall()}
        if "session_id" not in turn_cols:
            return True
        if "cli_sessions" not in tables:
            return True
        unmigrated = self._conn.execute("SELECT 1 FROM cli_turns WHERE session_id IS NULL LIMIT 1").fetchone()
        return unmigrated is not None

    def _compute_table_digest(self, conn: sqlite3.Connection, table: str, order_col: str) -> str:
        """流式迭代游标计算表内容 SHA-256 摘要，避免大表 fetchall 占用过多内存。"""
        h = hashlib.sha256()
        cur = conn.execute(f"SELECT * FROM {table} ORDER BY {order_col} ASC")
        for row in cur:
            h.update(json.dumps(list(row), ensure_ascii=False, sort_keys=False).encode("utf-8"))
            h.update(b"\n")
        return h.hexdigest()

    def _verify_backup_snapshot(
        self,
        snap_path: str,
        *,
        expected_turns: int,
        expected_turns_digest: str,
        expected_events: Optional[int],
        expected_events_digest: Optional[str],
    ) -> bool:
        """校验备份快照的 SQLite 完整性、关键表行数及逐行内容摘要。"""
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(snap_path)
            chk = conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                return False
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "cli_turns" not in tables:
                return False
            snap_turns = int(conn.execute("SELECT COUNT(*) FROM cli_turns").fetchone()[0])
            if snap_turns != expected_turns:
                return False
            if self._compute_table_digest(conn, "cli_turns", "turn_id") != expected_turns_digest:
                return False
            if expected_events is not None:
                if "cli_events" not in tables:
                    return False
                snap_events = int(conn.execute("SELECT COUNT(*) FROM cli_events").fetchone()[0])
                if snap_events != expected_events:
                    return False
                if expected_events_digest is not None:
                    if self._compute_table_digest(conn, "cli_events", "seq_id") != expected_events_digest:
                        return False
            return True
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _backup_db_before_migration(self) -> None:
        """在旧库首次变更前通过临时文件执行 SQLite 一致性备份并做逐行内容校验；已存在同名备份且无法证明一致时直接中止。"""
        if self.db_path == ":memory:" or not os.path.exists(self.db_path):
            return
        bak_path = f"{self.db_path}.pre_sessions_migration.bak"
        tables = {
            r["name"]
            for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        expected_turns = int(self._conn.execute("SELECT COUNT(*) FROM cli_turns").fetchone()[0]) if "cli_turns" in tables else 0
        expected_turns_digest = self._compute_table_digest(self._conn, "cli_turns", "turn_id") if "cli_turns" in tables else ""
        expected_events = (
            int(self._conn.execute("SELECT COUNT(*) FROM cli_events").fetchone()[0])
            if "cli_events" in tables
            else None
        )
        expected_events_digest = (
            self._compute_table_digest(self._conn, "cli_events", "seq_id")
            if "cli_events" in tables
            else None
        )

        if os.path.exists(bak_path):
            # 确需迁移但同名备份已存在时，一律保留原件并立即中止迁移，绝不覆盖或盲目复用
            raise RuntimeError(
                f"迁移前备份文件已存在，为防误复用或覆盖旧快照已中止迁移: {bak_path}（请先确认并移走该文件后重试）"
            )

        tmp_path = f"{bak_path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        dst: Optional[sqlite3.Connection] = None
        try:
            dst = sqlite3.connect(tmp_path)
            self._conn.backup(dst)
            dst.commit()
            dst.close()
            dst = None
            if not self._verify_backup_snapshot(
                tmp_path,
                expected_turns=expected_turns,
                expected_turns_digest=expected_turns_digest,
                expected_events=expected_events,
                expected_events_digest=expected_events_digest,
            ):
                raise RuntimeError("备份快照完整性或逐行内容摘要校验失败")
            os.replace(tmp_path, bak_path)
        except Exception as exc:
            if dst is not None:
                try:
                    dst.close()
                except Exception:
                    pass
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            raise RuntimeError(f"旧库迁移前一致性备份失败，已停止迁移以保护数据安全: {exc}") from exc

    def _migrate_sessions_if_needed(self) -> None:
        """幂等迁移历史回合至 cli_sessions，批量扫描终态事件，不修改任何 cli_events 标识，不破坏收藏来源键。"""
        with self._lock:
            has_unmigrated_turns = self._conn.execute(
                "SELECT 1 FROM cli_turns WHERE session_id IS NULL LIMIT 1"
            ).fetchone() is not None
            has_unlinked_bots = self._conn.execute(
                """
                SELECT 1 FROM cli_bots
                WHERE active_session_id IS NULL
                  AND native_session_id IS NOT NULL
                  AND native_session_id != ''
                LIMIT 1
                """
            ).fetchone() is not None
            if not has_unmigrated_turns and not has_unlinked_bots:
                return

            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if has_unmigrated_turns:
                    turns = self._conn.execute(
                        """
                        SELECT turn_id, bot_id, prompt, status, started_at, finished_at
                        FROM cli_turns
                        WHERE session_id IS NULL
                        ORDER BY started_at ASC, rowid ASC
                        """
                    ).fetchall()
                    turns_by_bot: Dict[str, List[sqlite3.Row]] = {}
                    for t in turns:
                        turns_by_bot.setdefault(t["bot_id"], []).append(t)

                    # 一次性批量扫描所有 turn_status 事件，消除 N+1 查询
                    native_ids_by_turn: Dict[Tuple[str, str], set[str]] = {}
                    ev_rows = self._conn.execute(
                        """
                        SELECT bot_id, turn_id, payload_json
                        FROM cli_events
                        WHERE event_type = 'turn_status' AND turn_id != ''
                        ORDER BY seq_id ASC
                        """
                    ).fetchall()
                    for ev in ev_rows:
                        try:
                            pl = json.loads(ev["payload_json"] or "{}")
                        except Exception:
                            continue
                        st = str(pl.get("status") or "")
                        nsid = str(pl.get("native_session_id") or "").strip()
                        if st in ("completed", "failed", "cancelled") and nsid:
                            native_ids_by_turn.setdefault((ev["bot_id"], ev["turn_id"]), set()).add(nsid)

                    for bot_id, bot_turns in turns_by_bot.items():
                        grouped: Dict[str, List[sqlite3.Row]] = {}
                        legacy_turns: List[sqlite3.Row] = []

                        for t in bot_turns:
                            native_ids = native_ids_by_turn.get((bot_id, t["turn_id"]), set())
                            if len(native_ids) == 1:
                                nsid = next(iter(native_ids))
                                grouped.setdefault(nsid, []).append(t)
                            else:
                                legacy_turns.append(t)

                        for nsid, g_turns in grouped.items():
                            existing = self._conn.execute(
                                """
                                SELECT session_id, updated_at FROM cli_sessions
                                WHERE bot_id = ? AND native_session_id = ? AND read_only = 0
                                ORDER BY created_at ASC LIMIT 1
                                """,
                                (bot_id, nsid),
                            ).fetchone()
                            created_at = min(int(x["started_at"] or 0) for x in g_turns)
                            updated_at = max(int(x["finished_at"] or x["started_at"] or 0) for x in g_turns)
                            if existing:
                                sid = existing["session_id"]
                                if updated_at > int(existing["updated_at"] or 0):
                                    self._conn.execute(
                                        "UPDATE cli_sessions SET updated_at = ? WHERE session_id = ?",
                                        (updated_at, sid),
                                    )
                            else:
                                digest = hashlib.sha256(f"{bot_id}:{nsid}".encode("utf-8")).hexdigest()[:12]
                                sid = f"sess_mig_{digest}"
                                title = _make_session_title(g_turns[0]["prompt"])
                                self._conn.execute(
                                    """
                                    INSERT OR IGNORE INTO cli_sessions (
                                        session_id, bot_id, native_session_id, title, read_only, created_at, updated_at
                                    )
                                    VALUES (?, ?, ?, ?, 0, ?, ?)
                                    """,
                                    (sid, bot_id, nsid, title, created_at, updated_at),
                                )
                            for x in g_turns:
                                self._conn.execute(
                                    "UPDATE cli_turns SET session_id = ? WHERE turn_id = ? AND session_id IS NULL",
                                    (sid, x["turn_id"]),
                                )

                        if legacy_turns:
                            legacy_sid = f"sess_legacy_{bot_id}"
                            created_at = min(int(x["started_at"] or 0) for x in legacy_turns)
                            updated_at = max(int(x["finished_at"] or x["started_at"] or 0) for x in legacy_turns)
                            existing_legacy = self._conn.execute(
                                "SELECT updated_at FROM cli_sessions WHERE session_id = ?",
                                (legacy_sid,),
                            ).fetchone()
                            if existing_legacy:
                                if updated_at > int(existing_legacy["updated_at"] or 0):
                                    self._conn.execute(
                                        "UPDATE cli_sessions SET updated_at = ? WHERE session_id = ?",
                                        (updated_at, legacy_sid),
                                    )
                            else:
                                self._conn.execute(
                                    """
                                    INSERT OR IGNORE INTO cli_sessions (
                                        session_id, bot_id, native_session_id, title, read_only, created_at, updated_at
                                    )
                                    VALUES (?, ?, NULL, '早期历史记录', 1, ?, ?)
                                    """,
                                    (legacy_sid, bot_id, created_at, updated_at),
                                )
                            for x in legacy_turns:
                                self._conn.execute(
                                    "UPDATE cli_turns SET session_id = ? WHERE turn_id = ? AND session_id IS NULL",
                                    (legacy_sid, x["turn_id"]),
                                )

                # 匹配原激活指针：仅当旧 Bot 仍持有非空 native_session_id 时绑定；已重置(NULL)绝不自动续接
                bot_rows = self._conn.execute(
                    """
                    SELECT bot_id, native_session_id FROM cli_bots
                    WHERE active_session_id IS NULL
                      AND native_session_id IS NOT NULL
                      AND native_session_id != ''
                    """
                ).fetchall()
                for b in bot_rows:
                    sess = self._conn.execute(
                        """
                        SELECT session_id FROM cli_sessions
                        WHERE bot_id = ? AND native_session_id = ? AND read_only = 0
                        ORDER BY updated_at DESC LIMIT 1
                        """,
                        (b["bot_id"], b["native_session_id"]),
                    ).fetchone()
                    if sess:
                        self._conn.execute(
                            "UPDATE cli_bots SET active_session_id = ? WHERE bot_id = ?",
                            (sess["session_id"], b["bot_id"]),
                        )

                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _ensure_column(self, table: str, column: str, col_def: str) -> None:
        cols = {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None  # type: ignore[assignment]

    # ------------------------------------------------------------------
    # PC Nodes
    # ------------------------------------------------------------------
    def upsert_node(
        self,
        node_id: str,
        display_name: str,
        platform: str,
        engines: List[str],
        workspace_roots: List[str],
        status: str = NodeStatus.ONLINE.value,
        engine_models: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ts = now_ms()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pc_nodes (
                    node_id, display_name, platform, engines_json, engine_models_json,
                    workspace_roots_json, status, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    platform = excluded.platform,
                    engines_json = excluded.engines_json,
                    engine_models_json = excluded.engine_models_json,
                    workspace_roots_json = excluded.workspace_roots_json,
                    status = excluded.status,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    node_id,
                    display_name or node_id,
                    platform or "unknown",
                    json.dumps(engines, ensure_ascii=False),
                    json.dumps(engine_models or {}, ensure_ascii=False),
                    json.dumps(workspace_roots, ensure_ascii=False),
                    status,
                    ts,
                ),
            )
            self._conn.commit()
        return self.get_node(node_id) or {}

    def touch_node_heartbeat(self, node_id: str) -> None:
        ts = now_ms()
        with self._lock:
            self._conn.execute(
                "UPDATE pc_nodes SET status = ?, last_seen_at = ? WHERE node_id = ?",
                (NodeStatus.ONLINE.value, ts, node_id),
            )
            self._conn.commit()

    def mark_node_offline(self, node_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE pc_nodes SET status = ? WHERE node_id = ?",
                (NodeStatus.OFFLINE.value, node_id),
            )
            self._conn.commit()

    def mark_all_nodes_offline(self) -> None:
        with self._lock:
            self._conn.execute("UPDATE pc_nodes SET status = ?", (NodeStatus.OFFLINE.value,))
            self._conn.commit()

    def _row_to_node(self, row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "node_id": row["node_id"],
            "display_name": row["display_name"],
            "platform": row["platform"],
            "engines": json.loads(row["engines_json"] or "[]"),
            "engine_models": json.loads(row["engine_models_json"] or "{}"),
            "workspace_roots": json.loads(row["workspace_roots_json"] or "[]"),
            "status": row["status"],
            "last_seen_at": row["last_seen_at"],
        }

    def get_node(self, node_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM pc_nodes WHERE node_id = ?", (node_id,)).fetchone()
            return self._row_to_node(row) if row else None

    def list_nodes(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM pc_nodes ORDER BY CASE WHEN status = 'online' THEN 0 ELSE 1 END, node_id ASC"
            ).fetchall()
            return [self._row_to_node(r) for r in rows]

    # ------------------------------------------------------------------
    # CLI Bots
    # ------------------------------------------------------------------
    def create_bot(
        self,
        *,
        name: str,
        node_id: str,
        engine: str,
        cwd: str,
        approval_mode: str = "auto",
        execution_mode: str = "agent",
        reasoning_effort: str = "",
        model: Optional[str] = None,
        system_prompt: str = "",
        bot_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        bid = bot_id or f"bot_{uuid.uuid4().hex[:12]}"
        ts = now_ms()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cli_bots (
                    bot_id, name, node_id, engine, cwd, approval_mode, execution_mode, reasoning_effort, model,
                    system_prompt, native_session_id, status, last_summary, archived, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, '', 0, ?, ?)
                """,
                (
                    bid, name, node_id, engine, cwd, approval_mode,
                    execution_mode or "agent", reasoning_effort or "", model,
                    system_prompt or "",
                    BotStatus.IDLE.value, ts, ts,
                ),
            )
            self._conn.commit()
        return self.get_bot(bid) or {}

    def _row_to_bot(self, row: sqlite3.Row) -> Dict[str, Any]:
        keys = set(row.keys())
        return {
            "bot_id": row["bot_id"],
            "name": row["name"],
            "node_id": row["node_id"],
            "engine": row["engine"],
            "cwd": row["cwd"],
            "approval_mode": row["approval_mode"],
            "execution_mode": row["execution_mode"] or "agent",
            "reasoning_effort": row["reasoning_effort"] or "",
            "model": row["model"],
            "system_prompt": row["system_prompt"] or "",
            "native_session_id": row["native_session_id"],
            "active_session_id": row["active_session_id"] if "active_session_id" in keys else None,
            "active_session_title": (row["active_session_title"] or "") if "active_session_title" in keys else "",
            "running_turn_id": row["running_turn_id"] if "running_turn_id" in keys else None,
            "running_session_id": row["running_session_id"] if "running_session_id" in keys else None,
            "status": row["status"],
            "last_summary": row["last_summary"],
            "archived": bool(row["archived"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_bot(self, bot_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT b.*,
                       s.title AS active_session_title,
                       (SELECT t.turn_id FROM cli_turns t WHERE t.bot_id = b.bot_id AND t.status IN ('queued', 'running') ORDER BY t.started_at DESC LIMIT 1) AS running_turn_id,
                       (SELECT t.session_id FROM cli_turns t WHERE t.bot_id = b.bot_id AND t.status IN ('queued', 'running') ORDER BY t.started_at DESC LIMIT 1) AS running_session_id
                FROM cli_bots b
                LEFT JOIN cli_sessions s ON b.active_session_id = s.session_id
                WHERE b.bot_id = ?
                """,
                (bot_id,),
            ).fetchone()
            return self._row_to_bot(row) if row else None

    def list_bots(self, include_archived: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            sql = """
                SELECT b.*,
                       s.title AS active_session_title,
                       (SELECT t.turn_id FROM cli_turns t WHERE t.bot_id = b.bot_id AND t.status IN ('queued', 'running') ORDER BY t.started_at DESC LIMIT 1) AS running_turn_id,
                       (SELECT t.session_id FROM cli_turns t WHERE t.bot_id = b.bot_id AND t.status IN ('queued', 'running') ORDER BY t.started_at DESC LIMIT 1) AS running_session_id,
                       COALESCE(n.status, 'offline') AS node_status,
                       COALESCE(n.display_name, b.node_id) AS node_display_name,
                       (SELECT COALESCE(MAX(e.seq_id), 0) FROM cli_events e WHERE e.bot_id = b.bot_id) AS last_seq_id
                FROM cli_bots b
                LEFT JOIN cli_sessions s ON b.active_session_id = s.session_id
                LEFT JOIN pc_nodes n ON b.node_id = n.node_id
            """
            if not include_archived:
                sql += " WHERE b.archived = 0"
            sql += " ORDER BY b.updated_at DESC"
            rows = self._conn.execute(sql).fetchall()
            result = []
            for r in rows:
                item = self._row_to_bot(r)
                item["node_status"] = r["node_status"]
                item["node_display_name"] = r["node_display_name"]
                item["last_seq_id"] = r["last_seq_id"]
                result.append(item)
            return result

    def update_bot(
        self,
        bot_id: str,
        *,
        name: Optional[str] = None,
        cwd: Optional[str] = None,
        approval_mode: Optional[str] = None,
        execution_mode: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        archived: Optional[bool] = None,
        reset_session: bool = False,
    ) -> Optional[Dict[str, Any]]:
        fields: List[str] = []
        values: List[Any] = []
        if name is not None:
            fields.append("name = ?")
            values.append(name)
        if cwd is not None:
            fields.append("cwd = ?")
            values.append(cwd)
        if approval_mode is not None:
            fields.append("approval_mode = ?")
            values.append(approval_mode)
        if execution_mode is not None:
            fields.append("execution_mode = ?")
            values.append(execution_mode)
        if reasoning_effort is not None:
            fields.append("reasoning_effort = ?")
            values.append(reasoning_effort)
        if model is not None:
            fields.append("model = ?")
            values.append(model or None)
        if system_prompt is not None:
            fields.append("system_prompt = ?")
            values.append(system_prompt)
        if archived is not None:
            fields.append("archived = ?")
            values.append(1 if archived else 0)
        if reset_session:
            fields.append("native_session_id = NULL")
            fields.append("active_session_id = NULL")
        if not fields:
            return self.get_bot(bot_id)
        fields.append("updated_at = ?")
        values.append(now_ms())
        values.append(bot_id)
        with self._lock:
            self._conn.execute(f"UPDATE cli_bots SET {', '.join(fields)} WHERE bot_id = ?", values)
            self._conn.commit()
        return self.get_bot(bot_id)

    def set_bot_status(
        self,
        bot_id: str,
        status: str,
        last_summary: Optional[str] = None,
        native_session_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None:
        ts = now_ms()
        with self._lock:
            mirror_native = False
            if native_session_id:
                if session_id:
                    self._conn.execute(
                        "UPDATE cli_sessions SET native_session_id = ?, updated_at = MAX(updated_at, ?) WHERE session_id = ? AND bot_id = ?",
                        (native_session_id, ts, session_id, bot_id),
                    )
                    cur_bot = self._conn.execute(
                        "SELECT active_session_id FROM cli_bots WHERE bot_id = ?",
                        (bot_id,),
                    ).fetchone()
                    if cur_bot and cur_bot["active_session_id"] == session_id:
                        mirror_native = True
                else:
                    mirror_native = True
                    cur_bot = self._conn.execute(
                        "SELECT active_session_id FROM cli_bots WHERE bot_id = ?",
                        (bot_id,),
                    ).fetchone()
                    if cur_bot and cur_bot["active_session_id"]:
                        self._conn.execute(
                            "UPDATE cli_sessions SET native_session_id = ?, updated_at = MAX(updated_at, ?) WHERE session_id = ? AND bot_id = ?",
                            (native_session_id, ts, cur_bot["active_session_id"], bot_id),
                        )
            elif session_id:
                self._conn.execute(
                    "UPDATE cli_sessions SET updated_at = MAX(updated_at, ?) WHERE session_id = ? AND bot_id = ?",
                    (ts, session_id, bot_id),
                )

            fields = ["status = ?", "updated_at = ?"]
            values: List[Any] = [status, ts]
            if last_summary is not None:
                fields.append("last_summary = ?")
                values.append(last_summary[:300])
            if native_session_id and mirror_native:
                fields.append("native_session_id = ?")
                values.append(native_session_id)
            values.append(bot_id)
            self._conn.execute(f"UPDATE cli_bots SET {', '.join(fields)} WHERE bot_id = ?", values)
            self._conn.commit()

    def delete_bot(self, bot_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM cli_bots WHERE bot_id = ?", (bot_id,))
            self._conn.execute("DELETE FROM cli_sessions WHERE bot_id = ?", (bot_id,))
            self._conn.execute("DELETE FROM cli_events WHERE bot_id = ?", (bot_id,))
            self._conn.execute("DELETE FROM cli_job_observations WHERE bot_id = ?", (bot_id,))
            self._conn.execute("DELETE FROM cli_job_observation_events WHERE bot_id = ?", (bot_id,))
            self._conn.execute("DELETE FROM cli_turns WHERE bot_id = ?", (bot_id,))
            self._conn.execute("DELETE FROM cli_approvals WHERE bot_id = ?", (bot_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # CLI Sessions
    # ------------------------------------------------------------------
    def _row_to_session(self, row: sqlite3.Row) -> Dict[str, Any]:
        keys = set(row.keys())
        return {
            "session_id": row["session_id"],
            "bot_id": row["bot_id"],
            "native_session_id": row["native_session_id"],
            "title": row["title"] or "新会话",
            "cwd": (row["cwd"] or "") if "cwd" in keys else "",
            "read_only": bool(row["read_only"]) if "read_only" in keys else False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "turn_count": int(row["turn_count"]) if "turn_count" in keys and row["turn_count"] is not None else 0,
            "is_active": bool(row["is_active"]) if "is_active" in keys else False,
            "has_running_turn": bool(row["has_running_turn"]) if "has_running_turn" in keys else False,
        }

    def count_sessions(self, bot_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM cli_sessions WHERE bot_id = ?",
                (bot_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        if not session_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT s.*,
                       (SELECT COUNT(*) FROM cli_turns t WHERE t.session_id = s.session_id) AS turn_count,
                       CASE WHEN b.active_session_id = s.session_id THEN 1 ELSE 0 END AS is_active,
                       EXISTS(
                           SELECT 1 FROM cli_turns t
                           WHERE t.session_id = s.session_id AND t.status IN ('queued', 'running')
                       ) AS has_running_turn
                FROM cli_sessions s
                LEFT JOIN cli_bots b ON s.bot_id = b.bot_id
                WHERE s.session_id = ?
                """,
                (session_id,),
            ).fetchone()
            return self._row_to_session(row) if row else None

    def list_sessions(
        self,
        bot_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 50), 200))
        safe_offset = max(0, int(offset or 0))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.*,
                       (SELECT COUNT(*) FROM cli_turns t WHERE t.session_id = s.session_id) AS turn_count,
                       CASE WHEN b.active_session_id = s.session_id THEN 1 ELSE 0 END AS is_active,
                       EXISTS(
                           SELECT 1 FROM cli_turns t
                           WHERE t.session_id = s.session_id AND t.status IN ('queued', 'running')
                       ) AS has_running_turn
                FROM cli_sessions s
                LEFT JOIN cli_bots b ON s.bot_id = b.bot_id
                WHERE s.bot_id = ?
                ORDER BY s.updated_at DESC, CASE WHEN b.active_session_id = s.session_id THEN 0 ELSE 1 END, s.created_at DESC, s.session_id DESC
                LIMIT ? OFFSET ?
                """,
                (bot_id, safe_limit, safe_offset),
            ).fetchall()
            return [self._row_to_session(r) for r in rows]

    def get_session_last_summary(self, bot_id: str, session_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT prompt, status, error_message
                FROM cli_turns
                WHERE bot_id = ? AND session_id = ?
                ORDER BY started_at DESC, rowid DESC
                LIMIT 1
                """,
                (bot_id, session_id),
            ).fetchone()
            if not row:
                return ""
            st = row["status"]
            if st == TurnStatus.FAILED.value and row["error_message"]:
                return f"失败: {row['error_message']}"[:300]
            if st == TurnStatus.CANCELLED.value:
                return "已中止"
            return f"指令: {(row['prompt'] or '')[:80]}"[:300]

    # ------------------------------------------------------------------
    # CLI Turns
    # ------------------------------------------------------------------
    def create_turn(
        self,
        *,
        bot_id: str,
        prompt: str,
        input_source: str = "text",
        turn_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        tid = turn_id or f"turn_{uuid.uuid4().hex[:12]}"
        ts = now_ms()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cli_turns (turn_id, bot_id, session_id, prompt, input_source, status, started_at, finished_at, error_message)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (tid, bot_id, session_id, prompt, input_source, TurnStatus.RUNNING.value, ts),
            )
            self._conn.commit()
        return self.get_turn(tid) or {}

    def start_turn_atomic(
        self,
        *,
        bot_id: str,
        prompt: str,
        input_source: str = "text",
        summary: str = "",
        turn_id: Optional[str] = None,
        session_id: Optional[str] = None,
        create_new_session: bool = False,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """单事务原子写入 cli_sessions(按需) + cli_turns + 首条 user_message 事件 + 更新 cli_bots 状态与激活指针。"""
        tid = turn_id or f"turn_{uuid.uuid4().hex[:12]}"
        ts = now_ms()
        payload = {"text": prompt, "input_source": input_source}
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                bot_row = self._conn.execute(
                    "SELECT active_session_id, native_session_id, cwd FROM cli_bots WHERE bot_id = ?",
                    (bot_id,),
                ).fetchone()
                if not bot_row:
                    raise ValueError(f"Bot '{bot_id}' 不存在")
                bot_cwd = str(bot_row["cwd"] or "")

                target_session_id: Optional[str] = None
                target_native_id: Optional[str] = None

                if create_new_session:
                    target_session_id = f"sess_{uuid.uuid4().hex[:12]}"
                    target_native_id = None
                    self._conn.execute(
                        """
                        INSERT INTO cli_sessions (session_id, bot_id, native_session_id, title, cwd, read_only, created_at, updated_at)
                        VALUES (?, ?, NULL, ?, ?, 0, ?, ?)
                        """,
                        (target_session_id, bot_id, _make_session_title(prompt), bot_cwd, ts, ts),
                    )
                elif session_id is not None:
                    sess_row = self._conn.execute(
                        "SELECT session_id, bot_id, native_session_id, cwd, read_only FROM cli_sessions WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    if not sess_row or sess_row["bot_id"] != bot_id:
                        raise ValueError(f"会话 '{session_id}' 不存在或不属于当前 Bot")
                    if sess_row["read_only"]:
                        raise ValueError("该历史记录为只读归档，请开启新会话继续对话")
                    target_session_id = sess_row["session_id"]
                    target_native_id = sess_row["native_session_id"]
                    self._conn.execute(
                        "UPDATE cli_sessions SET updated_at = ? WHERE session_id = ?",
                        (ts, target_session_id),
                    )
                else:
                    # 缺省：沿用服务端当前激活会话（若无则新建）
                    cur_active = bot_row["active_session_id"]
                    if cur_active:
                        sess_row = self._conn.execute(
                            "SELECT session_id, bot_id, native_session_id, read_only FROM cli_sessions WHERE session_id = ?",
                            (cur_active,),
                        ).fetchone()
                        if sess_row and sess_row["bot_id"] == bot_id and not sess_row["read_only"]:
                            target_session_id = sess_row["session_id"]
                            target_native_id = sess_row["native_session_id"]
                            self._conn.execute(
                                "UPDATE cli_sessions SET updated_at = ? WHERE session_id = ?",
                                (ts, target_session_id),
                            )
                    if not target_session_id:
                        target_session_id = f"sess_{uuid.uuid4().hex[:12]}"
                        target_native_id = bot_row["native_session_id"] if bot_row["native_session_id"] else None
                        self._conn.execute(
                            """
                            INSERT INTO cli_sessions (session_id, bot_id, native_session_id, title, cwd, read_only, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                            """,
                            (target_session_id, bot_id, target_native_id, _make_session_title(prompt), bot_cwd, ts, ts),
                        )

                self._conn.execute(
                    """
                    INSERT INTO cli_turns (turn_id, bot_id, session_id, prompt, input_source, status, started_at, finished_at, error_message)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                    """,
                    (tid, bot_id, target_session_id, prompt, input_source, TurnStatus.RUNNING.value, ts),
                )
                cur = self._conn.execute(
                    """
                    INSERT INTO cli_events (bot_id, turn_id, event_type, payload_json, created_at)
                    VALUES (?, ?, 'user_message', ?, ?)
                    """,
                    (bot_id, tid, payload_json, ts),
                )
                seq_id = int(cur.lastrowid)
                self._conn.execute(
                    """
                    UPDATE cli_bots
                    SET status = ?, last_summary = ?, active_session_id = ?, native_session_id = ?, updated_at = ?
                    WHERE bot_id = ?
                    """,
                    (BotStatus.RUNNING.value, summary[:300], target_session_id, target_native_id, ts, bot_id),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        turn = self.get_turn(tid) or {}
        event = {
            "seq_id": seq_id,
            "bot_id": bot_id,
            "turn_id": tid,
            "session_id": target_session_id,
            "event_type": "user_message",
            "payload": payload,
            "created_at": ts,
        }
        return turn, event

    def get_turn(self, turn_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM cli_turns WHERE turn_id = ?", (turn_id,)).fetchone()
            return dict(row) if row else None

    def get_active_turn_for_bot(self, bot_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cli_turns WHERE bot_id = ? AND status IN ('queued', 'running') ORDER BY started_at DESC LIMIT 1",
                (bot_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_active_turns_for_node(self, node_id: str) -> List[Dict[str, Any]]:
        """单次 JOIN 查询指定节点当前所有 queued/running 活跃回合（供握手与心跳对账复用，避免扫描全量 Bot）。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    t.turn_id,
                    t.bot_id,
                    t.status,
                    t.started_at,
                    b.native_session_id
                FROM cli_turns t
                JOIN cli_bots b ON b.bot_id = t.bot_id
                WHERE b.node_id = ?
                  AND t.status IN ('queued', 'running')
                ORDER BY t.started_at DESC
                """,
                (node_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def finish_turn(
        self,
        turn_id: str,
        status: str,
        error_message: Optional[str] = None,
    ) -> None:
        ts = now_ms()
        with self._lock:
            self._conn.execute(
                "UPDATE cli_turns SET status = ?, finished_at = ?, error_message = ? WHERE turn_id = ?",
                (status, ts, error_message, turn_id),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # CLI Events (seq_id monotonic stream)
    # ------------------------------------------------------------------
    def append_event(
        self,
        *,
        bot_id: str,
        turn_id: str,
        event_type: str,
        payload: Dict[str, Any],
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        ts = now_ms()
        payload_json = json.dumps(payload, ensure_ascii=False)
        resolved_session_id = session_id
        with self._lock:
            if resolved_session_id is None and turn_id:
                trow = self._conn.execute(
                    "SELECT session_id FROM cli_turns WHERE turn_id = ?",
                    (turn_id,),
                ).fetchone()
                if trow:
                    resolved_session_id = trow["session_id"]
            cur = self._conn.execute(
                """
                INSERT INTO cli_events (bot_id, turn_id, event_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (bot_id, turn_id, event_type, payload_json, ts),
            )
            seq_id = int(cur.lastrowid)
            self._conn.commit()
        return {
            "seq_id": seq_id,
            "bot_id": bot_id,
            "turn_id": turn_id,
            "session_id": resolved_session_id,
            "event_type": event_type,
            "payload": payload,
            "created_at": ts,
        }

    def record_job_observation(
        self,
        *,
        bot_id: str,
        node_id: str,
        job_id: str,
        revision: int,
        snapshot: Dict[str, Any],
        event_id: str = "",
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Store the latest revision and its timeline event in one transaction."""
        packet = {"job_id": job_id, "revision": revision, **snapshot}
        ts = now_ms()
        with self._lock, self._conn:
            owner = self._conn.execute(
                "SELECT node_id FROM cli_bots WHERE bot_id = ?", (bot_id,)
            ).fetchone()
            if owner is None or owner["node_id"] != node_id:
                return "not_owned", None
            last = self._conn.execute(
                "SELECT node_id, revision, snapshot_json FROM cli_job_observations WHERE bot_id = ? AND job_id = ?",
                (bot_id, job_id),
            ).fetchone()
            if last and node_id != last["node_id"]:
                return "not_owned", None
            if event_id:
                seen_ev = self._conn.execute(
                    "SELECT 1 FROM cli_job_observation_events WHERE bot_id = ? AND job_id = ? AND event_id = ?",
                    (bot_id, job_id, event_id),
                ).fetchone()
                if seen_ev is not None:
                    return "already_seen", None
            if last:
                if json.loads(last["snapshot_json"])["status"] in TERMINAL_JOB_STATES:
                    return "already_finished", None
                if revision <= last["revision"]:
                    return ("rebase_required" if event_id else "already_seen"), None
            if event_id:
                self._conn.execute(
                    "INSERT INTO cli_job_observation_events(bot_id, job_id, event_id) VALUES (?, ?, ?)",
                    (bot_id, job_id, event_id),
                )
            self._conn.execute(
                """INSERT INTO cli_job_observations(bot_id, job_id, node_id, revision, snapshot_json)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(bot_id, job_id) DO UPDATE SET
                       revision=excluded.revision, snapshot_json=excluded.snapshot_json""",
                (bot_id, job_id, node_id, revision, json.dumps(snapshot, ensure_ascii=False)),
            )
            event = self._conn.execute(
                """INSERT INTO cli_events(bot_id, turn_id, event_type, payload_json, created_at)
                   VALUES (?, '', 'job_update', ?, ?)""",
                (bot_id, json.dumps(packet, ensure_ascii=False), ts),
            )
        return "stored", {
            "seq_id": int(event.lastrowid), "bot_id": bot_id, "turn_id": "",
            "event_type": "job_update", "payload": packet, "created_at": ts,
        }

    def get_job_revision(self, bot_id: str, job_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT revision FROM cli_job_observations WHERE bot_id = ? AND job_id = ?",
                (bot_id, job_id),
            ).fetchone()
        return int(row["revision"]) if row else 0

    def list_events(
        self,
        bot_id: str,
        after_seq: int = 0,
        limit: int = 200,
        *,
        session_id: Optional[str] = None,
        before_seq: Optional[int] = None,
        tail: bool = False,
        include_bot_level: bool = True,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 1000))
        where_clauses = ["e.bot_id = ?"]
        params: List[Any] = [bot_id]

        if session_id is not None:
            if include_bot_level:
                where_clauses.append("(t.session_id = ? OR e.turn_id = '')")
            else:
                where_clauses.append("t.session_id = ?")
            params.append(session_id)

        reverse_rows = False
        if before_seq is not None:
            where_clauses.append("e.seq_id < ?")
            params.append(int(before_seq))
            order_sql = "ORDER BY e.seq_id DESC"
            reverse_rows = True
        elif tail and int(after_seq) == 0:
            order_sql = "ORDER BY e.seq_id DESC"
            reverse_rows = True
        else:
            where_clauses.append("e.seq_id > ?")
            params.append(int(after_seq))
            order_sql = "ORDER BY e.seq_id ASC"

        sql = f"""
            SELECT e.seq_id, e.bot_id, e.turn_id, e.event_type, e.payload_json, e.created_at, t.session_id
            FROM cli_events e
            LEFT JOIN cli_turns t ON e.turn_id = t.turn_id
            WHERE {' AND '.join(where_clauses)}
            {order_sql}
            LIMIT ?
        """
        params.append(safe_limit)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        if reverse_rows:
            rows = list(reversed(rows))
        out = []
        for r in rows:
            out.append({
                "seq_id": r["seq_id"],
                "bot_id": r["bot_id"],
                "turn_id": r["turn_id"],
                "session_id": r["session_id"],
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"] or "{}"),
                "created_at": r["created_at"],
            })
        return out

    def list_recent_events(
        self,
        bot_id: str,
        limit: int = 20,
        *,
        session_id: Optional[str] = None,
        include_bot_level: bool = False,
    ) -> List[Dict[str, Any]]:
        """按 seq_id 倒序取最新 N 条事件，再按时间正序返回（先按 session_id 过滤，不受 1,000 条旧日志截断影响）。"""
        safe_limit = max(1, min(int(limit), 200))
        where_clauses = ["e.bot_id = ?"]
        params: List[Any] = [bot_id]
        if session_id is not None:
            if include_bot_level:
                where_clauses.append("(t.session_id = ? OR e.turn_id = '')")
            else:
                where_clauses.append("t.session_id = ?")
            params.append(session_id)
        params.append(safe_limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT e.seq_id, e.bot_id, e.turn_id, e.event_type, e.payload_json, e.created_at, t.session_id
                FROM cli_events e
                LEFT JOIN cli_turns t ON e.turn_id = t.turn_id
                WHERE {' AND '.join(where_clauses)}
                ORDER BY e.seq_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        out = [
            {
                "seq_id": r["seq_id"],
                "bot_id": r["bot_id"],
                "turn_id": r["turn_id"],
                "session_id": r["session_id"],
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in reversed(rows)
        ]
        return out

    # ------------------------------------------------------------------
    # CLI Approvals (Atomic CAS)
    # ------------------------------------------------------------------
    def create_approval(
        self,
        *,
        bot_id: str,
        tool_name: str,
        summary: str,
        raw_request: Optional[Dict[str, Any]] = None,
        turn_id: Optional[str] = None,
        approval_type: str = ApprovalType.CLI_TOOL.value,
        requested_by: str = "daemon",
        approval_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        aid = approval_id or f"appr_{uuid.uuid4().hex[:12]}"
        ts = now_ms()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cli_approvals (
                    approval_id, approval_type, requested_by, bot_id, turn_id,
                    tool_name, summary, raw_request_json, decision, input_source, created_at, decided_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'button', ?, NULL)
                """,
                (
                    aid,
                    approval_type,
                    requested_by,
                    bot_id,
                    turn_id,
                    tool_name,
                    summary,
                    json.dumps(raw_request or {}, ensure_ascii=False),
                    ApprovalDecision.PENDING.value,
                    ts,
                ),
            )
            self._conn.commit()
        return self.get_approval(aid) or {}

    def _row_to_approval(self, row: sqlite3.Row) -> Dict[str, Any]:
        keys = set(row.keys())
        return {
            "approval_id": row["approval_id"],
            "approval_type": row["approval_type"],
            "requested_by": row["requested_by"],
            "bot_id": row["bot_id"],
            "turn_id": row["turn_id"],
            "session_id": row["session_id"] if "session_id" in keys else None,
            "session_title": (row["session_title"] or "") if "session_title" in keys else "",
            "tool_name": row["tool_name"],
            "summary": row["summary"],
            "raw_request": json.loads(row["raw_request_json"] or "{}"),
            "decision": row["decision"],
            "input_source": row["input_source"],
            "created_at": row["created_at"],
            "decided_at": row["decided_at"],
        }

    def get_approval(self, approval_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT a.*, t.session_id AS session_id, s.title AS session_title
                FROM cli_approvals a
                LEFT JOIN cli_turns t ON a.turn_id = t.turn_id
                LEFT JOIN cli_sessions s ON t.session_id = s.session_id
                WHERE a.approval_id = ?
                """,
                (approval_id,),
            ).fetchone()
            return self._row_to_approval(row) if row else None

    def list_pending_approvals(self, bot_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if bot_id:
                rows = self._conn.execute(
                    """
                    SELECT a.*, t.session_id AS session_id, s.title AS session_title
                    FROM cli_approvals a
                    LEFT JOIN cli_turns t ON a.turn_id = t.turn_id
                    LEFT JOIN cli_sessions s ON t.session_id = s.session_id
                    WHERE a.decision = 'pending' AND a.bot_id = ?
                    ORDER BY a.created_at ASC
                    """,
                    (bot_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT a.*, t.session_id AS session_id, s.title AS session_title
                    FROM cli_approvals a
                    LEFT JOIN cli_turns t ON a.turn_id = t.turn_id
                    LEFT JOIN cli_sessions s ON t.session_id = s.session_id
                    WHERE a.decision = 'pending'
                    ORDER BY a.created_at ASC
                    """
                ).fetchall()
            return [self._row_to_approval(r) for r in rows]

    def resolve_approval_cas(
        self,
        approval_id: str,
        decision: str,
        input_source: str = "button",
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """原子 CAS 更新审批单，防止重复消费。"""
        ts = now_ms()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE cli_approvals
                SET decision = ?, input_source = ?, decided_at = ?
                WHERE approval_id = ? AND decision = 'pending'
                """,
                (decision, input_source, ts, approval_id),
            )
            self._conn.commit()
            updated = cur.rowcount == 1
        return updated, self.get_approval(approval_id)

    def mark_approval_expired(self, approval_id: str) -> Optional[Dict[str, Any]]:
        """将未能送达或已失效的审批单标记为 expired。"""
        ts = now_ms()
        with self._lock:
            self._conn.execute(
                "UPDATE cli_approvals SET decision = ?, decided_at = ? WHERE approval_id = ?",
                (ApprovalDecision.EXPIRED.value, ts, approval_id),
            )
            self._conn.commit()
        return self.get_approval(approval_id)

    def expire_pending_approvals(
        self,
        *,
        bot_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        node_id: Optional[str] = None,
    ) -> int:
        """批量失效指定回合、Bot 或离线节点下的 pending cli_tool 审批单。"""
        ts = now_ms()
        with self._lock:
            if turn_id:
                cur = self._conn.execute(
                    """
                    UPDATE cli_approvals
                    SET decision = ?, decided_at = ?
                    WHERE decision = 'pending' AND approval_type IN ('cli_tool', 'turn_cancel') AND turn_id = ?
                    """,
                    (ApprovalDecision.EXPIRED.value, ts, turn_id),
                )
            elif bot_id:
                cur = self._conn.execute(
                    """
                    UPDATE cli_approvals
                    SET decision = ?, decided_at = ?
                    WHERE decision = 'pending' AND approval_type = 'cli_tool' AND bot_id = ?
                    """,
                    (ApprovalDecision.EXPIRED.value, ts, bot_id),
                )
            elif node_id:
                cur = self._conn.execute(
                    """
                    UPDATE cli_approvals
                    SET decision = ?, decided_at = ?
                    WHERE decision = 'pending' AND approval_type = 'cli_tool'
                      AND bot_id IN (SELECT bot_id FROM cli_bots WHERE node_id = ?)
                    """,
                    (ApprovalDecision.EXPIRED.value, ts, node_id),
                )
            else:
                return 0
            self._conn.commit()
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Manager Usage & Dashboard Aggregation
    # ------------------------------------------------------------------
    def record_manager_usage(self, *, model_name: str, tokens_used: int = 0, tool_calls: int = 0) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cli_manager_usage (model_name, tokens_used, tool_calls, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (model_name or "unknown", max(0, int(tokens_used or 0)), max(0, int(tool_calls or 0)), now_ms()),
            )
            self._conn.commit()

    def get_dashboard_stats(self, days: int = 7) -> Dict[str, Any]:
        safe_days = max(1, min(int(days or 7), 90))
        since_ms = now_ms() - safe_days * 86_400_000
        with self._lock:
            node_rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM pc_nodes GROUP BY status").fetchall()
            node_counts = {r["status"]: int(r["cnt"]) for r in node_rows}

            bot_rows = self._conn.execute(
                "SELECT status, archived, COUNT(*) AS cnt FROM cli_bots GROUP BY status, archived"
            ).fetchall()
            bot_stats = {"total": 0, "active": 0, "archived": 0, "idle": 0, "running": 0, "waiting_approval": 0, "error": 0}
            for r in bot_rows:
                cnt = int(r["cnt"])
                bot_stats["total"] += cnt
                if r["archived"]:
                    bot_stats["archived"] += cnt
                else:
                    bot_stats["active"] += cnt
                    st = r["status"]
                    if st in bot_stats:
                        bot_stats[st] += cnt

            turn_rows = self._conn.execute(
                """
                SELECT t.status, t.started_at, t.finished_at, b.engine, b.node_id
                FROM cli_turns t
                LEFT JOIN cli_bots b ON t.bot_id = b.bot_id
                WHERE t.started_at >= ?
                """,
                (since_ms,),
            ).fetchall()

            t_total = len(turn_rows)
            t_completed = t_failed = t_cancelled = t_running = 0
            durations: List[int] = []
            by_engine: Dict[str, int] = {}
            by_node: Dict[str, int] = {}
            for r in turn_rows:
                st = r["status"]
                if st == "completed":
                    t_completed += 1
                elif st == "failed":
                    t_failed += 1
                elif st == "cancelled":
                    t_cancelled += 1
                else:
                    t_running += 1
                if r["finished_at"] and r["started_at"] and r["finished_at"] >= r["started_at"]:
                    durations.append(int(r["finished_at"] - r["started_at"]))
                eng = r["engine"] or "unknown"
                by_engine[eng] = by_engine.get(eng, 0) + 1
                nid = r["node_id"] or "unknown"
                by_node[nid] = by_node.get(nid, 0) + 1

            finished_total = t_completed + t_failed + t_cancelled
            success_rate = round((t_completed / finished_total) * 100, 1) if finished_total > 0 else 0.0
            avg_duration_ms = int(sum(durations) / len(durations)) if durations else 0

            mgr_row = self._conn.execute(
                """
                SELECT COUNT(*) AS calls, COALESCE(SUM(tokens_used), 0) AS total_tokens
                FROM cli_manager_usage
                WHERE created_at >= ?
                """,
                (since_ms,),
            ).fetchone()

            pending_approvals = self.list_pending_approvals()

        return {
            "days": safe_days,
            "nodes": {
                "total": sum(node_counts.values()),
                "online": node_counts.get("online", 0),
                "offline": node_counts.get("offline", 0),
            },
            "bots": bot_stats,
            "turns": {
                "total": t_total,
                "completed": t_completed,
                "failed": t_failed,
                "cancelled": t_cancelled,
                "running": t_running,
                "success_rate": success_rate,
                "avg_duration_ms": avg_duration_ms,
                "by_engine": by_engine,
                "by_node": by_node,
            },
            "manager_usage": {
                "calls": int(mgr_row["calls"]) if mgr_row else 0,
                "total_tokens": int(mgr_row["total_tokens"]) if mgr_row else 0,
            },
            "pending_approvals_count": len(pending_approvals),
            "pending_approvals": pending_approvals,
        }
