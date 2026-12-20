"""Lossless Unreal Engine INI document model (ARCHITECTURE.md §7).

Why not configparser: UE INIs have case-insensitive sections/keys, legitimately repeated keys
(``ConfigOverrideItemMaxQuantity=...`` lines), array syntax (``PerLevelStatsMultiplier_Player[3]=``),
``+Key=``/``-Key=`` operators, may be UTF-16LE, and ASA adds/rewrites sections itself. configparser
lowercases keys, rejects duplicates and loses comments – unusable.

This module:
- parses text into sections/lines while remembering the exact original text and line ending of every line,
  so an unmodified document serialises byte-for-byte identically (round trip),
- detects and preserves encoding (UTF-8, UTF-8 with BOM, UTF-16 LE/BE with BOM, BOM-less UTF-16 LE,
  cp1252/latin-1 fallback) and line endings (CRLF default for new lines in a CRLF file),
- matches sections and keys case-insensitively, keeps the original casing on replace,
- inserts new keys at the end of *their* section (before trailing blank lines), creating the section if missing,
- refuses values/keys/sections that could inject lines or sections (newline, CR, NUL, other control chars),
- formats floats without exponent, bools as True/False,
- saves atomically (tmp + fsync + os.replace with Windows retry) and keeps the previous file in a history folder.

Only the standard library is used.
"""
from __future__ import annotations

import datetime as _dt
import math
import os
import re
import time
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Iterator, Optional, Union

__all__ = [
    "IniDocument", "IniError", "IniValueError", "format_value", "format_float", "parse_bool", "detect_encoding",
    "decode_bytes", "atomic_write_bytes", "list_history", "prune_history", "HISTORY_KEEP",
]

HISTORY_KEEP = 20
MAX_INI_BYTES = 8 * 1024 * 1024        # refuse absurdly large files (an ASA INI is a few KB)

_EOL_RX = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)?")
_CTRL_RX = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_KEY_RX = re.compile(r"^[A-Za-z0-9_.:/\-]+(?:\[\s*\d{1,4}\s*\])?$")
_OPS = "+-.!"


class IniError(ValueError):
    """Base error for INI problems."""


class IniChanged(IniError):
    """The bytes seen by the editor changed before commit."""


class IniRollbackError(IniError):
    """Another writer or an I/O failure prevented a full rollback."""


class IniValueError(IniError):
    """A key/value/section would break or inject into the INI."""


# --------------------------------------------------------------------------------------- value helpers
def format_float(v: float) -> str:
    """Fixed-point float without exponent: 0.000001 -> '0.000001', 3 -> '3.0', 2.50 -> '2.5'."""
    if isinstance(v, bool):
        raise IniValueError("bool is not a float")
    f = float(v)
    if math.isnan(f) or math.isinf(f):
        raise IniValueError("float must be finite")
    try:
        s = format(Decimal(repr(f)), "f")
    except InvalidOperation:  # pragma: no cover - repr of a finite float is always a valid Decimal
        s = ("%.6f" % f)
    if "." in s:
        s = s.rstrip("0")
        if s.endswith("."):
            s += "0"
    else:
        s += ".0"
    if s in ("-0.0",):
        s = "0.0"
    return s


def format_value(v) -> str:
    """Python value -> INI text. bool True/False, int plain, float fixed-point, str unchanged (validated)."""
    if isinstance(v, bool):
        return "True" if v else "False"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return format_float(v)
    if v is None:
        return ""
    s = str(v)
    check_value(s)
    return s


def parse_bool(s: str) -> Optional[bool]:
    t = str(s).strip().strip('"').lower()
    if t in ("true", "1", "yes", "on"):
        return True
    if t in ("false", "0", "no", "off", ""):
        return False
    return None


def check_value(value: str) -> None:
    if not isinstance(value, str):
        raise IniValueError("value must be text")
    if "\n" in value or "\r" in value:
        raise IniValueError("value must not contain line breaks")
    if _CTRL_RX.search(value):
        raise IniValueError("value must not contain control characters")


