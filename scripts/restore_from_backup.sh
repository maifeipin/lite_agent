#!/usr/bin/env bash
# ==============================================================================
# scripts/restore_from_backup.sh
#
# Tier 1 灾备还原与 SQLite 一致性自检脚本 (Fail-Closed，支持多归档还原)
#
# 用法：
#   ./scripts/restore_from_backup.sh \
#     --core-archive <core_backup.(tar.gz|tgz|zip)> [--core-sha256 <hex>] \
#     [--vw-archive <vaultwarden_backup.zip> [--vw-sha256 <hex>]] \
#     [--config-dir <dir_with_config_json_and_conf_d>] \
#     [--target <target_dir>] [--clean]
#
# 兼容简写：
#   ./scripts/restore_from_backup.sh <core_backup.(tar.gz|tgz|zip)> [target_dir]
# ==============================================================================

set -euo pipefail

MANIFEST_FILE=""
CORE_ARCHIVE=""
CORE_SHA256=""
VW_ARCHIVE=""
VW_SHA256=""
CONFIG_ENC=""
CONFIG_ENC_SHA256=""
PASSPHRASE_ENV="BACKUP_CONFIG_PASSPHRASE"
HEDGEDOC_CONFIG_ENC=""
HEDGEDOC_CONFIG_ENC_SHA256=""
HEDGEDOC_PASSPHRASE_ENV="HEDGEDOC_BACKUP_PASSPHRASE"
REQUIRE_HEDGEDOC_CONFIG=0
CONFIG_DIR=""
TARGET_DIR="./restore_staging"
APP_UID="${LITE_AGENT_APP_UID:-1000}"
APP_GID="${LITE_AGENT_APP_GID:-1000}"
CLEAN_TARGET=0
POSITIONAL=()

while [ "$#" -gt 0 ]; do
    case "$1" in
        --manifest) MANIFEST_FILE="${2:-}"; shift 2 ;;
        --core-archive) CORE_ARCHIVE="${2:-}"; shift 2 ;;
        --core-sha256|--sha256) CORE_SHA256="${2:-}"; shift 2 ;;
        --vw-archive) VW_ARCHIVE="${2:-}"; shift 2 ;;
        --vw-sha256) VW_SHA256="${2:-}"; shift 2 ;;
        --config-enc) CONFIG_ENC="${2:-}"; shift 2 ;;
        --config-enc-sha256) CONFIG_ENC_SHA256="${2:-}"; shift 2 ;;
        --passphrase-env) PASSPHRASE_ENV="${2:-}"; shift 2 ;;
        --hedgedoc-config-enc) HEDGEDOC_CONFIG_ENC="${2:-}"; shift 2 ;;
        --hedgedoc-config-enc-sha256) HEDGEDOC_CONFIG_ENC_SHA256="${2:-}"; shift 2 ;;
        --hedgedoc-passphrase-env) HEDGEDOC_PASSPHRASE_ENV="${2:-}"; shift 2 ;;
        --require-hedgedoc-config) REQUIRE_HEDGEDOC_CONFIG=1; shift ;;
        --config-dir) CONFIG_DIR="${2:-}"; shift 2 ;;
        --target) TARGET_DIR="${2:-}"; shift 2 ;;
        --app-uid) APP_UID="${2:-}"; shift 2 ;;
        --app-gid) APP_GID="${2:-}"; shift 2 ;;
        --clean) CLEAN_TARGET=1; shift ;;
        -h|--help)
            echo "用法: $0 [--manifest <manifest.json>] [--core-archive <file> [--core-sha256 <hex>]] [--vw-archive <file> [--vw-sha256 <hex>]] [--config-enc <file> [--config-enc-sha256 <hex>]] [--passphrase-env <ENV>] [--config-dir <dir>] [--target <dir>] [--clean]"
            exit 0
            ;;
        *)
            POSITIONAL+=("$1")
            shift
            ;;
    esac
done

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || command -v python)}"

# 若指定 --manifest，自动解析预期归档路径与 SHA-256（显式 CLI 参数优先）
if [ -n "$MANIFEST_FILE" ]; then
    if [ ! -f "$MANIFEST_FILE" ]; then
        echo "❌ 找不到批次清单文件: $MANIFEST_FILE" >&2
        exit 1
    fi
    MANIFEST_DIR="$(cd "$(dirname "$MANIFEST_FILE")" && pwd)"
    MANIFEST_PARSED="$("$PYTHON_BIN" -c '
