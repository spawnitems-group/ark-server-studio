"""Incremental ShooterGame.log tailer + event parser (OPS).

* One poll loop (1 s) for all running servers; the file is opened, read and closed on every poll so ASA can
  still rotate/rename it on Windows (we never keep a handle open).
* Rotation: inode/creation-time change or size < offset -> read the new file from the beginning.
  Truncation handled the same way. Partial last lines are buffered until the newline arrives.
* Encoding: UTF-8 (errors replaced) or UTF-16 LE when the file starts with a BOM.
* Publishes `log` events (source "game", level info|warn|error) - capped per poll so a burst can't flood the UI -
  and `game_event` events {kind: ready|join|leave|chat|save|error, ...}. Listeners (analyzer, ENGINE-A ready
  detection) can register with add_listener(fn(sid, line, parsed|None)).
"""
from __future__ import annotations

import codecs
import collections
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import opsutil as U
from .opsutil import msg

_log = logging.getLogger(__name__)

TS_PREFIX = re.compile(r"^\[\d{4}\.\d{2}\.\d{2}-\d{2}\.\d{2}\.\d{2}:\d{3}\]\[\s*\d+\]")
PATTERNS = [
    ("ready", re.compile(r"Server has completed startup and is now advertising for join", re.I)),
    ("join", re.compile(r"(?P<name>[^:\[\]]{1,64}?)\s+(?:\[UniqueNetId:(?P<id>[0-9a-fA-F]+)[^\]]*\]\s+)?joined this ARK!?", re.I)),
    ("join", re.compile(r"Join succeeded:\s*(?P<name>.{1,64})$", re.I)),
    ("leave", re.compile(r"(?P<name>[^:\[\]]{1,64}?)\s+(?:\[UniqueNetId:(?P<id>[0-9a-fA-F]+)[^\]]*\]\s+)?left this ARK!?", re.I)),
    ("save", re.compile(r"World Save Complete|Saved world|Saving world|World Saved", re.I)),
    ("chat", re.compile(r"^(?P<name>[^:()\[\]]{1,64}) \((?P<char>[^)]{0,64})\): (?P<text>.+)$")),
]
ERROR_RE = re.compile(r"\b(?:Error|Fatal|Exception|Assertion failed|Failed to|crash(?:ed)?)\b", re.I)
WARN_RE = re.compile(r"\bWarning\b", re.I)
BENIGN_RE = re.compile(r"No machine id was found|Couldn't load mods library from disk|UserContextInfo not loaded", re.I)
MAX_LINES_PER_POLL = 200
MAX_READ = 1024 * 1024
RING = 2000

msg("logtail.truncated", "… {n} more log lines (open the log for everything)", "… {n} weitere Logzeilen (öffne das Log für alles)")
for _k, _en, _de in (("game", "ARK server log", "ARK-Server-Log"), ("manager", "Manager", "Manager"),
                     ("stdout", "Server console output", "Server-Konsolenausgabe")):
    msg(f"logs.source.{_k}", _en, _de)


def level_of(line: str) -> str:
    if BENIGN_RE.search(line):
        return "info"
    if ERROR_RE.search(line):
        return "error"
    if WARN_RE.search(line):
        return "warn"
    return "info"


def parse_line(line: str) -> Optional[dict]:
    body = TS_PREFIX.sub("", line).strip()
    for kind, rx in PATTERNS:
        m = rx.search(body)
        if m:
            d = {"kind": kind}
            d.update({k: v.strip() for k, v in m.groupdict().items() if v})
            return d
    if level_of(body) == "error":
        return {"kind": "error", "text": body[:300]}
    return None


class _Tail:
    def __init__(self, path: Path, from_end: bool = True):
        self.path = Path(path)
        self.offset = 0
        self.ident = None
        self.buf = b""
        self.decoder = None
        self.encoding = "utf-8"
        self.head = b""                   # first bytes of the file: detects rotation even when the inode is reused
        if from_end:
            try:
                st = self.path.stat()
                self.offset, self.ident = st.st_size, self._ident(st)
                with open(self.path, "rb") as f:
                    self.head = f.read(min(64, self.offset))
                    self.encoding = "utf-16-le" if self.head[:2] == b"\xff\xfe" else "utf-8"
            except OSError:
                pass

    @staticmethod
    def _ident(st) -> tuple:
        return (getattr(st, "st_ino", 0) or 0, getattr(st, "st_ctime_ns", 0) if os.name == "nt" else 0)

    def poll(self) -> list:
        try:
            st = self.path.stat()
        except OSError:
            return []
        ident = self._ident(st)
        if self.ident is not None and (ident != self.ident or st.st_size < self.offset):
            self.offset, self.buf, self.decoder, self.head = 0, b"", None, b""   # rotated / truncated
        self.ident = ident
        if not st.st_size:
            return []
        try:
            with open(self.path, "rb") as f:
                if self.head and self.offset:
                    if f.read(len(self.head)) != self.head:            # replaced by a new file
                        self.offset, self.buf, self.decoder, self.head = 0, b"", None, b""
                    elif st.st_size == self.offset:
                        return []
                if self.offset == 0:
                    f.seek(0)
                    head = f.read(2)
                    self.encoding = "utf-16-le" if head == b"\xff\xfe" else "utf-8"
                    self.decoder = None
                    f.seek(2 if self.encoding == "utf-16-le" else 0)
                    if self.encoding == "utf-16-le":
                        self.offset = 2
                f.seek(self.offset)
                data = f.read(MAX_READ)
                if len(self.head) < 64:
                    f.seek(0)
                    self.head = f.read(min(64, self.offset + len(data)))
        except OSError:
            return []
        self.offset += len(data)
        if self.decoder is None:
            self.decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")
        text = self.decoder.decode(data)
        text = (self.buf.decode("utf-8") if self.buf else "") + text
        self.buf = b""
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        parts = text.split("\n")
        if parts and parts[-1] != "":
            self.buf = parts[-1].encode("utf-8")
        lines = [p.lstrip("﻿") for p in parts[:-1]]
        return [ln for ln in lines if ln.strip()]