def check_key(key: str) -> str:
    k = str(key).strip()
    if not k or not _KEY_RX.match(k):
        raise IniValueError(f"invalid INI key {key!r}")
    return k


def check_section(name: str) -> str:
    n = str(name).strip()
    if not n or any(c in n for c in "[]\r\n") or _CTRL_RX.search(n):
        raise IniValueError(f"invalid INI section name {name!r}")
    return n


def _norm_key(key: str) -> str:
    k = key.strip().lower()
    if "[" in k:  # "Foo[ 3 ]" == "foo[3]"
        k = re.sub(r"\s+", "", k)
    return k


# --------------------------------------------------------------------------------------- encoding
def detect_encoding(data: bytes) -> tuple[str, bool]:
    """-> (python codec name, has_bom). Codec is used for both decoding and re-encoding."""
    if data.startswith(b"\xff\xfe"):
        return "utf-16-le", True
    if data.startswith(b"\xfe\xff"):
        return "utf-16-be", True
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8", True
    if len(data) >= 4:
        # BOM-less UTF-16 LE: ASCII text has a NUL in every odd byte
        sample = data[:4096]
        odd_nuls = sample[1::2].count(0)
        even_nuls = sample[0::2].count(0)
        half = len(sample) // 2
        if half and odd_nuls >= half * 0.6 and even_nuls < half * 0.1:
            return "utf-16-le", False
        if half and even_nuls >= half * 0.6 and odd_nuls < half * 0.1:
            return "utf-16-be", False
    try:
        data.decode("utf-8")
        return "utf-8", False
    except UnicodeDecodeError:
        pass
    try:
        data.decode("cp1252")
        return "cp1252", False
    except UnicodeDecodeError:
        return "latin-1", False


_BOMS = {"utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff", "utf-8": b"\xef\xbb\xbf"}


def decode_bytes(data: bytes) -> tuple[str, str, bool]:
    """-> (text, codec, bom)."""
    codec, bom = detect_encoding(data)
    raw = data[len(_BOMS[codec]):] if bom else data
    try:
        text = raw.decode(codec)
    except UnicodeDecodeError:
        # damaged UTF-16 (odd length etc.) – keep going rather than making the server unstartable
        text = raw.decode(codec, errors="replace")
    return text, codec, bom


# --------------------------------------------------------------------------------------- model
class _Line:
    __slots__ = ("kind", "raw", "eol", "key", "value", "op", "dirty")

    def __init__(self, kind: str, raw: str, eol: str, key: str = "", value: str = "", op: str = ""):
        self.kind = kind          # "kv" | "comment" | "blank" | "raw"
        self.raw = raw            # original text without EOL (authoritative unless dirty)
        self.eol = eol
        self.key = key
        self.value = value
        self.op = op
        self.dirty = False

    def text(self) -> str:
        if self.kind == "kv" and self.dirty:
            return f"{self.op}{self.key}={self.value}"
        return self.raw

    @property
    def nkey(self) -> str:
        return _norm_key(self.key)


class _Section:
    __slots__ = ("name", "header_raw", "header_eol", "lines")

    def __init__(self, name: Optional[str], header_raw: str = "", header_eol: str = ""):
        self.name = name          # None = preamble before first header
        self.header_raw = header_raw
        self.header_eol = header_eol
        self.lines: list[_Line] = []

    @property
    def lname(self) -> Optional[str]:
        return None if self.name is None else self.name.lower()

    def last_content_index(self) -> int:
        """Index after the last non-blank line (insertion point for new keys)."""
        i = len(self.lines)
        while i > 0 and self.lines[i - 1].kind == "blank":
            i -= 1
        return i


