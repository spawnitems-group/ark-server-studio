"""
steam.py - SteamCMD / build-id / CurseForge helpers for an ASA server manager.  ENGINE-B.
Standard library only.  Port of the tested reference audit/ref_steam.py (public API stable).

Contents
--------
* parse_vdf()                - small, tolerant Valve KeyValues (text VDF / ACF) parser
* read_app_manifest()        - installed build info from steamapps/appmanifest_2430930.acf
* parse_app_info_print()     - extract branches/buildid from `steamcmd +app_info_print` output
* LatestBuildResolver        - latest public buildid via api.steamcmd.net -> steamcmd fallback, TTL cache
* check_server_update()      - installed vs latest, never downloads the game
* parse_steamcmd_line()      - progress / success / error classification of SteamCMD output
* SteamCmd                   - robust runner (progress callback, retries, timeout, kill)
* ModInfoClient              - CurseForge mod metadata: official API with key, cfwidget without key
* ModUpdateTracker           - "did any mod publish a new server file since the server started?"
* scan_installed_mods()      - what the server itself downloaded (Mods/83374 + library.json, defensive)
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

ASA_SERVER_APPID = 2430930
ASA_CURSEFORGE_GAME_ID = 83374
STEAMCMD_WIN_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip"
STEAMCMD_NET_URL = "https://api.steamcmd.net/v1/info/{appid}"
CF_API = "https://api.curseforge.com"
CFWIDGET_API = "https://api.cfwidget.com/{id}"
USER_AGENT = "SpawnItemsArkServerStudio/2.0 (+stdlib urllib)"

_log = logging.getLogger(__name__)


# =============================================================== VDF / ACF
class VdfError(ValueError):
    pass


_VDF_ESC = {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "r": "\r"}


def _vdf_tokens(text: str):
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n﻿":
            i += 1
        elif c == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
        elif c in "{}":
            yield c, None
            i += 1
        elif c == '"':
            i += 1
            out = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    out.append(_VDF_ESC.get(text[i + 1], "\\" + text[i + 1]))
                    i += 2
                else:
                    out.append(text[i])
                    i += 1
            if i >= n:
                raise VdfError("unterminated string")
            i += 1
            yield "s", "".join(out)
        elif c == "[":                      # conditional like [$WIN32] -> ignore
            j = text.find("]", i)
            i = n if j < 0 else j + 1
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n{}"':
                j += 1
            yield "s", text[i:j]
            i = j


def parse_vdf(text: str) -> Dict[str, Any]:
    """Parse text KeyValues into nested dicts. Keys are kept as-is; a lowercase
    lookup helper is vget().  Duplicate keys: the last one wins."""
    root: Dict[str, Any] = {}
    stack = [root]
    key: Optional[str] = None
    for kind, val in _vdf_tokens(text):
        if kind == "s":
            if key is None:
                key = val
            else:
                stack[-1][key] = val
                key = None
        elif kind == "{":
            if key is None:
                raise VdfError("'{' without key")
            d: Dict[str, Any] = {}
            stack[-1][key] = d
            stack.append(d)
            key = None
        else:  # "}"
            if len(stack) == 1:
                raise VdfError("unbalanced '}'")
            stack.pop()
            key = None
    if len(stack) != 1:
        raise VdfError("unbalanced '{'")
    return root


def vget(d: Any, *path: str, default=None):
    """Case-insensitive nested lookup."""
    cur = d
    for p in path:
        if not isinstance(cur, dict):
            return default
        if p in cur:
            cur = cur[p]
            continue
        pl = p.lower()
        for k, v in cur.items():
            if k.lower() == pl:
                cur = v
                break
        else:
            return default
    return cur


# ACF StateFlags bits (EAppState)
STATE_FLAGS = {
    0x1: "Uninstalled", 0x2: "UpdateRequired", 0x4: "FullyInstalled", 0x8: "Encrypted",
    0x10: "Locked", 0x20: "FilesMissing", 0x40: "AppRunning", 0x80: "FilesCorrupt",
    0x100: "UpdateRunning", 0x200: "UpdatePaused", 0x400: "UpdateStarted",
    0x800: "Uninstalling", 0x1000: "BackupRunning", 0x10000: "Reconfiguring",
    0x20000: "Validating", 0x40000: "AddingFiles", 0x80000: "Preallocating",
    0x100000: "Downloading", 0x200000: "Staging", 0x400000: "Committing",
    0x800000: "UpdateStopping",
}


def decode_state_flags(flags: int) -> List[str]:
    return [name for bit, name in STATE_FLAGS.items() if flags & bit] or ["Invalid"]


@dataclass
class InstalledBuild:
    appid: int
    buildid: Optional[int]
    state_flags: int
    states: List[str]
    last_updated: Optional[int]       # unix time
    target_buildid: Optional[int]     # != buildid while an update is pending/half done
    bytes_to_download: Optional[int]
    bytes_downloaded: Optional[int]
    branch: str
    manifest_path: str

    @property
    def healthy(self) -> bool:
        return self.state_flags == 4

    @property
    def update_pending(self) -> bool:
        return bool(self.state_flags & 0x2) or (
            bool(self.target_buildid) and self.target_buildid != self.buildid)


def _int(v) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def read_app_manifest(install_dir: os.PathLike, appid: int = ASA_SERVER_APPID) -> Optional[InstalledBuild]:
    """Read <install_dir>/steamapps/appmanifest_<appid>.acf (install_dir = force_install_dir)."""
    p = Path(install_dir) / "steamapps" / f"appmanifest_{appid}.acf"
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        st = vget(parse_vdf(text), "AppState", default={}) or {}
    except VdfError:
        # half-written file (SteamCMD writes it during updates) -> regex fallback
        st = {k: v for k, v in re.findall(r'"(\w+)"\s+"([^"]*)"', text)}
    flags = _int(vget(st, "StateFlags")) or 0
    branch = vget(st, "UserConfig", "BetaKey") or vget(st, "MountedConfig", "BetaKey") or "public"
    return InstalledBuild(
        appid=appid, buildid=_int(vget(st, "buildid")), state_flags=flags,
        states=decode_state_flags(flags), last_updated=_int(vget(st, "LastUpdated")),
        target_buildid=_int(vget(st, "TargetBuildID")),
        bytes_to_download=_int(vget(st, "BytesToDownload")),
        bytes_downloaded=_int(vget(st, "BytesDownloaded")),
        branch=branch, manifest_path=str(p))


# =============================================================== latest build
def parse_app_info_print(output: str, appid: int = ASA_SERVER_APPID) -> Optional[Dict[str, Any]]:
    """Find the `"<appid>" { ... }` block in steamcmd output and parse it.
    Returns the app dict (with 'depots' -> 'branches') or None."""
    m = re.search(r'^\s*"%d"\s*$' % appid, output, re.M)
    if not m:
        return None
    start = output.find("{", m.end())
    if start < 0:
        return None
    depth, i, in_str = 0, start, False
    while i < len(output):
        c = output[i]
        if in_str:
            if c == "\\":
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return vget(parse_vdf('"a" ' + output[start:i + 1]), "a")
                except VdfError:
                    return None
        i += 1
    return None


def branch_build_from_appinfo(app: Dict[str, Any], branch: str = "public") -> Optional[Dict[str, Any]]:
    b = vget(app, "depots", "branches", branch)
    if not isinstance(b, dict) or _int(b.get("buildid")) is None:
        return None
    return {"buildid": _int(b.get("buildid")), "timeupdated": _int(b.get("timeupdated")),
            "branch": branch}


def _http_get_json(url: str, *, headers: Optional[Dict[str, str]] = None, timeout: float = 15.0,
                   data: Optional[bytes] = None, method: Optional[str] = None):
    """Returns (status, parsed_json_or_None). Never raises for HTTP status codes."""
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, (e.read() or b"")
    try:
        return status, json.loads(raw.decode("utf-8")) if raw else None
    except (ValueError, UnicodeDecodeError):
        return status, None


class LatestBuildResolver:
    """Latest buildid of a branch without downloading the game.

    Order: api.steamcmd.net (fast, no SteamCMD needed) -> local steamcmd
    `+login anonymous +app_info_update 1 +app_info_print <id> +quit`.
    Results are cached for `ttl` seconds.  http_get is injectable for tests.
    """

    def __init__(self, steamcmd_exe: Optional[str] = None, appid: int = ASA_SERVER_APPID,
                 ttl: float = 600.0, http_get: Callable = _http_get_json,
                 order: Iterable[str] = ("steamcmd_net", "steamcmd")):
        self.steamcmd_exe, self.appid, self.ttl = steamcmd_exe, appid, ttl
        self.http_get, self.order = http_get, tuple(order)
        self._cache: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self.errors: List[str] = []

    def latest(self, branch: str = "public", force: bool = False) -> Optional[Dict[str, Any]]:
        with self._lock:
            c = self._cache.get(branch)
            if c and not force and time.time() - c["_at"] < self.ttl:
                return c
            self.errors = []
            for src in self.order:
                try:
                    res = getattr(self, "_from_" + src)(branch)
                except Exception as e:  # noqa: BLE001 - every source may fail
                    res = None
                    self.errors.append(f"{src}: {e}")
                if res:
                    res.update(source=src, _at=time.time())
                    self._cache[branch] = res
                    return res
            return None

    def _from_steamcmd_net(self, branch: str):
        status, js = self.http_get(STEAMCMD_NET_URL.format(appid=self.appid), timeout=15)
        if status != 200 or not isinstance(js, dict) or js.get("status") != "success":
            raise RuntimeError(f"HTTP {status}")
        app = (js.get("data") or {}).get(str(self.appid))
        return branch_build_from_appinfo(app or {}, branch)

    def _from_steamcmd(self, branch: str):
        if not self.steamcmd_exe or not Path(self.steamcmd_exe).exists():
            raise RuntimeError("steamcmd not installed")
        # app_info_update 1 forces a refresh of the (often stale) local appinfo cache.
        # The first run after a SteamCMD self-update sometimes prints nothing -> 2 tries.
        for _ in range(2):
            r = SteamCmd(self.steamcmd_exe).run(
                ["+login", "anonymous", "+app_info_update", "1",
                 "+app_info_print", str(self.appid), "+quit"], timeout=120, retries=0)
            app = parse_app_info_print(r.output, self.appid)
            res = branch_build_from_appinfo(app or {}, branch) if app else None
            if res:
                return res
        raise RuntimeError("no app_info in steamcmd output")


def check_server_update(install_dir: os.PathLike, resolver: LatestBuildResolver,
                        branch: Optional[str] = None) -> Dict[str, Any]:
    """{'installed', 'latest', 'update_available', 'reason'} - never downloads."""
    inst = read_app_manifest(install_dir, resolver.appid)
    br = branch or (inst.branch if inst else "public")
    latest = resolver.latest(br)
    out: Dict[str, Any] = {"installed": asdict(inst) if inst else None,
                           "latest": {k: v for k, v in (latest or {}).items() if not k.startswith("_")} or None,
                           "update_available": None, "reason": ""}
    if inst is None:
        out.update(update_available=True, reason="not installed")
    elif inst.update_pending or not inst.healthy:
        out.update(update_available=True, reason="manifest state: " + ",".join(inst.states))
    elif latest is None:
        out["reason"] = "latest build unknown: " + "; ".join(resolver.errors)
    else:
        out["update_available"] = int(latest["buildid"]) > int(inst.buildid)
        out["reason"] = f"{inst.buildid} -> {latest['buildid']}" if out["update_available"] else "up to date"
    return out


# =============================================================== SteamCMD output
APP_STATE_ERRORS = {
    0x2: ("unknown/update failed (check logs/content_log.txt)", True),
    0x6: ("no connection to content servers", True),
    0x10E: ("transient update failure", True),
    0x202: ("not enough disk space", False),
    0x206: ("unknown (see content_log.txt)", True),
    0x212: ("not enough disk space", False),
    0x402: ("connection problem with Steam", True),
    0x602: ("update failed (often permissions / file locked by running server)", True),
    0x606: ("disk write failure (permissions / antivirus / path)", False),
    0x626: ("missing update files", True),
    0x6A6: ("corrupt update files - run with validate", True),
}
PROGRESS_STATES = {0x3: "reconfiguring", 0x5: "verifying", 0x11: "preallocating",
                   0x61: "downloading", 0x81: "verifying update", 0x101: "committing"}

_RE_PROGRESS = re.compile(
    r"Update state \(0x([0-9a-fA-F]+)\)\s*([^,]*),\s*progress:\s*([\d.]+)\s*\((\d+)\s*/\s*(\d+)\)")
_RE_SELFUPDATE = re.compile(r"^\[\s*(\d+)%\]\s*(.*)$")
_RE_STATE_ERR = re.compile(r"Error! App '(\d+)' state is 0x([0-9a-fA-F]+) after update job", re.I)
_RE_FAILED = re.compile(r"ERROR! Failed to install app '(\d+)' \(([^)]*)\)", re.I)
_RE_SUCCESS = re.compile(r"Success! App '(\d+)' (fully installed|already up to date)", re.I)


def parse_steamcmd_line(line: str) -> Optional[Dict[str, Any]]:
    """Classify one line of SteamCMD output. Returns None for noise."""
    line = line.strip()
    if not line:
        return None
    m = _RE_PROGRESS.search(line)
    if m:
        code = int(m.group(1), 16)
        done, total = int(m.group(4)), int(m.group(5))
        pct = float(m.group(3))
        return {"kind": "progress", "state": code,
                "phase": m.group(2).strip() or PROGRESS_STATES.get(code, hex(code)),
                "percent": max(0.0, min(100.0, pct)), "done": done, "total": total}
    m = _RE_SELFUPDATE.match(line)
    if m:
        return {"kind": "selfupdate", "percent": float(m.group(1)), "text": m.group(2)}
    if line.startswith("[----]"):
        return {"kind": "selfupdate", "percent": None, "text": line[6:].strip()}
    m = _RE_SUCCESS.search(line)
    if m:
        return {"kind": "success", "appid": int(m.group(1)),
                "already_up_to_date": "already" in m.group(2).lower()}
    m = _RE_STATE_ERR.search(line)
    if m:
        code = int(m.group(2), 16)
        meaning, retry = APP_STATE_ERRORS.get(code, ("unknown error", True))
        return {"kind": "error", "code": code, "message": meaning, "retryable": retry, "line": line}
    m = _RE_FAILED.search(line)
    if m:
        reason = m.group(2)
        retry = reason.lower() not in ("no subscription", "invalid platform", "disk write failure")
        return {"kind": "error", "code": None, "message": reason, "retryable": retry, "line": line}
    low = line.lower()
    if "timed out" in low or ("failed" in low and "login" in low) or low.startswith("error!"):
        return {"kind": "error", "code": None, "message": line, "retryable": True, "line": line}
    if "fatal error" in low or "disk write failure" in low or "not enough disk" in low:
        return {"kind": "error", "code": None, "message": line, "retryable": False, "line": line}
    return {"kind": "info", "text": line}


@dataclass
class SteamCmdResult:
    ok: bool
    returncode: Optional[int]
    attempts: int
    output: str
    error: Optional[Dict[str, Any]] = None
    already_up_to_date: bool = False
    timed_out: bool = False
    cancelled: bool = False


class _SteamProgressLog:
    """Only newly appended progress lines. Never infer success from a shared log."""

    def __init__(self, workdir):
        self.path = Path(workdir) / "logs" / "console_log.txt"
        try:
            self.offset = self.path.stat().st_size
        except OSError:
            self.offset = 0

    def poll(self):
        try:
            with self.path.open("rb") as stream:
                end = stream.seek(0, 2)
                if end < self.offset:
                    self.offset = 0
                stream.seek(max(self.offset, end - 65536))
                data = stream.read(65536)
                complete = data[:data.rfind(b"\n") + 1]
                self.offset = stream.tell() - len(data) + len(complete)
        except OSError:
            return None
        for line in reversed(complete.splitlines()):
            if b"Update state (" in line:
                try:
                    event = parse_steamcmd_line(line.decode("utf8", "replace"))
                except ValueError:
                    continue
                if event and event["kind"] == "progress":
                    return event
        return None


class SteamCmd:
    """Run steamcmd with live progress parsing.

    * Splits output on both \\r and \\n (SteamCMD redraws progress lines).
    * Reads the pipe in binary chunks so progress is not held back by
      line buffering on our side.  NOTE: SteamCMD itself may block-buffer when
      its stdout is a pipe. During app updates also follow the Steam console log.
    * stdin=DEVNULL so it can never hang on the interactive 'Steam>' prompt.
    * Retries on retryable errors and on 'no success line' (e.g. first run that
      only self-updated, which commonly exits with code 7).
    * Hard timeout + cancel() kill the whole process.
    """

    def __init__(self, exe: str, workdir: Optional[str] = None):
        self.exe = str(exe)
        self.workdir = workdir or str(Path(self.exe).parent)
        self._proc: Optional[subprocess.Popen] = None
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()
        # Only the polling thread terminates the child, avoiding concurrent tree kills.

    def app_update(self, install_dir: str, appid: int = ASA_SERVER_APPID, validate: bool = False,
                   branch: Optional[str] = None, **kw) -> SteamCmdResult:
        # force_install_dir MUST come before +login (Valve docs).
        args = ["+force_install_dir", str(install_dir), "+login", "anonymous", "+app_update", str(appid)]
        if branch and branch != "public":
            args += ["-beta", branch]
        if validate:
            args.append("validate")
        args.append("+quit")
        return self.run(args, expect_success=True, **kw)

    def run(self, args: List[str], *, on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
            timeout: float = 4 * 3600, idle_timeout: float = 900, retries: int = 2,
            expect_success: bool = False, retry_delay: float = 5.0) -> SteamCmdResult:
        self._cancel.clear()
        attempt, res = 0, None
        while True:
            attempt += 1
            res = self._run_once(args, on_event, timeout, idle_timeout)
            res.attempts = attempt
            if res.cancelled:
                return res
            if expect_success:
                res.ok = res.error is None and res.ok
            else:
                res.ok = res.error is None and not res.timed_out and res.returncode in (0, None, 7)
            if res.ok:
                return res
            retryable = res.error.get("retryable", True) if res.error else True
            if attempt > retries or not retryable:
                return res
            if on_event:
                on_event({"kind": "retry", "attempt": attempt + 1, "reason": res.error})
            if self._cancel.wait(retry_delay):
                res.cancelled = True
                return res

    def _run_once(self, args, on_event, timeout, idle_timeout) -> SteamCmdResult:
        cmd = [self.exe] + list(args)
        tail = _SteamProgressLog(self.workdir) if "+app_update" in args else None
        next_poll = time.monotonic() + 1
        latest = {}
        event_lock = threading.Lock()

        def emit(event):
            with event_lock:
                if event["kind"] == "progress":
                    phase = event["state"]
                    if phase in latest and (phase != next(reversed(latest)) or
                                            event["done"] <= latest[phase]):
                        return
                    latest[phase] = event["done"]
                elif latest and event["kind"] == "selfupdate":
                    return
                if on_event:
                    on_event(event)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            p = subprocess.Popen(cmd, cwd=self.workdir, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 creationflags=flags, bufsize=0)
        except OSError as e:
            return SteamCmdResult(False, None, 0, "", {"kind": "error", "message": str(e), "retryable": False})
        self._proc = p
        lines: List[str] = []
        state = {"error": None, "success": False, "uptodate": False, "last": time.monotonic()}

        def reader():
            buf = b""
            while True:
                chunk = p.stdout.read1(4096) if hasattr(p.stdout, "read1") else p.stdout.read(4096)
                if not chunk:
                    break
                state["last"] = time.monotonic()
                buf += chunk
                parts = re.split(rb"[\r\n]", buf)
                buf = parts.pop()
                for raw in parts:
                    self._handle(raw, lines, state, emit)
            if buf:
                self._handle(buf, lines, state, emit)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        start, timed_out = time.monotonic(), False
        while p.poll() is None:
            if self._cancel.is_set():
                _kill_tree(p)
                break
            now = time.monotonic()
            if tail and now >= next_poll:
                next_poll = now + 1
                event = tail.poll()
                if event:
                    state["last"] = now
                    try:
                        emit(event)
                    except Exception:  # noqa: BLE001 - callbacks are optional
                        pass
            if now - start > timeout or now - state["last"] > idle_timeout:
                timed_out = True
                _kill_tree(p)
                break
            time.sleep(0.2)
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        t.join(timeout=5)
        try:
            p.stdout.close()
        except OSError:
            pass
        self._proc = None
        err = state["error"]
        if timed_out and not err:
            err = {"kind": "error", "message": "steamcmd timed out", "retryable": True}
        if not err and not state["success"] and any("app_update" == a.lstrip("+") for a in args):
            err = {"kind": "error", "message": f"no success message (exit code {p.returncode})",
                   "retryable": True}
        return SteamCmdResult(ok=state["success"] and not err, returncode=p.returncode, attempts=1,
                              output="\n".join(lines), error=err,
                              already_up_to_date=state["uptodate"], timed_out=timed_out,
                              cancelled=self._cancel.is_set())

    @staticmethod
    def _handle(raw: bytes, lines, state, on_event):
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            return
        lines.append(line)
        ev = parse_steamcmd_line(line)
        if not ev:
            return
        if ev["kind"] == "success":
            state["success"] = True
            state["uptodate"] = ev["already_up_to_date"]
        elif ev["kind"] == "error":
            state["error"] = ev
        if on_event:
            try:
                on_event(ev)
            except Exception:  # noqa: BLE001 - UI callback must not kill reader
                pass


def _kill_tree(p: subprocess.Popen):
    try:
        if os.name == "nt":
            from . import winproc
            if p.poll() is None and not winproc.kill_tree(p.pid, timeout=1):
                p.kill()
        else:
            p.kill()
    except Exception:  # noqa: BLE001
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass


# =============================================================== CurseForge mods
ASA_CF_URL_PART = "/ark-survival-ascended/"
# Platform tags found in ASA mod file names (e.g. "cdl-windowsserver-3.zip", "cdl-ps5-3.zip", "cdl-xboxxs-3.zip")
_PLATFORM_TAGS = (("windowsserver", "windowsserver"), ("ps5", "ps5"), ("xboxxs", "xbox"), ("xboxseries", "xbox"),
                  ("xsx", "xbox"), ("xbox", "xbox"), ("wingdk", "windows"), ("windows", "windows"))


@dataclass
class ModInfo:
    id: int
    name: str = ""
    summary: str = ""
    thumbnail: str = ""
    url: str = ""
    latest_file_id: Optional[int] = None         # newest server file if detectable, else newest file
    latest_file_name: str = ""
    latest_file_date: str = ""                   # ISO-8601 UTC
    source: str = ""                             # "curseforge" | "cfwidget" | "cache" | ""
    found: bool = True
    error: str = ""
    fetched_at: float = field(default_factory=time.time)
    # ---- v2 additions (all optional, old caches still load)
    error_code: str = ""                         # "" | not_found | not_asa | network | pending | api_key
    slug: str = ""
    downloads: Optional[int] = None
    authors: List[str] = field(default_factory=list)
    categories: List[str] = field(default_factory=list)
    platforms: List[str] = field(default_factory=list)   # from file names: windowsserver, windows, ps5, xbox
    crossplay: Optional[bool] = None             # True: console files exist; False: PC only; None: unknown
    created: str = ""

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ModInfo":
        """Tolerant constructor (ignores unknown keys, e.g. from newer caches)."""
        names = set(cls.__dataclass_fields__)
        kw = {k: v for k, v in (d or {}).items() if k in names}
        kw.setdefault("id", 0)
        return cls(**kw)

    def to_api(self) -> Dict[str, Any]:
        """JSON shape of /api/mods/info (ARCHITECTURE §6) plus a few extras."""
        return {"id": str(self.id), "name": self.name, "summary": self.summary, "thumb": self.thumbnail,
                "url": self.url or (f"https://www.curseforge.com/ark-survival-ascended/mods/{self.slug}"
                                    if self.slug else ""),
                "updated": self.latest_file_date or None, "downloads": self.downloads, "authors": list(self.authors),
                "server_file_id": self.latest_file_id, "server_file_name": self.latest_file_name,
                "crossplay": self.crossplay, "platforms": list(self.platforms), "categories": list(self.categories),
                "found": self.found, "error_code": self.error_code or ("" if self.found else "not_found"),
                "error": self.error, "source": self.source, "slug": self.slug, "fetched_at": self.fetched_at}


def file_platform(name: str) -> Optional[str]:
    n = str(name or "").lower().replace(" ", "").replace("_", "-")
    for tag, plat in _PLATFORM_TAGS:
        if tag in n:
            return plat
    return None


def _platforms_of(files: List[Dict[str, Any]], *name_keys: str) -> List[str]:
    found: List[str] = []
    for f in files or []:
        txt = " ".join(str(f.get(k, "")) for k in name_keys) + " " + " ".join(map(str, f.get("gameVersions", []) or []))
        for part in re.split(r"[\s]+", txt):
            p = file_platform(part)
            if p and p not in found:
                found.append(p)
    return found


def _crossplay_from(platforms: List[str]) -> Optional[bool]:
    if not platforms:
        return None
    if "ps5" in platforms or "xbox" in platforms:
        return True
    return False


def _pick_server_file(files: List[Dict[str, Any]], id_key: str, name_key: str, date_key: str):
    """Prefer files whose name/gameVersions say 'WindowsServer'; else newest file."""
    def is_server(f):
        txt = (str(f.get(name_key, "")) + " " + str(f.get("displayName", "")) + " " +
               " ".join(map(str, f.get("gameVersions", []) or []))).lower().replace(" ", "")
        return "windowsserver" in txt
    pool = [f for f in files if is_server(f)] or list(files)
    if not pool:
        return None
    return max(pool, key=lambda f: (str(f.get(date_key, "")), _int(f.get(id_key)) or 0))


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,120}$")


class ModInfoClient:
    """Mod name/thumbnail/latest file.

    * With an API key (settings): official CurseForge Core API, batch POST /v1/mods.
    * Without key: api.cfwidget.com/<projectId> (public, keyless, cached <= 1 h
      server-side, 202 = queued -> retry). Be polite: sequential, cached.
    * Results are cached on disk (JSON) for `ttl` seconds; on network failure
      the stale cache is returned (source='cache').
    * v2: slug lookup (curseforge.com/ark-survival-ascended/mods/<slug>), error
      codes, platform/crossplay detection, ASA check (other games -> not_asa).
    """

    def __init__(self, api_key: Optional[str] = None, cache_file: Optional[str] = None,
                 ttl: float = 3600.0, http_get: Callable = None, timeout: float = 15.0):
        self.api_key = (api_key or "").strip() or None
        # http_get resolved at call time so tests can patch the module function
        self.cache_file, self.ttl, self._http_get, self.timeout = cache_file, ttl, http_get, timeout
        self._lock = threading.Lock()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._slugs: Dict[str, int] = {}
        self.last_error: str = ""
        if cache_file:
            try:
                data = json.loads(Path(cache_file).read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    slugs = data.pop("__slugs__", {})
                    self._slugs = {str(k): int(v) for k, v in (slugs or {}).items() if _int(v)}
                    self._cache = {k: v for k, v in data.items() if isinstance(v, dict)}
            except (OSError, ValueError, TypeError):
                self._cache = {}

    @property
    def http_get(self) -> Callable:
        return self._http_get or _http_get_json

    @http_get.setter
    def http_get(self, fn: Callable) -> None:
        self._http_get = fn

    @staticmethod
    def parse_ids(mod_ids: Iterable[Any]) -> List[int]:
        ids: List[int] = []
        for m in mod_ids:
            found = re.findall(r"\d{4,}", str(m))
            n = _int(found[-1]) if found else None
            if n and n not in ids:
                ids.append(n)
        return ids

    def cached(self, mod_id: Any) -> Optional[ModInfo]:
        """Cached info regardless of age (no network)."""
        with self._lock:
            c = self._cache.get(str(_int(mod_id)))
        return ModInfo.from_dict({**c, "source": "cache"}) if c else None

    def get_mods(self, mod_ids: Iterable[Any], force: bool = False) -> Dict[int, ModInfo]:
        ids = self.parse_ids(mod_ids)
        out: Dict[int, ModInfo] = {}
        todo = []
        with self._lock:
            for i in ids:
                c = self._cache.get(str(i))
                if c and not force and time.time() - c.get("fetched_at", 0) < self.ttl:
                    out[i] = ModInfo.from_dict(c)
                else:
                    todo.append(i)
        fetched: Dict[int, ModInfo] = {}
        if todo and self.api_key:
            try:
                fetched = self._fetch_curseforge(todo)
            except Exception as e:  # noqa: BLE001 - fall back to keyless
                self.last_error = str(e)
                _log.info("CurseForge API failed (%s) - falling back to cfwidget", e)
                fetched = {}
        for i in todo:
            if i in fetched:
                continue
            try:
                fetched[i] = self._fetch_cfwidget(i)
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                with self._lock:
                    c = self._cache.get(str(i))
                code = "pending" if "202" in str(e) else "network"
                fetched[i] = (ModInfo.from_dict({**c, "source": "cache"}) if c
                              else ModInfo(i, found=False, error=str(e), error_code=code))
        with self._lock:
            changed = False
            for i, mi in fetched.items():
                if mi.found and mi.source != "cache":
                    self._cache[str(i)] = asdict(mi)
                    if mi.slug:
                        self._slugs[mi.slug] = i
                    changed = True
            if changed:
                self._save()
        out.update(fetched)
        return {i: out[i] for i in ids if i in out}

    def id_for_slug(self, slug: str, force: bool = False) -> Optional[ModInfo]:
        """Resolve a CurseForge project slug (ASA) to ModInfo. None = not found.

        Raises on network errors (caller decides how to report)."""
        slug = str(slug or "").strip().lower()
        if not _SLUG_RE.match(slug):
            return None
        with self._lock:
            known = self._slugs.get(slug)
        if known and not force:
            res = self.get_mods([known]).get(known)
            if res and res.found:
                return res
        info: Optional[ModInfo] = None
        if self.api_key:
            try:
                info = self._slug_curseforge(slug)
            except Exception as e:  # noqa: BLE001
                _log.info("CurseForge slug search failed (%s) - trying cfwidget", e)
                info = None
        if info is None:
            info = self._fetch_cfwidget_path(f"ark-survival-ascended/mods/{slug}", None)
        if info is not None and info.found:
            info.slug = info.slug or slug
            with self._lock:
                self._cache[str(info.id)] = asdict(info)
                self._slugs[slug] = info.id
                self._save()
        return info if (info is not None and info.found) else None

    def _save(self):
        if not self.cache_file:
            return
        try:
            data = dict(self._cache)
            data["__slugs__"] = dict(self._slugs)
            Path(self.cache_file).parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file + ".tmp"
            Path(tmp).write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp, self.cache_file)
        except OSError as e:
            _log.warning("cannot write mod cache %s: %s", self.cache_file, e)

    # ---------------------------------------------------------- CurseForge Core API (key)
    def _cf_mod(self, d: Dict[str, Any]) -> Optional[ModInfo]:
        mid = _int(d.get("id"))
        if not mid:
            return None
        if _int(d.get("gameId")) not in (None, ASA_CURSEFORGE_GAME_ID):
            return ModInfo(mid, name=d.get("name", ""), found=False, source="curseforge",
                           error="not an ARK: Survival Ascended mod", error_code="not_asa")
        files = d.get("latestFiles") or []
        f = _pick_server_file(files, "id", "fileName", "fileDate")
        plats = _platforms_of(files, "fileName", "displayName")
        return ModInfo(
            mid, name=d.get("name", ""), summary=d.get("summary", ""),
            thumbnail=(d.get("logo") or {}).get("thumbnailUrl", "") or "",
            url=(d.get("links") or {}).get("websiteUrl", "") or "",
            latest_file_id=_int(f.get("id")) if f else None,
            latest_file_name=f.get("fileName", "") if f else "",
            latest_file_date=(f.get("fileDate") if f else d.get("dateModified", "")) or "",
            source="curseforge", slug=str(d.get("slug") or ""),
            downloads=_int(d.get("downloadCount")),
            authors=[str(a.get("name", "")) for a in d.get("authors") or [] if isinstance(a, dict)],
            categories=[str(c.get("name", "")) for c in d.get("categories") or [] if isinstance(c, dict)],
            platforms=plats, crossplay=_crossplay_from(plats), created=str(d.get("dateCreated") or ""))

    def _fetch_curseforge(self, ids: List[int]) -> Dict[int, ModInfo]:
        body = json.dumps({"modIds": ids, "filterPcOnly": False}).encode()
        status, js = self.http_get(CF_API + "/v1/mods", headers={"x-api-key": self.api_key},
                                   data=body, method="POST", timeout=self.timeout)
        if status != 200 or not isinstance(js, dict):
            raise RuntimeError(f"CurseForge API HTTP {status}" + (" (API key invalid?)" if status == 403 else ""))
        out = {}
        for d in js.get("data") or []:
            mi = self._cf_mod(d) if isinstance(d, dict) else None
            if mi:
                out[mi.id] = mi
        for i in ids:      # ids CurseForge did not return -> not found
            out.setdefault(i, ModInfo(i, found=False, source="curseforge", error="not found", error_code="not_found"))
        return out

    def _slug_curseforge(self, slug: str) -> Optional[ModInfo]:
        url = f"{CF_API}/v1/mods/search?gameId={ASA_CURSEFORGE_GAME_ID}&slug={urllib.parse.quote(slug)}"
        status, js = self.http_get(url, headers={"x-api-key": self.api_key}, timeout=self.timeout)
        if status != 200 or not isinstance(js, dict):
            raise RuntimeError(f"CurseForge API HTTP {status}")
        for d in js.get("data") or []:
            if isinstance(d, dict) and str(d.get("slug", "")).lower() == slug:
                return self._cf_mod(d)
        return ModInfo(0, found=False, source="curseforge", error="not found", error_code="not_found")

    # ---------------------------------------------------------- cfwidget (keyless)
    def _fetch_cfwidget(self, mod_id: int, tries: int = 3) -> ModInfo:
        res = self._fetch_cfwidget_path(str(int(mod_id)), mod_id, tries)
        assert res is not None
        return res

    def _fetch_cfwidget_path(self, path: str, mod_id: Optional[int], tries: int = 3) -> Optional[ModInfo]:
        for k in range(tries):
            status, js = self.http_get(CFWIDGET_API.format(id=path), timeout=self.timeout)
            if status == 202:              # queued for processing -> retry in a few seconds
                if k + 1 < tries:
                    time.sleep(2 + 2 * k)
                continue
            if status == 404:
                return ModInfo(mod_id or 0, found=False, source="cfwidget", error="mod not found (or hidden)",
                               error_code="not_found")
            if status != 200 or not isinstance(js, dict):
                raise RuntimeError(f"cfwidget HTTP {status}")
            return self._parse_cfwidget(js, mod_id)
        raise RuntimeError("cfwidget still processing (202)")

    @staticmethod
    def _parse_cfwidget(js: Dict[str, Any], mod_id: Optional[int]) -> ModInfo:
        mid = _int(js.get("id")) or mod_id or 0
        urls = js.get("urls") or {}
        url = urls.get("curseforge") or urls.get("project") or ""
        if url and ASA_CF_URL_PART not in url.lower():
            return ModInfo(mid, name=js.get("title", ""), url=url, found=False, source="cfwidget",
                           error="not an ARK: Survival Ascended mod", error_code="not_asa")
        files = js.get("files") or ([js["download"]] if js.get("download") else [])
        f = _pick_server_file(files, "id", "name", "uploaded_at")
        plats = _platforms_of(files, "name", "display")
        slug = url.rstrip("/").rsplit("/", 1)[-1] if url else ""
        dl = js.get("downloads")
        return ModInfo(
            mid, name=js.get("title", ""), summary=(js.get("summary", "") or "").strip(),
            thumbnail=js.get("thumbnail", "") or "", url=url,
            latest_file_id=_int(f.get("id")) if f else None,
            latest_file_name=(f.get("name") or f.get("display") or "") if f else "",
            latest_file_date=(f.get("uploaded_at") or "") if f else "",
            source="cfwidget", slug=slug,
            downloads=_int(dl.get("total")) if isinstance(dl, dict) else _int(dl),
            authors=[str(m.get("username", "")) for m in js.get("members") or [] if isinstance(m, dict)],
            categories=[str(c) for c in js.get("categories") or [] if isinstance(c, str)],
            platforms=plats, crossplay=_crossplay_from(plats), created=str(js.get("created_at") or ""))


class ModUpdateTracker:
    """Detect mod updates without understanding the server's private mod cache.

    Call `mark_started(infos)` right after the server was (re)started - the server
    downloads the newest mod files on every start, so the latest file ids at that
    moment are the 'installed' baseline.  Later `check(infos)` returns the mods
    whose latest server file changed -> announce + restart.
    """

    def __init__(self, state_file: str):
        self.state_file = state_file
        self._lock = threading.Lock()
        try:
            self.baseline: Dict[str, Any] = json.loads(Path(state_file).read_text(encoding="utf-8"))
            if not isinstance(self.baseline, dict):
                self.baseline = {}
        except (OSError, ValueError):
            self.baseline = {}

    def mark_started(self, infos: Dict[int, ModInfo]):
        base = {str(i): {"file_id": m.latest_file_id, "date": m.latest_file_date}
                for i, m in infos.items() if m.found and m.latest_file_id}
        with self._lock:
            # keep the old baseline of mods we could not look up right now (offline at start)
            for k, v in self.baseline.items():
                if k not in base and int(k) in {int(x) for x in infos}:
                    base[k] = v
            self.baseline = base
            try:
                Path(self.state_file).parent.mkdir(parents=True, exist_ok=True)
                tmp = self.state_file + ".tmp"
                Path(tmp).write_text(json.dumps(self.baseline, indent=1), encoding="utf-8")
                os.replace(tmp, self.state_file)
            except OSError as e:
                _log.warning("cannot write mod baseline %s: %s", self.state_file, e)

    def check(self, infos: Dict[int, ModInfo]) -> List[ModInfo]:
        changed = []
        with self._lock:
            baseline = dict(self.baseline)
        for i, m in infos.items():
            b = baseline.get(str(i))
            if not m.found or not m.latest_file_id or m.source == "cache":
                continue
            if b is None:
                continue     # mod added after start: config change, not a mod update
            if m.latest_file_id != b.get("file_id"):
                changed.append(m)
        return changed


def scan_installed_mods(server_root: os.PathLike) -> Dict[str, Any]:
    """Best-effort view of what the server downloaded.

    Folder: <root>/ShooterGame/Binaries/Win64/ShooterGame/Mods/83374/...
    Manifest (if present): .../ShooterGame/ModsUserData/83374/library.json
    The JSON layout is not documented; we search it defensively for objects that
    carry a numeric mod id and (optionally) an installed file id/date.
    """
    base = Path(server_root) / "ShooterGame" / "Binaries" / "Win64" / "ShooterGame"
    res: Dict[str, Any] = {"mods_dir": str(base / "Mods" / str(ASA_CURSEFORGE_GAME_ID)),
                           "folders": [], "library": {}}
    md = Path(res["mods_dir"])
    if md.is_dir():
        for p in sorted(md.iterdir()):
            if p.is_dir():
                try:
                    mtime = max((f.stat().st_mtime for f in p.rglob("*") if f.is_file()), default=p.stat().st_mtime)
                except OSError:
                    mtime = None
                res["folders"].append({"name": p.name, "mtime": mtime})
    for lib in (base / "ModsUserData" / str(ASA_CURSEFORGE_GAME_ID) / "library.json",
                Path(server_root) / "ShooterGame" / "ModsUserData" / str(ASA_CURSEFORGE_GAME_ID) / "library.json"):
        try:
            js = json.loads(lib.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        res["library_path"] = str(lib)
        _walk_library(js, res["library"])
        break
    return res


def _walk_library(node: Any, out: Dict[str, Any]):
    if isinstance(node, dict):
        low = {k.lower(): v for k, v in node.items()}
        details = low.get("details") if isinstance(low.get("details"), dict) else None
        src = {k.lower(): v for k, v in details.items()} if details else low
        mid = _int(src.get("id")) or _int(src.get("modid")) or _int(low.get("modid"))
        inst = low.get("installedfile") if isinstance(low.get("installedfile"), dict) else None
        if mid and mid > 1000 and (details or inst or "name" in src):
            entry = out.setdefault(str(mid), {"name": src.get("name", "")})
            if inst:
                il = {k.lower(): v for k, v in inst.items()}
                entry["file_id"] = _int(il.get("id"))
                entry["file_date"] = il.get("filedate") or il.get("date")
        for v in node.values():
            _walk_library(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_library(v, out)


if __name__ == "__main__":     # tiny CLI for manual checks
    if len(sys.argv) > 1 and sys.argv[1] == "latest":
        print(json.dumps(LatestBuildResolver(order=("steamcmd_net",)).latest(), indent=1))
    elif len(sys.argv) > 2 and sys.argv[1] == "mods":
        for k, v in ModInfoClient(os.environ.get("CURSEFORGE_API_KEY")).get_mods(sys.argv[2:]).items():
            print(k, asdict(v))
    else:
        print("usage: python -m app.steam latest | mods <id> [<id>...]")
