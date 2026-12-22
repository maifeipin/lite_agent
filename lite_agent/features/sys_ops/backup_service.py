"""
Features Sys Ops 备份与云同步业务服务 (features.sys_ops.backup_service)。
提供本地各数据库/服务数据打包与百度网盘异地快照备份。
为原 skills/ops_backup.py 的 canonical 业务实现。
"""

import sys, os, subprocess
import re
import sqlite3
import threading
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
    "hedgedoc_config": "hedgedoc",
    "vaultwarden": "vaultwarden",
    "config_enc": "config_enc",
    "manifest": "manifest",
    "webmusic_media": "webmusic_media",
}

from lite_agent.core.constants import PROJECT_ROOT

# 上传日志文件路径
_BASE_DIR = PROJECT_ROOT
_BDPAN_SYNC_LOG = os.path.join(_BASE_DIR, "data", "bdpan_sync.log")

# root 侧只读加密 HedgeDoc 配置归档目录（root:liteagent 0750，liteagent 仅只读读取密文与元数据）
_HEDGEDOC_CONFIG_BACKUP_DIR = (
    os.environ.get("HEDGEDOC_CONFIG_BACKUP_DIR")
    or _backup_cfg.get("hedgedoc_config_backup_dir")
    or "/var/backups/hedgedoc_config"
)


def _get_hedgedoc_config_backup_dir() -> str:
    """获取 root 侧加密 HedgeDoc 配置归档只读目录。"""
    return os.environ.get("HEDGEDOC_CONFIG_BACKUP_DIR") or _HEDGEDOC_CONFIG_BACKUP_DIR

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
_BDPAN_UPLOADED_REGISTRY_FILENAME = "bdpan_uploaded_files.json"

# HedgeDoc 恢复链本地/远端保留默认参数（支持环境变量覆盖）
_HEDGEDOC_UPLOADS_DEFAULT_LOCAL_KEEP_CHAINS = 2
_HEDGEDOC_UPLOADS_DEFAULT_MIN_FREE_GB = 10.0
_HEDGEDOC_REMOTE_DEFAULT_RETENTION_DAYS = 90
_HEDGEDOC_REMOTE_MIN_KEEP_CHAINS = 3
_HEDGEDOC_REMOTE_MIN_KEEP_DB = 7
_HEDGEDOC_PENDING_FULL_MAX_AGE_DAYS = 7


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


def _get_hedgedoc_local_keep_chains() -> int:
    raw = os.environ.get("HEDGEDOC_UPLOADS_LOCAL_KEEP_CHAINS")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return _HEDGEDOC_UPLOADS_DEFAULT_LOCAL_KEEP_CHAINS


def _get_hedgedoc_min_free_gb() -> float:
    raw = os.environ.get("HEDGEDOC_UPLOADS_MIN_FREE_GB")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return _HEDGEDOC_UPLOADS_DEFAULT_MIN_FREE_GB


def _get_hedgedoc_remote_retention_days() -> int:
    raw = os.environ.get("HEDGEDOC_REMOTE_RETENTION_DAYS")
    if raw:
        try:
            return max(7, int(raw))
        except ValueError:
            pass
    return _HEDGEDOC_REMOTE_DEFAULT_RETENTION_DAYS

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
    hedgedoc_config_included: Optional[List[str]] = None,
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
        "hedgedoc_config_included": list(hedgedoc_config_included or []),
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
_HEDGEDOC_UPLOADS_DELETE_ONLY_MARKER = "hedgedoc_uploads_delete_only.marker"
_HEDGEDOC_UPLOADS_PENDING_RETRY_MARKER = "hedgedoc_uploads_pending_retry.marker"


def _parse_hedgedoc_uploads_archive_name(fname: str) -> Optional[Tuple[str, str, Optional[int]]]:
    """解析 HedgeDoc uploads 归档文件名，返回 (kind='full'|'diff', batch_id, part_num_or_None)。"""
    import re
    m_full = re.match(r"^hedgedoc_uploads_(\d{8}_\d{6})\.zip(?:\.part_(\d+))?$", fname)
    if m_full:
        part_num = int(m_full.group(2)) if m_full.group(2) else None
        return "full", m_full.group(1), part_num
    m_diff = re.match(r"^hedgedoc_uploads_diff_(\d{8}_\d{6})\.zip(?:\.part_(\d+))?$", fname)
    if m_diff:
        part_num = int(m_diff.group(2)) if m_diff.group(2) else None
        return "diff", m_diff.group(1), part_num
    return None


def _parse_hedgedoc_db_archive_name(fname: str) -> Optional[str]:
    """解析标准 HedgeDoc 数据库每日全量归档名，返回 batch_id（不匹配手工/历史 hedgedoc_full_*）。"""
    import re
    m = re.match(r"^hedgedoc_db_(\d{8}_\d{6})\.zip$", fname)
    return m.group(1) if m else None


def _parse_batch_timestamp(batch_id: str) -> Optional[datetime]:
    if not batch_id:
        return None
    try:
        return datetime.strptime(str(batch_id), "%Y%m%d_%H%M%S")
    except ValueError:
        return None


def _get_hedgedoc_uploads_state_path(base_dir: Optional[str] = None) -> str:
    return os.path.join(base_dir or _BASE_DIR, "data", _HEDGEDOC_UPLOADS_STATE_FILENAME)


def _validate_inventory_entries(files_obj: Any, field_name: str, state_file: str) -> None:
    """强校验 files / pending.files 的内部条目结构（键为非空路径，值为含非负整 size 与整 mtime 的对象）。"""
    if not isinstance(files_obj, dict):
        raise RuntimeError(f"hedgedoc uploads 状态文件字段 {field_name} 必须为对象 ({state_file})")
    for k, v in files_obj.items():
        if not isinstance(k, str) or not k or not isinstance(v, dict):
            raise RuntimeError(f"hedgedoc uploads 状态文件 {field_name} 条目非法 ({state_file})")
        if isinstance(v.get("size"), bool) or not isinstance(v.get("size"), int) or v.get("size") < 0:
            raise RuntimeError(f"hedgedoc uploads 状态文件 {field_name}[{k}].size 非法 ({state_file})")
        if isinstance(v.get("mtime"), bool) or not isinstance(v.get("mtime"), int):
            raise RuntimeError(f"hedgedoc uploads 状态文件 {field_name}[{k}].mtime 非法 ({state_file})")


def _validate_hedgedoc_uploads_state(data: Any, state_file: str) -> Dict[str, Any]:
    """强校验 HedgeDoc uploads 状态文件内部关键字段结构，防止畸形字段（如 pending:[] 或畸形 pending.files）静默绕过校验。"""
    if not isinstance(data, dict):
        raise RuntimeError(f"hedgedoc uploads 状态文件格式非法 ({state_file}): 根节点必须为 JSON 对象")

    for str_key in ("baseline_batch_id", "last_batch_id", "last_mode"):
        if str_key in data and data[str_key] is not None:
            if not isinstance(data[str_key], str):
                raise RuntimeError(f"hedgedoc uploads 状态文件字段 {str_key} 类型非法 ({state_file})")

    if "files" in data and data["files"] is not None:
        _validate_inventory_entries(data["files"], "files", state_file)

    if "chains" in data and data["chains"] is not None:
        chains_obj = data["chains"]
        if not isinstance(chains_obj, list):
            raise RuntimeError(f"hedgedoc uploads 状态文件字段 chains 必须为数组 ({state_file})")
        for idx, c in enumerate(chains_obj):
            if not isinstance(c, dict):
                raise RuntimeError(f"hedgedoc uploads 状态文件 chains[{idx}] 必须为对象 ({state_file})")
            b_id = c.get("baseline_batch_id")
            if not isinstance(b_id, str) or not b_id.strip():
                raise RuntimeError(f"hedgedoc uploads 状态文件 chains[{idx}].baseline_batch_id 非法 ({state_file})")
            if "full_archives" in c and c["full_archives"] is not None:
                fa = c["full_archives"]
                if not isinstance(fa, list) or not all(isinstance(x, str) and x.strip() for x in fa):
                    raise RuntimeError(f"hedgedoc uploads 状态文件 chains[{idx}].full_archives 非法 ({state_file})")
            if "diffs" in c and c["diffs"] is not None:
                diffs = c["diffs"]
                if not isinstance(diffs, list):
                    raise RuntimeError(f"hedgedoc uploads 状态文件 chains[{idx}].diffs 必须为数组 ({state_file})")
                for d_idx, d in enumerate(diffs):
                    if not isinstance(d, dict) or not isinstance(d.get("batch_id"), str) or not d["batch_id"].strip():
                        raise RuntimeError(f"hedgedoc uploads 状态文件 chains[{idx}].diffs[{d_idx}] 非法 ({state_file})")
                    if "archive_names" in d and d["archive_names"] is not None:
                        an = d["archive_names"]
                        if not isinstance(an, list) or not all(isinstance(x, str) and x.strip() for x in an):
                            raise RuntimeError(
                                f"hedgedoc uploads 状态文件 chains[{idx}].diffs[{d_idx}].archive_names 非法 ({state_file})"
                            )

    if "pending" in data:
        pending = data["pending"]
        if not isinstance(pending, dict):
            raise RuntimeError(f"hedgedoc uploads 状态文件字段 pending 必须为对象 ({state_file})")
        p_bid = pending.get("batch_id")
        if not isinstance(p_bid, str) or not p_bid.strip():
            raise RuntimeError(f"hedgedoc uploads 状态文件 pending.batch_id 缺失或非法 ({state_file})")
        p_mode = pending.get("mode")
        if p_mode not in ("full", "diff", "unchanged"):
            raise RuntimeError(f"hedgedoc uploads 状态文件 pending.mode 非法: {p_mode!r} ({state_file})")
        for p_str_key in ("baseline_batch_id", "parent_batch_id"):
            if p_str_key in pending and pending[p_str_key] is not None:
                if not isinstance(pending[p_str_key], str):
                    raise RuntimeError(f"hedgedoc uploads 状态文件 pending.{p_str_key} 类型非法 ({state_file})")
        p_archives = pending.get("archive_names")
        if not isinstance(p_archives, list) or not all(isinstance(x, str) and x.strip() for x in p_archives):
            raise RuntimeError(f"hedgedoc uploads 状态文件 pending.archive_names 必须为非空字符串数组 ({state_file})")
        if p_mode in ("full", "diff") and not p_archives:
            raise RuntimeError(f"hedgedoc uploads 状态文件 pending({p_mode}) 缺少 archive_names ({state_file})")
        if "files" in pending and pending["files"] is not None:
            _validate_inventory_entries(pending["files"], "pending.files", state_file)
        if "deleted_files" in pending and pending["deleted_files"] is not None:
            df = pending["deleted_files"]
            if not isinstance(df, list) or not all(isinstance(x, str) for x in df):
                raise RuntimeError(f"hedgedoc uploads 状态文件 pending.deleted_files 必须为字符串数组 ({state_file})")

    return data


def _load_hedgedoc_uploads_state(state_file: str) -> Dict[str, Any]:
    """读取并强校验 HedgeDoc uploads 状态文件；文件不存在返回 {}，损坏/结构非法时 Fail-Closed 抛异常。"""
    import json
    if not state_file or not os.path.lexists(state_file):
        return {}
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise RuntimeError(f"hedgedoc uploads 状态文件损坏或不可读 ({state_file}): {e}") from e
    return _validate_hedgedoc_uploads_state(data, state_file)


def _discover_hedgedoc_uploads_local_files(backup_dir: Optional[str]) -> Dict[str, Dict[str, List[str]]]:
    """扫描本地 backup_dir 中的 hedgedoc_uploads 全量与增量归档，按 batch_id 分组并排序。"""
    full_by_batch: Dict[str, List[str]] = {}
    diff_by_batch: Dict[str, List[str]] = {}
    if not backup_dir or not os.path.isdir(backup_dir):
        return {"full": full_by_batch, "diff": diff_by_batch}
    for fname in sorted(os.listdir(backup_dir)):
        fpath = os.path.join(backup_dir, fname)
        if not os.path.isfile(fpath):
            continue
        parsed = _parse_hedgedoc_uploads_archive_name(fname)
        if not parsed:
            continue
        kind, batch_id, _ = parsed
        bucket = full_by_batch if kind == "full" else diff_by_batch
        bucket.setdefault(batch_id, []).append(fname)
    return {"full": full_by_batch, "diff": diff_by_batch}


