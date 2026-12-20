#!/usr/bin/env bash
# Self-contained ops helper for HK Cycle Timetable Bot (systemd --user)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$APP_DIR/.venv/bin/python"
ENV_FILE="$APP_DIR/.env"
LOG_FILE="$APP_DIR/bot.log"
SERVICE_NAME="hk-timetable-bot.service"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE_DEST="$SYSTEMD_USER_DIR/$SERVICE_NAME"

cd "$APP_DIR"

lock_perms() {
  [[ -f "$ENV_FILE" && ! -L "$ENV_FILE" ]] && chmod 600 "$ENV_FILE" || true
  local db_rel="data/timetable.db"
  if [[ -f "$ENV_FILE" ]]; then
    local env_db
    env_db="$(grep -E '^DB_PATH=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- | tr -d '\r' || true)"
    env_db="${env_db#"${env_db%%[![:space:]]*}"}"
    env_db="${env_db%"${env_db##*[![:space:]]}"}"
    env_db="${env_db#\"}"
    env_db="${env_db%\"}"
    env_db="${env_db#\'}"
    env_db="${env_db%\'}"
    [[ -n "$env_db" ]] && db_rel="$env_db"
  fi
  local db_abs="$db_rel"
  [[ "$db_abs" != /* ]] && db_abs="$APP_DIR/$db_abs"
  for dbf in "$db_abs" "${db_abs}-wal" "${db_abs}-shm"; do
    [[ -f "$dbf" && ! -L "$dbf" ]] && chmod 600 "$dbf" || true
  done
  local data_dir bk_dir
  data_dir="$(dirname "$db_abs")"
  [[ -d "$data_dir" && ! -L "$data_dir" ]] && chmod 700 "$data_dir" || true
  bk_dir="$data_dir/backups"
  [[ -d "$bk_dir" && ! -L "$bk_dir" ]] && chmod 700 "$bk_dir" || true
}

rotate_logs() {
  if [[ -f "$LOG_FILE" && ! -L "$LOG_FILE" ]]; then
    local sz
    sz="$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)"
    if [[ "$sz" -gt 2097152 ]]; then
      cp -f -- "$LOG_FILE" "${LOG_FILE}.1"
      chmod 600 "${LOG_FILE}.1" || true
      : > "$LOG_FILE"
    fi
  fi
}

run_check() {
  lock_perms
  "$VENV_PY" - <<'PY'
import os, sys
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(".env"))
tok = (os.getenv("DISCORD_BOT_TOKEN") or "").strip()
tok_ok = bool(tok) and tok != "your_discord_bot_token_here"
print(f"[{'OK' if tok_ok else 'MISSING'}] DISCORD_BOT_TOKEN in .env")
print(f"[INFO] DB_PATH = {os.getenv('DB_PATH', 'data/timetable.db')}")
if not tok_ok:
    print("Tip: Edit .env and set DISCORD_BOT_TOKEN before starting the bot.")
    sys.exit(2)
PY
}

install_service() {
  mkdir -p "$SYSTEMD_USER_DIR"
  local safe_dir
  safe_dir="$(printf '%s' "$APP_DIR" | sed 's/[&|\\]/\\&/g')"
  sed "s|/path/to/hk-cycle-timetable-bot|$safe_dir|g" \
    "$APP_DIR/deploy/hk-timetable-bot.service.example" > "$SERVICE_DEST"
  systemctl --user daemon-reload
  echo "Installed $SERVICE_DEST"
}

install_timers() {
  mkdir -p "$SYSTEMD_USER_DIR"
  local safe_dir
  safe_dir="$(printf '%s' "$APP_DIR" | sed 's/[&|\\]/\\&/g')"
  for unit in \
    hk-timetable-backup.service \
    hk-timetable-backup.timer \
    hk-timetable-rescan.service \
    hk-timetable-rescan.timer
  do
    sed "s|/path/to/hk-cycle-timetable-bot|$safe_dir|g" \
      "$APP_DIR/deploy/${unit}.example" > "$SYSTEMD_USER_DIR/$unit"
  done
  systemctl --user daemon-reload
  systemctl --user enable --now hk-timetable-backup.timer hk-timetable-rescan.timer
  echo "Installed & enabled hk-timetable-backup.timer and hk-timetable-rescan.timer"
}

ACTION="${1:-status}"
case "$ACTION" in
  check)
    run_check || true
    ;;
  install-service)
    install_service
    ;;
  install-timers)
    install_timers
    ;;
  timers-status)
    systemctl --user list-timers 'hk-timetable-*' --all --no-pager || true
    ;;
  refresh-directory)
    "$VENV_PY" "$APP_DIR/scan_hk_schools.py" --workers 16
    ;;
  start)
    run_check
    rotate_logs
    [[ ! -f "$SERVICE_DEST" ]] && install_service
    systemctl --user enable --now "$SERVICE_NAME"
    echo "Started $SERVICE_NAME"
    ;;
  stop)
    systemctl --user stop "$SERVICE_NAME"
    echo "Stopped $SERVICE_NAME"
    ;;
  restart)
    run_check
    rotate_logs
    systemctl --user daemon-reload
    systemctl --user restart "$SERVICE_NAME"
    echo "Restarted $SERVICE_NAME"
    ;;
  status)
    systemctl --user status "$SERVICE_NAME" --no-pager || true
    echo ""
    run_check || true
    ;;
  logs)
    touch "$LOG_FILE"
    exec tail -n 50 -f "$LOG_FILE"
    ;;
  backup)
    lock_perms
    "$VENV_PY" -c "from db import TimetableDB; db = TimetableDB(); p = db.backup_to(); db.close(); print('Backup created:', p)"
    ;;
  *)
    echo "Usage: ./bot_ctl.sh {check|install-service|install-timers|timers-status|start|stop|restart|status|logs|backup|refresh-directory}"
    exit 1
    ;;
esac
