"""Process & OS helpers (CORE). Windows via ctypes, Linux via /proc – no third-party packages.

Public API (identical on both platforms; Windows-only features degrade to safe no-ops on Linux):

    SingleInstance(name, lock_dir).acquire() / .release()
    spawn_detached(cmdline, cwd, stdout_path, env=None, hide_console=True) -> (pid, create_time)
    process_alive(pid, create_time=None) -> bool          # unknown/inaccessible counts as alive (audit H1)
    process_create_time(pid) -> float | None              # epoch seconds
    process_cmdline(pid) -> str | None
    process_exe(pid) -> str | None
    find_processes(image_name) -> [(pid, create_time, cmdline, exe_path)]
    exit_code(pid) -> int | None                          # only for children spawned by this process
    kill_tree(pid, timeout=10) -> bool                    # by PID only, never by image name
    process_metrics(pid) -> {"cpu": %, "ram_mb": int} | None
    system_metrics() -> {"cpu": %, "ram_used_mb": int, "ram_total_mb": int}
    disk_usage(path) -> {"path", "free_gb", "total_gb", "used_gb"} | None ; list_disks()
    is_local_fixed_path(path) -> bool                     # not UNC / network / removable (audit C1.5)
    run_hidden(cmd, timeout) -> CompletedProcess          # console tools without flashing windows
    is_admin() ; run_elevated(exe, params) -> exit code | None (UAC cancelled / not Windows)
    set_autostart(enabled, exe=None, args="--minimized") -> bool ; get_autostart() ; autostart_command()
    set_priority(pid, level) -> bool ; set_affinity(pid, cpus) -> bool
    KillOnCloseJob().assign(pid)                          # helpers (SteamCMD) die with the manager
    cpu_name() ; message_box(text, title, error)

Every function catches OS errors and returns a conservative value; nothing here raises on Linux.
"""
from __future__ import annotations

import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional, Sequence, Union

from . import APP_ID, APP_NAME, APP_USER_MODEL_ID

_log = logging.getLogger(__name__)
IS_WINDOWS = os.name == "nt"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
DETACHED_PROCESS = 0x00000008

PRIORITIES = ("idle", "below_normal", "normal", "above_normal", "high")
_CPU_COUNT = os.cpu_count() or 1

# children spawned by this process (pid -> Popen): lets us reap zombies (Linux) and read exit codes
_children: dict[int, subprocess.Popen] = {}
_children_lock = threading.Lock()

ProcInfo = tuple[int, Optional[float], Optional[str], Optional[str]]


