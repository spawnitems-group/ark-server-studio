"""Watchdog (OPS): crash/hang detection, auto-restart with backoff + crash-loop guard, metrics, crash reports.

Part 1 = port of the tested ref_watchdog.py (WatchdogCore, probes, CpuMeter, PlayerTracker, tail_lines).
Part 2 = Watchdog(manager, store) service wired to Manager hooks / EventBus / Analyzer.

Windows parts (ctypes kernel32) are guarded by sys.platform so the module imports and the
tests run on Linux (where a /proc based probe is used instead).

State machine (check() is called every `interval_s`, e.g. 15 s, from one thread):

    stopped --notify_started--> starting --RCON ok--> running
    starting --startup_timeout--> HANG          running --rcon_fail_limit consecutive fails
                                                        AND log stale--> HANG
    any --process gone & not expected--> CRASH   (expected = notify_stopping() was called)
    CRASH/HANG -> record in crash history -> if >= loop_max within loop_window -> crashloop (no restart)
                                           else restart after backoff(n) = min(cap, base*2^(n-1))
    running for stable_s -> crash history cleared (backoff resets)
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

IS_WIN = sys.platform == "win32"


# ====================================================================== log helpers
def tail_lines(path: Path, n: int = 40, max_bytes: int = 256 * 1024, encoding="utf-8") -> list:
    """Last n lines without reading the whole (multi-GB) log. Robust to missing file."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    text = data.decode(encoding, errors="replace").replace("\r\n", "\n")
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if size > max_bytes and lines:
        lines = lines[1:]                            # first line is probably partial
    return lines[-n:]


def latest_log(logs_dir: Path) -> Optional[Path]:
    """ASA writes ShooterGame/Saved/Logs/ShooterGame.log (+ ShooterGame_N.log / backups)."""
    p = Path(logs_dir) / "ShooterGame.log"
    if p.exists():
        return p
    cands = sorted(Path(logs_dir).glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True)
    return cands[0] if cands else None


# ====================================================================== process probes
@dataclass
class ProcSample:
    alive: bool
    cpu_time_s: float = 0.0          # kernel+user seconds
    rss: int = 0                     # working set bytes
    private: int = 0                 # private bytes (commit)
    exit_code: Optional[int] = None


if IS_WIN:
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    class FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                    ("PrivateUsage", ctypes.c_size_t)]

    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(FILETIME)] * 4
    _k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    _k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]

    def _ft(ft) -> int:
        return (ft.hi << 32) | ft.lo

    def win_sample(pid: int) -> ProcSample:
        h = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return ProcSample(alive=False)
        try:
            code = wintypes.DWORD()
            _k32.GetExitCodeProcess(h, ctypes.byref(code))
            if code.value != STILL_ACTIVE:
                return ProcSample(alive=False, exit_code=code.value)
            c, e, k, u = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            cpu = 0.0
            if _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                cpu = (_ft(k) + _ft(u)) / 1e7            # 100-ns units -> seconds
            pmc = PROCESS_MEMORY_COUNTERS_EX()
            pmc.cb = ctypes.sizeof(pmc)
            rss = priv = 0
            if _k32.K32GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                rss, priv = pmc.WorkingSetSize, pmc.PrivateUsage
            return ProcSample(True, cpu, rss, priv)
        finally:
            _k32.CloseHandle(h)

    def win_image_name(pid: int) -> Optional[str]:
        """Full exe path - use it to verify a persisted PID still is *our* ArkAscendedServer.exe
        (PIDs are reused)."""
        h = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return None
        try:
            buf = ctypes.create_unicode_buffer(32768)
            n = wintypes.DWORD(len(buf))
            if _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return buf.value
            return None
        finally:
            _k32.CloseHandle(h)


