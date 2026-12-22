"""Sys Ops 备份与云同步单测 (features.sys_ops.backup_service)。"""
import io
import json
import os
import sqlite3
import tarfile
import tempfile
import unittest
import subprocess
import zipfile
from datetime import datetime as real_datetime
from unittest.mock import patch, MagicMock
from lite_agent.features.sys_ops.backup_service import (
    _HEDGEDOC_UPLOADS_DELETE_ONLY_MARKER,
    _HEDGEDOC_UPLOADS_META_FILE,
    _HEDGEDOC_UPLOADS_PENDING_RETRY_MARKER,
    _HEDGEDOC_UPLOADS_UNCHANGED_MARKER,
    _backup_hedgedoc,
    _bdpan_sync_dir,
    _cli_main,
    _commit_hedgedoc_uploads_state,
    _compute_retry_backoff,
    _is_bdpan_transient_gateway_error,
    _list_bdpan_remote_files,
    _compute_uploads_diff,
    _create_meili_dump,
    _clean_meili_dumps_after_archive,
    _get_bdpan_uploaded_registry_path,
    _is_excluded_core_entry,
    _load_bdpan_uploaded_registry,
    _load_hedgedoc_uploads_state,
    _notify_bdpan_auth_expiring,
    _prune_hedgedoc_uploads_archives,
    _prune_remote_hedgedoc_backups,
    _save_hedgedoc_uploads_pending,
    _snapshot_sqlite_db,
    _split_file_if_large,
    _stage_core_backup_tree,
    _write_upload_status,
    check_bdpan_auth_status,
    do_backup,
    do_backup_and_sync,
    restore_hedgedoc_uploads_chain,
)


