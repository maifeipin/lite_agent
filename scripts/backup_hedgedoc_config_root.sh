#!/usr/bin/env bash
# ==============================================================================
# scripts/backup_hedgedoc_config_root.sh
#
# root 侧加密备份 HedgeDoc 编排与环境配置（严禁放宽 0600 权限，严禁明文归档）：
# - 必须先审核后安装到 root 所有且 liteagent 不可写路径（如 /usr/local/sbin/backup_hedgedoc_config_root.sh，0700），
#   仅由 root 定时任务（建议每日 02:50，早于 lite-agent 03:00 备份窗口）调用该 root 副本；
# - 严禁 root 在 liteagent 可写工作目录（/home/liteagent/lite_agent/backup）内建临时文件、改属主或发布；
# - 密文与元数据写入独立 root 所有、liteagent 仅只读目录（默认 /var/backups/hedgedoc_config，root:liteagent 0750，文件 0640）；
#   全部打包/加密/自校验均在 mktemp 私有工作目录（0700）完成后，再原子发布到该只读目录，由 liteagent 只读读取密文并上传；
# - 强制同时收录 /app/hedgedoc/docker-compose.yml 与 /app/hedgedoc/.env，任一缺失/为空立即 Fail-Closed 退出；
# - 使用 root 专用口令文件（0400/0600）以 AES-256-CBC-PBKDF2 加密，并在发布前自校验解密与文件清单。
# ==============================================================================

set -euo pipefail
umask 077

COMPOSE_FILE="${HEDGEDOC_COMPOSE_FILE:-/app/hedgedoc/docker-compose.yml}"
ENV_FILE="${HEDGEDOC_ENV_FILE:-/app/hedgedoc/.env}"
OUTPUT_DIR="${HEDGEDOC_CONFIG_BACKUP_DIR:-/var/backups/hedgedoc_config}"
PASSPHRASE_FILE="${HEDGEDOC_BACKUP_PASSPHRASE_FILE:-/etc/lite_agent/hedgedoc_backup.pass}"
TARGET_OWNER="${HEDGEDOC_BACKUP_OWNER:-root:liteagent}"
KEEP_COUNT="${HEDGEDOC_CONFIG_BACKUP_KEEP:-7}"
OPENSSL_BIN="${OPENSSL_BIN:-$(command -v openssl || true)}"
if [ -z "${PYTHON_BIN:-}" ]; then
    for cand in "$(command -v python3 2>/dev/null || true)" "$(command -v python 2>/dev/null || true)"; do
        if [ -n "$cand" ] && "$cand" -c "import sys" >/dev/null 2>&1; then
            PYTHON_BIN="$cand"
            break
        fi
    done
fi

usage() {
    cat <<'EOF'
用法: backup_hedgedoc_config_root.sh [选项]
  --compose FILE           HedgeDoc docker-compose.yml 路径 (默认: /app/hedgedoc/docker-compose.yml)
  --env-file FILE          HedgeDoc .env 路径 (默认: /app/hedgedoc/.env)
  --output-dir DIR         密文归档只读输出目录 (默认: /var/backups/hedgedoc_config，root 所有 0750)
  --passphrase-file FILE   加密口令文件，权限必须为 0400/0600 (默认: /etc/lite_agent/hedgedoc_backup.pass)
  --owner USER:GROUP       输出密文与元数据的属主 (默认: root:liteagent；传空字符串跳过 chown)
  --keep N                 本地保留最近 N 份密文归档 (默认: 7)
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --compose) COMPOSE_FILE="${2:-}"; shift 2 ;;
        --env-file) ENV_FILE="${2:-}"; shift 2 ;;
        --output-dir) OUTPUT_DIR="${2:-}"; shift 2 ;;
        --passphrase-file) PASSPHRASE_FILE="${2:-}"; shift 2 ;;
        --owner) TARGET_OWNER="${2:-}"; shift 2 ;;
        --keep) KEEP_COUNT="${2:-7}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "❌ 未知参数: $1" >&2; exit 1 ;;
    esac
done