def _parse_line(raw: str, eol: str) -> _Line:
    s = raw.strip()
    if not s:
        return _Line("blank", raw, eol)
    if s.startswith(";") or s.startswith("#"):
        return _Line("comment", raw, eol)
    if "=" in s:
        k, v = s.split("=", 1)
        op = ""
        k = k.strip()
        if k and k[0] in _OPS:
            op, k = k[0], k[1:].strip()
        if k:
            return _Line("kv", raw, eol, key=k, value=v.strip(), op=op)
    return _Line("raw", raw, eol)


class IniDocument:
    """Ordered, lossless UE INI document."""

    def __init__(self, encoding: str = "utf-8", bom: bool = False, newline: str = "\r\n"):
        self.encoding = encoding
        self.bom = bom
        self.newline = newline
        self._sections: list[_Section] = [_Section(None)]
        self._orig_non_ascii = False
        self.path: Optional[Path] = None
        self.existed = False

    # ------------------------------------------------------------------ construction
    @classmethod
    def parse(cls, text: str, encoding: str = "utf-8", bom: bool = False) -> "IniDocument":
        if "\x00" in text:
            raise IniError("INI text contains NUL characters (binary or wrongly decoded file)")
        crlf = text.count("\r\n")
        lf = text.count("\n") - crlf
        doc = cls(encoding=encoding, bom=bom, newline="\n" if lf > crlf else "\r\n")
        cur = doc._sections[0]
        for mo in _EOL_RX.finditer(text):
            chunk = mo.group(0)
            if not chunk:
                break
            if chunk.endswith("\r\n"):
                raw, eol = chunk[:-2], "\r\n"
            elif chunk.endswith(("\n", "\r")):
                raw, eol = chunk[:-1], chunk[-1]
            else:
                raw, eol = chunk, ""
            s = raw.strip()
            if s.startswith("[") and s.endswith("]") and len(s) > 2 and "=" not in s.split("]")[0]:
                cur = _Section(s[1:-1].strip(), raw, eol)
                doc._sections.append(cur)
            else:
                cur.lines.append(_parse_line(raw, eol))
        return doc

    @classmethod
    def from_bytes(cls, data: bytes) -> "IniDocument":
        if len(data) > MAX_INI_BYTES:
            raise IniError(f"INI file too large ({len(data)} bytes)")
        text, codec, bom = decode_bytes(data)
        doc = cls.parse(text, encoding=codec, bom=bom)
        doc._orig_non_ascii = not text.isascii()
        return doc

    @classmethod
    def load(cls, path: Union[str, Path]) -> "IniDocument":
        """Load a file; a missing file gives an empty document (CRLF, UTF-8, created on save)."""
        p = Path(path)
        if p.exists():
            doc = cls.from_bytes(p.read_bytes())
            doc.existed = True
        else:
            doc = cls()
        doc.path = p
        return doc

    # ------------------------------------------------------------------ serialisation
    def to_text(self) -> str:
        out: list[str] = []
        for sec in self._sections:
            if sec.name is not None:
                out.append(sec.header_raw)
                out.append(sec.header_eol)
            for ln in sec.lines:
                out.append(ln.text())
                out.append(ln.eol)
        return "".join(out)

    def _encoding_for_write(self, text: str) -> tuple[str, bool]:
        """Keep the file's encoding unless the new text cannot be represented safely in it."""
        codec, bom = self.encoding, self.bom
        if codec in ("utf-16-le", "utf-16-be"):
            return codec, bom
        if text.isascii():
            return codec, bom
        if codec == "utf-8" and (bom or self._orig_non_ascii):
            # file already was (BOM or non-ASCII) UTF-8 -> UE reads it as UTF-8, keep it
            return codec, bom
        if codec in ("cp1252", "latin-1"):
            try:
                text.encode(codec)
                return codec, bom
            except UnicodeEncodeError:
                pass
        # UE convention: non-ANSI content -> UTF-16 LE with BOM (always parsed correctly by FFileHelper)
        return "utf-16-le", True

    def to_bytes(self) -> bytes:
        text = self.to_text()
        codec, bom = self._encoding_for_write(text)
        self.encoding, self.bom = codec, bom
        data = text.encode(codec)
        return (_BOMS[codec] if bom else b"") + data

    # ------------------------------------------------------------------ helpers
    def _fix_eols(self) -> None:
        """Ensure every line that is followed by another line has an EOL (new lines are appended EOL-less)."""
        flat: list = []
        for sec in self._sections:
            if sec.name is not None:
                flat.append(("h", sec))
            for ln in sec.lines:
                flat.append(("l", ln))
        for i, (kind, obj) in enumerate(flat):
            last = i == len(flat) - 1
            if kind == "h":
                if not obj.header_eol and not last:
                    obj.header_eol = self.newline
            else:
                if not obj.eol and not last:
                    obj.eol = self.newline
        # a document we modified ends with a newline (UE writes one); untouched docs keep their state
        if flat:
            kind, obj = flat[-1]
            if kind == "h":
                if not obj.header_eol:
                    obj.header_eol = self.newline
            elif not obj.eol:
                obj.eol = self.newline

    def _matching(self, section: str) -> list[_Section]:
        ls = check_section(section).lower()
        return [s for s in self._sections if s.lname == ls]

    def _new_line(self, key: str, value: str, op: str = "") -> _Line:
        ln = _Line("kv", "", "", key=key, value=value, op=op)
        ln.dirty = True
        return ln

    # ------------------------------------------------------------------ queries
    def sections(self) -> list[str]:
        """Section names in order (duplicates included, as written)."""
        return [s.name for s in self._sections if s.name is not None]

    def has_section(self, section: str) -> bool:
        return bool(self._matching(section))

    def keys(self, section: str) -> list[str]:
        out = []
        for sec in self._matching(section):
            out += [ln.key for ln in sec.lines if ln.kind == "kv"]
        return out

    def items(self, section: str) -> list[tuple[str, str]]:
        """(key, value) pairs incl. op prefix on the key ('+Key') for array operator lines."""
        out = []
        for sec in self._matching(section):
            out += [(ln.op + ln.key, ln.value) for ln in sec.lines if ln.kind == "kv"]
        return out

    def get(self, section: str, key: str, default: Optional[str] = None) -> Optional[str]:
        """First plain (no operator) value of key in section, or default."""
        nk = _norm_key(check_key(key))
        for sec in self._matching(section):
            for ln in sec.lines:
                if ln.kind == "kv" and ln.op == "" and ln.nkey == nk:
                    return ln.value
        return default

    def get_all(self, section: str, key: str) -> list[str]:
        """All values of a repeated key (plain, '+' and '.' lines) in file order."""
        nk = _norm_key(check_key(key))
        out = []
        for sec in self._matching(section):
            for ln in sec.lines:
                if ln.kind == "kv" and ln.op in ("", "+", ".") and ln.nkey == nk:
                    out.append(ln.value)
        return out

    def count(self, section: str, key: str) -> int:
        nk = _norm_key(check_key(key))
        return sum(1 for sec in self._matching(section) for ln in sec.lines if ln.kind == "kv" and ln.nkey == nk)

    def find_array(self, section: str, base_key: str) -> dict[int, str]:
        """For structured array keys 'Base[i]=v' -> {i: v} (first occurrence wins)."""
        base = _norm_key(check_key(base_key))
        rx = re.compile(re.escape(base) + r"\[(\d{1,4})\]$")
        out: dict[int, str] = {}
        for sec in self._matching(section):
            for ln in sec.lines:
                if ln.kind == "kv" and ln.op == "":
                    m = rx.match(ln.nkey)
                    if m and int(m.group(1)) not in out:
                        out[int(m.group(1))] = ln.value
        return out

    # ------------------------------------------------------------------ mutations
    def ensure_section(self, section: str) -> _Section:
        name = check_section(section)
        found = self._matching(name)
        if found:
            return found[0]
        # separate from the previous content with one blank line, like UE does
        last = self._sections[-1]
        has_content = any(s.lines or s.name is not None for s in self._sections)
        if has_content:
            tail = last.lines[-1] if last.lines else None
            if tail is None or tail.kind != "blank":
                self._fix_eols()
                bl = _Line("blank", "", "")
                last.lines.append(bl)
        sec = _Section(name, f"[{name}]", "")
        self._sections.append(sec)
        self._fix_eols()
        return sec

    def set(self, section: str, key: str, value) -> bool:
        """Set a scalar key. Replaces the first plain occurrence (keeping its casing), removes further
        plain duplicates in all same-named sections, otherwise appends at the end of the section.
        Returns True if the document changed."""
        k = check_key(key)
        v = format_value(value)
        nk = _norm_key(k)
        secs = self._matching(section)
        changed = False
        first: Optional[_Line] = None
        for sec in secs:
            keep = []
            for ln in sec.lines:
                if ln.kind == "kv" and ln.op == "" and ln.nkey == nk:
                    if first is None:
                        first = ln
                        if ln.value != v:
                            ln.value = v
                            ln.dirty = True
                            changed = True
                        keep.append(ln)
                    else:
                        changed = True  # drop duplicate
                    continue
                keep.append(ln)
            sec.lines = keep
        if first is None:
            sec = secs[0] if secs else self.ensure_section(section)
            idx = sec.last_content_index()
            sec.lines.insert(idx, self._new_line(k, v))
            changed = True
        if changed:
            self._fix_eols()
        return changed

    def set_all(self, section: str, key: str, values: Iterable) -> bool:
        """Replace every occurrence (any operator) of a repeated key by plain lines with `values`,
        placed where the first old line was (or at the end of the section). Empty list = remove."""
        k = check_key(key)
        vals = [format_value(v) for v in values]
        nk = _norm_key(k)
        secs = self._matching(section)
        old_lines = [ln for sec in secs for ln in sec.lines if ln.kind == "kv" and ln.nkey == nk]
        if [(ln.op, ln.value) for ln in old_lines] == [("", v) for v in vals]:
            return False
        if old_lines:
            k = old_lines[0].key  # keep the casing the file already uses
        if not vals:
            return self.remove(section, k) > 0
        target_sec, target_idx = None, None
        for sec in secs:
            keep = []
            for ln in sec.lines:
                if ln.kind == "kv" and ln.nkey == nk:
                    if target_sec is None:
                        target_sec, target_idx = sec, len(keep)
                    continue
                keep.append(ln)
            sec.lines = keep
        if target_sec is None:
            target_sec = secs[0] if secs else self.ensure_section(section)
            target_idx = target_sec.last_content_index()
        new_lines = [self._new_line(k, v) for v in vals]
        target_sec.lines[target_idx:target_idx] = new_lines
        self._fix_eols()
        return True

    def remove(self, section: str, key: str) -> int:
        """Remove all lines of key (any operator) in all same-named sections. Returns count removed."""
        nk = _norm_key(check_key(key))
        n = 0
        for sec in self._matching(section):
            before = len(sec.lines)
            sec.lines = [ln for ln in sec.lines if not (ln.kind == "kv" and ln.nkey == nk)]
            n += before - len(sec.lines)
        if n:
            self._fix_eols()
        return n

    def remove_array(self, section: str, base_key: str, keep: Iterable[int] = ()) -> int:
        """Remove 'Base[i]' lines except indices in keep."""
        base = _norm_key(check_key(base_key))
        keep = set(keep)
        rx = re.compile(re.escape(base) + r"\[(\d{1,4})\]$")
        n = 0
        for sec in self._matching(section):
            out = []
            for ln in sec.lines:
                if ln.kind == "kv":
                    m = rx.match(ln.nkey)
                    if m and int(m.group(1)) not in keep:
                        n += 1
                        continue
                out.append(ln)
            sec.lines = out
        if n:
            self._fix_eols()
        return n

    def remove_section(self, section: str) -> bool:
        ls = check_section(section).lower()
        before = len(self._sections)
        self._sections = [s for s in self._sections if s.lname != ls]
        if len(self._sections) != before:
            self._fix_eols()
            return True
        return False

    # ------------------------------------------------------------------ diagnostics
    def problems(self) -> list[dict]:
        """Lines that are not key=value/comment/blank, keys before any section. For the raw editor."""
        out = []
        lineno = 0
        for sec in self._sections:
            if sec.name is not None:
                lineno += 1
            for ln in sec.lines:
                lineno += 1
                if ln.kind == "raw":
                    out.append({"line": lineno, "kind": "no_equals", "text": ln.raw[:200]})
                elif ln.kind == "kv" and sec.name is None:
                    out.append({"line": lineno, "kind": "outside_section", "text": ln.raw[:200]})
        return out

    # ------------------------------------------------------------------ persistence
    def save(self, path: Union[str, Path, None] = None, history_dir: Union[str, Path, None] = None,
             keep: int = HISTORY_KEEP, *, expected=...) -> bool:
        """Atomically write. If the bytes are identical to the file on disk nothing happens (returns False).
        Before replacing an existing file its previous content is copied to history_dir (last `keep`)."""
        p = Path(path) if path is not None else self.path
        if p is None:
            raise IniError("no path to save to")
        data = self.to_bytes()
        old = p.read_bytes() if p.exists() else None
        if expected is not ... and expected != old:
            raise IniChanged()
        if old == data:
            return False
        if old is not None and history_dir is not None:
            save_history(history_dir, p.name, old, keep=keep)
        atomic_write_bytes(p, data, expected=old)
        self.path = p
        self.existed = True
        return True


