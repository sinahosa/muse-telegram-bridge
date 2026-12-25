#!/usr/bin/env python3
"""Telegram bridge daemon for a Muse-style agent (@YourBot).

Long-polls getUpdates, queues text messages from the one recorded private
chat as files, and sends reply files the worker agent drops in queue/replies.
The real bot token never touches disk: every API call fetches a fresh
Secure Vault surrogate via dynamic_credentials and inserts it raw into the
URL (quoting breaks the egress swap), refusing redirects — same approved
pattern used by Muse custom-connector helpers.

Text only (v1). No delete/edit/pin/forward, no rich API, no menu changes.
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
LEGACY_STATE = os.environ.get("TG_LEGACY_STATE", "")
CONFIG_FILE = os.path.join(BASE, "config.json")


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


def api_call(method, payload=None, timeout=35):
    """One Bot API call; surrogate fetched fresh, never stored."""
    surrogate = str(
        dynamic_credential_entry("custom.telegram", "access_token")["surrogate"]
    ).strip()
    url = f"https://{HOST}/bot{surrogate}/{method}"
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=timeout) as resp:
        return read_json_response(resp)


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


def handle_update(update):
    """Queue the owner's message; ignore every other chat. Returns True if queued."""
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("id") != ALLOWED_CHAT_ID or chat.get("type") != "private":
        return False
    update_id = update["update_id"]
    if request_seen(update_id):
        return False
    text = msg.get("text")
    atomic_write_json(os.path.join(DIRS["requests"], f"{update_id}.json"), {
        "update_id": update_id,
        "chat_id": ALLOWED_CHAT_ID,
        "message_id": msg.get("message_id"),
        "date": msg.get("date"),
        "text": text,
        "kind": "text" if isinstance(text, str) else "non_text",
    })
    log(f"queued update {update_id} kind={'text' if text else 'non_text'}")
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
                handle_update(update)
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


def send_reply_file(path, call=api_call):
    """Send one reply file. Returns 'sent', 'failed' (poison), or 'retry'."""
    name = os.path.basename(path)
    try:
        with open(path) as fh:
            reply = json.load(fh)
        chat_id = reply["chat_id"]
        text = reply["text"]
        if chat_id != ALLOWED_CHAT_ID or not isinstance(text, str) \
                or not (1 <= len(text) <= 4096):
            raise ValueError("reply failed allowlist/shape check")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log(f"poison reply {name}: {exc}")
        os.replace(path, os.path.join(DIRS["failed"], name))
        return "failed"
    if DRY_RUN:
        reply["dry_run"] = True
        atomic_write_json(os.path.join(DIRS["sent"], name), reply)
        os.unlink(path)
        return "sent"
    try:
        result = call("sendMessage", {"chat_id": chat_id, "text": text})
        if not result.get("ok"):
            raise RuntimeError(str(result.get("description")))
    except Exception as exc:
        log(f"send {name} failed: {type(exc).__name__}: {exc}")
        return "retry"
    reply["sent_message_id"] = (result.get("result") or {}).get("message_id")
    atomic_write_json(os.path.join(DIRS["sent"], name), reply)
    os.unlink(path)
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
    for path in [BASE, QUEUE, *DIRS.values()]:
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
