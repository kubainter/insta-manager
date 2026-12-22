#!/usr/bin/env bash
# insta-manager production deploy — idempotent, fast-forward-only, self-rolling-back.
#
# Usage (on the VPS, or remotely over SSH):
#   bash /opt/insta-manager/deploy/deploy.sh
#
# Behaviour:
#   1. no-op when the server already sits on origin/main;
#   2. pre-deploy SQLite snapshot into /var/backups/insta-manager;
#   3. fast-forward-only git update (never merges, never rewrites);
#   4. pip install only when requirements files changed;
#   5. systemd restart + health gate; on failure automatic rollback to the
#      previous commit (the pre-deploy DB snapshot is preserved for manual
#      restore — schema changes are additive, so a code-only rollback is
#      almost always sufficient).
#
# Required operator setup is documented in deploy/README.md (section
# "Continuous deployment"). Key facts: the deploy user owns the working
# copy, and one sudoers rule allows passwordless `systemctl restart`.

set -euo pipefail

APP_DIR="${APP_DIR:-/opt/insta-manager}"
DB_PATH="${DB_PATH:-/var/lib/insta-manager/publisher.db}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/insta-manager}"
SERVICE="${SERVICE:-insta-manager}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8010/}"
BRANCH="${BRANCH:-main}"

# Re-exec guard: `git merge` may overwrite this very script mid-run, and bash
# reads script files incrementally. Copy ourselves to a temp file first so the
# running copy is immune.
if [ "${_INSTA_DEPLOY_REEXEC:-0}" != "1" ]; then
  TMP_SCRIPT="$(mktemp /tmp/insta-deploy.XXXXXX.sh)"
  cp "$0" "$TMP_SCRIPT"
  set +e
  _INSTA_DEPLOY_REEXEC=1 bash "$TMP_SCRIPT" "$@"
  rc=$?
  set -e
  rm -f "$TMP_SCRIPT"
  exit "$rc"
fi

cd "$APP_DIR"

echo "[deploy] start $(date -u +%FT%TZ) HEAD=$(git rev-parse --short HEAD)"

# Never stomp over local modifications of tracked files — the server copy
# must stay a pristine mirror of origin/main. Ignored runtime state
# (assets/uploads, exports, data) is not affected by this check.
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "[deploy] ERROR: tracked working tree has local modifications — refusing deploy" >&2
  exit 1
fi

git fetch origin "$BRANCH"

OLD_SHA="$(git rev-parse HEAD)"
NEW_SHA="$(git rev-parse "origin/$BRANCH")"

if [ "$OLD_SHA" = "$NEW_SHA" ]; then
  echo "[deploy] already up to date (${OLD_SHA:0:12}) — no-op"
  exit 0
fi

echo "[deploy] updating ${OLD_SHA:0:12} -> ${NEW_SHA:0:12}"

# Pre-deploy DB snapshot. sqlite3 .backup is safe on a live WAL database, but
# WAL requires write access to the -wal/-shm sidecars even for reading, so the
# deploy user cannot open publisher.db directly. Run it as the insta service
# user through the scoped sudoers rule instead (see deploy/README.md §9).
if [ -f "$DB_PATH" ]; then
  STAMP="$(date +%Y%m%d-%H%M%S)"
  if sudo -u insta /usr/bin/sqlite3 "$DB_PATH" ".backup '$BACKUP_DIR/predeploy-$STAMP.db'"; then
    echo "[deploy] pre-deploy snapshot: $BACKUP_DIR/predeploy-$STAMP.db"
  else
    echo "[deploy] ERROR: pre-deploy DB snapshot failed — refusing deploy" >&2
    exit 1
  fi
fi

git merge --ff-only "$NEW_SHA"

DEPS_CHANGED=0
if git diff --name-only "$OLD_SHA" "$NEW_SHA" | grep -qE '^requirements(-prod)?\.txt$|^requirements-prod\.lock$'; then
  DEPS_CHANGED=1
  echo "[deploy] requirements changed — installing dependencies"
  "$APP_DIR/.venv/bin/pip" install --disable-pip-version-check --require-hashes -q -r "$APP_DIR/requirements-prod.lock"
fi

sudo systemctl restart "$SERVICE"

# Health gate: uvicorn must answer HTTP (any non-5xx response counts as up —
# 401/403 responses still prove the app booted) and the service must be active.
healthy=0
for _ in $(seq 1 15); do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$HEALTH_URL" || echo 000)"
  if systemctl is-active --quiet "$SERVICE" && [ "$code" -ge 200 ] && [ "$code" -lt 500 ]; then
    healthy=1
    break
  fi
  sleep 2
done

if [ "$healthy" != "1" ]; then
  echo "[deploy] HEALTH GATE FAILED — rolling back to ${OLD_SHA:0:12}" >&2
  git reset --hard "$OLD_SHA"
  if [ "$DEPS_CHANGED" = "1" ]; then
    "$APP_DIR/.venv/bin/pip" install --disable-pip-version-check --require-hashes -q -r "$APP_DIR/requirements-prod.lock" || true
  fi
  sudo systemctl restart "$SERVICE" || true
  echo "[deploy] rollback restart issued; inspect with: journalctl -u $SERVICE -n 100 --no-pager" >&2
  exit 1
fi

echo "[deploy] success: ${OLD_SHA:0:12} -> $(git rev-parse --short HEAD)"