import json, posixpath, sys
m = json.load(open(sys.argv[1], "r", encoding="utf-8"))
arts = m.get("artifacts") or {}
base = sys.argv[2].replace("\\", "/")
for k in ("core", "vaultwarden", "config_enc", "hedgedoc_config"):
    entry = arts.get(k) or {}
    rel = str(entry.get("relpath") or entry.get("filename") or "").replace("\\", "/")
    sha = entry.get("sha256") or ""
    path = posixpath.join(base, rel) if rel else ""
    print(f"{k}\t{path}\t{sha}")
' "$MANIFEST_FILE" "$MANIFEST_DIR")"
    while IFS=$'\t' read -r m_key m_path m_sha; do
        case "$m_key" in
            core)
                [ -z "$CORE_ARCHIVE" ] && [ -n "$m_path" ] && CORE_ARCHIVE="$m_path"
                [ -z "$CORE_SHA256" ] && [ -n "$m_sha" ] && CORE_SHA256="$m_sha"
                ;;
            vaultwarden)
                [ -z "$VW_ARCHIVE" ] && [ -n "$m_path" ] && VW_ARCHIVE="$m_path"
                [ -z "$VW_SHA256" ] && [ -n "$m_sha" ] && VW_SHA256="$m_sha"
                ;;
            config_enc)
                [ -z "$CONFIG_ENC" ] && [ -n "$m_path" ] && CONFIG_ENC="$m_path"
                [ -z "$CONFIG_ENC_SHA256" ] && [ -n "$m_sha" ] && CONFIG_ENC_SHA256="$m_sha"
                ;;
            hedgedoc_config)
                [ -z "$HEDGEDOC_CONFIG_ENC" ] && [ -n "$m_path" ] && HEDGEDOC_CONFIG_ENC="$m_path"
                [ -z "$HEDGEDOC_CONFIG_ENC_SHA256" ] && [ -n "$m_sha" ] && HEDGEDOC_CONFIG_ENC_SHA256="$m_sha"
                ;;
        esac
    done <<< "$(printf '%s\n' "$MANIFEST_PARSED" | tr -d '\r')"
    echo "📋 已加载批次清单: $MANIFEST_FILE"
fi

if [ -z "$CORE_ARCHIVE" ] && [ "${#POSITIONAL[@]}" -ge 1 ]; then
    CORE_ARCHIVE="${POSITIONAL[0]}"
fi
if [ "${#POSITIONAL[@]}" -ge 2 ] && [ "$TARGET_DIR" = "./restore_staging" ]; then
    TARGET_DIR="${POSITIONAL[1]}"
fi

if [ -z "$CORE_ARCHIVE" ] || [ ! -f "$CORE_ARCHIVE" ]; then
    echo "❌ 找不到核心备份归档: ${CORE_ARCHIVE:-<未提供>}" >&2
    exit 1
fi
if [ -n "$VW_ARCHIVE" ] && [ ! -f "$VW_ARCHIVE" ]; then
    echo "❌ 找不到 Vaultwarden 备份归档: $VW_ARCHIVE" >&2
    exit 1
fi
if [ -n "$CONFIG_ENC" ] && [ ! -f "$CONFIG_ENC" ]; then
    echo "❌ 找不到加密配置包: $CONFIG_ENC" >&2
    exit 1
fi
if [ -n "$HEDGEDOC_CONFIG_ENC" ] && [ ! -f "$HEDGEDOC_CONFIG_ENC" ]; then
    echo "❌ 找不到 HedgeDoc root 加密配置包: $HEDGEDOC_CONFIG_ENC" >&2
    exit 1
fi
if [ "$REQUIRE_HEDGEDOC_CONFIG" -eq 1 ] && [ -z "$HEDGEDOC_CONFIG_ENC" ]; then
    echo "❌ 已启用 --require-hedgedoc-config，但未找到 HedgeDoc root 加密配置包" >&2
    exit 4
fi
if [ -n "$CONFIG_DIR" ] && [ ! -d "$CONFIG_DIR" ]; then
    echo "❌ 找不到配置目录: $CONFIG_DIR" >&2
    exit 1
fi
if ! command -v sqlite3 >/dev/null 2>&1; then
    echo "❌ 缺少 sqlite3 命令，无法执行数据库完整性校验" >&2
    exit 1
fi

