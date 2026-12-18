"""Small, dependency-free helpers shared by all modules (CORE).

Everything here is pure standard library, thread-safe and safe to import on Linux and Windows.
"""
from __future__ import annotations

import copy
import datetime as _dt
import json
import logging
import os
import re
import secrets
import string
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Optional, Union

_log = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"
PathLike = Union[str, os.PathLike]

__all__ = [
    "IS_WINDOWS", "atomic_write_bytes", "atomic_write_text", "atomic_write_json", "read_json",
    "now_iso", "now_ts", "gen_id", "gen_password", "safe_name", "human_bytes", "human_duration",
    "to_int", "to_float", "to_bool", "clamp", "deep_merge", "redact", "is_subpath", "json_dumps",
    "has_control_chars", "file_etag",
]


# --------------------------------------------------------------------------- atomic file IO
def _fsync_dir(d: Path) -> None:
    """fsync a directory so a rename survives power loss (POSIX only; no-op on Windows)."""
    if IS_WINDOWS:
        return
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _replace_with_retry(src: Path, dst: Path, retries: int = 6, delay: float = 0.05) -> None:
    """os.replace with retries: on Windows an AV scanner/indexer or an open editor can briefly hold
    the target and make the rename fail with PermissionError (audit C3)."""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(delay * (2 ** attempt))


def atomic_write_bytes(path: PathLike, data: bytes, fsync: bool = True) -> None:
    """Write `data` to `path` atomically (unique tmp file in the same dir + fsync + os.replace).

    Readers never see a truncated file: they get either the old or the new content.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        _replace_with_retry(tmp, p)
        if fsync:
            _fsync_dir(p.parent)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_text(path: PathLike, text: str, encoding: str = "utf-8", newline: str = "\n",
                      fsync: bool = True) -> None:
    """Atomically write text. `newline` replaces every "\\n" (use "\\r\\n" for Windows files)."""
    if newline != "\n":
        text = text.replace("\r\n", "\n").replace("\n", newline)
    atomic_write_bytes(path, text.encode(encoding), fsync=fsync)


def atomic_write_json(path: PathLike, obj: Any, indent: Optional[int] = 2, fsync: bool = True) -> None:
    """Atomically write JSON (UTF-8, no ASCII escaping, trailing newline)."""
    atomic_write_text(path, json.dumps(obj, indent=indent, ensure_ascii=False) + "\n", fsync=fsync)


def read_json(path: PathLike, default: Any = None) -> Any:
    """Read a JSON file (UTF-8, BOM tolerated). Returns `default` if missing or unreadable."""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        _log.warning("could not read JSON %s: %s", path, e)
        return default


# --------------------------------------------------------------------------- time / ids
def now_ts() -> float:
    return time.time()


def now_iso(ts: Optional[float] = None) -> str:
    """Local time ISO-8601 with offset, seconds precision (e.g. 2026-12-15T20:31:05+01:00)."""
    dt = _dt.datetime.fromtimestamp(time.time() if ts is None else ts).astimezone()
    return dt.isoformat(timespec="seconds")


def gen_id(prefix: str) -> str:
    """Short random id like `s_1a2b3c4d` (prefix + 8 hex chars)."""
    return f"{prefix}_{secrets.token_hex(4)}"


def gen_password(n: int = 16) -> str:
    """Alphanumeric password (safe in INI files, URLs and command lines)."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(max(4, n)))


_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                 *(f"LPT{i}" for i in range(1, 10))}


def safe_name(s: Any, max_len: int = 64, fallback: str = "unnamed") -> str:
    """File-system safe name (Windows rules): ASCII letters, digits, `-_.` and spaces→`_`.

    Umlauts are transliterated (ä→a), reserved device names and trailing dots are avoided.
    """
    text = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[\s/\\:;,|]+", "_", text.strip())
    text = re.sub(r"[^A-Za-z0-9._-]", "", text)
    text = re.sub(r"_+", "_", text).strip("._")
    text = text[:max_len].rstrip("._")
    if not text or text.upper().split(".")[0] in _WIN_RESERVED:
        text = (fallback + ("_" + text if text else ""))[:max_len]
    return text