def powershell_sample(pid: int, runner=subprocess.run) -> ProcSample:
    """Fallback if ctypes fails (e.g. access denied for a process started by another user)."""
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
           f"$p=Get-Process -Id {int(pid)} -ErrorAction SilentlyContinue; "
           "if($p){'{0}|{1}|{2}' -f $p.TotalProcessorTime.TotalSeconds,$p.WorkingSet64,$p.PrivateMemorySize64}"]
    try:
        out = runner(cmd, capture_output=True, text=True, timeout=15,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    except Exception:  # noqa: BLE001
        return ProcSample(alive=False)
    if not out:
        return ProcSample(alive=False)
    cpu, ws, pv = out.replace(",", ".").split("|")
    return ProcSample(True, float(cpu), int(float(ws)), int(float(pv)))


def proc_sample_linux(pid: int) -> ProcSample:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        statm = Path(f"/proc/{pid}/statm").read_text().split()
    except OSError:
        return ProcSample(alive=False)
    fields = stat[stat.rindex(")") + 2:].split()
    if fields[0] == "Z":
        return ProcSample(alive=False)
    tck = os.sysconf("SC_CLK_TCK")
    page = os.sysconf("SC_PAGE_SIZE")
    cpu = (int(fields[11]) + int(fields[12])) / tck
    return ProcSample(True, cpu, int(statm[1]) * page, int(statm[5]) * page)


def sample(pid: int) -> ProcSample:
    if IS_WIN:
        try:
            return win_sample(pid)
        except OSError:
            return powershell_sample(pid)
    return proc_sample_linux(pid)


class CpuMeter:
    """CPU % normalised to the whole machine (0..100) like Task Manager."""

    def __init__(self, ncpu: Optional[int] = None, clock=time.monotonic):
        self.ncpu = ncpu or os.cpu_count() or 1
        self.clock = clock
        self._last = None

    def update(self, cpu_time_s: float) -> Optional[float]:
        now = self.clock()
        last, self._last = self._last, (now, cpu_time_s)
        if last is None or now <= last[0]:
            return None
        pct = (cpu_time_s - last[1]) / (now - last[0]) / self.ncpu * 100.0
        return max(0.0, min(100.0, pct))


# ====================================================================== player tracking
LISTPLAYERS_RE = re.compile(r"^\s*\d+\.\s*(?P<name>.*?),\s*(?P<id>[0-9A-Za-z]{16,})\s*$")


def parse_listplayers(text: str) -> dict:
    """ASA ListPlayers: '0. Name, 0002abcd...(EOS id, 32 hex)' per line,
    or 'No Players Connected'. Returns {id: name}. Names may contain commas -> split on LAST comma."""
    out = {}
    for line in (text or "").splitlines():
        m = LISTPLAYERS_RE.match(line)
        if m:
            out[m["id"]] = m["name"].strip()
    return out


class PlayerTracker:
    def __init__(self):
        self.known: Optional[dict] = None

    def update(self, listplayers_text: Optional[str]) -> list:
        """Returns [('join'|'leave', id, name)]. None input (RCON failed) -> no events,
        first successful poll establishes the baseline silently."""
        if listplayers_text is None:
            return []
        cur = parse_listplayers(listplayers_text)
        if self.known is None:
            self.known = cur
            return []
        ev = [("join", i, n) for i, n in cur.items() if i not in self.known]
        ev += [("leave", i, n) for i, n in self.known.items() if i not in cur]
        self.known = cur
        return ev

    def reset(self):
        self.known = None


# ====================================================================== watchdog
@dataclass
class WatchdogConfig:
    startup_timeout_s: float = 20 * 60       # ASA + mods can take >10 min on first start
    rcon_fail_limit: int = 4                 # consecutive failed pings (x interval) => suspect hang
    log_stale_s: float = 300                 # log not grown for 5 min
    require_log_stale: bool = True           # compatibility field; stale log always required
    cpu_idle_pct: float = 1.0
    backoff_base_s: float = 10
    backoff_cap_s: float = 600
    loop_max: int = 3                        # crashes ...
    loop_window_s: float = 30 * 60           # ... within this window => crash loop, stop restarting
    stable_s: float = 30 * 60                # healthy uptime that resets the crash history
    tail_n: int = 40
    auto_restart: bool = True


@dataclass
class WatchdogCore:
    """Reference single-process state machine (probe based). The service class `Watchdog` below drives
    servers through Manager hooks instead, but this stays available + tested for standalone use."""
    cfg: WatchdogConfig
    probe: Callable[[int], ProcSample]
    rcon_ping: Callable[[], bool]            # e.g. lambda: rcon("ListPlayers") is not None
    restart: Callable[[], Optional[int]]     # starts server, returns new pid (or None on failure)
    kill: Callable[[int], None]
    emit: Callable[[str, dict], None]        # event sink (Discord, UI log)
    log_path: Callable[[], Optional[Path]] = lambda: None
    clock: Callable[[], float] = time.monotonic
    state: str = "stopped"
    pid: Optional[int] = None
    crashes: deque = field(default_factory=deque)
    started_at: float = 0.0
    ready_at: Optional[float] = None
    rcon_fails: int = 0
    restart_due: Optional[float] = None
    _log_sig: tuple = (None, 0.0)
    _cpu: Optional[CpuMeter] = None
    last_stats: dict = field(default_factory=dict)

    # -- called by the manager --------------------------------------------------------
    def notify_started(self, pid: int):
        self.pid, self.state = pid, "starting"
        self.started_at, self.ready_at, self.rcon_fails = self.clock(), None, 0
        self._log_sig = (None, self.clock())
        self._cpu = CpuMeter(clock=self.clock)

    def notify_stopping(self):
        """Call BEFORE SaveWorld/DoExit (manual stop, scheduled restart, update)."""
        self.state, self.restart_due = "stopping", None

    def notify_stopped(self):
        self.state, self.pid, self.restart_due = "stopped", None, None

    def reset_crashloop(self):
        self.crashes.clear()
        if self.state == "crashloop":
            self.state = "stopped"

    # -- periodic -------------------------------------------------------------------
    def check(self) -> str:
        now = self.clock()
        if self.state == "waiting_restart":
            if self.restart_due is not None and now >= self.restart_due:
                self._do_restart()
            return self.state
        if self.state in ("stopped", "crashloop") or self.pid is None:
            return self.state

        s = self.probe(self.pid)
        if not s.alive:
            if self.state == "stopping":
                self.notify_stopped()
                return self.state
            self._failure("crash", {"exit_code": s.exit_code})
            return self.state
        cpu_pct = self._cpu.update(s.cpu_time_s) if self._cpu else None
        self.last_stats = {"cpu_pct": cpu_pct, "rss": s.rss, "private": s.private}
        if self.state == "stopping":
            return self.state

        ok = False
        try:
            ok = bool(self.rcon_ping())
        except Exception:  # noqa: BLE001
            ok = False
        log_stale = self._log_stale(now)

        if self.state == "starting":
            if ok:
                self.state, self.ready_at, self.rcon_fails = "running", now, 0
                self.emit("ready", {"startup_s": round(now - self.started_at)})
            elif log_stale and now - self.started_at > self.cfg.startup_timeout_s:
                self._failure("hang", {"reason": "startup timeout"})
            return self.state

        # running
        if ok:
            self.rcon_fails = 0
            if self.crashes and self.ready_at is not None and now - self.ready_at >= self.cfg.stable_s:
                self.crashes.clear()
            return self.state
        self.rcon_fails += 1
        if self.rcon_fails >= self.cfg.rcon_fail_limit:
            if log_stale:
                self._failure("hang", {"reason": f"RCON unresponsive x{self.rcon_fails}",
                                       "log_stale": log_stale, "cpu_pct": cpu_pct})
        return self.state

    # -- internals ------------------------------------------------------------------
    def _log_stale(self, now: float) -> bool:
        p = self.log_path()
        if p is None:
            return False
        try:
            stat = p.stat()
            size = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            self._log_sig = (None, now)
            return False
        last_size, since = self._log_sig
        if size != last_size:
            self._log_sig = (size, now)
            return False
        return now - since >= self.cfg.log_stale_s

    def _failure(self, kind: str, info: dict):
        now = self.clock()
        p = self.log_path()
        info = {**info, "pid": self.pid, "uptime_s": round(now - self.started_at),
                "log_tail": tail_lines(p, self.cfg.tail_n) if p else []}
        if kind == "hang" and self.pid is not None:
            try:
                self.kill(self.pid)
            except Exception:  # noqa: BLE001
                pass
        self.pid = None
        self.crashes.append(now)
        while self.crashes and now - self.crashes[0] > self.cfg.loop_window_s:
            self.crashes.popleft()
        n = len(self.crashes)
        info["crash_count"] = n
        if n >= self.cfg.loop_max:
            self.state, self.restart_due = "crashloop", None
            self.emit(kind, info)
            self.emit("crashloop", {"count": n, "window_s": self.cfg.loop_window_s})
            return
        if not self.cfg.auto_restart:
            self.state = "stopped"
            self.emit(kind, info)
            return
        delay = min(self.cfg.backoff_cap_s, self.cfg.backoff_base_s * 2 ** (n - 1))
        info["restart_in_s"] = delay
        self.state, self.restart_due = "waiting_restart", now + delay
        self.emit(kind, info)

    def _do_restart(self):
        self.restart_due = None
        try:
            pid = self.restart()
        except Exception as e:  # noqa: BLE001
            pid = None
            self.emit("restart_failed", {"error": str(e)})
        if pid:
            self.notify_started(pid)
            self.emit("restarted", {"pid": pid})
        else:
            self.state = "stopped"
            self._failure("crash", {"reason": "restart failed"})


# ====================================================================== service (OPS)
import json as _json  # noqa: E402
import logging as _logging  # noqa: E402
import shutil as _shutil  # noqa: E402
import threading as _threading  # noqa: E402

from . import opsutil as U  # noqa: E402
from .opsutil import msg  # noqa: E402

_log = _logging.getLogger(__name__)

START_CRASH_S = 300          # a crash this soon after start (before 'ready') counts as "crash on start"
EXEMPT_UPTIME_S = 600        # clean exit (code 0) after this uptime = ASA memory-limit self restart: not a crash loop
REPORT_KEEP = 30             # crash reports kept per server
REPORT_MAX_FILE = 25 * 1024 ** 2
REPORT_MAX_TOTAL = 60 * 1024 ** 2

T_CRASH = msg("toast.watchdog.crash", "The server crashed. Restarting in {seconds} s.",
              "Der Server ist abgestürzt. Neustart in {seconds} s.")
T_CRASH_NO_RESTART = msg("toast.watchdog.crash_no_restart", "The server crashed. Automatic restart is switched off.",
                         "Der Server ist abgestürzt. Der automatische Neustart ist ausgeschaltet.")
T_HANG = msg("toast.watchdog.hang", "The server stopped responding and was restarted.",
             "Der Server hat nicht mehr reagiert und wurde neu gestartet.")
T_SUSPENDED = msg("toast.watchdog.suspended",
                  "The server crashed {n} times in {window} minutes. Automatic restarts are paused to protect your world. "
                  "Check the crash explanation, then press 'Resume watchdog'.",
                  "Der Server ist {n}-mal in {window} Minuten abgestürzt. Automatische Neustarts sind pausiert, um deine "
                  "Welt zu schützen. Sieh dir die Absturz-Erklärung an und drücke dann 'Wächter fortsetzen'.")
T_SUSPENDED_MODS = msg("toast.watchdog.suspended_mods",
                       "The server keeps crashing while starting. A mod is the most likely cause - use 'Find the broken mod'.",
                       "Der Server stürzt beim Starten immer wieder ab. Wahrscheinlich ist es ein Mod - nutze 'Kaputten Mod finden'.")
T_RESTART_FAILED = msg("toast.watchdog.restart_failed", "The automatic restart failed: {error}",
                       "Der automatische Neustart ist fehlgeschlagen: {error}")
T_RESUMED = msg("toast.watchdog.resumed", "Watchdog resumed.", "Wächter wieder aktiv.")
T_DIAGNOSIS = msg("toast.watchdog.diagnosis", "Likely cause: {title}", "Wahrscheinliche Ursache: {title}")
msg("watchdog.reason.crashloop", "Paused after {n} crashes in {window} minutes.",
    "Pausiert nach {n} Abstürzen in {window} Minuten.")
msg("watchdog.reason.mod_bisect", "Paused while the manager searches for a broken mod.",
    "Pausiert, während der Manager einen kaputten Mod sucht.")
msg("watchdog.reason.user", "Paused by you.", "Von dir pausiert.")
for _st, _en, _de in (("stopped", "Not watching (server stopped)", "Nicht aktiv (Server gestoppt)"),
                      ("starting", "Waiting for the server to come online", "Wartet, bis der Server online ist"),
                      ("running", "Watching", "Überwacht"), ("waiting_restart", "Restart pending", "Neustart geplant"),
                      ("suspended", "Paused (crash loop)", "Pausiert (Absturz-Schleife)"),
                      ("crashed", "Crashed", "Abgestürzt"), ("paused", "Paused", "Pausiert"),
                      ("disabled", "Switched off", "Ausgeschaltet")):
    msg(f"watchdog.state.{_st}", _en, _de)


def _default_proc_metrics(pid: int) -> Optional[dict]:
    try:
        from . import winproc
        m = winproc.process_metrics(pid)
        if m is not None:
            return m
    except Exception:  # noqa: BLE001
        pass
    s = sample(pid)
    if not s.alive:
        return None
    return {"cpu_time_s": s.cpu_time_s, "ram_mb": int(s.rss / 1024 ** 2)}


def _default_sys_metrics() -> dict:
    try:
        from . import winproc
        return winproc.system_metrics()
    except Exception:  # noqa: BLE001
        return {}


class _SrvState:
    def __init__(self):
        self.state = "stopped"
        self.pid: Optional[int] = None
        self.started_at = 0.0
        self.ready_at: Optional[float] = None
        self.rcon_fails = 0
        self.last_check = 0.0
        self.log_sig: tuple = (None, 0.0)
        self.restarts: deque = deque()
        self.restart_due: Optional[float] = None
        self.restart_job = None
        self.restart_reason = None
        self.hang_kill = False
        self.kill_job = None
        self.suspended = False
        self.suspend_reason: Optional[dict] = None
        self.paused_by: Optional[str] = None
        self.start_crashes = 0
        self.last_crash: Optional[dict] = None
        self.gone_ticks = 0
        self.cpu_meter: Optional[CpuMeter] = None
        self.metrics: Optional[dict] = None
        self.history: deque = deque(maxlen=720)       # 1 h at 5 s


class Watchdog:
    """Crash/hang watchdog for all servers, driven by Manager hooks.

    API: start/stop, tick(), tick_metrics(), status(sid), last_crash(sid), metrics(sid), history(sid),
    reset(sid), pause(sid, reason) / resume(sid) (mod bisect), crash_reports(sid), latest_report(sid).
    Events: `watchdog` {event: crash|hang|restarting|restarted|restart_failed|crashloop|reset|paused|resumed, ...},
    `diagnosis` {report_id, top}, `metrics` (see ARCHITECTURE §4).
    """

    def __init__(self, manager, store, analyzer=None, data_dir: Optional[Path] = None, bus=None,
                 clock: Callable[[], float] = time.time, interval_s: float = 15.0, metrics_s: float = 5.0,
                 startup_timeout_s: float = 20 * 60, log_stale_s: float = 300.0, rcon_fail_limit: int = 4,
                 backoff_base_s: float = 10.0, backoff_cap_s: float = 600.0,
                 proc_metrics: Callable[[int], Optional[dict]] = _default_proc_metrics,
                 sys_metrics: Callable[[], dict] = _default_sys_metrics, async_reports: bool = True):
        from .events import BUS
        self.manager = manager
        self.store = store
        self._analyzer = analyzer
        self.data_dir = Path(data_dir) if data_dir else U.data_dir_of(store)
        self.bus = bus or BUS
        self.clock = clock
        self.interval_s = interval_s
        self.metrics_s = metrics_s
        self.startup_timeout_s = startup_timeout_s
        self.log_stale_s = log_stale_s
        self.rcon_fail_limit = rcon_fail_limit
        self.backoff_base_s = backoff_base_s
        self.backoff_cap_s = backoff_cap_s
        self.proc_metrics = proc_metrics
        self.sys_metrics = sys_metrics
        self.async_reports = async_reports
        self._lock = _threading.RLock()
        self._st: dict[str, _SrvState] = {}
        self._stop = _threading.Event()
        self._threads: list = []
        self.last_sys: dict = {}

    # ------------------------------------------------------------------ wiring
    @property
    def analyzer(self):
        if self._analyzer is not None:
            return self._analyzer
        from . import services
        return services.analyzer

    def start(self) -> None:
        U.manager_on(self.manager, "started", self._on_started)
        U.manager_on(self.manager, "ready", self._on_ready)
        U.manager_on(self.manager, "stopped", self._on_stopped)
        U.manager_on(self.manager, "crashed", self._on_crashed)
        for name, fn, every in (("ops-watchdog", self.tick, 1.0), ("ops-metrics", self.tick_metrics, self.metrics_s)):
            t = _threading.Thread(target=self._loop, args=(fn, every), name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()

    shutdown = stop

    def _loop(self, fn, every: float) -> None:
        while not self._stop.wait(every):
            try:
                fn()
            except Exception:  # noqa: BLE001
                _log.exception("watchdog loop failed")

    def _s(self, sid: str) -> _SrvState:
        with self._lock:
            st = self._st.get(sid)
            if st is None:
                st = self._st[sid] = _SrvState()
            return st

    def _cfg(self, sid: str) -> dict:
        try:
            w = self.store.server(sid).get("watchdog") or {}
        except KeyError:
            return {"enabled": False}
        return {"enabled": bool(w.get("enabled", True)), "hang_detection": bool(w.get("hang_detection", True)),
                "max_restarts": max(1, int(w.get("max_restarts", 3) or 3)),
                "window_min": max(1, int(w.get("window_min", 30) or 30))}

    # ------------------------------------------------------------------ hooks
    def _on_started(self, sid: str, info: dict) -> None:
        now = self.clock()
        with self._lock:
            st = self._s(sid)
            st.state = "starting"
            if info.get("reason") != "watchdog":
                st.restart_reason = None
            st.pid = info.get("pid") or U.runtime(self.manager, sid).get("pid")
            st.started_at, st.ready_at, st.rcon_fails, st.last_check = now, None, 0, now
            st.log_sig = (None, now)
            st.restart_due = None
            st.hang_kill = False
            st.kill_job = None
            st.gone_ticks = 0
            st.cpu_meter = CpuMeter(clock=time.monotonic)

    def _on_ready(self, sid: str, info: dict) -> None:
        with self._lock:
            st = self._s(sid)
            if st.state != "starting":
                return
            st.state = "running"
            st.ready_at = self.clock()
            st.rcon_fails = 0
            st.start_crashes = 0

    def _on_stopped(self, sid: str, info: dict) -> None:
        with self._lock:
            st = self._s(sid)
            if st.hang_kill:                     # our own kill after a hang: restart already planned
                st.pid = None
                return
            st.state = "suspended" if st.suspended else ("paused" if st.paused_by else "stopped")
            st.pid = None
            st.restart_due = None                # a deliberate stop cancels a pending auto-restart

    def _on_crashed(self, sid: str, info: dict) -> None:
        with self._lock:
            st = self._s(sid)
            if st.hang_kill:
                return
            if st.suspended:
                st.state, st.pid = "suspended", None
                return
            if st.paused_by:                     # mod bisect etc. handles crashes itself
                st.state, st.pid = "paused", None
                return
        self._failure(sid, "crash", {"exit_code": info.get("exit_code"), "pid": info.get("pid")})

    # ------------------------------------------------------------------ failure handling
    def _failure(self, sid: str, kind: str, info: dict) -> None:
        now = self.clock()
        cfg = self._cfg(sid)
        try:
            srv = self.store.server(sid)
        except KeyError:
            return
        with self._lock:
            st = self._s(sid)
            if st.paused_by or st.suspended or st.state in ("waiting_restart", "crashed"):
                return
            if kind == "crash" and (st.hang_kill or (info.get("pid") and st.pid and info["pid"] != st.pid)):
                return
            uptime = round(now - st.started_at) if st.started_at else None
            on_start = kind != "restart_failed" and st.ready_at is None and uptime is not None and uptime < START_CRASH_S
            if on_start:
                st.start_crashes += 1
            exit_code = info.get("exit_code")
            exempt = exit_code == 0 and (uptime or 0) >= EXEMPT_UPTIME_S
            window = cfg["window_min"] * 60
            while st.restarts and now - st.restarts[0] > window:
                st.restarts.popleft()
            st.pid = None
            st.state = "crashed"
            mods = [str(m.get("id")) for m in srv.get("mods") or [] if isinstance(m, dict) and m.get("enabled", True)]
            crash = {"at": now, "kind": kind, "exit_code": exit_code, "exit_hex": _exit_hex(exit_code),
                     "uptime_s": uptime, "crash_on_start": on_start, "crashes_on_start": st.start_crashes,
                     "analysis_id": None, "title_key": None, "title": None, "suggest": None}
            if on_start and mods and st.start_crashes >= 1:
                crash["suggest"] = "find_broken_mod"
            st.last_crash = crash
            ev = {"event": kind, "exit_code": exit_code, "exit_hex": crash["exit_hex"], "uptime_s": uptime,
                  "crash_on_start": on_start, "suggest": crash["suggest"], "reason": info.get("reason")}
            if kind == "restart_failed":
                ev["error"] = info.get("reason")
            if not cfg["enabled"]:
                ev["restart_in_s"] = None
                decision = "off"
            elif len(st.restarts) >= cfg["max_restarts"] and not exempt:
                st.suspended = True
                st.state = "suspended"
                st.restart_due = None
                st.suspend_reason = {"key": "watchdog.reason.crashloop",
                                     "params": {"n": len(st.restarts) + 1, "window": cfg["window_min"]}}
                decision = "suspend"
            else:
                n = len(st.restarts) + 1
                delay = min(self.backoff_cap_s, self.backoff_base_s * 2 ** (n - 1))
                st.restart_reason = "action.restart_" + kind
                st.restart_due = now + delay
                st.state = "waiting_restart"
                ev["restart_in_s"] = delay
                decision = "restart"
            ev["crash_count"] = len(st.restarts) + 1
        tail = self._log_tail(sid, 40)
        self.bus.publish("watchdog", {**ev, "log_tail": U.redact_lines(tail)}, sid)
        if decision == "restart":
            self._toast("warn" if kind != "hang" else "warn", T_HANG if kind == "hang" else T_CRASH, sid,
                        seconds=int(ev["restart_in_s"]))
        elif decision == "off":
            self._toast("error", T_CRASH_NO_RESTART, sid)
        else:
            self.bus.publish("watchdog", {"event": "crashloop", "count": ev["crash_count"],
                                          "window_min": cfg["window_min"], "suggest": crash["suggest"]}, sid)
            self._toast("error", T_SUSPENDED_MODS if crash["suggest"] else T_SUSPENDED, sid,
                        n=ev["crash_count"], window=cfg["window_min"])
        report_args = (sid, crash, mods, info)
        if self.async_reports:
            _threading.Thread(target=self._report_safe, args=report_args, name="ops-crash-report", daemon=True).start()
        else:
            self._report_safe(*report_args)

    def _report_safe(self, sid, crash, mods, info) -> None:
        try:
            self.collect_report(sid, crash, mods, info)
        except Exception:  # noqa: BLE001
            _log.exception("crash report for %s failed", sid)

    # ------------------------------------------------------------------ periodic
    def tick(self) -> None:
        now = self.clock()
        for srv in U.safe(self.store.servers, default=[]) or []:
            sid = srv["id"]
            try:
                self._tick_server(sid, now)
            except Exception:  # noqa: BLE001
                _log.exception("watchdog tick for %s failed", sid)

    def _tick_server(self, sid: str, now: float) -> None:
        st = self._s(sid)
        cfg = self._cfg(sid)
        running = U.is_running(self.manager, sid)
        busy = U.is_busy(self.manager, sid)
        if st.paused_by or st.suspended:
            return
        if st.state == "waiting_restart" and not cfg["enabled"]:
            st.state, st.restart_due = "stopped", None
        if st.hang_kill:
            if running:
                if st.kill_job is None or getattr(st.kill_job, "finished", None) is None:
                    return
                # A failed forced stop must never spawn a second server.
                st.hang_kill = False
                st.restart_due = None
                st.state = "stopped"
                return
            st.kill_job = None
            if st.state != "waiting_restart":
                st.hang_kill = False
        # watch the restart job we started
        j = st.restart_job
        if j is not None and getattr(j, "finished", None) is not None:
            st.restart_job = None
            if running and st.state in ("starting", "running") and getattr(j, "state", "") == "done":
                self.bus.publish("watchdog", {"event": "restarted"}, sid)
            if getattr(j, "state", "") in ("failed", "cancelled") and not running and st.state == "starting":
                err = getattr(j, "error", None) or getattr(j, "state", "")
                self._toast("error", T_RESTART_FAILED, sid, error=U.redact(err))
                self._failure(sid, "restart_failed", {"reason": U.redact(err)})
                return
        if st.state == "waiting_restart":
            if running:
                st.state, st.restart_due = "starting", None
            elif st.restart_due is not None and now >= st.restart_due and not busy and st.restart_job is None:
                if not cfg["enabled"] or st.paused_by:
                    st.state, st.restart_due = "stopped", None
                    return
                while st.restarts and now - st.restarts[0] > cfg["window_min"] * 60:
                    st.restarts.popleft()
                st.restart_due = None
                st.hang_kill = False
                st.state = "starting"
                st.started_at, st.ready_at = now, None
                st.rcon_fails = st.gone_ticks = 0
                st.log_sig = (None, now)
                st.restarts.append(now)
                self.bus.publish("watchdog", {"event": "restarting", "restarts_in_window": len(st.restarts)}, sid)
                try:
                    st.restart_job = U.call_compat(self.manager.start, sid, reason="watchdog")
                    if (getattr(st.restart_job, "finished", None) is not None
                            and getattr(st.restart_job, "state", "") == "done"
                            and st.state in ("starting", "running") and U.is_running(self.manager, sid)):
                        st.restart_job = None
                        self.bus.publish("watchdog", {"event": "restarted"}, sid)
                except Exception as e:  # noqa: BLE001
                    self._toast("error", T_RESTART_FAILED, sid, error=U.redact(e))
                    self._failure(sid, "restart_failed", {"reason": U.redact(e)})
            return
        if st.state in ("stopped", "crashed") and running and not st.paused_by:       # adoption / foreign start
            rt = U.runtime(self.manager, sid)
            st.state = "running" if rt.get("phase") == "online" or rt.get("online_at") else "starting"
            st.rcon_fails = st.gone_ticks = 0
            st.pid = rt.get("pid")
            st.started_at = rt.get("started_at") or now
            st.ready_at = now if st.state == "running" else None
            st.log_sig = (None, now)
            return
        if st.state not in ("starting", "running") or st.paused_by:
            return
        if not running:
            if busy:
                return
            st.gone_ticks += 1
            if st.gone_ticks >= 3:            # manager never told us: treat as crash
                st.gone_ticks = 0
                rt = U.runtime(self.manager, sid)
                if rt.get("state") == "crashed" or (rt.get("last_crash") or {}).get("at", 0) >= st.started_at:
                    self._failure(sid, "crash", {"exit_code": (rt.get("last_crash") or {}).get("exit_code")})
                else:
                    st.state, st.pid = "stopped", None
            return
        st.gone_ticks = 0
        if st.pid is None:
            st.pid = U.runtime(self.manager, sid).get("pid")
        rt = U.runtime(self.manager, sid)
        if st.state == "starting" and (rt.get("phase") == "online" or rt.get("online_at")):
            self._on_ready(sid, {})
            return
        if not cfg["enabled"] or not cfg["hang_detection"] or busy or now - st.last_check < self.interval_s:
            return
        if rt.get("phase") in ("saving", "countdown", "stopping") or rt.get("state") in ("stopping", "updating"):
            return
        st.last_check = now
        stale = self._log_stale(sid, st, now)
        if st.state == "starting":
            if now - st.started_at > self.startup_timeout_s and stale:
                self._hang(sid, st, "startup timeout", stale)
            return
        generation = (st.pid, st.started_at)
        ok = self._ping(sid)
        if st.state != "running" or generation != (st.pid, st.started_at) or st.paused_by:
            return
        if ok:
            st.rcon_fails = 0
            return
        st.rcon_fails += 1
        if st.rcon_fails >= self.rcon_fail_limit:
            if stale and self._log_stale(sid, st, self.clock()):
                self._hang(sid, st, f"RCON unresponsive x{st.rcon_fails}", stale)

    def _ping(self, sid: str) -> bool:
        try:
            self.manager.rcon(sid, "ListPlayers", timeout=10.0)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _log_stale(self, sid: str, st: _SrvState, now: float) -> bool:
        p = U.server_paths(self.manager, self.store, sid).game_log
        try:
            stat = p.stat() if p else None
        except OSError:
            stat = None
        if stat is None:
            st.log_sig = (None, now)
            return False
        size = (stat.st_size, stat.st_mtime_ns)
        last, since = st.log_sig
        if size != last:
            st.log_sig = (size, now)
            return False
        return now - since >= self.log_stale_s

    def _hang(self, sid: str, st: _SrvState, reason: str, stale: bool) -> None:
        cfg = self._cfg(sid)
        if not cfg["enabled"] or not cfg["hang_detection"] or U.is_busy(self.manager, sid):
            return
        if not U.is_running(self.manager, sid):
            return
        with self._lock:
            if st.paused_by or st.suspended or st.hang_kill or st.state not in ("starting", "running"):
                return
            st.hang_kill = True
        try:
            st.kill_job = U.call_compat(self.manager.kill, sid, reason="watchdog_hang")
        except Exception:  # noqa: BLE001
            st.hang_kill = False
            st.rcon_fails = 0
            _log.exception("kill after hang failed for %s", sid)
            return
        self._failure(sid, "hang", {"reason": reason, "log_stale": stale})

    # ------------------------------------------------------------------ metrics
    def tick_metrics(self) -> None:
        live = []
        for srv in U.safe(self.store.servers, default=[]) or []:
            sid = srv["id"]
            if not U.is_running(self.manager, sid):
                continue
            st = self._s(sid)
            pid = U.runtime(self.manager, sid).get("pid") or st.pid
            if pid:
                live.append((sid, st, int(pid)))
        if not live:
            return
        sysm = U.safe(self.sys_metrics, default={}) or {}
        self.last_sys = sysm
        now = self.clock()
        for sid, st, pid in live:
            m = U.safe(self.proc_metrics, pid)
            if not m:
                continue
            cpu = m.get("cpu", m.get("cpu_pct"))
            if cpu is None and m.get("cpu_time_s") is not None:
                if st.cpu_meter is None:
                    st.cpu_meter = CpuMeter(clock=time.monotonic)
                cpu = st.cpu_meter.update(float(m["cpu_time_s"]))
            ram = m.get("ram_mb")
            if ram is None and m.get("rss") is not None:
                ram = int(m["rss"] / 1024 ** 2)
            data = {"cpu": round(float(cpu), 1) if cpu is not None else None, "ram_mb": int(ram or 0),
                    "sys_ram_used_mb": sysm.get("ram_used_mb", sysm.get("sys_ram_used_mb")),
                    "sys_ram_total_mb": sysm.get("ram_total_mb", sysm.get("sys_ram_total_mb")),
                    "sys_cpu": sysm.get("cpu", sysm.get("sys_cpu")), "pid": pid}
            st.metrics = data
            st.history.append((round(now, 1), data["cpu"], data["ram_mb"]))
            self.bus.publish("metrics", data, sid)

    def metrics(self, sid: str) -> Optional[dict]:
        return self._s(sid).metrics

    def history(self, sid: str) -> list:
        return [{"ts": t, "cpu": c, "ram_mb": r} for t, c, r in list(self._s(sid).history)]

    # ------------------------------------------------------------------ control / status
    def status(self, sid: str) -> dict:
        cfg = self._cfg(sid)
        st = self._s(sid)
        now = self.clock()
        window = cfg.get("window_min", 30) * 60
        n = sum(1 for t in st.restarts if now - t <= window)
        state = "paused" if st.paused_by else "suspended" if st.suspended else st.state
        if not cfg.get("enabled"):
            state = "disabled"
        return {"enabled": cfg.get("enabled", False), "hang_detection": cfg.get("hang_detection", False),
                "restarts_in_window": n, "max_restarts": cfg.get("max_restarts"), "window_min": cfg.get("window_min"),
                "suspended": st.suspended, "suspend_reason": st.suspend_reason, "paused_by": st.paused_by,
                "state": state, "state_key": f"watchdog.state.{state}",
                "restart_reason": st.restart_reason if st.state in ("starting", "waiting_restart") else None,
                "restart_in_s": max(0, round(st.restart_due - now)) if st.restart_due else None}

    def last_crash(self, sid: str) -> Optional[dict]:
        return self._s(sid).last_crash

    def cancel_pending_restart(self, sid: str) -> None:
        with self._lock:
            st = self._s(sid)
            if st.state == "waiting_restart":
                st.state, st.restart_due = "stopped", None

    def reset(self, sid: str) -> dict:
        with self._lock:
            st = self._s(sid)
            st.restarts.clear()
            st.rcon_fails = st.gone_ticks = 0
            if st.suspended:
                st.state = "stopped"
            st.log_sig = (None, self.clock())
            st.restart_due = None
            st.suspended = False
            st.suspend_reason = None
            st.start_crashes = 0
            if st.state in ("suspended", "crashed", "waiting_restart"):
                st.state = "stopped"
        self.bus.publish("watchdog", {"event": "reset"}, sid)
        self._toast("success", T_RESUMED, sid)
        return self.status(sid)

    def pause(self, sid: str, by: str = "user") -> None:
        with self._lock:
            st = self._s(sid)
            st.paused_by = by
            st.rcon_fails = st.gone_ticks = 0
            st.restart_due = None
            if st.state == "waiting_restart":
                st.state = "paused"
        self.bus.publish("watchdog", {"event": "paused", "by": by}, sid)

    def resume(self, sid: str) -> None:
        with self._lock:
            st = self._s(sid)
            st.paused_by = None
            st.log_sig = (None, self.clock())
            if st.state == "paused":
                st.state = "suspended" if st.suspended else "stopped"
        self.bus.publish("watchdog", {"event": "resumed"}, sid)

    # ------------------------------------------------------------------ crash reports
    def reports_dir(self, sid: str) -> Path:
        return self.data_dir / "crash_reports" / sid

    def _log_tail(self, sid: str, n: int) -> list:
        try:
            from . import services
            lt = services.logtail
            if lt is not None:
                lines = lt.tail(sid, n)
                if lines:
                    return lines
        except Exception:  # noqa: BLE001
            pass
        return U.tail_file(U.server_paths(self.manager, self.store, sid).game_log, n)

    def collect_report(self, sid: str, crash: dict, mods: list, info: dict) -> Optional[dict]:
        ts = time.strftime("%Y%m%d-%H%M%S", time.localtime(crash["at"]))
        d = self.reports_dir(sid) / f"{ts}-{crash['kind']}"
        n = 1
        while d.exists():
            n += 1
            d = self.reports_dir(sid) / f"{ts}-{crash['kind']}-{n}"
        d.mkdir(parents=True)
        paths = U.server_paths(self.manager, self.store, sid)
        try:
            srv = self.store.server(sid)
        except KeyError:
            srv = {}
        st = self._s(sid)
        since = (st.started_at or crash["at"]) - 120
        (d / "log_tail.txt").write_text("\n".join(U.redact_lines(self._log_tail(sid, 200))) + "\n", encoding="utf-8")
        so = U.tail_file(paths.stdout_log, 200)
        if so:
            (d / "stdout_tail.txt").write_text("\n".join(U.redact_lines(so)) + "\n", encoding="utf-8")
        copied = []
        if paths.logs_dir:
            cs = Path(paths.logs_dir) / "crashcallstack.txt"
            if cs.is_file() and cs.stat().st_mtime >= since:
                _shutil.copy2(cs, d / "crashcallstack.txt")
                copied.append("crashcallstack.txt")
        if paths.crash_dir and Path(paths.crash_dir).is_dir():
            folders = [p for p in Path(paths.crash_dir).iterdir() if p.is_dir()]
            folders.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            if folders and folders[0].stat().st_mtime >= since:
                total = 0
                for f in sorted(folders[0].rglob("*")):
                    if not f.is_file() or f.is_symlink():
                        continue
                    size = f.stat().st_size
                    if size > REPORT_MAX_FILE or total + size > REPORT_MAX_TOTAL:
                        continue
                    dst = d / "crash" / f.relative_to(folders[0])
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if f.suffix.lower() in (".log", ".txt", ".ini", ".xml"):
                        dst.write_text(U.redact(f.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
                    else:
                        _shutil.copy2(f, dst)
                    total += size
                    copied.append("crash/" + f.relative_to(folders[0]).as_posix())
        meta = {"server_id": sid, "server_name": srv.get("name"), "map": U.effective_map(srv) if srv else None,
                "at": crash["at"], "kind": crash["kind"], "exit_code": crash.get("exit_code"),
                "exit_hex": crash.get("exit_hex"), "uptime_s": crash.get("uptime_s"),
                "crash_on_start": crash.get("crash_on_start"), "crashes_on_start": crash.get("crashes_on_start"),
                "mods": mods, "reason": info.get("reason"), "files": copied}
        U.atomic_write_json(d / "info.json", meta)
        res = None
        an = self.analyzer
        if an is not None:
            res = an.analyze_report(d)
            top = an.top(res)
            with self._lock:
                lc = st.last_crash
                if lc is not None and lc.get("at") == crash["at"]:
                    lc["analysis_id"] = d.name
                    if top:
                        lc["title"] = top.get("title_en")
                        lc["title_de"] = top.get("title_de")
                        lc["title_key"] = top.get("title_key") or f"known_error.{top['id']}"
                        lc["finding_id"] = top["id"]
                        lc["auto_fix"] = top.get("auto_fix")
            top_l = Analyzer_localize(top, "en")
            if top_l:
                top_l.update({k: top.get(k) for k in ("title_de", "explain_de", "fix_de")})
            self.bus.publish("diagnosis", {"report_id": d.name, "top": top_l,
                                           "count": len(res.get("findings", []))}, sid)
            if top:
                lang = U.app_lang(self.store)
                self._toast("info", T_DIAGNOSIS, sid, title=top.get(f"title_{lang}") or top.get("title_en"))
        self._prune(sid)
        return res

    def _prune(self, sid: str) -> None:
        d = self.reports_dir(sid)
        try:
            items = sorted([p for p in d.iterdir() if p.is_dir()], key=lambda p: p.name, reverse=True)
        except OSError:
            return
        for p in items[REPORT_KEEP:]:
            _shutil.rmtree(p, ignore_errors=True)

    def crash_reports(self, sid: str) -> list:
        d = self.reports_dir(sid)
        out = []
        if not d.is_dir():
            return out
        for p in sorted([p for p in d.iterdir() if p.is_dir()], key=lambda p: p.name, reverse=True):
            info = U.read_json(p / "info.json", default={}) or {}
            an = U.read_json(p / "analysis.json", default=None)
            top = None
            if an:
                probs = [f for f in an.get("findings", []) if f.get("problem", True)]
                top = probs[0] if probs else None
            out.append({"id": p.name, "at": info.get("at"), "kind": info.get("kind"), "exit_code": info.get("exit_code"),
                        "exit_hex": info.get("exit_hex"), "uptime_s": info.get("uptime_s"),
                        "top": {"id": top["id"], "title_en": top.get("title_en"), "title_de": top.get("title_de"),
                                "auto_fix": top.get("auto_fix")} if top else None})
        return out

    def latest_report(self, sid: str) -> Optional[Path]:
        d = self.reports_dir(sid)
        if not d.is_dir():
            return None
        items = sorted([p for p in d.iterdir() if p.is_dir()], key=lambda p: p.name, reverse=True)
        return items[0] if items else None

    def _toast(self, level: str, key: str, sid, **params) -> None:
        self.bus.publish("toast", {"level": level, "key": key, "text": U.text(key, "en", **params), "params": params}, sid)


def _exit_hex(code) -> Optional[str]:
    if code is None:
        return None
    try:
        return f"0x{int(code) & 0xFFFFFFFF:08X}"
    except (TypeError, ValueError):
        return None


def Analyzer_localize(f: Optional[dict], lang: str) -> Optional[dict]:
    if not f:
        return None
    from .analyzer import Analyzer
    return Analyzer.localize(f, lang)