resolve_path() {
    "$PYTHON_BIN" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

calc_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}' | sed 's/^\\//'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    else
        echo "❌ 缺少 sha256sum / shasum 命令" >&2
        exit 1
    fi
}

HASH_VERIFIED_ALL=1
verify_archive_hash() {
    local file="$1"
    local expected="$2"
    local actual
    actual="$(calc_sha256 "$file")"
    echo "📦 归档 SHA-256 ($file): $actual"
    if [ -z "$expected" ] && [ -f "${file}.sha256" ]; then
        expected="$(awk '{print $1}' "${file}.sha256" | tr -d '[:space:]')"
    fi
    if [ -n "$expected" ]; then
        local actual_lc expected_lc
        actual_lc="$(printf '%s' "$actual" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
        expected_lc="$(printf '%s' "$expected" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
        if [ "$actual_lc" != "$expected_lc" ]; then
            echo "❌ SHA-256 校验失败 ($file)！预期: $expected，实际: $actual" >&2
            exit 3
        fi
        echo "  ✅ SHA-256 与预期一致"
    else
        HASH_VERIFIED_ALL=0
        echo "  ⚠️ 未提供预期 SHA-256 且无 ${file}.sha256，仅记录实测哈希（跳过比对）"
    fi
}

extract_archive() {
    local file="$1"
    local dest="$2"
    mkdir -p "$dest"
    case "$file" in
        *.tar.gz|*.tgz) tar -xzf "$file" -C "$dest" ;;
        *.zip) unzip -oq "$file" -d "$dest" ;;
        *)
            echo "❌ 不支持的归档格式（仅支持 .tar.gz / .tgz / .zip）: $file" >&2
            exit 1
            ;;
    esac
}

# 1. 哈希校验
verify_archive_hash "$CORE_ARCHIVE" "$CORE_SHA256"
if [ -n "$VW_ARCHIVE" ]; then
    verify_archive_hash "$VW_ARCHIVE" "$VW_SHA256"
fi
if [ -n "$CONFIG_ENC" ]; then
    verify_archive_hash "$CONFIG_ENC" "$CONFIG_ENC_SHA256"
fi
if [ -n "$HEDGEDOC_CONFIG_ENC" ]; then
    verify_archive_hash "$HEDGEDOC_CONFIG_ENC" "$HEDGEDOC_CONFIG_ENC_SHA256"
fi

