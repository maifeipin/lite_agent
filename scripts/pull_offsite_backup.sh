#!/usr/bin/env bash
# ==============================================================================
# scripts/pull_offsite_backup.sh
#
# 异地节点（如 mac-mini / NAS）按 manifest 原子拉取完整备份批次脚本：
# 1. 查询远端最新 manifest_<batch_id>.json（仅整批上传完成后才会发布）；
# 2. 拉取到 staging/<batch_id> 临时目录，逐文件校验 SHA-256；
# 3. 全部通过后才原子切换 batches/<batch_id> 与 current 软链，期间保留上一批完整副本；
# 4. 任何单文件缺失或哈希不匹配均立即清理 staging 并失败退出，不破坏既有可恢复批次。
#
# 用法：
#   ./scripts/pull_offsite_backup.sh \
#     --remote vps1 \
#     --remote-dir /home/liteagent/lite_agent/backup \
#     --dest ~/backups/lite_agent \
#     [--keep 3]
# ==============================================================================

set -euo pipefail

REMOTE_HOST=""
REMOTE_DIR="/home/liteagent/lite_agent/backup"
DEST_DIR=""
KEEP_BATCHES=3
MAX_AGE_HOURS=24
SOURCE_TZ="${BACKUP_SOURCE_TZ:-Asia/Shanghai}"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --remote) REMOTE_HOST="${2:-}"; shift 2 ;;
        --remote-dir) REMOTE_DIR="${2:-}"; shift 2 ;;
        --dest) DEST_DIR="${2:-}"; shift 2 ;;
        --keep) KEEP_BATCHES="${2:-3}"; shift 2 ;;
        --max-age-hours) MAX_AGE_HOURS="${2:-24}"; shift 2 ;;
        --source-tz) SOURCE_TZ="${2:-Asia/Shanghai}"; shift 2 ;;
        -h|--help)
            echo "用法: $0 --remote <ssh_host> [--remote-dir <dir>] --dest <local_dir> [--keep 3] [--max-age-hours 24] [--source-tz Asia/Shanghai]"
            exit 0
            ;;
        *)
            echo "❌ 未知参数: $1" >&2
            exit 1
            ;;
    esac
done

if [ -z "$REMOTE_HOST" ] || [ -z "$DEST_DIR" ]; then
    echo "❌ 必须指定 --remote 和 --dest" >&2
    exit 1
fi

mkdir -p -m 700 "$DEST_DIR/batches" "$DEST_DIR/staging"
DEST_ABS="$(cd "$DEST_DIR" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || command -v python)}"

# 1. 查找远端最新 manifest_<batch_id>.json
LATEST_MANIFEST="$(ssh -o ConnectTimeout=10 -o BatchMode=yes "$REMOTE_HOST" \
    "ls -1 \"$REMOTE_DIR\"/manifest_*.json 2>/dev/null | sort | tail -n 1" || true)"

if [ -z "$LATEST_MANIFEST" ]; then
    echo "❌ 远端 $REMOTE_HOST:$REMOTE_DIR 未找到任何已发布的 manifest_*.json" >&2
    exit 2
fi

MANIFEST_NAME="$(basename "$LATEST_MANIFEST")"
BATCH_ID="${MANIFEST_NAME#manifest_}"
BATCH_ID="${BATCH_ID%.json}"

atomic_switch_current() {
    local batch_id="$1"
    "$PYTHON_BIN" -c '
import os, sys
target, link_path = sys.argv[1], sys.argv[2]
tmp_link = f"{link_path}.tmp.{os.getpid()}"
if os.path.lexists(tmp_link):
    os.unlink(tmp_link)
os.symlink(target, tmp_link)
os.replace(tmp_link, link_path)
' "batches/$batch_id" "$DEST_ABS/current"
}

check_recovery_point_age() {
    local manifest_path="$1"
    local batch_id="$2"
    "$PYTHON_BIN" -c '
import json, sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

manifest_path, batch_id, max_age_str, source_tz_name = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
max_age = float(max_age_str)
try:
    source_tz = ZoneInfo(source_tz_name)
except Exception:
    if source_tz_name in ("Asia/Shanghai", "UTC+8", "+08:00"):
        source_tz = timezone(timedelta(hours=8))
    elif source_tz_name == "UTC":
        source_tz = timezone.utc
    else:
        raise
created_raw = ""
try:
    m = json.load(open(manifest_path, "r", encoding="utf-8"))
    created_raw = str(m.get("created_at") or "").strip()
except Exception:
    created_raw = ""

dt = None
if created_raw:
    try:
        dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
    except Exception:
        dt = None
if dt is None:
    try:
        dt = datetime.strptime(batch_id, "%Y%m%d_%H%M%S")
        created_raw = dt.isoformat(timespec="seconds")
    except Exception:
        sys.stderr.write(f"❌ [STALE_BACKUP] 无法解析恢复点时间: batch={batch_id}\n")
        sys.exit(6)

# 旧清单无时区偏移时按已确认源端时区 (默认 Asia/Shanghai) 解析，统一转 UTC 计算年龄
if dt.tzinfo is None:
    dt = dt.replace(tzinfo=source_tz)
dt_utc = dt.astimezone(timezone.utc)
now_utc = datetime.now(timezone.utc)
age_hours = (now_utc - dt_utc).total_seconds() / 3600.0
ts_iso = dt.isoformat(timespec="seconds")
print(f"📅 恢复点年龄: batch={batch_id} | created_at={ts_iso} | age={age_hours:.2f}h (阈值 <= {max_age:g}h)")
if age_hours < -0.25:
    sys.stderr.write(
        f"⚠️ [CLOCK_SKEW] 恢复点时间超前当前时钟 {-age_hours:.2f}h，请检查源端/拉取端时区与时钟同步！\n"
    )
if age_hours > max_age:
    sys.stderr.write(
        f"❌ [STALE_BACKUP] 副本已过期: batch={batch_id} 年龄 {age_hours:.2f}h 超过 {max_age:g}h 阈值，请排查源端定时备份！\n"
    )
    sys.exit(6)
' "$manifest_path" "$batch_id" "$MAX_AGE_HOURS" "$SOURCE_TZ"
}

