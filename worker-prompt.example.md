# Worker instruction example

Adapt to your agent. The hook wakes the worker with one of three reasons.
The wake payload carries the pending messages plus the last 6 exchanges
(from `history.jsonl`), so ordinary chat needs no extra file reads.

## telegram_request
1. Claim: move `queue/requests/*.json` to `queue/processing/`, then read
   them (`update_id`, `chat_id`, `text`, `kind`, `media_path`,
   `placeholder_message_id`). If a file is already gone, another worker
   claimed it — do not answer it again.
2. Duplicate guard: if `queue/sent/<update_id>.json` already exists, the
   reply already went out; move the processing file to `queue/done/` and
   send nothing.
3. Answer as your agent normally would, with the same boundaries as your
   main chat: spend nothing, message nobody else, delete/send nothing
   externally without the owner's confirmation; sensitive actions are
   confirmed in the main chat, never from Telegram. `kind: "photo"` means
   the photo was downloaded to `media_path` — look at it and answer about
   it. `kind: "voice"` means the voice note is at `media_path` —
   transcribe and answer. `kind: "non_text"` — briefly ask for text.
   Replies are text-only; the bridge does not send photos.
4. Deliver the reply by atomically writing
   `queue/replies/<update_id>.json` with
   `{"chat_id": <allowed_chat_id>, "update_id": <update_id>,
   "placeholder_message_id": <from the request, or null>,
   "text": "<reply>"}` — the daemon edits its staged status message into
   your reply (falling back to a fresh message) and closes the request
   into `queue/done/` itself. Do not send through any other tool.
5. Append the exchange to your transcript if you keep one, then move the
   request file to `queue/done/` (the daemon also does this after a
   successful send, so an answered message can never be requeued).
6. Report to the main chat only what matters: send failures, anything
   needing the owner's confirmation, or the backup channel activating.
   Never repeat ordinary Telegram chat in the main chat.

Fixed commands (`/ping`, `/status`, `/help`, `/start`) are answered by
the daemon itself with no model call and never reach the worker.

## telegram_daemon_stale
Check the heartbeat file and daemon process first. If the heartbeat is
fresh or the daemon is alive, do nothing — never start a second daemon.
If it is really down, relaunch it from an environment with egress access:
`cd <bridge dir> && setsid nohup python3 daemon.py >> daemon.log 2>&1 < /dev/null &`
then verify a fresh heartbeat and `getMe ok` in the log. Never store a
token or surrogate in a file, persistent env, or command. If relaunch
fails, report plainly and optionally enable a slow scheduled poll as
fallback — never run both pollers at once (Telegram 409).

## telegram_reply_failed
Read the file in `queue/failed/` and the daemon log, report the cause
briefly to the main chat, and move the file to `queue/failed/reported/`
so it does not re-wake you. Do not resend on your own.