# 2. 安全防误删校验与目标目录准备
MARKER_FILE=".lite_agent_restore_staging"
if [ -d "$TARGET_DIR" ] && [ -n "$(ls -A "$TARGET_DIR" 2>/dev/null || true)" ]; then
    if [ "$CLEAN_TARGET" -ne 1 ]; then
        echo "❌ 目标目录非空: $TARGET_DIR（为防混入旧演练快照，请指定新目录或显式传 --clean）" >&2
        exit 5
    fi

    TARGET_REAL="$(resolve_path "$TARGET_DIR")"
    HOME_REAL="$(resolve_path "${HOME:-/}")"
    if [ "$TARGET_REAL" = "/" ] || [ "$TARGET_REAL" = "$HOME_REAL" ]; then
        echo "❌ 拒绝清理受保护目录: $TARGET_REAL" >&2
        exit 5
    fi
    if [ ! -f "$TARGET_REAL/$MARKER_FILE" ]; then
        echo "❌ 拒绝 --clean：目标目录缺少演练标记文件 ($MARKER_FILE)，无法确认其为还原脚本创建的演练目录！" >&2
        exit 5
    fi

    for inp in "$MANIFEST_FILE" "$CORE_ARCHIVE" "$VW_ARCHIVE" "$CONFIG_ENC" "$HEDGEDOC_CONFIG_ENC" "$CONFIG_DIR"; do
        [ -n "$inp" ] || continue
        INP_REAL="$(resolve_path "$inp")"
        case "$INP_REAL" in
            "$TARGET_REAL"|"$TARGET_REAL"/*)
                echo "❌ 拒绝 --clean：输入路径位于目标目录内部 ($INP_REAL)，继续清理会删除还原输入！" >&2
                exit 5
                ;;
        esac
    done

    echo "🧹 --clean 已通过安全校验，清空既有演练目录: $TARGET_REAL"
    rm -rf "$TARGET_REAL"
fi

mkdir -p "$TARGET_DIR"
TARGET_ABS="$(cd "$TARGET_DIR" && pwd)"
touch "$TARGET_ABS/$MARKER_FILE"

# 3. 解压核心归档与可选 Vaultwarden 归档
echo "📂 正在解压核心备份至: $TARGET_ABS"
extract_archive "$CORE_ARCHIVE" "$TARGET_ABS"

# 在创建任何子目录前，先强校验核心归档本身确实包含 data/ 目录（防止后续 mkdir 掩盖缺失）
if [ ! -d "$TARGET_ABS/data" ]; then
    echo "❌ 核心归档中缺少必需的 data/ 目录，拒绝报告还原成功！" >&2
    exit 4
fi

# 将归档根目录中的账单/邮件解析库归位至 data/mail-parser/，供容器统一挂载
mkdir -p "$TARGET_ABS/data/mail-parser"
for mf in statements.db emailsummaries.db email-config.local.json token_gmail.json; do
    if [ -f "$TARGET_ABS/$mf" ]; then
        cp -fp "$TARGET_ABS/$mf" "$TARGET_ABS/data/mail-parser/$mf"
        echo "📬 已归位邮件/账单数据至: $TARGET_ABS/data/mail-parser/$mf"
    fi
done

if [ -n "$VW_ARCHIVE" ]; then
    echo "🔐 正在解压 Vaultwarden 备份至: $TARGET_ABS/vw-data"
    extract_archive "$VW_ARCHIVE" "$TARGET_ABS/vw-data"
fi

# 无条件将本轮解压出的 db_backup.sqlite3 归位至 vw-data/db.sqlite3
VW_BACKUP_SRC=""
if [ -f "$TARGET_ABS/vw-data/db_backup.sqlite3" ]; then
    VW_BACKUP_SRC="$TARGET_ABS/vw-data/db_backup.sqlite3"
elif [ -f "$TARGET_ABS/db_backup.sqlite3" ]; then
    VW_BACKUP_SRC="$TARGET_ABS/db_backup.sqlite3"
fi
if [ -n "$VW_BACKUP_SRC" ]; then
    mkdir -p "$TARGET_ABS/vw-data"
    cp -fp "$VW_BACKUP_SRC" "$TARGET_ABS/vw-data/db.sqlite3"
    echo "🔐 已将本轮 Vaultwarden 快照归位至: $TARGET_ABS/vw-data/db.sqlite3"
fi

# 4. 解密并注入加密配置包（--config-enc）或注入明文配置目录（--config-dir）
if [ -n "$CONFIG_ENC" ]; then
    if ! command -v openssl >/dev/null 2>&1; then
        echo "❌ 缺少 openssl 命令，无法解密 $CONFIG_ENC" >&2
        exit 1
    fi
    if [ -z "${!PASSPHRASE_ENV:-}" ]; then
        echo "❌ 解密 $CONFIG_ENC 需要设置环境变量 ${PASSPHRASE_ENV}（禁止在命令行传口令）" >&2
        exit 1
    fi
    DEC_TMP="$(mktemp -d)"
    chmod 700 "$DEC_TMP"
    trap 'rm -rf "$DEC_TMP"' EXIT
    echo "🔓 正在解密配置包: $CONFIG_ENC"
    openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 -md sha256 \
        -in "$CONFIG_ENC" -out "$DEC_TMP/config_bundle.tar.gz" \
        -pass "env:${PASSPHRASE_ENV}"
    mkdir -p "$DEC_TMP/extracted"
    tar -xzf "$DEC_TMP/config_bundle.tar.gz" -C "$DEC_TMP/extracted"

    if [ -f "$DEC_TMP/extracted/config.json" ]; then
        cp -fp "$DEC_TMP/extracted/config.json" "$TARGET_ABS/config.json"
        chmod 600 "$TARGET_ABS/config.json"
        echo "⚙️ 已解密注入 config.json"
    fi
    if [ -d "$DEC_TMP/extracted/conf.d" ]; then
        rm -rf "$TARGET_ABS/conf.d"
        cp -a "$DEC_TMP/extracted/conf.d" "$TARGET_ABS/conf.d"
        echo "⚙️ 已解密注入 conf.d/"
    fi
    if [ -f "$DEC_TMP/extracted/dashboard.htpasswd" ]; then
        cp -fp "$DEC_TMP/extracted/dashboard.htpasswd" "$TARGET_ABS/data/dashboard.htpasswd"
        chmod 640 "$TARGET_ABS/data/dashboard.htpasswd"
        echo "🔑 已解密注入 data/dashboard.htpasswd"
    fi
    if [ -d "$DEC_TMP/extracted/env" ]; then
        rm -rf "$TARGET_ABS/env"
        cp -a "$DEC_TMP/extracted/env" "$TARGET_ABS/env"
        chmod 700 "$TARGET_ABS/env"
        find "$TARGET_ABS/env" -type f -exec chmod 600 {} +
        # 按文件名字典序（00_*, 01_* ...）合并为固定名称 env/merged.env，供 Compose 确定性加载
        MERGED_ENV="$TARGET_ABS/env/merged.env"
        : > "$MERGED_ENV"
        chmod 600 "$MERGED_ENV"
        while IFS= read -r env_f; do
            [ -n "$env_f" ] || continue
            [ "$(basename "$env_f")" = "merged.env" ] && continue
            cat "$env_f" >> "$MERGED_ENV"
            printf "\n" >> "$MERGED_ENV"
        done < <(find "$TARGET_ABS/env" -maxdepth 1 -type f | LC_ALL=C sort)
        echo "🌿 已解密注入生产环境文件至 env/ 并按序合并为 env/merged.env"
    fi
    if [ -d "$DEC_TMP/extracted/vw-secrets" ]; then
        mkdir -p "$TARGET_ABS/vw-data"
        cp -a "$DEC_TMP/extracted/vw-secrets/." "$TARGET_ABS/vw-data/"
        find "$TARGET_ABS/vw-data" -maxdepth 1 -name 'rsa_key*' -type f -exec chmod 600 {} +
        echo "🔐 已解密注入 Vaultwarden 私钥至 vw-data/"
    fi
    rm -rf "$DEC_TMP"
    trap - EXIT
fi

if [ -n "$HEDGEDOC_CONFIG_ENC" ]; then
    if [ -n "${!HEDGEDOC_PASSPHRASE_ENV:-}" ]; then
        if ! command -v openssl >/dev/null 2>&1; then
            echo "❌ 缺少 openssl 命令，无法解密 $HEDGEDOC_CONFIG_ENC" >&2
            exit 1
        fi
        HD_DEC_TMP="$(mktemp -d)"
        chmod 700 "$HD_DEC_TMP"
        trap 'rm -rf "$HD_DEC_TMP"' EXIT
        echo "🔓 正在解密 HedgeDoc root 加密配置包: $HEDGEDOC_CONFIG_ENC"
        openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 -md sha256 \
            -in "$HEDGEDOC_CONFIG_ENC" -out "$HD_DEC_TMP/hedgedoc_config.tar.gz" \
            -pass "env:${HEDGEDOC_PASSPHRASE_ENV}"
        mkdir -p "$HD_DEC_TMP/extracted"
        tar -xzf "$HD_DEC_TMP/hedgedoc_config.tar.gz" -C "$HD_DEC_TMP/extracted"
        for req_hd in "hedgedoc/docker-compose.yml" "hedgedoc/.env"; do
            if [ ! -s "$HD_DEC_TMP/extracted/$req_hd" ]; then
                echo "❌ HedgeDoc 配置包缺少必需文件或为空: $req_hd" >&2
                exit 4
            fi
        done
        mkdir -p "$TARGET_ABS/hedgedoc"
        cp -fp "$HD_DEC_TMP/extracted/hedgedoc/docker-compose.yml" "$TARGET_ABS/hedgedoc/docker-compose.yml"
        cp -fp "$HD_DEC_TMP/extracted/hedgedoc/.env" "$TARGET_ABS/hedgedoc/.env"
        chmod 700 "$TARGET_ABS/hedgedoc"
        chmod 600 "$TARGET_ABS/hedgedoc/docker-compose.yml" "$TARGET_ABS/hedgedoc/.env"
        echo "⚙️ 已解密注入 HedgeDoc 配置至 hedgedoc/ (docker-compose.yml + .env, mode=600)"
        rm -rf "$HD_DEC_TMP"
        trap - EXIT
    elif [ "$REQUIRE_HEDGEDOC_CONFIG" -eq 1 ]; then
        echo "❌ 已启用 --require-hedgedoc-config，解密需要环境变量 ${HEDGEDOC_PASSPHRASE_ENV}" >&2
        exit 1
    else
        echo "ℹ️ 已校验 HedgeDoc root 加密配置包 SHA-256（未提供 ${HEDGEDOC_PASSPHRASE_ENV}，跳过解密展开）"
    fi
fi

if [ -n "$CONFIG_DIR" ]; then
    if [ -f "$CONFIG_DIR/config.json" ]; then
        cp -fp "$CONFIG_DIR/config.json" "$TARGET_ABS/config.json"
        echo "⚙️ 已注入 config.json (来源: $CONFIG_DIR)"
    fi
    if [ -d "$CONFIG_DIR/conf.d" ]; then
        rm -rf "$TARGET_ABS/conf.d"
        cp -a "$CONFIG_DIR/conf.d" "$TARGET_ABS/conf.d"
        echo "⚙️ 已注入 conf.d/ (来源: $CONFIG_DIR)"
    fi
fi

# 5. 校验全部 SQLite 数据库完整性（至少存在 1 个库且 0 失败）
echo "🔍 正在校验全部 SQLite 数据库完整性 (PRAGMA integrity_check)..."
DB_COUNT=0
FAIL_COUNT=0
while IFS= read -r -d '' db_file; do
    DB_COUNT=$((DB_COUNT + 1))
    res="$(sqlite3 "$db_file" "PRAGMA integrity_check;" 2>&1 || true)"
    if [ "$res" = "ok" ]; then
        echo "  ✅ OK: $db_file"
    else
        echo "  ❌ FAILED: $db_file => $res" >&2
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
done < <(find "$TARGET_ABS" -type f \( -name "*.db" -o -name "*.sqlite" -o -name "*.sqlite3" \) -print0)

echo "📊 SQLite 校验完成: 共 ${DB_COUNT} 个库，失败 ${FAIL_COUNT} 个"
if [ "$DB_COUNT" -eq 0 ]; then
    echo "❌ 归档中未发现任何 SQLite 数据库文件，拒绝报告还原成功！" >&2
    exit 2
fi
if [ "$FAIL_COUNT" -gt 0 ]; then
    echo "❌ 存在损坏的 SQLite 数据库，已中止还原！" >&2
    exit 2
fi

# 6. 强校验必需核心物料
MISSING_REQ=0
echo "📋 核心恢复物料强校验:"
for req in config.json conf.d data; do
    if [ -e "$TARGET_ABS/$req" ]; then
        echo "  ✅ 必需项存在: $req"
    else
        echo "  ❌ 缺失必需恢复物料: $req" >&2
        MISSING_REQ=$((MISSING_REQ + 1))
    fi
done

if [ -n "$VW_ARCHIVE" ]; then
    if [ -f "$TARGET_ABS/vw-data/db.sqlite3" ]; then
        echo "  ✅ Vaultwarden 必需库已就位: vw-data/db.sqlite3"
    else
        echo "  ❌ 已指定 --vw-archive，但未生成 vw-data/db.sqlite3！" >&2
        MISSING_REQ=$((MISSING_REQ + 1))
    fi
elif [ -f "$TARGET_ABS/vw-data/db.sqlite3" ]; then
    echo "  ✅ Vaultwarden 库已就位: vw-data/db.sqlite3"
else
    echo "  ⚠️ 未传 --vw-archive，跳过 Vaultwarden 校验"
fi

if [ "$MISSING_REQ" -gt 0 ]; then
    echo "❌ 核心恢复物料不完整，还原校验失败！（可通过 --config-dir 注入独立配置）" >&2
    exit 4
fi

# 7. 若当前以 root 执行，对齐 Lite Agent 容器运行账号 (默认 1000:1000) 属主权限
if [ "$(id -u)" -eq 0 ]; then
    for item in config.json conf.d data; do
        if [ -e "$TARGET_ABS/$item" ]; then
            chown -R "${APP_UID}:${APP_GID}" "$TARGET_ABS/$item"
        fi
    done
    echo "🔑 已将 config.json / conf.d / data 属主对齐为 ${APP_UID}:${APP_GID}（适配容器 liteagent 用户）"
fi

echo ""
if [ "$HASH_VERIFIED_ALL" -eq 1 ]; then
    echo "✅ 备份解压、预期 SHA-256 比对与 SQLite 完整性校验全部通过！"
else
    echo "✅ 备份解压与 SQLite 完整性校验通过（注：未提供预期 SHA-256，已跳过哈希比对）。"
fi
echo "🚀 隔离演练拉起命令（独立项目名 + 独立数据卷 + 内部隔离网络，零生产干扰）："
echo "   DRILL_STAGING_DIR=$TARGET_ABS \\"
echo "   docker compose -p lite-agent-drill -f docker-compose.yml -f docker-compose.drill.yml up -d --build"