# --------------------------------------------------------------------------- formatting
def human_bytes(n: Optional[float], decimals: int = 1) -> str:
    """1536 -> '1.5 KB' (binary units, short English labels)."""
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.{decimals}f} {unit}"
        n /= 1024
    return f"{n:.{decimals}f} TB"  # pragma: no cover


def human_duration(seconds: Optional[float]) -> str:
    """3725 -> '1h 2m', 59 -> '59s'."""
    if seconds is None:
        return "?"
    s = int(max(0, seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s" if s else f"{m}m"
    return f"{s}s"


# --------------------------------------------------------------------------- coercion
def to_int(v: Any, default: Optional[int] = None) -> Optional[int]:
    """Lenient int: 7777, '7777', 7777.0, '7777.0' -> 7777; bools and garbage -> default."""
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    try:
        f = float(str(v).strip())
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")) or f != int(f):
        return default
    return int(f)


def to_float(v: Any, default: Optional[float] = None) -> Optional[float]:
    """Lenient float accepting ',' as decimal separator; NaN/inf and bools -> default."""
    if isinstance(v, bool):
        return default
    try:
        f = float(str(v).strip().replace(",", ".")) if not isinstance(v, (int, float)) else float(v)
    except (TypeError, ValueError, OverflowError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return f


_TRUE = {"1", "true", "yes", "on", "y", "ja", "j", "wahr"}
_FALSE = {"0", "false", "no", "off", "n", "nein", "falsch", ""}


def to_bool(v: Any, default: Optional[bool] = None) -> Optional[bool]:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return bool(v)
    s = str(v).strip().lower() if v is not None else ""
    if s in _TRUE:
        return True
    if s in _FALSE and v is not None:
        return False
    return default


def clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


# --------------------------------------------------------------------------- dict helpers
def deep_merge(base: dict, patch: dict) -> dict:
    """Return a new dict = base recursively updated with patch (dicts merge, everything else replaces)."""
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def redact(obj: Any, keys: Iterable[str] = ("password", "admin_password", "server_password", "token",
                                             "url", "api_key", "curseforge_api_key", "lan_pin"),
           mask: str = "***") -> Any:
    """Deep copy with secret-looking keys masked (for logs and diagnostics)."""
    keyset = {k.lower() for k in keys}
    if isinstance(obj, dict):
        return {k: (mask if isinstance(k, str) and k.lower() in keyset and v not in (None, "")
                    else redact(v, keyset, mask)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v, keyset, mask) for v in obj]
    return obj


def json_dumps(obj: Any, pretty: bool = False) -> str:
    """JSON for API responses: UTF-8 text, tolerant of Paths/sets/bytes (stringified)."""
    def _default(o: Any) -> Any:
        if isinstance(o, os.PathLike):
            return os.fspath(o)
        if isinstance(o, (set, frozenset, tuple)):
            return list(o)
        if isinstance(o, bytes):
            return o.decode("utf-8", "replace")
        if hasattr(o, "to_dict"):
            return o.to_dict()
        return str(o)
    if pretty:
        return json.dumps(obj, ensure_ascii=False, indent=2, default=_default)
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=_default)


# --------------------------------------------------------------------------- path / text checks
def is_subpath(child: PathLike, parent: PathLike) -> bool:
    """True if `child` resolves inside `parent` (symlinks resolved; never raises)."""
    try:
        c = Path(child).resolve()
        p = Path(parent).resolve()
    except (OSError, RuntimeError):
        return False
    return c == p or p in c.parents


_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def has_control_chars(s: Any) -> bool:
    return bool(_CTRL.search(str(s)))


def file_etag(st: os.stat_result) -> str:
    """Weak ETag from mtime + size."""
    return f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
