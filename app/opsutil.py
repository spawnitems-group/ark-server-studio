"""Shared helpers for the OPS services (backups, scheduler, watchdog, discord, logtail, analyzer, doctor).

* i18n message registry: every user-facing text has a key + English + German text. The UI translates the
  key (web/i18n/*.json); the backend uses the English text as fallback (Job.message, toasts) and the
  German/English text for Discord.  `tools`/agents generate i18n_keys_ops.txt from MESSAGES.
* redact(): removes passwords / webhook tokens / API keys from anything that leaves the manager
  (Discord, API log output, crash reports, support bundles).
* defensive helpers to talk to the Manager / other services whose exact API may evolve.
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Optional

_log = logging.getLogger(__name__)

# ------------------------------------------------------------------------------------------- i18n
MESSAGES: dict[str, tuple[str, str]] = {}


def msg(key: str, en: str, de: str) -> str:
    """Register a user-facing message (key, English, German). Returns the key."""
    MESSAGES[key] = (en, de)
    return key


class _SafeDict(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def text(key: Optional[str], lang: str = "en", **params) -> str:
    if not key:
        return ""
    en, de = MESSAGES.get(key, (key, key))
    s = de if lang == "de" else en
    try:
        return s.format_map(_SafeDict(params))
    except Exception:  # noqa: BLE001 - a bad template must never break a job
        return s


def app_lang(store, default_auto: str = "de") -> str:
    """'de' | 'en' from app.lang ('auto' -> German, as decided for server-side texts)."""
    try:
        lang = (store.app() if hasattr(store, "app") else store.get()["app"]).get("lang", "auto")
    except Exception:  # noqa: BLE001
        lang = "auto"
    if lang in ("de", "en"):
        return lang
    return default_auto


# ------------------------------------------------------------------------------------------ errors
class OpsError(Exception):
    """Expected, user-explainable refusal before a job starts (API maps it to ApiError)."""

    def __init__(self, status: int, code: str, key: str, message: str = "", **params):
        super().__init__(message or text(key, "en", **params) or code)
        self.status = status
        self.code = code
        self.key = key
        self.params = params


# ------------------------------------------------------------------------------------------ redact
_REDACT_RES = [
    (re.compile(r"(?i)((?:ServerAdminPassword|ServerPassword|SpectatorPassword|AdminPassword|RCONPassword|"
                r"lan_pin|password|passwd|pwd)\s*[=:]\s*\"?)([^\s?&\"',;]+)"), r"\1***"),
    (re.compile(r"(?i)(https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/)[A-Za-z0-9_\-]+"),
     r"\1***"),
    (re.compile(r"(?i)(x-api-key\s*[:=]\s*)(\S+)"), r"\1***"),
    (re.compile(r"(?i)(curseforge_api_key\"?\s*[:=]\s*\"?)([^\s\",]+)"), r"\1***"),
    (re.compile(r"(?i)([?&]token=)([A-Za-z0-9_\-]+)"), r"\1***"),
]


def redact(s: Any) -> str:
    s = "" if s is None else str(s)
    for rx, rep in _REDACT_RES:
        s = rx.sub(rep, s)
    return s


def redact_lines(lines: Iterable[str]) -> list[str]:
    return [redact(x) for x in lines]


# ------------------------------------------------------------------------------------------- files
def data_dir_of(store) -> Path:
    try:
        from . import services
        if services.data_dir:
            return Path(services.data_dir)
    except Exception:  # noqa: BLE001
        pass
    p = getattr(store, "path", None)
    return Path(p).parent if p else Path.cwd()


def atomic_write_json(path: Path, obj: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def tail_file(path: Optional[Path], n: int = 200, max_bytes: int = 512 * 1024) -> list[str]:
    """Last n non-empty lines of a (possibly huge, possibly UTF-16) text file; [] if missing."""
    if not path:
        return []
    try:
        with open(path, "rb") as f:
            head = f.read(2)
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    enc = "utf-16-le" if head == b"\xff\xfe" else "utf-8"
    if enc == "utf-16-le" and start % 2:
        data = data[1:]
    txt = data.decode(enc, errors="replace").lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln for ln in txt.split("\n") if ln.strip()]
    if start > 0 and lines:
        lines = lines[1:]
    return lines[-n:] if n > 0 else lines


# ------------------------------------------------------------------------------ manager helpers
def call_compat(fn: Callable, *args, **kwargs):
    """Call fn, dropping keyword arguments its signature does not accept (other agents' APIs evolve)."""
    try:
        sig = inspect.signature(fn)
        if not any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values()):
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    except (TypeError, ValueError):
        pass
    return fn(*args, **kwargs)


