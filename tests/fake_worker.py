"""Stands in for tagger_worker.py: same stdout protocol, no bot.py/beets."""
import json
import sys
import time

print("WORKER_LOADING", flush=True)
print("WORKER_READY", flush=True)
for line in sys.stdin:
    if not line.strip():
        continue
    src = json.loads(line)["src"]
    print("Sending event: import_task_created", flush=True)
    for i in range(3):
        print("step %d" % i, flush=True)
    if "SLOW" in src:
        time.sleep(30)
    ok = "FAIL" not in src
    print("__RESULT__ " + json.dumps({"ok": ok, "matched_pass": "hybrid"} if ok else {"ok": False, "error": "boom"}),
          flush=True)
