"""Regression checks for the desktop close path."""
import unittest
from unittest.mock import Mock, patch

from app.__main__ import stop_managed_servers
from app import window


class StudioClose(unittest.TestCase):
    def test_waits_for_server_stop(self):
        mgr, jobs = Mock(), Mock()
        jobs.list.return_value = []
        mgr.runtimes.side_effect = [[{"id": "test", "pid": 42}], []]
        mgr.runtime.return_value = {"state": "running"}
        mgr.stop.return_value.state = "done"
        with patch("app.__main__.time.sleep"):
            self.assertTrue(stop_managed_servers(mgr, jobs))
        mgr.stop.assert_called_once_with("test", reason="studio_exit", allow_kill=False)

    def test_refused_stop_keeps_manager(self):
        mgr, jobs = Mock(), Mock()
        jobs.list.return_value = []
        mgr.runtimes.return_value = [{"id": "test", "pid": 42}]
        mgr.stop.return_value.state = "failed"
        self.assertFalse(stop_managed_servers(mgr, jobs))

    def test_window_close_while_browser_process_remains(self):
        proc, cb = Mock(), Mock()
        proc.poll.return_value = None
        with patch.object(window, "IS_WINDOWS", True), patch.object(window, "_style_caption"), \
                patch.object(window, "_windows", side_effect=[[1], [], [1], [], [], []]), \
                patch.object(window.threading, "Thread") as th, patch.object(window.time, "sleep"):
            window.watch_window(proc, cb)
            th.call_args.kwargs["target"]()
        cb.assert_called_once_with()

    def test_chromium_handoff_tracks_private_window(self):
        proc, cb = Mock(), Mock()
        proc.poll.return_value = 0
        with (patch.object(window, "IS_WINDOWS", True),
              patch.object(window, "_handoff_pid", return_value=42),
              patch.object(window, "_style_caption") as style,
              patch.object(window, "_windows", side_effect=[[9], [], [], []]),
              patch.object(window.threading, "Thread") as th,
              patch.object(window.time, "sleep")):
            window.watch_window(proc, cb)
            th.call_args.kwargs["target"]()
        style.assert_called_once_with(9)
        cb.assert_called_once_with()
