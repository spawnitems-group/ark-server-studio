"""Path resolution: read-only bundle vs. writable data directory (CORE).

* `bundle_dir()`  – read-only resources (web/, assets/, data/). Frozen (PyInstaller onedir):
  `sys._MEIPASS` (= `<exe>/_internal`); from source: the repository root (`v2/`).
* `exe_dir()`     – folder the user unpacked (contains the exe); source: repo root.
* `data_dir()`    – writable per-user data. Resolution order:
    1. explicit `init_data_dir(path)` (``--data-dir``)
    2. simulation mode → dedicated simulation directories only
    3. env ``ARKMANAGER_DATA`` (normal mode)
    4. frozen + ``portable.txt`` next to the exe → ``<exe dir>/data``
    5. source run → ``v2/userdata/``
    6. frozen → ``%LOCALAPPDATA%\\<APP_ID>`` (Linux: ``$XDG_DATA_HOME/<APP_ID>``)
  The first writable candidate wins. Nothing is ever written into `bundle_dir()` (audit C6).

Layout below data_dir: config.json(.bak), state/, logs/, backups/, crash_reports/, browser/, instance.json.
"""
from __future__ import annotations

import functools
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Optional

from . import APP_ID, sim_guard

_log = logging.getLogger(__name__)
IS_WINDOWS = os.name == "nt"

_lock = threading.Lock()
_data_dir: Optional[Path] = None


def is_frozen() -> bool:
    """True inside the PyInstaller exe (also Nuitka, which sets `__compiled__` on modules)."""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


@functools.lru_cache(maxsize=None)
def source_root() -> Path:
    """Repository root when running from source (this file lives in `<root>/app/`)."""
    return Path(__file__).resolve().parent.parent


@functools.lru_cache(maxsize=None)
def bundle_dir() -> Path:
    """Read-only bundled files. onedir: `<exe>/_internal`; source: repo root."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return source_root()


@functools.lru_cache(maxsize=None)
def exe_dir() -> Path:
    """Folder containing the exe (frozen) or the repo root (source). Never `_MEIPASS`."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return source_root()


def resource(*parts: str) -> Path:
    """Path of a bundled read-only file, e.g. ``resource("web", "index.html")``."""
    return bundle_dir().joinpath(*parts)


def bundled_data(*parts: str) -> Path:
    """Bundled read-only data file, e.g. ``bundled_data("settings_catalog.json")``."""
    return resource("data", *parts)


def _writable(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / f".write-test-{os.getpid()}-{threading.get_ident()}"
        probe.write_text("ok", encoding="ascii")
        probe.unlink()
        return True
    except OSError:
        return False


def user_data_root() -> Path:
    """Default data dir for the installed/frozen app."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_ID
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP_ID


def data_dir_candidates(explicit: Optional[str | os.PathLike] = None, sim: bool = False) -> list[Path]:
    """Ordered candidate list (see module docstring)."""
    out: list[Path] = []
    if explicit:
        out.append(Path(explicit).expanduser())
    if sim:
        out.append(source_root() / ".simdata" if not is_frozen() else exe_dir() / "simdata")
        out.append(user_data_root() / "simdata")
        return out
    env = os.environ.get("ARKMANAGER_DATA")
    if env:
        out.append(Path(env).expanduser())
    if is_frozen() and (exe_dir() / "portable.txt").exists():
        out.append(exe_dir() / "data")
    if not is_frozen():
        out.append(source_root() / "userdata")
    out.append(user_data_root())
    return out


def init_data_dir(explicit: Optional[str | os.PathLike] = None, sim: bool = False) -> Path:
    """Resolve, create and remember the data dir. Call once at startup (before `data_dir()`).

    An explicitly requested dir (``--data-dir``) that is not writable is an error rather than a silent
    fallback, so the user is never surprised by a different config.
    """
    global _data_dir
    with _lock:
        cands = data_dir_candidates(explicit, sim)
        for c in cands:
            # Validate mode before even the write probe, logs and single-instance lock.
            if sim and c.resolve() in (user_data_root().resolve(), (source_root() / "userdata").resolve(),
                                      (exe_dir() / "data").resolve()):
                raise sim_guard.ModeError()
            sim_guard.check_profile(c.absolute(), sim)
            if _writable(c):
                _data_dir = c.resolve()
                for sub in ("state", "logs", "backups", "crash_reports"):
                    (_data_dir / sub).mkdir(parents=True, exist_ok=True)
                return _data_dir
            if explicit:
                raise RuntimeError(f"Data directory is not writable: {c}")
        raise RuntimeError(f"No writable data directory found: {cands}")


def set_data_dir(path: str | os.PathLike) -> Path:
    """Force the data dir (tests). Creates it."""
    global _data_dir
    with _lock:
        p = Path(path).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        _data_dir = p
        return p


def data_dir() -> Path:
    """Writable data dir; lazily resolved with defaults if `init_data_dir` was not called."""
    if _data_dir is None:
        return init_data_dir(sim=os.environ.get("ASM_SIM") == "1")
    return _data_dir


def sub_dir(*parts: str) -> Path:
    """`data_dir()/<parts>` (created)."""
    d = data_dir().joinpath(*parts)
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_path() -> Path:
    return data_dir() / "config.json"


def state_dir() -> Path:
    return sub_dir("state")


def logs_dir() -> Path:
    return sub_dir("logs")


def backups_dir() -> Path:
    return sub_dir("backups")


def crash_reports_dir() -> Path:
    return sub_dir("crash_reports")


def browser_profile_dir() -> Path:
    """Private Edge/Chrome profile for the app window (kept out of the user's browser)."""
    return sub_dir("browser")


def instance_file() -> Path:
    return data_dir() / "instance.json"


def v1_config_candidates() -> list[Path]:
    """Where a v1 (`server.py` era) `data/config.json` may live, most likely first.

    v1 was a folder with `server.py` + `data/config.json`. Users typically unpack v2 next to it or
    into the same parent folder. Only files that actually exist are returned; the caller still checks
    that the content looks like v1 (v2 portable mode also uses `<exe>/data/config.json`).
    """
    roots = [exe_dir(), exe_dir().parent, source_root().parent]
    names = ["data/config.json", "ArkServerManager/data/config.json", "orig/data/config.json",
             "ArkManager/data/config.json", "SpawnItems/data/config.json",
             "ARK_Server_Studio/data/config.json"]
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        for n in names:
            p = (r / n)
            try:
                key = str(p.resolve()).lower()
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            if p.is_file():
                out.append(p)
    return out
