#!/usr/bin/env bash
# Queue-checking hook for a Muse Telegram bridge. No credentials here:
# only looks at local queue files, history and the daemon heartbeat.
# Wake payload carries the pending messages plus the last 6 exchanges
# so the worker needs no extra file reads for ordinary chat.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BASE="${TG_BRIDGE_DIR:-$HOME/workspace/telegram-bridge}"
REQ="$BASE/queue/requests"
PROC="$BASE/queue/processing"
FAILED="$BASE/queue/failed"
HISTORY="$BASE/history.jsonl"
STATE_DIR="${HATCH_HOOK_STATE_DIR:-$BASE/hook-state}"
mkdir -p "$STATE_DIR"
now=$(date +%s)

# Recover requests a dead worker claimed >30 min ago — but never
# requeue one whose reply already went out (sent/): that would answer
# the owner twice. Answered ones close into done/ instead.
if [ -d "$PROC" ]; then
  for f in "$PROC"/*.json; do
    [ -e "$f" ] || continue
    [ $((now - $(stat -c %Y "$f"))) -gt 1800 ] || continue
    name=$(basename "$f")
    if [ -e "$BASE/queue/sent/$name" ]; then
      mv "$f" "$BASE/queue/done/$name" 2>/dev/null || true
    else
      mv "$f" "$REQ/$name" 2>/dev/null || true
    fi
  done
fi

count=$(find "$REQ" -maxdepth 1 -name '*.json' 2>/dev/null | wc -l)
if [ "$count" -gt 0 ]; then
  payload=$(python3 - "$REQ" "$HISTORY" <<'PY'
import glob, json, os, sys
req_dir, history = sys.argv[1], sys.argv[2]
messages = []
for path in sorted(glob.glob(os.path.join(req_dir, "*.json")))[:10]:
    try:
        item = json.load(open(path, encoding="utf-8"))
    except Exception:
        continue
    entry = {k: item.get(k) for k in
             ("update_id", "chat_id", "kind", "media_path",
              "placeholder_message_id", "received_at")}
    text = item.get("text")
    entry["text"] = text[:2000] if isinstance(text, str) else text
    messages.append(entry)
recent = []
try:
    lines = open(history, encoding="utf-8").read().splitlines()[-6:]
except OSError:
    lines = []
for line in lines:
    try:
        item = json.loads(line)
    except Exception:
        continue
    recent.append({k: (item.get(k)[:500]
                       if isinstance(item.get(k), str) else item.get(k))
                   for k in ("kind", "text", "reply_text")})
print(json.dumps({"pending": len(messages), "messages": messages,
                  "recent_history": recent}, ensure_ascii=False))
PY
)
  wake "telegram_request" "$payload"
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
if [ $((now - hb)) -gt 120 ]; then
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
