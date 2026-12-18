"""Manager logging (CORE).

* Rotating file log ``<data>/logs/manager.log`` (5 × 5 MB, UTF-8).
* In-memory ring buffer (last 3000 records) for ``/api/servers/{sid}/logs?source=manager`` and diagnostics.
* Every record at INFO+ is published on the event bus as a ``log`` event (source ``manager``), with
  the record's ``server_id`` if given via ``logger.info(..., extra={"server_id": sid})``.
* A windowed (``--noconsole``) exe has ``sys.stdout``/``sys.stderr`` = None: `capture_stdio()` routes them
  into the log so stray writes (http.server, tracebacks) never crash (audit C6 / packaging §3).
* Uncaught exceptions in any thread are logged; hard crashes (segfaults in ctypes code) go to
  ``logs/fatal.log`` via faulthandler.
"""
from __future__ import annotations

import collections
import faulthandler
import io
import logging
import logging.handlers
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from . import events

FORMAT = "%(asctime)s %(levelname)-7s %(threadName)s %(name)s: %(message)s"
_ring_lock = threading.Lock()
_ring: "collections.deque[dict]" = collections.deque(maxlen=3000)
_seq = 0
_guard = threading.local()
_configured_path: Optional[Path] = None
_fatal_fh: Optional[io.TextIOBase] = None

_LEVEL_NAME = {logging.DEBUG: "debug", logging.INFO: "info", logging.WARNING: "warn",
               logging.ERROR: "error", logging.CRITICAL: "error"}


def _level_name(levelno: int) -> str:
    if levelno >= logging.ERROR:
        return "error"
    if levelno >= logging.WARNING:
        return "warn"
    if levelno >= logging.INFO:
        return "info"
    return "debug"


class RingBufferHandler(logging.Handler):
    """Keeps formatted records in memory (all levels ≥ handler level)."""

    def emit(self, record: logging.LogRecord) -> None:
        global _seq
        try:
            msg = record.getMessage()
            if record.exc_info and record.levelno >= logging.ERROR:
                msg += "\n" + logging.Formatter().formatException(record.exc_info)
            with _ring_lock:
                _seq += 1
                _ring.append({"seq": _seq, "ts": record.created, "level": _level_name(record.levelno),
                              "logger": record.name, "line": msg,
                              "server_id": getattr(record, "server_id", None)})
        except Exception:  # pragma: no cover - logging must never raise
            pass


class EventBusHandler(logging.Handler):
    """Publishes INFO+ records as `log` events. Re-entrancy safe (the bus itself logs on failure)."""

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(_guard, "active", False):
            return
        if record.name.startswith("app.web.server.access"):
            return
        _guard.active = True
        try:
            line = record.getMessage()
            if record.name and record.name not in ("root", "__main__"):
                short = record.name.rsplit(".", 1)[-1]
                line = f"[{short}] {line}"
            events.log_event(line, source="manager", level=_level_name(record.levelno),
                             server_id=getattr(record, "server_id", None))
        except Exception:  # pragma: no cover
            pass
        finally:
            _guard.active = False


class _StreamToLogger(io.TextIOBase):
    """File-like object that turns writes into log records (for sys.stdout/sys.stderr)."""

    def __init__(self, logger: logging.Logger, level: int):
        super().__init__()
        self._logger = logger
        self._level = level
        self._buf = ""
        self._lock = threading.Lock()

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:  # type: ignore[override]
        if not isinstance(s, str):
            s = str(s)
        if getattr(_guard, "stdio", False):
            return len(s)
        with self._lock:
            self._buf += s
            lines = self._buf.split("\n")
            self._buf = lines.pop()
        _guard.stdio = True
        try:
            for line in lines:
                if line.strip():
                    self._logger.log(self._level, line.rstrip())
        finally:
            _guard.stdio = False
        return len(s)

    def flush(self) -> None:
        with self._lock:
            rest, self._buf = self._buf, ""
        if rest.strip():
            self._logger.log(self._level, rest.rstrip())

    def isatty(self) -> bool:
        return False


