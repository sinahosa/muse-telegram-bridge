#!/usr/bin/env python3
"""Telegram bridge daemon for a Muse-style agent (@YourBot).

Long-polls getUpdates, queues messages from the one recorded private
chat as files, and sends reply files the worker agent drops in
queue/replies. The real bot token never touches disk: every API call
fetches a fresh Secure Vault surrogate via dynamic_credentials and
inserts it raw into the URL (quoting breaks the egress swap), refusing
redirects — same approved pattern as
~/workspace/custom-connectors/custom.telegram/bin/telegram.py.

v2 ideas (own implementation, adapted from a community tutorial):
fixed commands answered here with no model call (/ping /status /help
/start), a staged status message that is edited as work progresses and
finally edited into the reply, photo/voice download into media/ with
media_path on the queued request, and a history.jsonl the hook can
hand to the worker (last 6 exchanges). Allowlist is rechecked before
every send. No group chats, no delete/pin/forward, no menu changes;
editMessageText is used only on the bridge's own status message.
"""
import fcntl
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry, read_json_response

HOST = "api.telegram.org"
BASE = os.environ.get(
    "TG_BRIDGE_DIR", os.path.expanduser("~/workspace/telegram-bridge")
)
QUEUE = os.path.join(BASE, "queue")
DIRS = {name: os.path.join(QUEUE, name)
        for name in ("requests", "processing", "replies", "sent", "failed", "done")}
STATE_FILE = os.path.join(BASE, "state.json")
HEARTBEAT_FILE = os.path.join(BASE, "heartbeat")
LOG_FILE = os.path.join(BASE, "daemon.log")
HISTORY_FILE = os.path.join(BASE, "history.jsonl")
MEDIA_DIR = os.path.join(BASE, "media")
STATUS_DONE_DIR = os.path.join(BASE, "status-done")
LEGACY_STATE = os.environ.get("TG_LEGACY_STATE", "")
CONFIG_FILE = os.path.join(BASE, "config.json")
STARTED_AT = time.time()
MAX_MEDIA_BYTES = 20 * 1024 * 1024
STATUS_STAGE_SECS = float(os.environ.get("TG_STATUS_STAGE_SECS", "3.5"))


def _load_allowed_chat_id():
    """The single private chat allowed to use the bridge.

    From TG_ALLOWED_CHAT_ID env or config.json {"allowed_chat_id": ...}
    (config.json is gitignored; never commit a real ID)."""
    env = os.environ.get("TG_ALLOWED_CHAT_ID")
    if env:
        return int(env)
    try:
        with open(CONFIG_FILE) as fh:
            return int(json.load(fh)["allowed_chat_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


ALLOWED_CHAT_ID = _load_allowed_chat_id()
DRY_RUN = os.environ.get("TG_BRIDGE_DRY_RUN") == "1"
POLL_TIMEOUT = 20

_stop = threading.Event()


def log(msg):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}\n"
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1_000_000:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(line)
    except OSError:
        pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _surrogate():
    return str(
        dynamic_credential_entry("custom.telegram", "access_token")["surrogate"]
    ).strip()


def api_call(method, payload=None, timeout=35):
    """One Bot API call; surrogate fetched fresh, never stored."""
    url = f"https://{HOST}/bot{_surrogate()}/{method}"
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=timeout) as resp:
        return read_json_response(resp)


def download_media(file_id, dest, call=api_call):
    """getFile + download to dest (0600, size-capped, no redirects).

    Returns dest on success, raises on any failure. The file_path from
    Telegram is validated as a plain relative path before use."""
    info = call("getFile", {"file_id": file_id}, timeout=30)
    if not info.get("ok"):
        raise RuntimeError(f"getFile not ok: {info.get('description')}")
    file_path = (info.get("result") or {}).get("file_path") or ""
    if not file_path or file_path.startswith("/") or ".." in file_path.split("/"):
        raise RuntimeError("suspicious file_path from getFile")
    url = f"https://{HOST}/file/bot{_surrogate()}/{file_path}"
    request = urllib.request.Request(url)
    os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
    tmp = f"{dest}.tmp{os.getpid()}.{threading.get_ident()}"
    total = 0
    try:
        with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=60) as resp:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_MEDIA_BYTES:
                        raise RuntimeError("media exceeds size cap")
                    fh.write(chunk)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return dest