if [ -z "$OPENSSL_BIN" ] && [ -x "/c/Program Files/Git/usr/bin/openssl.exe" ]; then
    OPENSSL_BIN="/c/Program Files/Git/usr/bin/openssl.exe"
fi
if [ -z "$OPENSSL_BIN" ]; then
    echo "❌ 缺少 openssl 命令" >&2
    exit 1
fi
if ! [[ "$KEEP_COUNT" =~ ^[0-9]+$ ]] || [ "$KEEP_COUNT" -lt 1 ]; then
    echo "❌ --keep 必须为正整数: $KEEP_COUNT" >&2
    exit 1
fi

# 1. Fail-Closed 前置校验：Compose 与 .env 必须同时存在且非空；口令文件权限必须收紧
if [ ! -f "$COMPOSE_FILE" ] || [ ! -s "$COMPOSE_FILE" ]; then
    echo "❌ 缺失或为空的 HedgeDoc Compose 文件: $COMPOSE_FILE" >&2
    exit 2
fi
if [ ! -f "$ENV_FILE" ] || [ ! -s "$ENV_FILE" ]; then
    echo "❌ 缺失或为空的 HedgeDoc .env 文件: $ENV_FILE" >&2
    exit 2
fi

PASSPHRASE=""
if [ -n "${HEDGEDOC_BACKUP_PASSPHRASE:-}" ]; then
    PASSPHRASE="$HEDGEDOC_BACKUP_PASSPHRASE"
else
    if [ ! -f "$PASSPHRASE_FILE" ] || [ ! -s "$PASSPHRASE_FILE" ]; then
        echo "❌ 找不到或为空的加密口令文件: $PASSPHRASE_FILE" >&2
        exit 2
    fi
    if [ "$(uname -s)" = "Linux" ]; then
        PASS_MODE="$(stat -c '%a' "$PASSPHRASE_FILE")"
        if [ "$PASS_MODE" != "400" ] && [ "$PASS_MODE" != "600" ]; then
            echo "❌ 口令文件权限过宽 ($PASS_MODE)，必须为 0400 或 0600: $PASSPHRASE_FILE" >&2
            exit 2
        fi
    fi
    PASSPHRASE="$(tr -d '\r\n' < "$PASSPHRASE_FILE")"
fi

if [ -z "$PASSPHRASE" ]; then
    echo "❌ 加密口令为空" >&2
    exit 2
fi

if [ -z "$PYTHON_BIN" ]; then
    echo "❌ 缺少可用的 python3/python 命令" >&2
    exit 1
fi
if [ -L "$OUTPUT_DIR" ]; then
    echo "❌ 输出目录禁止为符号链接: $OUTPUT_DIR" >&2
    exit 2
fi

if [ "$(id -u)" -eq 0 ] && [ "$(uname -s)" = "Linux" ]; then
    DIR_GROUP="root"
    case "$TARGET_OWNER" in
        *:*)
            CAND_GROUP="${TARGET_OWNER#*:}"
            if [ -n "$CAND_GROUP" ] && getent group "$CAND_GROUP" >/dev/null 2>&1; then
                DIR_GROUP="$CAND_GROUP"
            fi
            ;;
    esac
    if [ ! -e "$OUTPUT_DIR" ]; then
        PARENT_DIR="$(dirname "$OUTPUT_DIR")"
        "$PYTHON_BIN" - "$PARENT_DIR" <<'PY'
import os, stat, sys
parent = sys.argv[1]
if parent:
    if os.path.islink(parent):
        sys.stderr.write(f"❌ 输出目录父目录禁止为符号链接: {parent}\n")
        sys.exit(2)
    if os.path.exists(parent):
        pst = os.lstat(parent)
        if not stat.S_ISDIR(pst.st_mode):
            sys.stderr.write(f"❌ 输出目录父路径不是目录: {parent}\n")
            sys.exit(2)
        if (pst.st_uid != 0) or ((pst.st_mode & 0o022) != 0 and not (pst.st_mode & stat.S_ISVTX)):
            sys.stderr.write(
                f"❌ root 模式拒绝在非 root 或可写父目录下创建输出目录 (uid={pst.st_uid}, mode={oct(stat.S_IMODE(pst.st_mode))}): {parent}\n"
            )
            sys.exit(2)