def _read_diff_manifest_from_single_zip(zip_path: str) -> Optional[Dict[str, Any]]:
    import json
    import zipfile
    if not os.path.isfile(zip_path) or not zip_path.endswith(".zip"):
        return None
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if "diff_manifest.json" not in zf.namelist():
                return None
            data = json.loads(zf.read("diff_manifest.json").decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _normalize_hedgedoc_uploads_chains(
    state: Dict[str, Any],
    backup_dir: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """规范化恢复链列表；兼容从旧版 v1 状态文件平滑迁移（自动识别本地基线全量分卷与增量）。"""
    local_groups = _discover_hedgedoc_uploads_local_files(backup_dir)
    raw_chains = state.get("chains")
    chains_by_base: Dict[str, Dict[str, Any]] = {}

    if isinstance(raw_chains, list):
        for item in raw_chains:
            if not isinstance(item, dict):
                continue
            b_id = str(item.get("baseline_batch_id") or "").strip()
            if not b_id:
                continue
            full_archives = [str(n) for n in (item.get("full_archives") or []) if n]
            if not full_archives and b_id in local_groups["full"]:
                full_archives = list(local_groups["full"][b_id])
            diffs_norm: List[Dict[str, Any]] = []
            seen_diff_ids = set()
            for d in (item.get("diffs") or []):
                if not isinstance(d, dict):
                    continue
                d_id = str(d.get("batch_id") or "").strip()
                if not d_id or d_id in seen_diff_ids:
                    continue
                seen_diff_ids.add(d_id)
                diffs_norm.append(
                    {
                        "batch_id": d_id,
                        "parent_batch_id": d.get("parent_batch_id"),
                        "archive_names": [str(n) for n in (d.get("archive_names") or []) if n],
                        "changed_count": int(d.get("changed_count") or 0),
                        "deleted_count": int(d.get("deleted_count") or 0),
                        "deleted_files": list(d.get("deleted_files") or []),
                        "committed_at": d.get("committed_at"),
                    }
                )
            diffs_norm.sort(key=lambda x: x["batch_id"])
            chains_by_base[b_id] = {
                "baseline_batch_id": b_id,
                "created_at": item.get("created_at"),
                "full_archives": sorted(set(full_archives)),
                "diffs": diffs_norm,
            }

    # 兼容旧版 v1 状态：尚未记录 chains 字段时，根据 baseline_batch_id 与本地目录自动补齐基线链
    active_base = str(state.get("baseline_batch_id") or "").strip()
    if active_base and active_base not in chains_by_base:
        full_archives = list(local_groups["full"].get(active_base, []))
        discovered_diffs: List[Dict[str, Any]] = []
        last_batch_id = str(state.get("last_batch_id") or "")
        for d_id, d_names in sorted(local_groups["diff"].items()):
            manifest = None
            if backup_dir and len(d_names) == 1 and d_names[0].endswith(".zip"):
                manifest = _read_diff_manifest_from_single_zip(os.path.join(backup_dir, d_names[0]))
            belongs = False
            if isinstance(manifest, dict) and manifest.get("baseline_batch_id"):
                belongs = str(manifest.get("baseline_batch_id")) == active_base
            elif d_id > active_base and (not last_batch_id or d_id <= last_batch_id):
                belongs = True
            if belongs:
                discovered_diffs.append(
                    {
                        "batch_id": d_id,
                        "parent_batch_id": (manifest or {}).get("parent_batch_id"),
                        "archive_names": list(d_names),
                        "changed_count": int((manifest or {}).get("changed_count") or 0),
                        "deleted_count": len((manifest or {}).get("deleted_files") or []),
                        "deleted_files": list((manifest or {}).get("deleted_files") or []),
                        "committed_at": state.get("updated_at"),
                    }
                )
        chains_by_base[active_base] = {
            "baseline_batch_id": active_base,
            "created_at": state.get("updated_at"),
            "full_archives": full_archives,
            "diffs": discovered_diffs,
        }

    return [chains_by_base[k] for k in sorted(chains_by_base.keys())]


def _save_hedgedoc_uploads_pending(
    state_file: str,
    *,
    batch_id: str,
    mode: str,
    inventory: Dict[str, Dict[str, int]],
    archive_names: List[str],
    changed_count: int,
    deleted_files: List[str],
    baseline_batch_id: Optional[str] = None,
    parent_batch_id: Optional[str] = None,
) -> None:
    """将本次待上传的 uploads 清单暂存到 pending 字段；绝不提前覆盖已确认同步的 files 基线。"""
    state = _load_hedgedoc_uploads_state(state_file)
    state["pending"] = {
        "batch_id": batch_id,
        "mode": mode,
        "baseline_batch_id": baseline_batch_id if baseline_batch_id is not None else (
            batch_id if mode == "full" else state.get("baseline_batch_id")
        ),
        "parent_batch_id": parent_batch_id if parent_batch_id is not None else (
            None if mode == "full" else (state.get("last_batch_id") or state.get("baseline_batch_id"))
        ),
        "files": inventory,
        "archive_names": list(archive_names),
        "changed_count": int(changed_count),
        "deleted_files": list(deleted_files),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _validate_hedgedoc_uploads_state(state, state_file)
    _write_json_atomic(state_file, state)


def _clear_hedgedoc_uploads_pending(
    state_file: str,
    *,
    modes: Tuple[str, ...] = ("diff",),
) -> bool:
    """清理已失效的 pending 记录（例如卷状态回退至与已提交基线一致时，清理旧 diff pending）。"""
    state = _load_hedgedoc_uploads_state(state_file)
    pending = state.get("pending")
    if not isinstance(pending, dict):
        return False
    if str(pending.get("mode") or "") not in modes:
        return False
    state.pop("pending", None)
    _write_json_atomic(state_file, state)
    return True


def _commit_hedgedoc_uploads_state(
    state_file: str,
    *,
    uploaded_or_skipped_names: Optional[set] = None,
    backup_dir: Optional[str] = None,
) -> bool:
    """仅当 pending 对应的全部归档/分卷均已成功上传或已存在跳过时，正式推进已确认基线与恢复链记录。"""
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
    deleted_files = list(pending.get("deleted_files") or [])
    chains = _normalize_hedgedoc_uploads_chains(state, backup_dir=backup_dir)
    chains_by_base = {c["baseline_batch_id"]: c for c in chains}

    if mode == "full":
        baseline_id = batch_id
        chains_by_base[baseline_id] = {
            "baseline_batch_id": baseline_id,
            "created_at": now_str,
            "full_archives": sorted(set(pending_archives)),
            "diffs": [],
        }
    elif mode == "diff":
        baseline_id = str(pending.get("baseline_batch_id") or state.get("baseline_batch_id") or batch_id)
        chain = chains_by_base.get(baseline_id)
        if chain is None:
            local_full = _discover_hedgedoc_uploads_local_files(backup_dir)["full"].get(baseline_id, [])
            chain = {
                "baseline_batch_id": baseline_id,
                "created_at": state.get("updated_at") or now_str,
                "full_archives": list(local_full),
                "diffs": [],
            }
            chains_by_base[baseline_id] = chain
        diffs = [d for d in (chain.get("diffs") or []) if d.get("batch_id") != batch_id]
        diffs.append(
            {
                "batch_id": batch_id,
                "parent_batch_id": pending.get("parent_batch_id") or state.get("last_batch_id") or baseline_id,
                "archive_names": sorted(set(pending_archives)),
                "changed_count": int(pending.get("changed_count") or 0),
                "deleted_count": len(deleted_files),
                "deleted_files": deleted_files,
                "committed_at": now_str,
            }
        )
        diffs.sort(key=lambda x: str(x.get("batch_id") or ""))
        chain["diffs"] = diffs
    else:
        baseline_id = str(state.get("baseline_batch_id") or batch_id)

    ordered_chains = [chains_by_base[k] for k in sorted(chains_by_base.keys())][-12:]
    pending_files = pending.get("files")
    if not isinstance(pending_files, dict):
        raise RuntimeError(f"hedgedoc uploads pending 缺少合法的 files 清单，拒绝提交 ({state_file})")
    new_state = {
        "schema_version": 2,
        "baseline_batch_id": baseline_id or None,
        "last_mode": mode,
        "last_batch_id": batch_id,
        "last_changed_count": int(pending.get("changed_count") or 0),
        "last_deleted_count": len(deleted_files),
        "files": pending_files,
        "chains": ordered_chains,
        "updated_at": now_str,
    }
    _validate_hedgedoc_uploads_state(new_state, state_file)
    _write_json_atomic(state_file, new_state)
    return True


def _prune_hedgedoc_uploads_archives(
    backup_dir: str,
    state_file: str,
    *,
    protected_files: Optional[set] = None,
    keep_chains: Optional[int] = None,
    min_free_gb: Optional[float] = None,
) -> Dict[str, Any]:
    """按完整恢复链（1 个全量基线 + 其后续全部增量）清理本地旧 hedgedoc_uploads 归档。

    安全铁律：
    - 严禁孤立删除基线全量包或链中任意中间增量；
    - 未提交的 pending 全量包不顶替既有已提交恢复链；
    - 本地默认保留最近 2 套完整恢复链；当可用磁盘空间低于阈值且已有 >=2 套完整链时，自动降级为保留 1 套完整链。
    """
    import shutil

    if not backup_dir or not os.path.isdir(backup_dir):
        return {"kept": [], "deleted": [], "effective_keep_chains": 1}

    local_files = sorted(
        fn for fn in os.listdir(backup_dir)
        if fn.startswith("hedgedoc_uploads_") and os.path.isfile(os.path.join(backup_dir, fn))
    )
    if not local_files:
        return {"kept": [], "deleted": [], "effective_keep_chains": 1}

    local_set = set(local_files)
    target_keep = max(1, int(keep_chains) if keep_chains is not None else _get_hedgedoc_local_keep_chains())
    free_threshold_gb = float(min_free_gb) if min_free_gb is not None else _get_hedgedoc_min_free_gb()
    try:
        state = _load_hedgedoc_uploads_state(state_file)
    except Exception as e:
        print(f"  [hedgedoc_uploads] 状态文件不可读，中止本地清理以防误删活跃链: {e}")
        return {"kept": local_files, "deleted": [], "effective_keep_chains": target_keep, "error": str(e)}
    chains = _normalize_hedgedoc_uploads_chains(state, backup_dir=backup_dir)

    def _chain_all_files(chain: Dict[str, Any]) -> List[str]:
        names = list(chain.get("full_archives") or [])
        for d in (chain.get("diffs") or []):
            names.extend(d.get("archive_names") or [])
        return [str(n) for n in names if n]

    def _is_chain_locally_complete(chain: Dict[str, Any]) -> bool:
        full_names = [str(n) for n in (chain.get("full_archives") or []) if n]
        if not full_names or not all(n in local_set for n in full_names):
            return False
        for d in (chain.get("diffs") or []):
            d_names = [str(n) for n in (d.get("archive_names") or []) if n]
            if d_names and not all(n in local_set for n in d_names):
                return False
        return True

    complete_chains = [c for c in chains if _is_chain_locally_complete(c)]
    effective_keep = target_keep
    if free_threshold_gb > 0 and len(complete_chains) > 1:
        try:
            free_gb = shutil.disk_usage(backup_dir).free / (1024 ** 3)
            if free_gb < free_threshold_gb:
                effective_keep = 1
        except Exception:
            pass

    keep_names: set = set(protected_files or set())
    kept_chain_ids: set = set()

    # 1. 保留最新 effective_keep 套本地完整的已提交恢复链
    for c in complete_chains[-effective_keep:]:
        kept_chain_ids.add(c["baseline_batch_id"])
        keep_names.update(_chain_all_files(c))

    # 2. 当前活跃基线链（baseline_batch_id）无论如何必须完整保留
    active_base = str(state.get("baseline_batch_id") or "").strip()
    if active_base:
        for c in chains:
            if c["baseline_batch_id"] == active_base:
                kept_chain_ids.add(active_base)
                keep_names.update(_chain_all_files(c))
                break

    # 3. 保留当前 pending 批次及其所依赖的基线恢复链（未提交全量不替换已提交链）
    pending = state.get("pending")
    if isinstance(pending, dict):
        pending_archives = [str(n) for n in (pending.get("archive_names") or []) if n]
        keep_names.update(pending_archives)
        p_base = str(pending.get("baseline_batch_id") or "").strip()
        if p_base and str(pending.get("mode") or "") == "diff":
            for c in chains:
                if c["baseline_batch_id"] == p_base:
                    kept_chain_ids.add(p_base)
                    keep_names.update(_chain_all_files(c))
                    break

    # 4. 兜底保护：若 state 为空或尚未登记任何有效链，但本地存在文件，则按本地目录时间戳保留最新链
    if not kept_chain_ids and not (isinstance(pending, dict) and pending.get("archive_names")):
        groups = _discover_hedgedoc_uploads_local_files(backup_dir)
        full_ids = sorted(groups["full"].keys())
        if full_ids:
            keep_full_ids = full_ids[-effective_keep:]
            oldest_kept = keep_full_ids[0]
            for fid in keep_full_ids:
                keep_names.update(groups["full"][fid])
            for did, dfiles in groups["diff"].items():
                if did >= oldest_kept:
                    keep_names.update(dfiles)
        else:
            # 没有任何全量基线时不盲删，全部保留待人工核查
            keep_names.update(local_set)

    # 5. 二次安全兜底：如果任意被保护 diff（如 manifest 引用）落在某条链上，必须保住该链完整文件
    for c in chains:
        c_files = set(_chain_all_files(c))
        if c_files & keep_names:
            keep_names.update(c_files)

    deleted: List[str] = []
    for fname in local_files:
        if fname in keep_names:
            continue
        fpath = os.path.join(backup_dir, fname)
        try:
            os.remove(fpath)
            deleted.append(fname)
        except Exception as e:
            print(f"  [hedgedoc_uploads] failed to prune {fname}: {e}")

    return {
        "kept": sorted(local_set - set(deleted)),
        "deleted": deleted,
        "effective_keep_chains": effective_keep,
    }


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


def _has_active_pending_full_upload(
    state: Dict[str, Any],
    backup_dir: str,
    now_dt: datetime,
) -> bool:
    """检查是否存在未上传完且本地分卷仍齐全的近期 full pending，避免次日重复打包 2.4GB。"""
    pending = state.get("pending")
    if not isinstance(pending, dict) or str(pending.get("mode") or "") != "full":
        return False
    archive_names = [str(n) for n in (pending.get("archive_names") or []) if n]
    if not archive_names:
        return False
    created_raw = str(pending.get("created_at") or "").strip()
    if created_raw:
        try:
            created_dt = datetime.strptime(created_raw, "%Y-%m-%d %H:%M:%S")
            if (now_dt - created_dt).total_seconds() > _HEDGEDOC_PENDING_FULL_MAX_AGE_DAYS * 86400:
                return False
        except ValueError:
            pass
    for fname in archive_names:
        fpath = os.path.join(backup_dir, fname)
        if not (os.path.isfile(fpath) and os.path.getsize(fpath) > 0):
            return False
    return True


def _backup_hedgedoc(
    include_uploads: bool = True,
    *,
    force_full: bool = False,
    now: Optional[datetime] = None,
    base_dir: Optional[str] = None,
    backup_dir: Optional[str] = None,
) -> list:
    """备份 HedgeDoc：每日数据库 pg_dump + uploads（每月 1 日全量基线 / 其余日期每日增量）+ docker-compose.yml。"""
    import json
    import tempfile
    import shutil

    tmp_dir = tempfile.mkdtemp(prefix="hedgedoc_backup_")
    results = []
    now_dt = now or datetime.now()
    eff_base_dir = base_dir or _BASE_DIR
    eff_backup_dir = backup_dir or os.path.join(eff_base_dir, "backup")

    try:
        # 1. 数据库 pg_dump（每日全量，非空才计入成功）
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

        # 2. uploads 卷：每月 1 日全量基线 + 其余日期每日增量（无变更不打包不上传；仅删除也产出删除清单增量）
        if include_uploads:
            try:
                state_file = _get_hedgedoc_uploads_state_path(eff_base_dir)
                state = _load_hedgedoc_uploads_state(state_file)
                meta_path = os.path.join(tmp_dir, _HEDGEDOC_UPLOADS_META_FILE)

                if not force_full and _has_active_pending_full_upload(state, eff_backup_dir, now_dt):
                    pending = state["pending"]
                    marker_path = os.path.join(tmp_dir, _HEDGEDOC_UPLOADS_PENDING_RETRY_MARKER)
                    with open(marker_path, "w", encoding="utf-8") as mf:
                        mf.write("pending_retry\n")
                    with open(meta_path, "w", encoding="utf-8") as jf:
                        json.dump(
                            {
                                "mode": "pending_retry",
                                "pending_batch_id": pending.get("batch_id"),
                                "archive_names": pending.get("archive_names") or [],
                            },
                            jf,
                            ensure_ascii=False,
                        )
                    results.extend([marker_path, meta_path])
                    print(
                        f"  [hedgedoc] uploads pending full batch {pending.get('batch_id')} "
                        f"retained for failed-part retry ({len(pending.get('archive_names') or [])} parts)"
                    )
                else:
                    synced_files = state.get("files") if isinstance(state.get("files"), dict) else {}
                    baseline_batch_id = str(state.get("baseline_batch_id") or "").strip()
                    today_prefix = now_dt.strftime("%Y%m%d")
                    already_full_today = bool(baseline_batch_id and baseline_batch_id.startswith(today_prefix))
                    is_first_of_month = now_dt.day == 1
                    want_full = bool(
                        force_full
                        or (not synced_files)
                        or (not baseline_batch_id)
                        or (is_first_of_month and not already_full_today)
                    )

                    current_inventory = _scan_hedgedoc_uploads_inventory()
                    if current_inventory is None:
                        print("  [hedgedoc] uploads backup aborted: inventory scan failed")
                    elif want_full:
                        uploads_tar = os.path.join(tmp_dir, "hedgedoc_uploads.tar.gz")
                        subprocess.run(
                            [
                                "docker", "run", "--rm",
                                "-v", f"{_HEDGEDOC_UPLOADS_VOLUME}:/data:ro",
                                "-v", f"{tmp_dir}:/backup",
                                "postgres:13-alpine",
                                "tar", "-czf", "/backup/hedgedoc_uploads.tar.gz", "-C", "/data", ".",
                            ],
                            capture_output=True,
                            timeout=600,
                            check=True,
                        )
                        if os.path.isfile(uploads_tar) and os.path.getsize(uploads_tar) > 0:
                            with open(meta_path, "w", encoding="utf-8") as jf:
                                json.dump(
                                    {
                                        "mode": "full",
                                        "tar_layout": "relative",
                                        "baseline_batch_id": None,
                                        "parent_batch_id": None,
                                        "changed_count": len(current_inventory),
                                        "deleted_files": [],
                                        "deleted_count": 0,
                                        "total_files": len(current_inventory),
                                        "inventory": current_inventory,
                                    },
                                    jf,
                                    ensure_ascii=False,
                                )
                            results.extend([uploads_tar, meta_path])
                            print(f"  [hedgedoc] uploads full baseline: {os.path.getsize(uploads_tar) // (1024 * 1024)} MB")
                        else:
                            try:
                                os.remove(uploads_tar)
                            except Exception:
                                pass
                            print("  [hedgedoc] uploads full backup failed: empty archive")
                    else:
                        changed_files, deleted_files = _compute_uploads_diff(current_inventory, synced_files)
                        parent_batch_id = state.get("last_batch_id") or baseline_batch_id
                        if not changed_files and not deleted_files:
                            marker_path = os.path.join(tmp_dir, _HEDGEDOC_UPLOADS_UNCHANGED_MARKER)
                            with open(marker_path, "w", encoding="utf-8") as mf:
                                mf.write("unchanged\n")
                            with open(meta_path, "w", encoding="utf-8") as jf:
                                json.dump(
                                    {
                                        "mode": "unchanged",
                                        "baseline_batch_id": baseline_batch_id,
                                        "parent_batch_id": parent_batch_id,
                                        "changed_count": 0,
                                        "deleted_files": [],
                                        "deleted_count": 0,
                                        "total_files": len(current_inventory),
                                        "inventory": current_inventory,
                                    },
                                    jf,
                                    ensure_ascii=False,
                                )
                            results.extend([marker_path, meta_path])
                            print("  [hedgedoc] uploads diff: 0 changed, 0 deleted (skipped archive)")
                        elif not changed_files and deleted_files:
                            marker_path = os.path.join(tmp_dir, _HEDGEDOC_UPLOADS_DELETE_ONLY_MARKER)
                            with open(marker_path, "w", encoding="utf-8") as mf:
                                mf.write("delete_only\n")
                            with open(meta_path, "w", encoding="utf-8") as jf:
                                json.dump(
                                    {
                                        "mode": "diff",
                                        "has_tar": False,
                                        "tar_layout": "relative",
                                        "baseline_batch_id": baseline_batch_id,
                                        "parent_batch_id": parent_batch_id,
                                        "changed_count": 0,
                                        "changed_files": [],
                                        "deleted_files": deleted_files,
                                        "deleted_count": len(deleted_files),
                                        "total_files": len(current_inventory),
                                        "inventory": current_inventory,
                                    },
                                    jf,
                                    ensure_ascii=False,
                                )
                            results.extend([marker_path, meta_path])
                            print(f"  [hedgedoc] uploads diff: 0 changed, {len(deleted_files)} deleted (manifest-only diff)")
                        else:
                            diff_list_path = os.path.join(tmp_dir, "diff_files.txt")
                            with open(diff_list_path, "w", encoding="utf-8") as lf:
                                for rel in changed_files:
                                    lf.write(f"./{rel}\n")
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
                                            "has_tar": True,
                                            "tar_layout": "relative",
                                            "baseline_batch_id": baseline_batch_id,
                                            "parent_batch_id": parent_batch_id,
                                            "changed_count": len(changed_files),
                                            "changed_files": changed_files,
                                            "deleted_files": deleted_files,
                                            "deleted_count": len(deleted_files),
                                            "total_files": len(current_inventory),
                                            "inventory": current_inventory,
                                        },
                                        jf,
                                        ensure_ascii=False,
                                    )
                                results.extend([uploads_diff_tar, meta_path])
                                print(
                                    f"  [hedgedoc] uploads diff: {len(changed_files)} changed, "
                                    f"{len(deleted_files)} deleted, {os.path.getsize(uploads_diff_tar) // 1024} KB"
                                )
                            else:
                                try:
                                    os.remove(uploads_diff_tar)
                                except Exception:
                                    pass
                                print("  [hedgedoc] uploads diff backup failed: empty archive")
            except Exception as e:
                print(f"  [hedgedoc] uploads backup failed: {e}")

        # 3. docker-compose.yml（独立异常隔离，权限不足或读取失败时不中断 DB 与 uploads 归档）
        if os.path.exists(_HEDGEDOC_COMPOSE):
            try:
                compose_dst = os.path.join(tmp_dir, "docker-compose.yml")
                shutil.copy2(_HEDGEDOC_COMPOSE, compose_dst)
                results.append(compose_dst)
            except Exception as e:
                print(f"  [hedgedoc] compose skipped (read/permission error): {e}")
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    if not results:
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass

    return results


def _normalize_safe_relpath(raw_path: str) -> Optional[str]:
    """校验并规范化相对路径，拒绝绝对路径、父目录穿越(..)及空路径。"""
    import posixpath
    if not raw_path or "\x00" in raw_path:
        return None
    s = str(raw_path).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    if s in ("", "."):
        return ""
    if s.startswith("/"):
        return None
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    norm = posixpath.normpath("/".join(parts))
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm


def _reassemble_archive_group(
    archive_dir: str,
    group: Dict[str, Any],
    tmp_dir: str,
    label: str,
) -> str:
    """将单文件 zip 或有序 .part_001..NNN 分卷校验连续性并重组为可解压 zip。"""
    single = group.get("single")
    if single:
        return os.path.join(archive_dir, single)

    parts_map: Dict[int, str] = group.get("parts") or {}
    if not parts_map:
        raise ValueError(f"empty archive group for {label}")
    max_part = max(parts_map.keys())
    ordered_parts: List[str] = []
    for idx in range(1, max_part + 1):
        if idx not in parts_map:
            raise ValueError(f"incomplete multipart archive for {label}: missing part_{idx:03d}")
        ordered_parts.append(os.path.join(archive_dir, parts_map[idx]))

    out_zip = os.path.join(tmp_dir, f"reassembled_{label}.zip")
    buf_size = 4 * 1024 * 1024
    with open(out_zip, "wb") as dst:
        for p in ordered_parts:
            with open(p, "rb") as src:
                while True:
                    chunk = src.read(buf_size)
                    if not chunk:
                        break
                    dst.write(chunk)
    return out_zip


def _safe_extract_zip(zip_path: str, dest_dir: str) -> None:
    """安全解压外层备份 zip：校验路径规范且拒绝绝对路径、父目录穿越与符号链接。"""
    import shutil
    import zipfile

    dest_real = os.path.realpath(dest_dir)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError(f"forbidden symlink entry in zip: {info.filename}")
            rel = _normalize_safe_relpath(info.filename)
            if rel is None:
                raise ValueError(f"unsafe zip member path: {info.filename}")
            if not rel:
                continue
            out_path = os.path.join(dest_dir, *rel.split("/"))
            parent_real = os.path.realpath(os.path.dirname(out_path))
            if parent_real != dest_real and not parent_real.startswith(dest_real + os.sep):
                raise ValueError(f"zip extraction escapes dest_dir: {info.filename}")
            if info.is_dir():
                os.makedirs(out_path, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with zf.open(info, "r") as src_f, open(out_path, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)


def _safe_extract_uploads_tar(
    tar_path: str,
    dest_dir: str,
    *,
    allow_legacy_data_prefix: bool = False,
) -> int:
    """安全解压 uploads tar.gz：拒绝符号链接/硬链接/设备文件与路径穿越，兼容旧版 /data 前缀。"""
    import shutil
    import tarfile

    dest_real = os.path.realpath(dest_dir)
    extracted_files = 0
    with tarfile.open(tar_path, "r:*") as tf:
        members = tf.getmembers()
        strip_data_prefix = False
        if allow_legacy_data_prefix and members:
            non_empty = []
            for m in members:
                rel = _normalize_safe_relpath(m.name)
                if rel is None:
                    raise ValueError(f"unsafe tar member path: {m.name}")
                if rel:
                    non_empty.append(rel)
            if non_empty and all(p == "data" or p.startswith("data/") for p in non_empty):
                strip_data_prefix = True

        for member in members:
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError(f"forbidden tar member type: {member.name}")
            rel = _normalize_safe_relpath(member.name)
            if rel is None:
                raise ValueError(f"unsafe tar member path: {member.name}")
            if strip_data_prefix:
                if rel == "data":
                    continue
                if rel.startswith("data/"):
                    rel = rel[len("data/"):]
            if not rel:
                continue

            out_path = os.path.join(dest_dir, *rel.split("/"))
            out_real = os.path.realpath(os.path.dirname(out_path))
            if out_real != dest_real and not out_real.startswith(dest_real + os.sep):
                raise ValueError(f"tar extraction escapes target_dir: {member.name}")

            if member.isdir():
                os.makedirs(out_path, exist_ok=True)
            elif member.isfile():
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                src_f = tf.extractfile(member)
                if src_f is None:
                    continue
                with src_f, open(out_path, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
                try:
                    os.utime(out_path, (member.mtime, member.mtime))
                except Exception:
                    pass
                extracted_files += 1
    return extracted_files


def _apply_hedgedoc_deleted_files(dest_dir: str, deleted_files: List[str]) -> int:
    """按增量 diff_manifest.json 中的 deleted_files 同步删除目标目录中的对应旧文件（防路径穿越）。"""
    dest_real = os.path.realpath(dest_dir)
    removed = 0
    for raw_rel in (deleted_files or []):
        rel = _normalize_safe_relpath(str(raw_rel))
        if not rel:
            raise ValueError(f"unsafe deleted_files entry: {raw_rel!r}")
        candidate = os.path.join(dest_dir, *rel.split("/"))
        parent_real = os.path.realpath(os.path.dirname(candidate))
        if parent_real != dest_real and not parent_real.startswith(dest_real + os.sep):
            raise ValueError(f"deleted_files path escapes target_dir: {raw_rel!r}")
        if os.path.islink(candidate):
            raise ValueError(f"refusing to follow symlink during deletion: {raw_rel!r}")
        if os.path.isfile(candidate):
            os.remove(candidate)
            removed += 1
            cur_dir = os.path.dirname(candidate)
            while os.path.realpath(cur_dir) != dest_real and os.path.realpath(cur_dir).startswith(dest_real + os.sep):
                try:
                    if not os.listdir(cur_dir):
                        os.rmdir(cur_dir)
                        cur_dir = os.path.dirname(cur_dir)
                    else:
                        break
                except OSError:
                    break
    return removed


def restore_hedgedoc_uploads_chain(
    archive_dir: str,
    target_dir: str,
    *,
    baseline_batch_id: Optional[str] = None,
    up_to_batch_id: Optional[str] = None,
    overwrite: bool = False,
) -> Dict[str, Any]:
    """从全量基线（支持多卷重组）+ 有序增量链（含删除清单回放）恢复 HedgeDoc uploads 目录。

    Fail-Closed：分卷缺失、链条断裂、路径穿越或归档损坏一律中止返回 ok=False。
    """
    import json
    import shutil
    import tempfile

    if not archive_dir or not os.path.isdir(archive_dir):
        return {"ok": False, "error": f"archive_dir not found: {archive_dir}"}

    if os.path.exists(target_dir):
        if not os.path.isdir(target_dir):
            return {"ok": False, "error": f"target_dir is not a directory: {target_dir}"}
        if os.listdir(target_dir) and not overwrite:
            return {"ok": False, "error": f"target_dir is non-empty: {target_dir} (pass overwrite=True or use an empty directory)"}

    full_groups: Dict[str, Dict[str, Any]] = {}
    diff_groups: Dict[str, Dict[str, Any]] = {}
    for fname in sorted(os.listdir(archive_dir)):
        fpath = os.path.join(archive_dir, fname)
        if not os.path.isfile(fpath):
            continue
        parsed = _parse_hedgedoc_uploads_archive_name(fname)
        if not parsed:
            continue
        kind, b_id, part_num = parsed
        bucket = full_groups if kind == "full" else diff_groups
        grp = bucket.setdefault(b_id, {"single": None, "parts": {}})
        if part_num is None:
            grp["single"] = fname
        else:
            grp["parts"][part_num] = fname

    full_ids = sorted(full_groups.keys())
    if not full_ids:
        return {"ok": False, "error": f"no full baseline archive found in {archive_dir}"}

    if baseline_batch_id:
        if baseline_batch_id not in full_groups:
            return {"ok": False, "error": f"requested baseline_batch_id not found: {baseline_batch_id}"}
        selected_baseline = baseline_batch_id
    elif up_to_batch_id:
        candidates = [b for b in full_ids if b <= up_to_batch_id]
        if not candidates:
            return {"ok": False, "error": f"no full baseline <= {up_to_batch_id} found in {archive_dir}"}
        selected_baseline = candidates[-1]
    else:
        selected_baseline = full_ids[-1]

    next_full_ids = [b for b in full_ids if b > selected_baseline]
    next_full_boundary = next_full_ids[0] if next_full_ids else None

    tmp_root = tempfile.mkdtemp(prefix="hedgedoc_restore_")
    stage_dir = os.path.join(tmp_root, "restored")
    os.makedirs(stage_dir, exist_ok=True)
    preserve_tmp_on_rollback_failure = False
    try:
        # 1. 重组并解压全量基线
        full_zip = _reassemble_archive_group(archive_dir, full_groups[selected_baseline], tmp_root, f"full_{selected_baseline}")
        full_extract = os.path.join(tmp_root, f"unzip_full_{selected_baseline}")
        os.makedirs(full_extract, exist_ok=True)
        _safe_extract_zip(full_zip, full_extract)

        full_tar = os.path.join(full_extract, "hedgedoc_uploads.tar.gz")
        if not os.path.isfile(full_tar):
            return {"ok": False, "error": f"hedgedoc_uploads.tar.gz missing inside full baseline {selected_baseline}"}

        full_manifest: Dict[str, Any] = {}
        full_manifest_path = os.path.join(full_extract, "diff_manifest.json")
        if os.path.isfile(full_manifest_path):
            with open(full_manifest_path, "r", encoding="utf-8") as mf:
                loaded = json.load(mf)
            if isinstance(loaded, dict):
                full_manifest = loaded

        allow_legacy_prefix = full_manifest.get("tar_layout") != "relative"
        _safe_extract_uploads_tar(full_tar, stage_dir, allow_legacy_data_prefix=allow_legacy_prefix)
        expected_total_files = full_manifest.get("total_files")

        # 2. 发现并校验属于该基线的全部增量包
        chain_diffs: List[Tuple[str, str, Dict[str, Any]]] = []
        for diff_id in sorted(diff_groups.keys()):
            if diff_id < selected_baseline:
                continue
            if up_to_batch_id and diff_id > up_to_batch_id:
                continue
            diff_zip = _reassemble_archive_group(archive_dir, diff_groups[diff_id], tmp_root, f"diff_{diff_id}")
            diff_extract = os.path.join(tmp_root, f"unzip_diff_{diff_id}")
            os.makedirs(diff_extract, exist_ok=True)
            _safe_extract_zip(diff_zip, diff_extract)
            d_manifest_path = os.path.join(diff_extract, "diff_manifest.json")
            if not os.path.isfile(d_manifest_path):
                return {"ok": False, "error": f"diff_manifest.json missing in diff archive {diff_id}"}
            with open(d_manifest_path, "r", encoding="utf-8") as mf:
                d_manifest = json.load(mf)
            if not isinstance(d_manifest, dict):
                return {"ok": False, "error": f"invalid diff_manifest.json in diff archive {diff_id}"}

            declared_base = str(d_manifest.get("baseline_batch_id") or "").strip()
            if not declared_base:
                return {"ok": False, "error": f"diff archive {diff_id} missing required baseline_batch_id"}
            if declared_base != selected_baseline:
                continue

            chain_diffs.append((diff_id, diff_extract, d_manifest))

        # 3. 强校验增量链连续性（每个增量包必须显式声明 parent_batch_id 且与前序节点严丝合缝）
        expected_parent = selected_baseline
        for diff_id, _, d_manifest in chain_diffs:
            declared_parent = str(d_manifest.get("parent_batch_id") or "").strip()
            if not declared_parent:
                return {
                    "ok": False,
                    "error": f"diff archive {diff_id} missing required parent_batch_id",
                }
            if declared_parent != expected_parent:
                return {
                    "ok": False,
                    "error": (
                        f"broken recovery chain at diff {diff_id}: "
                        f"expected parent_batch_id={expected_parent}, got {declared_parent}"
                    ),
                }
            expected_parent = diff_id

        # 4. 顺序应用每个增量包（先解压新增/修改文件，再同步删除 deleted_files；缺失必要增量 tar 一律 Fail-Closed）
        applied_diffs: List[str] = []
        deleted_applied_total = 0
        for diff_id, diff_extract, d_manifest in chain_diffs:
            diff_tar = os.path.join(diff_extract, "hedgedoc_uploads_diff.tar.gz")
            has_tar_flag = d_manifest.get("has_tar")
            changed_count = int(d_manifest.get("changed_count") or 0)
            if changed_count > 0 and has_tar_flag is False:
                return {
                    "ok": False,
                    "error": f"inconsistent diff_manifest in diff archive {diff_id}: changed_count={changed_count} but has_tar is false",
                }
            if os.path.isfile(diff_tar):
                _safe_extract_uploads_tar(diff_tar, stage_dir, allow_legacy_data_prefix=False)
            elif has_tar_flag is False and changed_count == 0:
                pass
            else:
                return {"ok": False, "error": f"hedgedoc_uploads_diff.tar.gz missing in diff archive {diff_id}"}

            deleted_list = d_manifest.get("deleted_files") or []
            deleted_applied_total += _apply_hedgedoc_deleted_files(stage_dir, deleted_list)
            applied_diffs.append(diff_id)
            if d_manifest.get("total_files") is not None:
                expected_total_files = d_manifest.get("total_files")

        # 5. 先在隔离 stage_dir 完成全部完整性校验（包括文件总数校验），严禁校验前清空或改写 target_dir
        restored_count = 0
        for _, _, fnames in os.walk(stage_dir):
            restored_count += len(fnames)

        if expected_total_files is not None and int(expected_total_files) != restored_count:
            return {
                "ok": False,
                "error": f"restored file count mismatch: expected {expected_total_files}, got {restored_count}",
                "baseline_batch_id": selected_baseline,
                "applied_diffs": applied_diffs,
                "restored_files_count": restored_count,
                "expected_total_files": int(expected_total_files),
                "deleted_applied_count": deleted_applied_total,
                "target_dir": os.path.abspath(target_dir),
            }

        # 6. 全部校验通过后再落盘到 target_dir（暂存旧文件与移入新文件全部纳入同一回滚保护，失败绝不丢失原文件）
        os.makedirs(target_dir, exist_ok=True)
        prev_backup_dir = os.path.join(tmp_root, "prev_target_backup")
        moved_prev_items: List[str] = []
        moved_new_items: List[str] = []
        current_new_item: Optional[str] = None

        try:
            if overwrite:
                existing_items = sorted(os.listdir(target_dir))
                if existing_items:
                    os.makedirs(prev_backup_dir, exist_ok=True)
                    for item in existing_items:
                        shutil.move(os.path.join(target_dir, item), os.path.join(prev_backup_dir, item))
                        moved_prev_items.append(item)

            for item in sorted(os.listdir(stage_dir)):
                current_new_item = item
                shutil.move(os.path.join(stage_dir, item), os.path.join(target_dir, item))
                moved_new_items.append(item)
                current_new_item = None
        except Exception as move_err:
            # 仅清理本次实际已移入（或正移入半成品）的新条目，绝不误删尚未移出的原 target_dir 文件
            cleanup_new = list(moved_new_items)
            if current_new_item and current_new_item not in cleanup_new:
                cleanup_new.append(current_new_item)
            for item in cleanup_new:
                if item in moved_prev_items:
                    # 同名新条目已覆盖位置，清理后再由 prev_backup_dir 恢复旧条目
                    pass
                p = os.path.join(target_dir, item)
                if os.path.lexists(p):
                    if os.path.isdir(p) and not os.path.islink(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        try:
                            os.remove(p)
                        except Exception:
                            pass

            rollback_errors: List[str] = []
            for item in moved_prev_items:
                src_prev = os.path.join(prev_backup_dir, item)
                dst_prev = os.path.join(target_dir, item)
                if os.path.lexists(src_prev):
                    try:
                        shutil.move(src_prev, dst_prev)
                    except Exception as rb_err:
                        rollback_errors.append(f"{item}: {rb_err}")
            if rollback_errors:
                preserve_tmp_on_rollback_failure = True
                raise RuntimeError(
                    f"restore move failed ({move_err}); rollback incomplete ({'; '.join(rollback_errors)}); "
                    f"original files preserved at {prev_backup_dir}"
                ) from move_err
            raise

        return {
            "ok": True,
            "baseline_batch_id": selected_baseline,
            "applied_diffs": applied_diffs,
            "restored_files_count": restored_count,
            "expected_total_files": int(expected_total_files) if expected_total_files is not None else None,
            "deleted_applied_count": deleted_applied_total,
            "target_dir": os.path.abspath(target_dir),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if not preserve_tmp_on_rollback_failure:
            shutil.rmtree(tmp_root, ignore_errors=True)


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


def _is_bdpan_transient_gateway_error(err: str) -> bool:
    """识别百度网盘上传阶段瞬时网关错误（504/-9999 等），明确排除长耗时超时 context deadline exceeded。"""
    if not err:
        return False
    low = err.lower()
    if "context deadline exceeded" in low or "上传超时" in err:
        return False
    if re.search(r"(?<!\d)(?:502|503|504)(?!\d)", low) or re.search(r"(?<!\d)-9999(?!\d)", low):
        return True
    return any(
        sig in low
        for sig in ("gateway timeout", "bad gateway", "service unavailable")
    ) or ("内部服务错误" in err)


def _compute_retry_backoff(attempt: int, err: str, *, for_upload: bool = False) -> float:
    """计算指数退避等待秒数。

    - 403/限流：30s -> 120s -> 300s
    - 上传阶段瞬时网关错误（504/-9999，不含 context deadline exceeded）：60s -> 180s -> 300s
    - 其余错误（含 ls 探测与默认两参调用）：10s -> 30s -> 90s（保持原有契约与 ls 探测速度）
    """
    if _is_bdpan_rate_limit_error(err):
        schedule = (30.0, 120.0, 300.0)
    elif for_upload and _is_bdpan_transient_gateway_error(err):
        schedule = (60.0, 180.0, 300.0)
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


_LAST_BACKUP_ALERT_REPORT = threading.local()


def _verify_hedgedoc_root_config_backup(
    backup_dir: str,
    *,
    max_age_hours: float = 26.0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Fail-Closed 核验 root 侧加密 HedgeDoc 配置归档：必须最新、SHA-256 一致且同时收录 docker-compose.yml 与 .env。"""
    import json

    if not backup_dir or not os.path.isdir(backup_dir):
        return {"ok": False, "reason": "backup directory missing"}

    candidates: List[Tuple[str, str]] = []
    for fn in os.listdir(backup_dir):
        m = re.match(r"^hedgedoc_config_enc_(\d{8}_\d{6})\.tar\.gz\.enc$", fn)
        if m:
            candidates.append((m.group(1), os.path.join(backup_dir, fn)))
    if not candidates:
        return {"ok": False, "reason": "root hedgedoc_config_enc missing (compose + .env)"}

    candidates.sort(key=lambda item: item[0], reverse=True)
    ts, enc_path = candidates[0]
    if not os.path.isfile(enc_path) or os.path.getsize(enc_path) <= 0:
        return {"ok": False, "reason": f"{os.path.basename(enc_path)} empty or missing"}

    meta_path = os.path.join(backup_dir, f"hedgedoc_config_enc_{ts}.meta.json")
    if not os.path.isfile(meta_path):
        return {"ok": False, "reason": f"missing metadata {os.path.basename(meta_path)}"}

    try:
        with open(meta_path, "r", encoding="utf-8") as mf:
            meta = json.load(mf)
    except Exception as e:
        return {"ok": False, "reason": f"invalid metadata json: {e}"}

    if not isinstance(meta, dict):
        return {"ok": False, "reason": "metadata root must be json object"}
    if meta.get("ok") is not True or meta.get("verified") is not True:
        return {"ok": False, "reason": "hedgedoc_config_enc metadata not verified"}

    enc_name = os.path.basename(enc_path)
    if meta.get("archive_filename") != enc_name:
        return {"ok": False, "reason": "hedgedoc_config_enc metadata filename mismatch"}

    actual_size = os.path.getsize(enc_path)
    if meta.get("archive_size_bytes") != actual_size:
        return {"ok": False, "reason": f"hedgedoc_config_enc size mismatch ({actual_size})"}

    expected_sha = str(meta.get("archive_sha256") or "").strip().lower()
    actual_sha = _sha256_file(enc_path).lower()
    if not expected_sha or actual_sha != expected_sha:
        return {"ok": False, "reason": "hedgedoc_config_enc sha256 mismatch"}

    included = [str(item) for item in (meta.get("included") or [])]
    missing_items = [
        req for req in ("hedgedoc/docker-compose.yml", "hedgedoc/.env")
        if req not in included
    ]
    if missing_items:
        return {"ok": False, "reason": f"missing {', '.join(missing_items)} in root config bundle"}

    now_dt = now or datetime.now().astimezone()
    created_dt = None
    raw_created = str(meta.get("created_at") or "").strip()
    if raw_created:
        try:
            created_dt = datetime.fromisoformat(raw_created.replace("Z", "+00:00"))
        except Exception:
            created_dt = None
    if created_dt is None:
        try:
            created_dt = datetime.strptime(ts, "%Y%m%d_%H%M%S")
        except ValueError:
            created_dt = None
    if created_dt is None:
        return {"ok": False, "reason": "hedgedoc_config_enc timestamp invalid"}

    if created_dt.tzinfo is None:
        created_dt = created_dt.replace(tzinfo=now_dt.tzinfo)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=created_dt.tzinfo)
    age_hours = (now_dt.astimezone(created_dt.tzinfo) - created_dt).total_seconds() / 3600.0
    if age_hours > float(max_age_hours):
        return {"ok": False, "reason": f"root hedgedoc_config_enc stale ({age_hours:.1f}h > {max_age_hours:g}h)"}

    return {
        "ok": True,
        "archive_path": enc_path,
        "meta_path": meta_path,
        "archive_sha256": actual_sha,
        "included": included,
        "created_at": raw_created or ts,
    }


def _send_im_alert_with_detail(
    title: str,
    text: str,
    *,
    color: str = "yellow",
    dedup_key: Optional[str] = None,
) -> Tuple[bool, str, str]:
    """线程安全调用通知适配器并直接获取脱敏失败原因，绝不修改全局 logger 级别。"""
    from lite_agent.core.constants import is_drill_mode

    if is_drill_mode():
        return False, "skipped_drill", "DRILL_MODE intercepted"

    try:
        from lite_agent.integrations import notifications as notif_mod

        sender_with_reason = getattr(notif_mod, "send_im_alert_with_reason", None)
        if callable(sender_with_reason):
            ok, reason = sender_with_reason(title=title, text=text, color=color, dedup_key=dedup_key)
        else:
            ok = bool(notif_mod.send_im_alert(title=title, text=text, color=color, dedup_key=dedup_key))
            reason = "" if ok else "channel unavailable or delivery rejected"
    except Exception as e:
        detail = f"{type(e).__name__}: {e}"
        print(f"  [backup_alert] IM 告警发送异常: {detail}")
        return False, "failed", detail

    if ok:
        return True, "sent", ""
    detail = str(reason or "channel unavailable or delivery rejected").strip()
    print(f"  [backup_alert] IM 告警未送达: {detail}")
    return False, "failed", detail


def _classify_email_result(
    provider: str,
    cfg: Dict[str, Any],
    exc: Optional[Exception] = None,
) -> Tuple[bool, str, str]:
    """区分邮件通道发送成功、未启用、未配置与发送失败。"""
    if exc is not None:
        return False, "failed", f"{type(exc).__name__}: {exc}"
    if provider:
        return True, "sent", ""

    out_cfg = cfg.get("output_delivery", {}) or {}
    email_cfg = out_cfg.get("email", {}) or {}
    smtp_cfg = cfg.get("smtp", {}) or {}
    env_enabled = os.environ.get("LITE_AGENT_SMTP_ENABLED")
    if env_enabled is not None:
        enabled = env_enabled.lower() in ("true", "1", "yes")
    else:
        enabled = bool(email_cfg.get("enabled", False) or smtp_cfg.get("enabled", False))
    if not enabled:
        return False, "skipped_disabled", ""

    recipient = (
        os.environ.get("LITE_AGENT_SMTP_RECIPIENT")
        or email_cfg.get("recipient")
        or smtp_cfg.get("recipient")
        or ""
    ).strip()
    try:
        from lite_agent.integrations.smtp.client import _extract_smtp_accounts

        accounts = _extract_smtp_accounts(cfg)
    except Exception:
        accounts = []
    if not recipient or not accounts:
        return False, "skipped_not_configured", ""
    return False, "failed", "smtp delivery failed"


def _dispatch_backup_alerts(
    *,
    title: str,
    body: str,
    color: str = "red",
    dedup_key: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """优先推送 IM 告警并保留邮件副通道，记录各通道独立结果。"""
    from lite_agent.core.constants import is_drill_mode

    if is_drill_mode():
        report = {
            "ok": False,
            "im_ok": False,
            "im_status": "skipped_drill",
            "im_detail": "",
            "email_ok": False,
            "email_status": "skipped_drill",
            "email_detail": "",
        }
        _LAST_BACKUP_ALERT_REPORT.value = report
        return report

    im_ok, im_status, im_detail = _send_im_alert_with_detail(
        title=title,
        text=body,
        color=color,
        dedup_key=dedup_key,
    )

    eff_cfg = cfg if cfg is not None else (load_config() or {})
    provider = ""
    email_exc: Optional[Exception] = None
    try:
        from lite_agent.integrations.smtp.client import send_email_delivery

        provider = send_email_delivery(text=body, config=eff_cfg, title=title)
    except Exception as e:
        email_exc = e
        print(f"  [backup_alert] 发送告警邮件异常: {e}")

    email_ok, email_status, email_detail = _classify_email_result(provider, eff_cfg, email_exc)
    report = {
        "ok": bool(im_ok or email_ok),
        "im_ok": im_ok,
        "im_status": im_status,
        "im_detail": im_detail,
        "email_ok": email_ok,
        "email_status": email_status,
        "email_detail": email_detail,
    }
    _LAST_BACKUP_ALERT_REPORT.value = report
    return report


def _format_alert_log_lines(prefix: str, report: Optional[Dict[str, Any]], alerted: bool) -> List[str]:
    if isinstance(report, dict):
        im_msg = f"{prefix}_IM: {report['im_status']}"
        if report.get("im_detail"):
            im_msg += f" ({report['im_detail']})"
        email_msg = f"{prefix}_EMAIL: {report['email_status']}"
        if report.get("email_detail"):
            email_msg += f" ({report['email_detail']})"
        return [im_msg, email_msg]
    return [f"{prefix}_EMAIL: {'sent' if alerted else 'skipped_or_failed'}"]


def _run_notify_with_log(notify_fn, *args, log_prefix: str = "ALERT") -> Tuple[bool, List[str]]:
    """执行告警函数并提取 IM 与邮件两路分项状态日志。"""
    _LAST_BACKUP_ALERT_REPORT.value = None
    alerted = bool(notify_fn(*args))
    report = getattr(_LAST_BACKUP_ALERT_REPORT, "value", None)
    _LAST_BACKUP_ALERT_REPORT.value = None
    return alerted, _format_alert_log_lines(log_prefix, report, alerted)


def _notify_bdpan_auth_expiring(
    auth_info: Dict[str, Any],
    *,
    alert_state_file: Optional[str] = None,
) -> bool:
    """当 bdpan 凭证即将过期（<5 天）时优先推送 IM 并辅以邮件预警，同一天最多一次（DRILL_MODE 严格拦截）。"""
    import json
    from lite_agent.core.constants import is_drill_mode

    if is_drill_mode():
        _LAST_BACKUP_ALERT_REPORT.value = {
            "ok": False,
            "im_ok": False,
            "im_status": "skipped_drill",
            "im_detail": "",
            "email_ok": False,
            "email_status": "skipped_drill",
            "email_detail": "",
        }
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
                _LAST_BACKUP_ALERT_REPORT.value = {
                    "ok": False,
                    "im_ok": False,
                    "im_status": "skipped_dedup",
                    "im_detail": "already alerted today",
                    "email_ok": False,
                    "email_status": "skipped_dedup",
                    "email_detail": "already alerted today",
                }
                return False
        except Exception:
            pass

    try:
        cfg = load_config() or {}
        rem = auth_info.get("remaining_days")
        rem_str = f"{rem:.1f} 天" if isinstance(rem, (int, float)) else "未知"
        title = f"[预警] bdpan 网盘凭证剩余 {rem_str}，请及时刷新授权"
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
        report = _dispatch_backup_alerts(
            title=title,
            body=body,
            color="yellow",
            dedup_key=f"bdpan_auth_expiring:{today_str}",
            cfg=cfg,
        )
        if report["ok"]:
            _write_json_atomic(
                state_path,
                {
                    "last_alert_date": today_str,
                    "status": auth_info.get("status"),
                    "remaining_days": rem,
                    "im_sent": report["im_ok"],
                    "email_sent": report["email_ok"],
                    "sent_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
            return True
        return False
    except Exception as e:
        print(f"  [backup_alert] 发送 bdpan 凭证预警失败: {e}")
        return False


def _get_bdpan_uploaded_registry_path(base_dir: Optional[str] = None) -> str:
    """定位百度网盘已上传分卷/归档去重清单路径（测试环境下跟随 _BDPAN_SYNC_LOG / _BASE_DIR 隔离）。"""
    if base_dir:
        return os.path.join(base_dir, "data", _BDPAN_UPLOADED_REGISTRY_FILENAME)
    default_log = os.path.join(PROJECT_ROOT, "data", "bdpan_sync.log")
    if _BDPAN_SYNC_LOG != default_log:
        return os.path.join(os.path.dirname(_BDPAN_SYNC_LOG), _BDPAN_UPLOADED_REGISTRY_FILENAME)
    return os.path.join(_BASE_DIR, "data", _BDPAN_UPLOADED_REGISTRY_FILENAME)


def _load_bdpan_uploaded_registry(registry_file: str) -> Dict[str, Any]:
    """读取并强校验已上传去重清单；文件不存在返回空清单，损坏或内部结构非法时 Fail-Closed 抛异常。"""
    import json
    if not registry_file or not os.path.lexists(registry_file):
        return {"schema_version": 1, "files": {}}
    try:
        with open(registry_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise RuntimeError(f"bdpan 已上传清单损坏或不可读 ({registry_file}): {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        raise RuntimeError(f"bdpan 已上传清单格式非法 ({registry_file}): 缺少有效的 files 对象")
    for k, entry in data["files"].items():
        if not isinstance(k, str) or not k or not isinstance(entry, dict):
            raise RuntimeError(f"bdpan 已上传清单条目非法 ({registry_file}): key={k!r}")
        sz = entry.get("size_bytes")
        sha = entry.get("sha256")
        if isinstance(sz, bool) or not isinstance(sz, int) or sz <= 0:
            raise RuntimeError(f"bdpan 已上传清单 size_bytes 非法 ({registry_file}): key={k!r}")
        if not isinstance(sha, str) or not sha.strip():
            raise RuntimeError(f"bdpan 已上传清单 sha256 非法 ({registry_file}): key={k!r}")
    return data


def _save_bdpan_uploaded_registry(registry_file: str, registry: Dict[str, Any]) -> None:
    payload = {
        "schema_version": 1,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "files": registry.get("files") if isinstance(registry.get("files"), dict) else {},
    }
    _write_json_atomic(registry_file, payload)


def _lookup_bdpan_uploaded_status(
    registry: Dict[str, Any],
    remote_path: str,
    local_path: str,
    *,
    file_size: Optional[int] = None,
    precomputed_sha256: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """查询本地文件在持久化去重清单中的三态结果：'matched' | 'mismatch' | 'absent'。

    当清单中已有记录但 size_bytes 或 sha256 不一致时明确返回 'mismatch'，
    下游绝不允许再走远端同名等长补登或把 already_exists 误判为成功。
    """
    files_map = registry.get("files") if isinstance(registry.get("files"), dict) else {}
    if remote_path not in files_map:
        return "absent", precomputed_sha256
    entry = files_map.get(remote_path)
    if not isinstance(entry, dict):
        return "mismatch", precomputed_sha256
    actual_size = int(file_size) if file_size is not None else os.path.getsize(local_path)
    if actual_size <= 0 or int(entry.get("size_bytes", -1)) != actual_size:
        return "mismatch", precomputed_sha256
    expected_sha = str(entry.get("sha256") or "").strip().lower()
    if not expected_sha:
        return "mismatch", precomputed_sha256
    actual_sha = (precomputed_sha256 or _sha256_file(local_path)).lower()
    if actual_sha == expected_sha:
        return "matched", actual_sha
    return "mismatch", actual_sha


def _is_file_recorded_uploaded(
    registry: Dict[str, Any],
    remote_path: str,
    local_path: str,
    *,
    file_size: Optional[int] = None,
    precomputed_sha256: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """校验本地文件是否已在持久化清单中（remote_path + size_bytes + sha256 三重一致才跳过）。"""
    status, sha = _lookup_bdpan_uploaded_status(
        registry,
        remote_path,
        local_path,
        file_size=file_size,
        precomputed_sha256=precomputed_sha256,
    )
    return status == "matched", sha


def _record_bdpan_uploaded_file(
    registry_file: str,
    registry: Dict[str, Any],
    *,
    remote_path: str,
    local_path: str,
    file_size: int,
    sha256: str,
    source: str = "upload",
) -> None:
    """单个归档/分卷成功落盘后立即原子持久化，确保中途失败后下次仅重试失败分卷。"""
    files_map = registry.setdefault("files", {})
    try:
        mtime = int(os.path.getmtime(local_path))
    except OSError:
        mtime = 0
    files_map[remote_path] = {
        "filename": os.path.basename(local_path),
        "remote_path": remote_path,
        "size_bytes": int(file_size),
        "sha256": sha256.lower(),
        "mtime": mtime,
        "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
    }
    try:
        _save_bdpan_uploaded_registry(registry_file, registry)
    except Exception as e:
        print(f"  [bdpan] warning: failed to persist upload registry: {e}")


def _prune_bdpan_uploaded_registry(
    registry_file: str,
    registry: Dict[str, Any],
    *,
    backup_dir: str,
    max_age_days: int = 180,
) -> None:
    """清理已超过保留期且本地不再存在的陈旧去重记录，避免清单无限膨胀。"""
    files_map = registry.get("files")
    if not isinstance(files_map, dict) or not files_map:
        return
    local_names = set()
    if backup_dir and os.path.isdir(backup_dir):
        for _, _, names in os.walk(backup_dir):
            local_names.update(names)
    cutoff = datetime.now() - timedelta(days=max_age_days)
    removed = False
    for key in list(files_map.keys()):
        entry = files_map.get(key)
        if not isinstance(entry, dict):
            files_map.pop(key, None)
            removed = True
            continue
        fname = str(entry.get("filename") or os.path.basename(key))
        if fname in local_names:
            continue
        up_raw = str(entry.get("uploaded_at") or "").strip()
        try:
            up_dt = datetime.strptime(up_raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            up_dt = None
        if up_dt is not None and up_dt < cutoff:
            files_map.pop(key, None)
            removed = True
    if removed:
        try:
            _save_bdpan_uploaded_registry(registry_file, registry)
        except Exception:
            pass


def _is_bdpan_error_dict(obj: Dict[str, Any]) -> bool:
    """判断 JSON 对象是否包含百度网盘/CLI 错误码或错误信息字段。"""
    return (
        ("error_code" in obj and obj.get("error_code") not in (None, 0, "0"))
        or ("errno" in obj and obj.get("errno") not in (None, 0, "0"))
        or ("code" in obj and obj.get("code") not in (None, 0, "0"))
        or bool(obj.get("error"))
        or bool(obj.get("errmsg"))
        or bool(obj.get("error_msg"))
    )


def _validate_bdpan_ls_item(item: Any, remote_subdir: str) -> Tuple[Optional[str], bool, Optional[str]]:
    """逐条强校验 bdpan ls --json 列表项：校验非错误对象、isdir 类型、非空文件名及非负整 size。

    返回 (filename_or_None, is_dir, error_msg_or_None)；任一字段无法识别即阻断整页查询。
    """
    if not isinstance(item, dict):
        return None, False, f"bdpan ls {remote_subdir} --json 列表包含非对象条目"
    if _is_bdpan_error_dict(item):
        return None, False, f"bdpan ls {remote_subdir} --json 列表包含错误条目"

    isdir_raw = item.get("isdir")
    if isinstance(isdir_raw, bool):
        is_dir = isdir_raw
    elif isinstance(isdir_raw, int) and isdir_raw in (0, 1):
        is_dir = bool(isdir_raw)
    else:
        return None, False, f"bdpan ls {remote_subdir} --json 条目缺少合法 isdir 字段"

    sf_raw = item.get("server_filename")
    path_raw = item.get("path")
    if sf_raw is not None and not isinstance(sf_raw, str):
        return None, False, f"bdpan ls {remote_subdir} --json 条目 server_filename 类型非法"
    if path_raw is not None and not isinstance(path_raw, str):
        return None, False, f"bdpan ls {remote_subdir} --json 条目 path 类型非法"

    fname = (sf_raw or "").strip()
    if not fname and path_raw:
        fname = os.path.basename(path_raw.rstrip("/")).strip()
    if not fname:
        return None, False, f"bdpan ls {remote_subdir} --json 条目缺少有效文件名"

    size_raw = item.get("size")
    if not is_dir:
        if isinstance(size_raw, bool) or not isinstance(size_raw, int) or size_raw < 0:
            return None, False, f"bdpan ls {remote_subdir} --json 文件条目 {fname} 缺少合法 size 字段"
    elif size_raw is not None:
        if isinstance(size_raw, bool) or not isinstance(size_raw, int) or size_raw < 0:
            return None, False, f"bdpan ls {remote_subdir} --json 目录条目 {fname} size 字段非法"

    return fname, is_dir, None


def _list_bdpan_remote_files(
    bdpan: str,
    remote_subdir: str,
    *,
    max_retries: int = 2,
) -> Tuple[bool, Optional[Dict[str, Dict[str, Any]]], Optional[str]]:
    """用 bdpan ls --json 分页查询远端目录完整文件列表，返回 (ok, files_map, error_msg)。

    Fail-Closed：超时、非零退出、非 JSON 输出、错误对象、畸形列表项或分页截断时一律返回 (False, None, err)，
    调用方严禁在远端目录状态未知时盲传。
    """
    import json

    result_map: Dict[str, Dict[str, Any]] = {}
    start = 0
    limit = 1000
    max_pages = 10

    for page_idx in range(max_pages):
        page_parsed = None
        page_entries: Optional[List[Tuple[str, bool, Dict[str, Any]]]] = None
        last_err = ""
        for attempt in range(max(0, int(max_retries)) + 1):
            try:
                res = subprocess.run(
                    [bdpan, "ls", remote_subdir, "--json", "--start", str(start), "--limit", str(limit)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except subprocess.TimeoutExpired:
                last_err = f"bdpan ls {remote_subdir} 超时 (30s)"
            except Exception as e:
                last_err = f"bdpan ls {remote_subdir} 异常: {e}"
            else:
                if res.returncode != 0:
                    err = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()[:200]
                    last_err = f"bdpan ls {remote_subdir} 失败: {err}"
                else:
                    raw = (res.stdout or "").strip()
                    if not raw:
                        last_err = f"bdpan ls {remote_subdir} --json 返回空输出"
                    else:
                        try:
                            parsed = json.loads(raw)
                        except Exception as je:
                            last_err = f"bdpan ls {remote_subdir} --json 输出非合法 JSON: {je}"
                        else:
                            if parsed is None:
                                if raw == "null":
                                    page_parsed = []
                                else:
                                    last_err = f"bdpan ls {remote_subdir} --json 返回非预期空对象"
                            elif isinstance(parsed, dict):
                                if _is_bdpan_error_dict(parsed):
                                    last_err = f"bdpan ls {remote_subdir} --json 返回错误对象: {raw[:200]}"
                                elif "files" in parsed and isinstance(parsed["files"], list):
                                    page_parsed = parsed["files"]
                                elif "list" in parsed and isinstance(parsed["list"], list):
                                    page_parsed = parsed["list"]
                                else:
                                    last_err = f"bdpan ls {remote_subdir} --json 对象缺少合法的 files/list 数组字段"
                            elif isinstance(parsed, list):
                                page_parsed = parsed
                            else:
                                last_err = f"bdpan ls {remote_subdir} --json 根节点类型非法"

                            if page_parsed is not None:
                                validated: List[Tuple[str, bool, Dict[str, Any]]] = []
                                for it in page_parsed:
                                    fname, is_dir, item_err = _validate_bdpan_ls_item(it, remote_subdir)
                                    if item_err is not None or fname is None:
                                        last_err = item_err or f"bdpan ls {remote_subdir} --json 列表项非法"
                                        validated = []
                                        page_parsed = None
                                        break
                                    validated.append((fname, is_dir, it))
                                if page_parsed is not None:
                                    page_entries = validated
            if page_parsed is not None and page_entries is not None:
                break
            if attempt < max_retries:
                wait_sec = _compute_retry_backoff(attempt, last_err)
                time.sleep(wait_sec)

        if page_parsed is None or page_entries is None:
            return False, None, last_err or f"bdpan ls {remote_subdir} 失败"

        for fname, is_dir, item in page_entries:
            if not is_dir:
                result_map[fname] = item

        if len(page_parsed) < limit:
            return True, result_map, None
        start += len(page_parsed)
        if page_idx == max_pages - 1:
            return False, None, f"bdpan ls {remote_subdir} 超过最大分页上限 ({max_pages * limit})，目录清单不完整"

    return True, result_map, None


def _prune_remote_hedgedoc_backups(
    bdpan: str,
    *,
    state_file: str,
    registry_file: Optional[str] = None,
    registry: Optional[Dict[str, Any]] = None,
    retention_days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """按 3 个月（默认 90 天）及完整恢复链策略清理网盘 lite-agent/hedgedoc 过期备份。

    安全红线：
    - DRILL_MODE 或 HEDGEDOC_REMOTE_PRUNE_ENABLED=0 严格跳过；
    - 仅处理标准命名的 hedgedoc_db_* / hedgedoc_uploads_* / hedgedoc_uploads_diff_*，绝不误删手工 hedgedoc_full_*；
    - 至少保留最近 3 套完整 uploads 恢复链 + 当前活跃基线/pending 链 + 最近 7 份数据库备份；
    - 整链内只要任一增量仍在 90 天保留期内，整条链（含其更早的全量基线）全部保留。
    """
    from lite_agent.core.constants import is_drill_mode

    if is_drill_mode() or os.environ.get("HEDGEDOC_REMOTE_PRUNE_ENABLED", "1") == "0":
        return {"skipped": True, "deleted": []}

    remote_subdir = "lite-agent/hedgedoc"
    ok_ls, remote_files, ls_err = _list_bdpan_remote_files(bdpan, remote_subdir)
    if not ok_ls or remote_files is None:
        return {"skipped": True, "deleted": [], "error": ls_err}

    now_dt = now or datetime.now()
    days = int(retention_days) if retention_days is not None else _get_hedgedoc_remote_retention_days()
    cutoff = now_dt - timedelta(days=days)

    try:
        state = _load_hedgedoc_uploads_state(state_file)
    except Exception as e:
        print(f"  [bdpan] 状态文件损坏或不可读，中止远端清理以防误删活跃链: {e}")
        return {"skipped": True, "deleted": [], "error": str(e)}
    protected_names = set()
    active_base = str(state.get("baseline_batch_id") or "").strip()
    pending = state.get("pending")
    if isinstance(pending, dict):
        protected_names.update(str(n) for n in (pending.get("archive_names") or []) if n)
    for c in _normalize_hedgedoc_uploads_chains(state):
        if c["baseline_batch_id"] == active_base:
            protected_names.update(str(n) for n in (c.get("full_archives") or []) if n)
            for d in (c.get("diffs") or []):
                protected_names.update(str(n) for n in (d.get("archive_names") or []) if n)

    db_entries: List[Tuple[datetime, str]] = []
    full_groups: Dict[str, List[str]] = {}
    diff_groups: Dict[str, List[str]] = {}

    for fname in sorted(remote_files.keys()):
        db_bid = _parse_hedgedoc_db_archive_name(fname)
        if db_bid:
            ts = _parse_batch_timestamp(db_bid)
            if ts is not None:
                db_entries.append((ts, fname))
            continue
        parsed = _parse_hedgedoc_uploads_archive_name(fname)
        if parsed:
            kind, bid, _ = parsed
            if kind == "full":
                full_groups.setdefault(bid, []).append(fname)
            else:
                diff_groups.setdefault(bid, []).append(fname)

    to_delete: List[str] = []

    # 1. DB 备份：保留最近 _HEDGEDOC_REMOTE_MIN_KEEP_DB 份以及 cutoff 之后的全部备份
    db_entries.sort(key=lambda x: x[0])
    keep_db_tail = set(fn for _, fn in db_entries[-_HEDGEDOC_REMOTE_MIN_KEEP_DB:])
    for ts, fname in db_entries:
        if fname in keep_db_tail or fname in protected_names:
            continue
        if ts < cutoff:
            to_delete.append(fname)

    # 2. Uploads 恢复链：三态判定（complete / ambiguous / broken）
    #    - complete：可计入最近 3 套保留名额并替代更老基线；
    #    - ambiguous（未登记多卷末卷恰好等于分卷大小）：不计入替代名额，且在无 >=3 套更新 complete 链前绝不误删；
    #    - broken（缺中间卷/0字节/本地权威 chains 缺件）：不计入保留名额，超过 90 天且不受保护时可清理。
    chunk_limit = _get_bdpan_chunk_size_bytes()
    committed_chains_by_base = {c["baseline_batch_id"]: c for c in _normalize_hedgedoc_uploads_chains(state)}
    pending_batch_id = str((pending or {}).get("batch_id") or "").strip() if isinstance(pending, dict) else ""

    def _classify_remote_group(
        fnames: List[str],
        *,
        expected_names: Optional[List[str]] = None,
    ) -> str:
        if not fnames:
            return "broken"
        if expected_names:
            if not all(n in remote_files for n in expected_names):
                return "broken"
        singles: List[str] = []
        parts_map: Dict[int, str] = {}
        for fn in fnames:
            item = remote_files.get(fn)
            try:
                sz = int((item or {}).get("size", 0))
            except (TypeError, ValueError):
                sz = 0
            if sz <= 0:
                return "broken"
            parsed_fn = _parse_hedgedoc_uploads_archive_name(fn)
            if not parsed_fn:
                return "broken"
            _, _, pnum = parsed_fn
            if pnum is None:
                singles.append(fn)
            else:
                parts_map[pnum] = fn
        if singles:
            return "complete"
        if not parts_map:
            return "broken"
        max_part = max(parts_map.keys())
        if any(idx not in parts_map for idx in range(1, max_part + 1)):
            return "broken"
        if expected_names:
            return "complete"
        try:
            first_size = int((remote_files.get(parts_map[1]) or {}).get("size", 0))
            last_size = int((remote_files.get(parts_map[max_part]) or {}).get("size", 0))
        except (TypeError, ValueError):
            return "broken"
        if max_part == 1:
            # 规则 1：未经本地权威 chains 清单确认的孤立首卷（part_001）绝不计为完整链，防止挤掉有效历史基线
            return "ambiguous"
        # 多卷历史归档以自身 part_001 尺寸为基准（兼容历史分卷阈值变更）：末卷严格小于首卷可确认为完整，否则标为存疑
        if last_size < first_size:
            return "complete"
        return "ambiguous"

    full_ids = sorted(full_groups.keys())
    full_status_map: Dict[str, str] = {}
    for fid in full_ids:
        if fid == pending_batch_id:
            full_status_map[fid] = "pending"
            continue
        known_chain = committed_chains_by_base.get(fid)
        expected_full = [str(n) for n in (known_chain.get("full_archives") or []) if n] if known_chain else None
        full_status_map[fid] = _classify_remote_group(full_groups[fid], expected_names=expected_full)

    # 先按本地权威 chains 映射 diff 归属，再对历史 diff 归属到最近一条非残缺（complete/ambiguous）的 full 基线
    authoritative_diff_owner: Dict[str, str] = {}
    for b_id, chain_obj in committed_chains_by_base.items():
        for d in (chain_obj.get("diffs") or []):
            d_id = str(d.get("batch_id") or "").strip()
            if d_id:
                authoritative_diff_owner[d_id] = b_id

    eligible_full_ids = [fid for fid in full_ids if full_status_map.get(fid) in ("complete", "ambiguous")]
    chain_members: Dict[str, List[Tuple[datetime, str]]] = {}
    chain_diff_ids: Dict[str, List[str]] = {}
    orphan_diffs: List[Tuple[datetime, str]] = []

    for fid in full_ids:
        f_ts = _parse_batch_timestamp(fid)
        if f_ts is None:
            continue
        chain_members[fid] = [(f_ts, fn) for fn in full_groups[fid]]
        chain_diff_ids[fid] = []

    for did, dfnames in sorted(diff_groups.items()):
        d_ts = _parse_batch_timestamp(did)
        if d_ts is None:
            continue
        owner = authoritative_diff_owner.get(did)
        if owner not in chain_members:
            owner = None
            for fid in eligible_full_ids:
                if fid <= did:
                    owner = fid
                else:
                    break
        if owner is not None and owner in chain_members:
            chain_diff_ids[owner].append(did)
            for fn in dfnames:
                chain_members[owner].append((d_ts, fn))
        else:
            for fn in dfnames:
                orphan_diffs.append((d_ts, fn))

    def _classify_remote_chain(fid: str) -> str:
        st = full_status_map.get(fid, "broken")
        if st in ("broken", "pending"):
            return st
        known_chain = committed_chains_by_base.get(fid)
        expected_diffs_by_id: Dict[str, List[str]] = {}
        if known_chain:
            for d in (known_chain.get("diffs") or []):
                d_id = str(d.get("batch_id") or "").strip()
                d_names = [str(n) for n in (d.get("archive_names") or []) if n]
                if d_id and d_names:
                    expected_diffs_by_id[d_id] = d_names
                    if not all(n in remote_files for n in d_names):
                        return "broken"
        for did in chain_diff_ids.get(fid, []):
            d_st = _classify_remote_group(diff_groups.get(did, []), expected_names=expected_diffs_by_id.get(did))
            if d_st == "broken":
                return "broken"
            if d_st == "ambiguous" and st == "complete":
                st = "ambiguous"
        return st

    ordered_chain_ids = sorted(chain_members.keys())
    chain_status_map = {fid: _classify_remote_chain(fid) for fid in ordered_chain_ids}
    complete_chain_ids = [fid for fid in ordered_chain_ids if chain_status_map[fid] == "complete"]
    keep_tail_chains = set(complete_chain_ids[-_HEDGEDOC_REMOTE_MIN_KEEP_CHAINS:])
    for fid in ordered_chain_ids:
        members = chain_members[fid]
        member_names = [fn for _, fn in members]
        latest_ts = max(ts for ts, _ in members)
        c_status = chain_status_map[fid]
        newer_complete_count = sum(1 for cid in complete_chain_ids if cid > fid)
        if (
            fid in keep_tail_chains
            or fid == active_base
            or c_status == "pending"
            or latest_ts >= cutoff
            or (set(member_names) & protected_names)
            or (c_status == "ambiguous" and newer_complete_count < _HEDGEDOC_REMOTE_MIN_KEEP_CHAINS)
        ):
            continue
        to_delete.extend(member_names)

    for d_ts, fn in orphan_diffs:
        if fn not in protected_names and d_ts < cutoff:
            to_delete.append(fn)

    deleted: List[str] = []
    registry_dirty = False
    chunk_size = 20

    def _mark_deleted(fname: str) -> None:
        nonlocal registry_dirty
        remote_path = f"{remote_subdir}/{fname}"
        deleted.append(fname)
        if isinstance(registry, dict) and isinstance(registry.get("files"), dict):
            if remote_path in registry["files"]:
                registry["files"].pop(remote_path, None)
                registry_dirty = True

    for idx in range(0, len(to_delete), chunk_size):
        batch = to_delete[idx:idx + chunk_size]
        remote_paths = [f"{remote_subdir}/{fname}" for fname in batch]
        batch_ok = False
        try:
            rm_res = subprocess.run(
                [bdpan, "rm", "-f", *remote_paths],
                capture_output=True,
                text=True,
                timeout=90,
            )
            if rm_res.returncode == 0:
                batch_ok = True
                for fname in batch:
                    _mark_deleted(fname)
                print(f"  [bdpan] 批量清理远端过期 HedgeDoc 备份 {len(batch)} 个")
        except Exception as e:
            print(f"  [bdpan] 批量清理远端备份异常，回退逐个清理: {e}")

        if not batch_ok:
            for fname in batch:
                remote_path = f"{remote_subdir}/{fname}"
                try:
                    rm_res = subprocess.run(
                        [bdpan, "rm", "-f", remote_path],
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if rm_res.returncode == 0:
                        _mark_deleted(fname)
                        print(f"  [bdpan] 清理远端过期 HedgeDoc 备份: {remote_path}")
                    else:
                        err = (rm_res.stderr or rm_res.stdout or f"exit {rm_res.returncode}").strip()[:150]
                        print(f"  [bdpan] 清理远端备份失败 ({remote_path}): {err}")
                except Exception as e:
                    print(f"  [bdpan] 清理远端备份异常 ({remote_path}): {e}")

    if registry_dirty and registry_file and isinstance(registry, dict):
        try:
            _save_bdpan_uploaded_registry(registry_file, registry)
        except Exception:
            pass

    return {"skipped": False, "deleted": deleted}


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
    """用 bdpan CLI 按分类上传备份归档/分卷到百度网盘，已上传分卷永久跳过，仅重试失败分卷。"""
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

    # 加载持久化已上传分卷/归档去重清单（清单损坏时 Fail-Closed 中止同步，绝不退化为空清单）
    registry_file = _get_bdpan_uploaded_registry_path()
    try:
        uploaded_registry = _load_bdpan_uploaded_registry(registry_file)
    except Exception as e:
        err_detail = f"已上传去重清单损坏或不可读，中止同步: {e}"
        try:
            os.makedirs(os.path.dirname(_BDPAN_SYNC_LOG), exist_ok=True)
            with open(_BDPAN_SYNC_LOG, "a", encoding="utf-8") as lf:
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                lf.write(f"[{ts}] FAILED: {err_detail}\n")
        except Exception:
            pass
        return False, err_detail
    remote_files_cache: Dict[str, Tuple[bool, Optional[Dict[str, Dict[str, Any]]], Optional[str]]] = {}

    # 按需建目录：仅对存在未登记待上传文件的远端目录探测并补建，避免无谓 API 调用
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

    def _append_sync_log(line: str) -> None:
        try:
            os.makedirs(os.path.dirname(_BDPAN_SYNC_LOG), exist_ok=True)
            with open(_BDPAN_SYNC_LOG, "a", encoding="utf-8") as lf:
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                lf.write(f"[{ts}] {line}\n")
        except Exception:
            pass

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

        # 去重第 1 关：本地持久化清单（remote_path + size_bytes + sha256 三重校验，永久跳过已传分卷）
        registry_status, cached_sha = _lookup_bdpan_uploaded_status(
            uploaded_registry,
            remote_path,
            fpath,
            file_size=file_size,
        )
        if registry_status == "matched":
            skipped.append(fname)
            succeeded_names.add(fname)
            print(f"  [bdpan] 跳过已上传: {fname} -> {remote_subdir}/")
            return
        if registry_status == "mismatch":
            err_msg = "本地文件大小或 SHA-256 与已上传清单不一致，拒绝跳过、补登或覆盖远端归档"
            failed.append((fname, err_msg))
            print(f"  [bdpan] 校验失败 ({fname}): {err_msg}")
            return

        # 去重第 2 关：仅对清单中从未登记（absent）的文件执行远端精准存在性核验
        #   - 远端目录查询失败（超时/504/非JSON/截断）-> Fail-Closed 禁止盲传；
        #   - 远端同名且大小一致 -> 计算本地 SHA-256 补登并跳过；
        #   - 远端已存在同名但大小不一致 -> Fail-Closed 拒绝上传（防 bdpan 自动重命名成 xxx(1) 并错误登记原名成功）。
        if registry_status == "absent":
            if remote_subdir not in remote_files_cache:
                remote_files_cache[remote_subdir] = _list_bdpan_remote_files(bdpan, remote_subdir)
            ok_ls, remote_dir_map, ls_err = remote_files_cache[remote_subdir]
            if not ok_ls or remote_dir_map is None:
                err_msg = f"远端目录查询失败，禁止盲传 ({ls_err or 'unknown error'})"
                failed.append((fname, err_msg))
                print(f"  [bdpan] 中止上传 ({fname}): {err_msg}")
                return
            if fname in remote_dir_map:
                remote_item = remote_dir_map[fname]
                try:
                    remote_size = int(remote_item.get("size", -1))
                except (TypeError, ValueError):
                    remote_size = -1
                if remote_size == file_size:
                    file_sha = cached_sha or _sha256_file(fpath)
                    _record_bdpan_uploaded_file(
                        registry_file,
                        uploaded_registry,
                        remote_path=remote_path,
                        local_path=fpath,
                        file_size=file_size,
                        sha256=file_sha,
                        source="remote_exists",
                    )
                    skipped.append(fname)
                    succeeded_names.add(fname)
                    print(f"  [bdpan] 远端已存在且大小一致，补登清单并跳过: {fname} -> {remote_subdir}/")
                    return
                err_msg = f"远端已存在同名文件但大小不一致 (remote={remote_size}, local={file_size})，拒绝自动重命名上传或覆盖"
                failed.append((fname, err_msg))
                print(f"  [bdpan] 远端冲突 ({fname}): {err_msg}")
                return

        # 未分卷的超巨型遗留文件只尝试 1 次，避免反复重传打爆带宽；常规/分卷文件默认最多重试 2 次，
        # 上传阶段命中 504/-9999 瞬时网关错误（排除 context deadline exceeded）时允许按 60s -> 180s -> 300s 重试最多 3 次
        allow_retry = file_size <= large_file_limit
        max_loop_attempts = 4 if allow_retry else 1
        file_uploaded = False
        last_err = ""
        upload_source = "upload"
        for attempt in range(max_loop_attempts):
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
                    upload_source = "upload"
                    break
                else:
                    err = result.stderr or result.stdout or f"exit code {result.returncode}"
                    if registry_status == "absent" and _is_remote_file_already_exists_error(err):
                        skipped.append(fname)
                        succeeded_names.add(fname)
                        file_uploaded = True
                        upload_source = "already_exists"
                        break
                    last_err = err.strip()[:200]
            except subprocess.TimeoutExpired:
                last_err = "上传超时 (3600s)"
            except Exception as e:
                last_err = str(e)

            effective_max_retries = 0 if not allow_retry else (
                3 if _is_bdpan_transient_gateway_error(last_err) else 2
            )
            print(f"  [bdpan] 上传 {fname} 失败 (尝试 {attempt + 1}/{effective_max_retries + 1}): {last_err}")
            _append_sync_log(f"RETRY_FAIL: {fname} (attempt {attempt + 1}/{effective_max_retries + 1}): {last_err}")

            if attempt >= effective_max_retries:
                break

            wait_sec = _compute_retry_backoff(attempt, last_err, for_upload=True)
            print(f"  [bdpan] {fname} 退避等待 {wait_sec:.0f}s 后重试...")
            time.sleep(wait_sec)
            # 重试前重新查询远端目录：若前次超时/504 实际已入盘且等长，直接确认成功避免重复上传；若查询失败或大小冲突则中止盲传
            ok_recheck, fresh_map, recheck_err = _list_bdpan_remote_files(bdpan, remote_subdir, max_retries=0)
            if not ok_recheck or fresh_map is None:
                last_err = f"重试前远端目录查询失败，禁止盲传 ({recheck_err or 'unknown error'})"
                print(f"  [bdpan] 中止重试 ({fname}): {last_err}")
                _append_sync_log(f"RETRY_ABORT: {fname}: {last_err}")
                break
            remote_files_cache[remote_subdir] = (True, fresh_map, None)
            if fname in fresh_map:
                try:
                    fresh_size = int(fresh_map[fname].get("size", -1))
                except (TypeError, ValueError):
                    fresh_size = -1
                if fresh_size == file_size:
                    uploads.append(f"{remote_subdir}/{fname}")
                    succeeded_names.add(fname)
                    file_uploaded = True
                    upload_source = "remote_confirmed_after_retry"
                    print(f"  [bdpan] 重试前复核确认 {fname} 已入盘且大小一致，跳过重复上传")
                    break
                last_err = f"重试前发现远端已存在同名文件但大小不一致 (remote={fresh_size}, local={file_size})，拒绝重试"
                print(f"  [bdpan] 中止重试 ({fname}): {last_err}")
                _append_sync_log(f"RETRY_ABORT: {fname}: {last_err}")
                break

        if file_uploaded:
            file_sha = cached_sha or _sha256_file(fpath)
            _record_bdpan_uploaded_file(
                registry_file,
                uploaded_registry,
                remote_path=remote_path,
                local_path=fpath,
                file_size=file_size,
                sha256=file_sha,
                source=upload_source,
            )
            if delay_after and _BDPAN_INTER_FILE_DELAY_SEC > 0:
                time.sleep(_BDPAN_INTER_FILE_DELAY_SEC)
        else:
            failed.append((fname, last_err))

    # 1. 先上传全部业务归档、分卷与加密配置包
    for idx, (fpath, relative_name) in enumerate(non_manifest_files):
        _upload_one(fpath, relative_name, delay_after=(idx < total_non_manifest - 1))

    # 2. 若存在 hedgedoc_uploads pending，必须全部分卷均已成功落盘且状态提交无异常，否则阻断 manifest 发布与远端清理
    state_file = _get_hedgedoc_uploads_state_path()
    try:
        hd_state = _load_hedgedoc_uploads_state(state_file)
        if "pending" in hd_state:
            hd_pending = hd_state.get("pending")
            if not isinstance(hd_pending, dict):
                raise RuntimeError("pending 字段结构非法（非对象）")
            pending_archives = [str(n) for n in (hd_pending.get("archive_names") or []) if n]
            missing_pending = [n for n in pending_archives if n not in succeeded_names]
            if missing_pending:
                failed_names = {n for n, _ in failed}
                unaccounted = [n for n in missing_pending if n not in failed_names]
                if unaccounted:
                    failed.append(
                        (
                            "hedgedoc_uploads_pending",
                            f"pending 归档缺失或未完成上传，阻断发布: {', '.join(unaccounted)}",
                        )
                    )
                print(f"  [hedgedoc] pending 归档不完整，暂不提交基线: {', '.join(missing_pending)}")
            else:
                committed = _commit_hedgedoc_uploads_state(
                    state_file,
                    uploaded_or_skipped_names=succeeded_names,
                    backup_dir=backup_dir,
                )
                if committed:
                    print("  [hedgedoc] uploads 差异同步基线与恢复链已确认提交")
                else:
                    failed.append(("hedgedoc_uploads_state", "uploads 状态提交未完成 (返回 False)"))
    except Exception as e:
        failed.append(("hedgedoc_uploads_state", f"uploads 状态提交异常: {e}"))
        print(f"  [hedgedoc] uploads 状态提交异常: {e}")

    # 3. 仅当全部归档上传成功且状态提交无异常时，最后发布 manifest 清单（原子整批发布）
    if not failed:
        for idx, (fpath, relative_name) in enumerate(manifest_files):
            _upload_one(fpath, relative_name, delay_after=(idx < len(manifest_files) - 1))
    elif manifest_files:
        print("  [bdpan] 存在归档上传失败或状态未提交，暂缓发布 manifest 清单以防止远端出现半批状态")

    # 4. 整批同步（含 manifest 与状态提交）零失败后，才执行网盘 3 个月过期清理（fail-soft）与去重清单裁剪
    if not failed:
        try:
            _prune_remote_hedgedoc_backups(
                bdpan,
                state_file=state_file,
                registry_file=registry_file,
                registry=uploaded_registry,
            )
        except Exception as e:
            print(f"  [bdpan] 远端 HedgeDoc 过期清理异常（忽略不影响本次同步）: {e}")
        _prune_bdpan_uploaded_registry(registry_file, uploaded_registry, backup_dir=backup_dir)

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
    """备份云同步失败时优先推送 IM 告警并保留高优邮件副通道（DRILL_MODE 下严格拦截）。"""
    from lite_agent.core.constants import is_drill_mode
    if is_drill_mode():
        _LAST_BACKUP_ALERT_REPORT.value = {
            "ok": False,
            "im_ok": False,
            "im_status": "skipped_drill",
            "im_detail": "",
            "email_ok": False,
            "email_status": "skipped_drill",
            "email_detail": "",
        }
        return False
    try:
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
        report = _dispatch_backup_alerts(
            title=f"[高优告警] 异地备份上传失败 ({batch_id})",
            body=body,
            color="red",
            dedup_key=f"backup_upload_fail:{batch_id}",
            cfg=cfg,
        )
        return bool(report["ok"])
    except Exception as e:
        print(f"  [backup_alert] 发送高优告警失败: {e}")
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
    _run_notify_with_log,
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
        _, auth_log_lines = _run_notify_with_log(
            _notify_bdpan_auth_expiring, auth_info, log_prefix="AUTH_ALERT"
        )
        for line in auth_log_lines:
            write_log(line)

    if auth_info.get("status") == "expired":
        err_msg = "bdpan 凭证失效: " + str(auth_info.get("message"))
        write_log("FAILED: " + err_msg)
        update_status(False, err_msg)
        _, alert_log_lines = _run_notify_with_log(
            _notify_backup_upload_failure, batch_id, err_msg, log_prefix="ALERT"
        )
        for line in alert_log_lines:
            write_log(line)
    else:
        success, detail = _bdpan_sync_dir(backup_dir)
        write_log(("SUCCESS" if success else "FAILED") + ": " + detail)
        update_status(success, detail)
        if not success:
            _, alert_log_lines = _run_notify_with_log(
                _notify_backup_upload_failure, batch_id, detail, log_prefix="ALERT"
            )
            for line in alert_log_lines:
                write_log(line)
except Exception as e:
    write_log("ERROR: " + str(e))
    update_status(False, str(e))
    _, alert_log_lines = _run_notify_with_log(
        _notify_backup_upload_failure, batch_id, str(e), log_prefix="ALERT"
    )
    for line in alert_log_lines:
        write_log(line)
finally:
    _self_path = globals().get("__file__")
    if _self_path and os.path.basename(_self_path).startswith("bdpan_async_") and _self_path.endswith("_upload.py"):
        try:
            if os.path.isfile(_self_path):
                os.remove(_self_path)
        except Exception:
            pass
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
        "hedgedoc_config": "Missing",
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
        "config": {
            "status": "Missing",
            "last_ok_time": (prev_hedgedoc_status.get("config") or {}).get("last_ok_time"),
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
                tree_dir = None
                try:
                    tree_dir = tempfile.mkdtemp(prefix="backup_meili_")
                    _safe_symlink(meili_dump, os.path.join(tree_dir, os.path.basename(meili_dump)))
                    subprocess.run(
                        ["zip", "-r", meili_zip, "."],
                        cwd=tree_dir, check=True, capture_output=True, timeout=300
                    )
                finally:
                    if tree_dir:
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

    # E. HedgeDoc（数据库每日全量；uploads 每月 1 日全量基线 + 其余日期每日增量 + 恢复链保护）
    hedgedoc_uploads_should_prune = False
    hedgedoc_files = []
    hedgedoc_config_included: List[str] = []
    try:
        hedgedoc_files = _backup_hedgedoc(include_uploads=True)
        db_dump = None
        uploads_tar = None
        uploads_diff_tar = None
        uploads_meta_file = None
        uploads_unchanged = False
        uploads_delete_only = False
        uploads_pending_retry = False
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
            elif basename == _HEDGEDOC_UPLOADS_DELETE_ONLY_MARKER and os.path.isfile(hf):
                uploads_delete_only = True
            elif basename == _HEDGEDOC_UPLOADS_PENDING_RETRY_MARKER and os.path.isfile(hf):
                uploads_pending_retry = True

        # E1. hedgedoc_db_{timestamp}.zip：仅打包 db_dump，严禁将 docker-compose.yml 打入明文 zip
        if db_dump:
            zip_path = os.path.join(backup_dir, f"hedgedoc_db_{timestamp}.zip")
            tree_dir = None
            try:
                tree_dir = tempfile.mkdtemp(prefix="backup_hd_db_")
                _safe_symlink(db_dump, os.path.join(tree_dir, "hedgedoc_db.sql"))
                subprocess.run(["zip", "-r", zip_path, "."], cwd=tree_dir, check=True, capture_output=True, timeout=300)
                if not (os.path.isfile(zip_path) and os.path.getsize(zip_path) > 0):
                    raise RuntimeError("generated hedgedoc_db zip is empty")
                size_mb = os.path.getsize(zip_path) / (1024 * 1024)
                total_size_mb += size_mb
                backup_files.append((zip_path, "hedgedoc_db"))
                checklist["hedgedoc_db"] = "OK"
                hedgedoc_status["db"] = {"status": "OK", "last_ok_time": now_str}
                pending_prunes.append((("hedgedoc_db_",), {os.path.basename(zip_path)}))
            except Exception as e:
                if os.path.exists(zip_path):
                    try:
                        os.remove(zip_path)
                    except Exception:
                        pass
                checklist["hedgedoc_db"] = "Failed"
                hedgedoc_status["db"]["status"] = "Failed"
                print(f"  [hedgedoc_db] zip failed: {e}")
            finally:
                if tree_dir:
                    shutil.rmtree(tree_dir, ignore_errors=True)
        else:
            checklist["hedgedoc_db"] = "Failed (db dump missing)"
            hedgedoc_status["db"]["status"] = "Failed (db dump missing)"

        # E2. hedgedoc_uploads：每月 1 日全量基线 + 每日增量（含仅删除清单）+ 400MB 自动分卷 + 恢复链保护
        uploads_meta: Dict[str, Any] = {}
        if uploads_meta_file:
            try:
                with open(uploads_meta_file, "r", encoding="utf-8") as mf:
                    loaded_meta = json.load(mf)
                if isinstance(loaded_meta, dict):
                    uploads_meta = loaded_meta
            except Exception:
                uploads_meta = {}

        if uploads_pending_retry:
            checklist["hedgedoc_uploads"] = "Skipped (pending full upload retry)"
            hedgedoc_status["uploads"]["status"] = "Skipped (pending full upload retry)"
            hedgedoc_status["uploads"]["mode"] = "pending_retry"
            hedgedoc_status["uploads"]["pending_batch_id"] = uploads_meta.get("pending_batch_id")
            hedgedoc_uploads_should_prune = True
        elif uploads_unchanged:
            checklist["hedgedoc_uploads"] = "Skipped (no changes)"
            hedgedoc_status["uploads"]["status"] = "Skipped (no changes)"
            hedgedoc_status["uploads"]["mode"] = "unchanged"
            hedgedoc_status["uploads"]["changed_count"] = 0
            hedgedoc_status["uploads"]["deleted_count"] = 0
            try:
                _clear_hedgedoc_uploads_pending(_get_hedgedoc_uploads_state_path(base_dir), modes=("diff",))
            except Exception:
                pass
            hedgedoc_uploads_should_prune = True
        elif uploads_diff_tar or uploads_tar or uploads_delete_only:
            is_diff_mode = bool(uploads_diff_tar or uploads_delete_only)
            src_tar = uploads_diff_tar if uploads_diff_tar else (uploads_tar if uploads_tar else None)
            tar_arcname = "hedgedoc_uploads_diff.tar.gz" if is_diff_mode else "hedgedoc_uploads.tar.gz"
            zip_name = (
                f"hedgedoc_uploads_diff_{timestamp}.zip"
                if is_diff_mode
                else f"hedgedoc_uploads_{timestamp}.zip"
            )
            zip_path = os.path.join(backup_dir, zip_name)
            tree_dir = None
            try:
                tree_dir = tempfile.mkdtemp(prefix="backup_hd_uploads_")
                if src_tar:
                    _safe_symlink(src_tar, os.path.join(tree_dir, tar_arcname))
                resolved_baseline = (
                    uploads_meta.get("baseline_batch_id")
                    if is_diff_mode
                    else timestamp
                )
                diff_manifest = {
                    "schema_version": 2,
                    "batch_id": timestamp,
                    "mode": "diff" if is_diff_mode else "full",
                    "baseline_batch_id": resolved_baseline,
                    "parent_batch_id": uploads_meta.get("parent_batch_id") if is_diff_mode else None,
                    "has_tar": bool(src_tar),
                    "tar_layout": uploads_meta.get("tar_layout", "relative"),
                    "changed_count": int(uploads_meta.get("changed_count") or 0),
                    "deleted_count": len(uploads_meta.get("deleted_files") or []),
                    "deleted_files": list(uploads_meta.get("deleted_files") or []),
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
                    "baseline_batch_id": resolved_baseline,
                    "changed_count": int(uploads_meta.get("changed_count") or 0),
                    "deleted_count": len(uploads_meta.get("deleted_files") or []),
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
                        baseline_batch_id=resolved_baseline,
                        parent_batch_id=uploads_meta.get("parent_batch_id") if is_diff_mode else None,
                    )
                # 严禁使用 naive 前缀清理！统一交由恢复链清理器按完整恢复链单位保护与淘汰
                hedgedoc_uploads_should_prune = True
            except Exception as e:
                if os.path.exists(zip_path):
                    try:
                        os.remove(zip_path)
                    except Exception:
                        pass
                checklist["hedgedoc_uploads"] = "Failed"
                hedgedoc_status["uploads"]["status"] = "Failed"
                print(f"  [hedgedoc_uploads] zip failed: {e}")
            finally:
                if tree_dir:
                    shutil.rmtree(tree_dir, ignore_errors=True)
        else:
            checklist["hedgedoc_uploads"] = "Failed (uploads missing)"
            hedgedoc_status["uploads"]["status"] = "Failed (uploads missing)"

        # E3. hedgedoc_config：从 root 只读目录核验加密配置包（docker-compose.yml + .env），
        # 并由 liteagent 只读复制密文至 backup_dir 参与 manifest 与异地同步（缺项单独报降级）
        hedgedoc_config_included: List[str] = []
        root_hd_cfg_dir = _get_hedgedoc_config_backup_dir()
        hd_cfg_res = _verify_hedgedoc_root_config_backup(root_hd_cfg_dir)
        if hd_cfg_res.get("ok"):
            hd_cfg_src = hd_cfg_res["archive_path"]
            hd_cfg_expected_sha = str(hd_cfg_res.get("archive_sha256") or "").strip().lower()
            hd_cfg_stage_path = os.path.join(backup_dir, os.path.basename(hd_cfg_src))
            try:
                if os.path.abspath(hd_cfg_src) != os.path.abspath(hd_cfg_stage_path):
                    tmp_fd, tmp_stage_path = tempfile.mkstemp(
                        prefix=".hd_cfg_stage_", suffix=".tmp", dir=backup_dir
                    )
                    try:
                        with os.fdopen(tmp_fd, "wb") as dst_f, open(hd_cfg_src, "rb") as src_f:
                            shutil.copyfileobj(src_f, dst_f, length=1048576)
                            dst_f.flush()
                            os.fsync(dst_f.fileno())
                        os.chmod(tmp_stage_path, 0o600)
                        os.replace(tmp_stage_path, hd_cfg_stage_path)
                    except Exception:
                        if os.path.exists(tmp_stage_path):
                            try:
                                os.remove(tmp_stage_path)
                            except Exception:
                                pass
                        raise
                staged_sha = _sha256_file(hd_cfg_stage_path).lower()
                if not hd_cfg_expected_sha or staged_sha != hd_cfg_expected_sha:
                    try:
                        os.remove(hd_cfg_stage_path)
                    except Exception:
                        pass
                    raise RuntimeError("staged hedgedoc_config sha256 mismatch after copy")
                hedgedoc_config_included = list(hd_cfg_res.get("included") or [])
                total_size_mb += os.path.getsize(hd_cfg_stage_path) / (1024 * 1024)
                backup_files.append((hd_cfg_stage_path, "hedgedoc_config"))
                pending_prunes.append((("hedgedoc_config_enc_",), {os.path.basename(hd_cfg_stage_path)}))
                checklist["hedgedoc_config"] = "OK"
                hedgedoc_status["config"] = {
                    "status": "OK",
                    "last_ok_time": now_str,
                    "archive": os.path.basename(hd_cfg_stage_path),
                    "included": hedgedoc_config_included,
                }
            except Exception as copy_err:
                hd_cfg_reason = f"stage copy failed: {copy_err}"
                checklist["hedgedoc_config"] = f"Failed ({hd_cfg_reason})"
                hedgedoc_status["config"]["status"] = checklist["hedgedoc_config"]
                print(f"  [hedgedoc_config] staging failed: {copy_err}")
        else:
            hd_cfg_reason = str(hd_cfg_res.get("reason") or "missing or invalid")
            checklist["hedgedoc_config"] = f"Failed ({hd_cfg_reason})"
            hedgedoc_status["config"]["status"] = checklist["hedgedoc_config"]
            print(f"  [hedgedoc_config] verification failed: {hd_cfg_reason}")

        # 汇总兼容字段 checklist["hedgedoc"]
        uploads_ok = checklist["hedgedoc_uploads"] == "OK" or checklist["hedgedoc_uploads"].startswith("Skipped")
        config_ok = checklist["hedgedoc_config"] == "OK"
        if checklist["hedgedoc_db"] == "OK":
            if uploads_ok and config_ok:
                checklist["hedgedoc"] = "OK"
            else:
                degraded_parts = []
                if not uploads_ok:
                    degraded_parts.append("uploads failed")
                if not config_ok:
                    degraded_parts.append("config missing/failed")
                checklist["hedgedoc"] = f"Degraded ({', '.join(degraded_parts)})"
        else:
            checklist["hedgedoc"] = "Failed"
    except Exception as e:
        hedgedoc_config_included = []
        checklist["hedgedoc"] = "Failed"
        checklist["hedgedoc_db"] = "Failed"
        print(f"HedgeDoc backup failed: {e}")
    finally:
        # 清理 HedgeDoc 临时目录（无论中途成功或异常）
        for hf in (hedgedoc_files or []):
            try:
                parent_dir = os.path.dirname(hf)
                if os.path.isdir(parent_dir) and 'hedgedoc_backup_' in os.path.basename(parent_dir):
                    shutil.rmtree(parent_dir, ignore_errors=True)
                    break
            except Exception:
                pass

    # F. Halo
    if halo_should_backup:
        halo_zip = os.path.join(backup_dir, f"halo_{timestamp}.zip")
        halo_db = None
        tree_dir = None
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
        except Exception as e:
            if os.path.exists(halo_zip):
                try:
                    os.remove(halo_zip)
                except Exception:
                    pass
            print(f"Halo backup failed: {e}")
        finally:
            if tree_dir:
                shutil.rmtree(tree_dir, ignore_errors=True)
            if halo_db:
                halo_parent = os.path.dirname(halo_db)
                if os.path.isdir(halo_parent) and 'halo_backup_' in os.path.basename(halo_parent):
                    shutil.rmtree(halo_parent, ignore_errors=True)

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
                hedgedoc_config_included=hedgedoc_config_included,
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
    if hedgedoc_uploads_should_prune:
        _prune_hedgedoc_uploads_archives(
            backup_dir,
            _get_hedgedoc_uploads_state_path(base_dir),
            protected_files=protected_manifest_files,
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
    """执行备份并异步同步到百度网盘（上传后台进行，不阻塞；上传结果以 backup_upload_status.json 为准）"""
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
        _, alert_log_lines = _run_notify_with_log(
            _notify_backup_upload_failure, batch_id, err_detail, log_prefix="ALERT"
        )
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as lf:
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                lf.write(f"[{ts}] ERROR: {err_detail}\n")
                for line in alert_log_lines:
                    lf.write(f"[{ts}] {line}\n")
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
    "restore_hedgedoc_uploads_chain",
    "_bdpan_sync_dir",
    "check_bdpan_auth_status",
    "_notify_backup_upload_failure",
    "_notify_bdpan_auth_expiring",
    "_split_file_if_large",
    "_compute_uploads_diff",
    "_commit_hedgedoc_uploads_state",
    "_prune_hedgedoc_uploads_archives",
    "_prune_remote_hedgedoc_backups",
    "_load_bdpan_uploaded_registry",
    "_get_bdpan_uploaded_registry_path",
    "_compute_retry_backoff",
    "_is_bdpan_transient_gateway_error",
    "_backup_vaultwarden",
    "_backup_vaultwarden_bundle",
    "_create_encrypted_config_bundle",
    "_verify_hedgedoc_root_config_backup",
    "_build_and_publish_manifest",
    "_sanitize_env_file_content",
    "_backup_mongodb",
    "_backup_halo",
    "_backup_hedgedoc",
]


def _cli_main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Lite Agent backup & HedgeDoc uploads restore CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_restore = sub.add_parser("restore-hedgedoc-uploads", help="从全量基线与增量链还原 HedgeDoc uploads")
    p_restore.add_argument("--archive-dir", required=True, help="包含 hedgedoc_uploads_* 归档的目录")
    p_restore.add_argument("--target-dir", required=True, help="还原目标目录（默认须为空）")
    p_restore.add_argument("--baseline-batch-id", default=None, help="指定全量基线 batch_id")
    p_restore.add_argument("--up-to-batch-id", default=None, help="按时间点恢复至指定 batch_id（含）")
    p_restore.add_argument("--overwrite", action="store_true", help="允许清空非空目标目录后还原")

    args = parser.parse_args(argv)
    if args.cmd == "restore-hedgedoc-uploads":
        res = restore_hedgedoc_uploads_chain(
            args.archive_dir,
            args.target_dir,
            baseline_batch_id=args.baseline_batch_id,
            up_to_batch_id=args.up_to_batch_id,
            overwrite=args.overwrite,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    sys.exit(_cli_main())