if [ -f "$DEST_ABS/batches/$BATCH_ID/.verified" ]; then
    # 自愈：若上次在移入 batches/ 后、替换 current 软链前中断，重试时补齐原子切换
    atomic_switch_current "$BATCH_ID"
    echo "✅ 批次 $BATCH_ID 已在本地完整验证并确认 current 指向该批次 ($DEST_ABS/current)"
    check_recovery_point_age "$DEST_ABS/batches/$BATCH_ID/$MANIFEST_NAME" "$BATCH_ID"
    exit 0
fi

STAGE_DIR="$DEST_ABS/staging/$BATCH_ID"
rm -rf "$STAGE_DIR"
mkdir -p -m 700 "$STAGE_DIR"
trap 'rm -rf "$STAGE_DIR"' ERR

echo "📥 发现远端最新已发布批次: $BATCH_ID ($MANIFEST_NAME)"
scp -q -o ConnectTimeout=10 -o BatchMode=yes "$REMOTE_HOST:$LATEST_MANIFEST" "$STAGE_DIR/$MANIFEST_NAME"

# 2. 解析 manifest 中所有归档（强制要求 Tier-1 三件套 core / vaultwarden / config_enc 齐全）并逐一拉取 + SHA-256 校验
MANIFEST_ENTRIES="$("$PYTHON_BIN" -c '
import json, posixpath, sys
m = json.load(open(sys.argv[1], "r", encoding="utf-8"))
arts = m.get("artifacts") or {}
required = ("core", "vaultwarden", "config_enc")
missing = [k for k in required if not isinstance(arts.get(k), dict) or not (arts[k].get("relpath") or arts[k].get("filename")) or not arts[k].get("sha256")]
if missing:
    sys.stderr.write("manifest missing required Tier-1 artifacts: " + ", ".join(missing) + "\n")
    sys.exit(4)
for k, v in sorted(arts.items()):
    rel = str(v.get("relpath") or v.get("filename") or "").replace("\\", "/")
    norm = posixpath.normpath(rel)
    if not rel or rel.startswith("/") or norm == ".." or norm.startswith("../"):
        sys.stderr.write(f"unsafe artifact relpath for {k}: {rel}\n")
        sys.exit(4)
    sha = v["sha256"]
    print(f"{k}\t{norm}\t{sha}")
' "$STAGE_DIR/$MANIFEST_NAME")"

while IFS=$'\t' read -r art_key art_rel art_sha; do
    [ -n "$art_rel" ] || continue
    echo "  ⬇️ 拉取 [$art_key] $art_rel ..."
    mkdir -p -m 700 "$(dirname "$STAGE_DIR/$art_rel")"
    scp -q -o ConnectTimeout=15 -o BatchMode=yes "$REMOTE_HOST:$REMOTE_DIR/$art_rel" "$STAGE_DIR/$art_rel"
    ACTUAL_SHA="$("$PYTHON_BIN" -c '
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as f:
    for chunk in iter(lambda: f.read(1048576), b""):
        h.update(chunk)
print(h.hexdigest())
' "$STAGE_DIR/$art_rel")"
    if [ "$ACTUAL_SHA" != "$art_sha" ]; then
        echo "❌ SHA-256 校验失败 ($art_rel): 预期 $art_sha，实际 $ACTUAL_SHA" >&2
        rm -rf "$STAGE_DIR"
        exit 3
    fi
    echo "  ✅ SHA-256 校验通过: $art_rel"
done <<< "$MANIFEST_ENTRIES"

# 3. 标记为可恢复并原子发布（临时软链 + os.replace 原子重命名切换 current，保留上一批完整副本）
date -u +"%Y-%m-%dT%H:%M:%SZ" > "$STAGE_DIR/.verified"
TARGET_BATCH="$DEST_ABS/batches/$BATCH_ID"
rm -rf "$TARGET_BATCH"
mv "$STAGE_DIR" "$TARGET_BATCH"
trap - ERR

atomic_switch_current "$BATCH_ID"
echo "🎉 批次 $BATCH_ID 完整拉取并校验通过，已原子切换至: $DEST_ABS/current"

# 4. 按 KEEP_BATCHES 清理更早的历史批次（绝不删除 current 指向的批次）
EXISTING_BATCHES="$(ls -1 "$DEST_ABS/batches" | sort)"
COUNT="$(echo "$EXISTING_BATCHES" | grep -c . || true)"
if [ "$COUNT" -gt "$KEEP_BATCHES" ]; then
    REMOVE_NUM=$((COUNT - KEEP_BATCHES))
    echo "$EXISTING_BATCHES" | head -n "$REMOVE_NUM" | while IFS= read -r old_b; do
        [ -n "$old_b" ] || continue
        [ "$old_b" = "$BATCH_ID" ] && continue
        echo "🧹 清理旧批次: $old_b"
        rm -rf "$DEST_ABS/batches/$old_b"
    done
fi

# 5. 校验恢复点年龄（超过 MAX_AGE_HOURS 报错退出 6，便于定时任务告警）
check_recovery_point_age "$TARGET_BATCH/$MANIFEST_NAME" "$BATCH_ID"
