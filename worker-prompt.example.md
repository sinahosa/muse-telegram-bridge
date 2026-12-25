# Worker instruction example

Adapt to your agent. The hook wakes the worker with one of three reasons.

## telegram_request
1. Claim: move `queue/requests/*.json` to `queue/processing/`, then read
   them (`update_id`, `chat_id`, `text`, `kind`).
2. Answer as your agent normally would, with the same boundaries as your
   main chat: spend nothing, message nobody else, delete/send nothing
   externally without the owner's confirmation. If `kind` is `non_text`,
   briefly say you can only read text for now.
3. Deliver the reply by atomically writing
   `queue/replies/<update_id>.json` with
   `{"chat_id": <allowed_chat_id>, "text": "<reply>"}` — the daemon
   sends it. Do not send through any other tool.
4. Append the exchange to your transcript if you keep one, then move the
   request file to `queue/done/`.
5. Report to the main chat only what matters: send failures, anything
   needing the owner's confirmation, or the backup channel activating.
   Never repeat ordinary Telegram chat in the main chat.

## telegram_daemon_stale
Check the heartbeat file and daemon process. If the daemon is really
down, relaunch it from an environment with egress access:
`cd <bridge dir> && setsid nohup python3 daemon.py >> daemon.log 2>&1 < /dev/null &`
then verify a fresh heartbeat and `getMe ok` in the log. Never store a
token or surrogate in a file, persistent env, or command. If relaunch
fails, report plainly and optionally enable a slow scheduled poll as
fallback — never run both pollers at once (Telegram 409).

## telegram_reply_failed
Read the file in `queue/failed/` and the daemon log, report the cause
briefly to the main chat, and move the file to `queue/failed/reported/`
so it does not re-wake you. Do not resend on your own.