# --------------------------------------------------------------------------------------- files & history
def atomic_write_bytes(path: Union[str, Path], data: bytes, retries: int = 6, *, expected=...) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        delay = 0.05
        for attempt in range(max(1, retries)):
            try:
                if expected is not ... and expected != (p.read_bytes() if p.exists() else None):
                    raise IniChanged()
                os.replace(name, p)
                return
            except PermissionError:
                if attempt >= retries - 1:
                    raise
                time.sleep(delay)
                delay *= 2
    finally:
        Path(name).unlink(missing_ok=True)


def _ts() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")


_HIST_RX = re.compile(r"^(?P<name>.+)\.(?P<ts>\d{8}-\d{6}-\d{6})\.ini$")


def save_history(history_dir: Union[str, Path], filename: str, data: bytes, keep: int = HISTORY_KEEP) -> Path:
    d = Path(history_dir)
    d.mkdir(parents=True, exist_ok=True)
    target = d / f"{filename}.{_ts()}.ini"
    n = 0
    while target.exists():  # same microsecond (tests) – make unique
        n += 1
        target = d / f"{filename}.{_ts()}{n}.ini"
    atomic_write_bytes(target, data)
    prune_history(d, filename, keep)
    return target


def list_history(history_dir: Union[str, Path], filename: str) -> list[dict]:
    """Newest first: [{version, file, ts, size}]"""
    d = Path(history_dir)
    if not d.is_dir():
        return []
    out = []
    for f in d.iterdir():
        m = _HIST_RX.match(f.name)
        if m and m.group("name").lower() == filename.lower():
            try:
                st = f.stat()
            except OSError:
                continue
            out.append({"version": m.group("ts"), "file": f.name, "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda x: (x["version"], x["file"]), reverse=True)
    return out


def prune_history(history_dir: Union[str, Path], filename: str, keep: int = HISTORY_KEEP) -> int:
    items = list_history(history_dir, filename)
    removed = 0
    for it in items[max(keep, 0):]:
        try:
            (Path(history_dir) / it["file"]).unlink()
            removed += 1
        except OSError:
            pass
    return removed


def iter_kv(doc: IniDocument) -> Iterator[tuple[Optional[str], str, str, str]]:
    """(section, op, key, value) for every key line – used by validators."""
    for sec in doc._sections:
        for ln in sec.lines:
            if ln.kind == "kv":
                yield sec.name, ln.op, ln.key, ln.value
