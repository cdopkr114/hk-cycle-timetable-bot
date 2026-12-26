#!/usr/bin/env bash
# Self-contained ops helper for HK Cycle Timetable Bot (systemd --user)
set -euo pipefail
umask 077

APP_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
VENV_PY="$APP_DIR/.venv/bin/python"
ENV_FILE="$APP_DIR/.env"
LOG_FILE="$APP_DIR/bot.log"
SERVICE_NAME="hk-timetable-bot.service"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE_DEST="$SYSTEMD_USER_DIR/$SERVICE_NAME"

cd "$APP_DIR"

lock_perms() {
  [[ -f "$ENV_FILE" && ! -L "$ENV_FILE" ]] && chmod 600 "$ENV_FILE" || true
  [[ -f "$LOG_FILE" && ! -L "$LOG_FILE" ]] && chmod 600 "$LOG_FILE" || true
  [[ -f "${LOG_FILE}.1" && ! -L "${LOG_FILE}.1" ]] && chmod 600 "${LOG_FILE}.1" || true
  local db_abs
  if [[ -x "$VENV_PY" ]]; then
    db_abs="$("$VENV_PY" - <<'PY'
import os
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(".env"))
raw = (os.getenv("DB_PATH") or "data/timetable.db").strip() or "data/timetable.db"
if raw == ":memory:" or raw.startswith("file:"):
    raise SystemExit(0)
p = Path(raw)
if not p.is_absolute():
    p = Path.cwd() / p
print(str(p))
PY
)"
  else
    db_abs="$APP_DIR/data/timetable.db"
  fi
  [[ -n "$db_abs" ]] || return 0
  local dbf bkf
  for dbf in "$db_abs" "${db_abs}-wal" "${db_abs}-shm"; do
    [[ -f "$dbf" && ! -L "$dbf" ]] && chmod 600 "$dbf" || true
  done
  local data_dir bk_dir
  data_dir="$(dirname "$db_abs")"
  # DB_PATH can point inside a shared folder. Only manage the app's own directory.
  [[ "$data_dir" == "$APP_DIR/data" && -d "$data_dir" && ! -L "$data_dir" ]] || return 0
  chmod 700 "$data_dir" || true
  bk_dir="$data_dir/backups"
  if [[ -d "$bk_dir" && ! -L "$bk_dir" ]]; then
    chmod 700 "$bk_dir" || true
    for bkf in "$bk_dir"/timetable-*.db; do
      [[ "${bkf##*/}" =~ ^timetable-[0-9]{8}-[0-9]{6}(-[0-9]{6}(-[0-9]+)?)?\.db$ ]] || continue
      [[ -f "$bkf" && ! -L "$bkf" ]] && chmod 600 "$bkf" || true
    done
  fi
}

rotate_logs() {
  if [[ -f "$LOG_FILE" && ! -L "$LOG_FILE" ]]; then
    local sz
    sz="$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)"
    if [[ "$sz" -gt 2097152 ]]; then
      if [[ ! -L "${LOG_FILE}.1" ]]; then
        (umask 077 && cp -f -- "$LOG_FILE" "${LOG_FILE}.1")
        chmod 600 "${LOG_FILE}.1" || true
        : > "$LOG_FILE"
        chmod 600 "$LOG_FILE" || true
      fi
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
raw = (os.getenv("DB_PATH") or "").strip()
print("[INFO] DB_PATH =", "custom" if raw and raw != "data/timetable.db" else "data/timetable.db")
if not tok_ok:
    print("Tip: Edit .env and set DISCORD_BOT_TOKEN before starting the bot.")
    sys.exit(2)
PY
}

render_unit() {
  local unit="$1"
  python3 - "$APP_DIR" "$SYSTEMD_USER_DIR/$unit" <<'PY'
import os
import sys
import tempfile
from pathlib import Path

root, target = map(Path, sys.argv[1:])
template = (root / "deploy" / (target.name + ".example")).read_text(encoding="utf-8")
if any(ch in str(root) for ch in "\r\n"):
    raise SystemExit("Install path must not contain a newline")
path = str(root).replace("%", "%%")
quoted = path.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
data = "".join(
    line.replace("/path/to/hk-cycle-timetable-bot", quoted if line.startswith("ExecStart=") else path)
    for line in template.splitlines(keepends=True)
)
with tempfile.NamedTemporaryFile("w", dir=target.parent, encoding="utf-8", delete=False) as tmp:
    tmp.write(data)
os.replace(tmp.name, target)
PY
}

install_service() {
  mkdir -p "$SYSTEMD_USER_DIR"
  render_unit "$SERVICE_NAME"
  systemctl --user daemon-reload
  echo "Installed $SERVICE_DEST"
}

install_timers() {
  mkdir -p "$SYSTEMD_USER_DIR"
  local unit
  for unit in \
    hk-timetable-backup.service \
    hk-timetable-backup.timer \
    hk-timetable-rescan.service \
    hk-timetable-rescan.timer
  do
    render_unit "$unit"
  done
  systemctl --user daemon-reload
  systemctl --user enable --now hk-timetable-backup.timer hk-timetable-rescan.timer
  echo "Installed & enabled hk-timetable-backup.timer and hk-timetable-rescan.timer"
}

ACTION="${1:-status}"
case "$ACTION" in
  check)
    run_check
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
    "$VENV_PY" "$APP_DIR/scan_hk_schools.py" --workers 4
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
    (umask 077 && touch "$LOG_FILE")
    [[ -f "$LOG_FILE" && ! -L "$LOG_FILE" ]] && chmod 600 "$LOG_FILE" || true
    exec tail -n 50 -f "$LOG_FILE"
    ;;
  backup)
    lock_perms
    "$VENV_PY" - <<'PY'
import sys
from pathlib import Path
from dotenv import load_dotenv
from db import TimetableDB
load_dotenv(Path(".env"))
db = TimetableDB()
try:
    if not db._file_backed:
        print("Error: standalone backup requires a file-backed DB_PATH (cannot back up an in-memory database).", file=sys.stderr)
        raise SystemExit(2)
    p = db.backup_to()
    print("Backup created:", p)
finally:
    db.close()
PY
    ;;
  *)
    echo "Usage: ./bot_ctl.sh {check|install-service|install-timers|timers-status|start|stop|restart|status|logs|backup|refresh-directory}"
    exit 1
    ;;
esac