class LogTailService:
    def __init__(self, manager, store=None, bus=None, interval_s: float = 1.0):
        from .events import BUS
        self.manager = manager
        self.store = store
        self.bus = bus or BUS
        self.interval_s = interval_s
        self._lock = threading.RLock()
        self._tails: dict[str, _Tail] = {}
        self._ring: dict[str, collections.deque] = {}
        self._listeners: list[Callable] = []
        self._events: dict[str, collections.deque] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def _store(self):
        if self.store is not None:
            return self.store
        from . import services
        return services.store

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        U.manager_on(self.manager, "started", lambda sid, info: self.watch(sid, from_end=True))
        U.manager_on(self.manager, "stopped", lambda sid, info: self._final_and_unwatch(sid))
        U.manager_on(self.manager, "crashed", lambda sid, info: self._final_and_unwatch(sid))
        for s in U.safe(self._store.servers, default=[]) or []:
            if U.is_running(self.manager, s["id"]):
                self.watch(s["id"], from_end=True)
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="ops-logtail", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    shutdown = stop

    def add_listener(self, fn: Callable) -> None:
        self._listeners.append(fn)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                self.poll()
            except Exception:  # noqa: BLE001
                _log.exception("logtail poll failed")

    # ------------------------------------------------------------------ watch
    def log_path(self, sid: str) -> Optional[Path]:
        return U.server_paths(self.manager, self._store, sid).game_log

    def watch(self, sid: str, from_end: bool = True) -> None:
        p = self.log_path(sid)
        if p is None:
            return
        with self._lock:
            self._tails[sid] = _Tail(p, from_end=from_end)

    def _final_and_unwatch(self, sid: str) -> None:
        try:
            self._poll_one(sid)
        finally:
            with self._lock:
                self._tails.pop(sid, None)

    def watching(self) -> list:
        with self._lock:
            return list(self._tails)

    # ------------------------------------------------------------------ poll
    def poll(self) -> None:
        for sid in self.watching():
            self._poll_one(sid)

    def _poll_one(self, sid: str) -> list:
        with self._lock:
            t = self._tails.get(sid)
        if t is None:
            return []
        lines = t.poll()
        if not lines:
            return []
        ring = self._ring.setdefault(sid, collections.deque(maxlen=RING))
        evq = self._events.setdefault(sid, collections.deque(maxlen=200))
        published = 0
        for ln in lines:
            ring.append(ln)
            parsed = parse_line(ln)
            red = U.redact(ln)
            if published < MAX_LINES_PER_POLL:
                self.bus.publish("log", {"source": "game", "line": red, "level": level_of(ln)}, sid)
                published += 1
            if parsed:
                parsed["ts"] = time.time()
                evq.append(parsed)
                if parsed["kind"] != "error":
                    self.bus.publish("game_event", {k: (U.redact(v) if isinstance(v, str) else v)
                                                    for k, v in parsed.items()}, sid)
            for fn in list(self._listeners):
                try:
                    fn(sid, ln, parsed)
                except Exception:  # noqa: BLE001
                    _log.exception("logtail listener failed")
        if len(lines) > MAX_LINES_PER_POLL:
            n = len(lines) - MAX_LINES_PER_POLL
            self.bus.publish("log", {"source": "game", "line": U.text("logtail.truncated", n=n), "level": "info",
                                     "key": "logtail.truncated", "params": {"n": n}}, sid)
        return lines

    # ------------------------------------------------------------------ queries
    def tail(self, sid: str, n: int = 500) -> list:
        """Last n lines of the server's game log (file first, ring buffer as fallback)."""
        n = max(1, min(int(n or 500), 5000))
        lines = U.tail_file(self.log_path(sid), n, max_bytes=max(256 * 1024, n * 400))
        if lines:
            return lines
        ring = self._ring.get(sid)
        return list(ring)[-n:] if ring else []

    def recent_events(self, sid: str, kind: Optional[str] = None) -> list:
        ev = list(self._events.get(sid) or [])
        return [e for e in ev if kind is None or e.get("kind") == kind]
