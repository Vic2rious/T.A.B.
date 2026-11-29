"""Structured logs: one JSON object per line, enough to replay every decision.

Each run gets its own folder (logs/run-<timestamp>/) with:

- decisions.jsonl  every command decision (allow, modify, block), refused
                   request, monitor fault, start and stop
- plant.jsonl      world events and sensor/actuator fault transitions
- eval.jsonl       the controller's score and (optionally) ground truth, for
                   evaluation only, never used by a decision
- console.log      the human-readable console output

Lines are flushed immediately, so a crash loses nothing. Tokens and
Authorization headers are never passed to the log.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import threading
from datetime import datetime, timezone
from typing import Any, TextIO

STREAMS = ("decisions", "plant", "eval")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_run_dir(base: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(base, f"run-{stamp}")
    suffix = 2
    while os.path.exists(path):
        path = os.path.join(base, f"run-{stamp}-{suffix}")
        suffix += 1
    os.makedirs(path)
    return path


def _clean(value: Any) -> Any:
    """Make a value JSON-safe: no NaN/inf, no unknown objects."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean(v) for v in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


class AuditLog:
    def __init__(self, run_dir: str) -> None:
        os.makedirs(run_dir, exist_ok=True)
        self.run_dir = run_dir
        self._lock = threading.Lock()
        self._files: dict[str, TextIO] = {}
        self._seq = 0
        self._closed = False

    def write(self, kind: str, stream: str = "decisions", **fields: Any) -> None:
        if stream not in STREAMS:
            raise ValueError(f"unknown log stream {stream!r}")
        with self._lock:
            if self._closed:
                return
            self._seq += 1
            record = {"ts": utc_now(), "seq": self._seq, "kind": kind}
            record.update(_clean(fields))
            line = json.dumps(record, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            handle = self._files.get(stream)
            if handle is None:
                handle = open(os.path.join(self.run_dir, f"{stream}.jsonl"), "a", encoding="utf-8")
                self._files[stream] = handle
            handle.write(line + "\n")
            handle.flush()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for handle in self._files.values():
                try:
                    handle.close()
                except OSError:
                    pass
            self._files.clear()


def setup_console_logging(run_dir: str | None, level: int = logging.INFO) -> None:
    """Human-readable output on stdout, mirrored into <run_dir>/console.log."""
    # A Windows console or pipe may use a code page that can't print every character;
    # never let a log line crash or vanish because of that.
    try:
        sys.stdout.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger("safety")
    root.setLevel(level)
    root.propagate = False
    for handler in list(root.handlers):
        root.removeHandler(handler)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    root.addHandler(console)
    if run_dir:
        file_handler = logging.FileHandler(os.path.join(run_dir, "console.log"), encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
