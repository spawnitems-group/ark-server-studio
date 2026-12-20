"""ENGINE-A: ServerRuntime state machine (stopped/crashed detection, graceful-stop safety, countdown texts)."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import winproc  # noqa: E402
from app.instance import LogWatch, ServerRuntime, StopRefused, is_ready_line  # noqa: E402
from app.manager import abort_text, countdown_text  # noqa: E402

SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]
QUITTER = [sys.executable, "-c", "import time, sys; time.sleep(0.4); sys.exit(3)"]


class JobSafety(unittest.TestCase):
    def test_steam_eta_ignores_buffered_bursts(self):
        from unittest.mock import Mock, patch
        from app.manager import Manager
        job, runner, manager = Mock(), Mock(), Mock(sim=False)
        manager._steam_cmd.return_value = runner, []
        job.cancelled.return_value = False

        def replay(args, on_event, **kwargs):
            for done in (100, 200, 300, 400):
                on_event(dict(kind="progress", state=0x61, phase="downloading",
                              done=done, total=1000, percent=done / 10))

        runner.run.side_effect = replay
        with patch("app.manager.time") as clock:
            clock.monotonic.side_effect = [1, 1.001, 3, 3.001]
            Manager._run_app_update(manager, job, Path("."), "public", False, (0, 100))
        self.assertEqual([x.kwargs["eta_s"] for x in job.update.call_args_list],
                         [None, None, 7.0, 6.0])

    def test_log_owner_after_exit(self):
        import subprocess
        from tools.fake_asa import _pid_alive
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            child.wait(timeout=10)
            self.assertFalse(_pid_alive(child.pid))
        self.assertTrue(_pid_alive(os.getpid()))

    def test_cancel_before_dispatch(self):
        from app.jobs import JobRegistry
        registry = JobRegistry()
        job = registry.create("update", cancellable=True)
        self.assertTrue(registry.cancel(job.id))
        calls = []
        registry.run(job, calls.append, sync=True)
        self.assertEqual(calls, [])
        self.assertEqual(job.state, "cancelled")
        self.assertFalse(registry.cancel(job.id))

    def test_cluster_claim_is_atomic(self):
        import threading
        from app.jobs import Job, JobFailed
        from app.manager import Manager
        manager = Manager.__new__(Manager)
        manager._lock = threading.Lock()
        owner = Job("update")
        manager._restore_owners = {}
        manager._settings_writers = set()
        manager._install_busy = {"b": owner}
        with self.assertRaises(JobFailed):
            manager._claim_installs(["a", "b"], Job("install"))
        self.assertEqual(manager._install_busy, {"b": owner})

    def test_sim_root_is_not_a_prefix(self):
        from types import SimpleNamespace
        from app.instance import match_candidate
        paths = SimpleNamespace(root=Path("Server One"))
        for suffix, expected in (("", True), ("2", False)):
            cmd = f'python fake_asa.py "-simroot=Server One{suffix}" -port=7777'
            self.assertEqual(match_candidate((1, None, cmd, None), paths, 7777, True, True), expected)


class RuntimeStates(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.events = []
        self.published = []
        self.rt = ServerRuntime("s_test", self.tmp, lambda sid: self.published.append(sid),
                                lambda ev, sid, info: self.events.append((ev, info)))

    def tearDown(self):
        if self.rt.pid and self.rt.alive():
            winproc.kill_tree(self.rt.pid)

    def _spawn(self, argv):
        pid, ct = winproc.spawn_detached(argv, self.tmp, self.tmp / "out.log")
        self.rt.attach(pid, ct, {"game": 7777, "rcon": 1, "admin_password": "x"})
        return pid

    def _wait_exit(self, timeout=10):
        end = time.time() + timeout
        while time.time() < end and self.rt.alive():
            time.sleep(0.05)

    def test_start_then_crash_is_detected(self):
        self._spawn(QUITTER)
        self.assertEqual(self.rt.state, "starting")
        self.assertEqual(self.rt.phase, "loading_map")
        self.assertTrue(self.rt.state_file.exists())               # pid + create_time persisted for adoption
        self._wait_exit()
        self.assertEqual(self.rt.handle_exit(), "crashed")
        self.assertIsNone(self.rt.handle_exit())                     # exactly once
        self.assertEqual(self.rt.state, "crashed")
        self.assertEqual(self.rt.last_crash["exit_code"], 3)
        kinds = [e for e, _ in self.events]
        self.assertIn("crashed", kinds)
        self.assertEqual([i for e, i in self.events if e == "state"][-1]["state"], "crashed")
        self.assertFalse(self.rt.state_file.exists())

    def test_console_close_does_not_trigger_restart(self):
        from unittest.mock import patch
        self._spawn(QUITTER)
        self._wait_exit()
        with patch("app.instance.winproc.exit_code", return_value=-1073741510):
            self.assertEqual(self.rt.handle_exit(), "stopped")
        self.assertIn("console_close", [i["reason"] for e, i in self.events if e == "stopped"])

    def test_expected_exit_is_stopped_and_hold_state(self):
        self._spawn(SLEEPER)
        self.rt.mark_online("test")
        self.assertEqual((self.rt.state, self.rt.phase), ("running", "online"))
        self.assertIn("ready", [e for e, _ in self.events])
        self.rt.hold_state = "restarting"
        self.assertTrue(self.rt.kill("test"))
        self._wait_exit()
        self.assertEqual(self.rt.handle_exit(), "restarting")
        info = [i for e, i in self.events if e == "stopped"][-1]
        self.assertTrue(info["forced"])
        self.assertNotIn("crashed", [e for e, _ in self.events])

    def test_graceful_stop_refuses_when_rcon_unreachable_on_online_server(self):
        self._spawn(SLEEPER)
        self.rt.mark_online("test")
        t = [0.0]
        with self.assertRaises(StopRefused) as ctx:
            self.rt.graceful_stop(clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
        self.assertEqual(ctx.exception.key, "error.stop_rcon_unreachable")
        self.assertTrue(self.rt.alive())                             # never killed without a save
        self.assertFalse(self.rt.expected_exit)

    def test_window_close_never_kills_a_server_without_save(self):
        self._spawn(SLEEPER)
        with self.assertRaises(StopRefused):
            self.rt.graceful_stop(strict=True)
        self.assertTrue(self.rt.is_running())
        self.assertFalse(self.rt.expected_exit)

    def test_graceful_stop_kills_a_loading_server_without_rcon(self):
        self._spawn(SLEEPER)
        rep = self.rt.graceful_stop()
        self.assertTrue(rep["forced"])
        self.assertEqual(rep["force_reason"], "not_online")
        self.assertEqual(self.rt.state, "stopped")
        self.assertIn("stopped", [e for e, _ in self.events])

    def test_logwatch_and_ready_marker(self):
        p = self.tmp / "ShooterGame.log"
        lw = LogWatch(p, since=time.time() - 5)
        p.write_text("[x]Loading map\n", encoding="utf-8")
        self.assertEqual(lw.read_new(), ["[x]Loading map"])
        with open(p, "a", encoding="utf-8") as f:
            f.write("[x]Server has completed startup and is now advertising for join.\n")
        lines = lw.read_new()
        self.assertTrue(is_ready_line(lines[0]))
        p.write_text("[y]new file\n", encoding="utf-8")                # rotated / truncated
        self.assertEqual(lw.read_new(), ["[y]new file"])

    def test_countdown_texts(self):
        self.assertEqual(countdown_text(900, "restart", "de"), "Server-Neustart in 15 Minuten.")
        self.assertEqual(countdown_text(60, "update", "en"),
                         "Server update in 1 minute – we'll be back shortly. Please log out safely!")
        self.assertIn(" / ", countdown_text(10, "stop", "both"))
        self.assertEqual(countdown_text(0, "stop", "en"), "Server is shutting down now.")
        self.assertIn("Abgebrochen", abort_text("de"))


if __name__ == "__main__":
    unittest.main()