def call_first(obj: Any, names: Iterable[str], *args, **kwargs):
    """Call the first existing method of `names` on obj. Raises AttributeError if none exists."""
    if obj is None:
        raise AttributeError("service missing")
    for n in names:
        fn = getattr(obj, n, None)
        if callable(fn):
            return call_compat(fn, *args, **kwargs)
    raise AttributeError(f"none of {list(names)} on {type(obj).__name__}")


def safe(fn: Callable, *args, default=None, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001
        return default


def manager_on(manager, event: str, fn: Callable) -> bool:
    on = getattr(manager, "on", None)
    if not callable(on):
        _log.warning("manager has no on(); OPS hook %s not registered", event)
        return False
    def wrapper(sid, info=None, _fn=fn):
        try:
            _fn(sid, info or {})
        except Exception:  # noqa: BLE001 - hooks must never break the manager
            _log.exception("OPS hook %s failed for %s", event, sid)
    on(event, wrapper)
    return True


def is_running(manager, sid: str) -> bool:
    return bool(safe(manager.is_running, sid, default=False))


def is_busy(manager, sid: str) -> bool:
    return bool(safe(getattr(manager, "is_busy", lambda s: False), sid, default=False))


def runtime(manager, sid: str) -> dict:
    rt = safe(getattr(manager, "runtime", lambda s: {}), sid, default={})
    return rt if isinstance(rt, dict) else {}


def player_count(manager, sid: str) -> int:
    rt = runtime(manager, sid)
    p = rt.get("players")
    if isinstance(p, list):
        return len(p)
    try:
        return int(p or 0)
    except (TypeError, ValueError):
        return 0


def wait_job(job, timeout: float) -> Optional[str]:
    """Wait for a jobs.Job (or anything with .wait/.state). Returns final state or None on timeout."""
    if job is None:
        return None
    w = getattr(job, "wait", None)
    if callable(w):
        ok = w(timeout)
        return getattr(job, "state", None) if ok else None
    end = time.time() + timeout
    while time.time() < end:
        st = getattr(job, "state", None)
        if st in ("done", "failed", "cancelled"):
            return st
        time.sleep(0.1)
    return None


def job_dict(job) -> Optional[dict]:
    if job is None:
        return None
    td = getattr(job, "to_dict", None)
    return td() if callable(td) else (job if isinstance(job, dict) else {"id": str(job)})


def effective_map(server: dict) -> str:
    return (server.get("custom_map") or "").strip() or server.get("map") or "TheIsland_WP"


def server_paths(manager, store, sid: str) -> SimpleNamespace:
    """ServerPaths from the manager, filled up with the documented ASA layout for missing attributes."""
    names = ("exe", "root", "saved", "config_dir", "logs_dir", "save_dir", "crash_dir", "gus_ini", "game_ini",
             "game_log", "stdout_log")
    out = {n: None for n in names}
    mp = safe(getattr(manager, "paths", lambda s: None), sid)
    if mp is not None:
        for n in names:
            v = mp.get(n) if isinstance(mp, dict) else getattr(mp, n, None)
            out[n] = Path(v) if v else None
    try:
        srv = store.server(sid)
        inst = store.install(srv["install_id"])
    except Exception:  # noqa: BLE001
        srv, inst = {}, {}
    root = out["root"] or (Path(inst["path"]) if inst.get("path") else None)
    if root is not None:
        out["root"] = root
        saved = out["saved"] or root / "ShooterGame" / "Saved"
        out["saved"] = saved
        out["exe"] = out["exe"] or root / "ShooterGame" / "Binaries" / "Win64" / "ArkAscendedServer.exe"
        out["config_dir"] = out["config_dir"] or saved / "Config" / "WindowsServer"
        out["logs_dir"] = out["logs_dir"] or saved / "Logs"
        out["crash_dir"] = out["crash_dir"] or saved / "Crashes"
        if out["save_dir"] is None and srv:
            out["save_dir"] = saved / ((srv.get("alt_save_dir") or "").strip() or "SavedArks") / effective_map(srv)
        out["gus_ini"] = out["gus_ini"] or out["config_dir"] / "GameUserSettings.ini"
        out["game_ini"] = out["game_ini"] or out["config_dir"] / "Game.ini"
    if out["game_log"] is None and out["logs_dir"] is not None:
        out["game_log"] = out["logs_dir"] / "ShooterGame.log"
    if out["stdout_log"] is None:
        out["stdout_log"] = data_dir_of(store) / "logs" / f"{sid}-stdout.log"
    return SimpleNamespace(**out)


def fmt_ts(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))
