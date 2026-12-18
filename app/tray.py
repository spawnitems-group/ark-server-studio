"""Notification-area (tray) icon via pure ctypes ``Shell_NotifyIconW`` (CORE; Windows only, no-op elsewhere).

Ported from the tested reference (audit/pkg/ref_paths.py): hidden top-level window (receives the
``TaskbarCreated`` broadcast, so the icon re-appears after an Explorer restart), context menu, double-click =
first item, balloon notifications. Callbacks run on worker threads; exceptions never escape the WNDPROC.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from . import APP_ID, APP_NAME

_log = logging.getLogger(__name__)
IS_WINDOWS = os.name == "nt"

MenuItem = Optional[tuple[str, Callable[[], Any]]]


def labels(lang: str) -> dict[str, str]:
    """Tray menu labels for `lang` ('de' / 'en' / 'auto' → OS UI language)."""
    if lang not in ("de", "en"):
        lang = system_lang()
    if lang == "de":
        return {"open": "Öffnen", "quit": "Studio und Server beenden", "running": "läuft im Hintergrund"}
    return {"open": "Open", "quit": "Quit Studio and stop servers", "running": "is running in the background"}


def system_lang() -> str:
    """'de' if the OS UI language is German, else 'en'."""
    if IS_WINDOWS:
        try:
            import ctypes
            lid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "de" if (lid & 0x3FF) == 0x07 else "en"
        except Exception:
            pass
    import locale
    try:
        loc = locale.getlocale()[0] or os.environ.get("LANG", "")
    except Exception:
        loc = os.environ.get("LANG", "")
    return "de" if str(loc).lower().startswith("de") else "en"


class TrayIcon:
    """Minimal tray icon. items: list of (label, callback) or None (separator); first item = default."""

    WM_TRAY = 0x8000 + 1  # WM_APP + 1

    def __init__(self, tooltip: str = APP_NAME, items: Sequence[MenuItem] = (), icon_path: Optional[Path] = None):
        self.tooltip = tooltip[:127]
        self.items = list(items)
        self.icon_path = icon_path
        self.hwnd: Any = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self.available = False

    # ---- public API -------------------------------------------------------
    def start(self) -> "TrayIcon":
        if not IS_WINDOWS:
            return self
        self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        return self

    def stop(self) -> None:
        if IS_WINDOWS and self.hwnd:
            try:
                self._u.PostMessageW(self.hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass
            if self._thread:
                self._thread.join(3)

    def notify(self, title: str, text: str, error: bool = False) -> None:
        """Balloon / toast via the tray icon."""
        if not (IS_WINDOWS and self.hwnd):
            return
        try:
            nid = self._nid(0x10)  # NIF_INFO
            nid.szInfoTitle, nid.szInfo = title[:63], text[:255]
            nid.dwInfoFlags = 0x3 if error else 0x1  # NIIF_ERROR / NIIF_INFO
            self._s.Shell_NotifyIconW(1, self._ctypes.byref(nid))  # NIM_MODIFY
        except Exception:
            _log.debug("tray notify failed", exc_info=True)

    # ---- implementation ---------------------------------------------------
    def _init_api(self) -> None:
        import ctypes
        from ctypes import wintypes as wt
        self._ctypes, self._wt = ctypes, wt
        LRESULT = ctypes.c_ssize_t
        self._WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", self._WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
                        ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                        ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)]

        class NOTIFYICONDATAW(ctypes.Structure):  # 976 bytes on x64
            _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT),
                        ("uFlags", wt.UINT), ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON),
                        ("szTip", wt.WCHAR * 128), ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
                        ("szInfo", wt.WCHAR * 256), ("uVersion", wt.UINT),
                        ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wt.HICON)]

        self._WNDCLASSEXW, self._NID = WNDCLASSEXW, NOTIFYICONDATAW
        u = ctypes.WinDLL("user32", use_last_error=True)
        s = ctypes.WinDLL("shell32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        sig = {
            (u, "DefWindowProcW"): ([wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], LRESULT),
            (u, "RegisterClassExW"): ([ctypes.POINTER(WNDCLASSEXW)], wt.ATOM),
            (u, "CreateWindowExW"): ([wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU,
                                      wt.HINSTANCE, wt.LPVOID], wt.HWND),
            (u, "DestroyWindow"): ([wt.HWND], wt.BOOL),
            (u, "PostMessageW"): ([wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], wt.BOOL),
            (u, "GetMessageW"): ([ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT], wt.BOOL),
            (u, "TranslateMessage"): ([ctypes.POINTER(wt.MSG)], wt.BOOL),
            (u, "DispatchMessageW"): ([ctypes.POINTER(wt.MSG)], LRESULT),
            (u, "PostQuitMessage"): ([ctypes.c_int], None),
            (u, "RegisterWindowMessageW"): ([wt.LPCWSTR], wt.UINT),
            (u, "CreatePopupMenu"): ([], wt.HMENU),
            (u, "AppendMenuW"): ([wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR], wt.BOOL),
            (u, "SetMenuDefaultItem"): ([wt.HMENU, wt.UINT, wt.UINT], wt.BOOL),
            (u, "TrackPopupMenu"): ([wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     wt.HWND, ctypes.c_void_p], ctypes.c_int),
            (u, "DestroyMenu"): ([wt.HMENU], wt.BOOL),
            (u, "SetForegroundWindow"): ([wt.HWND], wt.BOOL),
            (u, "GetCursorPos"): ([ctypes.POINTER(wt.POINT)], wt.BOOL),
            (u, "GetSystemMetrics"): ([ctypes.c_int], ctypes.c_int),
            (u, "LoadImageW"): ([wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT],
                                wt.HANDLE),
            (u, "LoadIconW"): ([wt.HINSTANCE, ctypes.c_void_p], wt.HICON),
            (u, "DestroyIcon"): ([wt.HICON], wt.BOOL),
            (s, "Shell_NotifyIconW"): ([wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)], wt.BOOL),
            (k, "GetModuleHandleW"): ([wt.LPCWSTR], wt.HMODULE),
        }
        for (dll, name), (args, res) in sig.items():
            fn = getattr(dll, name)
            fn.argtypes, fn.restype = args, res
        self._u, self._s, self._k = u, s, k

    def _nid(self, flags: int) -> Any:
        nid = self._NID()
        nid.cbSize = self._ctypes.sizeof(nid)
        nid.hWnd, nid.uID, nid.uFlags = self.hwnd, 1, flags
        return nid

    def _add_icon(self) -> None:
        nid = self._nid(0x1 | 0x2 | 0x4)  # NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage, nid.hIcon, nid.szTip = self.WM_TRAY, self._hicon, self.tooltip
        self.available = bool(self._s.Shell_NotifyIconW(0, self._ctypes.byref(nid)))  # NIM_ADD

    def _show_menu(self) -> None:
        u, wt = self._u, self._wt
        menu = u.CreatePopupMenu()
        for i, item in enumerate(self.items):
            if item is None:
                u.AppendMenuW(menu, 0x800, 0, None)  # MF_SEPARATOR
            else:
                u.AppendMenuW(menu, 0x0, 1000 + i, item[0])  # MF_STRING
        u.SetMenuDefaultItem(menu, 1000, 0)
        pt = wt.POINT()
        u.GetCursorPos(self._ctypes.byref(pt))
        u.SetForegroundWindow(self.hwnd)  # else the menu won't close
        cmd = u.TrackPopupMenu(menu, 0x0100 | 0x0080 | 0x0002, pt.x, pt.y, 0, self.hwnd, None)
        u.PostMessageW(self.hwnd, 0, 0, 0)  # WM_NULL (KB135788)
        u.DestroyMenu(menu)
        if cmd >= 1000:
            self._fire(cmd - 1000)

    def _fire(self, idx: int) -> None:
        if 0 <= idx < len(self.items) and self.items[idx]:
            cb = self.items[idx][1]  # type: ignore[index]

            def _safe() -> None:
                try:
                    cb()
                except Exception:
                    _log.exception("tray action failed")
            threading.Thread(target=_safe, name="tray-action", daemon=True).start()

    def _wndproc(self, hwnd: Any, msg: int, wparam: Any, lparam: Any) -> int:
        try:
            if msg == self.WM_TRAY:
                ev = lparam & 0xFFFF
                if ev == 0x0203:  # WM_LBUTTONDBLCLK
                    self._fire(0)
                elif ev in (0x0205, 0x007B):  # WM_RBUTTONUP, WM_CONTEXTMENU
                    self._show_menu()
                return 0
            if msg == self._taskbar_created:
                self._add_icon()
                return 0
            if msg == 0x0010:  # WM_CLOSE
                self._u.DestroyWindow(hwnd)
                return 0
            if msg == 0x0002:  # WM_DESTROY
                self._s.Shell_NotifyIconW(2, self._ctypes.byref(self._nid(0)))  # NIM_DELETE
                self._u.PostQuitMessage(0)
                return 0
        except Exception:  # never let exceptions escape a WNDPROC
            _log.exception("tray wndproc error")
        return self._u.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _load_icon(self) -> tuple[Any, bool]:
        u = self._u
        if self.icon_path and Path(self.icon_path).is_file():
            cx = u.GetSystemMetrics(49)  # SM_CXSMICON (DPI aware size)
            h = u.LoadImageW(None, str(self.icon_path), 1, cx, cx, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
            if h:
                return h, True
        return u.LoadIconW(None, 32512), False  # IDI_APPLICATION

    def _run(self) -> None:
        owned = False
        try:
            self._init_api()
            ct, wt, u = self._ctypes, self._wt, self._u
            hinst = self._k.GetModuleHandleW(None)
            self._proc = self._WNDPROC(self._wndproc)  # keep a reference!
            cls_name = f"{APP_ID}TrayWnd"
            wc = self._WNDCLASSEXW()
            wc.cbSize = ct.sizeof(wc)
            wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, hinst, cls_name
            if not u.RegisterClassExW(ct.byref(wc)) and ct.get_last_error() != 1410:
                raise ct.WinError(ct.get_last_error())
            self._taskbar_created = u.RegisterWindowMessageW("TaskbarCreated")
            # hidden top-level window (HWND_MESSAGE windows miss the TaskbarCreated broadcast)
            self.hwnd = u.CreateWindowExW(0, cls_name, APP_NAME, 0, 0, 0, 0, 0, None, None, hinst, None)
            if not self.hwnd:
                raise ct.WinError(ct.get_last_error())
            self._hicon, owned = self._load_icon()
            self._add_icon()
        except Exception:
            _log.exception("tray icon disabled")
            self._ready.set()
            return
        self._ready.set()
        msg = wt.MSG()
        while u.GetMessageW(ct.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ct.byref(msg))
            u.DispatchMessageW(ct.byref(msg))
        if owned:
            u.DestroyIcon(self._hicon)
        self.hwnd = None
        self.available = False
