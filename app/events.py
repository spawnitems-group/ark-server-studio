"""Thread-safe in-process event bus feeding the SSE stream and internal listeners.

Event dict: {"id": int, "ts": float, "type": str, "server_id": str|None, "data": dict}
"""
from __future__ import annotations

import collections
import itertools
import logging
import queue
import threading
import time
from typing import Callable, Optional

_log = logging.getLogger(__name__)


class Subscription:
    def __init__(self, bus: "EventBus", maxsize: int):
        self._bus = bus
        self._q: "queue.Queue[dict]" = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        self.closed = False

    def _offer(self, ev: dict) -> None:
        try:
            self._q.put_nowait(ev)
        except queue.Full:
            # slow consumer: drop oldest, keep newest
            self.dropped += 1
            try:
                self._q.get_nowait()
                self._q.put_nowait(ev)
            except (queue.Empty, queue.Full):
                pass

    def get(self, timeout: Optional[float] = None) -> Optional[dict]:
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self.closed = True
        self._bus._remove(self)


class EventBus:
    def __init__(self, history: int = 500):
        self._lock = threading.Lock()
        self._subs: list[Subscription] = []
        self._listeners: list[tuple[Optional[str], Callable[[dict], None]]] = []
        self._ids = itertools.count(1)
        self._history: "collections.deque[dict]" = collections.deque(maxlen=history)

    def publish(self, type: str, data: Optional[dict] = None, server_id: Optional[str] = None) -> None:
        try:
            ev = {"id": next(self._ids), "ts": time.time(), "type": type,
                  "server_id": server_id, "data": data or {}}
            with self._lock:
                self._history.append(ev)
                subs = list(self._subs)
                listeners = list(self._listeners)
            for s in subs:
                s._offer(ev)
            for t, fn in listeners:
                if t is None or t == type:
                    try:
                        fn(ev)
                    except Exception:  # listeners must never break publishers
                        _log.exception("event listener failed for %s", type)
        except Exception:
            _log.exception("publish failed")

    def subscribe(self, maxsize: int = 1000) -> Subscription:
        s = Subscription(self, maxsize)
        with self._lock:
            self._subs.append(s)
        return s

    def since(self, last_id: int) -> list[dict]:
        """Events newer than last_id still in the ring buffer (for SSE Last-Event-ID resume)."""
        with self._lock:
            return [e for e in self._history if e["id"] > last_id]

    def listen(self, fn: Callable[[dict], None], type: Optional[str] = None) -> None:
        """Synchronous in-process listener (called in the publisher's thread; keep it fast)."""
        with self._lock:
            self._listeners.append((type, fn))

    def _remove(self, s: Subscription) -> None:
        with self._lock:
            if s in self._subs:
                self._subs.remove(s)


BUS = EventBus()


def toast(level: str, key: Optional[str] = None, text: str = "", server_id: Optional[str] = None, **params) -> None:
    """Convenience: user-facing notification. key = i18n key (frontend), text = English fallback."""
    BUS.publish("toast", {"level": level, "key": key, "text": text, "params": params}, server_id)


def log_event(line: str, source: str = "manager", level: str = "info", server_id: Optional[str] = None) -> None:
    BUS.publish("log", {"source": source, "line": line, "level": level}, server_id)