PY
        install -d -m 0750 -o root -g "$DIR_GROUP" "$OUTPUT_DIR"
    fi
    "$PYTHON_BIN" - "$OUTPUT_DIR" <<'PY'
import os, stat, sys
out_dir = sys.argv[1]
if os.path.islink(out_dir):
    sys.stderr.write(f"❌ 输出目录禁止为符号链接: {out_dir}\n")
    sys.exit(2)
st = os.lstat(out_dir)
if not stat.S_ISDIR(st.st_mode):
    sys.stderr.write(f"❌ 输出路径不是目录: {out_dir}\n")
    sys.exit(2)
if st.st_uid != 0:
    sys.stderr.write(f"❌ root 模式拒绝写入非 root 所有的输出目录 (uid={st.st_uid}): {out_dir}\n")
    sys.exit(2)
if (st.st_mode & 0o027) != 0:
    sys.stderr.write(
        f"❌ 输出目录权限过宽 ({oct(stat.S_IMODE(st.st_mode))})，须由 root 所有且禁止组写或 other 访问 (建议 0750): {out_dir}\n"
    )
    sys.exit(2)
parent = os.path.dirname(os.path.abspath(out_dir))
if parent and parent != out_dir:
    if os.path.islink(parent):
        sys.stderr.write(f"❌ 输出目录父目录禁止为符号链接: {parent}\n")
        sys.exit(2)
    pst = os.lstat(parent)
    if (pst.st_uid != 0) or ((pst.st_mode & 0o022) != 0 and not (pst.st_mode & stat.S_ISVTX)):
        sys.stderr.write(
            f"❌ 输出目录父目录存在非 root 或可写风险 (uid={pst.st_uid}, mode={oct(stat.S_IMODE(pst.st_mode))}): {parent}\n"
        )
        sys.exit(2)
PY
else
    mkdir -p "$OUTPUT_DIR"
fi

STAMP="$(date +%Y%m%d_%H%M%S)"
CREATED_AT="$("$PYTHON_BIN" -c 'from datetime import datetime; print(datetime.now().astimezone().isoformat(timespec="seconds"))')"
ENC_NAME="hedgedoc_config_enc_${STAMP}.tar.gz.enc"
META_NAME="hedgedoc_config_enc_${STAMP}.meta.json"
OUT_ENC="${OUTPUT_DIR%/}/${ENC_NAME}"
OUT_META="${OUTPUT_DIR%/}/${META_NAME}"

WORK_DIR="$(mktemp -d)"
chmod 700 "$WORK_DIR"
STAGED_ENC=""
STAGED_META=""
cleanup() {
    rm -rf "$WORK_DIR"
    if [ -n "${STAGED_ENC:-}" ]; then rm -f "$STAGED_ENC"; fi
    if [ -n "${STAGED_META:-}" ]; then rm -f "$STAGED_META"; fi
}
trap cleanup EXIT

STAGE_DIR="$WORK_DIR/stage"
mkdir -p "$STAGE_DIR/hedgedoc"
chmod 700 "$STAGE_DIR" "$STAGE_DIR/hedgedoc"
cp -f "$COMPOSE_FILE" "$STAGE_DIR/hedgedoc/docker-compose.yml"
cp -f "$ENV_FILE" "$STAGE_DIR/hedgedoc/.env"
chmod 600 "$STAGE_DIR/hedgedoc/docker-compose.yml" "$STAGE_DIR/hedgedoc/.env"

TAR_FILE="$WORK_DIR/hedgedoc_config.tar.gz"
tar -czf "$TAR_FILE" -C "$STAGE_DIR" hedgedoc

TMP_ENC="$WORK_DIR/${ENC_NAME}"
TMP_META="$WORK_DIR/${META_NAME}"

export HEDGEDOC_BACKUP_PASSPHRASE="$PASSPHRASE"
"$OPENSSL_BIN" enc -aes-256-cbc -pbkdf2 -iter 100000 -md sha256 -salt \
    -in "$TAR_FILE" -out "$TMP_ENC" -pass "env:HEDGEDOC_BACKUP_PASSPHRASE"

