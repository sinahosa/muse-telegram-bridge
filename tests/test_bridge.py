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
_legacy = os.path.join(TMP, "legacy-state.json")
with open(_legacy, "w") as fh:
    json.dump({"last_update_id": 324592744}, fh)
os.environ["TG_LEGACY_STATE"] = _legacy
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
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

# Allowlist: owner private chat queued; other chat / group ignored
sina = {"update_id": 900001, "message": {"message_id": 1, "date": 1,
        "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "private"},
        "text": "سلام"}}
other = {"update_id": 900002, "message": {"message_id": 2, "date": 1,
         "chat": {"id": 999, "type": "private"}, "text": "hi"}}
group = {"update_id": 900003, "message": {"message_id": 3, "date": 1,
         "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "group"},
         "text": "hi"}}
check("owner message queued", daemon.handle_update(sina) is True)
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

# Non-text from owner queued as non_text (media is v2)
photo = {"update_id": 900004, "message": {"message_id": 4, "date": 1,
         "chat": {"id": daemon.ALLOWED_CHAT_ID, "type": "private"},
         "photo": [{"file_id": "x"}]}}
check("non-text queued", daemon.handle_update(photo) is True)
with open(os.path.join(daemon.DIRS["requests"], "900004.json")) as fh:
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

print(f"\n{len(failures)} failures; tmp={TMP}")
raise SystemExit(1 if failures else 0)
