#!/usr/bin/env bash
# Queue-checking hook for a Muse Telegram bridge. No credentials here:
# only looks at local queue files and the daemon heartbeat.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BASE="${TG_BRIDGE_DIR:-$HOME/workspace/telegram-bridge}"
REQ="$BASE/queue/requests"
PROC="$BASE/queue/processing"
FAILED="$BASE/queue/failed"
STATE_DIR="${HATCH_HOOK_STATE_DIR:-$BASE/hook-state}"
mkdir -p "$STATE_DIR"
now=$(date +%s)

# Recover requests a dead worker claimed >30 min ago.
if [ -d "$PROC" ]; then
  find "$PROC" -maxdepth 1 -name '*.json' -mmin +30 -exec mv -t "$REQ" {} + 2>/dev/null || true
fi

count=$(find "$REQ" -maxdepth 1 -name '*.json' 2>/dev/null | wc -l)
if [ "$count" -gt 0 ]; then
  wake "telegram_request" "{\"pending\":$count}"
  exit 0
fi

throttled() { # $1=stamp name, $2=min secs between wakes for this condition
  local stamp="$STATE_DIR/$1" last=0 interval="${2:-1800}"
  [ -f "$stamp" ] && last=$(cat "$stamp" 2>/dev/null || echo 0)
  if [ $((now - last)) -ge "$interval" ]; then
    echo "$now" > "$stamp"
    return 1  # not throttled
  fi
  return 0
}

hb=0
[ -f "$BASE/heartbeat" ] && hb=$(cat "$BASE/heartbeat" 2>/dev/null || echo 0)
case "$hb" in ''|*[!0-9]*) hb=0;; esac
if [ $((now - hb)) -gt 180 ]; then
  if ! throttled heartbeat_wake 240; then
    wake "telegram_daemon_stale" "{\"heartbeat_age_secs\":$((now - hb))}"
    exit 0
  fi
fi

fcount=$(find "$FAILED" -maxdepth 1 -name '*.json' 2>/dev/null | wc -l)
if [ "$fcount" -gt 0 ]; then
  if ! throttled failed_wake; then
    wake "telegram_reply_failed" "{\"failed\":$fcount}"
    exit 0
  fi
fi

silent "queue empty, daemon heartbeat fresh" "{\"heartbeat_age_secs\":$((now - hb))}"
