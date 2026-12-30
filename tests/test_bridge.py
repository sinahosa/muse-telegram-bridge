#!/usr/bin/env python3
"""Offline tests: no network, no real token. Run: python3 tests/test_bridge.py"""
import importlib
import json
import os
import stat
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="tg-bridge-test-")
os.environ["TG_BRIDGE_DIR"] = TMP
os.environ["TG_BRIDGE_DRY_RUN"] = "1"
os.environ["TG_ALLOWED_CHAT_ID"] = "424242"
os.environ["TG_LEGACY_STATE"] = os.path.expanduser(
    "~/workspace/goals/goal-7/hidden_files/telegram-state.json")
sys.path.insert(0, os.path.expanduser("~/workspace/telegram-bridge"))
import daemon  # noqa: E402

for path in [daemon.BASE, daemon.QUEUE, *daemon.DIRS.values()]:
    os.makedirs(path, mode=0o700, exist_ok=True)

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)


# Offset seeding from legacy state (last_update_id 324592744 -> offset +1)
state = daemon.load_state()
check("offset seeded from legacy state", state["offset"] == 324592745)

# Allowlist: Sina private chat queued; other chat / group ignored
sina = {"update_id": 900001, "message": {"message_id": 1, "date": 1,
        "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "private"},
        "text": "سلام"}}
other = {"update_id": 900002, "message": {"message_id": 2, "date": 1,
         "chat": {"id": 999, "type": "private"}, "text": "hi"}}
group = {"update_id": 900003, "message": {"message_id": 3, "date": 1,
         "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "group"},
         "text": "hi"}}
check("sina message queued", daemon.handle_update(sina) is True)
check("other chat ignored", daemon.handle_update(other) is False)
check("group ignored", daemon.handle_update(group) is False)

# Dedupe: same update again not re-queued
check("dedupe same update_id", daemon.handle_update(sina) is False)

# Atomic file + permissions
req = os.path.join(daemon.DIRS["requests"], "900001.json")
check("request file exists", os.path.exists(req))
check("request file 0600", stat.S_IMODE(os.stat(req).st_mode) == 0o600)
with open(req) as fh:
    check("request content", json.load(fh)["text"] == "سلام")
check("no tmp leftovers",
      not [n for n in os.listdir(daemon.DIRS["requests"]) if ".tmp" in n])

# Photo from Sina: largest size downloaded (mock), queued with media_path
sent_calls = []


def mock_call(method, payload=None, timeout=35):
    sent_calls.append((method, payload))
    return {"ok": True, "result": {"message_id": 555}}


def mock_download(file_id, dest, call=None):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as fh:
        fh.write(b"\xff\xd8fake-jpeg")
    return dest


photo = {"update_id": 900004, "message": {"message_id": 4, "date": 1,
         "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "private"},
         "caption": "این چیه؟",
         "photo": [{"file_id": "small"}, {"file_id": "big", "width": 800}]}}
check("photo queued", daemon.handle_update(
    photo, call=mock_call, download=mock_download) is True)
with open(os.path.join(daemon.DIRS["requests"], "900004.json")) as fh:
    entry = json.load(fh)
check("photo kind", entry["kind"] == "photo")
check("photo media_path exists",
      entry["media_path"].endswith("900004-photo.jpg")
      and os.path.exists(entry["media_path"]))
check("photo caption is text", entry["text"] == "این چیه؟")
check("photo placeholder recorded", entry["placeholder_message_id"] == 555)
check("status message sent first",
      sent_calls and sent_calls[0][0] == "sendMessage")

# Voice from Sina: downloaded and queued as voice
voice = {"update_id": 900005, "message": {"message_id": 5, "date": 1,
         "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "private"},
         "voice": {"file_id": "v1", "duration": 3}}}
check("voice queued", daemon.handle_update(
    voice, call=mock_call, download=mock_download) is True)
with open(os.path.join(daemon.DIRS["requests"], "900005.json")) as fh:
    entry = json.load(fh)
check("voice kind + path", entry["kind"] == "voice"
      and entry["media_path"].endswith("900005-voice.oga"))

# Media download failure: not queued, placeholder edited to the error
def bad_download(file_id, dest, call=None):
    raise OSError("network down")


sent_calls.clear()
photo2 = {"update_id": 900006, "message": {"message_id": 6, "date": 1,
          "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "private"},
          "photo": [{"file_id": "big"}]}}
check("failed download not queued", daemon.handle_update(
    photo2, call=mock_call, download=bad_download) is False)
check("failed download error edited in",
      any(m == "editMessageText" for m, _ in sent_calls))

# Fixed commands: answered by daemon, never queued
for cmd in ("/ping", "/status", "/help", "/start"):
    sent_calls.clear()
    upd = {"update_id": 900100 + len(cmd), "message": {
        "message_id": 7, "date": 1,
        "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "private"},
        "text": cmd}}
    check(f"fixed {cmd} not queued",
          daemon.handle_update(upd, call=mock_call) is False)
    check(f"fixed {cmd} answered",
          len(sent_calls) == 1 and sent_calls[0][0] == "sendMessage"
          and sent_calls[0][1]["chat_id"] == daemon.ALLOWED_CHAT_ID)

# Fixed command from a stranger: silence
sent_calls.clear()
stranger = {"update_id": 900120, "message": {"message_id": 8, "date": 1,
            "chat": {"id": 999, "type": "private"}, "text": "/ping"}}
