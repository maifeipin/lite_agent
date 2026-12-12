"""
Features Sys Ops 备份与云同步业务服务 (features.sys_ops.backup_service)。
提供本地各数据库/服务数据打包与百度网盘异地快照备份。
为原 skills/ops_backup.py 的 canonical 业务实现。
"""

import sys, os, subprocess
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, List, Tuple, Dict, Any
from lite_agent.core.config_loader import load_config

# SQLite 在线一致性快照参数（试运行基线：busy_timeout=5s，单库总预算 60s，最多 2 次尝试）
_SQLITE_BUSY_TIMEOUT_MS = 5000
_SQLITE_BACKUP_BUDGET_SEC = 60.0
_SQLITE_BACKUP_MAX_ATTEMPTS = 2
_SQLITE_BACKUP_PAGES_PER_STEP = 256
_SQLITE_EXCLUDED_SUFFIXES = (".db-wal", ".db-shm", ".db-journal", ".lock")

_cfg = load_config() or {}
_default_billing_dir = os.environ.get("MAIL_STATEMENT_PARSER_DIR") or os.path.expanduser("~/mail-statement-parser")
_BILLING_DIR = _cfg.get("billing", {}).get("script_dir", _default_billing_dir)

# Vaultwarden 密码库数据目录（优先环境变量/配置，兼容宿主机默认值）
_backup_cfg = _cfg.get("backup", {}) if isinstance(_cfg.get("backup"), dict) else {}
_VAULTWARDEN_DATA = os.environ.get("VAULTWARDEN_DATA_DIR") or _backup_cfg.get("vaultwarden_data_dir") or "/opt/vaultwarden/vw-data"

# bdpan CLI 路径（百度官方 CLI，权限完整；bypy 依赖的旧 PCS API 已被百度限制）
_BDPAN_BIN = os.environ.get("BDPAN_BIN") or "/usr/local/bin/bdpan"
_BDPAN_REMOTE_DIR = "backup"  # bdpan 授权目录 /apps/bdpan/ 下的子目录

# Halo 数据目录（H2 嵌入式数据库）
_HALO_DATA = os.environ.get("HALO_DATA_DIR") or _backup_cfg.get("halo_data_dir") or "/root/.halo"

# 远端分类子目录（对应 /apps/bdpan/lite-agent/ 下的子目录）
_BDPAN_CATEGORIES = {
    "data": "data",
    "meilisearch": "meilisearch",
    "rsslite": "rsslite",
    "halo": "halo",
    "hedgedoc": "hedgedoc",
    "vaultwarden": "vaultwarden",
    "config_enc": "config_enc",
    "manifest": "manifest",
    "webmusic_media": "webmusic_media",
}

from lite_agent.core.constants import PROJECT_ROOT

# 上传日志文件路径
_BASE_DIR = PROJECT_ROOT
_BDPAN_SYNC_LOG = os.path.join(_BASE_DIR, "data", "bdpan_sync.log")

# 远端分类子目录列表（上传前按需 mkdir 用）
_BDPAN_REMOTE_SUBDIRS = [
    "lite-agent/data", "lite-agent/meilisearch", "lite-agent/rsslite",
    "lite-agent/halo", "lite-agent/hedgedoc", "lite-agent/vaultwarden",
    "lite-agent/config_enc", "lite-agent/manifest",
    "lite-agent/webmusic_media",
]

# 大文件自动分卷阈值（默认 400 MiB，避免撞上 bdpan 单次上传 ~35 分钟硬超时）
_BDPAN_DEFAULT_CHUNK_SIZE_MB = 400
_BDPAN_INTER_FILE_DELAY_SEC = 2.0
_BDPAN_AUTH_WARN_DAYS = 5
_HEDGEDOC_UPLOADS_STATE_FILENAME = "hedgedoc_uploads_state.json"
_BDPAN_AUTH_ALERT_STATE_FILENAME = "bdpan_auth_alert_state.json"


def _get_bdpan_chunk_size_bytes() -> int:
    raw = os.environ.get("BDPAN_CHUNK_SIZE_MB")
    if raw:
        try:
            mb = float(raw)
            if mb > 0:
                return max(1024, int(mb * 1024 * 1024))
        except ValueError:
            pass
    return _BDPAN_DEFAULT_CHUNK_SIZE_MB * 1024 * 1024

_DEFAULT_BACKUP_PASSPHRASE_ENV = "BACKUP_CONFIG_PASSPHRASE"
_DEFAULT_VW_CONTAINER = os.environ.get("VAULTWARDEN_CONTAINER_NAME") or "vaultwarden"
_VW_SECRET_BASENAMES = ("rsa_key.pem", "rsa_key.pub.pem", "rsa_key.der")


def _find_openssl_bin() -> str:
    import shutil
    found = shutil.which("openssl")
    if found:
        return found
    win_git_openssl = r"C:\Program Files\Git\usr\bin\openssl.exe"
    if os.path.exists(win_git_openssl):
        return win_git_openssl
    return "openssl"