def atomic_write_json(path, obj):
    tmp = f"{path}.tmp{os.getpid()}.{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(obj, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as fh:
            return json.load(fh)
    offset = 0
    if LEGACY_STATE:
        try:
            with open(LEGACY_STATE) as fh:
                offset = int(json.load(fh)["last_update_id"]) + 1
        except (OSError, ValueError, KeyError):
            pass
    state = {"offset": offset}
    atomic_write_json(STATE_FILE, state)
    log(f"state seeded offset={offset}")
    return state


def save_state(state):
    atomic_write_json(STATE_FILE, state)


def touch_heartbeat():
    fd = os.open(HEARTBEAT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(str(int(time.time())))


def request_seen(update_id):
    name = f"{update_id}.json"
    return any(os.path.exists(os.path.join(DIRS[d], name))
               for d in ("requests", "processing", "done"))


def pending_count():
    total = 0
    for d in ("requests", "processing"):
        try:
            total += sum(1 for n in os.listdir(DIRS[d]) if n.endswith(".json"))
        except OSError:
            pass
    return total


def _send(chat_id, text, call):
    """Send only to the allowlisted chat; rechecked here, every time."""
    if chat_id != ALLOWED_CHAT_ID:
        raise ValueError("send blocked: chat not allowlisted")
    return call("sendMessage", {"chat_id": chat_id, "text": text}, timeout=15)


HELP_TEXT = (
    "سلام 👋 این بات فقط واسه چت خصوصی خودته قفله.\n"
    "/ping — تست زنده بودن پل\n"
    "/status — وضعیت پل و صف\n"
    "/help — همین راهنما\n"
    "پیام عادی، عکس یا ویس بفرست تا جواب بدم."
)

FIXED_COMMANDS = ("/ping", "/status", "/help", "/start")


def fixed_command_reply(command):
    if command == "/ping":
        return "🏓 پونگ! پل زنده‌ست."
    if command == "/status":
        uptime = int(time.time() - STARTED_AT)
        return (f"📊 پل فعاله؛ آپتایم {uptime // 60} دقیقه، "
                f"{pending_count()} پیام در صف.")
    return HELP_TEXT


# Staged status text per kind; first stage is sent immediately, the
# rest replace it every STATUS_STAGE_SECS until the reply lands.
STATUS_STAGES = {
    "text": ["🤔 دارم فکر می‌کنم...", "🔎 پیامت رو بررسی می‌کنم...",
             "✍️ دارم جواب رو می‌نویسم..."],
    "photo": ["📥 عکس رو می‌گیرم...", "👀 دارم عکس رو می‌بینم...",
              "✍️ دارم جواب رو می‌نویسم..."],
    "voice": ["📥 ویس رو می‌گیرم...", "🎙️ دارم گوش می‌دم...",
              "✍️ دارم جواب رو می‌نویسم..."],
}


def _status_finished(update_id):
    if os.path.exists(os.path.join(STATUS_DONE_DIR, str(update_id))):
        return True
    name = f"{update_id}.json"
    return any(os.path.exists(os.path.join(DIRS[d], name))
               for d in ("done", "sent", "failed"))


def _mark_status_done(update_id):
    try:
        os.makedirs(STATUS_DONE_DIR, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(STATUS_DONE_DIR, str(update_id)),
                     os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        # Prune markers older than a day so the dir stays small.
        cutoff = time.time() - 86400
        for name in os.listdir(STATUS_DONE_DIR):
            path = os.path.join(STATUS_DONE_DIR, name)
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)
    except OSError:
        pass


def _edit_status(chat_id, message_id, text, call):
    if chat_id != ALLOWED_CHAT_ID or not message_id:
        return False
    try:
        result = call("editMessageText",
                      {"chat_id": chat_id, "message_id": message_id,
                       "text": text}, timeout=15)
        return bool(result.get("ok"))
    except Exception:
        return False


def _status_thread(update_id, chat_id, message_id, stages, call):
    for stage in stages[1:]:
        if _stop.wait(STATUS_STAGE_SECS):
            return
        if _status_finished(update_id):
            return
        _edit_status(chat_id, message_id, stage, call)


def _classify(msg):
    """Return (kind, media_obj, suffix) for a message."""
    if msg.get("photo"):
        return "photo", msg["photo"][-1], ".jpg"  # largest size last
    doc = msg.get("document") or {}
    if str(doc.get("mime_type", "")).startswith("image/"):
        return "photo", doc, ".jpg"
    if msg.get("voice"):
        return "voice", msg["voice"], ".oga"
    if msg.get("audio"):
        return "voice", msg["audio"], ".mp3"
    if isinstance(msg.get("text"), str):
        return "text", None, None
    return "non_text", None, None


def handle_update(update, call=api_call, download=download_media):
    """Queue the owner's message; ignore every other chat.

    Returns True if queued, False if ignored, answered as a fixed
    command, or dropped after a media download failure."""
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("id") != ALLOWED_CHAT_ID or chat.get("type") != "private":
        return False
    sender_id = (msg.get("from") or {}).get("id")
    if sender_id is not None and sender_id != ALLOWED_CHAT_ID:
        return False
    update_id = update["update_id"]
    if request_seen(update_id):
        return False

    text = msg.get("text") if isinstance(msg.get("text"), str) else None
    caption = msg.get("caption") if isinstance(msg.get("caption"), str) else None

    # Fixed commands: answered by the daemon itself, no model, no queue.
    if text:
        command = text.strip().split()[0].split("@")[0].lower() \
            if text.strip() else ""
        if command in FIXED_COMMANDS:
            if DRY_RUN and call is api_call:
                log(f"fixed command {command} update {update_id} (dry-run)")
                return False
            try:
                _send(ALLOWED_CHAT_ID, fixed_command_reply(command), call)
                log(f"fixed command {command} update {update_id}")
            except Exception as exc:
                log(f"fixed command {command} failed: {type(exc).__name__}: {exc}")
            return False

    kind, media_obj, suffix = _classify(msg)
    placeholder_id = None
    if kind in STATUS_STAGES and not (DRY_RUN and call is api_call):
        try:
            sent = _send(ALLOWED_CHAT_ID, STATUS_STAGES[kind][0], call)
            if sent.get("ok"):
                placeholder_id = (sent.get("result") or {}).get("message_id")
        except Exception as exc:
            log(f"status send failed update {update_id}: {exc}")

    media_path = None
    media_meta = {}
    if media_obj is not None:
        dest = os.path.join(MEDIA_DIR, f"{update_id}-{kind}{suffix}")
        try:
            if DRY_RUN and download is download_media:
                raise RuntimeError("dry-run: media download skipped")
            download(media_obj["file_id"], dest, call)
            media_path = dest
            media_meta = {k: media_obj.get(k) for k in
                          ("width", "height", "duration", "mime_type",
                           "file_size") if media_obj.get(k) is not None}
        except Exception as exc:
            log(f"{kind} download failed update {update_id}: {exc}")
            note = ("⚠️ دانلود عکس نشد؛ یه بار دیگه بفرست." if kind == "photo"
                    else "⚠️ دانلود ویس نشد؛ یه بار دیگه بفرست.")
            if placeholder_id:
                _edit_status(ALLOWED_CHAT_ID, placeholder_id, note, call)
                _mark_status_done(update_id)
            elif not (DRY_RUN and call is api_call):
                try:
                    _send(ALLOWED_CHAT_ID, note, call)
                except Exception:
                    pass
            return False

    atomic_write_json(os.path.join(DIRS["requests"], f"{update_id}.json"), {
        "update_id": update_id,
        "chat_id": ALLOWED_CHAT_ID,
        "message_id": msg.get("message_id"),
        "date": msg.get("date"),
        "text": text if text is not None else caption,
        "kind": kind,
        "media_path": media_path,
        "media_meta": media_meta,
        "placeholder_message_id": placeholder_id,
        "received_at": int(time.time()),
    })
    log(f"queued update {update_id} kind={kind}")
    if placeholder_id:
        threading.Thread(
            target=_status_thread,
            args=(update_id, ALLOWED_CHAT_ID, placeholder_id,
                  STATUS_STAGES[kind], call),
            daemon=True).start()
    return True


def poll_loop(call=api_call):
    state = load_state()
    backoff = 2
    while not _stop.is_set():
        try:
            result = call("getUpdates", {
                "offset": state["offset"],
                "timeout": POLL_TIMEOUT,
                "allowed_updates": ["message"],
            }, timeout=POLL_TIMEOUT + 15)
            if not result.get("ok"):
                raise RuntimeError(f"getUpdates not ok: {result.get('description')}")
            touch_heartbeat()
            backoff = 2
            for update in result.get("result", []):
                uid = update.get("update_id")
                if not isinstance(uid, int) or uid < state["offset"]:
                    continue
                try:
                    handle_update(update, call)
                except Exception as exc:
                    log(f"handle update {uid} error {type(exc).__name__}: {exc}")
                state["offset"] = uid + 1
                save_state(state)
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                log("409 conflict: another poller is running; waiting 30s")
                _stop.wait(30)
            elif exc.code == 429:
                retry = 10
                try:
                    retry = int(json.loads(exc.read().decode())
                                .get("parameters", {}).get("retry_after", 10))
                except Exception:
                    pass
                log(f"429 rate limited; waiting {retry}s")
                _stop.wait(min(retry, 120))
            else:
                log(f"poll HTTP {exc.code}; backoff {backoff}s")
                _stop.wait(backoff)
                backoff = min(backoff * 2, 60)
        except Exception as exc:  # network, authd, malformed: retry, no heartbeat
            log(f"poll error {type(exc).__name__}: {exc}; backoff {backoff}s")
            _stop.wait(backoff)
            backoff = min(backoff * 2, 60)


def _find_request(update_id):
    """Locate the queued request for an update (for placeholder/history)."""
    if update_id is None:
        return {}
    name = f"{update_id}.json"
    for d in ("processing", "requests", "done"):
        path = os.path.join(DIRS[d], name)
        try:
            with open(path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            continue
    return {}


def _complete_request(update_id):
    """Move a claimed request to done/ once its reply is sent.

    The worker is supposed to do this, but if it dies or forgets, the
    hook's stale-processing recovery would requeue an already-answered
    message and the owner would get a duplicate reply. The daemon is
    the one place that knows the reply really went out, so it closes
    the request itself."""
    if update_id is None:
        return
    name = f"{update_id}.json"
    for d in ("processing", "requests"):
        src = os.path.join(DIRS[d], name)
        try:
            os.replace(src, os.path.join(DIRS["done"], name))
            return
        except OSError:
            continue


def append_history(entry):
    try:
        fd = os.open(HISTORY_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        log(f"history append failed: {exc}")


def send_reply_file(path, call=api_call):
    """Send one reply file. Returns 'sent', 'failed' (poison), or 'retry'."""
    name = os.path.basename(path)
    try:
        with open(path) as fh:
            reply = json.load(fh)
        chat_id = reply["chat_id"]
        text = reply["text"]
        # Allowlist recheck immediately before sending, whatever the
        # worker wrote: only the one recorded private chat, ever.
        if chat_id != ALLOWED_CHAT_ID or not isinstance(text, str) \
                or not (1 <= len(text) <= 4096):
            raise ValueError("reply failed allowlist/shape check")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log(f"poison reply {name}: {exc}")
        os.replace(path, os.path.join(DIRS["failed"], name))
        return "failed"

    update_id = reply.get("update_id")
    if update_id is None and name[:-5].isdigit():
        update_id = int(name[:-5])
    request = _find_request(update_id)
    placeholder_id = reply.get("placeholder_message_id") \
        or request.get("placeholder_message_id")

    if DRY_RUN:
        reply["dry_run"] = True
        atomic_write_json(os.path.join(DIRS["sent"], name), reply)
        os.unlink(path)
        if update_id is not None:
            _mark_status_done(update_id)
        append_history({
            "update_id": update_id, "kind": request.get("kind"),
            "text": request.get("text"), "reply_text": text,
            "processed_at": int(time.time())})
        _complete_request(update_id)
        return "sent"

    # Stop staged status edits before the final answer lands, then
    # edit the status message into the reply; fall back to a fresh
    # message if the edit is refused (e.g. message too old).
    if update_id is not None:
        _mark_status_done(update_id)
    result = None
    try:
        if placeholder_id and _edit_status(chat_id, placeholder_id, text, call):
            result = {"ok": True, "result": {"message_id": placeholder_id}}
        else:
            result = _send(chat_id, text, call)
            if not result.get("ok"):
                raise RuntimeError(str(result.get("description")))
    except Exception as exc:
        log(f"send {name} failed: {type(exc).__name__}: {exc}")
        return "retry"
    reply["sent_message_id"] = (result.get("result") or {}).get("message_id")
    atomic_write_json(os.path.join(DIRS["sent"], name), reply)
    os.unlink(path)
    append_history({
        "update_id": update_id, "kind": request.get("kind"),
        "text": request.get("text"), "reply_text": text,
        "processed_at": int(time.time())})
    _complete_request(update_id)
    log(f"sent reply {name}")
    return "sent"


def sender_loop(call=api_call):
    attempts = {}
    while not _stop.is_set():
        try:
            names = sorted(n for n in os.listdir(DIRS["replies"])
                           if n.endswith(".json"))
        except OSError:
            names = []
        for name in names:
            outcome = send_reply_file(os.path.join(DIRS["replies"], name), call)
            if outcome == "retry":
                attempts[name] = attempts.get(name, 0) + 1
                if attempts[name] >= 5:
                    log(f"reply {name} parked in failed/ after 5 attempts")
                    try:
                        os.replace(os.path.join(DIRS["replies"], name),
                                   os.path.join(DIRS["failed"], name))
                    except OSError:
                        pass
                    attempts.pop(name, None)
                else:
                    _stop.wait(min(2 ** attempts[name], 30))
            else:
                attempts.pop(name, None)
        _stop.wait(1)


def main():
    if not ALLOWED_CHAT_ID:
        print("set TG_ALLOWED_CHAT_ID or config.json allowed_chat_id first")
        return 2
    for path in [BASE, QUEUE, MEDIA_DIR, STATUS_DONE_DIR, *DIRS.values()]:
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    lock_fd = os.open(os.path.join(BASE, "daemon.lock"),
                      os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another bridge daemon already holds the lock; exiting")
        return 1
    signal.signal(signal.SIGTERM, lambda *_: _stop.set())
    signal.signal(signal.SIGINT, lambda *_: _stop.set())
    me = api_call("getMe")
    username = (me.get("result") or {}).get("username")
    log(f"daemon starting; getMe ok username={username} dry_run={DRY_RUN}")
    print(f"bridge daemon up: @{username}")
    sender = threading.Thread(target=sender_loop, daemon=True)
    sender.start()
    poll_loop()
    log("daemon stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
