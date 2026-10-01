"""Persistent tagger worker: imports the heavy bot.py pipeline once and keeps
it resident in RAM, then processes jobs from stdin line by line.

This removes the ~1min per-job import penalty on a Pi 1 (aiogram + bot +
beets imports happen once per Flask restart instead of once per file).

Protocol, UTF-8 lines on stdout (run with ``python3 -u``):
  WORKER_LOADING            - imports starting
  WORKER_READY              - ready, send jobs
  <anything else>           - live log for the current job
  __RESULT__ {"ok": true, "matched_pass": ..., "copied_from": ...}
  __RESULT__ {"ok": false, "error": ...}

Jobs in, one JSON object per stdin line:
  {"id": "<jobid>", "src": "/abs/path/to/file.flac"}
"""

import asyncio
import json
import logging
import shutil
import sys
import traceback
from pathlib import Path

AUDIO_EXTS = (".flac", ".mp3", ".m4a", ".ogg", ".wav")


def _emit(msg=""):
    print(msg, flush=True)


# bot.py only configures logging under __main__, so attach our own handler
# to stream its log.info progress lines to the web UI live.
_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(logging.Formatter("[%(name)s] %(message)s"))
for _name in ("tagger_bot", "beets"):
    _logger = logging.getLogger(_name)
    _logger.addHandler(_handler)
    _logger.setLevel(logging.INFO)

_emit("WORKER_LOADING")
from bot import run_tagging_pipeline  # noqa: E402  (heavy: ~1min on Pi 1)
_emit("WORKER_READY")


async def _process(src_str):
    src = Path(src_str)
    work_root = Path.cwd() / "bot_work"
    incoming = work_root / "incoming"
    processed = work_root / "processed"
    if work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)
    incoming.mkdir(parents=True, exist_ok=True)
    processed.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, incoming / src.name)
    result = await run_tagging_pipeline(
        work_root, original_filename=src.name, verbose_all=True)
    _emit(result.get("log", ""))
    _emit("[matched_pass] %s" % (result.get("matched_pass"),))
    # manual_fallback organizes output into Artist/Album subdirs, so the
    # enriched file is rarely at processed/<original name> — search for it.
    outs = sorted(
        p for p in processed.rglob("*")
        if p.is_file() and p.suffix.lower() in AUDIO_EXTS
    )
    copied = None
    if outs:
        shutil.copy2(outs[0], src)
        copied = str(outs[0].relative_to(processed))
        _emit("[copy-back] enriched file saved from %s" % copied)
    else:
        _emit("[warn] pipeline produced no output file; original left untouched")
    return {"matched_pass": result.get("matched_pass"), "copied_from": copied}


def _main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            _emit('__RESULT__ {"ok": false, "error": "bad request"}')
            continue
        try:
            res = asyncio.run(_process(req["src"]))
            _emit("__RESULT__ " + json.dumps({"ok": True, **res}))
        except Exception as exc:  # keep worker alive for the next job
            traceback.print_exc()
            _emit("__RESULT__ " + json.dumps({"ok": False, "error": str(exc)}))


if __name__ == "__main__":
    _main()
