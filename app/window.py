"""App window launcher (CORE): Edge ``--app`` with a private profile → Chrome → Brave → default browser.

* Edge/Chrome in app mode = chromeless window with its own taskbar entry; the private ``--user-data-dir``
  (``<data>/browser``) keeps the user's normal browser session untouched and makes the window its own process.
* Linux (dev/sim): Chromium in app mode if installed and a display exists, else `webbrowser` – and never a
  terminal browser when there is no desktop session (then the URL is only logged).
* Watch the actual native app window even when Chromium remains in the background.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from typing import Callable, Optional

_log = logging.getLogger(__name__)
IS_WINDOWS = os.name == "nt"


def _app_path_from_registry(exe_name: str) -> Optional[Path]:
    """HKCU/HKLM ``...\\App Paths\\<exe>`` (Default) = full path (documented by Microsoft)."""
    if not IS_WINDOWS:
        return None
    import winreg
    sub = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, sub, 0, winreg.KEY_READ | view) as k:
                    val, _ = winreg.QueryValueEx(k, None)
                    p = Path(os.path.expandvars(str(val).strip('"')))
                    if p.is_file():
                        return p
            except OSError:
                continue
    return None


def find_chromium() -> Optional[tuple[str, Path]]:
    """(kind, exe) of the preferred Chromium browser: Edge, Chrome, Brave – or None."""
    if not IS_WINDOWS:
        for name in ("microsoft-edge", "microsoft-edge-stable", "google-chrome", "google-chrome-stable",
                     "chromium", "chromium-browser", "brave-browser"):
            p = shutil.which(name)
            if p:
                return name, Path(p)
        return None
    env = os.environ.get
    pf86 = Path(env("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    pf = Path(env("ProgramFiles", r"C:\Program Files"))
    local = Path(env("LOCALAPPDATA", "") or str(Path.home() / "AppData" / "Local"))
    candidates = {
        "edge": ("msedge.exe", [pf86 / r"Microsoft\Edge\Application\msedge.exe",
                                pf / r"Microsoft\Edge\Application\msedge.exe",
                                local / r"Microsoft\Edge\Application\msedge.exe"]),
        "chrome": ("chrome.exe", [pf / r"Google\Chrome\Application\chrome.exe",
                                  pf86 / r"Google\Chrome\Application\chrome.exe",
                                  local / r"Google\Chrome\Application\chrome.exe"]),
        "brave": ("brave.exe", [pf / r"BraveSoftware\Brave-Browser\Application\brave.exe",
                                local / r"BraveSoftware\Brave-Browser\Application\brave.exe"]),
    }
    for kind, (exe, paths) in candidates.items():
        try:
            p = _app_path_from_registry(exe)
        except Exception:
            p = None
        if p:
            return kind, p
        for c in paths:
            if c.is_file():
                return kind, c
    return None


def _has_desktop() -> bool:
    if IS_WINDOWS:
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def open_app_window(url: str, profile_dir: Optional[Path] = None, size: tuple[int, int] = (1360, 900),
                    prefer_app_mode: bool = True) -> Optional[subprocess.Popen]:
    """Open the UI. Returns the browser process when started in app mode (for `watch_window`), else None."""
    if not _has_desktop():
        _log.info("no desktop session – open %s manually", url)
        return None
    found = find_chromium() if prefer_app_mode else None
    if found:
        kind, exe = found
        if profile_dir is None:
            from .paths import browser_profile_dir
            profile_dir = browser_profile_dir()
        args = [str(exe), f"--app={url}", f"--user-data-dir={profile_dir}",
                f"--window-size={size[0]},{size[1]}", "--no-first-run", "--no-default-browser-check",
                "--force-dark-mode", "--disable-background-mode", "--disable-sync", "--disable-translate", "--disable-features=Translate,msEdgeTranslate,msEdgeSidebarV2", "--disable-extensions"]
        try:
            kw: dict = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            close_fds=True)
            if IS_WINDOWS:
                kw["creationflags"] = 0x00000200  # CREATE_NEW_PROCESS_GROUP
            else:
                kw["start_new_session"] = True
            p = subprocess.Popen(args, **kw)
            _log.info("opened app window with %s", kind)
            return p
        except OSError as exc:
            _log.warning("%s start failed (%s); falling back to the default browser", kind, exc)
    try:
        webbrowser.open(url, new=1)
    except Exception:
        _log.exception("could not open a browser for %s", url)
    return None


def _windows(pid: int) -> list[int]:
    """Visible Chromium app frames for this private browser process only."""
    import ctypes as c
    from ctypes import wintypes as w
    user = c.windll.user32
    result = []

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(hwnd, _):
        owner = w.DWORD()
        handle = w.HWND(hwnd)
        user.GetWindowThreadProcessId(handle, c.byref(owner))
        if owner.value == pid and user.IsWindowVisible(handle):
            name = c.create_unicode_buffer(128)
            user.GetClassNameW(handle, name, len(name))
            if name.value == "Chrome_WidgetWin_1":
                result.append(hwnd)
        return True

    if not user.EnumWindows(visit, 0):
        raise c.WinError()
    return result


def _style_caption(hwnd: int) -> None:
    import ctypes as c
    # Windows 11 caption, text and border in COLORREF (BGR). Windows 10 ignores unsupported attributes.
    for attr, value in ((20, 1), (35, 0x0D0B09), (36, 0xFFFFFF), (34, 0x332D25)):
        color = c.c_uint(value)
        c.windll.dwmapi.DwmSetWindowAttribute(c.c_void_p(hwnd), attr, c.byref(color), c.sizeof(color))


def _handoff_pid(args: list[str]) -> Optional[int]:
    """Only follow Chromium windows belonging to this Studio data directory."""
    from . import winproc
    from .instance import split_windows_cmdline
    profile = next((s for s in args if s.startswith("--user-data-dir=")), None)
    if not profile:
        return None
    for pid, _, cmd, _ in winproc.find_processes(Path(args[0]).name):
        if cmd and profile in split_windows_cmdline(cmd) and _windows(pid):
            return pid
    return None


def watch_window(proc: Optional[subprocess.Popen], on_closed: Callable[[], None],
                 handoff_grace: float = 4.0) -> None:
    if proc is None:
        return

    def _run() -> None:
        start = time.monotonic()
        known = set()
        missing = 0
        if IS_WINDOWS:
            while proc.poll() is None:
                try:
                    current = set(_windows(proc.pid))
                except OSError:
                    _log.exception("Could not enumerate Studio windows")
                    break
                for hwnd in current - known:
                    try:
                        _style_caption(hwnd)
                    except OSError:
                        _log.debug("Custom caption unavailable")
                if current:
                    known, missing = current, 0
                elif known:
                    missing += 1
                    if missing >= 3:
                        on_closed()
                        return
                time.sleep(0.25)
        proc.wait()
        if IS_WINDOWS and not known and time.monotonic() - start <= handoff_grace:
            # Edge can forward the app to a browser already serving this private profile.
            for _ in range(8):
                pid = _handoff_pid(proc.args)
                if pid:
                    _log.info("Watching Studio window after browser handoff to PID %s", pid)
                    missing = 0
                    while missing < 3:
                        current = set(_windows(pid))
                        for hwnd in current - known:
                            _style_caption(hwnd)
                        known = current
                        missing = 0 if current else missing + 1
                        time.sleep(0.25)
                    break
                time.sleep(0.5)
        if IS_WINDOWS or known or time.monotonic() - start > handoff_grace:
            on_closed()

    threading.Thread(target=_run, name="app-window-watch", daemon=True).start()