def setup_logging(data_dir: Path, debug: bool = False, console: Optional[bool] = None,
                  max_bytes: int = 5_000_000, backups: int = 5) -> Path:
    """Configure the root logger once. Returns the log file path. Safe to call again (reconfigures)."""
    global _configured_path, _fatal_fh
    logs = Path(data_dir) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "manager.log"
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_asm", False):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    fmt = logging.Formatter(FORMAT)

    handlers: list[logging.Handler] = []
    try:
        fh = logging.handlers.RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups,
                                                  encoding="utf-8", delay=True)
        fh.setFormatter(fmt)
        handlers.append(fh)
    except OSError as e:  # pragma: no cover - read-only media
        sys.__stderr__ and sys.__stderr__.write(f"log file unavailable: {e}\n")
    ring = RingBufferHandler(level=logging.DEBUG if debug else logging.INFO)
    handlers.append(ring)
    bus = EventBusHandler(level=logging.INFO)
    handlers.append(bus)
    if console is None:
        console = sys.stderr is not None and not getattr(sys, "frozen", False)
    if console and sys.stderr is not None and not isinstance(sys.stderr, _StreamToLogger):
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        sh.setLevel(logging.DEBUG if debug else logging.INFO)
        handlers.append(sh)
    for h in handlers:
        h._asm = True  # type: ignore[attr-defined]
        root.addHandler(h)

    # chatty libraries
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.raiseExceptions = False      # a broken handler must never write to (missing) stderr

    _install_excepthooks()
    try:
        if _fatal_fh is None:
            _fatal_fh = open(logs / "fatal.log", "a", encoding="utf-8")
            faulthandler.enable(file=_fatal_fh, all_threads=True)
    except Exception:  # pragma: no cover
        pass
    _configured_path = path
    return path


def capture_stdio(force: bool = False) -> None:
    """Route sys.stdout/sys.stderr into the log when missing (windowed exe) or when `force`."""
    if force or sys.stdout is None:
        sys.stdout = _StreamToLogger(logging.getLogger("stdout"), logging.INFO)
    if force or sys.stderr is None:
        sys.stderr = _StreamToLogger(logging.getLogger("stderr"), logging.WARNING)


def _install_excepthooks() -> None:
    def _sys_hook(exc_type, exc, tb):  # type: ignore[no-untyped-def]
        if issubclass(exc_type, KeyboardInterrupt):
            return
        logging.getLogger("uncaught").critical("uncaught exception", exc_info=(exc_type, exc, tb))

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        logging.getLogger("uncaught").error(
            "uncaught exception in thread %s", getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def log_path() -> Optional[Path]:
    """Path of manager.log once configured."""
    return _configured_path


def recent(limit: int = 500, min_level: str = "debug", server_id: Optional[str] = None,
           since_seq: int = 0) -> list[dict]:
    """Newest `limit` ring-buffer records (oldest first) filtered by level / server / sequence."""
    order = {"debug": 0, "info": 1, "warn": 2, "error": 3}
    lvl = order.get(min_level, 0)
    with _ring_lock:
        items = list(_ring)
    out = [r for r in items if order.get(r["level"], 0) >= lvl and r["seq"] > since_seq
           and (server_id is None or r["server_id"] in (None, server_id))]
    return out[-max(1, int(limit)):]


def tail_file(limit: int = 500) -> list[str]:
    """Last `limit` lines of manager.log (falls back to the ring buffer if not configured)."""
    if not _configured_path or not _configured_path.exists():
        return [f"{time.strftime('%H:%M:%S', time.localtime(r['ts']))} {r['level']} {r['line']}"
                for r in recent(limit)]
    try:
        with open(_configured_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            block = min(size, 256 * 1024)
            f.seek(size - block)
            data = f.read().decode("utf-8", "replace")
        return data.splitlines()[-limit:]
    except OSError:
        return []
