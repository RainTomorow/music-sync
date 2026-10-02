"""Persistent tagger worker: imports the heavy bot.py pipeline once and keeps
it resident in RAM, then processes jobs from stdin line by line.

This removes the per-job import penalty on a Pi 1 (bot + beets imports happen
once per worker start instead of once per file). The worker exits after
IDLE_EXIT_SECONDS without jobs to free its RAM; app.py respawns it on demand.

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
import os
import queue
import re
import shutil
import sys
import threading
import traceback
import unicodedata
from pathlib import Path

# Pi 1 (single core, ~450MB usable): tagging must never starve Flask, SSH or
# the Telegram bot. Volunteer this worker and its beets children as the first
# victims of the OOM killer / earlyoom, so a memory crunch fails one tag job
# instead of freezing the whole Pi. (CPU/IO priority is set by app.py's
# nice/ionice launch prefix.)
try:
    with open("/proc/self/oom_score_adj", "w") as _f:
        _f.write("1000")
except OSError:
    pass

# Exit when idle so the ~100MB of imported pipeline doesn't sit in RAM between
# tagging sessions; app.py respawns the worker on the next job.
IDLE_EXIT_SECONDS = int(os.environ.get("TAGGER_IDLE_EXIT_SECONDS", "600"))

from mutagen import File as MutagenFile

AUDIO_EXTS = (".flac", ".mp3", ".m4a", ".ogg", ".wav")
TEXT_FIELDS = ("title", "artist", "album", "albumartist")
LRC_RE = re.compile(r"\[\d{2}:\d{2}\.\d{2,3}\]")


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
from bot import run_tagging_pipeline  # noqa: E402  (~7s on Pi 1)
_emit("WORKER_READY")


def _is_latin_text(value):
    """True if every letter in the string is Latin script.

    Digits, punctuation, spaces and symbols are script-neutral and allowed.
    Only letters decide: anything non-Latin (CJK, Cyrillic, Greek, ...) fails.
    """
    for ch in value or "":
        if ch.isalpha():
            try:
                name = unicodedata.name(ch)
            except ValueError:
                return False
            if "LATIN" not in name:
                return False
    return True


def _lyrics_state(path):
    """(state, chars) with state in none/plain/synced."""
    try:
        audio = MutagenFile(path, easy=True)
        text = ""
        if audio is not None and "lyrics" in audio:
            text = str(audio["lyrics"][0] or "")
        if not text.strip():
            return "none", 0
        if LRC_RE.search(text):
            return "synced", len(text)
        return "plain", len(text)
    except Exception:
        return "unknown", 0


def _has_cover(path):
    try:
        if path.suffix.lower() == ".flac":
            from mutagen.flac import FLAC
            return bool(FLAC(path).pictures)
        audio = MutagenFile(path)
        tags = getattr(audio, "tags", None)
        if not tags:
            return False
        if path.suffix.lower() == ".mp3":
            return any(str(getattr(t, "FrameID", "")).startswith("APIC")
                       for t in tags.values())
        return False
    except Exception:
        return False


def _read_snapshot(path):
    snap = {"title": "", "artist": "", "album": "", "albumartist": ""}
    try:
        audio = MutagenFile(path, easy=True)
        if audio is not None:
            for key in snap:
                try:
                    vals = audio.get(key)
                    snap[key] = str(vals[0]) if vals and vals[0] else ""
                except Exception:
                    pass
    except Exception:
        pass
    state, chars = _lyrics_state(path)
    snap["lyrics"] = state
    snap["lyrics_chars"] = chars
    snap["cover"] = _has_cover(path)
    return snap


def _latin_guard(src, original):
    """Revert metadata fields the pipeline set to non-Latin script.

    bot.py is the source of truth and stays untouched; this post-step only
    restores the file's own pre-pipeline Latin values. Returns action lines.
    """
    actions = []
    try:
        audio = MutagenFile(src, easy=True)
        if audio is None:
            return ["latin-guard: could not open file, skipped"]
        changed = False
        for key in TEXT_FIELDS:
            try:
                vals = audio.get(key)
                new = str(vals[0]) if vals and vals[0] else ""
            except Exception:
                new = ""
            old = original.get(key, "")
            if new == old:
                continue
            if not new and old:
                audio[key] = [old]
                changed = True
                actions.append("latin-guard: %s was emptied, restored '%s'" % (key, old))
            elif new and not _is_latin_text(new):
                if old and _is_latin_text(old):
                    audio[key] = [old]
                    changed = True
                    actions.append("latin-guard: %s had non-Latin script, restored '%s' (was '%s')" % (key, old, new))
                else:
                    actions.append("latin-guard: %s has non-Latin script but no Latin original to restore ('%s' kept)" % (key, new))
        if changed:
            audio.save()
    except Exception as exc:
        actions.append("latin-guard: failed (%s)" % exc)
    return actions


def _format_changes(name, before, after):
    lines = ["[changes] %s" % name]
    for key in TEXT_FIELDS:
        old, new = before.get(key, ""), after.get(key, "")
        if old == new:
            lines.append("  %-6s: '%s' (unchanged)" % (key, old))
        elif not old:
            lines.append("  %-6s: (empty) -> '%s' (ADDED)" % (key, new))
        elif not new:
            lines.append("  %-6s: '%s' -> (empty) (REMOVED)" % (key, old))
        else:
            lines.append("  %-6s: '%s' -> '%s' (CHANGED)" % (key, old, new))
    for key, label in (("lyrics", "lyrics"), ("cover", "cover")):
        if key == "lyrics":
            old = "%s%s" % (before["lyrics"], " (%d chars)" % before["lyrics_chars"] if before["lyrics"] != "none" else "")
            new = "%s%s" % (after["lyrics"], " (%d chars)" % after["lyrics_chars"] if after["lyrics"] != "none" else "")
        else:
            old = "present" if before["cover"] else "missing"
            new = "present" if after["cover"] else "missing"
        mark = "(unchanged)" if old == new else ("(ADDED)" if key == "lyrics" and before["lyrics"] == "none" else "(CHANGED)")
        lines.append("  %-6s: %s -> %s %s" % (label, old, new, mark))
    return lines


async def _process(src_str):
    src = Path(src_str)
    before = _read_snapshot(src)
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
    for line in _latin_guard(src, before):
        _emit(line)
    after = _read_snapshot(src)
    for line in _format_changes(src.name, before, after):
        _emit(line)
    return {"matched_pass": result.get("matched_pass"), "copied_from": copied}


def _read_stdin(lines):
    for line in sys.stdin:
        lines.put(line)
    lines.put(None)


def _main():
    lines = queue.Queue()
    threading.Thread(target=_read_stdin, args=(lines,), daemon=True).start()
    while True:
        try:
            line = lines.get(timeout=IDLE_EXIT_SECONDS)
        except queue.Empty:
            _emit("WORKER_IDLE_EXIT")
            return
        if line is None:
            return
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