if [ ! -s "$TMP_ENC" ]; then
    echo "❌ 生成的加密包为空: $TMP_ENC" >&2
    exit 3
fi

# 2. 发布前自校验：在私有工作目录内真实解密并核对 tar 清单必须同时包含 docker-compose.yml 与 .env
DEC_LIST="$("$OPENSSL_BIN" enc -d -aes-256-cbc -pbkdf2 -iter 100000 -md sha256 \
    -in "$TMP_ENC" -pass "env:HEDGEDOC_BACKUP_PASSPHRASE" | tar -tzf -)"
for req_entry in "hedgedoc/docker-compose.yml" "hedgedoc/.env"; do
    if ! printf '%s\n' "$DEC_LIST" | tr -d '\r' | grep -Fxq "$req_entry"; then
        echo "❌ 加密包自校验缺少必需文件: $req_entry" >&2
        exit 3
    fi
done

"$PYTHON_BIN" - "$TMP_ENC" "$TMP_META" "$STAMP" "$CREATED_AT" "$ENC_NAME" <<'PY'
import hashlib, json, os, sys

enc_path, meta_path, batch_id, created_at, enc_name = sys.argv[1:6]
h = hashlib.sha256()
with open(enc_path, "rb") as f:
    for chunk in iter(lambda: f.read(1048576), b""):
        h.update(chunk)
payload = {
    "schema_version": 1,
    "batch_id": batch_id,
    "created_at": created_at,
    "archive_filename": enc_name,
    "archive_sha256": h.hexdigest(),
    "archive_size_bytes": os.path.getsize(enc_path),
    "required": ["hedgedoc/docker-compose.yml", "hedgedoc/.env"],
    "included": ["hedgedoc/docker-compose.yml", "hedgedoc/.env"],
    "verified": True,
    "ok": True,
}
with open(meta_path, "w", encoding="utf-8") as mf:
    json.dump(payload, mf, ensure_ascii=False, indent=2)
    mf.write("\n")
PY

# 先在 root 私有隐藏临时文件完成同文件系统写入与权限收紧（umask 077 -> 0600），再原子发布密文与元数据
STAGED_ENC="$(mktemp "${OUTPUT_DIR%/}/.staging_enc.XXXXXX")"
STAGED_META="$(mktemp "${OUTPUT_DIR%/}/.staging_meta.XXXXXX")"
cat "$TMP_ENC" > "$STAGED_ENC"
cat "$TMP_META" > "$STAGED_META"

if [ -n "$TARGET_OWNER" ] && [ "$(id -u)" -eq 0 ]; then
    chown "$TARGET_OWNER" "$STAGED_ENC" "$STAGED_META"
    chmod 640 "$STAGED_ENC" "$STAGED_META"
else
    chmod 600 "$STAGED_ENC" "$STAGED_META"
fi

mv -f "$STAGED_ENC" "$OUT_ENC"
STAGED_ENC=""
mv -f "$STAGED_META" "$OUT_META"
STAGED_META=""

# 3. 轮转本地旧的 root 加密配置归档（仅保留最新 KEEP_COUNT 份）
EXISTING_ENC="$(ls -1 "${OUTPUT_DIR%/}"/hedgedoc_config_enc_*.tar.gz.enc 2>/dev/null | sort || true)"
TOTAL_ENC="$(printf '%s\n' "$EXISTING_ENC" | grep -c . || true)"
if [ "$TOTAL_ENC" -gt "$KEEP_COUNT" ]; then
    REMOVE_NUM=$((TOTAL_ENC - KEEP_COUNT))
    printf '%s\n' "$EXISTING_ENC" | head -n "$REMOVE_NUM" | while IFS= read -r old_enc; do
        [ -n "$old_enc" ] || continue
        [ "$old_enc" = "$OUT_ENC" ] && continue
        old_meta="${old_enc%.tar.gz.enc}.meta.json"
        rm -f "$old_enc" "$old_meta"
    done
fi

echo "✅ HedgeDoc root 侧加密配置备份完成: $OUT_ENC (已自校验 docker-compose.yml + .env)"
