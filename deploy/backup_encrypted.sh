#!/usr/bin/env bash
# Encrypted daily backup for Insta Manager (SQLite online .backup + media + data).
# NEVER includes plaintext vault.key — store SOCIAL_VAULT_KEY in /etc/insta-manager/insta.env
# and your password manager separately.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/insta-manager}"
DB_PATH="${PUBLISHER_DB:-/var/lib/insta-manager/publisher.db}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/insta-manager}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
AGE_RECIPIENT="${BACKUP_AGE_RECIPIENT:-}"
GPG_PASSPHRASE_FILE="${BACKUP_GPG_PASSPHRASE_FILE:-}"
RCLONE_REMOTE="${BACKUP_RCLONE_REMOTE:-}"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

mkdir -p "$BACKUP_DIR"

# 1. Consistent online SQLite backup (safe with WAL mode while Uvicorn runs)
python3 - "$DB_PATH" "$WORK_DIR/publisher.db.bak" <<'PY'
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(src_path)
dst = sqlite3.connect(dst_path)
with dst:
    src.backup(dst)
dst.close()
src.close()
PY

# 2. Bundle DB + media + JSON/CSV data (explicitly EXCLUDING vault.key)
TAR_FILE="$WORK_DIR/insta-manager-${STAMP}.tar.gz"
tar -czf "$TAR_FILE" \
    --exclude='data/vault.key' \
    --exclude='*.key' \
    -C "$WORK_DIR" publisher.db.bak \
    -C "$APP_DIR" \
    $( [ -d "$APP_DIR/assets/uploads" ] && echo "assets/uploads" ) \
    $( [ -d "$APP_DIR/exports" ] && echo "exports" ) \
    $( [ -d "$APP_DIR/data" ] && echo "data" )

# 3. Encrypt archive before storing or uploading
if [ -n "$AGE_RECIPIENT" ]; then
    OUT_FILE="${BACKUP_DIR}/insta-manager-${STAMP}.tar.gz.age"
    age -r "$AGE_RECIPIENT" -o "$OUT_FILE" "$TAR_FILE"
elif [ -n "$GPG_PASSPHRASE_FILE" ] && [ -f "$GPG_PASSPHRASE_FILE" ]; then
    OUT_FILE="${BACKUP_DIR}/insta-manager-${STAMP}.tar.gz.gpg"
    gpg --batch --yes --symmetric --cipher-algo AES256 \
        --passphrase-file "$GPG_PASSPHRASE_FILE" \
        -o "$OUT_FILE" "$TAR_FILE"
else
    echo "ERROR: Set BACKUP_AGE_RECIPIENT (recommended) or BACKUP_GPG_PASSPHRASE_FILE." >&2
    exit 1
fi

chmod 0600 "$OUT_FILE"
echo "Created encrypted backup: $OUT_FILE"

# 4. Optional off-site upload via rclone
if [ -n "$RCLONE_REMOTE" ]; then
    rclone copy "$OUT_FILE" "$RCLONE_REMOTE"
    echo "Uploaded to $RCLONE_REMOTE"
fi

# 5. Prune local backups older than RETENTION_DAYS
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name '*.age' -o -name '*.gpg' \) -mtime +"$RETENTION_DAYS" -delete
