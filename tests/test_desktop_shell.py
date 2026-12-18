"""Desktop lifecycle without opening any real windows or changing system settings."""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import tray, window, winproc


class Desktop(unittest.TestCase):
    def test_browser_isolation_and_fallback(self):
        url = 'http://127.0.0.1:12345/'
        with tempfile.TemporaryDirectory() as d, patch.object(window, '_has_desktop', return_value=True), \
                patch.object(window, 'find_chromium', return_value=('edge', Path('msedge.exe'))), \
                patch.object(window.subprocess, 'Popen') as launch, patch.object(window.webbrowser, 'open') as fallback:
            self.assertIs(window.open_app_window(url, Path(d)), launch.return_value)
            args = launch.call_args.args[0]
            self.assertIn('--user-data-dir=' + d, args)
            self.assertIn('--app=' + url, args)
            self.assertIn('--disable-sync', args)
            fallback.assert_not_called()
            launch.side_effect = OSError('browser missing')
            self.assertIsNone(window.open_app_window(url, Path(d)))
            fallback.assert_called_once_with(url, new=1)

    def test_tray_action_and_languages(self):
        opened = threading.Event()
        icon = tray.TrayIcon(items=[('Open', opened.set), None])
        icon._fire(1)
        icon._fire(-1)
        self.assertFalse(opened.is_set())
        self.assertEqual(icon._wndproc(0, icon.WM_TRAY, 0, 0x0203), 0)
        self.assertTrue(opened.wait(2))
        self.assertEqual(tray.labels('de')['open'], 'Öffnen')
        self.assertEqual(tray.labels('en')['open'], 'Open')

    @unittest.skipUnless(os.name == 'nt', 'Win32 only')
    def test_win32_tray_failure_and_recovery(self):
        icon = tray.TrayIcon()
        icon._init_api()
        icon._s = Mock()
        icon._hicon = 0
        icon._s.Shell_NotifyIconW.side_effect = [0, 1]
        icon._add_icon()
        self.assertFalse(icon.available)
        icon._add_icon()
        self.assertTrue(icon.available)

    @unittest.skipUnless(os.name == 'nt', 'Win32 only')
    def test_windows_process_identity_and_metrics(self):
        pid = os.getpid()
        ct = winproc.process_create_time(pid)
        self.assertIsNotNone(ct)
        self.assertTrue(winproc.process_alive(pid, ct))
        self.assertFalse(winproc.process_alive(pid, ct - 60))
        self.assertGreater(winproc.process_metrics(pid)['ram_mb'], 0)
        self.assertGreater(winproc.system_metrics()['ram_total_mb'], 0)
        self.assertTrue(winproc.process_exe(pid))

    @unittest.skipUnless(os.name == 'nt', 'Win32 only')
    def test_windows_instance_lock_and_child_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            name = 'StudioTest' + str(os.getpid())
            a, b = [winproc.SingleInstance(name, Path(tmp)) for _ in range(2)]
            try:
                self.assertTrue(a.acquire())
                self.assertFalse(b.acquire())
            finally:
                a.release()
                b.release()
            pid, _ = winproc.spawn_detached([sys.executable, '-c', 'import sys; sys.exit(3)'], tmp, None)
            deadline = time.monotonic() + 8
            while winproc.process_alive(pid) and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertEqual(winproc.exit_code(pid), 3)