def _sha256_file(file_path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _get_git_head_sha(repo_dir: str) -> Optional[str]:
    if not repo_dir or not os.path.isdir(repo_dir):
        return None
    try:
        res = subprocess.run(
            ["git", "-C", repo_dir, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        if res.returncode == 0:
            sha = (res.stdout or "").strip()
            return sha or None
    except Exception:
        pass
    return None


def _sanitize_env_file_content(
    raw_text: str,
    excluded_keys: Tuple[str, ...] = (_DEFAULT_BACKUP_PASSPHRASE_ENV,),
) -> str:
    """剔除恢复口令等敏感键，确保加密配置包内部绝不包含解密口令自身。"""
    import re
    excluded = {k.strip() for k in excluded_keys if k and k.strip()}
    kept_lines: List[str] = []
    for line in raw_text.splitlines(keepends=True):
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if m and m.group(1) in excluded:
            continue
        kept_lines.append(line)
    return "".join(kept_lines)


def _inspect_docker_container_state(container_name: str) -> str:
    """严格区分容器运行状态：返回 'running' | 'stopped' | 'not_found' | 'unknown'。

    权限不足、docker 不可达或超时一律返回 'unknown'，绝不误判为已停止。
    """
    try:
        res = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
            capture_output=True, text=True, timeout=10,
        )
        if res.returncode == 0:
            val = (res.stdout or "").strip().lower()
            if val == "true":
                return "running"
            if val == "false":
                return "stopped"
            return "unknown"
        err = (res.stderr or res.stdout or "").lower()
        if "no such object" in err or "no such container" in err:
            return "not_found"
        return "unknown"
    except Exception:
        return "unknown"


def _backup_vaultwarden_bundle(
    vw_data_dir: Optional[str] = None,
    out_zip_path: Optional[str] = None,
    *,
    container_name: str = _DEFAULT_VW_CONTAINER,
    stop_for_consistency: bool = True,
) -> Dict[str, Any]:
    """生成 Vaultwarden 同恢复点归档（db_backup.sqlite3 + attachments/ + sends/）。

    - 严格区分容器状态：
      * `unknown`（inspect 失败/无权限/超时）：直接失败，不降级热读；
      * `running`：在调用 `docker stop` 前即标记 `needs_restart=True`，即使 `docker stop` 超时或异常，
        `finally` 仍会检查并执行 `docker start` 恢复服务，且本批标为失败不发布清单；
      * `stopped` / `not_found` 或 `stop_for_consistency=False`：执行一致性 SQLite 在线快照；
    - `rsa_key.pem*` 私钥文件**不放入**明文 `vaultwarden_*.zip`，而是返回其路径由加密配置包纳入。
    """
    import shutil
    import tempfile
    import zipfile

    data_dir = vw_data_dir or _VAULTWARDEN_DATA
    db_path = os.path.join(data_dir, "db.sqlite3")
    if not os.path.isfile(db_path):
        return {"ok": False, "error": f"db.sqlite3 not found in {data_dir}"}

    needs_restart = False
    consistency_mode = "online_sqlite_backup"
    tmp_dir: Optional[str] = None
    attachment_count = 0
    sends_count = 0
    rsa_key_files: List[str] = []
    result: Dict[str, Any] = {"ok": False, "error": "uninitialized"}

    try:
        if stop_for_consistency and container_name:
            state = _inspect_docker_container_state(container_name)
            if state == "unknown":
                result = {
                    "ok": False,
                    "error": f"cannot determine state of container {container_name} (status=unknown)",
                    "consistency_mode": "inspect_failed",
                }
                return result
            if state == "running":
                # 先标记需要恢复：即使 docker stop 已生效但客户端超时，finally 仍确保拉起服务
                needs_restart = True
                stop_res = subprocess.run(
                    ["docker", "stop", "-t", "10", container_name],
                    capture_output=True, text=True, timeout=30,
                )
                if stop_res.returncode != 0:
                    err_msg = (stop_res.stderr or stop_res.stdout or f"exit {stop_res.returncode}").strip()[:200]
                    result = {
                        "ok": False,
                        "error": f"docker stop {container_name} failed: {err_msg}",
                        "consistency_mode": "stop_failed",
                    }
                    return result
                consistency_mode = "stopped_snapshot"

        tmp_dir = tempfile.mkdtemp(prefix="backup_vw_bundle_")
        snapshot_db = os.path.join(tmp_dir, "db_backup.sqlite3")
        snap_res = _snapshot_sqlite_db(db_path, snapshot_db)
        if snap_res.get("status") != "verified":
            result = {
                "ok": False,
                "error": f"vaultwarden sqlite snapshot failed: {snap_res.get('error')}",
                "consistency_mode": consistency_mode,
            }
            return result

        for secret_name in _VW_SECRET_BASENAMES:
            sec_path = os.path.join(data_dir, secret_name)
            if os.path.isfile(sec_path):
                rsa_key_files.append(sec_path)

        zip_target = out_zip_path or os.path.join(tmp_dir, "vaultwarden.zip")
        with zipfile.ZipFile(zip_target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(snapshot_db, arcname="db_backup.sqlite3")
            for sub_name in ("attachments", "sends"):
                sub_dir = os.path.join(data_dir, sub_name)
                if not os.path.isdir(sub_dir):
                    continue
                for root, _, filenames in os.walk(sub_dir):
                    for fn in sorted(filenames):
                        full = os.path.join(root, fn)
                        if not os.path.isfile(full):
                            continue
                        rel = os.path.relpath(full, data_dir).replace("\\", "/")
                        zf.write(full, arcname=rel)
                        if sub_name == "attachments":
                            attachment_count += 1
                        else:
                            sends_count += 1

        if not (os.path.isfile(zip_target) and os.path.getsize(zip_target) > 0):
            result = {"ok": False, "error": "generated vaultwarden zip is empty"}
            return result

        result = {
            "ok": True,
            "zip_path": zip_target,
            "consistency_mode": consistency_mode,
            "attachment_count": attachment_count,
            "sends_count": sends_count,
            "rsa_key_files": rsa_key_files,
        }
    except Exception as e:
        result = {
            "ok": False,
            "error": f"vaultwarden backup exception: {e}",
            "consistency_mode": "stop_timeout" if isinstance(e, subprocess.TimeoutExpired) else consistency_mode,
        }
    finally:
        if needs_restart:
            restart_err = None
            try:
                start_res = subprocess.run(
                    ["docker", "start", container_name],
                    capture_output=True, text=True, timeout=30, check=False,
                )
                if start_res.returncode != 0:
                    restart_err = (start_res.stderr or start_res.stdout or f"exit {start_res.returncode}").strip()[:200]
            except Exception as e:
                restart_err = str(e)
            if restart_err:
                print(f"  [vaultwarden] ERROR: failed to restart container {container_name}: {restart_err}")
                prev_err = result.get("error")
                result["ok"] = False
                result["restart_failed"] = True
                result["error"] = (
                    f"{prev_err}; docker start {container_name} failed: {restart_err}"
                    if prev_err else f"docker start {container_name} failed: {restart_err}"
                )
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return result


def _create_encrypted_config_bundle(
    base_dir: str,
    out_enc_path: str,
    *,
    passphrase_env: str = _DEFAULT_BACKUP_PASSPHRASE_ENV,
    htpasswd_path: Optional[str] = None,
    env_files: Optional[List[str]] = None,
    vw_secret_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """将配置、鉴权、白名单环境文件与 Vaultwarden 私钥打成 AES-256-CBC-PBKDF2 加密包。

    安全硬规则：
    - 加密口令仅从环境变量读取（`openssl -pass env:<VAR>`），绝不出现在命令行或包内；
    - 纳入的环境文件会自动剔除 `BACKUP_CONFIG_PASSPHRASE`（及 `passphrase_env`）自身。
    """
    import shutil
    import tarfile
    import tempfile

    passphrase = os.environ.get(passphrase_env, "")
    if not passphrase or not passphrase.strip():
        passphrase_file = (
            os.environ.get("BACKUP_CONFIG_PASSPHRASE_FILE", "").strip()
            or os.path.expanduser("~/.config/lite_agent_dr/backup_passphrase")
        )
        if passphrase_file and os.path.isfile(passphrase_file):
            try:
                with open(passphrase_file, "r", encoding="utf-8") as pf:
                    passphrase = pf.read().strip()
            except Exception:
                passphrase = ""
    if not passphrase or not passphrase.strip():
        return {"ok": False, "skipped": True, "reason": f"{passphrase_env} not set"}

    tmp_dir = tempfile.mkdtemp(prefix="backup_cfg_enc_")
    try:
        try:
            os.chmod(tmp_dir, 0o700)
        except Exception:
            pass

        stage_dir = os.path.join(tmp_dir, "stage")
        os.makedirs(stage_dir, exist_ok=True)
        included: List[str] = []

        # 1. config.json
        cfg_src = os.path.join(base_dir, "config.json")
        if os.path.isfile(cfg_src):
            shutil.copy2(cfg_src, os.path.join(stage_dir, "config.json"))
            included.append("config.json")

        # 2. conf.d/*.json（排除 .example / .bak / 锁文件）
        conf_d_src = os.path.join(base_dir, "conf.d")
        if os.path.isdir(conf_d_src):
            conf_d_dst = os.path.join(stage_dir, "conf.d")
            os.makedirs(conf_d_dst, exist_ok=True)
            for fn in sorted(os.listdir(conf_d_src)):
                if fn.startswith(".") or fn.endswith((".example", ".bak", ".lock")):
                    continue
                full = os.path.join(conf_d_src, fn)
                if os.path.isfile(full):
                    shutil.copy2(full, os.path.join(conf_d_dst, fn))
                    included.append(f"conf.d/{fn}")

        # 3. dashboard.htpasswd（与登录端 http_adapter.py 复用同一路径规则：顶层 dashboard_htpasswd_path，默认 /etc/nginx/conf.d/dashboard.htpasswd）
        import json as _json
        runtime_cfg: Dict[str, Any] = {}
        if os.path.isfile(cfg_src):
            try:
                with open(cfg_src, "r", encoding="utf-8") as cf:
                    loaded_cfg = _json.load(cf)
                if isinstance(loaded_cfg, dict):
                    runtime_cfg = loaded_cfg
            except Exception:
                runtime_cfg = {}
        if not runtime_cfg and isinstance(_cfg, dict):
            runtime_cfg = _cfg

        ht_candidates: List[str] = []
        if htpasswd_path:
            ht_candidates.append(htpasswd_path)
        if os.environ.get("LITE_AGENT_HTPASSWD_PATH"):
            ht_candidates.append(os.environ["LITE_AGENT_HTPASSWD_PATH"].strip())
        top_ht = runtime_cfg.get("dashboard_htpasswd_path")
        if top_ht:
            ht_candidates.append(str(top_ht).strip())
        api_ht = ((runtime_cfg.get("channels", {}) or {}).get("api", {}) or {}).get("htpasswd_path")
        if api_ht:
            ht_candidates.append(str(api_ht).strip())
        ht_candidates.extend([
            "/etc/nginx/conf.d/dashboard.htpasswd",
            os.path.join(base_dir, "data", "dashboard.htpasswd"),
            "/etc/nginx/dashboard.htpasswd",
        ])
        for cand in ht_candidates:
            if cand and os.path.isfile(cand):
                shutil.copy2(cand, os.path.join(stage_dir, "dashboard.htpasswd"))
                included.append("dashboard.htpasswd")
                break

        # 4. 白名单生产环境文件（强制剔除恢复口令自身；显式指定时缺失即报错阻断发布，默认候选保持可选）
        explicit_env_files = False
        if env_files is not None:
            explicit_env_files = True
        else:
            raw_env_list = os.environ.get("BACKUP_ENV_FILES", "").strip()
            if raw_env_list:
                explicit_env_files = True
                sep = os.pathsep
                env_files = [
                    p.strip()
                    for part in raw_env_list.split(",")
                    for p in part.split(sep)
                    if p.strip()
                ]
            else:
                env_files = [
                    os.path.join(base_dir, ".env"),
                    "/etc/lite_agent/lite_agent.env",
                    "/etc/default/lite-agent",
                ]
        excluded_env_keys = tuple({passphrase_env, _DEFAULT_BACKUP_PASSPHRASE_ENV})
        env_dst_dir = os.path.join(stage_dir, "env")
        missing_explicit_env: List[str] = []
        for idx, env_path in enumerate(env_files):
            if not env_path or not os.path.isfile(env_path):
                if explicit_env_files:
                    missing_explicit_env.append(str(env_path))
                continue
            os.makedirs(env_dst_dir, exist_ok=True)
            base_name = os.path.basename(env_path).lstrip(".") or f"env_{idx}"
            dst_name = f"{idx:02d}_{base_name}"
            with open(env_path, "r", encoding="utf-8", errors="replace") as rf:
                sanitized = _sanitize_env_file_content(rf.read(), excluded_keys=excluded_env_keys)
            with open(os.path.join(env_dst_dir, dst_name), "w", encoding="utf-8", newline="\n") as wf:
                wf.write(sanitized)
            included.append(f"env/{dst_name}")

        if missing_explicit_env:
            return {
                "ok": False,
                "error": f"missing explicit env file(s): {', '.join(missing_explicit_env)}",
                "included": included,
            }

        # 5. Vaultwarden 私钥文件（rsa_key.pem 等，绝不放入明文 zip）
        if vw_secret_files:
            vw_sec_dst = os.path.join(stage_dir, "vw-secrets")
            for sec_path in vw_secret_files:
                if sec_path and os.path.isfile(sec_path):
                    os.makedirs(vw_sec_dst, exist_ok=True)
                    sec_name = os.path.basename(sec_path)
                    shutil.copy2(sec_path, os.path.join(vw_sec_dst, sec_name))
                    included.append(f"vw-secrets/{sec_name}")

        # 逐项强校验必需恢复物料：缺失主配置、conf.d 或面板鉴权文件均不得标为 OK
        missing_required: List[str] = []
        if "config.json" not in included:
            missing_required.append("config.json")
        if not any(item.startswith("conf.d/") for item in included):
            missing_required.append("conf.d/*")
        if "dashboard.htpasswd" not in included:
            missing_required.append("dashboard.htpasswd")
        if missing_required:
            return {
                "ok": False,
                "error": f"missing required config items: {', '.join(missing_required)}",
                "included": included,
            }

        tar_path = os.path.join(tmp_dir, "config_bundle.tar.gz")
        with tarfile.open(tar_path, "w:gz") as tf:
            for item in sorted(os.listdir(stage_dir)):
                tf.add(os.path.join(stage_dir, item), arcname=item)

        openssl_bin = _find_openssl_bin()
        enc_env = os.environ.copy()
        enc_env[passphrase_env] = passphrase
        res = subprocess.run(
            [
                openssl_bin, "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000",
                "-md", "sha256", "-salt",
                "-in", tar_path,
                "-out", out_enc_path,
                "-pass", f"env:{passphrase_env}",
            ],
            capture_output=True, text=True, timeout=60, env=enc_env,
        )
        if res.returncode != 0 or not os.path.isfile(out_enc_path) or os.path.getsize(out_enc_path) == 0:
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()[:300]
            return {"ok": False, "error": f"openssl encrypt failed: {err}"}

        try:
            os.chmod(out_enc_path, 0o600)
        except Exception:
            pass
        return {"ok": True, "path": out_enc_path, "included": included}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _build_and_publish_manifest(
    backup_dir: str,
    batch_id: str,
    artifacts: Dict[str, str],
    *,
    base_dir: str,
    billing_dir: str,
    vw_consistency_mode: Optional[str] = None,
    vw_attachment_count: Optional[int] = None,
    vw_sends_count: Optional[int] = None,
    config_enc_included: Optional[List[str]] = None,
) -> str:
    """最后一步原子发布整批清单 manifest_<batch_id>.json（含 SHA-256 与提交 SHA）。"""
    artifact_entries: Dict[str, Dict[str, Any]] = {}
    backup_root_abs = os.path.abspath(backup_dir)
    for key, fpath in sorted(artifacts.items()):
        if not fpath or not os.path.isfile(fpath):
            continue
        fpath_abs = os.path.abspath(fpath)
        try:
            relpath = os.path.relpath(fpath_abs, backup_root_abs).replace("\\", "/")
        except ValueError:
            relpath = os.path.basename(fpath_abs)
        if relpath.startswith("../") or relpath == "..":
            relpath = os.path.basename(fpath_abs)
        artifact_entries[key] = {
            "filename": os.path.basename(fpath_abs),
            "relpath": relpath,
            "sha256": _sha256_file(fpath_abs),
            "size_bytes": os.path.getsize(fpath_abs),
        }

    manifest = {
        "schema_version": 1,
        "batch_id": batch_id,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "git_commits": {
            "lite_agent": _get_git_head_sha(base_dir),
            "mail_statement_parser": _get_git_head_sha(billing_dir),
        },
        "vaultwarden": {
            "consistency_mode": vw_consistency_mode,
            "attachment_count": vw_attachment_count,
            "sends_count": vw_sends_count,
        },
        "config_enc_included": list(config_enc_included or []),
        "artifacts": artifact_entries,
    }
    manifest_path = os.path.join(backup_dir, f"manifest_{batch_id}.json")
    _write_json_atomic(manifest_path, manifest)
    return manifest_path


def _backup_vaultwarden() -> Optional[str]:
    """对 Vaultwarden 的 SQLite 数据库做一致性快照，返回临时备份文件路径或 None"""
    db_path = os.path.join(_VAULTWARDEN_DATA, "db.sqlite3")
    if not os.path.exists(db_path):
        return None
    snapshot_path = os.path.join(_VAULTWARDEN_DATA, "db_backup.sqlite3")
    try:
        subprocess.run(
            ["sqlite3", db_path, f".backup '{snapshot_path}'"],
            check=True, capture_output=True, timeout=30
        )
        return snapshot_path
    except Exception:
        # 如果 sqlite3 命令不可用，直接使用原文件（仍然安全，因为是加密密文）
        return db_path


def _get_meili_key_from_docker() -> Optional[str]:
    """尝试从 docker inspect 获取 Meilisearch 容器的实际 master_key（fallback）"""
    try:
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0:
            return None
        meili_container = None
        for name in result.stdout.strip().split('\n'):
            if 'meili' in name.lower():
                meili_container = name.strip()
                break
        if not meili_container:
            return None
        result = subprocess.run(
            ["docker", "inspect", "--format",
             "{{range .Config.Env}}{{println .}}{{end}}", meili_container],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0:
            return None
        for line in result.stdout.split('\n'):
            if line.startswith('MEILI_MASTER_KEY='):
                return line.split('=', 1)[1].strip()
        return None
    except Exception:
        return None


def _create_meili_dump() -> Optional[str]:
    """触发 Meilisearch 生成备份 Dump，返回最新的 .dump 文件路径或 None"""
    import urllib.request
    import urllib.error
    import json

    cfg = load_config() or {}
    meili_cfg = cfg.get("meilisearch", {})
    url_base = meili_cfg.get("url", "http://127.0.0.1:7700")
    key = meili_cfg.get("master_key", "")

    def _make_headers(api_key):
        return {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

    def _trigger_dump(api_key):
        """触发 dump，返回 task_uid 或 "invalid_api_key" 或 None"""
        headers = _make_headers(api_key)
        req = urllib.request.Request(f"{url_base}/dumps", headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                return data.get("taskUid")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                try:
                    err_body = e.read().decode('utf-8', errors='ignore')
                except Exception:
                    err_body = ""
                if "invalid_api_key" in err_body or "invalid_api_key" in err_body.lower():
                    return "invalid_api_key"
                print(f"Failed to trigger Meilisearch dump: HTTP {e.code} - {err_body[:200]}")
                return None
            print(f"Failed to trigger Meilisearch dump: HTTP {e.code}")
            return None
        except Exception as e:
            print(f"Failed to trigger Meilisearch dump: {e}")
            return None

    # 1. 触发 Dump（先尝试 config 中的 key，invalid_api_key 时 fallback 到 docker inspect）
    task_uid = _trigger_dump(key)
    if task_uid == "invalid_api_key":
        print("  [meilisearch] config key invalid, trying docker inspect fallback...")
        docker_key = _get_meili_key_from_docker()
        if docker_key:
            key = docker_key
            task_uid = _trigger_dump(key)
        else:
            print("  [meilisearch] docker inspect fallback failed: container not found")
            return None

    if not task_uid or task_uid == "invalid_api_key":
        return None

    # 2. 轮询等待成功 (最大等待 180s，适应 200MB+ 索引数据 dump 耗时)
    headers = _make_headers(key)
    dumps_dir = "/home/liteagent/meilisearch/meili_data/dumps"
    for _ in range(180):
        req_status = urllib.request.Request(f"{url_base}/tasks/{task_uid}", headers=headers)
        try:
            with urllib.request.urlopen(req_status) as resp:
                task_data = json.loads(resp.read().decode('utf-8'))
                status = task_data.get("status")
                if status == "succeeded":
                    if os.path.exists(dumps_dir):
                        # 严格按本次任务返回的 dumpUid 精准定位，坚决不使用 mtime 兜底防止误选并发或手工 dump
                        dump_uid = (task_data.get("details") or {}).get("dumpUid")
                        if dump_uid:
                            exact_path = os.path.join(dumps_dir, f"{dump_uid}.dump")
                            if os.path.isfile(exact_path):
                                return exact_path
                            print(f"Meilisearch dump task succeeded but dump file not found: {exact_path}")
                            return None
                        print(f"Meilisearch dump task succeeded but details.dumpUid is missing: {task_data}")
                        return None
                    return None
                elif status == "failed":
                    print(f"Meilisearch dump task failed: {task_data.get('error')}")
                    return None
        except Exception as e:
            print(f"Error checking dump task status: {e}")

        time.sleep(1.0)

    print("Meilisearch dump timed out (180s)")
    return None


def _clean_meili_dumps_after_archive(current_dump: str) -> None:
    """ZIP 归档成功后清理：仅清理确认由本服务任务生成且已成功归档的当前 dump 文件。

    坚决不扫描或误删目录中任何其他文件（包括人工通过 API 创建的 dump、未归档的恢复文件等）。
    """
    try:
        if current_dump and os.path.isfile(current_dump):
            os.remove(current_dump)
    except Exception as e:
        print(f"Failed to remove archived meili dump {current_dump}: {e}")


_HEDGEDOC_COMPOSE = "/app/hedgedoc/docker-compose.yml"
_HEDGEDOC_DB_CONTAINER = "hedgedoc_database_1"
_HEDGEDOC_UPLOADS_VOLUME = "hedgedoc_hedgedoc_uploads"
_HEDGEDOC_UPLOADS_META_FILE = "hedgedoc_uploads_meta.json"
_HEDGEDOC_UPLOADS_UNCHANGED_MARKER = "hedgedoc_uploads_unchanged.marker"


def _get_hedgedoc_uploads_state_path(base_dir: Optional[str] = None) -> str:
    return os.path.join(base_dir or _BASE_DIR, "data", _HEDGEDOC_UPLOADS_STATE_FILENAME)


def _load_hedgedoc_uploads_state(state_file: str) -> Dict[str, Any]:
    import json
    if not state_file or not os.path.exists(state_file):
        return {}
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_hedgedoc_uploads_pending(
    state_file: str,
    *,
    batch_id: str,
    mode: str,
    inventory: Dict[str, Dict[str, int]],
    archive_names: List[str],
    changed_count: int,
    deleted_files: List[str],
) -> None:
    """将本次待上传的 uploads 清单暂存到 pending 字段；绝不提前覆盖已确认同步的 files 基线。"""
    state = _load_hedgedoc_uploads_state(state_file)
    state["pending"] = {
        "batch_id": batch_id,
        "mode": mode,
        "files": inventory,
        "archive_names": list(archive_names),
        "changed_count": int(changed_count),
        "deleted_files": list(deleted_files),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _write_json_atomic(state_file, state)


def _commit_hedgedoc_uploads_state(
    state_file: str,
    *,
    uploaded_or_skipped_names: Optional[set] = None,
) -> bool:
    """仅当 pending 对应的全部归档/分卷均已成功上传或已存在跳过时，正式推进已确认基线。"""
    state = _load_hedgedoc_uploads_state(state_file)
    pending = state.get("pending")
    if not isinstance(pending, dict):
        return False
    pending_archives = [str(n) for n in (pending.get("archive_names") or []) if n]
    if uploaded_or_skipped_names is not None and pending_archives:
        if not all(name in uploaded_or_skipped_names for name in pending_archives):
            return False

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    mode = str(pending.get("mode") or "full")
    batch_id = str(pending.get("batch_id") or "")
    new_state = {
        "baseline_batch_id": batch_id if mode == "full" or not state.get("baseline_batch_id") else state.get("baseline_batch_id"),
        "last_mode": mode,
        "last_batch_id": batch_id,
        "last_changed_count": int(pending.get("changed_count") or 0),
        "last_deleted_count": len(pending.get("deleted_files") or []),
        "files": pending.get("files") if isinstance(pending.get("files"), dict) else {},
        "updated_at": now_str,
    }
    _write_json_atomic(state_file, new_state)
    return True


def _compute_uploads_diff(
    current_inventory: Dict[str, Dict[str, int]],
    synced_inventory: Dict[str, Dict[str, int]],
) -> Tuple[List[str], List[str]]:
    """对比当前卷文件清单与已确认同步基线，返回 (changed_files, deleted_files)。"""
    changed: List[str] = []
    for relpath in sorted(current_inventory.keys()):
        cur = current_inventory[relpath]
        prev = synced_inventory.get(relpath)
        if not isinstance(prev, dict):
            changed.append(relpath)
        elif int(prev.get("size", -1)) != int(cur.get("size", -2)) or int(prev.get("mtime", -1)) != int(cur.get("mtime", -2)):
            changed.append(relpath)
    deleted = sorted(relpath for relpath in synced_inventory.keys() if relpath not in current_inventory)
    return changed, deleted


def _scan_hedgedoc_uploads_inventory() -> Optional[Dict[str, Dict[str, int]]]:
    """只读扫描 hedgedoc_hedgedoc_uploads 卷内所有普通文件的 (size, mtime) 清单。"""
    try:
        res = subprocess.run(
            [
                "docker", "run", "--rm",
                "-v", f"{_HEDGEDOC_UPLOADS_VOLUME}:/data:ro",
                "postgres:13-alpine",
                "sh", "-c", 'cd /data && find . -type f -exec stat -c "%s %Y %n" {} +',
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
    except Exception as e:
        print(f"  [hedgedoc] uploads inventory scan failed: {e}")
        return None

    inventory: Dict[str, Dict[str, int]] = {}
    for line in (res.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(" ", 2)
        if len(parts) != 3:
            continue
        try:
            size = int(parts[0])
            mtime = int(parts[1])
        except ValueError:
            continue
        rel = parts[2].strip()
        if rel.startswith("./"):
            rel = rel[2:]
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            continue
        inventory[rel] = {"size": size, "mtime": mtime}
    return inventory


def _split_file_if_large(file_path: str, chunk_size_bytes: Optional[int] = None) -> List[str]:
    """当单文件超过分卷阈值时，按固定大小流式切分为 .part_001/.part_002/... 并删除原大文件。"""
    limit = int(chunk_size_bytes) if chunk_size_bytes is not None else _get_bdpan_chunk_size_bytes()
    if limit <= 0 or not os.path.isfile(file_path):
        return [file_path] if os.path.isfile(file_path) else []
    total_size = os.path.getsize(file_path)
    if total_size <= limit:
        return [file_path]

    part_paths: List[str] = []
    written_total = 0
    buf_size = 4 * 1024 * 1024
    try:
        with open(file_path, "rb") as src:
            part_idx = 1
            while True:
                remaining = limit
                part_path = f"{file_path}.part_{part_idx:03d}"
                part_written = 0
                with open(part_path, "wb") as dst:
                    while remaining > 0:
                        chunk = src.read(min(buf_size, remaining))
                        if not chunk:
                            break
                        dst.write(chunk)
                        n = len(chunk)
                        remaining -= n
                        part_written += n
                        written_total += n
                if part_written == 0:
                    try:
                        os.remove(part_path)
                    except Exception:
                        pass
                    break
                part_paths.append(part_path)
                if part_written < limit:
                    break
                part_idx += 1

        if written_total != total_size or not part_paths:
            raise RuntimeError(f"split size mismatch: expected {total_size}, wrote {written_total}")

        os.remove(file_path)
        return part_paths
    except Exception:
        for p in part_paths:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        raise


def _backup_hedgedoc(include_uploads: bool = True) -> list:
    """备份 HedgeDoc：数据库 pg_dump + 可选 uploads 差异/基线卷打包 + docker-compose.yml，返回临时文件路径列表"""
    import json
    import tempfile
    import shutil

    tmp_dir = tempfile.mkdtemp(prefix="hedgedoc_backup_")
    results = []

    # 1. 数据库 pg_dump（非空才计入成功）
    try:
        db_dump = os.path.join(tmp_dir, "hedgedoc_db.sql")
        with open(db_dump, "w") as f:
            subprocess.run(
                ["docker", "exec", _HEDGEDOC_DB_CONTAINER,
                 "pg_dump", "-U", "hedgedoc", "hedgedoc"],
                stdout=f,
                stderr=subprocess.PIPE,
                timeout=300,
                check=True
            )
        if os.path.isfile(db_dump) and os.path.getsize(db_dump) > 0:
            results.append(db_dump)
            print(f"  [hedgedoc] DB dump: {os.path.getsize(db_dump) // 1024} KB")
        else:
            try:
                os.remove(db_dump)
            except Exception:
                pass
            print("  [hedgedoc] DB dump failed: empty output")
    except Exception as e:
        print(f"  [hedgedoc] DB dump failed: {e}")

    # 2. uploads 卷差异/全量打包（按需执行，非空才计入成功）
    if include_uploads:
        try:
            state_file = _get_hedgedoc_uploads_state_path()
            state = _load_hedgedoc_uploads_state(state_file)
            synced_files = state.get("files") if isinstance(state.get("files"), dict) else {}
            current_inventory = _scan_hedgedoc_uploads_inventory()

            if current_inventory is not None and synced_files:
                changed_files, deleted_files = _compute_uploads_diff(current_inventory, synced_files)
                meta_path = os.path.join(tmp_dir, _HEDGEDOC_UPLOADS_META_FILE)
                if not changed_files:
                    marker_path = os.path.join(tmp_dir, _HEDGEDOC_UPLOADS_UNCHANGED_MARKER)
                    with open(marker_path, "w", encoding="utf-8") as mf:
                        mf.write("unchanged\n")
                    with open(meta_path, "w", encoding="utf-8") as jf:
                        json.dump(
                            {
                                "mode": "unchanged",
                                "baseline_batch_id": state.get("baseline_batch_id"),
                                "changed_count": 0,
                                "deleted_files": deleted_files,
                                "total_files": len(current_inventory),
                                "inventory": current_inventory,
                            },
                            jf,
                            ensure_ascii=False,
                        )
                    results.extend([marker_path, meta_path])
                    print(f"  [hedgedoc] uploads diff: 0 changed, {len(deleted_files)} deleted (skipped archive)")
                else:
                    diff_list_path = os.path.join(tmp_dir, "diff_files.txt")
                    with open(diff_list_path, "w", encoding="utf-8") as lf:
                        for rel in changed_files:
                            lf.write(rel + "\n")
                    uploads_diff_tar = os.path.join(tmp_dir, "hedgedoc_uploads_diff.tar.gz")
                    subprocess.run(
                        [
                            "docker", "run", "--rm",
                            "-v", f"{_HEDGEDOC_UPLOADS_VOLUME}:/data:ro",
                            "-v", f"{tmp_dir}:/backup",
                            "postgres:13-alpine",
                            "tar", "-czf", "/backup/hedgedoc_uploads_diff.tar.gz",
                            "-C", "/data", "-T", "/backup/diff_files.txt",
                        ],
                        capture_output=True,
                        timeout=600,
                        check=True,
                    )
                    if os.path.isfile(uploads_diff_tar) and os.path.getsize(uploads_diff_tar) > 0:
                        with open(meta_path, "w", encoding="utf-8") as jf:
                            json.dump(
                                {
                                    "mode": "diff",
                                    "baseline_batch_id": state.get("baseline_batch_id"),
                                    "changed_count": len(changed_files),
                                    "changed_files": changed_files,
                                    "deleted_files": deleted_files,
                                    "total_files": len(current_inventory),
                                    "inventory": current_inventory,
                                },
                                jf,
                                ensure_ascii=False,
                            )
                        results.extend([uploads_diff_tar, meta_path])
                        print(
                            f"  [hedgedoc] uploads diff: {len(changed_files)} changed, "
                            f"{os.path.getsize(uploads_diff_tar) // 1024} KB"
                        )
                    else:
                        try:
                            os.remove(uploads_diff_tar)
                        except Exception:
                            pass
                        print("  [hedgedoc] uploads diff backup failed: empty archive")
            else:
                # 首次建立基线（或扫描降级）：执行全量打包
                uploads_tar = os.path.join(tmp_dir, "hedgedoc_uploads.tar.gz")
                subprocess.run(
                    ["docker", "run", "--rm",
                     "-v", f"{_HEDGEDOC_UPLOADS_VOLUME}:/data:ro",
                     "-v", f"{tmp_dir}:/backup",
                     "postgres:13-alpine",
                     "tar", "czf", "/backup/hedgedoc_uploads.tar.gz", "/data"],
                    capture_output=True,
                    timeout=600,
                    check=True
                )
                if os.path.isfile(uploads_tar) and os.path.getsize(uploads_tar) > 0:
                    results.append(uploads_tar)
                    if current_inventory is not None:
                        meta_path = os.path.join(tmp_dir, _HEDGEDOC_UPLOADS_META_FILE)
                        with open(meta_path, "w", encoding="utf-8") as jf:
                            json.dump(
                                {
                                    "mode": "full",
                                    "baseline_batch_id": None,
                                    "changed_count": len(current_inventory),
                                    "deleted_files": [],
                                    "total_files": len(current_inventory),
                                    "inventory": current_inventory,
                                },
                                jf,
                                ensure_ascii=False,
                            )
                        results.append(meta_path)
                    print(f"  [hedgedoc] uploads full baseline: {os.path.getsize(uploads_tar) // (1024*1024)} MB")
                else:
                    try:
                        os.remove(uploads_tar)
                    except Exception:
                        pass
                    print("  [hedgedoc] uploads backup failed: empty archive")
        except Exception as e:
            print(f"  [hedgedoc] uploads backup failed: {e}")

    # 3. docker-compose.yml
    if os.path.exists(_HEDGEDOC_COMPOSE):
        compose_dst = os.path.join(tmp_dir, "docker-compose.yml")
        shutil.copy2(_HEDGEDOC_COMPOSE, compose_dst)
        results.append(compose_dst)

    if not results:
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass

    return results


def _collect_latest_manifest_referenced_files(backup_dir: str) -> set:
    """收集 backup_dir 中最新已发布 manifest 及其引用的全部归档文件名，清理旧件时严禁误删。"""
    import json

    protected = set()
    if not os.path.isdir(backup_dir):
        return protected
    manifests = sorted(
        fn for fn in os.listdir(backup_dir)
        if fn.startswith("manifest_") and fn.endswith(".json")
    )
    if not manifests:
        return protected
    latest_name = manifests[-1]
    latest_path = os.path.join(backup_dir, latest_name)
    try:
        with open(latest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        arts = data.get("artifacts") if isinstance(data, dict) else None
        if isinstance(arts, dict) and arts:
            protected.add(latest_name)
            for entry in arts.values():
                if not isinstance(entry, dict):
                    continue
                if entry.get("filename"):
                    protected.add(str(entry["filename"]))
                if entry.get("relpath"):
                    protected.add(str(entry["relpath"]))
    except Exception:
        pass
    return protected


def _is_excluded_core_entry(name: str) -> bool:
    """排除在线 SQLite WAL/SHM/journal 附属文件、运行态锁文件及鉴权凭据文件（由加密包单独纳入）"""
    lower = name.lower()
    if lower == "dashboard.htpasswd" or lower.endswith(".htpasswd"):
        return True
    return any(lower.endswith(suffix) for suffix in _SQLITE_EXCLUDED_SUFFIXES)


def _snapshot_sqlite_db(
    src_path: str,
    dst_path: str,
    *,
    busy_timeout_ms: int = _SQLITE_BUSY_TIMEOUT_MS,
    budget_sec: float = _SQLITE_BACKUP_BUDGET_SEC,
    max_attempts: int = _SQLITE_BACKUP_MAX_ATTEMPTS,
    pages_per_step: int = _SQLITE_BACKUP_PAGES_PER_STEP,
) -> Dict[str, Any]:
    """使用 SQLite Online Backup API 导出单文件一致性快照并执行 PRAGMA quick_check。

    失败时绝不降级为热拷贝原文件，清理半成品快照并返回 failed 状态。
    """
    if not os.path.isfile(src_path):
        return {
            "status": "failed",
            "size_bytes": 0,
            "snapshot_time": None,
            "error": "source file missing",
        }
    if os.path.getsize(src_path) == 0:
        return {
            "status": "skipped_empty",
            "size_bytes": 0,
            "snapshot_time": None,
            "error": None,
        }

    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    deadline = time.monotonic() + max(0.1, float(budget_sec))
    last_error = "unknown error"

    for attempt in range(1, max(1, int(max_attempts)) + 1):
        if time.monotonic() > deadline:
            last_error = f"exceeded {budget_sec}s total budget before attempt {attempt}"
            break

        src_conn = None
        dst_conn = None
        verify_conn = None
        try:
            for stale in (dst_path, f"{dst_path}-wal", f"{dst_path}-shm", f"{dst_path}-journal"):
                if os.path.exists(stale):
                    os.remove(stale)

            src_conn = sqlite3.connect(src_path, timeout=max(0.1, busy_timeout_ms / 1000.0))
            src_conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            src_conn.execute("PRAGMA query_only = ON")
            dst_conn = sqlite3.connect(dst_path)

            def _progress_guard(_status: int, _remaining: int, _total: int) -> None:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"SQLite backup exceeded {budget_sec}s total budget")

            src_conn.backup(
                dst_conn,
                pages=max(1, int(pages_per_step)),
                progress=_progress_guard,
                sleep=0.05,
            )
            dst_conn.commit()
            # 源库若为 WAL 模式，backup() 会复制 WAL 头标记；转为 DELETE 模式以产出纯净单文件快照
            dst_conn.execute("PRAGMA journal_mode = DELETE")
            dst_conn.close()
            dst_conn = None
            src_conn.close()
            src_conn = None

            for sidecar in (f"{dst_path}-wal", f"{dst_path}-shm", f"{dst_path}-journal"):
                if os.path.exists(sidecar):
                    try:
                        os.remove(sidecar)
                    except Exception:
                        pass

            if time.monotonic() > deadline:
                raise TimeoutError(f"SQLite backup exceeded {budget_sec}s total budget before quick_check")

            verify_uri = f"{Path(dst_path).resolve().as_uri()}?mode=ro"
            verify_conn = sqlite3.connect(verify_uri, uri=True, timeout=5.0)
            verify_conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
            try:
                qc_rows = verify_conn.execute("PRAGMA quick_check").fetchall()
            finally:
                try:
                    verify_conn.set_progress_handler(None, 0)
                except Exception:
                    pass
            verify_conn.close()
            verify_conn = None

            if time.monotonic() > deadline:
                raise TimeoutError(f"SQLite quick_check exceeded {budget_sec}s total budget")

            if qc_rows != [("ok",)]:
                raise RuntimeError(f"PRAGMA quick_check failed: {qc_rows[:3]}")

            return {
                "status": "verified",
                "size_bytes": os.path.getsize(dst_path),
                "snapshot_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "error": None,
            }
        except Exception as e:
            last_error = str(e)
            for conn in (verify_conn, dst_conn, src_conn):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            for stale in (dst_path, f"{dst_path}-wal", f"{dst_path}-shm", f"{dst_path}-journal"):
                if os.path.exists(stale):
                    try:
                        os.remove(stale)
                    except Exception:
                        pass
            if attempt < max_attempts and time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    return {
        "status": "failed",
        "size_bytes": 0,
        "snapshot_time": None,
        "error": last_error,
    }


def _stage_core_backup_tree(
    base_dir: str,
    billing_dir: str,
    tree_dir: str,
    prev_sqlite_snapshots: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Dict[str, Any], List[str], List[str]]:
    """按用途构建 lite_agent_core 暂存树：逐库在线快照 + quick_check，排除 WAL/SHM/journal/lock。"""
    prev_map = prev_sqlite_snapshots if isinstance(prev_sqlite_snapshots, dict) else {}
    sqlite_snapshots: Dict[str, Any] = {}
    failed_dbs: List[str] = []
    staged_non_db: List[str] = []
    has_staged_content = False

    def _record_db_snapshot(rel_key: str, src_file: str, dst_file: str) -> None:
        nonlocal has_staged_content
        prev_entry = prev_map.get(rel_key) if isinstance(prev_map.get(rel_key), dict) else {}
        prev_verified = prev_entry.get("last_verified_at")
        prev_archive = prev_entry.get("last_verified_archive")
        res = _snapshot_sqlite_db(src_file, dst_file)
        # 暂存阶段先继承旧恢复点，待新归档实际打包并验证成功后再由发布阶段推进
        res["last_verified_at"] = prev_verified
        res["last_verified_archive"] = prev_archive
        if res["status"] == "verified":
            has_staged_content = True
        elif res["status"] == "failed":
            failed_dbs.append(rel_key)
            print(f"  [sqlite] snapshot failed for {rel_key}: {res['error']} (last_verified_at={prev_verified})")
        sqlite_snapshots[rel_key] = res

    data_dir = os.path.join(base_dir, "data")
    if os.path.isdir(data_dir):
        staged_data_dir = os.path.join(tree_dir, "data")
        os.makedirs(staged_data_dir, exist_ok=True)
        for name in sorted(os.listdir(data_dir)):
            if _is_excluded_core_entry(name):
                continue
            src = os.path.join(data_dir, name)
            dst = os.path.join(staged_data_dir, name)
            if os.path.isfile(src) and name.lower().endswith(".db"):
                _record_db_snapshot(f"data/{name}", src, dst)
            else:
                _safe_symlink(src, dst)
                staged_non_db.append(f"data/{name}")
                has_staged_content = True

    statements_src = os.path.join(billing_dir, "statements.db")
    if os.path.isfile(statements_src):
        _record_db_snapshot("statements.db", statements_src, os.path.join(tree_dir, "statements.db"))

    for extra_name in ("email-downloads", "validation-reports"):
        extra_src = os.path.join(billing_dir, extra_name)
        if os.path.exists(extra_src):
            _safe_symlink(extra_src, os.path.join(tree_dir, extra_name))
            staged_non_db.append(extra_name)
            has_staged_content = True

    # 与上一份已登记 SQLite 清单对账：未发现的既有库标为 missing 并保留其上一份归档引用，防止被误删
    for prev_key, prev_entry in sorted(prev_map.items()):
        if prev_key in sqlite_snapshots or not isinstance(prev_entry, dict):
            continue
        if prev_entry.get("status") == "retired":
            sqlite_snapshots[prev_key] = dict(prev_entry)
            continue
        if prev_entry.get("last_verified_at") or prev_entry.get("last_verified_archive"):
            sqlite_snapshots[prev_key] = {
                "status": "missing",
                "size_bytes": 0,
                "snapshot_time": None,
                "error": "source db not found in this run",
                "last_verified_at": prev_entry.get("last_verified_at"),
                "last_verified_archive": prev_entry.get("last_verified_archive"),
            }
            failed_dbs.append(prev_key)
            print(
                f"  [sqlite] previously tracked db missing in this run: {prev_key} "
                f"(retaining archive={prev_entry.get('last_verified_archive')})"
            )

    return has_staged_content, sqlite_snapshots, failed_dbs, staged_non_db


def _prune_old_archives(
    backup_dir: str,
    prefixes: Tuple[str, ...],
    keep_names: set,
    *,
    min_age_seconds: float = 0.0,
) -> None:
    """仅在新归档生成并验证成功后清理同前缀旧归档，且绝不删除 keep_names 中仍被依赖的恢复点。

    当 min_age_seconds > 0 时，额外保留修改时间距今不足该秒数的近期文件，避免短时间并发备份误删。
    """
    if not os.path.isdir(backup_dir):
        return
    now_ts = time.time() if min_age_seconds > 0 else 0.0
    for fname in os.listdir(backup_dir):
        if fname in keep_names:
            continue
        if fname.startswith(prefixes):
            fpath = os.path.join(backup_dir, fname)
            if os.path.isfile(fpath):
                if min_age_seconds > 0:
                    try:
                        if (now_ts - os.path.getmtime(fpath)) < min_age_seconds:
                            continue
                    except OSError:
                        continue
                try:
                    os.remove(fpath)
                except Exception:
                    pass


def _promote_core_snapshots(sqlite_snapshots: Dict[str, Any], published_archive_name: Optional[str]) -> set:
    """仅当新 core 归档成功发布时，才为本次 verified 的库推进 last_verified_at 与 last_verified_archive。

    返回需要保留的本地 core 归档文件名集合（新归档 + 降级/失败库仍依赖的上一份已验证归档）。
    """
    keep_archives: set = set()
    if published_archive_name:
        keep_archives.add(published_archive_name)
    for entry in sqlite_snapshots.values():
        if not isinstance(entry, dict):
            continue
        if published_archive_name and entry.get("status") == "verified":
            entry["last_verified_at"] = entry.get("snapshot_time")
            entry["last_verified_archive"] = published_archive_name
        ref_archive = entry.get("last_verified_archive")
        if ref_archive:
            keep_archives.add(ref_archive)
    return keep_archives


def _safe_symlink(src, dst):
    """安全地创建软链接，若目标已存在则先删除，若源不存在则忽略"""
    if src and os.path.exists(src):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.lexists(dst):
            try:
                if os.path.isdir(dst) and not os.path.islink(dst):
                    import shutil
                    shutil.rmtree(dst, ignore_errors=True)
                else:
                    os.remove(dst)
            except Exception:
                pass
        try:
            os.symlink(src, dst)
        except Exception as e:
            print(f"Failed to create symlink from {src} to {dst}: {e}")


def _backup_mongodb() -> Optional[str]:
    """对 MongoDB 中的 rsslite 数据库做增量备份：只 dump 当月分区表 FeedItem_YYYYMM"""
    import tempfile
    cfg = load_config() or {}
    uri = cfg.get("rssdb", {}).get("uri", "")
    if not uri:
        print("  [mongodb] rsslite backup skipped: RSSDB_URI not configured.")
        return None

    if "authSource=" not in uri:
        if "?" in uri:
            uri += "&authSource=admin"
        else:
            uri += "/?authSource=admin"

    current_month = datetime.now().strftime("%Y%m")
    collection = f"FeedItem_{current_month}"

    try:
        tmp_dir = tempfile.mkdtemp(prefix="mongo_backup_")
        archive_path = os.path.join(tmp_dir, f"rsslite_{current_month}.gz")

        cmd = [
            "mongodump",
            f"--uri={uri}",
            f"--archive={archive_path}",
            "--gzip",
            "--db", "rsslite",
            "--collection", collection,
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=300)
        size_kb = os.path.getsize(archive_path) // 1024
        print(f"  [mongodb] {collection} dump: {size_kb} KB")
        return archive_path
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode('utf-8', errors='ignore') if e.stderr else ""
        if "does not exist" in stderr or "ns not found" in stderr:
            prev_month = (datetime.now().replace(day=1) - timedelta(days=1)).strftime("%Y%m")
            collection = f"FeedItem_{prev_month}"
            print(f"  [mongodb] 当月表不存在，尝试上月 {collection}")
            try:
                archive_path = os.path.join(tmp_dir, f"rsslite_{prev_month}.gz")
                cmd[-1] = collection
                subprocess.run(cmd, check=True, capture_output=True, timeout=300)
                size_kb = os.path.getsize(archive_path) // 1024
                print(f"  [mongodb] {collection} dump: {size_kb} KB")
                return archive_path
            except Exception as e2:
                print(f"  [mongodb] {collection} dump failed: {e2}")
                return None
        print(f"  [mongodb] dump failed (exit {e.returncode}): {stderr[:200]}")
        return None
    except Exception as e:
        print(f"  [mongodb] dump failed: {e}")
        return None


def _backup_halo() -> Optional[str]:
    """备份 Halo 的 H2 数据库，返回临时副本路径或 None"""
    import tempfile
    tmp_dir = tempfile.mkdtemp(prefix="halo_backup_")
    tmp_db = os.path.join(tmp_dir, "halo.mv.db")
    try:
        subprocess.run(
            ["docker", "cp", "halo:/root/.halo/db/halo.mv.db", tmp_db],
            check=True, capture_output=True, timeout=60
        )
        if os.path.exists(tmp_db):
            print(f"  [halo] H2 db: {os.path.getsize(tmp_db) // (1024*1024)} MB")
            return tmp_db
    except Exception as e:
        print(f"  [halo] docker cp failed: {e}")
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return None


def _is_remote_file_already_exists_error(err: str) -> bool:
    """仅当错误信息明确表示目标文件已存在时返回 True，避免把 not exist / 不存在误判为成功。"""
    if not err:
        return False
    low = err.lower()
    if any(neg in low for neg in ("not exist", "doesn't exist", "does not exist")) or "不存在" in err:
        return False
    return (
        "文件已存在" in err
        or "已存在" in err
        or "already exists" in low
        or "already exist" in low
        or "file exists" in low
    )


def _is_bdpan_rate_limit_error(err: str) -> bool:
    """识别百度网盘 WAF 403 重定向或高频限流错误，用于拉长退避窗口。"""
    if not err:
        return False
    low = err.lower()
    return any(
        sig in low
        for sig in (
            "pan.baidu.com/403.html",
            "stopped after 10 redirects",
            "too many requests",
            "rate limit",
            "http 429",
            "status 429",
        )
    ) or any(sig in err for sig in ("频繁", "限流"))


def _compute_retry_backoff(attempt: int, err: str) -> float:
    """计算指数退避等待秒数：命中 403/限流时退避 30s -> 120s，普通网络抖动退避 10s -> 30s。"""
    if _is_bdpan_rate_limit_error(err):
        schedule = (30.0, 120.0, 300.0)
    else:
        schedule = (10.0, 30.0, 90.0)
    idx = max(0, min(attempt, len(schedule) - 1))
    return schedule[idx]


def _is_syncable_archive_name(fname: str) -> bool:
    """判断文件名是否为应同步的备份归档或自动分卷文件（不含 manifest）。"""
    import re
    if fname.startswith("manifest_") and fname.endswith(".json"):
        return False
    if fname.endswith((".zip", ".dump", ".enc")):
        return True
    return bool(re.search(r"\.(zip|dump|enc)\.part_\d+$", fname))


def check_bdpan_auth_status(
    warn_days: int = _BDPAN_AUTH_WARN_DAYS,
    bdpan_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """只读检查 bdpan 登录态与凭证剩余有效期（绝不读取或回显任何明文 Token/Cookie）。"""
    import re
    import shutil

    checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    bdpan = bdpan_bin or (_BDPAN_BIN if os.path.exists(_BDPAN_BIN) else shutil.which("bdpan"))
    if not bdpan:
        return {
            "status": "unavailable",
            "logged_in": False,
            "username": None,
            "remaining_days": None,
            "needs_warning": True,
            "message": "bdpan 未安装",
            "checked_at": checked_at,
        }

    try:
        res = subprocess.run(
            [bdpan, "whoami"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as e:
        return {
            "status": "unavailable",
            "logged_in": False,
            "username": None,
            "remaining_days": None,
            "needs_warning": True,
            "message": f"bdpan whoami 调用异常: {e}",
            "checked_at": checked_at,
        }

    raw = f"{res.stdout or ''}\n{res.stderr or ''}"
    low = raw.lower()
    if (
        res.returncode != 0
        or "未登录" in raw
        or "auth-confirmed" in low
        or "授权前请先确认安全须知" in raw
        or ("已过期" in raw and "有效" not in raw)
    ):
        return {
            "status": "expired",
            "logged_in": False,
            "username": None,
            "remaining_days": 0.0,
            "needs_warning": True,
            "message": "未登录或凭证已失效，请执行 bdpan login --auth-confirmed 重新授权",
            "checked_at": checked_at,
        }

    user_match = re.search(r"(?:用户名|username)\s*[:：]\s*([^\s│|]+)", raw, flags=re.I)
    username = user_match.group(1).strip() if user_match else None

    remaining_days: Optional[float] = None
    m_dh = re.search(r"(\d+)\s*天\s*(\d+)\s*小时", raw)
    m_d = re.search(r"(\d+)\s*天", raw)
    m_h = re.search(r"(\d+)\s*小时", raw)
    m_m = re.search(r"(\d+)\s*分钟", raw)
    m_en = re.search(r"(\d+)\s*d(?:\s*(\d+)\s*h)?", low)
    if m_dh:
        remaining_days = round(int(m_dh.group(1)) + int(m_dh.group(2)) / 24.0, 2)
    elif m_d:
        remaining_days = float(int(m_d.group(1)))
    elif m_h:
        remaining_days = round(int(m_h.group(1)) / 24.0, 2)
    elif m_m:
        remaining_days = round(int(m_m.group(1)) / 1440.0, 3)
    elif m_en:
        days_val = int(m_en.group(1))
        hours_val = int(m_en.group(2) or 0)
        remaining_days = round(days_val + hours_val / 24.0, 2)

    if remaining_days is not None and remaining_days < float(warn_days):
        return {
            "status": "expiring_soon",
            "logged_in": True,
            "username": username,
            "remaining_days": remaining_days,
            "needs_warning": True,
            "message": f"凭证即将过期 (剩余 {remaining_days:.1f} 天 < {warn_days} 天阈值)，请及时刷新授权",
            "checked_at": checked_at,
        }

    rem_text = f"剩余 {remaining_days:.1f} 天" if remaining_days is not None else "状态有效"
    return {
        "status": "ok",
        "logged_in": True,
        "username": username,
        "remaining_days": remaining_days,
        "needs_warning": False,
        "message": f"有效 ({rem_text})",
        "checked_at": checked_at,
    }


def _notify_bdpan_auth_expiring(
    auth_info: Dict[str, Any],
    *,
    alert_state_file: Optional[str] = None,
) -> bool:
    """当 bdpan 凭证即将过期（<5 天）时发送提醒邮件，同一天最多发送一次（DRILL_MODE 严格拦截）。"""
    import json
    from lite_agent.core.constants import is_drill_mode

    if is_drill_mode():
        return False
    if not isinstance(auth_info, dict) or not auth_info.get("needs_warning"):
        return False

    state_path = alert_state_file or os.path.join(_BASE_DIR, "data", _BDPAN_AUTH_ALERT_STATE_FILENAME)
    today_str = datetime.now().strftime("%Y-%m-%d")
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as sf:
                prev = json.load(sf)
            if isinstance(prev, dict) and prev.get("last_alert_date") == today_str:
                return False
        except Exception:
            pass

    try:
        from lite_agent.integrations.smtp.client import send_email_delivery
        cfg = load_config() or {}
        rem = auth_info.get("remaining_days")
        rem_str = f"{rem:.1f} 天" if isinstance(rem, (int, float)) else "未知"
        body = (
            "【凭证续期预警】Lite Agent 百度网盘 (bdpan) 凭证即将过期或已失效\n"
            f"- 状态: {auth_info.get('status')}\n"
            f"- 账号: {auth_info.get('username') or 'unknown'}\n"
            f"- 剩余有效期: {rem_str}\n"
            f"- 检查时间: {auth_info.get('checked_at')}\n"
            f"- 说明: {auth_info.get('message')}\n\n"
            "建议提前刷新授权：\n"
            "  ssh vps1 \"su -s /bin/bash liteagent -c '/usr/local/bin/bdpan login --auth-confirmed'\"\n"
        )
        provider = send_email_delivery(
            text=body,
            config=cfg,
            title=f"[预警] bdpan 网盘凭证剩余 {rem_str}，请及时刷新授权",
        )
        if provider:
            _write_json_atomic(
                state_path,
                {
                    "last_alert_date": today_str,
                    "status": auth_info.get("status"),
                    "remaining_days": rem,
                    "sent_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
            return True
        return False
    except Exception as e:
        print(f"  [backup_alert] 发送 bdpan 凭证预警邮件失败: {e}")
        return False


def _list_existing_bdpan_subdirs(bdpan: str) -> Optional[set]:
    """用 1 次 bdpan ls lite-agent 获取远端已存在子目录集合，避免每次同步盲调 9 次 mkdir 触发限流。"""
    try:
        res = subprocess.run(
            [bdpan, "ls", "lite-agent"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            return None
        existing = set()
        for subdir in _BDPAN_REMOTE_SUBDIRS:
            leaf = subdir.split("/")[-1]
            if leaf in res.stdout:
                existing.add(subdir)
        return existing
    except Exception:
        return None


def _bdpan_sync_dir(backup_dir: str) -> Tuple[bool, str]:
    """用 bdpan CLI 按分类上传备份归档/分卷到百度网盘，返回 (success: bool, detail: str)"""
    from lite_agent.core.constants import is_drill_mode
    if is_drill_mode():
        return False, "🧪 [DRILL_MODE] 已拦截云端备份上传 (bdpan)"
    import shutil

    bdpan = _BDPAN_BIN if os.path.exists(_BDPAN_BIN) else shutil.which("bdpan")
    if not bdpan:
        return False, "bdpan 未安装，请先运行 install.sh"

    files = []
    for root, _, names in os.walk(backup_dir):
        for fname in names:
            files.append((os.path.join(root, fname), os.path.relpath(os.path.join(root, fname), backup_dir)))
    files.sort(key=lambda item: item[1])
    non_manifest_files = []
    manifest_files = []
    for fpath, relative_name in files:
        fname = os.path.basename(relative_name)
        if fname.startswith("manifest_") and fname.endswith(".json"):
            manifest_files.append((fpath, relative_name))
        elif _is_syncable_archive_name(fname):
            non_manifest_files.append((fpath, relative_name))

    def _resolve_remote_subdir(relative_name: str) -> str:
        fname = os.path.basename(relative_name)
        if relative_name.startswith("webmusic_media/"):
            return "lite-agent/webmusic_media"
        for prefix, category in [
            ("data_", "data"), ("meilisearch_", "meilisearch"),
            ("rsslite_", "rsslite"), ("halo_", "halo"),
            ("hedgedoc_", "hedgedoc"), ("vaultwarden_", "vaultwarden"),
            ("config_enc_", "config_enc"), ("manifest_", "manifest"),
        ]:
            if fname.startswith(prefix):
                return f"lite-agent/{category}"
        return _BDPAN_REMOTE_DIR

    # 按需建目录：仅用 1 次 ls 探测已存在子目录，只对本次实际需要且缺失的目录调用 mkdir
    needed_subdirs = sorted({_resolve_remote_subdir(rel) for _, rel in (non_manifest_files + manifest_files)})
    existing_subdirs = _list_existing_bdpan_subdirs(bdpan) if needed_subdirs else set()
    for subdir in needed_subdirs:
        if existing_subdirs is not None and subdir in existing_subdirs:
            continue
        try:
            subprocess.run([bdpan, "mkdir", subdir], capture_output=True, timeout=30)
        except Exception:
            pass

    uploads, skipped, failed = [], [], []
    succeeded_names = set()
    large_file_limit = _get_bdpan_chunk_size_bytes() + 50 * 1024 * 1024
    total_non_manifest = len(non_manifest_files)

    def _upload_one(fpath: str, relative_name: str, *, delay_after: bool = False) -> None:
        fname = os.path.basename(relative_name)
        if not os.path.isfile(fpath):
            return
        file_size = os.path.getsize(fpath)
        if file_size == 0:
            failed.append((fname, "本地文件大小为 0 字节，跳过上传"))
            return

        remote_subdir = _resolve_remote_subdir(relative_name)
        remote_path = f"{remote_subdir}/{fname}"
        # 未分卷的超巨型遗留文件只尝试 1 次，避免反复重传打爆带宽；常规/分卷文件最多重试 2 次
        max_retries = 0 if file_size > large_file_limit else 2
        file_uploaded = False
        last_err = ""
        for attempt in range(max_retries + 1):
            try:
                result = subprocess.run(
                    [bdpan, "upload", fpath, remote_path],
                    capture_output=True, text=True, timeout=3600
                )
                if result.returncode == 0:
                    uploads.append(f"{remote_subdir}/{fname}")
                    succeeded_names.add(fname)
                    print(f"  [bdpan] 上传 {fname} -> {remote_subdir}/: 成功")
                    file_uploaded = True
                    break
                else:
                    err = result.stderr or result.stdout or f"exit code {result.returncode}"
                    if _is_remote_file_already_exists_error(err):
                        skipped.append(fname)
                        succeeded_names.add(fname)
                        file_uploaded = True
                        break
                    last_err = err.strip()[:200]
                    print(f"  [bdpan] 上传 {fname} 失败 (尝试 {attempt + 1}/{max_retries + 1}): {last_err}")
            except subprocess.TimeoutExpired:
                last_err = "上传超时 (3600s)"
                print(f"  [bdpan] 上传 {fname} 超时 (尝试 {attempt + 1}/{max_retries + 1})")
            except Exception as e:
                last_err = str(e)
                print(f"  [bdpan] 上传 {fname} 异常 (尝试 {attempt + 1}/{max_retries + 1}): {e}")

            if attempt < max_retries:
                wait_sec = _compute_retry_backoff(attempt, last_err)
                print(f"  [bdpan] {fname} 退避等待 {wait_sec:.0f}s 后重试...")
                time.sleep(wait_sec)

        if not file_uploaded:
            failed.append((fname, last_err))
        elif delay_after and _BDPAN_INTER_FILE_DELAY_SEC > 0:
            time.sleep(_BDPAN_INTER_FILE_DELAY_SEC)

    # 1. 先上传全部业务归档、分卷与加密配置包
    for idx, (fpath, relative_name) in enumerate(non_manifest_files):
        _upload_one(fpath, relative_name, delay_after=(idx < total_non_manifest - 1))

    # 2. 若本次 hedgedoc_uploads 全部归档/分卷均已成功落盘，正式推进差异基线状态
    try:
        state_file = _get_hedgedoc_uploads_state_path()
        if _commit_hedgedoc_uploads_state(state_file, uploaded_or_skipped_names=succeeded_names):
            print("  [hedgedoc] uploads 差异同步基线已确认提交")
    except Exception as e:
        print(f"  [hedgedoc] uploads 状态提交异常: {e}")

    # 3. 仅当全部归档上传成功时，最后发布 manifest 清单（原子整批发布）
    if not failed:
        for idx, (fpath, relative_name) in enumerate(manifest_files):
            _upload_one(fpath, relative_name, delay_after=(idx < len(manifest_files) - 1))
    elif manifest_files:
        print("  [bdpan] 存在归档上传失败，暂缓发布 manifest 清单以防止远端出现半批状态")

    try:
        os.makedirs(os.path.dirname(_BDPAN_SYNC_LOG), exist_ok=True)
        with open(_BDPAN_SYNC_LOG, "a", encoding="utf-8") as lf:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if failed:
                lf.write(f"[{ts}] FAILED: 成功 {len(uploads)}, 跳过 {len(skipped)}, 失败 {len(failed)}\n")
            else:
                lf.write(f"[{ts}] SUCCESS: 上传 {len(uploads)}, 跳过 {len(skipped)}\n")
    except Exception:
        pass

    if failed:
        detail = f"成功 {len(uploads)} 个，跳过 {len(skipped)} 个，失败 {len(failed)} 个: " + "; ".join(f"{n}({m})" for n, m in failed)
        return False, detail
    detail = f"上传 {len(uploads)} 个，跳过 {len(skipped)} 个"
    return True, detail


def _write_json_atomic(file_path: str, payload: Dict[str, Any]) -> None:
    """通过同目录临时文件 + fsync + os.replace 原子写入 JSON 文件。"""
    import json
    import tempfile

    parent = os.path.dirname(file_path)
    os.makedirs(parent, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".atomic_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


def _write_upload_status(
    upload_status_file: str,
    batch_id: str,
    *,
    status: str,
    error_message: Optional[str] = None,
    completion_time: Optional[str] = None,
) -> bool:
    """原子更新独立的百度网盘上传状态文件（按 backup_batch_id 隔离，绝不触碰 backup_status.json）。

    若状态文件已属于更新的备份批次，旧批次的完成回调将被丢弃，返回 False。
    """
    import json

    existing: Dict[str, Any] = {}
    if os.path.exists(upload_status_file):
        try:
            with open(upload_status_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    existing_batch = str(existing.get("backup_batch_id") or "")
    if status != "uploading" and existing_batch and batch_id and existing_batch != batch_id:
        return False

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "backup_batch_id": batch_id,
        "status": status,
        "error_message": error_message,
        "started_at": now_str if status == "uploading" else existing.get("started_at"),
        "completion_time": completion_time,
        "updated_at": now_str,
    }
    _write_json_atomic(upload_status_file, payload)
    return True


def _notify_backup_upload_failure(batch_id: str, detail: str) -> bool:
    """备份云同步失败时发送高优告警邮件（DRILL_MODE 下严格拦截，绝不外发）。"""
    from lite_agent.core.constants import is_drill_mode
    if is_drill_mode():
        return False
    try:
        from lite_agent.integrations.smtp.client import send_email_delivery
        cfg = load_config() or {}
        hint = ""
        if "auth-confirmed" in detail or "未登录" in detail or "授权" in detail:
            hint = (
                "\n建议处理：\n"
                "  ssh vps1 \"su -s /bin/bash liteagent -c '/usr/local/bin/bdpan login --auth-confirmed'\"\n"
                "  在浏览器打开输出的授权链接完成确认后，执行一次 bdpan ls / 领取新 Token。\n"
            )
        body = (
            f"【高优告警】Lite Agent 异地备份上传失败\n"
            f"- 批次号: {batch_id}\n"
            f"- 时间: {datetime.now().astimezone().isoformat(timespec='seconds')}\n"
            f"- 失败详情: {detail}\n"
            f"{hint}"
        )
        provider = send_email_delivery(
            text=body,
            config=cfg,
            title=f"[高优告警] 异地备份上传失败 ({batch_id})",
        )
        return bool(provider)
    except Exception as e:
        print(f"  [backup_alert] 发送高优告警邮件失败: {e}")
        return False


_ASYNC_UPLOAD_SCRIPT = '''#!/usr/bin/env python3
"""异步上传脚本：由 do_backup_and_sync() 生成并后台执行"""
import sys, os
from datetime import datetime

os.environ["PATH"] = "/usr/local/bin:/usr/bin:/bin:" + os.environ.get("PATH", "")
sys.path.insert(0, __BASE_DIR__)

from lite_agent.features.sys_ops.backup_service import (
    _bdpan_sync_dir,
    _notify_backup_upload_failure,
    _notify_bdpan_auth_expiring,
    _write_upload_status,
    check_bdpan_auth_status,
)

backup_dir = __BACKUP_DIR__
upload_status_file = __UPLOAD_STATUS_FILE__
batch_id = __BATCH_ID__
log_file = __LOG_FILE__

def write_log(msg):
    try:
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as f:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            f.write("[" + ts + "] " + msg + "\\n")
    except Exception:
        pass

def update_status(success, detail):
    try:
        updated = _write_upload_status(
            upload_status_file,
            batch_id,
            status="success" if success else "failed",
            error_message=None if success else detail,
            completion_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        if not updated:
            write_log("Skipped stale upload status update for batch " + str(batch_id))
    except Exception as e:
        write_log("Failed to update upload status: " + str(e))

try:
    write_log("开始后台上传...")
    auth_info = check_bdpan_auth_status()
    if auth_info.get("status") == "expiring_soon":
        write_log("AUTH_WARN: " + str(auth_info.get("message")))
        auth_alerted = _notify_bdpan_auth_expiring(auth_info)
        write_log("AUTH_ALERT_EMAIL: " + ("sent" if auth_alerted else "skipped_or_failed"))

    if auth_info.get("status") == "expired":
        err_msg = "bdpan 凭证失效: " + str(auth_info.get("message"))
        write_log("FAILED: " + err_msg)
        update_status(False, err_msg)
        alerted = _notify_backup_upload_failure(batch_id, err_msg)
        write_log("ALERT_EMAIL: " + ("sent" if alerted else "skipped_or_failed"))
    else:
        success, detail = _bdpan_sync_dir(backup_dir)
        write_log(("SUCCESS" if success else "FAILED") + ": " + detail)
        update_status(success, detail)
        if not success:
            alerted = _notify_backup_upload_failure(batch_id, detail)
            write_log("ALERT_EMAIL: " + ("sent" if alerted else "skipped_or_failed"))
except Exception as e:
    write_log("ERROR: " + str(e))
    update_status(False, str(e))
    alerted = _notify_backup_upload_failure(batch_id, str(e))
    write_log("ALERT_EMAIL: " + ("sent" if alerted else "skipped_or_failed"))
'''


def do_backup() -> str:
    """执行备份逻辑：每个数据源单独打 zip"""
    import json

    base_dir = _BASE_DIR
    backup_dir = os.path.join(base_dir, "backup")
    os.makedirs(backup_dir, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    checklist = {
        "lite_agent_core": "Failed",
        "rsslite_mongodb": "Missing",
        "vaultwarden": "Missing",
        "meilisearch": "Missing",
        "hedgedoc": "Missing",
        "hedgedoc_db": "Missing",
        "hedgedoc_uploads": "Missing",
        "halo": "Missing",
        "webmusic_media_postgres": "Missing",
    }
    backup_files = []
    pending_prunes: List[Tuple[Tuple[str, ...], set]] = []
    pending_subdir_prunes: List[Tuple[str, Tuple[str, ...], set, float]] = []
    total_size_mb = 0
    sqlite_snapshots: Dict[str, Any] = {}
    core_non_db_assets: List[str] = []

    status_file = os.path.join(base_dir, "data", "backup_status.json")
    prev_status: Dict[str, Any] = {}
    if os.path.exists(status_file):
        try:
            with open(status_file, "r", encoding="utf-8") as sf:
                loaded_prev = json.load(sf)
            if isinstance(loaded_prev, dict):
                prev_status = loaded_prev
        except Exception:
            prev_status = {}
    prev_sqlite_snapshots = prev_status.get("sqlite_snapshots") if isinstance(prev_status.get("sqlite_snapshots"), dict) else {}
    prev_hedgedoc_status = prev_status.get("hedgedoc_status") if isinstance(prev_status.get("hedgedoc_status"), dict) else {}
    hedgedoc_status: Dict[str, Any] = {
        "db": {
            "status": "Missing",
            "last_ok_time": (prev_hedgedoc_status.get("db") or {}).get("last_ok_time"),
        },
        "uploads": {
            "status": "Missing",
            "last_ok_time": (prev_hedgedoc_status.get("uploads") or {}).get("last_ok_time"),
        },
    }

    import tempfile
    import shutil

    try:
        media_dir = os.path.join(backup_dir, "webmusic_media")
        os.makedirs(media_dir, exist_ok=True)
        media_dump = os.path.join(media_dir, f"webmusic_postgres_{timestamp}.dump")
        with open(media_dump, "wb") as dump_file:
            subprocess.run(
                ["ssh", "-i", "/home/liteagent/.ssh/id_ed25519_lite_agent",
                 "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                 "-o", "UserKnownHostsFile=/home/liteagent/.ssh/known_hosts", "-o", "StrictHostKeyChecking=yes",
                 "-l", "root", "media",
                 "docker", "exec", "webmusic-postgres", "pg_dump", "-U", "postgres", "-d", "webmusic", "-Fc"],
                stdout=dump_file, stderr=subprocess.PIPE, timeout=900, check=True
            )
        if os.path.getsize(media_dump) == 0:
            os.remove(media_dump)
            raise RuntimeError("empty pg_dump output")
        total_size_mb += os.path.getsize(media_dump) / (1024 * 1024)
        backup_files.append((media_dump, "webmusic_media"))
        checklist["webmusic_media_postgres"] = "OK"
        pending_subdir_prunes.append((media_dir, ("webmusic_postgres_",), {os.path.basename(media_dump)}, 3600.0))
        print(f"  [webmusic_media] PostgreSQL dump: {os.path.getsize(media_dump) // 1024} KB")
    except Exception as e:
        if 'media_dump' in locals() and os.path.exists(media_dump) and os.path.getsize(media_dump) == 0:
            try:
                os.remove(media_dump)
            except Exception:
                pass
        print(f"  [webmusic_media] PostgreSQL dump failed: {e}")

    halo_current_mtime = None
    halo_should_backup = True
    prev_mtime = prev_status.get("halo_last_mtime")
    try:
        mtime_str = subprocess.run(
            ["docker", "exec", "halo", "stat", "-c", "%Y", "/root/.halo/db/halo.mv.db"],
            capture_output=True, text=True, timeout=10
        ).stdout.strip()
        if mtime_str:
            halo_current_mtime = float(mtime_str)
    except Exception:
        pass
    if halo_current_mtime is not None and prev_mtime is not None and prev_mtime == halo_current_mtime:
        halo_should_backup = False
        checklist["halo"] = "Skipped (no change)"
        print(f"  [halo] skipped: mtime unchanged ({prev_mtime})")

    # A. Lite Agent Core (逐库 SQLite 在线一致性快照 + quick_check + 非 DB 资产；先打包验证再发布状态与清理旧归档)
    tree_dir = None
    data_zip = os.path.join(backup_dir, f"data_{timestamp}.zip")
    try:
        tree_dir = tempfile.mkdtemp(prefix="backup_data_")
        core_ok, sqlite_snapshots, failed_dbs, core_non_db_assets = _stage_core_backup_tree(
            base_dir=base_dir,
            billing_dir=_BILLING_DIR,
            tree_dir=tree_dir,
            prev_sqlite_snapshots=prev_sqlite_snapshots,
        )

        if core_ok:
            subprocess.run(
                ["zip", "-r", data_zip, "."],
                cwd=tree_dir, check=True, capture_output=True, timeout=300
            )
            if not (os.path.isfile(data_zip) and os.path.getsize(data_zip) > 0):
                raise RuntimeError("generated data zip is empty")
            total_size_mb += os.path.getsize(data_zip) / (1024 * 1024)
            backup_files.append((data_zip, "data"))
            published_name = os.path.basename(data_zip)
            keep_core_archives = _promote_core_snapshots(sqlite_snapshots, published_name)
            pending_prunes.append((("data_", "lite_agent_backup_", "backup_"), keep_core_archives))
            if failed_dbs:
                checklist["lite_agent_core"] = f"Degraded (failed: {', '.join(failed_dbs)})"
            else:
                checklist["lite_agent_core"] = "OK"
        elif failed_dbs:
            _promote_core_snapshots(sqlite_snapshots, None)
            checklist["lite_agent_core"] = f"Failed (all db snapshots failed: {', '.join(failed_dbs)})"
    except Exception as e:
        if os.path.exists(data_zip):
            try:
                os.remove(data_zip)
            except Exception:
                pass
        _promote_core_snapshots(sqlite_snapshots, None)
        checklist["lite_agent_core"] = "Failed"
        print(f"Core data backup failed: {e}")
    finally:
        if tree_dir:
            shutil.rmtree(tree_dir, ignore_errors=True)

    # B. MongoDB (rsslite 增量备份)
    rsslite_zip = os.path.join(backup_dir, f"rsslite_{timestamp}.zip")
    try:
        mongo_archive = _backup_mongodb()
        if mongo_archive:
            mongo_dir = os.path.dirname(mongo_archive)
            subprocess.run(
                ["zip", "-r", rsslite_zip, "."],
                cwd=mongo_dir, check=True, capture_output=True, timeout=300
            )
            if not (os.path.isfile(rsslite_zip) and os.path.getsize(rsslite_zip) > 0):
                raise RuntimeError("generated rsslite zip is empty")
            total_size_mb += os.path.getsize(rsslite_zip) / (1024 * 1024)
            backup_files.append((rsslite_zip, "rsslite"))
            checklist["rsslite_mongodb"] = "OK"
            pending_prunes.append((("rsslite_",), {os.path.basename(rsslite_zip)}))
            shutil.rmtree(mongo_dir, ignore_errors=True)
    except Exception as e:
        if os.path.exists(rsslite_zip):
            try:
                os.remove(rsslite_zip)
            except Exception:
                pass
        print(f"rsslite MongoDB backup failed: {e}")

    # C. Vaultwarden（同恢复点一致性快照：db_backup.sqlite3 + attachments/ + sends/；rsa_key.pem 进入加密包）
    vw_zip = os.path.join(backup_dir, f"vaultwarden_{timestamp}.zip")
    vw_consistency_mode = None
    vw_attachment_count = None
    vw_sends_count = None
    vw_rsa_key_files: List[str] = []
    try:
        vw_res = _backup_vaultwarden_bundle(
            vw_data_dir=_VAULTWARDEN_DATA,
            out_zip_path=vw_zip,
        )
        if vw_res.get("ok"):
            vw_consistency_mode = vw_res.get("consistency_mode")
            vw_attachment_count = vw_res.get("attachment_count")
            vw_sends_count = vw_res.get("sends_count")
            vw_rsa_key_files = list(vw_res.get("rsa_key_files") or [])
            total_size_mb += os.path.getsize(vw_zip) / (1024 * 1024)
            backup_files.append((vw_zip, "vaultwarden"))
            checklist["vaultwarden"] = "OK"
            pending_prunes.append((("vaultwarden_",), {os.path.basename(vw_zip)}))
        elif vw_res.get("error"):
            if os.path.exists(vw_zip):
                try:
                    os.remove(vw_zip)
                except Exception:
                    pass
            checklist["vaultwarden"] = f"Failed ({vw_res.get('error')})"
            print(f"Vaultwarden backup failed: {vw_res.get('error')}")
    except Exception as e:
        if os.path.exists(vw_zip):
            try:
                os.remove(vw_zip)
            except Exception:
                pass
        print(f"Vaultwarden backup failed: {e}")

    # C2. 加密配置包（config.json + conf.d/ + dashboard.htpasswd + 白名单 env + Vaultwarden rsa_key.pem）
    config_enc_path = os.path.join(backup_dir, f"config_enc_{timestamp}.tar.gz.enc")
    config_enc_included: List[str] = []
    try:
        enc_res = _create_encrypted_config_bundle(
            base_dir=base_dir,
            out_enc_path=config_enc_path,
            vw_secret_files=vw_rsa_key_files,
        )
        if enc_res.get("ok"):
            config_enc_included = list(enc_res.get("included") or [])
            total_size_mb += os.path.getsize(config_enc_path) / (1024 * 1024)
            backup_files.append((config_enc_path, "config_enc"))
            checklist["config_enc"] = "OK"
            pending_prunes.append((("config_enc_",), {os.path.basename(config_enc_path)}))
        elif enc_res.get("skipped"):
            checklist["config_enc"] = f"Skipped ({enc_res.get('reason')})"
        else:
            checklist["config_enc"] = f"Failed ({enc_res.get('error')})"
    except Exception as e:
        if os.path.exists(config_enc_path):
            try:
                os.remove(config_enc_path)
            except Exception:
                pass
        checklist["config_enc"] = f"Failed ({e})"
        print(f"Encrypted config backup failed: {e}")

    # D. Meilisearch
    meili_zip = os.path.join(backup_dir, f"meilisearch_{timestamp}.zip")
    try:
        meili_dump = _create_meili_dump()
        if meili_dump:
            if os.path.isdir(meili_dump):
                subprocess.run(
                    ["zip", "-r", meili_zip, "."],
                    cwd=meili_dump, check=True, capture_output=True, timeout=300
                )
            else:
                tree_dir = tempfile.mkdtemp(prefix="backup_meili_")
                _safe_symlink(meili_dump, os.path.join(tree_dir, os.path.basename(meili_dump)))
                subprocess.run(
                    ["zip", "-r", meili_zip, "."],
                    cwd=tree_dir, check=True, capture_output=True, timeout=300
                )
                shutil.rmtree(tree_dir, ignore_errors=True)
            if not (os.path.isfile(meili_zip) and os.path.getsize(meili_zip) > 0):
                raise RuntimeError("generated meilisearch zip is empty")
            total_size_mb += os.path.getsize(meili_zip) / (1024 * 1024)
            backup_files.append((meili_zip, "meilisearch"))
            checklist["meilisearch"] = "OK"
            pending_prunes.append((("meilisearch_",), {os.path.basename(meili_zip)}))
            # ZIP 归档成功并记录 OK 后，才清理本次归档文件并安全清理确认由系统生成的过期 dump
            _clean_meili_dumps_after_archive(meili_dump)
    except Exception as e:
        if os.path.exists(meili_zip):
            try:
                os.remove(meili_zip)
            except Exception:
                pass
        print(f"Meilisearch dump backup failed: {e}")

    # E. HedgeDoc（拆分为 db + uploads 两个独立 zip，并分别记录状态与最近成功时间）
    try:
        is_monday = datetime.today().weekday() == 0
        hedgedoc_files = _backup_hedgedoc(include_uploads=is_monday)
        db_dump = None
        uploads_tar = None
        uploads_diff_tar = None
        uploads_meta_file = None
        uploads_unchanged = False
        compose_file = None
        for hf in (hedgedoc_files or []):
            basename = os.path.basename(hf)
            if basename == "hedgedoc_db.sql" and os.path.isfile(hf) and os.path.getsize(hf) > 0:
                db_dump = hf
            elif basename == "hedgedoc_uploads.tar.gz" and os.path.isfile(hf) and os.path.getsize(hf) > 0:
                uploads_tar = hf
            elif basename == "hedgedoc_uploads_diff.tar.gz" and os.path.isfile(hf) and os.path.getsize(hf) > 0:
                uploads_diff_tar = hf
            elif basename == _HEDGEDOC_UPLOADS_META_FILE and os.path.isfile(hf):
                uploads_meta_file = hf
            elif basename == _HEDGEDOC_UPLOADS_UNCHANGED_MARKER and os.path.isfile(hf):
                uploads_unchanged = True
            elif basename == "docker-compose.yml" and os.path.isfile(hf):
                compose_file = hf

        # E1. hedgedoc_db_{timestamp}.zip：必须实际取得非空 db_dump 才可标 OK（仅拿到 compose 文件严禁标 OK）
        if db_dump:
            zip_path = os.path.join(backup_dir, f"hedgedoc_db_{timestamp}.zip")
            try:
                tree_dir = tempfile.mkdtemp(prefix="backup_hd_db_")
                _safe_symlink(db_dump, os.path.join(tree_dir, "hedgedoc_db.sql"))
                if compose_file:
                    _safe_symlink(compose_file, os.path.join(tree_dir, "docker-compose.yml"))
                subprocess.run(["zip", "-r", zip_path, "."], cwd=tree_dir, check=True, capture_output=True, timeout=300)
                if not (os.path.isfile(zip_path) and os.path.getsize(zip_path) > 0):
                    raise RuntimeError("generated hedgedoc_db zip is empty")
                size_mb = os.path.getsize(zip_path) / (1024 * 1024)
                total_size_mb += size_mb
                backup_files.append((zip_path, "hedgedoc_db"))
                checklist["hedgedoc_db"] = "OK"
                hedgedoc_status["db"] = {"status": "OK", "last_ok_time": now_str}
                pending_prunes.append((("hedgedoc_db_",), {os.path.basename(zip_path)}))
                shutil.rmtree(tree_dir, ignore_errors=True)
            except Exception as e:
                if os.path.exists(zip_path):
                    try:
                        os.remove(zip_path)
                    except Exception:
                        pass
                checklist["hedgedoc_db"] = "Failed"
                hedgedoc_status["db"]["status"] = "Failed"
                print(f"  [hedgedoc_db] zip failed: {e}")
        else:
            checklist["hedgedoc_db"] = "Failed (db dump missing)"
            hedgedoc_status["db"]["status"] = "Failed (db dump missing)"

        # E2. hedgedoc_uploads：支持差异备份 + 超阈值（400MB）自动分卷
        uploads_meta: Dict[str, Any] = {}
        if uploads_meta_file:
            try:
                with open(uploads_meta_file, "r", encoding="utf-8") as mf:
                    loaded_meta = json.load(mf)
                if isinstance(loaded_meta, dict):
                    uploads_meta = loaded_meta
            except Exception:
                uploads_meta = {}

        if is_monday:
            if uploads_unchanged:
                checklist["hedgedoc_uploads"] = "Skipped (no changes)"
                hedgedoc_status["uploads"]["status"] = "Skipped (no changes)"
                hedgedoc_status["uploads"]["mode"] = "unchanged"
                hedgedoc_status["uploads"]["changed_count"] = 0
                if isinstance(uploads_meta.get("inventory"), dict):
                    try:
                        state_file = _get_hedgedoc_uploads_state_path(base_dir)
                        _save_hedgedoc_uploads_pending(
                            state_file,
                            batch_id=timestamp,
                            mode="unchanged",
                            inventory=uploads_meta["inventory"],
                            archive_names=[],
                            changed_count=0,
                            deleted_files=uploads_meta.get("deleted_files") or [],
                        )
                        _commit_hedgedoc_uploads_state(state_file)
                    except Exception:
                        pass
            elif uploads_diff_tar or uploads_tar:
                is_diff_mode = bool(uploads_diff_tar)
                src_tar = uploads_diff_tar if is_diff_mode else uploads_tar
                tar_arcname = "hedgedoc_uploads_diff.tar.gz" if is_diff_mode else "hedgedoc_uploads.tar.gz"
                zip_name = (
                    f"hedgedoc_uploads_diff_{timestamp}.zip"
                    if is_diff_mode
                    else f"hedgedoc_uploads_{timestamp}.zip"
                )
                zip_path = os.path.join(backup_dir, zip_name)
                try:
                    tree_dir = tempfile.mkdtemp(prefix="backup_hd_uploads_")
                    _safe_symlink(src_tar, os.path.join(tree_dir, tar_arcname))
                    if uploads_meta:
                        diff_manifest = {
                            "batch_id": timestamp,
                            "mode": uploads_meta.get("mode", "diff" if is_diff_mode else "full"),
                            "baseline_batch_id": uploads_meta.get("baseline_batch_id"),
                            "changed_count": uploads_meta.get("changed_count"),
                            "deleted_files": uploads_meta.get("deleted_files") or [],
                            "total_files": uploads_meta.get("total_files"),
                        }
                        with open(os.path.join(tree_dir, "diff_manifest.json"), "w", encoding="utf-8") as dmf:
                            json.dump(diff_manifest, dmf, ensure_ascii=False, indent=2)
                    subprocess.run(["zip", "-r", zip_path, "."], cwd=tree_dir, check=True, capture_output=True, timeout=300)
                    if not (os.path.isfile(zip_path) and os.path.getsize(zip_path) > 0):
                        raise RuntimeError("generated hedgedoc_uploads zip is empty")
                    archive_paths = _split_file_if_large(zip_path)
                    archive_names = [os.path.basename(p) for p in archive_paths]
                    size_mb = sum(os.path.getsize(p) for p in archive_paths) / (1024 * 1024)
                    total_size_mb += size_mb
                    for ap in archive_paths:
                        backup_files.append((ap, "hedgedoc_uploads"))
                    checklist["hedgedoc_uploads"] = "OK"
                    hedgedoc_status["uploads"] = {
                        "status": "OK",
                        "last_ok_time": now_str,
                        "mode": "diff" if is_diff_mode else "full",
                        "changed_count": uploads_meta.get("changed_count"),
                        "parts": len(archive_paths),
                    }
                    if isinstance(uploads_meta.get("inventory"), dict):
                        _save_hedgedoc_uploads_pending(
                            _get_hedgedoc_uploads_state_path(base_dir),
                            batch_id=timestamp,
                            mode="diff" if is_diff_mode else "full",
                            inventory=uploads_meta["inventory"],
                            archive_names=archive_names,
                            changed_count=int(uploads_meta.get("changed_count") or 0),
                            deleted_files=uploads_meta.get("deleted_files") or [],
                        )
                    pending_prunes.append((("hedgedoc_uploads_",), set(archive_names)))
                    shutil.rmtree(tree_dir, ignore_errors=True)
                except Exception as e:
                    if os.path.exists(zip_path):
                        try:
                            os.remove(zip_path)
                        except Exception:
                            pass
                    checklist["hedgedoc_uploads"] = "Failed"
                    hedgedoc_status["uploads"]["status"] = "Failed"
                    print(f"  [hedgedoc_uploads] zip failed: {e}")
            else:
                checklist["hedgedoc_uploads"] = "Failed (uploads missing)"
                hedgedoc_status["uploads"]["status"] = "Failed (uploads missing)"
        else:
            checklist["hedgedoc_uploads"] = "Skipped (scheduled Monday)"
            hedgedoc_status["uploads"]["status"] = "Skipped (scheduled Monday)"

        # 汇总兼容字段 checklist["hedgedoc"]
        if checklist["hedgedoc_db"] == "OK":
            if checklist["hedgedoc_uploads"] == "OK" or checklist["hedgedoc_uploads"].startswith("Skipped"):
                checklist["hedgedoc"] = "OK"
            else:
                checklist["hedgedoc"] = "Degraded (uploads failed)"
        else:
            checklist["hedgedoc"] = "Failed"

        # 清理 HedgeDoc 临时文件
        for hf in (hedgedoc_files or []):
            try:
                parent_dir = os.path.dirname(hf)
                if os.path.isdir(parent_dir) and 'hedgedoc_backup_' in os.path.basename(parent_dir):
                    shutil.rmtree(parent_dir, ignore_errors=True)
                    break
            except Exception:
                pass
    except Exception as e:
        checklist["hedgedoc"] = "Failed"
        checklist["hedgedoc_db"] = "Failed"
        print(f"HedgeDoc backup failed: {e}")

    # F. Halo
    if halo_should_backup:
        halo_zip = os.path.join(backup_dir, f"halo_{timestamp}.zip")
        try:
            halo_db = _backup_halo()
            if halo_db:
                tree_dir = tempfile.mkdtemp(prefix="backup_halo_")
                _safe_symlink(halo_db, os.path.join(tree_dir, "halo.mv.db"))
                subprocess.run(
                    ["zip", "-r", halo_zip, "."],
                    cwd=tree_dir, check=True, capture_output=True, timeout=120
                )
                if not (os.path.isfile(halo_zip) and os.path.getsize(halo_zip) > 0):
                    raise RuntimeError("generated halo zip is empty")
                total_size_mb += os.path.getsize(halo_zip) / (1024 * 1024)
                backup_files.append((halo_zip, "halo"))
                checklist["halo"] = "OK"
                pending_prunes.append((("halo_",), {os.path.basename(halo_zip)}))
                shutil.rmtree(tree_dir, ignore_errors=True)
                halo_parent = os.path.dirname(halo_db)
                if os.path.isdir(halo_parent) and 'halo_backup_' in os.path.basename(halo_parent):
                    shutil.rmtree(halo_parent, ignore_errors=True)
        except Exception as e:
            if os.path.exists(halo_zip):
                try:
                    os.remove(halo_zip)
                except Exception:
                    pass
            print(f"Halo backup failed: {e}")

    # 最后发布整批 manifest 清单（严格要求 Tier-1 三件套 core + vaultwarden + config_enc 全部成功）
    manifest_path = None
    core_ready = any(cat == "data" for _, cat in backup_files) and checklist.get("lite_agent_core") == "OK"
    vw_ready = any(cat == "vaultwarden" for _, cat in backup_files) and checklist.get("vaultwarden") == "OK"
    enc_ready = any(cat == "config_enc" for _, cat in backup_files) and checklist.get("config_enc") == "OK"
    if backup_files and core_ready and vw_ready and enc_ready:
        try:
            artifact_map = {}
            for fpath, category in backup_files:
                base_key = "core" if category == "data" else category
                key = base_key
                suffix = 2
                while key in artifact_map:
                    key = f"{base_key}_{suffix}"
                    suffix += 1
                artifact_map[key] = fpath
            manifest_path = _build_and_publish_manifest(
                backup_dir=backup_dir,
                batch_id=timestamp,
                artifacts=artifact_map,
                base_dir=base_dir,
                billing_dir=_BILLING_DIR,
                vw_consistency_mode=vw_consistency_mode,
                vw_attachment_count=vw_attachment_count,
                vw_sends_count=vw_sends_count,
                config_enc_included=config_enc_included,
            )
            backup_files.append((manifest_path, "manifest"))
            pending_prunes.append((("manifest_",), {os.path.basename(manifest_path)}))
        except Exception as e:
            print(f"Manifest publish failed: {e}")
    else:
        missing_tier1 = [
            name for name, ok_flag in (("core", core_ready), ("vaultwarden", vw_ready), ("config_enc", enc_ready))
            if not ok_flag
        ]
        print(f"  [manifest] Tier-1 批次不完整（缺失/失败: {', '.join(missing_tier1)}），暂不发布 manifest，保留上一批可恢复快照")

    # 保存状态（backup_status.json 仅由 do_backup() 独占原子写入；上传状态独立存放于 backup_upload_status.json）
    status_data = {
        "backup_batch_id": timestamp,
        "manifest_file": os.path.abspath(manifest_path) if manifest_path else None,
        "last_backup_time": now_str,
        "local_files": [os.path.abspath(p) for p, _ in backup_files],
        "total_size_mb": round(total_size_mb, 2),
        "backup_checklist": checklist,
        "sqlite_snapshots": sqlite_snapshots,
        "core_non_db_assets": core_non_db_assets,
        "hedgedoc_status": hedgedoc_status,
        "halo_last_mtime": halo_current_mtime if checklist.get("halo") == "OK" else (
            prev_mtime if not halo_should_backup else None
        ),
        "baidu_pcs_sync": {
            "status": "pending",
            "error_message": None,
            "completion_time": None
        },
        "checklist": checklist,
        "backup_files": [f[0] for f in backup_files]
    }
    _write_json_atomic(status_file, status_data)

    protected_manifest_files = _collect_latest_manifest_referenced_files(backup_dir)
    for prefixes, keep_names in pending_prunes:
        _prune_old_archives(backup_dir, prefixes, set(keep_names) | protected_manifest_files)
    for subdir, prefixes, keep_names, min_age_sec in pending_subdir_prunes:
        _prune_old_archives(
            subdir,
            prefixes,
            set(keep_names) | protected_manifest_files,
            min_age_seconds=min_age_sec,
        )

    has_abnormal = any(
        not (str(v) == "OK" or str(v).startswith("Skipped"))
        for v in checklist.values()
    )
    if not backup_files:
        header = "❌ 备份失败（未生成任何归档文件）"
    elif has_abnormal:
        header = "⚠️ 备份完成（存在降级、缺失或失败项）"
    else:
        header = "✅ 备份成功！"
    lines = [header]
    lines.append(f"- 总大小: `{total_size_mb:.2f} MB`")
    for cat, status in checklist.items():
        icon = "✅" if (status == "OK" or str(status).startswith("Skipped")) else "⚠️"
        lines.append(f"- {cat}: {icon} {status}")
    return "\n".join(lines)


def do_backup_and_sync() -> str:
    """执行备份并异步同步到百度网盘（上传后台进行，不阻塞）"""
    from lite_agent.core.constants import is_drill_mode
    if is_drill_mode():
        return "🧪 [DRILL_MODE] 已拦截生产云端备份上传（演练模式禁止向远端网盘写入）"
    import tempfile

    backup_result = do_backup()
    if not backup_result.startswith(("✅", "⚠️")):
        return backup_result

    base_dir = _BASE_DIR
    backup_dir = os.path.join(base_dir, "backup")
    status_file = os.path.join(base_dir, "data", "backup_status.json")
    upload_status_file = os.path.join(base_dir, "data", "backup_upload_status.json")
    log_file = _BDPAN_SYNC_LOG

    batch_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    if os.path.exists(status_file):
        try:
            import json
            with open(status_file, "r", encoding="utf-8") as sf:
                data = json.load(sf)
            if isinstance(data, dict) and data.get("backup_batch_id"):
                batch_id = str(data["backup_batch_id"])
        except Exception:
            pass

    try:
        _write_upload_status(upload_status_file, batch_id, status="uploading")
    except Exception:
        pass

    script = _ASYNC_UPLOAD_SCRIPT
    script = script.replace("__BASE_DIR__", repr(base_dir))
    script = script.replace("__BACKUP_DIR__", repr(backup_dir))
    script = script.replace("__UPLOAD_STATUS_FILE__", repr(upload_status_file))
    script = script.replace("__BATCH_ID__", repr(batch_id))
    script = script.replace("__LOG_FILE__", repr(log_file))

    script_path = None
    env = os.environ.copy()
    env["PATH"] = "/usr/local/bin:/usr/bin:/bin:" + env.get("PATH", "")
    try:
        script_fd, script_path = tempfile.mkstemp(suffix="_upload.py", prefix="bdpan_async_")
        with os.fdopen(script_fd, "w", encoding="utf-8") as f:
            f.write(script)
        subprocess.Popen(
            [sys.executable, script_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    except Exception as e:
        err_detail = f"后台进程启动失败: {e}"
        try:
            _write_upload_status(
                upload_status_file,
                batch_id,
                status="failed",
                error_message=err_detail[:500],
                completion_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
        except Exception:
            pass
        alerted = _notify_backup_upload_failure(batch_id, err_detail)
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as lf:
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                lf.write(f"[{ts}] ERROR: {err_detail}\n")
                lf.write(f"[{ts}] ALERT_EMAIL: {'sent' if alerted else 'skipped_or_failed'}\n")
        except Exception:
            pass
        try:
            if script_path and os.path.exists(script_path):
                os.remove(script_path)
        except Exception:
            pass
        return backup_result + f"\n\n📤 百度网盘同步: ⚠️ 后台上传启动失败: {e}"

    return backup_result + "\n\n📤 百度网盘同步: 后台上传进行中，结果将写入 `data/bdpan_sync.log`"


__all__ = [
    "do_backup",
    "do_backup_and_sync",
    "_bdpan_sync_dir",
    "check_bdpan_auth_status",
    "_notify_backup_upload_failure",
    "_notify_bdpan_auth_expiring",
    "_split_file_if_large",
    "_compute_uploads_diff",
    "_commit_hedgedoc_uploads_state",
    "_compute_retry_backoff",
    "_backup_vaultwarden",
    "_backup_vaultwarden_bundle",
    "_create_encrypted_config_bundle",
    "_build_and_publish_manifest",
    "_sanitize_env_file_content",
    "_backup_mongodb",
    "_backup_halo",
    "_backup_hedgedoc",
]