class TestSysOpsBackup(unittest.TestCase):
    def test_bdpan_sync_dir_retries_on_failure(self):
        """测试单个文件上传在遇到网络抖动失败时具备重试机制并在重试中成功"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            fpath = os.path.join(tmp_dir, "data_test.zip")
            with open(fpath, "w") as f:
                f.write("content")

            upload_calls = 0
            def fake_subprocess_run(cmd, **kwargs):
                nonlocal upload_calls
                mock_res = MagicMock()
                if "ls" in cmd and "--json" in cmd:
                    mock_res.returncode = 0
                    mock_res.stdout = "[]"
                    mock_res.stderr = ""
                    return mock_res
                if "mkdir" in cmd:
                    mock_res.returncode = 0
                    return mock_res
                if "upload" in cmd:
                    upload_calls += 1
                    # upload 第一次失败（模拟504网关超时），第二次重试成功
                    if upload_calls == 1:
                        mock_res.returncode = 1
                        mock_res.stderr = "HTTP 504 Gateway Timeout"
                        mock_res.stdout = ""
                    else:
                        mock_res.returncode = 0
                        mock_res.stderr = ""
                        mock_res.stdout = ""
                return mock_res

            with patch("subprocess.run", side_effect=fake_subprocess_run), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(tmp_dir, "bdpan.log")):
                success, detail = _bdpan_sync_dir(tmp_dir)
                self.assertTrue(success)
                self.assertIn("上传 1 个", detail)
                # 包含 1 次失败 + 1 次重试成功，共 2 次 upload 调用
                self.assertEqual(upload_calls, 2)

    def test_create_meili_dump_locates_by_dump_uid_even_if_newer_dump_exists(self):
        """测试按 details.dumpUid 精准定位，即使目录中存在更新的无关/手工 dump 也不误选、不误删"""
        with tempfile.TemporaryDirectory() as tmp_dumps_dir:
            my_dump = os.path.join(tmp_dumps_dir, "20261109-100000000.dump")
            newer_manual = os.path.join(tmp_dumps_dir, "manual_backup.dump")
            newer_other = os.path.join(tmp_dumps_dir, "20261109-120000000.dump")
            for p in (my_dump, newer_manual, newer_other):
                with open(p, "w") as f:
                    f.write("content")

            mock_resp_task = MagicMock()
            mock_resp_task.read.return_value = b'{"status": "succeeded", "details": {"dumpUid": "20261109-100000000"}}'
            mock_resp_task.__enter__.return_value = mock_resp_task

            mock_resp_trigger = MagicMock()
            mock_resp_trigger.read.return_value = b'{"taskUid": 123}'
            mock_resp_trigger.__enter__.return_value = mock_resp_trigger

            def fake_urlopen(req, **kwargs):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "/dumps" in url:
                    return mock_resp_trigger
                return mock_resp_task

            orig_exists = os.path.exists
            orig_isfile = os.path.isfile
            def fake_exists(p):
                if p == "/home/liteagent/meilisearch/meili_data/dumps":
                    return True
                return orig_exists(p)

            def fake_isfile(p):
                if p == "/home/liteagent/meilisearch/meili_data/dumps/20261109-100000000.dump":
                    return True
                return orig_isfile(p)

            with patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                 patch("time.sleep", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service.load_config", return_value={"meilisearch": {"url": "http://127.0.0.1:7700", "master_key": "k"}}), \
                 patch("lite_agent.features.sys_ops.backup_service.os.path.exists", side_effect=fake_exists), \
                 patch("lite_agent.features.sys_ops.backup_service.os.path.isfile", side_effect=fake_isfile):
                with patch("os.remove") as mock_remove:
                    result = _create_meili_dump()
                    self.assertEqual(result, f"/home/liteagent/meilisearch/meili_data/dumps/20261109-100000000.dump")
                    # 创建阶段绝对不提前删除任何 dump
                    mock_remove.assert_not_called()

    def test_create_meili_dump_returns_none_when_dump_uid_missing_or_file_absent(self):
        """测试当 dumpUid 缺失或文件未生成时，坚决不使用 mtime 兜底选择任意最新 dump，直接返回 None 保留现场"""
        with tempfile.TemporaryDirectory() as tmp_dumps_dir:
            existing_dump = os.path.join(tmp_dumps_dir, "existing_manual.dump")
            with open(existing_dump, "w") as f:
                f.write("manual dump")

            # 场景 A: details.dumpUid 缺失
            mock_resp_task_no_uid = MagicMock()
            mock_resp_task_no_uid.read.return_value = b'{"status": "succeeded", "details": {}}'
            mock_resp_task_no_uid.__enter__.return_value = mock_resp_task_no_uid

            mock_resp_trigger = MagicMock()
            mock_resp_trigger.read.return_value = b'{"taskUid": 123}'
            mock_resp_trigger.__enter__.return_value = mock_resp_trigger

            def fake_urlopen_no_uid(req, **kwargs):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "/dumps" in url:
                    return mock_resp_trigger
                return mock_resp_task_no_uid

            orig_exists = os.path.exists
            with patch("urllib.request.urlopen", side_effect=fake_urlopen_no_uid), \
                 patch("time.sleep", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service.load_config", return_value={"meilisearch": {"url": "http://127.0.0.1:7700", "master_key": "k"}}), \
                 patch("lite_agent.features.sys_ops.backup_service.os.path.exists", side_effect=lambda p: True if p == "/home/liteagent/meilisearch/meili_data/dumps" else orig_exists(p)):
                result = _create_meili_dump()
                # 缺失 dumpUid 时绝不猜选 existing_manual.dump，必须返回 None
                self.assertIsNone(result)

            # 场景 B: details.dumpUid 存在但对应文件未找到
            mock_resp_task_file_missing = MagicMock()
            mock_resp_task_file_missing.read.return_value = b'{"status": "succeeded", "details": {"dumpUid": "missing-uuid"}}'
            mock_resp_task_file_missing.__enter__.return_value = mock_resp_task_file_missing

            def fake_urlopen_file_missing(req, **kwargs):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "/dumps" in url:
                    return mock_resp_trigger
                return mock_resp_task_file_missing

            with patch("urllib.request.urlopen", side_effect=fake_urlopen_file_missing), \
                 patch("time.sleep", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service.load_config", return_value={"meilisearch": {"url": "http://127.0.0.1:7700", "master_key": "k"}}), \
                 patch("lite_agent.features.sys_ops.backup_service.os.path.exists", side_effect=lambda p: True if p == "/home/liteagent/meilisearch/meili_data/dumps" else orig_exists(p)), \
                 patch("lite_agent.features.sys_ops.backup_service.os.path.isfile", return_value=False):
                result = _create_meili_dump()
                # 文件未找到时绝不猜选，必须返回 None
                self.assertIsNone(result)

    def test_clean_meili_dumps_after_archive_only_deletes_current_dump(self):
        """测试归档后清理：仅清理确认由本服务成功归档的当前文件，绝对不触碰其他任何文件"""
        with tempfile.TemporaryDirectory() as tmp_dumps_dir:
            cur_dump = os.path.join(tmp_dumps_dir, "20261109-100000000.dump")
            manual_dump = os.path.join(tmp_dumps_dir, "manual_backup.dump")
            other_api_dump = os.path.join(tmp_dumps_dir, "20261101-030000000.dump")

            for p in (cur_dump, manual_dump, other_api_dump):
                with open(p, "w") as f:
                    f.write("dump")

            _clean_meili_dumps_after_archive(cur_dump)

            # 1. 只有当前已归档 dump 被删除
            self.assertFalse(os.path.exists(cur_dump))
            # 2. 其它任何 dump 坚决不被误删
            self.assertTrue(os.path.exists(manual_dump))
            self.assertTrue(os.path.exists(other_api_dump))

    def test_do_backup_preserves_dump_when_zip_fails(self):
        """测试 ZIP 归档失败时仍保留恢复文件，清单标记失败，不调用清理"""
        with tempfile.TemporaryDirectory() as tmp_backup_dir, \
             tempfile.TemporaryDirectory() as tmp_data_dir:

            fake_dump_file = os.path.join(tmp_data_dir, "20261109-100000000.dump")
            with open(fake_dump_file, "w") as f:
                f.write("raw dump data for recovery")

            def fake_subprocess_run(cmd, **kwargs):
                # 模拟 zip 命令抛出异常，如磁盘满或被杀死
                if "zip" in cmd and "meilisearch" in str(cmd):
                    raise subprocess.CalledProcessError(1, cmd, stderr="Zip failed: disk full")
                mock_res = MagicMock()
                mock_res.returncode = 0
                return mock_res

            with patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=fake_dump_file), \
                 patch("lite_agent.features.sys_ops.backup_service._clean_meili_dumps_after_archive") as mock_clean, \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fake_subprocess_run), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=[]), \
                 patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_backup_dir):

                res = do_backup()
                # 清单不能被标记为 OK
                self.assertNotIn("meilisearch: ✅ OK", res)
                # 原始 dump 文件必须完整保留以供灾难恢复
                self.assertTrue(os.path.exists(fake_dump_file))
                # 归档后清理逻辑绝对不能被调用
                mock_clean.assert_not_called()

    def test_snapshot_sqlite_db_merges_wal_and_passes_quick_check(self):
        """WAL 模式库经在线快照后应合并为可独立恢复的单文件 .db 并通过 quick_check"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            src_db = os.path.join(tmp_dir, "pc_cli.db")
            dst_db = os.path.join(tmp_dir, "staged", "pc_cli.db")

            conn = sqlite3.connect(src_db)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO items (val) VALUES ('wal_committed_row')")
            conn.commit()
            # 故意保持连接打开使 WAL 尚未自动 checkpoint，模拟线上热库
            try:
                res = _snapshot_sqlite_db(src_db, dst_db, busy_timeout_ms=5000, budget_sec=30.0, max_attempts=2)
            finally:
                conn.close()

            self.assertEqual(res["status"], "verified")
            self.assertIsNotNone(res["snapshot_time"])
            self.assertGreater(res["size_bytes"], 0)
            self.assertTrue(os.path.isfile(dst_db))
            self.assertFalse(os.path.exists(dst_db + "-wal"))
            self.assertFalse(os.path.exists(dst_db + "-shm"))

            # 在隔离副本上独立打开验证数据完整
            check_conn = sqlite3.connect(dst_db)
            rows = check_conn.execute("SELECT val FROM items").fetchall()
            check_conn.close()
            self.assertEqual(rows, [("wal_committed_row",)])

    def test_snapshot_sqlite_db_fails_without_hot_copy_on_corrupt_or_budget_exceeded(self):
        """损坏库或超过总预算时必须失败且不残留半成品文件、不降级热拷贝"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_db = os.path.join(tmp_dir, "corrupt.db")
            with open(bad_db, "wb") as f:
                f.write(b"not a valid sqlite database header" * 20)
            dst_bad = os.path.join(tmp_dir, "staged", "corrupt.db")
            res_bad = _snapshot_sqlite_db(bad_db, dst_bad, budget_sec=5.0, max_attempts=2)
            self.assertEqual(res_bad["status"], "failed")
            self.assertFalse(os.path.exists(dst_bad))

            # 模拟单库总预算耗尽（monotonic 跨过 deadline）
            ok_db = os.path.join(tmp_dir, "ok.db")
            c = sqlite3.connect(ok_db)
            c.execute("CREATE TABLE t (x TEXT)")
            c.execute("INSERT INTO t VALUES ('hello')")
            c.commit()
            c.close()
            dst_timeout = os.path.join(tmp_dir, "staged", "ok.db")
            ticks = iter([100.0, 100.0, 200.0, 200.0, 200.0])
            with patch("lite_agent.features.sys_ops.backup_service.time.monotonic", side_effect=lambda: next(ticks, 200.0)):
                res_to = _snapshot_sqlite_db(ok_db, dst_timeout, budget_sec=10.0, max_attempts=2)
            self.assertEqual(res_to["status"], "failed")
            self.assertIn("budget", res_to["error"])
            self.assertFalse(os.path.exists(dst_timeout))

    def test_stage_core_backup_tree_excludes_sidecars_preserves_pre_and_tracks_degraded(self):
        """暂存树排除 WAL/SHM/journal/lock，保留 .pre-*，单库失败时继续备份其他库并记录上次已验证时间"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            billing_dir = os.path.join(tmp_root, "billing")
            tree_dir = os.path.join(tmp_root, "staged")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(billing_dir, exist_ok=True)
            os.makedirs(tree_dir, exist_ok=True)

            # 健康库(WAL) + WAL/SHM 伴随文件 + 孤立 journal + 锁文件 + 0 字节空库 + .pre-* 迁移备份 + 损坏库
            good_db = os.path.join(data_dir, "pc_cli.db")
            c = sqlite3.connect(good_db)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("CREATE TABLE t (id INTEGER)")
            c.execute("INSERT INTO t VALUES (1)")
            c.commit()
            c.close()

            for excluded in ("orphan.db-wal", "orphan.db-shm", "orphan.db-journal", "todos.db.schema.lock"):
                with open(os.path.join(data_dir, excluded), "wb") as f:
                    f.write(b"runtime-sidecar")
            with open(os.path.join(data_dir, "agent.db"), "wb"):
                pass
            with open(os.path.join(data_dir, "todos.db.pre-e1-20261012"), "wb") as f:
                f.write(b"pre-migration-copy")
            with open(os.path.join(data_dir, "broken.db"), "wb") as f:
                f.write(b"corrupt-bytes" * 30)

            self.assertTrue(_is_excluded_core_entry("pc_cli.db-wal"))
            self.assertTrue(_is_excluded_core_entry("personal.md.lock"))
            self.assertFalse(_is_excluded_core_entry("todos.db.pre-e1-20261012"))

            prev = {"data/broken.db": {"status": "verified", "last_verified_at": "2026-11-27 03:00:00"}}
            has_content, snapshots, failed_dbs, non_db = _stage_core_backup_tree(
                base_dir=tmp_root,
                billing_dir=billing_dir,
                tree_dir=tree_dir,
                prev_sqlite_snapshots=prev,
            )

            self.assertTrue(has_content)
            self.assertEqual(snapshots["data/pc_cli.db"]["status"], "verified")
            self.assertEqual(snapshots["data/agent.db"]["status"], "skipped_empty")
            self.assertEqual(snapshots["data/broken.db"]["status"], "failed")
            self.assertEqual(snapshots["data/broken.db"]["last_verified_at"], "2026-11-27 03:00:00")
            self.assertEqual(failed_dbs, ["data/broken.db"])
            self.assertIn("data/todos.db.pre-e1-20261012", non_db)
            self.assertTrue(os.path.isfile(os.path.join(tree_dir, "data", "pc_cli.db")))
            self.assertFalse(os.path.exists(os.path.join(tree_dir, "data", "broken.db")))
            for excluded in ("orphan.db-wal", "orphan.db-shm", "orphan.db-journal", "todos.db.schema.lock"):
                self.assertFalse(os.path.exists(os.path.join(tree_dir, "data", excluded)))

    def test_do_backup_hedgedoc_compose_only_not_ok_and_splits_db_uploads_status(self):
        """HedgeDoc 仅拿到 docker-compose.yml 不得标 OK；db 与 uploads 分别记录状态与上次成功时间"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            os.makedirs(data_dir, exist_ok=True)
            status_file = os.path.join(data_dir, "backup_status.json")
            with open(status_file, "w", encoding="utf-8") as sf:
                json.dump(
                    {"hedgedoc_status": {"db": {"status": "OK", "last_ok_time": "2026-11-27 03:00:00"},
                                         "uploads": {"status": "OK", "last_ok_time": "2026-11-23 03:00:00"}}},
                    sf,
                )

            hd_tmp = os.path.join(tmp_root, "hedgedoc_backup_case1")
            os.makedirs(hd_tmp, exist_ok=True)
            compose_only = os.path.join(hd_tmp, "docker-compose.yml")
            with open(compose_only, "w", encoding="utf-8") as f:
                f.write("version: '3'\n")

            def fake_run(cmd, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "zip":
                    zip_out = cmd[2]
                    with open(zip_out, "wb") as zf:
                        zf.write(b"PK\x05\x06" + b"\x00" * 18)
                res = MagicMock()
                res.returncode = 0
                res.stdout = ""
                return res

            # Case 1: 仅返回 docker-compose.yml（无 hedgedoc_db.sql）-> 严禁标 OK
            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "no_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fake_run), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=[compose_only]):
                report1 = do_backup()

            self.assertNotIn("hedgedoc: ✅ OK", report1)
            self.assertIn("hedgedoc_db: ⚠️ Failed", report1)
            saved1 = json.loads(open(status_file, "r", encoding="utf-8").read())
            self.assertTrue(saved1["backup_checklist"]["hedgedoc_db"].startswith("Failed"))
            self.assertEqual(saved1["hedgedoc_status"]["db"]["last_ok_time"], "2026-11-27 03:00:00")
            self.assertEqual(saved1["hedgedoc_status"]["uploads"]["last_ok_time"], "2026-11-23 03:00:00")

            # Case 2: 非每月 1 日且成功拿到非空 hedgedoc_db.sql，uploads 无变更 -> hedgedoc_db OK，hedgedoc_uploads Skipped (no changes) 并保留上次成功时间
            hd_tmp2 = os.path.join(tmp_root, "hedgedoc_backup_case2")
            os.makedirs(hd_tmp2, exist_ok=True)
            db_sql = os.path.join(hd_tmp2, "hedgedoc_db.sql")
            with open(db_sql, "w", encoding="utf-8") as f:
                f.write("-- pg_dump content\n")
            unchanged_marker = os.path.join(hd_tmp2, _HEDGEDOC_UPLOADS_UNCHANGED_MARKER)
            with open(unchanged_marker, "w", encoding="utf-8") as f:
                f.write("unchanged\n")
            meta_json = os.path.join(hd_tmp2, _HEDGEDOC_UPLOADS_META_FILE)
            with open(meta_json, "w", encoding="utf-8") as f:
                json.dump({"mode": "unchanged", "changed_count": 0, "deleted_files": []}, f)

            class FakeTuesday(real_datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls(2026, 11, 24, 3, 0, 0)

                @classmethod
                def today(cls):
                    return cls(2026, 11, 24, 3, 0, 0)

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "no_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fake_run), \
                 patch("lite_agent.features.sys_ops.backup_service.datetime", FakeTuesday), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=[db_sql, unchanged_marker, meta_json]) as mock_hd:
                report2 = do_backup()

            mock_hd.assert_called_once_with(include_uploads=True)
            self.assertIn("hedgedoc_db: ✅ OK", report2)
            self.assertIn("hedgedoc_uploads: ✅ Skipped (no changes)", report2)
            self.assertTrue(report2.startswith("⚠️"))
            saved2 = json.loads(open(status_file, "r", encoding="utf-8").read())
            self.assertEqual(saved2["hedgedoc_status"]["db"]["status"], "OK")
            self.assertEqual(saved2["hedgedoc_status"]["uploads"]["status"], "Skipped (no changes)")
            self.assertEqual(saved2["hedgedoc_status"]["uploads"]["last_ok_time"], "2026-11-23 03:00:00")

    def test_do_backup_preserves_previous_archive_on_zip_failure_and_degraded_core(self):
        """P1 回归：ZIP 失败不删旧归档、不推进 last_verified_at；降级成功时保留失败库仍依赖的上一份归档"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            old_archive_name = "data_20261127_030000.zip"
            old_archive_path = os.path.join(backup_dir, old_archive_name)
            with open(old_archive_path, "wb") as f:
                f.write(b"previous-good-archive")

            good_db = os.path.join(data_dir, "pc_cli.db")
            c = sqlite3.connect(good_db)
            c.execute("CREATE TABLE t (id INTEGER)")
            c.execute("INSERT INTO t VALUES (1)")
            c.commit()
            c.close()

            bad_db = os.path.join(data_dir, "broken.db")
            with open(bad_db, "wb") as f:
                f.write(b"not-a-db" * 20)

            status_file = os.path.join(data_dir, "backup_status.json")
            with open(status_file, "w", encoding="utf-8") as sf:
                json.dump(
                    {
                        "sqlite_snapshots": {
                            "data/pc_cli.db": {
                                "status": "verified",
                                "last_verified_at": "2026-11-27 03:00:00",
                                "last_verified_archive": old_archive_name,
                            },
                            "data/broken.db": {
                                "status": "verified",
                                "last_verified_at": "2026-11-27 03:00:00",
                                "last_verified_archive": old_archive_name,
                            },
                        }
                    },
                    sf,
                )

            # 1) data zip 打包失败：旧归档必须保留，pc_cli.db 的 last_verified_at 绝不能提前推进
            def fail_data_zip(cmd, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "zip" and "data_" in cmd[2]:
                    raise subprocess.CalledProcessError(1, cmd, stderr="disk full")
                res = MagicMock()
                res.returncode = 0
                res.stdout = ""
                return res

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "no_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fail_data_zip), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=[]):
                do_backup()

            self.assertTrue(os.path.exists(old_archive_path), "old archive must NOT be deleted when new zip fails")
            saved_fail = json.loads(open(status_file, "r", encoding="utf-8").read())
            self.assertEqual(saved_fail["sqlite_snapshots"]["data/pc_cli.db"]["last_verified_at"], "2026-11-27 03:00:00")
            self.assertEqual(saved_fail["sqlite_snapshots"]["data/pc_cli.db"]["last_verified_archive"], old_archive_name)

            # 2) data zip 打包成功但处于降级态（broken.db 失败）：pc_cli.db 推进到新归档，old_archive 因被 broken.db 依赖必须继续保留
            def ok_zip(cmd, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "zip":
                    with open(cmd[2], "wb") as zf:
                        zf.write(b"PK\x05\x06" + b"\x00" * 18)
                res = MagicMock()
                res.returncode = 0
                res.stdout = ""
                return res

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "no_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=ok_zip), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=[]):
                report_deg = do_backup()

            self.assertTrue(report_deg.startswith("⚠️"), f"missing/degraded items must trigger warning header: {report_deg}")
            self.assertTrue(os.path.exists(old_archive_path), "previous archive still referenced by failed DB must be retained")
            saved_deg = json.loads(open(status_file, "r", encoding="utf-8").read())
            self.assertNotEqual(saved_deg["sqlite_snapshots"]["data/pc_cli.db"]["last_verified_archive"], old_archive_name)
            self.assertEqual(saved_deg["sqlite_snapshots"]["data/broken.db"]["last_verified_archive"], old_archive_name)
            self.assertEqual(saved_deg["sqlite_snapshots"]["data/broken.db"]["last_verified_at"], "2026-11-27 03:00:00")

    def test_snapshot_sqlite_db_enforces_budget_during_quick_check(self):
        """P2 回归：quick_check 阶段超预算也必须被判定失败，不得返回 verified"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ok_db = os.path.join(tmp_dir, "ok.db")
            c = sqlite3.connect(ok_db)
            c.execute("CREATE TABLE t (x TEXT)")
            c.execute("INSERT INTO t VALUES ('hello')")
            c.commit()
            c.close()
            dst_db = os.path.join(tmp_dir, "staged", "ok.db")
            # 1: deadline=100+10, 2: attempt check, 3: backup progress, 4: before quick_check, 5+: during/after quick_check -> 200.0 超时
            ticks = iter([100.0, 100.0, 101.0, 102.0, 200.0, 200.0, 200.0])
            with patch("lite_agent.features.sys_ops.backup_service.time.monotonic", side_effect=lambda: next(ticks, 200.0)):
                res = _snapshot_sqlite_db(ok_db, dst_db, budget_sec=10.0, max_attempts=1)
            self.assertEqual(res["status"], "failed")
            self.assertFalse(os.path.exists(dst_db))

    def test_do_backup_reconciles_missing_previously_tracked_db_and_prunes_only_after_status_persist(self):
        """P1 回归：本轮未发现的既有库标为 missing 并保留其归档引用；状态原子持久化失败时不清理任何旧归档"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            old_archive_name = "data_20261127_030000.zip"
            old_archive_path = os.path.join(backup_dir, old_archive_name)
            with open(old_archive_path, "wb") as f:
                f.write(b"contains-statements-db")

            good_db = os.path.join(data_dir, "pc_cli.db")
            c = sqlite3.connect(good_db)
            c.execute("CREATE TABLE t (id INTEGER)")
            c.execute("INSERT INTO t VALUES (1)")
            c.commit()
            c.close()

            status_file = os.path.join(data_dir, "backup_status.json")
            with open(status_file, "w", encoding="utf-8") as sf:
                json.dump(
                    {
                        "sqlite_snapshots": {
                            "data/pc_cli.db": {
                                "status": "verified",
                                "last_verified_at": "2026-11-27 03:00:00",
                                "last_verified_archive": old_archive_name,
                            },
                            "statements.db": {
                                "status": "verified",
                                "last_verified_at": "2026-11-27 03:00:00",
                                "last_verified_archive": old_archive_name,
                            },
                        }
                    },
                    sf,
                )

            def ok_zip(cmd, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "zip":
                    with open(cmd[2], "wb") as zf:
                        zf.write(b"PK\x05\x06" + b"\x00" * 18)
                res = MagicMock()
                res.returncode = 0
                res.stdout = ""
                return res

            # 1) statements.db 所在目录未挂载（本轮未发现）-> 必须标为 missing、Core 降级、且保留 old_archive_path
            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "unmounted_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=ok_zip), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=[]):
                report = do_backup()

            self.assertIn("Degraded", report)
            self.assertTrue(os.path.exists(old_archive_path), "old archive referenced by missing statements.db must NOT be pruned")
            saved = json.loads(open(status_file, "r", encoding="utf-8").read())
            self.assertEqual(saved["sqlite_snapshots"]["statements.db"]["status"], "missing")
            self.assertEqual(saved["sqlite_snapshots"]["statements.db"]["last_verified_archive"], old_archive_name)
            self.assertEqual(saved["sqlite_snapshots"]["statements.db"]["last_verified_at"], "2026-11-27 03:00:00")

            # 2) 若 backup_status.json 原子替换前崩溃（os.replace 抛异常），任何旧归档都不得提前被删
            old_rsslite = os.path.join(backup_dir, "rsslite_20261127_030000.zip")
            with open(old_rsslite, "wb") as f:
                f.write(b"old-rsslite")
            fake_mongo_dir = os.path.join(tmp_root, "mongo_tmp")
            os.makedirs(fake_mongo_dir, exist_ok=True)
            fake_mongo_file = os.path.join(fake_mongo_dir, "rsslite.gz")
            with open(fake_mongo_file, "wb") as f:
                f.write(b"new-rsslite")

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "unmounted_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=ok_zip), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=fake_mongo_file), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=[]), \
                 patch("lite_agent.features.sys_ops.backup_service.os.replace", side_effect=OSError("simulated crash before status publish")):
                with self.assertRaises(OSError):
                    do_backup()

            self.assertTrue(os.path.exists(old_rsslite), "old archive must NOT be pruned if status persistence fails")

    def test_upload_status_isolated_from_backup_status_and_guarded_by_batch_id(self):
        """P1 回归：上传状态独立写入 backup_upload_status.json，绝不修改 backup_status.json，且旧批次回调不覆盖新批次"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            os.makedirs(data_dir, exist_ok=True)
            status_file = os.path.join(data_dir, "backup_status.json")
            upload_status_file = os.path.join(data_dir, "backup_upload_status.json")

            sentinel_manifest = {
                "backup_batch_id": "20261128_030000",
                "sqlite_snapshots": {"statements.db": {"status": "missing", "last_verified_archive": "data_old.zip"}},
            }
            with open(status_file, "w", encoding="utf-8") as sf:
                json.dump(sentinel_manifest, sf)
            before_raw = open(status_file, "r", encoding="utf-8").read()

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("lite_agent.features.sys_ops.backup_service.do_backup", return_value="⚠️ 备份完成（存在降级、缺失或失败项）"), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.Popen") as mock_popen:
                res = do_backup_and_sync()

            self.assertIn("后台上传进行中", res)
            mock_popen.assert_called_once()
            # backup_status.json 必须一字未改
            self.assertEqual(open(status_file, "r", encoding="utf-8").read(), before_raw)
            # 独立上传状态文件记录了对应批次的 uploading
            up1 = json.loads(open(upload_status_file, "r", encoding="utf-8").read())
            self.assertEqual(up1["backup_batch_id"], "20261128_030000")
            self.assertEqual(up1["status"], "uploading")

            # 新批次 20261129_030000 开始上传后，旧批次 20261128_030000 的迟到完成回调必须被丢弃
            self.assertTrue(_write_upload_status(upload_status_file, "20261129_030000", status="uploading"))
            self.assertFalse(
                _write_upload_status(
                    upload_status_file,
                    "20261128_030000",
                    status="failed",
                    error_message="stale failure",
                    completion_time="2026-11-29 03:01:00",
                )
            )
            up2 = json.loads(open(upload_status_file, "r", encoding="utf-8").read())
            self.assertEqual(up2["backup_batch_id"], "20261129_030000")
            self.assertEqual(up2["status"], "uploading")

            # 当前新批次 20261129_030000 完成回调正常写入
            self.assertTrue(
                _write_upload_status(
                    upload_status_file,
                    "20261129_030000",
                    status="success",
                    completion_time="2026-11-29 03:05:00",
                )
            )
            up3 = json.loads(open(upload_status_file, "r", encoding="utf-8").read())
            self.assertEqual(up3["status"], "success")
            self.assertEqual(up3["completion_time"], "2026-11-29 03:05:00")

    def test_hedgedoc_uploads_diff_algorithm_and_deferred_commit(self):
        """验证 HedgeDoc uploads 差异对比与延后提交：未完成全部上传前绝不提前推进已同步基线"""
        synced = {
            "a.png": {"size": 100, "mtime": 1000},
            "b.png": {"size": 200, "mtime": 1000},
            "old.png": {"size": 300, "mtime": 900},
        }
        current = {
            "a.png": {"size": 100, "mtime": 1000},       # 未变化
            "b.png": {"size": 250, "mtime": 1005},       # 大小/mtime 变化
            "new.pdf": {"size": 500, "mtime": 1100},     # 新增
        }
        changed, deleted = _compute_uploads_diff(current, synced)
        self.assertEqual(changed, ["b.png", "new.pdf"])
        self.assertEqual(deleted, ["old.png"])

        with tempfile.TemporaryDirectory() as tmp_dir:
            state_file = os.path.join(tmp_dir, "hedgedoc_uploads_state.json")
            # 先写入旧基线
            _save_hedgedoc_uploads_pending(
                state_file,
                batch_id="20261207_030000",
                mode="full",
                inventory=synced,
                archive_names=["hedgedoc_uploads_20261207_030000.zip.part_001"],
                changed_count=3,
                deleted_files=[],
            )
            self.assertTrue(
                _commit_hedgedoc_uploads_state(
                    state_file,
                    uploaded_or_skipped_names={"hedgedoc_uploads_20261207_030000.zip.part_001"},
                )
            )
            # 新批次差异写入 pending
            _save_hedgedoc_uploads_pending(
                state_file,
                batch_id="20261214_030000",
                mode="diff",
                inventory=current,
                archive_names=[
                    "hedgedoc_uploads_diff_20261214_030000.zip.part_001",
                    "hedgedoc_uploads_diff_20261214_030000.zip.part_002",
                ],
                changed_count=2,
                deleted_files=["old.png"],
            )
            # 仅上传成功 part_001 时绝不推进基线
            self.assertFalse(
                _commit_hedgedoc_uploads_state(
                    state_file,
                    uploaded_or_skipped_names={"hedgedoc_uploads_diff_20261214_030000.zip.part_001"},
                )
            )
            st_mid = _load_hedgedoc_uploads_state(state_file)
            self.assertEqual(st_mid["files"], synced)
            self.assertEqual(st_mid["last_batch_id"], "20261207_030000")

            # 两个分卷都成功后正式推进基线，保留原 baseline_batch_id
            self.assertTrue(
                _commit_hedgedoc_uploads_state(
                    state_file,
                    uploaded_or_skipped_names={
                        "hedgedoc_uploads_diff_20261214_030000.zip.part_001",
                        "hedgedoc_uploads_diff_20261214_030000.zip.part_002",
                    },
                )
            )
            st_final = _load_hedgedoc_uploads_state(state_file)
            self.assertEqual(st_final["baseline_batch_id"], "20261207_030000")
            self.assertEqual(st_final["last_mode"], "diff")
            self.assertEqual(st_final["last_batch_id"], "20261214_030000")
            self.assertEqual(st_final["files"], current)
            self.assertNotIn("pending", st_final)

    def test_split_file_if_large_and_bdpan_sync_parts(self):
        """验证超大归档自动分卷、重组字节一致，且 _bdpan_sync_dir 正确归类上传并提交基线"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            big_zip = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip")
            payload = (b"ABCDEF1234567890" * 200) + b"TAIL"  # 3204 bytes
            with open(big_zip, "wb") as f:
                f.write(payload)

            parts = _split_file_if_large(big_zip, chunk_size_bytes=1200)
            self.assertEqual(len(parts), 3)
            self.assertFalse(os.path.exists(big_zip))
            self.assertEqual(
                [os.path.basename(p) for p in parts],
                [
                    "hedgedoc_uploads_20261214_030000.zip.part_001",
                    "hedgedoc_uploads_20261214_030000.zip.part_002",
                    "hedgedoc_uploads_20261214_030000.zip.part_003",
                ],
            )
            merged = b"".join(open(p, "rb").read() for p in parts)
            self.assertEqual(merged, payload)

            state_file = os.path.join(data_dir, "hedgedoc_uploads_state.json")
            _save_hedgedoc_uploads_pending(
                state_file,
                batch_id="20261214_030000",
                mode="full",
                inventory={"img.png": {"size": 3204, "mtime": 1234}},
                archive_names=[os.path.basename(p) for p in parts],
                changed_count=1,
                deleted_files=[],
            )

            uploaded_remote_paths = []
            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1] == "ls" and "--json" in cmd:
                    res.stdout = "[]"
                elif cmd[1] == "ls":
                    res.stdout = "目录 0 B 2026-12-13 hedgedoc\n"
                elif cmd[1] == "upload":
                    uploaded_remote_paths.append(cmd[3])
                    res.stdout = "ok"
                else:
                    res.stdout = ""
                return res

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_run), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok, detail = _bdpan_sync_dir(backup_dir)

            self.assertTrue(ok)
            self.assertIn("上传 3 个", detail)
            self.assertEqual(
                uploaded_remote_paths,
                [
                    "lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_001",
                    "lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_002",
                    "lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_003",
                ],
            )
            st = _load_hedgedoc_uploads_state(state_file)
            self.assertEqual(st.get("last_batch_id"), "20261214_030000")
            self.assertEqual(st.get("files"), {"img.png": {"size": 3204, "mtime": 1234}})

    def test_bdpan_sync_skips_existing_mkdir_and_uses_rate_limit_backoff(self):
        """验证按需建目录（ls 命中时不盲调 mkdir）与 403 限流指数退避（30s -> 120s）"""
        self.assertEqual(_compute_retry_backoff(0, 'Get "https://pan.baidu.com/403.html": stopped after 10 redirects'), 30.0)
        self.assertEqual(_compute_retry_backoff(1, 'Get "https://pan.baidu.com/403.html": stopped after 10 redirects'), 120.0)
        self.assertEqual(_compute_retry_backoff(0, "HTTP 504 Gateway Timeout"), 10.0)
        self.assertEqual(_compute_retry_backoff(1, "HTTP 504 Gateway Timeout"), 30.0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            fpath = os.path.join(tmp_dir, "halo_20261213_030000.zip")
            with open(fpath, "wb") as f:
                f.write(b"halo-data")

            mkdir_calls = []
            sleep_calls = []
            attempts = 0

            def fake_run(cmd, **kwargs):
                nonlocal attempts
                res = MagicMock()
                if cmd[1] == "ls" and "--json" in cmd:
                    res.returncode = 0
                    res.stdout = "[]"
                    res.stderr = ""
                elif cmd[1] == "ls":
                    res.returncode = 0
                    res.stdout = "目录 0 B halo\n目录 0 B data\n"
                    res.stderr = ""
                elif cmd[1] == "mkdir":
                    mkdir_calls.append(cmd[2])
                    res.returncode = 0
                    res.stdout = ""
                    res.stderr = ""
                elif cmd[1] == "upload":
                    attempts += 1
                    res.returncode = 1
                    res.stdout = ""
                    res.stderr = 'Get "https://pan.baidu.com/403.html": stopped after 10 redirects'
                return res

            with patch("subprocess.run", side_effect=fake_run), \
                 patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)), \
                 patch("shutil.which", return_value="/fake/bdpan"), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(tmp_dir, "bdpan.log")):
                ok, detail = _bdpan_sync_dir(tmp_dir)

            self.assertFalse(ok)
            self.assertEqual(mkdir_calls, [])  # halo 目录已在 ls 中存在，0 次 mkdir
            self.assertEqual(attempts, 3)
            self.assertEqual(sleep_calls, [30.0, 120.0])

    def test_check_bdpan_auth_status_and_expiry_alert(self):
        """验证 bdpan 凭证剩余有效期解析、临期/失效判断与每日去重告警"""
        def _run_with_stdout(stdout_text, returncode=0):
            res = MagicMock()
            res.returncode = returncode
            res.stdout = stdout_text
            res.stderr = ""
            return res

        # 1. 正常 27 天 7 小时
        with patch("subprocess.run", return_value=_run_with_stdout("✓ 已登录\n用户名: chenli_space\nToken 有效 (27 天 7 小时)\n")):
            info_ok = check_bdpan_auth_status(warn_days=5, bdpan_bin="/fake/bdpan")
        self.assertEqual(info_ok["status"], "ok")
        self.assertTrue(info_ok["logged_in"])
        self.assertEqual(info_ok["username"], "chenli_space")
        self.assertFalse(info_ok["needs_warning"])
        self.assertAlmostEqual(info_ok["remaining_days"], 27.29, places=2)

        # 2. 临期 3 天 12 小时 (< 5 天)
        with patch("subprocess.run", return_value=_run_with_stdout("✓ 已登录\n用户名: chenli_space\nToken 有效 (3 天 12 小时)\n")):
            info_warn = check_bdpan_auth_status(warn_days=5, bdpan_bin="/fake/bdpan")
        self.assertEqual(info_warn["status"], "expiring_soon")
        self.assertTrue(info_warn["needs_warning"])
        self.assertAlmostEqual(info_warn["remaining_days"], 3.5, places=2)

        # 3. 失效 / 需要 --auth-confirmed
        with patch("subprocess.run", return_value=_run_with_stdout("授权前请先确认安全须知，请添加 --auth-confirmed", returncode=1)):
            info_exp = check_bdpan_auth_status(warn_days=5, bdpan_bin="/fake/bdpan")
        self.assertEqual(info_exp["status"], "expired")
        self.assertFalse(info_exp["logged_in"])
        self.assertTrue(info_exp["needs_warning"])

        # 4. 每日去重告警（IM 主告警 + 邮件副通道，且在 DRILL_MODE 下拦截）
        with tempfile.TemporaryDirectory() as tmp_dir:
            alert_state = os.path.join(tmp_dir, "auth_alert_state.json")
            with patch("lite_agent.integrations.notifications.send_im_alert", return_value=True) as mock_im, \
                 patch("lite_agent.integrations.smtp.client.send_email_delivery", return_value="smtp") as mock_send, \
                 patch.dict(os.environ, {"DRILL_MODE": "0"}, clear=False):
                self.assertTrue(_notify_bdpan_auth_expiring(info_warn, alert_state_file=alert_state))
                # 同一天第二次应去重跳过
                self.assertFalse(_notify_bdpan_auth_expiring(info_warn, alert_state_file=alert_state))
                self.assertEqual(mock_im.call_count, 1)
                self.assertEqual(mock_send.call_count, 1)

            with patch("lite_agent.integrations.notifications.send_im_alert", return_value=True) as mock_im2, \
                 patch("lite_agent.integrations.smtp.client.send_email_delivery", return_value="smtp") as mock_send2, \
                 patch.dict(os.environ, {"DRILL_MODE": "1"}, clear=False):
                self.assertFalse(_notify_bdpan_auth_expiring(info_warn, alert_state_file=os.path.join(tmp_dir, "a2.json")))
                self.assertEqual(mock_im2.call_count, 0)
                self.assertEqual(mock_send2.call_count, 0)

    def test_hedgedoc_monthly_full_on_first_day_and_daily_diff_and_delete_only(self):
        """验证 HedgeDoc uploads 每月 1 日全量、同日重跑不重复全量、非 1 日增量/无变更跳过/仅删除产出清单包"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)
            state_file = os.path.join(data_dir, "hedgedoc_uploads_state.json")

            inv_dec = {"a.png": {"size": 100, "mtime": 1000}, "b.png": {"size": 200, "mtime": 1000}}
            with open(state_file, "w", encoding="utf-8") as sf:
                json.dump(
                    {
                        "baseline_batch_id": "20261214_030000",
                        "last_mode": "full",
                        "last_batch_id": "20261214_030000",
                        "files": inv_dec,
                    },
                    sf,
                )

            docker_tar_calls = []

            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                res.stdout = ""
                if "pg_dump" in cmd:
                    stdout = kwargs.get("stdout")
                    if stdout:
                        stdout.write("-- sql\n")
                elif "tar" in cmd:
                    docker_tar_calls.append(cmd)
                    # 提取挂载的 tmp_dir 并写入对应 tar.gz
                    tmp_mount = next(c.split(":")[0] for c in cmd if ":/backup" in c)
                    tar_name = "hedgedoc_uploads_diff.tar.gz" if "hedgedoc_uploads_diff.tar.gz" in " ".join(cmd) else "hedgedoc_uploads.tar.gz"
                    with open(os.path.join(tmp_mount, tar_name), "wb") as tf:
                        tf.write(b"fake-tar-bytes")
                return res

            # 1) 每月 1 日 (2027-01-01)：即便已有上月基线，仍触发全量基线打包，且使用 -C /data .
            with patch("lite_agent.features.sys_ops.backup_service._scan_hedgedoc_uploads_inventory", return_value=inv_dec), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fake_run), \
                 patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", os.path.join(tmp_root, "no_compose")):
                res_jan1 = _backup_hedgedoc(include_uploads=True, now=real_datetime(2027, 1, 1, 3, 0, 0), base_dir=tmp_root, backup_dir=backup_dir)

            basenames_1 = {os.path.basename(p) for p in res_jan1}
            self.assertIn("hedgedoc_uploads.tar.gz", basenames_1)
            self.assertIn("hedgedoc_db.sql", basenames_1)
            self.assertIn("-C", docker_tar_calls[-1])
            meta_1 = json.loads(open(next(p for p in res_jan1 if p.endswith(_HEDGEDOC_UPLOADS_META_FILE)), "r", encoding="utf-8").read())
            self.assertEqual(meta_1["mode"], "full")
            self.assertEqual(meta_1["tar_layout"], "relative")

            # 模拟 Jan 1 全量已提交
            _save_hedgedoc_uploads_pending(
                state_file,
                batch_id="20270101_030000",
                mode="full",
                inventory=inv_dec,
                archive_names=["hedgedoc_uploads_20270101_030000.zip"],
                changed_count=2,
                deleted_files=[],
            )
            self.assertTrue(_commit_hedgedoc_uploads_state(state_file, uploaded_or_skipped_names={"hedgedoc_uploads_20270101_030000.zip"}))

            # 2) 同日 (2027-01-01 14:00) 再次运行且无变更 -> 不重复全量，返回 unchanged 跳过打包
            docker_tar_calls.clear()
            with patch("lite_agent.features.sys_ops.backup_service._scan_hedgedoc_uploads_inventory", return_value=inv_dec), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fake_run), \
                 patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", os.path.join(tmp_root, "no_compose")):
                res_same_day = _backup_hedgedoc(include_uploads=True, now=real_datetime(2027, 1, 1, 14, 0, 0), base_dir=tmp_root, backup_dir=backup_dir)
            self.assertEqual(docker_tar_calls, [])
            self.assertIn(_HEDGEDOC_UPLOADS_UNCHANGED_MARKER, {os.path.basename(p) for p in res_same_day})

            # 3) 次日 (2027-01-02) 新增 1 个文件 -> 触发增量打包并携带 baseline/parent_batch_id
            inv_jan2 = {**inv_dec, "c.jpg": {"size": 300, "mtime": 2000}}
            with patch("lite_agent.features.sys_ops.backup_service._scan_hedgedoc_uploads_inventory", return_value=inv_jan2), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fake_run), \
                 patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", os.path.join(tmp_root, "no_compose")):
                res_jan2 = _backup_hedgedoc(include_uploads=True, now=real_datetime(2027, 1, 2, 3, 0, 0), base_dir=tmp_root, backup_dir=backup_dir)
            self.assertIn("hedgedoc_uploads_diff.tar.gz", {os.path.basename(p) for p in res_jan2})
            meta_2 = json.loads(open(next(p for p in res_jan2 if p.endswith(_HEDGEDOC_UPLOADS_META_FILE)), "r", encoding="utf-8").read())
            self.assertEqual(meta_2["mode"], "diff")
            self.assertEqual(meta_2["baseline_batch_id"], "20270101_030000")
            self.assertEqual(meta_2["parent_batch_id"], "20270101_030000")
            self.assertEqual(meta_2["changed_files"], ["c.jpg"])

            # 4) 仅删除文件（0 新增/修改，1 删除）-> 不调用 docker tar，但产出 delete_only 标记与删除清单
            docker_tar_calls.clear()
            inv_del_only = {"a.png": {"size": 100, "mtime": 1000}}
            with patch("lite_agent.features.sys_ops.backup_service._scan_hedgedoc_uploads_inventory", return_value=inv_del_only), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fake_run), \
                 patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", os.path.join(tmp_root, "no_compose")):
                res_del = _backup_hedgedoc(include_uploads=True, now=real_datetime(2027, 1, 3, 3, 0, 0), base_dir=tmp_root, backup_dir=backup_dir)
            self.assertEqual(docker_tar_calls, [])
            self.assertIn(_HEDGEDOC_UPLOADS_DELETE_ONLY_MARKER, {os.path.basename(p) for p in res_del})
            meta_del = json.loads(open(next(p for p in res_del if p.endswith(_HEDGEDOC_UPLOADS_META_FILE)), "r", encoding="utf-8").read())
            self.assertEqual(meta_del["mode"], "diff")
            self.assertFalse(meta_del["has_tar"])
            self.assertEqual(meta_del["deleted_files"], ["b.png"])

    def test_bdpan_sync_dedup_skips_uploaded_parts_and_retries_only_failed_parts(self):
        """验证持久化去重清单：已传分卷永久跳过、仅重试失败分卷、内容篡改时拒绝跳过"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
            p2 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_002")
            p3 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_003")
            mf = os.path.join(backup_dir, "manifest_20261214_030000.json")
            for p, content in ((p1, b"PART1-DATA"), (p2, b"PART2-DATA"), (p3, b"PART3-DATA"), (mf, b'{"batch_id":"20261214_030000"}')):
                with open(p, "wb") as f:
                    f.write(content)

            state_file = os.path.join(data_dir, "hedgedoc_uploads_state.json")
            _save_hedgedoc_uploads_pending(
                state_file,
                batch_id="20261214_030000",
                mode="full",
                inventory={"x.png": {"size": 30, "mtime": 100}},
                archive_names=[os.path.basename(p1), os.path.basename(p2), os.path.basename(p3)],
                changed_count=1,
                deleted_files=[],
            )

            # Run 1: part_001 与 part_003 成功，part_002 失败
            run1_uploads = []

            def fake_run1(cmd, **kwargs):
                res = MagicMock()
                res.stdout = ""
                res.stderr = ""
                if cmd[1] == "ls" and "--json" in cmd:
                    res.returncode = 0
                    res.stdout = "[]"
                elif cmd[1] == "ls" and len(cmd) == 3:
                    res.returncode = 0
                    res.stdout = "目录 0 B hedgedoc\n目录 0 B manifest\n"
                elif cmd[1] == "upload":
                    fname = os.path.basename(cmd[2])
                    run1_uploads.append(fname)
                    if fname.endswith("part_002"):
                        res.returncode = 1
                        res.stderr = "HTTP 504 Gateway Timeout"
                    else:
                        res.returncode = 0
                else:
                    res.returncode = 1
                return res

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_run1), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok1, detail1 = _bdpan_sync_dir(backup_dir)

            self.assertFalse(ok1)
            self.assertIn("part_002", detail1)
            # part_001 和 part_003 已立即落盘至去重清单，但 pending 尚未提交，manifest 未上传
            reg_path = _get_bdpan_uploaded_registry_path(tmp_root)
            reg1 = _load_bdpan_uploaded_registry(reg_path)
            self.assertIn("lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_001", reg1["files"])
            self.assertIn("lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_003", reg1["files"])
            self.assertNotIn("lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_002", reg1["files"])
            self.assertNotIn("manifest_20261214_030000.json", run1_uploads)
            self.assertIn("pending", _load_hedgedoc_uploads_state(state_file))

            # Run 2: 仅重试失败的 part_002（part_001/part_003 零上传调用！），完成后提交基线并上传 manifest
            run2_uploads = []

            def fake_run2(cmd, **kwargs):
                res = MagicMock()
                res.stdout = ""
                res.stderr = ""
                if cmd[1] == "ls" and "--json" in cmd:
                    res.returncode = 0
                    res.stdout = "[]"
                elif cmd[1] == "ls" and len(cmd) == 3:
                    res.returncode = 0
                    res.stdout = "目录 0 B hedgedoc\n目录 0 B manifest\n"
                elif cmd[1] == "upload":
                    run2_uploads.append(os.path.basename(cmd[2]))
                    res.returncode = 0
                else:
                    res.returncode = 1
                return res

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_run2), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok2, detail2 = _bdpan_sync_dir(backup_dir)

            self.assertTrue(ok2)
            self.assertEqual(run2_uploads, ["hedgedoc_uploads_20261214_030000.zip.part_002", "manifest_20261214_030000.json"])
            self.assertIn("跳过 2 个", detail2)
            st2 = _load_hedgedoc_uploads_state(state_file)
            self.assertNotIn("pending", st2)
            self.assertEqual(st2["baseline_batch_id"], "20261214_030000")
            self.assertEqual(len(st2["chains"]), 1)

            # Run 3: 全部已上传，再次运行应 0 次 upload
            run3_uploads = []
            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=lambda cmd, **kw: (run3_uploads.append(os.path.basename(cmd[2])) if cmd[1] == "upload" else None) or MagicMock(returncode=0 if (cmd[1] == "ls" and len(cmd) == 3) else 1, stdout="hedgedoc manifest" if cmd[1] == "ls" else "", stderr="")), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok3, detail3 = _bdpan_sync_dir(backup_dir)
            self.assertTrue(ok3)
            self.assertEqual(run3_uploads, [])
            self.assertIn("上传 0 个，跳过 4 个", detail3)

            # Run 4: 若本地分卷内容改变（同等大小但 SHA-256 不同），即便远端 ls --json 返回同名等长文件，
            # 也必须 Fail-Closed 拒绝跳过/补登/覆盖，阻断 manifest 发布与远端清理，且不篡改本地去重清单
            orig_sha_p1 = _load_bdpan_uploaded_registry(reg_path)["files"][
                "lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_001"
            ]["sha256"]
            with open(p1, "wb") as f:
                f.write(b"PART1-XATA")
            run4_uploads = []
            run4_rm_calls = []

            def fake_run4(cmd, **kwargs):
                res = MagicMock()
                res.stderr = ""
                if cmd[1] == "ls" and "--json" in cmd:
                    res.returncode = 0
                    res.stdout = json.dumps(
                        [
                            {"server_filename": os.path.basename(p1), "size": len(b"PART1-XATA"), "isdir": False},
                            {"server_filename": os.path.basename(p2), "size": len(b"PART2-DATA"), "isdir": False},
                            {"server_filename": os.path.basename(p3), "size": len(b"PART3-DATA"), "isdir": False},
                        ]
                    )
                elif cmd[1] == "ls":
                    res.returncode = 0
                    res.stdout = "hedgedoc manifest\n"
                elif cmd[1] == "upload":
                    run4_uploads.append(os.path.basename(cmd[2]))
                    res.returncode = 0
                    res.stdout = "ok"
                elif cmd[1] == "rm":
                    run4_rm_calls.extend(cmd[3:])
                    res.returncode = 0
                    res.stdout = "ok"
                else:
                    res.returncode = 1
                    res.stdout = ""
                return res

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_run4), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok4, detail4 = _bdpan_sync_dir(backup_dir)
            self.assertFalse(ok4)
            self.assertIn("SHA-256", detail4)
            self.assertEqual(run4_uploads, [])
            self.assertEqual(run4_rm_calls, [])
            # 去重清单仍保留原哈希，未被远端同名等长补登覆写
            reg4 = _load_bdpan_uploaded_registry(reg_path)
            self.assertEqual(
                reg4["files"]["lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_001"]["sha256"],
                orig_sha_p1,
            )

    def test_bdpan_sync_remote_precheck_seeds_registry_for_existing_parts(self):
        """验证首次升级场景：本地尚无去重清单时，通过 bdpan ls --json 识别远端已存在同大小分卷并补登跳过"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
            p2 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_002")
            db_new = os.path.join(backup_dir, "hedgedoc_db_20261220_030000.zip")
            with open(p1, "wb") as f:
                f.write(b"A" * 1024)
            with open(p2, "wb") as f:
                f.write(b"B" * 2048)
            with open(db_new, "wb") as f:
                f.write(b"DB-DAILY")

            uploaded = []

            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1] == "ls" and "--json" in cmd:
                    res.stdout = json.dumps(
                        [
                            {"server_filename": os.path.basename(p1), "size": 1024, "isdir": False},
                            {"server_filename": os.path.basename(p2), "size": 2048, "isdir": False},
                        ]
                    )
                elif cmd[1] == "ls":
                    res.stdout = "目录 0 B hedgedoc\n"
                elif cmd[1] == "upload":
                    uploaded.append(os.path.basename(cmd[2]))
                    res.stdout = "ok"
                else:
                    res.stdout = ""
                return res

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_run), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok, detail = _bdpan_sync_dir(backup_dir)

            self.assertTrue(ok)
            self.assertEqual(uploaded, ["hedgedoc_db_20261220_030000.zip"])
            self.assertIn("上传 1 个，跳过 2 个", detail)
            reg = _load_bdpan_uploaded_registry(_get_bdpan_uploaded_registry_path(tmp_root))
            self.assertEqual(reg["files"]["lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_001"]["source"], "remote_exists")
            self.assertEqual(reg["files"]["lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_002"]["source"], "remote_exists")

    def test_hedgedoc_local_recovery_chain_pruning_and_disk_safeguard(self):
        """验证恢复链清理：旧版 v1 基线不被新增量误删、保留 2 套完整链、磁盘紧缺降级为 1 套、pending 全量不顶替旧链"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)
            state_file = os.path.join(data_dir, "hedgedoc_uploads_state.json")

            def _touch(name: str):
                with open(os.path.join(backup_dir, name), "wb") as f:
                    f.write(b"archive-data")

            # 场景 A: 兼容旧版 v1 state（无 chains 字段），生成新增量后严禁误删 20261214 全量基线分卷
            for n in (
                "hedgedoc_uploads_20261214_030000.zip.part_001",
                "hedgedoc_uploads_20261214_030000.zip.part_002",
                "hedgedoc_uploads_diff_20261220_030000.zip",
            ):
                _touch(n)
            with open(state_file, "w", encoding="utf-8") as sf:
                json.dump(
                    {
                        "baseline_batch_id": "20261214_030000",
                        "last_mode": "full",
                        "last_batch_id": "20261214_030000",
                        "files": {"a.png": {"size": 1, "mtime": 1}},
                        "pending": {
                            "batch_id": "20261220_030000",
                            "mode": "diff",
                            "baseline_batch_id": "20261214_030000",
                            "archive_names": ["hedgedoc_uploads_diff_20261220_030000.zip"],
                            "files": {"a.png": {"size": 1, "mtime": 1}, "b.png": {"size": 2, "mtime": 2}},
                        },
                    },
                    sf,
                )
            res_a = _prune_hedgedoc_uploads_archives(backup_dir, state_file, keep_chains=2, min_free_gb=0.0)
            self.assertEqual(res_a["deleted"], [])
            for n in (
                "hedgedoc_uploads_20261214_030000.zip.part_001",
                "hedgedoc_uploads_20261214_030000.zip.part_002",
                "hedgedoc_uploads_diff_20261220_030000.zip",
            ):
                self.assertTrue(os.path.isfile(os.path.join(backup_dir, n)))

            # 场景 B: 3 套已提交完整链 (Oct, Nov, Dec) + 1 个未提交的 Jan 全量 pending
            for n in (
                "hedgedoc_uploads_20261001_030000.zip.part_001",
                "hedgedoc_uploads_diff_20261015_030000.zip",
                "hedgedoc_uploads_20261101_030000.zip.part_001",
                "hedgedoc_uploads_diff_20261110_030000.zip",
                "hedgedoc_uploads_20261201_030000.zip.part_001",
                "hedgedoc_uploads_diff_20261205_030000.zip",
                "hedgedoc_uploads_20270101_030000.zip.part_001",
            ):
                _touch(n)
            # 清理场景 A 文件，专注测试 3 链 + pending
            for n in (
                "hedgedoc_uploads_20261214_030000.zip.part_001",
                "hedgedoc_uploads_20261214_030000.zip.part_002",
                "hedgedoc_uploads_diff_20261220_030000.zip",
            ):
                os.remove(os.path.join(backup_dir, n))

            with open(state_file, "w", encoding="utf-8") as sf:
                json.dump(
                    {
                        "schema_version": 2,
                        "baseline_batch_id": "20261201_030000",
                        "last_batch_id": "20261205_030000",
                        "files": {},
                        "chains": [
                            {
                                "baseline_batch_id": "20261001_030000",
                                "full_archives": ["hedgedoc_uploads_20261001_030000.zip.part_001"],
                                "diffs": [{"batch_id": "20261015_030000", "archive_names": ["hedgedoc_uploads_diff_20261015_030000.zip"]}],
                            },
                            {
                                "baseline_batch_id": "20261101_030000",
                                "full_archives": ["hedgedoc_uploads_20261101_030000.zip.part_001"],
                                "diffs": [{"batch_id": "20261110_030000", "archive_names": ["hedgedoc_uploads_diff_20261110_030000.zip"]}],
                            },
                            {
                                "baseline_batch_id": "20261201_030000",
                                "full_archives": ["hedgedoc_uploads_20261201_030000.zip.part_001"],
                                "diffs": [{"batch_id": "20261205_030000", "archive_names": ["hedgedoc_uploads_diff_20261205_030000.zip"]}],
                            },
                        ],
                        "pending": {
                            "batch_id": "20270101_030000",
                            "mode": "full",
                            "baseline_batch_id": "20270101_030000",
                            "archive_names": ["hedgedoc_uploads_20270101_030000.zip.part_001"],
                            "files": {},
                        },
                    },
                    sf,
                )

            # 磁盘充裕 (50GB >= 10GB) -> 整链淘汰 Oct（基线+增量一起删），完整保留 Nov、Dec 与 pending Jan
            fake_usage_high = MagicMock(free=50 * (1024 ** 3))
            with patch("shutil.disk_usage", return_value=fake_usage_high):
                res_b = _prune_hedgedoc_uploads_archives(backup_dir, state_file, keep_chains=2, min_free_gb=10.0)
            self.assertEqual(
                set(res_b["deleted"]),
                {"hedgedoc_uploads_20261001_030000.zip.part_001", "hedgedoc_uploads_diff_20261015_030000.zip"},
            )
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "hedgedoc_uploads_20261101_030000.zip.part_001")))
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "hedgedoc_uploads_20261201_030000.zip.part_001")))
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "hedgedoc_uploads_20270101_030000.zip.part_001")))

            # 场景 C: 磁盘紧缺 (5GB < 10GB) -> 降级为保留 1 套已提交完整链 (Dec) + pending (Jan)，整链淘汰 Nov
            fake_usage_low = MagicMock(free=5 * (1024 ** 3))
            with patch("shutil.disk_usage", return_value=fake_usage_low):
                res_c = _prune_hedgedoc_uploads_archives(backup_dir, state_file, keep_chains=2, min_free_gb=10.0)
            self.assertEqual(res_c["effective_keep_chains"], 1)
            self.assertEqual(
                set(res_c["deleted"]),
                {"hedgedoc_uploads_20261101_030000.zip.part_001", "hedgedoc_uploads_diff_20261110_030000.zip"},
            )
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "hedgedoc_uploads_20261201_030000.zip.part_001")))
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "hedgedoc_uploads_diff_20261205_030000.zip")))
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "hedgedoc_uploads_20270101_030000.zip.part_001")))

            # 场景 D: 未上传完的 pending 全量在次日运行时返回 pending_retry，不重复打包 2.4GB
            with patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", os.path.join(tmp_root, "no_compose")), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=lambda cmd, **kw: MagicMock(returncode=0)):
                res_retry = _backup_hedgedoc(include_uploads=True, now=real_datetime(2027, 1, 2, 3, 0, 0), base_dir=tmp_root, backup_dir=backup_dir)
            self.assertIn(_HEDGEDOC_UPLOADS_PENDING_RETRY_MARKER, {os.path.basename(p) for p in res_retry})

    def test_hedgedoc_remote_three_month_retention_preserves_chains_and_legacy(self):
        """验证网盘 3 个月保留：删除 >90 天旧 DB 与过期整链，保留含近 90 天增量的整链及手工遗留 hedgedoc_full_*"""
        with tempfile.TemporaryDirectory() as tmp_root:
            state_file = os.path.join(tmp_root, "hedgedoc_uploads_state.json")
            with open(state_file, "w", encoding="utf-8") as sf:
                json.dump({"baseline_batch_id": "20261201_030000", "chains": []}, sf)

            now_dt = real_datetime(2026, 12, 20, 3, 0, 0)  # cutoff = 2026-09-21
            remote_items = [
                # DB: 1 个过期 (>90d) + 7 个保留
                {"server_filename": "hedgedoc_db_20260815_030000.zip", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_db_20261001_030000.zip", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_db_20261215_030000.zip", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_db_20261216_030000.zip", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_db_20261217_030000.zip", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_db_20261218_030000.zip", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_db_20261219_030000.zip", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_db_20261220_030000.zip", "size": 100, "isdir": False},
                # 链 1 (Aug): 整链均 >90 天且超出最近 3 条完整链 -> 整链删除
                {"server_filename": "hedgedoc_uploads_20260801_030000.zip.part_001", "size": 400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260801_030000.zip.part_002", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_uploads_diff_20260810_030000.zip", "size": 50, "isdir": False},
                # 链 2 (Sep): 全量 >90 天，但增量 2026-09-25 在 90 天内 -> 整链保留（绝不孤立删全量基线！）
                {"server_filename": "hedgedoc_uploads_20260901_030000.zip.part_001", "size": 400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260901_030000.zip.part_002", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_uploads_diff_20260925_030000.zip", "size": 50, "isdir": False},
                # 链 3 (Oct)、链 4 (Nov)、链 5 (Dec): 最近 3 条完整链（多卷末卷 < 首卷）-> 保留
                {"server_filename": "hedgedoc_uploads_20261001_030000.zip.part_001", "size": 400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261001_030000.zip.part_002", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261101_030000.zip.part_001", "size": 400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261101_030000.zip.part_002", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261201_030000.zip.part_001", "size": 400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261201_030000.zip.part_002", "size": 100, "isdir": False},
                # 历史手工全量 -> 绝不误删
                {"server_filename": "hedgedoc_full_db_20260808_054004.zip", "size": 100, "isdir": False},
                {"server_filename": "hedgedoc_full_uploads_20260808_054004_part_aa", "size": 100, "isdir": False},
            ]

            rm_calls = []

            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1] == "ls":
                    res.stdout = json.dumps(remote_items)
                elif cmd[1] == "rm":
                    rm_calls.extend(cmd[3:])
                    res.stdout = "ok"
                return res

            with patch.dict(os.environ, {"DRILL_MODE": "0"}, clear=False), \
                 patch("subprocess.run", side_effect=fake_run):
                pruned = _prune_remote_hedgedoc_backups("/fake/bdpan", state_file=state_file, retention_days=90, now=now_dt)

            self.assertFalse(pruned["skipped"])
            self.assertEqual(
                set(pruned["deleted"]),
                {
                    "hedgedoc_db_20260815_030000.zip",
                    "hedgedoc_uploads_20260801_030000.zip.part_001",
                    "hedgedoc_uploads_20260801_030000.zip.part_002",
                    "hedgedoc_uploads_diff_20260810_030000.zip",
                },
            )
            self.assertNotIn("lite-agent/hedgedoc/hedgedoc_uploads_20260901_030000.zip.part_001", rm_calls)
            self.assertNotIn("lite-agent/hedgedoc/hedgedoc_full_db_20260808_054004.zip", rm_calls)

            # DRILL_MODE=1 严禁执行任何远端 rm
            rm_calls.clear()
            with patch.dict(os.environ, {"DRILL_MODE": "1"}, clear=False), \
                 patch("subprocess.run", side_effect=fake_run):
                pruned_drill = _prune_remote_hedgedoc_backups("/fake/bdpan", state_file=state_file, retention_days=90, now=now_dt)
            self.assertTrue(pruned_drill["skipped"])
            self.assertEqual(rm_calls, [])

    def test_restore_hedgedoc_uploads_chain_multipart_deletions_legacy_and_fail_closed(self):
        """隔离恢复演练：多卷重组 + 增量覆盖 + 删除清单同步 + 旧版 /data 前缀兼容 + 断链/穿越 Fail-Closed"""
        with tempfile.TemporaryDirectory() as tmp_root:
            archive_dir = os.path.join(tmp_root, "archives")
            os.makedirs(archive_dir, exist_ok=True)

            def _make_tar_bytes(files_map: dict) -> bytes:
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                    for arcname, content in files_map.items():
                        info = tarfile.TarInfo(name=arcname)
                        info.size = len(content)
                        info.mtime = 1700000000
                        tf.addfile(info, io.BytesIO(content))
                return buf.getvalue()

            def _make_zip_file(zip_path: str, entries: dict) -> str:
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for name, data in entries.items():
                        zf.writestr(name, data)
                return zip_path

            # 1) 全量基线 20261201_030000（故意模拟旧版 data/ 前缀并切分为多卷）
            full_tar = _make_tar_bytes(
                {
                    "data/a.png": b"A-V1",
                    "data/b.png": b"B-V1",
                    "data/sub/c.pdf": b"C-V1",
                    "data/del1.png": b"DEL1",
                    "data/del2.png": b"DEL2",
                }
            )
            full_zip = _make_zip_file(
                os.path.join(archive_dir, "hedgedoc_uploads_20261201_030000.zip"),
                {
                    "hedgedoc_uploads.tar.gz": full_tar,
                    "diff_manifest.json": json.dumps(
                        {
                            "batch_id": "20261201_030000",
                            "mode": "full",
                            "baseline_batch_id": None,
                            "changed_count": 5,
                            "deleted_files": [],
                            "total_files": 5,
                        }
                    ).encode("utf-8"),
                },
            )
            full_parts = _split_file_if_large(full_zip, chunk_size_bytes=max(128, os.path.getsize(full_zip) // 3))
            self.assertGreaterEqual(len(full_parts), 3)

            # 2) 增量 1 (20261202_030000): 修改 b.png + 新增 d.jpg + 删除 del1.png
            diff1_tar = _make_tar_bytes({"./b.png": b"B-V2-MODIFIED", "./d.jpg": b"D-NEW"})
            _make_zip_file(
                os.path.join(archive_dir, "hedgedoc_uploads_diff_20261202_030000.zip"),
                {
                    "hedgedoc_uploads_diff.tar.gz": diff1_tar,
                    "diff_manifest.json": json.dumps(
                        {
                            "schema_version": 2,
                            "batch_id": "20261202_030000",
                            "mode": "diff",
                            "baseline_batch_id": "20261201_030000",
                            "parent_batch_id": "20261201_030000",
                            "has_tar": True,
                            "tar_layout": "relative",
                            "changed_count": 2,
                            "deleted_files": ["del1.png"],
                            "total_files": 5,
                        }
                    ).encode("utf-8"),
                },
            )

            # 3) 增量 2 (20261203_030000): 仅删除 del2.png 与 sub/c.pdf（无 tar，仅 manifest）
            _make_zip_file(
                os.path.join(archive_dir, "hedgedoc_uploads_diff_20261203_030000.zip"),
                {
                    "diff_manifest.json": json.dumps(
                        {
                            "schema_version": 2,
                            "batch_id": "20261203_030000",
                            "mode": "diff",
                            "baseline_batch_id": "20261201_030000",
                            "parent_batch_id": "20261202_030000",
                            "has_tar": False,
                            "tar_layout": "relative",
                            "changed_count": 0,
                            "deleted_files": ["del2.png", "sub/c.pdf"],
                            "total_files": 3,
                        }
                    ).encode("utf-8"),
                },
            )

            # 验收 1: 完整恢复到最新（含多卷重组、legacy data/ 去前缀、覆盖修改、删除清单与空目录清理）
            target_full = os.path.join(tmp_root, "restored_latest")
            res = restore_hedgedoc_uploads_chain(archive_dir, target_full)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["baseline_batch_id"], "20261201_030000")
            self.assertEqual(res["applied_diffs"], ["20261202_030000", "20261203_030000"])
            self.assertEqual(res["restored_files_count"], 3)
            self.assertEqual(res["deleted_applied_count"], 3)
            self.assertEqual(open(os.path.join(target_full, "a.png"), "rb").read(), b"A-V1")
            self.assertEqual(open(os.path.join(target_full, "b.png"), "rb").read(), b"B-V2-MODIFIED")
            self.assertEqual(open(os.path.join(target_full, "d.jpg"), "rb").read(), b"D-NEW")
            self.assertFalse(os.path.exists(os.path.join(target_full, "del1.png")))
            self.assertFalse(os.path.exists(os.path.join(target_full, "del2.png")))
            self.assertFalse(os.path.exists(os.path.join(target_full, "sub")))
            self.assertFalse(os.path.exists(os.path.join(target_full, "data")))

            # 验收 2: 时间点恢复 (up_to_batch_id=20261202_030000) 及 CLI 入口
            target_pit = os.path.join(tmp_root, "restored_pit")
            rc = _cli_main(["restore-hedgedoc-uploads", "--archive-dir", archive_dir, "--target-dir", target_pit, "--up-to-batch-id", "20261202_030000"])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(os.path.join(target_pit, "del2.png")))
            self.assertTrue(os.path.isfile(os.path.join(target_pit, "sub", "c.pdf")))
            self.assertFalse(os.path.exists(os.path.join(target_pit, "del1.png")))

            # 验收 3: 非空目录默认拒绝覆盖
            res_nonempty = restore_hedgedoc_uploads_chain(archive_dir, target_full)
            self.assertFalse(res_nonempty["ok"])
            self.assertIn("non-empty", res_nonempty["error"])

            # 验收 4: 删除清单含路径穿越时 Fail-Closed
            evil_dir = os.path.join(tmp_root, "evil_archives")
            os.makedirs(evil_dir, exist_ok=True)
            for p in full_parts:
                with open(os.path.join(evil_dir, os.path.basename(p)), "wb") as dst, open(p, "rb") as src:
                    dst.write(src.read())
            _make_zip_file(
                os.path.join(evil_dir, "hedgedoc_uploads_diff_20261202_030000.zip"),
                {
                    "diff_manifest.json": json.dumps(
                        {
                            "batch_id": "20261202_030000",
                            "mode": "diff",
                            "baseline_batch_id": "20261201_030000",
                            "parent_batch_id": "20261201_030000",
                            "has_tar": False,
                            "deleted_files": ["../escape.txt"],
                            "total_files": 5,
                        }
                    ).encode("utf-8"),
                },
            )
            res_evil = restore_hedgedoc_uploads_chain(evil_dir, os.path.join(tmp_root, "restored_evil"))
            self.assertFalse(res_evil["ok"])
            self.assertIn("unsafe deleted_files", res_evil["error"])

            # 验收 5: 缺失中间增量导致链条断裂 -> Fail-Closed
            broken_chain_dir = os.path.join(tmp_root, "broken_chain")
            os.makedirs(broken_chain_dir, exist_ok=True)
            for p in full_parts:
                with open(os.path.join(broken_chain_dir, os.path.basename(p)), "wb") as dst, open(p, "rb") as src:
                    dst.write(src.read())
            with open(os.path.join(archive_dir, "hedgedoc_uploads_diff_20261203_030000.zip"), "rb") as src, \
                 open(os.path.join(broken_chain_dir, "hedgedoc_uploads_diff_20261203_030000.zip"), "wb") as dst:
                dst.write(src.read())
            res_broken = restore_hedgedoc_uploads_chain(broken_chain_dir, os.path.join(tmp_root, "restored_broken"))
            self.assertFalse(res_broken["ok"])
            self.assertIn("broken recovery chain", res_broken["error"])

            # 验收 6: 缺失分卷 part_002 -> Fail-Closed
            missing_part_dir = os.path.join(tmp_root, "missing_part")
            os.makedirs(missing_part_dir, exist_ok=True)
            for p in full_parts:
                if p.endswith(".part_002"):
                    continue
                with open(os.path.join(missing_part_dir, os.path.basename(p)), "wb") as dst, open(p, "rb") as src:
                    dst.write(src.read())
            res_missing_part = restore_hedgedoc_uploads_chain(missing_part_dir, os.path.join(tmp_root, "restored_mp"))
            self.assertFalse(res_missing_part["ok"])
            self.assertIn("missing part_002", res_missing_part["error"])

    def test_do_backup_end_to_end_hedgedoc_chain_and_restore_roundtrip(self):
        """端到端串联：do_backup(全量->增量->仅删除增量) + _bdpan_sync_dir 去重提交 -> restore_hedgedoc_uploads_chain 真实还原"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            def _make_real_tar(tar_path: str, files_map: dict) -> None:
                with tarfile.open(tar_path, "w:gz") as tf:
                    for arcname, content in files_map.items():
                        info = tarfile.TarInfo(name=arcname)
                        info.size = len(content)
                        info.mtime = 1700000000
                        tf.addfile(info, io.BytesIO(content))

            def _run_real_zip(cmd, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "zip":
                    zip_out = cmd[2]
                    cwd = kwargs.get("cwd") or "."
                    with zipfile.ZipFile(zip_out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                        for root, _, fnames in os.walk(cwd):
                            for fn in sorted(fnames):
                                full = os.path.join(root, fn)
                                rel = os.path.relpath(full, cwd)
                                zf.write(full, arcname=rel)
                    return MagicMock(returncode=0, stdout="", stderr="")
                return MagicMock(returncode=1, stdout="", stderr="unused")

            uploaded_calls = []

            def _fake_bdpan(cmd, **kwargs):
                res = MagicMock()
                res.stderr = ""
                if cmd[1] == "ls" and "--json" in cmd:
                    res.returncode = 0
                    res.stdout = "[]"
                elif cmd[1] == "ls" and len(cmd) == 3:
                    res.returncode = 0
                    res.stdout = "hedgedoc data manifest\n"
                elif cmd[1] == "upload":
                    uploaded_calls.append(os.path.basename(cmd[2]))
                    res.returncode = 0
                    res.stdout = "ok"
                else:
                    res.returncode = 1
                    res.stdout = ""
                return res

            def _make_fake_hd_output(stage_name: str, *, mode: str, tar_files: dict, inv: dict, baseline_id=None, parent_id=None, deleted=None):
                d = os.path.join(tmp_root, f"hedgedoc_backup_{stage_name}")
                os.makedirs(d, exist_ok=True)
                out = []
                sql_p = os.path.join(d, "hedgedoc_db.sql")
                with open(sql_p, "w", encoding="utf-8") as sf:
                    sf.write("-- sql\n")
                out.append(sql_p)
                if mode == "full":
                    tar_p = os.path.join(d, "hedgedoc_uploads.tar.gz")
                    _make_real_tar(tar_p, tar_files)
                    out.append(tar_p)
                elif mode == "diff":
                    if tar_files:
                        tar_p = os.path.join(d, "hedgedoc_uploads_diff.tar.gz")
                        _make_real_tar(tar_p, tar_files)
                        out.append(tar_p)
                    else:
                        mk = os.path.join(d, _HEDGEDOC_UPLOADS_DELETE_ONLY_MARKER)
                        open(mk, "w").write("delete_only\n")
                        out.append(mk)
                meta_p = os.path.join(d, _HEDGEDOC_UPLOADS_META_FILE)
                with open(meta_p, "w", encoding="utf-8") as mf:
                    json.dump(
                        {
                            "mode": mode,
                            "has_tar": bool(tar_files),
                            "tar_layout": "relative",
                            "baseline_batch_id": baseline_id,
                            "parent_batch_id": parent_id,
                            "changed_count": len(tar_files),
                            "deleted_files": list(deleted or []),
                            "total_files": len(inv),
                            "inventory": inv,
                        },
                        mf,
                    )
                out.append(meta_p)
                return out

            def _dt_cls(y, m, d):
                class _FakeDT(real_datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return cls(y, m, d, 3, 0, 0)

                    @classmethod
                    def today(cls):
                        return cls(y, m, d, 3, 0, 0)
                return _FakeDT

            # Step 1 (2026-12-01): 全量基线 (a.png, b.png, old.png)
            inv1 = {
                "a.png": {"size": 2, "mtime": 1},
                "b.png": {"size": 2, "mtime": 1},
                "old.png": {"size": 3, "mtime": 1},
            }
            hd1 = _make_fake_hd_output("s1", mode="full", tar_files={"./a.png": b"A1", "./b.png": b"B1", "./old.png": b"OLD"}, inv=inv1)
            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "no_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("lite_agent.features.sys_ops.backup_service.datetime", _dt_cls(2026, 12, 1)), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=_run_real_zip), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden_bundle", return_value={"ok": False}), \
                 patch("lite_agent.features.sys_ops.backup_service._create_encrypted_config_bundle", return_value={"ok": False, "skipped": True, "reason": "test"}), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=hd1):
                do_backup()

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=_fake_bdpan), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok1, _ = _bdpan_sync_dir(backup_dir)
            self.assertTrue(ok1)

            # Step 2 (2026-12-02): 仅删除 old.png（0 新增，1 删除）
            inv2 = {"a.png": {"size": 2, "mtime": 1}, "b.png": {"size": 2, "mtime": 1}}
            hd2 = _make_fake_hd_output(
                "s2", mode="diff", tar_files={}, inv=inv2,
                baseline_id="20261201_030000", parent_id="20261201_030000", deleted=["old.png"],
            )
            uploaded_calls.clear()
            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "no_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("lite_agent.features.sys_ops.backup_service.datetime", _dt_cls(2026, 12, 2)), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=_run_real_zip), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden_bundle", return_value={"ok": False}), \
                 patch("lite_agent.features.sys_ops.backup_service._create_encrypted_config_bundle", return_value={"ok": False, "skipped": True, "reason": "test"}), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=hd2):
                do_backup()

            # 关键断言：生成 12-02 增量包后，12-01 全量基线包必须仍在本地！
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "hedgedoc_uploads_20261201_030000.zip")))
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "hedgedoc_uploads_diff_20261202_030000.zip")))

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=_fake_bdpan), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok2, _ = _bdpan_sync_dir(backup_dir)
            self.assertTrue(ok2)
            # 关键断言：12-01 全量基线已被去重跳过，绝不重复上传！
            self.assertNotIn("hedgedoc_uploads_20261201_030000.zip", uploaded_calls)
            self.assertIn("hedgedoc_uploads_diff_20261202_030000.zip", uploaded_calls)

            # Step 3: 用真实产出的 backup_dir 执行隔离恢复，old.png 应被同步删除
            restore_dir = os.path.join(tmp_root, "restored_e2e")
            r = restore_hedgedoc_uploads_chain(backup_dir, restore_dir)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["restored_files_count"], 2)
            self.assertEqual(r["deleted_applied_count"], 1)
            self.assertTrue(os.path.isfile(os.path.join(restore_dir, "a.png")))
            self.assertTrue(os.path.isfile(os.path.join(restore_dir, "b.png")))
            self.assertFalse(os.path.exists(os.path.join(restore_dir, "old.png")))

    def test_bdpan_sync_blocks_manifest_and_remote_prune_on_missing_pending_part_or_commit_error(self):
        """P0 回归：pending 本地缺卷或状态提交异常时，严禁发布 manifest 与执行远端清理"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
            mf = os.path.join(backup_dir, "manifest_20261214_030000.json")
            with open(p1, "wb") as f:
                f.write(b"PART1")
            with open(mf, "w", encoding="utf-8") as f:
                f.write('{"batch_id":"20261214_030000"}')

            state_file = os.path.join(data_dir, "hedgedoc_uploads_state.json")
            # pending 声明了 part_001 与 part_002，但本地缺失 part_002
            _save_hedgedoc_uploads_pending(
                state_file,
                batch_id="20261214_030000",
                mode="full",
                inventory={"a.png": {"size": 5, "mtime": 1}},
                archive_names=[
                    "hedgedoc_uploads_20261214_030000.zip.part_001",
                    "hedgedoc_uploads_20261214_030000.zip.part_002",
                ],
                changed_count=1,
                deleted_files=[],
            )

            uploaded = []
            rm_calls = []

            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1] == "ls" and "--json" in cmd:
                    res.stdout = json.dumps(
                        [
                            {"server_filename": "hedgedoc_db_20250101_030000.zip", "size": 10, "isdir": False},
                        ]
                    )
                elif cmd[1] == "ls":
                    res.stdout = "hedgedoc manifest\n"
                elif cmd[1] == "upload":
                    uploaded.append(os.path.basename(cmd[2]))
                    res.stdout = "ok"
                elif cmd[1] == "rm":
                    rm_calls.extend(cmd[3:])
                    res.stdout = "ok"
                else:
                    res.stdout = ""
                return res

            # Case A: pending 缺失本地 part_002 -> 必须失败且阻断 manifest 与远端清理
            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_run), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok_a, detail_a = _bdpan_sync_dir(backup_dir)

            self.assertFalse(ok_a)
            self.assertIn("part_002", detail_a)
            self.assertNotIn("manifest_20261214_030000.json", uploaded)
            self.assertEqual(rm_calls, [])

            # Case B: 补齐 part_002，但状态提交抛出异常 -> 同样必须失败且阻断 manifest 与远端清理
            p2 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_002")
            with open(p2, "wb") as f:
                f.write(b"PART2")
            uploaded.clear()
            rm_calls.clear()
            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("lite_agent.features.sys_ops.backup_service._commit_hedgedoc_uploads_state", side_effect=OSError("disk full")), \
                 patch("subprocess.run", side_effect=fake_run), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok_b, detail_b = _bdpan_sync_dir(backup_dir)

            self.assertFalse(ok_b)
            self.assertIn("disk full", detail_b)
            self.assertNotIn("manifest_20261214_030000.json", uploaded)
            self.assertEqual(rm_calls, [])

    def test_hedgedoc_remote_retention_does_not_count_incomplete_chains(self):
        """P0 回归：远端缺卷、整块截断或未提交 pending 分卷不得计入最近 3 套完整恢复链，严禁挤掉有效历史基线"""
        with tempfile.TemporaryDirectory() as tmp_root:
            state_file = os.path.join(tmp_root, "hedgedoc_uploads_state.json")
            with open(state_file, "w", encoding="utf-8") as sf:
                json.dump(
                    {
                        "schema_version": 2,
                        "baseline_batch_id": "20260901_030000",
                        "chains": [
                            {
                                "baseline_batch_id": "20261215_030000",
                                "full_archives": [
                                    "hedgedoc_uploads_20261215_030000.zip.part_001",
                                    "hedgedoc_uploads_20261215_030000.zip.part_002",
                                ],
                                "diffs": [],
                            }
                        ],
                        "pending": {
                            "batch_id": "20261218_030000",
                            "mode": "full",
                            "archive_names": ["hedgedoc_uploads_20261218_030000.zip.part_001"],
                        },
                    },
                    sf,
                )

            now_dt = real_datetime(2026, 12, 20, 3, 0, 0)  # cutoff = 2026-09-21
            chunk_sz = 400 * 1024 * 1024
            remote_items = [
                # 过期残缺废链 (Jun, 缺失 part_002 且 >90d) -> 可清理
                {"server_filename": "hedgedoc_uploads_20260601_030000.zip.part_001", "size": chunk_sz, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260601_030000.zip.part_003", "size": 500, "isdir": False},
                # 3 套有效完整历史链 (Jul, Aug, Sep)，虽 >90d，但因后续链均不完整，3 套都必须保留！
                {"server_filename": "hedgedoc_uploads_20260701_030000.zip.part_001", "size": chunk_sz, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260701_030000.zip.part_002", "size": 500, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260801_030000.zip.part_001", "size": chunk_sz, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260801_030000.zip.part_002", "size": 500, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260901_030000.zip.part_001", "size": chunk_sz, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260901_030000.zip.part_002", "size": 500, "isdir": False},
                # 残缺链 A (Dec 01): 缺 part_002 -> 不计入完整链
                {"server_filename": "hedgedoc_uploads_20261201_030000.zip.part_001", "size": chunk_sz, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261201_030000.zip.part_003", "size": 500, "isdir": False},
                # 残缺链 B (Dec 05): 末卷恰好等于 400MiB 分卷上限（疑似截断未传完）-> 不计入完整链
                {"server_filename": "hedgedoc_uploads_20261205_030000.zip.part_001", "size": chunk_sz, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261205_030000.zip.part_002", "size": chunk_sz, "isdir": False},
                # 残缺链 C (Dec 15): 本地 state 登记 2 卷但远端缺 part_002 -> 不计入完整链
                {"server_filename": "hedgedoc_uploads_20261215_030000.zip.part_001", "size": 500, "isdir": False},
                # 未提交 pending 链 (Dec 18) -> 不计入完整链且受保护不删
                {"server_filename": "hedgedoc_uploads_20261218_030000.zip.part_001", "size": 500, "isdir": False},
            ]

            rm_calls = []

            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1] == "ls":
                    res.stdout = json.dumps(remote_items)
                elif cmd[1] == "rm":
                    rm_calls.extend(cmd[3:])
                    res.stdout = "ok"
                return res

            with patch.dict(os.environ, {"DRILL_MODE": "0"}, clear=False), \
                 patch("subprocess.run", side_effect=fake_run):
                pruned = _prune_remote_hedgedoc_backups("/fake/bdpan", state_file=state_file, retention_days=90, now=now_dt)

            self.assertFalse(pruned["skipped"])
            # 仅清理 >90d 的残缺废链 Jun；3 套完整历史链 Jul/Aug/Sep 与近期链全部保住
            self.assertEqual(
                set(pruned["deleted"]),
                {
                    "hedgedoc_uploads_20260601_030000.zip.part_001",
                    "hedgedoc_uploads_20260601_030000.zip.part_003",
                },
            )
            for must_keep in (
                "lite-agent/hedgedoc/hedgedoc_uploads_20260701_030000.zip.part_001",
                "lite-agent/hedgedoc/hedgedoc_uploads_20260801_030000.zip.part_001",
                "lite-agent/hedgedoc/hedgedoc_uploads_20260901_030000.zip.part_001",
                "lite-agent/hedgedoc/hedgedoc_uploads_20261218_030000.zip.part_001",
            ):
                self.assertNotIn(must_keep, rm_calls)

    def test_restore_preserves_target_on_count_mismatch_and_rejects_incomplete_diff_manifests(self):
        """P0+P1 回归：总数校验失败绝不清空既有 target_dir；缺失 parent_batch_id/baseline_batch_id/必要增量 tar 一律 Fail-Closed"""
        with tempfile.TemporaryDirectory() as tmp_root:
            def _make_tar_bytes(files_map: dict) -> bytes:
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                    for arcname, content in files_map.items():
                        info = tarfile.TarInfo(name=arcname)
                        info.size = len(content)
                        info.mtime = 1700000000
                        tf.addfile(info, io.BytesIO(content))
                return buf.getvalue()

            def _make_zip(zip_path: str, entries: dict) -> None:
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for name, data in entries.items():
                        zf.writestr(name, data)

            # Case 1 (P0): target_dir 已有数据且 overwrite=True，当 total_files 校验失败时绝不能清空原数据
            arch_mismatch = os.path.join(tmp_root, "arch_mismatch")
            os.makedirs(arch_mismatch, exist_ok=True)
            _make_zip(
                os.path.join(arch_mismatch, "hedgedoc_uploads_20261201_030000.zip"),
                {
                    "hedgedoc_uploads.tar.gz": _make_tar_bytes({"./a.png": b"A"}),
                    "diff_manifest.json": json.dumps(
                        {
                            "schema_version": 2,
                            "batch_id": "20261201_030000",
                            "mode": "full",
                            "baseline_batch_id": "20261201_030000",
                            "tar_layout": "relative",
                            "total_files": 999,
                        }
                    ).encode("utf-8"),
                },
            )
            precious_target = os.path.join(tmp_root, "precious_target")
            os.makedirs(precious_target, exist_ok=True)
            precious_file = os.path.join(precious_target, "keep_me.png")
            with open(precious_file, "wb") as pf:
                pf.write(b"ORIGINAL-DATA-MUST-SURVIVE")

            res_mm = restore_hedgedoc_uploads_chain(arch_mismatch, precious_target, overwrite=True)
            self.assertFalse(res_mm["ok"])
            self.assertIn("mismatch", res_mm["error"])
            self.assertTrue(os.path.isfile(precious_file))
            self.assertEqual(open(precious_file, "rb").read(), b"ORIGINAL-DATA-MUST-SURVIVE")

            # 准备共用合法全量基线
            def _seed_base(d: str) -> None:
                os.makedirs(d, exist_ok=True)
                _make_zip(
                    os.path.join(d, "hedgedoc_uploads_20261201_030000.zip"),
                    {
                        "hedgedoc_uploads.tar.gz": _make_tar_bytes({"./a.png": b"A"}),
                        "diff_manifest.json": json.dumps(
                            {
                                "schema_version": 2,
                                "batch_id": "20261201_030000",
                                "mode": "full",
                                "baseline_batch_id": "20261201_030000",
                                "tar_layout": "relative",
                                "total_files": 1,
                            }
                        ).encode("utf-8"),
                    },
                )

            # Case 2 (P1): 增量包缺失 parent_batch_id -> Fail-Closed
            arch_no_parent = os.path.join(tmp_root, "arch_no_parent")
            _seed_base(arch_no_parent)
            _make_zip(
                os.path.join(arch_no_parent, "hedgedoc_uploads_diff_20261202_030000.zip"),
                {
                    "diff_manifest.json": json.dumps(
                        {
                            "schema_version": 2,
                            "batch_id": "20261202_030000",
                            "mode": "diff",
                            "baseline_batch_id": "20261201_030000",
                            "has_tar": False,
                            "changed_count": 0,
                            "deleted_files": [],
                            "total_files": 1,
                        }
                    ).encode("utf-8"),
                },
            )
            res_np = restore_hedgedoc_uploads_chain(arch_no_parent, os.path.join(tmp_root, "out_np"))
            self.assertFalse(res_np["ok"])
            self.assertIn("missing required parent_batch_id", res_np["error"])

            # Case 3 (P1): 增量包未显式声明 has_tar=False 且缺失 hedgedoc_uploads_diff.tar.gz（即使 changed_count=0）-> Fail-Closed
            arch_no_tar = os.path.join(tmp_root, "arch_no_tar")
            _seed_base(arch_no_tar)
            _make_zip(
                os.path.join(arch_no_tar, "hedgedoc_uploads_diff_20261202_030000.zip"),
                {
                    "diff_manifest.json": json.dumps(
                        {
                            "schema_version": 2,
                            "batch_id": "20261202_030000",
                            "mode": "diff",
                            "baseline_batch_id": "20261201_030000",
                            "parent_batch_id": "20261201_030000",
                            "changed_count": 0,
                            "deleted_files": [],
                            "total_files": 1,
                        }
                    ).encode("utf-8"),
                },
            )
            res_nt = restore_hedgedoc_uploads_chain(arch_no_tar, os.path.join(tmp_root, "out_nt"))
            self.assertFalse(res_nt["ok"])
            self.assertIn("hedgedoc_uploads_diff.tar.gz missing", res_nt["error"])

            # Case 4 (P1): 增量包声明 has_tar=False 但 changed_count > 0（自相矛盾）-> Fail-Closed
            arch_contradict = os.path.join(tmp_root, "arch_contradict")
            _seed_base(arch_contradict)
            _make_zip(
                os.path.join(arch_contradict, "hedgedoc_uploads_diff_20261202_030000.zip"),
                {
                    "diff_manifest.json": json.dumps(
                        {
                            "schema_version": 2,
                            "batch_id": "20261202_030000",
                            "mode": "diff",
                            "baseline_batch_id": "20261201_030000",
                            "parent_batch_id": "20261201_030000",
                            "has_tar": False,
                            "changed_count": 2,
                            "deleted_files": [],
                            "total_files": 3,
                        }
                    ).encode("utf-8"),
                },
            )
            res_ct = restore_hedgedoc_uploads_chain(arch_contradict, os.path.join(tmp_root, "out_ct"))
            self.assertFalse(res_ct["ok"])
            self.assertIn("inconsistent diff_manifest", res_ct["error"])

    def test_restore_overwrite_fault_injection_preserves_original_files_on_move_failure(self):
        """P0 故障注入回归：overwrite 暂存旧文件途中失败、或移入新文件途中失败，均自动回滚且零原文件丢失"""
        import shutil as real_shutil

        with tempfile.TemporaryDirectory() as tmp_root:
            archive_dir = os.path.join(tmp_root, "archives")
            os.makedirs(archive_dir, exist_ok=True)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for arcname, content in (("./new_1.png", b"NEW-1"), ("./new_2.png", b"NEW-2")):
                    info = tarfile.TarInfo(name=arcname)
                    info.size = len(content)
                    info.mtime = 1700000000
                    tf.addfile(info, io.BytesIO(content))
            with zipfile.ZipFile(
                os.path.join(archive_dir, "hedgedoc_uploads_20261201_030000.zip"),
                "w",
                compression=zipfile.ZIP_DEFLATED,
            ) as zf:
                zf.writestr("hedgedoc_uploads.tar.gz", buf.getvalue())
                zf.writestr(
                    "diff_manifest.json",
                    json.dumps(
                        {
                            "schema_version": 2,
                            "batch_id": "20261201_030000",
                            "mode": "full",
                            "baseline_batch_id": "20261201_030000",
                            "tar_layout": "relative",
                            "total_files": 2,
                        }
                    ),
                )

            # 故障注入 A：暂存旧文件（target -> prev_target_backup）第 2 个文件移动失败
            target_a = os.path.join(tmp_root, "target_a")
            os.makedirs(target_a, exist_ok=True)
            with open(os.path.join(target_a, "orig_1.png"), "wb") as f:
                f.write(b"ORIG-1")
            with open(os.path.join(target_a, "orig_2.png"), "wb") as f:
                f.write(b"ORIG-2")

            real_move = real_shutil.move
            move_calls_a = 0

            def fail_second_backup_move(src, dst, *args, **kwargs):
                nonlocal move_calls_a
                move_calls_a += 1
                if move_calls_a == 2 and os.path.basename(src) == "orig_2.png":
                    raise OSError("simulated disk error on 2nd backup move")
                return real_move(src, dst, *args, **kwargs)

            with patch("shutil.move", side_effect=fail_second_backup_move):
                res_a = restore_hedgedoc_uploads_chain(archive_dir, target_a, overwrite=True)

            self.assertFalse(res_a["ok"])
            self.assertIn("simulated disk error", res_a["error"])
            self.assertEqual(open(os.path.join(target_a, "orig_1.png"), "rb").read(), b"ORIG-1")
            self.assertEqual(open(os.path.join(target_a, "orig_2.png"), "rb").read(), b"ORIG-2")
            self.assertEqual(sorted(os.listdir(target_a)), ["orig_1.png", "orig_2.png"])

            # 故障注入 B：旧文件全部暂存完毕，移入新文件（stage -> target）第 2 个文件失败
            target_b = os.path.join(tmp_root, "target_b")
            os.makedirs(target_b, exist_ok=True)
            with open(os.path.join(target_b, "orig_1.png"), "wb") as f:
                f.write(b"ORIG-B1")
            with open(os.path.join(target_b, "orig_2.png"), "wb") as f:
                f.write(b"ORIG-B2")

            def fail_second_apply_move(src, dst, *args, **kwargs):
                if os.path.basename(src) == "new_2.png":
                    raise OSError("simulated error applying new_2")
                return real_move(src, dst, *args, **kwargs)

            with patch("shutil.move", side_effect=fail_second_apply_move):
                res_b = restore_hedgedoc_uploads_chain(archive_dir, target_b, overwrite=True)

            self.assertFalse(res_b["ok"])
            self.assertIn("simulated error applying new_2", res_b["error"])
            self.assertEqual(open(os.path.join(target_b, "orig_1.png"), "rb").read(), b"ORIG-B1")
            self.assertEqual(open(os.path.join(target_b, "orig_2.png"), "rb").read(), b"ORIG-B2")
            self.assertEqual(sorted(os.listdir(target_b)), ["orig_1.png", "orig_2.png"])

    def test_bdpan_sync_absent_file_remote_size_mismatch_fails_closed(self):
        """P0 回归：未登记文件在远端已存在同名但大小不一致时，严禁自动重命名上传或错误登记成功"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
            mf = os.path.join(backup_dir, "manifest_20261214_030000.json")
            with open(p1, "wb") as f:
                f.write(b"LOCAL-10B!")
            with open(mf, "w", encoding="utf-8") as f:
                f.write('{"batch_id":"20261214_030000"}')

            upload_calls = []
            rm_calls = []

            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1] == "ls" and "--json" in cmd:
                    res.stdout = json.dumps(
                        [{"server_filename": os.path.basename(p1), "size": 99999, "isdir": False}]
                    )
                elif cmd[1] == "ls":
                    res.stdout = "hedgedoc manifest\n"
                elif cmd[1] == "upload":
                    upload_calls.append(os.path.basename(cmd[2]))
                    res.stdout = "ok"
                elif cmd[1] == "rm":
                    rm_calls.extend(cmd[3:])
                    res.stdout = "ok"
                else:
                    res.stdout = ""
                return res

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_run), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok, detail = _bdpan_sync_dir(backup_dir)

            self.assertFalse(ok)
            self.assertIn("大小不一致", detail)
            self.assertEqual(upload_calls, [])
            self.assertEqual(rm_calls, [])
            reg = _load_bdpan_uploaded_registry(_get_bdpan_uploaded_registry_path(tmp_root))
            self.assertEqual(reg["files"], {})

    def test_hedgedoc_remote_retention_preserves_exact_chunk_multiple_and_legacy_chunk_size(self):
        """P0 回归：历史完整分卷末卷恰好等于分卷上限或旧分卷阈值大于当前阈值时，绝不误删"""
        with tempfile.TemporaryDirectory() as tmp_root:
            state_file = os.path.join(tmp_root, "hedgedoc_uploads_state.json")
            with open(state_file, "w", encoding="utf-8") as sf:
                json.dump({"schema_version": 2, "baseline_batch_id": "20260901_030000", "chains": []}, sf)

            now_dt = real_datetime(2026, 12, 20, 3, 0, 0)  # cutoff = 2026-09-21
            chunk_400 = 400 * 1024 * 1024
            chunk_500 = 500 * 1024 * 1024

            # 场景 A: 仅有 3 条历史链 (>90d)，其中最老的 Jul 末卷恰好等于 400MiB（整除分卷），Aug 使用旧 500MiB 阈值且末卷 450MiB (> 当前 400MiB 但 < 其首卷 500MiB)
            remote_a = [
                {"server_filename": "hedgedoc_uploads_20260701_030000.zip.part_001", "size": chunk_400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260701_030000.zip.part_002", "size": chunk_400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260801_030000.zip.part_001", "size": chunk_500, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260801_030000.zip.part_002", "size": 450 * 1024 * 1024, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260901_030000.zip.part_001", "size": chunk_400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260901_030000.zip.part_002", "size": 100 * 1024 * 1024, "isdir": False},
            ]
            rm_a = []

            def fake_run_a(cmd, **kwargs):
                res = MagicMock(returncode=0, stderr="")
                if cmd[1] == "ls":
                    res.stdout = json.dumps(remote_a)
                elif cmd[1] == "rm":
                    rm_a.extend(cmd[3:])
                    res.stdout = "ok"
                return res

            with patch.dict(os.environ, {"DRILL_MODE": "0"}, clear=False), \
                 patch("subprocess.run", side_effect=fake_run_a):
                pruned_a = _prune_remote_hedgedoc_backups("/fake/bdpan", state_file=state_file, retention_days=90, now=now_dt)

            self.assertFalse(pruned_a["skipped"])
            self.assertEqual(pruned_a["deleted"], [])
            self.assertEqual(rm_a, [])

            # 场景 B: 当存在 >=3 套更新的已确认完整链 (Aug, Sep, Oct) 且 May 整除链 >90d 时，May 才可按 3 个月策略清理
            remote_b = [
                {"server_filename": "hedgedoc_uploads_20260501_030000.zip.part_001", "size": chunk_400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260501_030000.zip.part_002", "size": chunk_400, "isdir": False},
                *remote_a,
                {"server_filename": "hedgedoc_uploads_20261001_030000.zip.part_001", "size": chunk_400, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261001_030000.zip.part_002", "size": 100 * 1024 * 1024, "isdir": False},
            ]
            rm_b = []

            def fake_run_b(cmd, **kwargs):
                res = MagicMock(returncode=0, stderr="")
                if cmd[1] == "ls":
                    res.stdout = json.dumps(remote_b)
                elif cmd[1] == "rm":
                    rm_b.extend(cmd[3:])
                    res.stdout = "ok"
                return res

            with patch.dict(os.environ, {"DRILL_MODE": "0"}, clear=False), \
                 patch("subprocess.run", side_effect=fake_run_b):
                pruned_b = _prune_remote_hedgedoc_backups("/fake/bdpan", state_file=state_file, retention_days=90, now=now_dt)

            # Aug/Sep/Oct 是 3 套更新完整链 -> 过期 May 与过期 Jul 均可淘汰，Aug/Sep/Oct 完整保留
            self.assertIn("hedgedoc_uploads_20260501_030000.zip.part_001", pruned_b["deleted"])
            self.assertNotIn("hedgedoc_uploads_20260801_030000.zip.part_001", pruned_b["deleted"])
            self.assertNotIn("hedgedoc_uploads_20260901_030000.zip.part_001", pruned_b["deleted"])
            self.assertNotIn("hedgedoc_uploads_20261001_030000.zip.part_001", pruned_b["deleted"])

    def test_corrupted_state_and_registry_files_fail_closed(self):
        """P1 回归：状态文件或去重清单损坏/不可读时必须 Fail-Closed，严禁静默视为空状态绕过校验或误删活跃链"""
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            state_file = os.path.join(data_dir, "hedgedoc_uploads_state.json")
            with open(state_file, "w", encoding="utf-8") as sf:
                sf.write("{corrupted-json")

            p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
            mf = os.path.join(backup_dir, "manifest_20261214_030000.json")
            with open(p1, "wb") as f:
                f.write(b"DATA")
            with open(mf, "w", encoding="utf-8") as f:
                f.write('{"batch_id":"20261214_030000"}')

            # 1) 直接读取损坏状态必须抛异常
            with self.assertRaises(RuntimeError):
                _load_hedgedoc_uploads_state(state_file)

            # 2) 本地恢复链清理遇损坏状态必须 Fail-Closed（0 删除）
            local_prune = _prune_hedgedoc_uploads_archives(backup_dir, state_file)
            self.assertEqual(local_prune["deleted"], [])
            self.assertIn("error", local_prune)
            self.assertTrue(os.path.isfile(p1))

            # 3) 远端清理遇损坏状态必须 Fail-Closed（0 次 rm）
            rm_calls = []

            def fake_run(cmd, **kwargs):
                res = MagicMock(returncode=0, stderr="")
                if cmd[1] == "ls" and "--json" in cmd:
                    res.stdout = json.dumps(
                        [{"server_filename": "hedgedoc_db_20250101_030000.zip", "size": 100, "isdir": False}]
                    )
                elif cmd[1] == "ls":
                    res.stdout = "hedgedoc manifest\n"
                elif cmd[1] == "rm":
                    rm_calls.extend(cmd[3:])
                    res.stdout = "ok"
                else:
                    res.stdout = "ok"
                return res

            with patch.dict(os.environ, {"DRILL_MODE": "0"}, clear=False), \
                 patch("subprocess.run", side_effect=fake_run):
                remote_prune = _prune_remote_hedgedoc_backups("/fake/bdpan", state_file=state_file)
            self.assertTrue(remote_prune["skipped"])
            self.assertIn("error", remote_prune)
            self.assertEqual(rm_calls, [])

            # 4) _bdpan_sync_dir 遇损坏状态必须阻断 manifest 发布与远端清理
            uploaded = []

            def fake_sync(cmd, **kwargs):
                if cmd[1] == "upload":
                    uploaded.append(os.path.basename(cmd[2]))
                return fake_run(cmd, **kwargs)

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_sync), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok_s, detail_s = _bdpan_sync_dir(backup_dir)
            self.assertFalse(ok_s)
            self.assertIn("损坏", detail_s)
            self.assertNotIn("manifest_20261214_030000.json", uploaded)
            self.assertEqual(rm_calls, [])

            # 5) _backup_hedgedoc 遇损坏状态必须拒绝覆写且不降级触发全量打包
            tar_called = False

            def fake_hd_run(cmd, **kwargs):
                nonlocal tar_called
                if "tar" in cmd:
                    tar_called = True
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", os.path.join(tmp_root, "no_compose")), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=fake_hd_run):
                _backup_hedgedoc(include_uploads=True, base_dir=tmp_root, backup_dir=backup_dir)
            self.assertFalse(tar_called)
            self.assertEqual(open(state_file, "r", encoding="utf-8").read(), "{corrupted-json")

            # 6) 损坏的 bdpan_uploaded_files.json 也必须 Fail-Closed 中止同步（0 次 upload / 0 次 rm）
            os.remove(state_file)
            reg_path = _get_bdpan_uploaded_registry_path(tmp_root)
            with open(reg_path, "w", encoding="utf-8") as rf:
                rf.write("{bad-registry")
            uploaded.clear()
            rm_calls.clear()
            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_sync), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok_r, detail_r = _bdpan_sync_dir(backup_dir)
            self.assertFalse(ok_r)
            self.assertIn("损坏", detail_r)
            self.assertEqual(uploaded, [])
            self.assertEqual(rm_calls, [])

    def test_hedgedoc_remote_retention_rejects_three_solitary_part001_evicting_valid_baseline(self):
        """三次复核 P0 回归：三个未经权威清单确认的孤立 part_001（即使体积小于分卷上限）绝不得计为完整链挤掉唯一有效历史基线"""
        with tempfile.TemporaryDirectory() as tmp_root:
            state_file = os.path.join(tmp_root, "hedgedoc_uploads_state.json")
            with open(state_file, "w", encoding="utf-8") as sf:
                json.dump({"schema_version": 2, "baseline_batch_id": "20261220_030000", "chains": []}, sf)

            now_dt = real_datetime(2026, 12, 20, 3, 0, 0)  # cutoff = 2026-09-21
            remote_items = [
                # 唯一有效历史完整基线 (>90d，2 卷完整)
                {"server_filename": "hedgedoc_uploads_20260701_030000.zip.part_001", "size": 400 * 1024 * 1024, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20260701_030000.zip.part_002", "size": 120 * 1024 * 1024, "isdir": False},
                # 3 个近期孤立 part_001（体积均 < 400MiB，且不在本地权威 chains 中）
                {"server_filename": "hedgedoc_uploads_20261001_030000.zip.part_001", "size": 100 * 1024 * 1024, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261101_030000.zip.part_001", "size": 100 * 1024 * 1024, "isdir": False},
                {"server_filename": "hedgedoc_uploads_20261201_030000.zip.part_001", "size": 100 * 1024 * 1024, "isdir": False},
            ]
            rm_calls = []

            def fake_run(cmd, **kwargs):
                res = MagicMock(returncode=0, stderr="")
                if cmd[1] == "ls":
                    res.stdout = json.dumps(remote_items)
                elif cmd[1] == "rm":
                    rm_calls.extend(cmd[3:])
                    res.stdout = "ok"
                return res

            with patch.dict(os.environ, {"DRILL_MODE": "0"}, clear=False), \
                 patch("subprocess.run", side_effect=fake_run):
                pruned = _prune_remote_hedgedoc_backups("/fake/bdpan", state_file=state_file, retention_days=90, now=now_dt)

            self.assertFalse(pruned["skipped"])
            self.assertEqual(pruned["deleted"], [])
            self.assertEqual(rm_calls, [])

    def test_bdpan_sync_blocks_blind_upload_when_remote_ls_fails_timeout_or_504(self):
        """三次复核 P0 回归：bdpan ls --json 超时或返回 HTTP 504 时严禁盲传，阻断 manifest 与远端清理"""
        for label, ls_mode in (("timeout", "timeout"), ("http_504", "504")):
            with self.subTest(ls_mode=ls_mode), tempfile.TemporaryDirectory() as tmp_root:
                data_dir = os.path.join(tmp_root, "data")
                backup_dir = os.path.join(tmp_root, "backup")
                os.makedirs(data_dir, exist_ok=True)
                os.makedirs(backup_dir, exist_ok=True)

                p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
                mf = os.path.join(backup_dir, "manifest_20261214_030000.json")
                with open(p1, "wb") as f:
                    f.write(b"DATA-1")
                with open(mf, "w", encoding="utf-8") as f:
                    f.write('{"batch_id":"20261214_030000"}')

                upload_calls = []
                rm_calls = []

                def fake_run(cmd, **kwargs):
                    if cmd[1] == "ls" and "--json" in cmd:
                        if ls_mode == "timeout":
                            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
                        return MagicMock(returncode=1, stdout="", stderr="HTTP 504 Gateway Timeout")
                    if cmd[1] == "ls":
                        return MagicMock(returncode=0, stdout="hedgedoc manifest\n", stderr="")
                    if cmd[1] == "upload":
                        upload_calls.append(os.path.basename(cmd[2]))
                        return MagicMock(returncode=0, stdout="ok", stderr="")
                    if cmd[1] == "rm":
                        rm_calls.extend(cmd[3:])
                        return MagicMock(returncode=0, stdout="ok", stderr="")
                    return MagicMock(returncode=0, stdout="", stderr="")

                with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                     patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                     patch("subprocess.run", side_effect=fake_run), \
                     patch("time.sleep", return_value=None), \
                     patch("shutil.which", return_value="/fake/bdpan"):
                    ok, detail = _bdpan_sync_dir(backup_dir)

                self.assertFalse(ok)
                self.assertIn("远端目录查询失败，禁止盲传", detail)
                self.assertEqual(upload_calls, [])
                self.assertEqual(rm_calls, [])
                reg = _load_bdpan_uploaded_registry(_get_bdpan_uploaded_registry_path(tmp_root))
                self.assertEqual(reg["files"], {})

    def test_malformed_state_and_registry_internal_structures_fail_closed(self):
        """三次复核 P1 回归：{"pending":[]} 等内部结构畸形状态文件与去重清单必须 Fail-Closed，阻断 manifest 与清理"""
        bad_states = [
            ("pending_list", {"pending": []}),
            ("pending_null", {"pending": None}),
            ("pending_empty_archives", {"pending": {"batch_id": "20261214_030000", "mode": "full", "archive_names": []}}),
            ("pending_bad_mode", {"pending": {"batch_id": "20261214_030000", "mode": "weird", "archive_names": ["a.zip"]}}),
            ("chains_not_list", {"chains": "not-a-list"}),
            ("files_not_dict", {"files": []}),
            ("baseline_not_str", {"baseline_batch_id": 12345}),
        ]
        for case_name, payload in bad_states:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp_root:
                data_dir = os.path.join(tmp_root, "data")
                backup_dir = os.path.join(tmp_root, "backup")
                os.makedirs(data_dir, exist_ok=True)
                os.makedirs(backup_dir, exist_ok=True)

                state_file = os.path.join(data_dir, "hedgedoc_uploads_state.json")
                with open(state_file, "w", encoding="utf-8") as sf:
                    json.dump(payload, sf)

                p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
                mf = os.path.join(backup_dir, "manifest_20261214_030000.json")
                with open(p1, "wb") as f:
                    f.write(b"DATA")
                with open(mf, "w", encoding="utf-8") as f:
                    f.write('{"batch_id":"20261214_030000"}')

                with self.assertRaises(RuntimeError):
                    _load_hedgedoc_uploads_state(state_file)

                uploaded = []
                rm_calls = []

                def fake_run(cmd, **kwargs):
                    res = MagicMock(returncode=0, stderr="")
                    if cmd[1] == "ls" and "--json" in cmd:
                        res.stdout = "[]"
                    elif cmd[1] == "ls":
                        res.stdout = "hedgedoc manifest\n"
                    elif cmd[1] == "upload":
                        uploaded.append(os.path.basename(cmd[2]))
                        res.stdout = "ok"
                    elif cmd[1] == "rm":
                        rm_calls.extend(cmd[3:])
                        res.stdout = "ok"
                    else:
                        res.stdout = ""
                    return res

                with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                     patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                     patch("subprocess.run", side_effect=fake_run), \
                     patch("time.sleep", return_value=None), \
                     patch("shutil.which", return_value="/fake/bdpan"):
                    ok, _ = _bdpan_sync_dir(backup_dir)

                self.assertFalse(ok)
                self.assertNotIn("manifest_20261214_030000.json", uploaded)
                self.assertEqual(rm_calls, [])

        # 同样校验去重清单条目内部结构非法（size_bytes<=0 或 sha256 为空）
        with tempfile.TemporaryDirectory() as tmp_root:
            reg_path = os.path.join(tmp_root, "bdpan_uploaded_files.json")
            with open(reg_path, "w", encoding="utf-8") as rf:
                json.dump({"schema_version": 1, "files": {"lite-agent/hedgedoc/a.zip": {"size_bytes": 0, "sha256": ""}}}, rf)
            with self.assertRaises(RuntimeError):
                _load_bdpan_uploaded_registry(reg_path)

        # 四次复核 P1 回归：pending.files 内部条目畸形（如 size 非整数或为负）在读取、暂存与提交阶段均 Fail-Closed，绝不覆写正式基线
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)
            state_file = os.path.join(data_dir, "hedgedoc_uploads_state.json")

            bad_pending_state = {
                "schema_version": 2,
                "baseline_batch_id": "20261201_030000",
                "files": {"ok.png": {"size": 10, "mtime": 100}},
                "pending": {
                    "batch_id": "20261214_030000",
                    "mode": "diff",
                    "baseline_batch_id": "20261201_030000",
                    "archive_names": ["hedgedoc_uploads_diff_20261214_030000.zip"],
                    "files": {"bad.png": {"size": "broken", "mtime": 100}},
                },
            }
            with open(state_file, "w", encoding="utf-8") as sf:
                json.dump(bad_pending_state, sf)

            with self.assertRaises(RuntimeError):
                _load_hedgedoc_uploads_state(state_file)
            with self.assertRaises(RuntimeError):
                _commit_hedgedoc_uploads_state(
                    state_file,
                    uploaded_or_skipped_names={"hedgedoc_uploads_diff_20261214_030000.zip"},
                )

            # _save_hedgedoc_uploads_pending 同样拒绝写入畸形 inventory
            clean_state_file = os.path.join(data_dir, "clean_state.json")
            with self.assertRaises(RuntimeError):
                _save_hedgedoc_uploads_pending(
                    clean_state_file,
                    batch_id="20261214_030000",
                    mode="full",
                    inventory={"bad.png": {"size": -5, "mtime": 100}},
                    archive_names=["hedgedoc_uploads_20261214_030000.zip"],
                    changed_count=1,
                    deleted_files=[],
                )
            self.assertFalse(os.path.exists(clean_state_file))

    def test_bdpan_sync_blocks_exit0_error_json_and_rechecks_remote_after_upload_timeout(self):
        """四次复核 P0+建议回归：ls 退出码 0 返回错误 JSON 禁止盲传；上传超时重试前复核远端已入盘则直接确认避免重复上传"""
        # 1) bdpan ls 返回码 0 但 JSON 实为错误对象 / 缺列表字段 / files 为 null -> 全部 Fail-Closed 禁止盲传
        bad_ls_payloads = [
            ("error_code_504", '{"error_code": 504}'),
            ("errno_nonzero", '{"errno": -9999, "errmsg": "internal error"}'),
            ("empty_dict", "{}"),
            ("files_null", '{"files": null}'),
            ("non_dict_entry", '["unexpected-string"]'),
            ("list_with_error_dict", '[{"error_code": 504}]'),
            ("list_missing_filename", '[{"server_filename": "", "size": 10, "isdir": false}]'),
            ("list_bad_isdir_type", '[{"server_filename": "a.zip", "size": 10, "isdir": "false"}]'),
            ("list_bad_size_type", '[{"server_filename": "a.zip", "size": "10", "isdir": false}]'),
            ("list_missing_size", '[{"server_filename": "a.zip", "isdir": false}]'),
        ]
        for label, raw_stdout in bad_ls_payloads:
            with self.subTest(payload=label), tempfile.TemporaryDirectory() as tmp_root:
                data_dir = os.path.join(tmp_root, "data")
                backup_dir = os.path.join(tmp_root, "backup")
                os.makedirs(data_dir, exist_ok=True)
                os.makedirs(backup_dir, exist_ok=True)

                p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
                mf = os.path.join(backup_dir, "manifest_20261214_030000.json")
                with open(p1, "wb") as f:
                    f.write(b"DATA-1")
                with open(mf, "w", encoding="utf-8") as f:
                    f.write('{"batch_id":"20261214_030000"}')

                upload_calls = []
                rm_calls = []

                def fake_run(cmd, **kwargs):
                    if cmd[1] == "ls" and "--json" in cmd:
                        return MagicMock(returncode=0, stdout=raw_stdout, stderr="")
                    if cmd[1] == "ls":
                        return MagicMock(returncode=0, stdout="hedgedoc manifest\n", stderr="")
                    if cmd[1] == "upload":
                        upload_calls.append(os.path.basename(cmd[2]))
                        return MagicMock(returncode=0, stdout="ok", stderr="")
                    if cmd[1] == "rm":
                        rm_calls.extend(cmd[3:])
                        return MagicMock(returncode=0, stdout="ok", stderr="")
                    return MagicMock(returncode=0, stdout="", stderr="")

                with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                     patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                     patch("subprocess.run", side_effect=fake_run), \
                     patch("time.sleep", return_value=None), \
                     patch("shutil.which", return_value="/fake/bdpan"):
                    ok, detail = _bdpan_sync_dir(backup_dir)

                self.assertFalse(ok)
                self.assertIn("远端目录查询失败，禁止盲传", detail)
                self.assertEqual(upload_calls, [])
                self.assertEqual(rm_calls, [])

        # 2) 上传超时但文件实际已入盘：重试前重新查询远端发现等长文件 -> 直接确认成功，不再二次上传
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            backup_dir = os.path.join(tmp_root, "backup")
            os.makedirs(data_dir, exist_ok=True)
            os.makedirs(backup_dir, exist_ok=True)

            p1 = os.path.join(backup_dir, "hedgedoc_uploads_20261214_030000.zip.part_001")
            mf = os.path.join(backup_dir, "manifest_20261214_030000.json")
            with open(p1, "wb") as f:
                f.write(b"TIMEOUT-LANDED-DATA")
            with open(mf, "w", encoding="utf-8") as f:
                f.write('{"batch_id":"20261214_030000"}')

            upload_calls = []
            hedgedoc_ls_count = 0

            def fake_timeout_landed(cmd, **kwargs):
                nonlocal hedgedoc_ls_count
                if cmd[1] == "ls" and "--json" in cmd:
                    if cmd[2] == "lite-agent/hedgedoc":
                        hedgedoc_ls_count += 1
                        if hedgedoc_ls_count == 1:
                            return MagicMock(returncode=0, stdout="[]", stderr="")
                        return MagicMock(
                            returncode=0,
                            stdout=json.dumps(
                                [{"server_filename": os.path.basename(p1), "size": len(b"TIMEOUT-LANDED-DATA"), "isdir": False}]
                            ),
                            stderr="",
                        )
                    return MagicMock(returncode=0, stdout="[]", stderr="")
                if cmd[1] == "ls":
                    return MagicMock(returncode=0, stdout="hedgedoc manifest\n", stderr="")
                if cmd[1] == "upload":
                    fname = os.path.basename(cmd[2])
                    upload_calls.append(fname)
                    if fname == os.path.basename(p1):
                        raise subprocess.TimeoutExpired(cmd=cmd, timeout=3600)
                    return MagicMock(returncode=0, stdout="ok", stderr="")
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(data_dir, "bdpan.log")), \
                 patch("subprocess.run", side_effect=fake_timeout_landed), \
                 patch("time.sleep", return_value=None), \
                 patch("shutil.which", return_value="/fake/bdpan"):
                ok, _ = _bdpan_sync_dir(backup_dir)

            self.assertTrue(ok)
            self.assertEqual(upload_calls.count(os.path.basename(p1)), 1)
            self.assertIn("manifest_20261214_030000.json", upload_calls)
            reg = _load_bdpan_uploaded_registry(_get_bdpan_uploaded_registry_path(tmp_root))
            self.assertEqual(
                reg["files"]["lite-agent/hedgedoc/hedgedoc_uploads_20261214_030000.zip.part_001"]["source"],
                "remote_confirmed_after_retry",
            )

    def test_backup_hedgedoc_isolates_compose_permission_error_and_cleans_temp_dirs(self):
        """P1 回归：compose 600 PermissionError 不中断 pg_dump；明文 zip 不含 compose；zip 异常时 finally 回收临时目录"""
        import shutil

        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir = os.path.join(tmp_root, "data")
            os.makedirs(data_dir, exist_ok=True)
            compose_path = os.path.join(tmp_root, "docker-compose.yml")
            with open(compose_path, "w", encoding="utf-8") as cf:
                cf.write("services:\n  hedgedoc: {}\n")

            created_hd_dirs = []
            real_mkdtemp = tempfile.mkdtemp

            def _track_mkdtemp(**kwargs):
                d = real_mkdtemp(dir=tmp_root, **kwargs)
                created_hd_dirs.append(d)
                return d

            def _fake_pg_dump(cmd, **kwargs):
                if isinstance(cmd, list) and "pg_dump" in cmd:
                    kwargs["stdout"].write("-- pg_dump ok\n")
                return MagicMock(returncode=0, stdout="", stderr="")

            # 1) _backup_hedgedoc 在 compose copy2 抛 PermissionError 时仍保留 hedgedoc_db.sql
            with patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", compose_path), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=_fake_pg_dump), \
                 patch("tempfile.mkdtemp", side_effect=_track_mkdtemp), \
                 patch("shutil.copy2", side_effect=PermissionError("denied")):
                res = _backup_hedgedoc(include_uploads=False, base_dir=tmp_root, backup_dir=os.path.join(tmp_root, "backup"))

            self.assertEqual([os.path.basename(p) for p in res], ["hedgedoc_db.sql"])
            for d in created_hd_dirs:
                shutil.rmtree(d, ignore_errors=True)
            created_hd_dirs.clear()

            # 2) _backup_hedgedoc 外层非预期异常时必须兜底清理 tmp_dir
            with patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", compose_path), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=_fake_pg_dump), \
                 patch("tempfile.mkdtemp", side_effect=_track_mkdtemp), \
                 patch("lite_agent.features.sys_ops.backup_service.os.path.exists", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    _backup_hedgedoc(include_uploads=False, base_dir=tmp_root, backup_dir=os.path.join(tmp_root, "backup"))
            self.assertTrue(created_hd_dirs)
            for d in created_hd_dirs:
                self.assertFalse(os.path.exists(d), f"leaked tmp_dir: {d}")
            created_hd_dirs.clear()

            # 3) do_backup() 中：hedgedoc_db_*.zip 绝不纳入 docker-compose.yml；zip 失败时 backup_hd_db_ / backup_hd_uploads_ / hedgedoc_backup_ 全清理
            hd_stage = os.path.join(tmp_root, "hedgedoc_backup_stage")
            os.makedirs(hd_stage, exist_ok=True)
            db_sql = os.path.join(hd_stage, "hedgedoc_db.sql")
            up_tar = os.path.join(hd_stage, "hedgedoc_uploads_diff.tar.gz")
            meta_p = os.path.join(hd_stage, _HEDGEDOC_UPLOADS_META_FILE)
            comp_p = os.path.join(hd_stage, "docker-compose.yml")
            open(db_sql, "w", encoding="utf-8").write("-- sql\n")
            open(up_tar, "wb").write(b"tar-bytes")
            open(comp_p, "w", encoding="utf-8").write("secret-compose")
            with open(meta_p, "w", encoding="utf-8") as mf:
                json.dump({"mode": "diff", "has_tar": True, "changed_count": 1, "deleted_files": []}, mf)

            staged_db_files = []

            def _zip_capture_or_fail(cmd, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "zip":
                    zip_out = cmd[2]
                    cwd = kwargs.get("cwd") or "."
                    if "hedgedoc_db_" in zip_out:
                        staged_db_files.extend(os.listdir(cwd))
                        with zipfile.ZipFile(zip_out, "w") as zf:
                            for fn in os.listdir(cwd):
                                zf.write(os.path.join(cwd, fn), arcname=fn)
                        return MagicMock(returncode=0, stdout="", stderr="")
                    if "hedgedoc_uploads_diff_" in zip_out:
                        raise subprocess.CalledProcessError(1, cmd, stderr="simulated zip failure")
                    with zipfile.ZipFile(zip_out, "w") as zf:
                        zf.write(os.path.join(cwd, os.listdir(cwd)[0]) if os.listdir(cwd) else __file__, arcname="dummy")
                    return MagicMock(returncode=0, stdout="", stderr="")
                return MagicMock(returncode=1, stdout="", stderr="")

            with patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_root), \
                 patch("lite_agent.features.sys_ops.backup_service._BILLING_DIR", os.path.join(tmp_root, "no_billing")), \
                 patch("lite_agent.features.sys_ops.backup_service._HEDGEDOC_COMPOSE", compose_path), \
                 patch("lite_agent.features.sys_ops.backup_service._create_meili_dump", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_vaultwarden_bundle", return_value={"ok": False}), \
                 patch("lite_agent.features.sys_ops.backup_service._create_encrypted_config_bundle", return_value={"ok": False, "skipped": True, "reason": "test"}), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_mongodb", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_halo", return_value=None), \
                 patch("lite_agent.features.sys_ops.backup_service._backup_hedgedoc", return_value=[db_sql, up_tar, meta_p, comp_p]), \
                 patch("lite_agent.features.sys_ops.backup_service._safe_symlink", side_effect=shutil.copy2), \
                 patch("lite_agent.features.sys_ops.backup_service.subprocess.run", side_effect=_zip_capture_or_fail), \
                 patch("tempfile.mkdtemp", side_effect=_track_mkdtemp):
                do_backup()

            self.assertEqual(staged_db_files, ["hedgedoc_db.sql"])
            self.assertNotIn("docker-compose.yml", staged_db_files)
            self.assertFalse(os.path.exists(hd_stage), "hedgedoc_backup_stage must be cleaned in finally")
            for d in created_hd_dirs:
                self.assertFalse(os.path.exists(d), f"leaked backup tree_dir: {d}")

    def test_bdpan_504_and_minus9999_upload_backoff_excludes_deadline_and_list_ls(self):
        """P2 回归：504/-9999 上传启用 60->180->300s 退避与 3 次重试；context deadline exceeded 与 ls 不拖慢"""
        # 1) 两参默认调用（含 _list_bdpan_remote_files 场景）保持原有 10s -> 30s 契约
        self.assertEqual(_compute_retry_backoff(0, "HTTP 504 Gateway Timeout"), 10.0)
        self.assertEqual(_compute_retry_backoff(1, "HTTP 504 Gateway Timeout"), 30.0)

        # 2) 上传阶段瞬时网关错误识别：504 / -9999 命中，context deadline exceeded 明确排除
        self.assertTrue(_is_bdpan_transient_gateway_error("HTTP 状态: 504 / 错误码: -9999"))
        self.assertFalse(_is_bdpan_transient_gateway_error("Post upload: context deadline exceeded"))
        self.assertFalse(_is_bdpan_transient_gateway_error("HTTP 504 context deadline exceeded"))
        self.assertEqual(_compute_retry_backoff(0, "HTTP 状态: 504 / 错误码: -9999", for_upload=True), 60.0)
        self.assertEqual(_compute_retry_backoff(1, "HTTP 状态: 504 / 错误码: -9999", for_upload=True), 180.0)
        self.assertEqual(_compute_retry_backoff(2, "HTTP 状态: 504 / 错误码: -9999", for_upload=True), 300.0)
        self.assertEqual(_compute_retry_backoff(0, "context deadline exceeded", for_upload=True), 10.0)
        self.assertEqual(_compute_retry_backoff(1, "context deadline exceeded", for_upload=True), 30.0)

        # 3) _list_bdpan_remote_files 遇 504 仍保持 10s -> 30s 退避，不被拖慢
        ls_sleeps = []
        with patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr="HTTP 504 Gateway Timeout")), \
             patch("time.sleep", side_effect=lambda s: ls_sleeps.append(s)):
            ok_ls, _, _ = _list_bdpan_remote_files("/fake/bdpan", "lite-agent/data", max_retries=2)
        self.assertFalse(ok_ls)
        self.assertEqual(ls_sleeps, [10.0, 30.0])

        # 4) _bdpan_sync_dir 上传遇到 504/-9999 按 60/180/300s 重试 3 次（共 4 次尝试），并写入 RETRY_FAIL 日志
        with tempfile.TemporaryDirectory() as tmp_dir:
            fpath = os.path.join(tmp_dir, "data_20261221_030000.zip")
            log_path = os.path.join(tmp_dir, "bdpan.log")
            with open(fpath, "wb") as f:
                f.write(b"payload")
            upload_attempts = 0
            sleep_calls = []

            def _fake_504(cmd, **kwargs):
                nonlocal upload_attempts
                if cmd[1] == "ls" and "--json" in cmd:
                    return MagicMock(returncode=0, stdout="[]", stderr="")
                if cmd[1] == "ls":
                    return MagicMock(returncode=0, stdout="data\n", stderr="")
                if cmd[1] == "upload":
                    upload_attempts += 1
                    return MagicMock(returncode=1, stdout="", stderr="HTTP 状态: 504 / 错误码: -9999")
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("subprocess.run", side_effect=_fake_504), \
                 patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)), \
                 patch("shutil.which", return_value="/fake/bdpan"), \
                 patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_dir), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", log_path):
                ok, _ = _bdpan_sync_dir(tmp_dir)

            self.assertFalse(ok)
            self.assertEqual(upload_attempts, 4)
            self.assertEqual(sleep_calls, [60.0, 180.0, 300.0])
            log_text = open(log_path, "r", encoding="utf-8").read()
            self.assertIn("RETRY_FAIL: data_20261221_030000.zip", log_text)
            self.assertIn("-9999", log_text)

        # 5) _bdpan_sync_dir 上传遇到 context deadline exceeded 不触发 60/180/300s 长退避，保持 2 次重试 (3 次尝试)
        with tempfile.TemporaryDirectory() as tmp_dir:
            fpath = os.path.join(tmp_dir, "data_20261221_030001.zip")
            with open(fpath, "wb") as f:
                f.write(b"payload")
            deadline_attempts = 0
            deadline_sleeps = []

            def _fake_deadline(cmd, **kwargs):
                nonlocal deadline_attempts
                if cmd[1] == "ls" and "--json" in cmd:
                    return MagicMock(returncode=0, stdout="[]", stderr="")
                if cmd[1] == "ls":
                    return MagicMock(returncode=0, stdout="data\n", stderr="")
                if cmd[1] == "upload":
                    deadline_attempts += 1
                    return MagicMock(returncode=1, stdout="", stderr="context deadline exceeded")
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("subprocess.run", side_effect=_fake_deadline), \
                 patch("time.sleep", side_effect=lambda s: deadline_sleeps.append(s)), \
                 patch("shutil.which", return_value="/fake/bdpan"), \
                 patch("lite_agent.features.sys_ops.backup_service._BASE_DIR", tmp_dir), \
                 patch("lite_agent.features.sys_ops.backup_service._BDPAN_SYNC_LOG", os.path.join(tmp_dir, "bdpan.log")):
                ok2, _ = _bdpan_sync_dir(tmp_dir)

            self.assertFalse(ok2)
            self.assertEqual(deadline_attempts, 3)
            self.assertEqual(deadline_sleeps, [10.0, 30.0])
