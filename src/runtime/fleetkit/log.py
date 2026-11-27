"""Structured event log (data/events.jsonl) with secret redaction."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time

from fleetkit import config

_LOCK = threading.Lock()
SENSITIVE_KEYS = re.compile(r"(api_?key|authorization|password|passwd|secret|token|cookie|session_?id)", re.I)
SENSITIVE_VALUES = re.compile(r"(gsk_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9_\-]{10,}|Bearer\s+[A-Za-z0-9._\-]{8,})")


def redact(obj):
    if isinstance(obj, dict):
        return {k: ("[redacted]" if SENSITIVE_KEYS.search(str(k)) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        return SENSITIVE_VALUES.sub("[redacted]", obj)
    return obj


def event(kind: str, **fields) -> None:
    rec = redact({"t": round(time.time(), 3), "kind": kind, **fields})
    line = json.dumps(rec, ensure_ascii=False, default=str)
    with _LOCK:
        try:
            with open(config.data_dir() / "events.jsonl", "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
    if os.environ.get("FLEET_QUIET") != "1":
        short = " ".join(f"{k}={str(v)[:80]}" for k, v in rec.items() if k not in {"t", "kind"})
        say(f"[{time.strftime('%H:%M:%S')}] {kind} {short}", err=True)


def say(msg: str, err: bool = False) -> None:
    """Print that never crashes (non-UTF-8 Windows consoles, closed pipes)."""
    stream = sys.stderr if err else sys.stdout
    try:
        print(msg, file=stream, flush=True)
    except UnicodeEncodeError:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), file=stream, flush=True)
        except (OSError, ValueError):
            pass
    except (OSError, ValueError):
        pass
