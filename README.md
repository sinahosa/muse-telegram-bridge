# muse-telegram-bridge

[فارسی](README.fa.md)

A small, quota-friendly Telegram bridge for a Muse-style personal agent:
chat with your agent from Telegram, with near-instant replies and **zero
agent-token cost while idle**.

Architecture inspired by
[bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge);
this is an independent implementation written for one constraint that
project does not cover: **the real bot token must never exist in a file,
environment variable, or unit** — it stays in Muse's Secure Vault, and
every API call fetches a fresh credential surrogate that the egress layer
swaps for the real token.

## How it works

```
You ──Telegram──▶ daemon.py ──queue/requests/<id>.json──▶ hook (5s, no credentials)
                                                              │ wake only if a
                                                              ▼ request exists
You ◀─Telegram── daemon.py ◀──queue/replies/<id>.json── worker agent
```

- `daemon.py` long-polls `getUpdates` (20 s), queues messages from
  **one** recorded private chat as atomic files (`0700` dirs / `0600`
  files), dedupes by `update_id`, persists its offset, and sends reply
  files the worker drops in `queue/replies/`. It writes a heartbeat file
  only after a successful poll. Fixed commands (`/ping`, `/status`,
  `/help`, `/start`) are answered by the daemon itself, no model call.
  For ordinary messages it first sends a staged status message
  ("thinking… → checking… → writing…", edited every few seconds) and
  finally edits that same message into the reply. Photos and voice
  notes are downloaded into `media/` (20 MB cap, `0600`) and queued
  with `kind` + `media_path`. Every exchange is appended to
  `history.jsonl`.
- A lightweight hook script checks the queue every 5 seconds. Empty queue
  and fresh heartbeat → silent, no agent wakes, no quota spent. A request
  file → wake the worker, with the pending messages and the last 6
  exchanges in the wake payload. A heartbeat older than 2 minutes → wake the
  worker at most once per 4 minutes to relaunch the daemon (recovery after the
  VM/process dies). A reply parked in `queue/failed/` → wake once to
  report it.
- The worker agent claims requests (`requests/` → `processing/`), answers,
  and writes `queue/replies/<update_id>.json`. After a successful send the
  daemon itself moves the request to `queue/done/`, and the hook's
  stale-processing recovery never requeues a request whose reply already
  went out — an answered message cannot be answered twice. See
  `worker-prompt.example.md`.

## Security model

- **Token only in the vault.** Each API call fetches a fresh surrogate via
  `dynamic_credentials` and inserts it raw into
  `https://api.telegram.org/bot<surrogate>/<method>` (URL-quoting breaks
  the egress swap). Redirects are refused, so the credential can never be
  bounced to another host. Nothing secret is written to disk, logs, or
  environment. Hooks get no credentials at all.
- **One-chat allowlist.** Only the single configured private `chat_id` is
  queued; every other chat (including groups) is ignored while the offset
  still advances. Replies are validated against the same ID before
  sending; anything else is parked in `queue/failed/` unsent.
- **Small blast radius.** Text, photo and voice in; text out.
  `editMessageText` is used only on the bridge's own status message.
  No delete/pin/forward actions, no nonstandard rich-message API, no
  bot-menu changes. Media downloads are size-capped, redirect-free, and
  the `getFile` path is validated before use. Poison reply files are
  isolated instead of blocking the queue.
- **Plaintext queue.** Request/reply files are plaintext on disk by
  design (that is the queue). Permissions are restrictive; prune
  `queue/done/` and `queue/sent/` periodically and keep backups encrypted.

## Install

Requirements: Linux, Python 3.10+ (stdlib only), a Telegram bot from
@BotFather whose token is stored in Muse's Secure Vault as a custom
connector (here: `custom.telegram`, host `api.telegram.org`), and a Muse
runtime with hooks.

1. Copy this folder somewhere persistent, e.g. `~/workspace/telegram-bridge/`.
2. Configure your one allowed chat — copy `config.example.json` to
   `config.json`, put your numeric private chat ID in it, `chmod 600`.
   (Or set `TG_ALLOWED_CHAT_ID` in the daemon's launch environment.
   Never commit `config.json`.)
3. Start the daemon from an environment that has the egress proxy (a
   plain systemd service does **not** — verified: `getMe` fails there
   because the surrogate swap happens on the tool egress path):

   ```sh
   cd ~/workspace/telegram-bridge
   setsid nohup python3 daemon.py >> daemon.log 2>&1 < /dev/null &
   ```

   Check `daemon.log` for `getMe ok` and a fresh `heartbeat` file.
4. Register the queue hook (see `queue-hook.example.sh`) with a 5-second
   poll interval and the worker instruction from
   `worker-prompt.example.md`, adapted to your agent. Dry-run it first:
   empty queue must decide `silent`; a synthetic request file must decide
   `wake` (delete the synthetic file before enabling, or your agent will
   answer it).
5. Send your bot one message from Telegram and watch it round-trip.

**One poller per token.** Never run this daemon alongside another
`getUpdates` poller for the same bot — Telegram returns 409 and messages
get lost or duplicated. The daemon logs 409s and backs off, and its
heartbeat stops advancing, which is how the hook notices.

## Recovery and its limits

The daemon is a plain detached process; it does not survive VM
replacement. Recovery is the hook: within ~2 minutes of the heartbeat
going stale it wakes the worker agent, which relaunches the daemon from
an environment with egress access and verifies the heartbeat. Messages
sent meanwhile wait on Telegram's servers and are delivered against the
persisted offset — not lost, not replayed. If relaunch fails, the worker
should report it and may fall back to a slow scheduled poll; it must
never run both pollers at once.

## Configuration

| Setting | Where | Meaning |
|---|---|---|
| `allowed_chat_id` | `config.json` (0600, gitignored) | The one private chat allowed |
| `TG_ALLOWED_CHAT_ID` | launch env | Overrides `config.json` |
| `TG_BRIDGE_DIR` | launch env | Bridge directory (default `~/workspace/telegram-bridge`) |
| `TG_LEGACY_STATE` | launch env | Optional old state file with `last_update_id` to seed the offset on first run |
| `TG_BRIDGE_DRY_RUN=1` | launch env | Sender writes `sent/` with a `dry_run` marker instead of calling the API (tests) |

## Limitations (v2)

- Replies are text-only (no sending photos/voice yet); other file types
  are queued as `kind: "non_text"` so the worker can ask for text.
- No groups or multi-model routing.
- One owner, one chat, one bot. No groups, no multi-user.
- Reply latency is hook interval (5 s) + agent wake time, not zero.
- Queue and transcript files are plaintext; protect the directory.

## Tests

Offline, no network, no real token:

```sh
python3 tests/test_bridge.py
```

Covers offset seeding, allowlist rejection (other chat, group), dedupe,
atomic writes and permissions, photo/voice download and queueing, failed
downloads, fixed commands, staged-status placeholder editing with
fallback, history appends, answered-request closing (no duplicate
requeue), non-text queueing, dry-run sending, poison replies, and send
retry/success against a mock. 47 checks, all offline.

## License

MIT — see [LICENSE](LICENSE).