check("stranger /ping ignored",
      daemon.handle_update(stranger, call=mock_call) is False
      and sent_calls == [])

# Unsupported non-text still queued as non_text (compat)
sticker = {"update_id": 900007, "message": {"message_id": 9, "date": 1,
           "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "private"},
           "sticker": {"file_id": "s"}}}
check("non-text queued", daemon.handle_update(sticker) is True)
with open(os.path.join(daemon.DIRS["requests"], "900007.json")) as fh:
    check("non-text kind", json.load(fh)["kind"] == "non_text")

# Sender dry-run: valid reply -> sent/ with dry_run marker, no API call
reply_path = os.path.join(daemon.DIRS["replies"], "900001.json")
daemon.atomic_write_json(reply_path,
                         {"chat_id": daemon.ALLOWED_CHAT_ID, "text": "سلام"})


def boom(*a, **k):
    raise AssertionError("API must not be called in dry-run")


check("dry-run send", daemon.send_reply_file(reply_path, call=boom) == "sent")
with open(os.path.join(daemon.DIRS["sent"], "900001.json")) as fh:
    check("dry-run marker", json.load(fh).get("dry_run") is True)

# Poison replies: wrong chat and broken JSON -> failed/, never sent
bad = os.path.join(daemon.DIRS["replies"], "bad1.json")
daemon.atomic_write_json(bad, {"chat_id": 999, "text": "hi"})
check("wrong-chat reply poisoned",
      daemon.send_reply_file(bad, call=boom) == "failed")
broken = os.path.join(daemon.DIRS["replies"], "bad2.json")
with open(broken, "w") as fh:
    fh.write("{not json")
check("broken reply poisoned",
      daemon.send_reply_file(broken, call=boom) == "failed")
check("failed dir holds both",
      sorted(os.listdir(daemon.DIRS["failed"])) == ["bad1.json", "bad2.json"])

# Send failure -> retry (file stays), success via mock -> sent with message id
os.environ.pop("TG_BRIDGE_DRY_RUN")
importlib.reload(daemon)
daemon.DRY_RUN = False
retry_path = os.path.join(daemon.DIRS["replies"], "900010.json")
daemon.atomic_write_json(retry_path,
                         {"chat_id": daemon.ALLOWED_CHAT_ID, "text": "تست"})


def fail_call(method, payload=None, timeout=35):
    raise OSError("network down")


check("send failure retries",
      daemon.send_reply_file(retry_path, call=fail_call) == "retry")
check("retry file stays queued", os.path.exists(retry_path))


def ok_call(method, payload=None, timeout=35):
    assert method == "sendMessage"
    assert payload["chat_id"] == daemon.ALLOWED_CHAT_ID
    return {"ok": True, "result": {"message_id": 777}}


check("mock send succeeds",
      daemon.send_reply_file(retry_path, call=ok_call) == "sent")
with open(os.path.join(daemon.DIRS["sent"], "900010.json")) as fh:
    check("sent message id recorded", json.load(fh)["sent_message_id"] == 777)

# Reply edits the staged status message into the answer
edit_calls = []


def edit_call(method, payload=None, timeout=35):
    edit_calls.append((method, payload))
    return {"ok": True, "result": {"message_id": payload["message_id"]}}


reply2 = os.path.join(daemon.DIRS["replies"], "900004.json")
daemon.atomic_write_json(reply2, {"chat_id": daemon.ALLOWED_CHAT_ID,
                                  "text": "یه عکس تسته"})
check("reply edits placeholder",
      daemon.send_reply_file(reply2, call=edit_call) == "sent")
check("edit targeted placeholder 555",
      edit_calls[0][0] == "editMessageText"
      and edit_calls[0][1]["message_id"] == 555
      and edit_calls[0][1]["text"] == "یه عکس تسته")
check("status-done marker written", daemon._status_finished(900004))

# Edit refused -> falls back to a fresh sendMessage
fallback_calls = []


def edit_fail_call(method, payload=None, timeout=35):
    fallback_calls.append(method)
    if method == "editMessageText":
        return {"ok": False, "description": "message to edit not found"}
    return {"ok": True, "result": {"message_id": 888}}


reply3 = os.path.join(daemon.DIRS["replies"], "900005.json")
daemon.atomic_write_json(reply3, {"chat_id": daemon.ALLOWED_CHAT_ID,
                                  "text": "ویست رو شنیدم"})
check("edit failure falls back to send",
      daemon.send_reply_file(reply3, call=edit_fail_call) == "sent")
check("fallback order", fallback_calls == ["editMessageText", "sendMessage"])

# History: exchanges appended for the hook's last-6 payload
with open(daemon.HISTORY_FILE, encoding="utf-8") as fh:
    history = [json.loads(line) for line in fh if line.strip()]
check("history has photo exchange",
      any(h["update_id"] == 900004 and h["reply_text"] == "یه عکس تسته"
          and h["text"] == "این چیه؟" for h in history))
check("history has voice exchange",
      any(h["update_id"] == 900005 for h in history))

# Sent reply closes the claimed request itself: no stale-processing
# recovery can requeue an already-answered message for a duplicate.
check("answered request moved to done",
      os.path.exists(os.path.join(daemon.DIRS["done"], "900004.json"))
      and not os.path.exists(
          os.path.join(daemon.DIRS["processing"], "900004.json")))

print(f"\n{len(failures)} failures; tmp={TMP}")
raise SystemExit(1 if failures else 0)