# =============================================================================
# Windows API plumbing (lazy, so importing on Linux never touches ctypes.windll)
# =============================================================================
class _Win:
    """Lazily-initialised kernel32/ntdll/advapi bindings with proper 64-bit signatures."""

    _inst: Optional["_Win"] = None
    _lock = threading.Lock()

    PROCESS_TERMINATE = 0x0001
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_SET_INFORMATION = 0x0200
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SYNCHRONIZE = 0x00100000
    STILL_ACTIVE = 259
    WAIT_OBJECT_0 = 0
    WAIT_TIMEOUT = 0x102
    TH32CS_SNAPPROCESS = 0x2
    ERROR_ACCESS_DENIED = 5
    ERROR_INVALID_PARAMETER = 87

    @classmethod
    def get(cls) -> "_Win":
        with cls._lock:
            if cls._inst is None:
                cls._inst = cls()
            return cls._inst

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes as wt
        self.ct, self.wt = ctypes, wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32 = k32
        H = wt.HANDLE

        class FILETIME(ctypes.Structure):
            _fields_ = [("lo", wt.DWORD), ("hi", wt.DWORD)]

            def value(self) -> int:
                return (self.hi << 32) | self.lo

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                        ("szExeFile", ctypes.c_wchar * 260)]

        class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
            _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                        ("PrivateUsage", ctypes.c_size_t)]

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        class UNICODE_STRING(ctypes.Structure):
            _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort),
                        ("Buffer", ctypes.c_void_p)]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD),
                        ("SchedulingClass", wt.DWORD)]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                        ("IoInfo", IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self.FILETIME = FILETIME
        self.PROCESSENTRY32W = PROCESSENTRY32W
        self.PMC = PROCESS_MEMORY_COUNTERS_EX
        self.MEMORYSTATUSEX = MEMORYSTATUSEX
        self.UNICODE_STRING = UNICODE_STRING
        self.JOB_EXT = JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        P = ctypes.POINTER
        sig = {
            "OpenProcess": ([wt.DWORD, wt.BOOL, wt.DWORD], H),
            "CloseHandle": ([H], wt.BOOL),
            "GetProcessTimes": ([H, P(FILETIME), P(FILETIME), P(FILETIME), P(FILETIME)], wt.BOOL),
            "GetSystemTimes": ([P(FILETIME), P(FILETIME), P(FILETIME)], wt.BOOL),
            "GetExitCodeProcess": ([H, P(wt.DWORD)], wt.BOOL),
            "WaitForSingleObject": ([H, wt.DWORD], wt.DWORD),
            "TerminateProcess": ([H, wt.UINT], wt.BOOL),
            "CreateToolhelp32Snapshot": ([wt.DWORD, wt.DWORD], H),
            "Process32FirstW": ([H, P(PROCESSENTRY32W)], wt.BOOL),
            "Process32NextW": ([H, P(PROCESSENTRY32W)], wt.BOOL),
            "QueryFullProcessImageNameW": ([H, wt.DWORD, wt.LPWSTR, P(wt.DWORD)], wt.BOOL),
            "K32GetProcessMemoryInfo": ([H, P(PROCESS_MEMORY_COUNTERS_EX), wt.DWORD], wt.BOOL),
            "GlobalMemoryStatusEx": ([P(MEMORYSTATUSEX)], wt.BOOL),
            "SetPriorityClass": ([H, wt.DWORD], wt.BOOL),
            "SetProcessAffinityMask": ([H, ctypes.c_size_t], wt.BOOL),
            "GetDriveTypeW": ([wt.LPCWSTR], wt.UINT),
            "GetLogicalDrives": ([], wt.DWORD),
            "CreateMutexW": ([ctypes.c_void_p, wt.BOOL, wt.LPCWSTR], H),
            "CreateJobObjectW": ([ctypes.c_void_p, wt.LPCWSTR], H),
            "SetInformationJobObject": ([H, ctypes.c_int, ctypes.c_void_p, wt.DWORD], wt.BOOL),
            "AssignProcessToJobObject": ([H, H], wt.BOOL),
        }
        for name, (args, res) in sig.items():
            fn = getattr(k32, name)
            fn.argtypes, fn.restype = args, res
        self.ntdll = ctypes.WinDLL("ntdll")
        self.ntdll.NtQueryInformationProcess.argtypes = [H, ctypes.c_int, ctypes.c_void_p, wt.ULONG,
                                                         P(wt.ULONG)]
        self.ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    # ---- helpers -------------------------------------------------------------
    def open(self, pid: int, access: int) -> Optional[int]:
        h = self.k32.OpenProcess(access, False, int(pid))
        return h or None

    def last_error(self) -> int:
        return self.ct.get_last_error()

    def close(self, h: Any) -> None:
        if h:
            self.k32.CloseHandle(h)

    @staticmethod
    def ft_to_epoch(v: int) -> float:
        return (v - 116444736000000000) / 1e7

    def snapshot(self) -> list[tuple[int, int, str]]:
        """[(pid, parent_pid, exe_name)] for all processes."""
        out: list[tuple[int, int, str]] = []
        snap = self.k32.CreateToolhelp32Snapshot(self.TH32CS_SNAPPROCESS, 0)
        if not snap or snap == self.wt.HANDLE(-1).value:
            return out
        try:
            e = self.PROCESSENTRY32W()
            e.dwSize = self.ct.sizeof(e)
            ok = self.k32.Process32FirstW(snap, self.ct.byref(e))
            while ok:
                out.append((int(e.th32ProcessID), int(e.th32ParentProcessID), e.szExeFile))
                ok = self.k32.Process32NextW(snap, self.ct.byref(e))
        finally:
            self.close(snap)
        return out

    def times(self, h: Any) -> Optional[tuple[float, float]]:
        """(create_epoch, cpu_seconds) of an open process handle."""
        c, e, k, u = self.FILETIME(), self.FILETIME(), self.FILETIME(), self.FILETIME()
        if not self.k32.GetProcessTimes(h, self.ct.byref(c), self.ct.byref(e), self.ct.byref(k),
                                        self.ct.byref(u)):
            return None
        return self.ft_to_epoch(c.value()), (k.value() + u.value()) / 1e7


# =============================================================================
# Linux /proc helpers
# =============================================================================
_btime: Optional[float] = None
_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") and not IS_WINDOWS else 100


def _boot_time() -> float:
    global _btime
    if _btime is None:
        try:
            with open("/proc/stat", encoding="ascii") as f:
                for line in f:
                    if line.startswith("btime"):
                        _btime = float(line.split()[1])
                        break
        except OSError:
            pass
        if _btime is None:
            _btime = 0.0
    return _btime


def _proc_stat(pid: int) -> Optional[list[str]]:
    """Fields of /proc/<pid>/stat after the comm field (index 0 = state)."""
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as f:
            data = f.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    r = data.rfind(")")
    if r < 0:
        return None
    return data[r + 2:].split()


def _proc_comm(pid: int) -> Optional[str]:
    try:
        with open(f"/proc/{int(pid)}/comm", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def _proc_argv(pid: int) -> Optional[list[str]]:
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            raw = f.read()
    except OSError:
        return None
    if not raw:
        return []
    return [a.decode("utf-8", "replace") for a in raw.rstrip(b"\0").split(b"\0")]


def _linux_pids() -> list[int]:
    try:
        return [int(n) for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return []


# =============================================================================
# Single instance
# =============================================================================
class SingleInstance:
    """Windows: named mutex ``Local\\<name>`` (released by the OS when the process dies).
    Elsewhere: ``fcntl.flock`` on ``<lock_dir>/.instance.lock``."""

    def __init__(self, name: str = APP_ID, lock_dir: Optional[Union[str, os.PathLike]] = None):
        self.name = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:200]
        self.lock_dir = Path(lock_dir) if lock_dir else None
        self._handle: Any = None
        self._fh: Any = None

    def acquire(self) -> bool:
        if IS_WINDOWS:
            try:
                w = _Win.get()
                h = w.k32.CreateMutexW(None, False, f"Local\\{self.name}")
                err = w.last_error()
                if not h:
                    _log.warning("CreateMutexW failed (%s) – not enforcing single instance", err)
                    return True
                if err == 183:  # ERROR_ALREADY_EXISTS
                    w.close(h)
                    return False
                self._handle = h
                return True
            except Exception:
                _log.exception("single-instance mutex failed")
                return True
        try:
            import fcntl
        except ImportError:  # pragma: no cover
            return True
        d = self.lock_dir or Path.home()
        d.mkdir(parents=True, exist_ok=True)
        self._fh = open(d / f".{self.name}.lock", "a+")
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self._fh.close()
            self._fh = None
            return False

    def release(self) -> None:
        if self._handle and IS_WINDOWS:
            try:
                _Win.get().close(self._handle)
            except Exception:
                pass
            self._handle = None
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


# =============================================================================
# Spawning
# =============================================================================
def _split_cmdline(cmdline: Union[str, Sequence[str]]) -> list[str]:
    if isinstance(cmdline, str):
        return shlex.split(cmdline)
    return [str(a) for a in cmdline]


def spawn_detached(cmdline: Union[str, Sequence[str]], cwd: Union[str, os.PathLike],
                   stdout_path: Optional[Union[str, os.PathLike]], env: Optional[dict] = None,
                   hide_console: bool = True) -> tuple[int, Optional[float]]:
    """Start a long-running process that survives the manager (game server).

    Windows: ``CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB`` (retried without
    breakaway if the surrounding job forbids it). A *string* cmdline is passed verbatim to CreateProcess
    (needed for ASA's ``"Map?listen?..."`` quoting); a list is quoted with list2cmdline.
    Linux: new session (own process group), string split with shlex.
    stdin is DEVNULL; stdout+stderr are appended to `stdout_path` (or discarded).
    Returns ``(pid, create_time)``; raises OSError if the program cannot be started.
    """
    out = open(stdout_path, "ab") if stdout_path else subprocess.DEVNULL
    if stdout_path:
        Path(stdout_path).parent.mkdir(parents=True, exist_ok=True)
    kw: dict[str, Any] = dict(cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                              close_fds=True, env=env)
    try:
        if IS_WINDOWS:
            args: Any = cmdline if isinstance(cmdline, str) else [str(a) for a in cmdline]
            if hide_console:
                startup = subprocess.STARTUPINFO()
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startup.wShowWindow = subprocess.SW_HIDE
                kw["startupinfo"] = startup
            flags = CREATE_NEW_PROCESS_GROUP | (CREATE_NO_WINDOW if hide_console else 0)
            try:
                p = subprocess.Popen(args, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kw)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 5:
                    raise
                _log.info("breakaway from job not allowed – starting without CREATE_BREAKAWAY_FROM_JOB")
                p = subprocess.Popen(args, creationflags=flags, **kw)
        else:
            p = subprocess.Popen(_split_cmdline(cmdline), start_new_session=True, **kw)
    finally:
        if out is not subprocess.DEVNULL:
            out.close()  # the child keeps its own inherited handle
    with _children_lock:
        _children[p.pid] = p
    ct = process_create_time(p.pid)
    _log.debug("spawned pid %s (create_time %s)", p.pid, ct)
    return p.pid, ct


def hide_asa_console(pid: int, created: Optional[float]) -> None:
    """ASA also creates a GUI log window. Never touch error dialogs or another server."""
    if not IS_WINDOWS or not pid or not created:
        return

    def watch():
        import ctypes as ct
        from ctypes import wintypes as wt
        user = ct.WinDLL("user32", use_last_error=True)
        callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        user.EnumWindows.argtypes = [callback, wt.LPARAM]
        user.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
        user.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
        user.IsWindowVisible.argtypes = [wt.HWND]
        user.ShowWindowAsync.argtypes = [wt.HWND, ct.c_int]
        owner = wt.DWORD()
        title = ct.create_unicode_buffer(256)
        seen = False

        @callback
        def visit(hwnd, _):
            nonlocal seen
            user.GetWindowThreadProcessId(hwnd, ct.byref(owner))
            if owner.value == pid and user.GetWindowTextW(hwnd, title, len(title)):
                if title.value.startswith("Server Console (ArkAscendedServer)"):
                    seen = True
                    if user.IsWindowVisible(hwnd) and process_alive(pid, created):
                        user.ShowWindowAsync(hwnd, 0)
                    return False
            return True

        start = time.monotonic()
        until = start + 180
        while time.monotonic() < until and process_alive(pid, created):
            user.EnumWindows(visit, 0)
            if seen:
                until = min(until, time.monotonic() + 3)
            time.sleep(0.05 if time.monotonic() - start < 15 else 0.5)

    threading.Thread(target=watch, name=f"asa-console-{pid}", daemon=True).start()


def run_hidden(cmd: Sequence[str], timeout: Optional[float] = 60, **kw: Any) -> subprocess.CompletedProcess:
    """Run a console tool without a flashing window; stdin DEVNULL, output captured as text."""
    kw.setdefault("stdin", subprocess.DEVNULL)
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("encoding", "utf-8")
    kw.setdefault("errors", "replace")
    if IS_WINDOWS:
        kw["creationflags"] = kw.get("creationflags", 0) | CREATE_NO_WINDOW
    return subprocess.run(list(cmd), timeout=timeout, **kw)


def _reap(pid: int) -> Optional[int]:
    """Poll a child we spawned; returns its exit code once finished (also reaps zombies)."""
    with _children_lock:
        p = _children.get(int(pid))
    if p is None:
        return None
    try:
        return p.poll()
    except Exception:
        return None


def exit_code(pid: int) -> Optional[int]:
    """Exit code of a child spawned via `spawn_detached` once it has exited, else None.
    On Windows a crash shows as e.g. -1073741819 (0xC0000005) after signed conversion."""
    rc = _reap(pid)
    if rc is not None and IS_WINDOWS and rc > 0x7FFFFFFF:
        rc -= 1 << 32
    return rc


def forget_child(pid: int) -> None:
    with _children_lock:
        _children.pop(int(pid), None)


# =============================================================================
# Process queries
# =============================================================================
def process_create_time(pid: int) -> Optional[float]:
    """Process creation time (epoch seconds) or None if not found/inaccessible."""
    if not pid or pid <= 0:
        return None
    if IS_WINDOWS:
        try:
            w = _Win.get()
            h = w.open(pid, w.PROCESS_QUERY_LIMITED_INFORMATION)
            if not h:
                return None
            try:
                t = w.times(h)
                return round(t[0], 3) if t else None
            finally:
                w.close(h)
        except Exception:
            _log.debug("create_time(%s) failed", pid, exc_info=True)
            return None
    st = _proc_stat(pid)
    if not st or len(st) < 20:
        return None
    try:
        return round(_boot_time() + int(st[19]) / _CLK_TCK, 2)
    except (ValueError, ZeroDivisionError):
        return None


def _same_time(a: Optional[float], b: Optional[float], tol: float) -> bool:
    return a is None or b is None or abs(a - b) <= tol


def process_alive(pid: Optional[int], create_time: Optional[float] = None, tolerance: float = 2.0) -> bool:
    """True if `pid` runs and (if given) its creation time matches (PID reuse protection).

    If the process exists but cannot be inspected (access denied), it is reported **alive**: an unknown
    state must never be treated as stopped, otherwise a second server could be started (audit H1).
    """
    if not pid or pid <= 0:
        return False
    rc = _reap(pid)
    if rc is not None:
        return False
    if IS_WINDOWS:
        try:
            w = _Win.get()
            h = w.open(pid, w.PROCESS_QUERY_LIMITED_INFORMATION | w.SYNCHRONIZE)
            if not h:
                err = w.last_error()
                if err == w.ERROR_ACCESS_DENIED:
                    return True
                return False  # ERROR_INVALID_PARAMETER: no such pid
            try:
                if w.k32.WaitForSingleObject(h, 0) == w.WAIT_OBJECT_0:
                    return False  # signalled = exited
                if create_time is not None:
                    t = w.times(h)
                    if t and not _same_time(t[0], create_time, tolerance):
                        return False
                return True
            finally:
                w.close(h)
        except Exception:
            _log.debug("process_alive(%s) failed", pid, exc_info=True)
            return True
    st = _proc_stat(pid)
    if st is None:
        return False
    if st[0] in ("Z", "X", "x"):
        return False
    if create_time is not None:
        ct = process_create_time(pid)
        if ct is not None and not _same_time(ct, create_time, tolerance):
            return False
    return True


def _cmdline_nt(pid: int) -> Optional[str]:
    w = _Win.get()
    ct = w.ct
    h = w.open(pid, w.PROCESS_QUERY_LIMITED_INFORMATION)
    if not h:
        return None
    try:
        size = 4096
        for _ in range(4):
            buf = ct.create_string_buffer(size)
            ret = w.wt.ULONG(0)
            status = w.ntdll.NtQueryInformationProcess(h, 60, buf, size, ct.byref(ret))  # ProcessCommandLineInformation
            if status == 0:
                us = w.UNICODE_STRING.from_buffer(buf)
                if not us.Buffer or not us.Length:
                    return ""
                return ct.wstring_at(us.Buffer, us.Length // 2)
            if (status & 0xFFFFFFFF) in (0xC0000004, 0x80000005, 0xC0000023):  # length mismatch / overflow
                size = max(size * 2, int(ret.value) + 64)
                continue
            return None
        return None
    finally:
        w.close(h)


def _cmdline_powershell(pid: int) -> Optional[str]:
    try:
        r = run_hidden(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                       timeout=20)
        out = (r.stdout or "").strip()
        return out or None
    except Exception:
        return None


def process_cmdline(pid: int) -> Optional[str]:
    """Full command line as one string (Windows native format / shell-quoted on Linux)."""
    if not pid or pid <= 0:
        return None
    if IS_WINDOWS:
        try:
            r = _cmdline_nt(pid)
            if r is not None:
                return r
        except Exception:
            _log.debug("NtQueryInformationProcess failed for %s", pid, exc_info=True)
        return _cmdline_powershell(pid)
    argv = _proc_argv(pid)
    if argv is None:
        return None
    return shlex.join(argv)


def process_exe(pid: int) -> Optional[str]:
    """Absolute image path or None."""
    if not pid or pid <= 0:
        return None
    if IS_WINDOWS:
        try:
            w = _Win.get()
            h = w.open(pid, w.PROCESS_QUERY_LIMITED_INFORMATION)
            if not h:
                return None
            try:
                n = w.wt.DWORD(32768)
                buf = w.ct.create_unicode_buffer(n.value)
                if w.k32.QueryFullProcessImageNameW(h, 0, buf, w.ct.byref(n)):
                    return buf.value
                return None
            finally:
                w.close(h)
        except Exception:
            return None
    try:
        return os.readlink(f"/proc/{int(pid)}/exe")
    except OSError:
        argv = _proc_argv(pid)
        return argv[0] if argv else None


def _linux_matches(pid: int, image_lower: str) -> bool:
    names: set[str] = set()
    comm = _proc_comm(pid)
    if comm:
        names.add(comm.lower())
    argv = _proc_argv(pid) or []
    for a in argv[:2]:  # interpreter + script (fake_asa.py run via sys.executable)
        names.add(os.path.basename(a).lower())
    try:
        names.add(os.path.basename(os.readlink(f"/proc/{pid}/exe")).lower())
    except OSError:
        pass
    return image_lower in names


def find_processes(image_name: str) -> list[ProcInfo]:
    """All processes whose image (or, on Linux, interpreter script) is `image_name` (case-insensitive).

    Returns ``[(pid, create_time, cmdline, exe_path)]``. Use the cmdline/exe to decide ownership –
    this function never kills anything.
    """
    target = os.path.basename(str(image_name)).lower()
    out: list[ProcInfo] = []
    if IS_WINDOWS:
        try:
            snap = _Win.get().snapshot()
        except Exception:
            _log.exception("process snapshot failed")
            return out
        for pid, _ppid, exe in snap:
            if exe.lower() == target and pid > 0:
                out.append((pid, process_create_time(pid), process_cmdline(pid), process_exe(pid)))
        return out
    me = os.getpid()
    for pid in _linux_pids():
        if pid == me:
            continue
        try:
            if _linux_matches(pid, target):
                st = _proc_stat(pid)
                if st and st[0] in ("Z", "X"):
                    continue
                out.append((pid, process_create_time(pid), process_cmdline(pid), process_exe(pid)))
        except Exception:
            continue
    return out


def _children_map() -> dict[int, list[int]]:
    tree: dict[int, list[int]] = {}
    if IS_WINDOWS:
        for pid, ppid, _exe in _Win.get().snapshot():
            tree.setdefault(ppid, []).append(pid)
        return tree
    for pid in _linux_pids():
        st = _proc_stat(pid)
        if st and len(st) > 1:
            try:
                tree.setdefault(int(st[1]), []).append(pid)
            except ValueError:
                pass
    return tree


def _descendants(pid: int) -> list[int]:
    """Descendants (deepest first). Children must be younger than their parent (PID reuse guard)."""
    try:
        tree = _children_map()
    except Exception:
        return []
    out: list[int] = []
    root_ct = process_create_time(pid)
    stack = [(pid, root_ct)]
    seen = {pid}
    while stack:
        cur, cur_ct = stack.pop()
        for c in tree.get(cur, []):
            if c in seen:
                continue
            seen.add(c)
            c_ct = process_create_time(c)
            if cur_ct is not None and c_ct is not None and c_ct + 1.0 < cur_ct:
                continue  # stale parent pid (re-used) -> not really our child
            out.append(c)
            stack.append((c, c_ct))
    return list(reversed(out))


def _terminate_one(pid: int) -> None:
    if IS_WINDOWS:
        w = _Win.get()
        h = w.open(pid, w.PROCESS_TERMINATE | w.SYNCHRONIZE)
        if h:
            try:
                w.k32.TerminateProcess(h, 1)
            finally:
                w.close(h)
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill_tree(pid: int, timeout: float = 10.0) -> bool:
    """Force-terminate `pid` and all its descendants (children first). By PID only – never by image name.

    Returns True when the process is gone afterwards.
    """
    if not pid or pid <= 0 or pid == os.getpid():
        return False
    try:
        for child in _descendants(pid):
            _terminate_one(child)
        if not IS_WINDOWS:
            try:
                if os.getpgid(pid) == pid:  # we started it with start_new_session -> its own group
                    os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        _terminate_one(pid)
    except Exception:
        _log.exception("kill_tree(%s) failed", pid)
    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        if not process_alive(pid):
            return True
        time.sleep(0.05)
    return not process_alive(pid)


# =============================================================================
# Metrics
# =============================================================================
_cpu_samples: dict[int, tuple[float, float, Optional[float]]] = {}
_sys_sample: Optional[tuple[float, float]] = None
_metrics_lock = threading.Lock()


def _proc_cpu_seconds(pid: int) -> Optional[tuple[float, Optional[float]]]:
    """(cpu seconds used, create_time)"""
    if IS_WINDOWS:
        w = _Win.get()
        h = w.open(pid, w.PROCESS_QUERY_LIMITED_INFORMATION)
        if not h:
            return None
        try:
            t = w.times(h)
            return (t[1], t[0]) if t else None
        finally:
            w.close(h)
    st = _proc_stat(pid)
    if not st or len(st) < 20:
        return None
    try:
        return (int(st[11]) + int(st[12])) / _CLK_TCK, process_create_time(pid)
    except ValueError:
        return None


def _proc_ram_mb(pid: int) -> Optional[int]:
    if IS_WINDOWS:
        w = _Win.get()
        h = w.open(pid, w.PROCESS_QUERY_LIMITED_INFORMATION | w.PROCESS_VM_READ) or \
            w.open(pid, w.PROCESS_QUERY_LIMITED_INFORMATION)
        if not h:
            return None
        try:
            pmc = w.PMC()
            pmc.cb = w.ct.sizeof(pmc)
            if not w.k32.K32GetProcessMemoryInfo(h, w.ct.byref(pmc), pmc.cb):
                return None
            # Task Manager "Memory" ≈ private working set; WorkingSetSize is the closest cheap value
            return int(pmc.WorkingSetSize // (1024 * 1024))
        finally:
            w.close(h)
    try:
        with open(f"/proc/{int(pid)}/status", encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        return None
    return 0


def process_metrics(pid: int) -> Optional[dict]:
    """``{"cpu": percent of the whole machine (0..100), "ram_mb": int}`` or None if not running.

    CPU% is the delta since the previous call for this pid (first call returns 0.0).
    """
    if not pid or pid <= 0:
        return None
    try:
        cpu = _proc_cpu_seconds(pid)
        if cpu is None:
            return None
        ram = _proc_ram_mb(pid)
    except Exception:
        _log.debug("process_metrics(%s) failed", pid, exc_info=True)
        return None
    now = time.monotonic()
    with _metrics_lock:
        prev = _cpu_samples.get(pid)
        _cpu_samples[pid] = (now, cpu[0], cpu[1])
        if len(_cpu_samples) > 256:
            for k in list(_cpu_samples)[:64]:
                _cpu_samples.pop(k, None)
    pct = 0.0
    if prev and prev[2] == cpu[1] and now > prev[0]:
        pct = (cpu[0] - prev[1]) / (now - prev[0]) / _CPU_COUNT * 100.0
    return {"cpu": round(max(0.0, min(100.0, pct)), 1), "ram_mb": int(ram or 0)}


def _system_cpu_times() -> Optional[tuple[float, float]]:
    """(busy, total) cumulative seconds/ticks."""
    if IS_WINDOWS:
        w = _Win.get()
        i, k, u = w.FILETIME(), w.FILETIME(), w.FILETIME()
        if not w.k32.GetSystemTimes(w.ct.byref(i), w.ct.byref(k), w.ct.byref(u)):
            return None
        total = k.value() + u.value()        # kernel time includes idle time
        return float(total - i.value()), float(total)
    try:
        with open("/proc/stat", encoding="ascii") as f:
            parts = f.readline().split()
        vals = [float(x) for x in parts[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0.0)
        total = sum(vals[:8])
        return total - idle, total
    except (OSError, ValueError, IndexError):
        return None


def _memory_mb() -> tuple[int, int]:
    """(used_mb, total_mb)"""
    if IS_WINDOWS:
        w = _Win.get()
        m = w.MEMORYSTATUSEX()
        m.dwLength = w.ct.sizeof(m)
        if not w.k32.GlobalMemoryStatusEx(w.ct.byref(m)):
            return 0, 0
        total = m.ullTotalPhys // (1024 * 1024)
        return int(total - m.ullAvailPhys // (1024 * 1024)), int(total)
    info: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                k, _, v = line.partition(":")
                info[k] = int(v.split()[0])
    except (OSError, ValueError, IndexError):
        return 0, 0
    total = info.get("MemTotal", 0) // 1024
    avail = info.get("MemAvailable", info.get("MemFree", 0)) // 1024
    return int(total - avail), int(total)


def system_metrics() -> dict:
    """``{"cpu": %, "ram_used_mb": int, "ram_total_mb": int}``; CPU% since the previous call."""
    global _sys_sample
    pct = 0.0
    try:
        t = _system_cpu_times()
    except Exception:
        t = None
    if t:
        with _metrics_lock:
            prev = _sys_sample
            _sys_sample = t
        if prev and t[1] > prev[1]:
            pct = (t[0] - prev[0]) / (t[1] - prev[1]) * 100.0
    try:
        used, total = _memory_mb()
    except Exception:
        used, total = 0, 0
    return {"cpu": round(max(0.0, min(100.0, pct)), 1), "ram_used_mb": used, "ram_total_mb": total}


# =============================================================================
# Disks / paths
# =============================================================================
def disk_usage(path: Union[str, os.PathLike]) -> Optional[dict]:
    """Free/total space of the volume holding `path` (walks up to an existing parent)."""
    p = Path(path)
    for _ in range(64):
        if p.exists():
            break
        if p.parent == p:
            return None
        p = p.parent
    try:
        u = shutil.disk_usage(str(p))
    except OSError:
        return None
    gb = 1024 ** 3
    return {"path": str(path), "free_gb": round(u.free / gb, 1), "total_gb": round(u.total / gb, 1),
            "used_gb": round(u.used / gb, 1)}


DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_REMOTE, DRIVE_CDROM, DRIVE_RAMDISK = 2, 3, 4, 5, 6


def list_disks() -> list[dict]:
    """Fixed local drives (Windows) or `/` + home (Linux) with free/total GB."""
    out: list[dict] = []
    if IS_WINDOWS:
        try:
            w = _Win.get()
            mask = w.k32.GetLogicalDrives()
            for i in range(26):
                if mask & (1 << i):
                    root = f"{chr(65 + i)}:\\"
                    if w.k32.GetDriveTypeW(root) == DRIVE_FIXED:
                        d = disk_usage(root)
                        if d:
                            out.append(d)
        except Exception:
            _log.debug("list_disks failed", exc_info=True)
        return out
    seen: set[int] = set()
    for root in ("/", str(Path.home())):
        try:
            dev = os.stat(root).st_dev
        except OSError:
            continue
        if dev in seen:
            continue
        seen.add(dev)
        d = disk_usage(root)
        if d:
            out.append(d)
    return out


def is_local_fixed_path(path: Union[str, os.PathLike]) -> bool:
    """True for an absolute path on a local fixed drive. Rejects UNC (``\\\\host\\share``), ``\\\\?\\``
    device paths, mapped network drives and removable/optical media (audit C1 fix 5)."""
    s = str(path or "")
    if not s:
        return False
    if IS_WINDOWS:
        if s.startswith(("\\\\", "//")):
            return False
        if len(s) < 3 or s[1] != ":" or s[2] not in "\\/" or not s[0].isalpha():
            return False
        try:
            return _Win.get().k32.GetDriveTypeW(s[:3]) == DRIVE_FIXED
        except Exception:
            return True
    return os.path.isabs(s)


# =============================================================================
# Elevation / autostart / priority
# =============================================================================
def is_admin() -> bool:
    if not IS_WINDOWS:
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def run_elevated(exe: str, params: str = "", cwd: Optional[str] = None, wait: bool = True,
                 timeout_ms: int = 120_000, show: int = 0) -> Optional[int]:
    """Run ONE action elevated (one UAC prompt) via ShellExecuteExW("runas").

    Returns the exit code (0 if not waited; 259 = still running at timeout), or None if the user
    cancelled the UAC prompt (ERROR_CANCELLED 1223) or on non-Windows.
    """
    if not IS_WINDOWS:
        return None
    import ctypes
    from ctypes import wintypes as wt

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("fMask", wt.ULONG), ("hwnd", wt.HWND),
                    ("lpVerb", wt.LPCWSTR), ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR),
                    ("lpDirectory", wt.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wt.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HANDLE),
                    ("dwHotKey", wt.DWORD), ("hIconOrMonitor", wt.HANDLE), ("hProcess", wt.HANDLE)]

    SEE_MASK_NOCLOSEPROCESS, SEE_MASK_NOASYNC = 0x40, 0x100
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wt.BOOL
    w = _Win.get()
    try:
        ctypes.windll.ole32.CoInitializeEx(None, 0x2 | 0x4)  # STA | DISABLE_OLE1DDE
    except Exception:
        pass
    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    sei.lpVerb, sei.lpFile, sei.lpParameters, sei.lpDirectory = "runas", exe, params, cwd
    sei.nShow = show
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error()
        if err == 1223:
            _log.info("UAC prompt cancelled by user")
            return None
        raise ctypes.WinError(err)
    if not sei.hProcess:
        return 0
    try:
        if not wait:
            return 0
        w.k32.WaitForSingleObject(sei.hProcess, int(timeout_ms))
        code = wt.DWORD()
        w.k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        w.close(sei.hProcess)


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_command(exe: Optional[str] = None, args: str = "--minimized") -> str:
    """Command stored in the Run key. Source runs use ``"<python>" -m app`` with the repo as cwd-less path."""
    if exe:
        return f'"{exe}" {args}'.strip()
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" {args}'.strip()
    pyw = Path(sys.executable).with_name("pythonw.exe")
    py = str(pyw) if IS_WINDOWS and pyw.exists() else sys.executable
    root = Path(__file__).resolve().parent.parent
    # -m needs the repo on sys.path: use -c with an explicit path insert (no cwd in Run entries)
    code = f"import sys,runpy;sys.path.insert(0,r'{root}');runpy.run_module('app',run_name='__main__')"
    return f'"{py}" -c "{code}" {args}'.strip()


def get_autostart() -> Optional[str]:
    if not IS_WINDOWS:
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return str(winreg.QueryValueEx(k, APP_ID)[0])
    except OSError:
        return None


def set_autostart(enabled: bool, exe: Optional[str] = None, args: str = "--minimized") -> bool:
    """Enable/disable start with Windows (HKCU Run key, no admin). Returns success (False on Linux)."""
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, APP_ID, 0, winreg.REG_SZ, autostart_command(exe, args))
            else:
                try:
                    winreg.DeleteValue(k, APP_ID)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        _log.exception("could not change autostart")
        return False


def repair_autostart(exe: Optional[str] = None, args: str = "--minimized") -> None:
    """Portable folder moved? Rewrite the Run entry if it points elsewhere."""
    cur = get_autostart()
    if cur and cur != autostart_command(exe, args):
        set_autostart(True, exe, args)


_WIN_PRIO = {"idle": 0x40, "below_normal": 0x4000, "normal": 0x20, "above_normal": 0x8000, "high": 0x80}
_NICE = {"idle": 19, "below_normal": 10, "normal": 0, "above_normal": -5, "high": -10}


def set_priority(pid: int, level: str) -> bool:
    """Set process priority class (`idle|below_normal|normal|above_normal|high`; never realtime)."""
    if level not in _WIN_PRIO:
        return False
    if IS_WINDOWS:
        try:
            w = _Win.get()
            h = w.open(pid, w.PROCESS_SET_INFORMATION)
            if not h:
                return False
            try:
                return bool(w.k32.SetPriorityClass(h, _WIN_PRIO[level]))
            finally:
                w.close(h)
        except Exception:
            return False
    try:
        os.setpriority(os.PRIO_PROCESS, int(pid), _NICE[level])
        return True
    except (OSError, AttributeError):
        return False


def set_affinity(pid: int, cpus: Sequence[int]) -> bool:
    """Pin a process to CPU indices (empty = all CPUs)."""
    valid = sorted({int(c) for c in cpus if 0 <= int(c) < min(_CPU_COUNT, 64)}) or list(range(min(_CPU_COUNT, 64)))
    if IS_WINDOWS:
        mask = 0
        for c in valid:
            mask |= 1 << c
        try:
            w = _Win.get()
            h = w.open(pid, w.PROCESS_SET_INFORMATION | w.PROCESS_QUERY_LIMITED_INFORMATION)
            if not h:
                return False
            try:
                return bool(w.k32.SetProcessAffinityMask(h, mask))
            finally:
                w.close(h)
        except Exception:
            return False
    try:
        os.sched_setaffinity(int(pid), set(valid))  # type: ignore[attr-defined]
        return True
    except (OSError, AttributeError):
        return False


class KillOnCloseJob:
    """Windows Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: assigned helper processes
    (SteamCMD, PowerShell) die automatically when the manager exits. No-op on Linux."""

    def __init__(self) -> None:
        self._h: Any = None
        if not IS_WINDOWS:
            return
        try:
            w = _Win.get()
            h = w.k32.CreateJobObjectW(None, None)
            if not h:
                return
            info = w.JOB_EXT()
            info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not w.k32.SetInformationJobObject(h, 9, w.ct.byref(info), w.ct.sizeof(info)):
                w.close(h)
                return
            self._h = h
        except Exception:
            _log.exception("could not create job object")

    def close(self) -> None:
        """Release a dedicated job, terminating only processes assigned to it."""
        if self._h:
            _Win.get().close(self._h)
            self._h = None

    def assign_handle(self, handle: Any) -> bool:
        """Assign a freshly created subprocess by its open process handle."""
        return bool(self._h and _Win.get().k32.AssignProcessToJobObject(self._h, int(handle)))

    def assign(self, pid: int) -> bool:
        if not (IS_WINDOWS and self._h):
            return False
        w = _Win.get()
        h = w.open(pid, w.PROCESS_SET_QUOTA | w.PROCESS_TERMINATE)
        if not h:
            return False
        try:
            return bool(w.k32.AssignProcessToJobObject(self._h, h))
        finally:
            w.close(h)


_helper_job: Optional[KillOnCloseJob] = None


def helper_job() -> KillOnCloseJob:
    """Process-wide kill-on-close job for helper tools."""
    global _helper_job
    if _helper_job is None:
        _helper_job = KillOnCloseJob()
    return _helper_job


# =============================================================================
# Misc
# =============================================================================
def cpu_name() -> str:
    if IS_WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
        import platform
        return platform.processor() or "?"
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    import platform
    return platform.processor() or platform.machine() or "?"


def message_box(text: str, title: str = APP_NAME, error: bool = False) -> None:
    """Native message box on Windows; log line elsewhere (never blocks on Linux)."""
    if IS_WINDOWS:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, str(text), str(title), 0x10 if error else 0x40)
            return
        except Exception:
            pass
    (_log.error if error else _log.info)("%s: %s", title, text)


def attach_debug_console() -> None:
    """``--debug`` in the windowed exe: open a console window and route stdio to it."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        if ctypes.windll.kernel32.AllocConsole():
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
            sys.stderr = sys.stdout
            ctypes.windll.kernel32.SetConsoleTitleW(f"{APP_NAME} - Debug")
    except Exception:
        pass


def set_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> None:
    """Group taskbar entries / toasts under our own id (Windows only)."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
    except Exception:
        pass


def enable_dpi_awareness() -> None:
    """Crisp tray menu / message boxes on high-DPI screens (Windows only)."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except Exception:
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
