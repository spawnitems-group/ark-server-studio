import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

import _core_helpers  # noqa: F401
from app import winproc


class ProcessGuardTest(unittest.TestCase):
    def test_invalid_targets(self):
        for pid in (None, 0, -1):
            self.assertFalse(winproc.process_alive(pid))
        self.assertFalse(winproc.kill_tree(0))
        self.assertFalse(winproc.is_local_fixed_path("relative/path"))


@unittest.skipIf(os.name == "nt", "Linux code paths")
class WinprocLinuxTest(unittest.TestCase):
    def test_self_alive_and_create_time(self):
        ct = winproc.process_create_time(os.getpid())
        self.assertIsNotNone(ct)
        self.assertLess(abs(ct - time.time()), 10 ** 7)
        self.assertTrue(winproc.process_alive(os.getpid(), ct))
        self.assertFalse(winproc.process_alive(os.getpid(), ct - 1000))   # PID reuse guard
        self.assertFalse(winproc.process_alive(0))
        self.assertFalse(winproc.process_alive(2 ** 22 + 12345))

    def test_spawn_find_metrics_kill(self):
        tmp = Path(tempfile.mkdtemp())
        script = tmp / "fake_tool_xyz.py"
        script.write_text("import time, subprocess, sys\n"
                          "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                          "print('hello from tool', flush=True)\n"
                          "while True: time.sleep(0.1)\n")
        log = tmp / "out.log"
        pid, ct = winproc.spawn_detached([sys.executable, str(script), "-port=7777"], tmp, log)
        try:
            self.assertTrue(winproc.process_alive(pid, ct))
            deadline = time.time() + 5
            while b"hello" not in (log.read_bytes() if log.exists() else b"") and time.time() < deadline:
                time.sleep(0.05)
            self.assertIn(b"hello from tool", log.read_bytes())
            found = winproc.find_processes("fake_tool_xyz.py")
            self.assertIn(pid, [f[0] for f in found])
            cmd = [f for f in found if f[0] == pid][0][2]
            self.assertIn("-port=7777", cmd)
            self.assertIn("-port=7777", winproc.process_cmdline(pid))
            self.assertTrue(winproc.process_exe(pid))
            m1 = winproc.process_metrics(pid)
            time.sleep(0.2)
            m2 = winproc.process_metrics(pid)
            self.assertIsNotNone(m1)
            self.assertGreaterEqual(m2["cpu"], 0.0)
            self.assertGreater(m2["ram_mb"], 0)
            kids = winproc._descendants(pid)
            self.assertTrue(kids)
        finally:
            self.assertTrue(winproc.kill_tree(pid, timeout=5))
        self.assertFalse(winproc.process_alive(pid, ct))
        self.assertIsNotNone(winproc.exit_code(pid))
        time.sleep(0.2)
        for k in kids:
            self.assertFalse(winproc.process_alive(k))

    def test_exit_code_of_crashing_child(self):
        tmp = Path(tempfile.mkdtemp())
        pid, _ = winproc.spawn_detached(f'{sys.executable} -c "import sys; sys.exit(3)"', tmp, None)
        deadline = time.time() + 5
        while winproc.process_alive(pid) and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(winproc.exit_code(pid), 3)

    def test_system_metrics_and_disks(self):
        winproc.system_metrics()
        time.sleep(0.05)
        m = winproc.system_metrics()
        self.assertGreater(m["ram_total_mb"], 0)
        self.assertGreaterEqual(m["ram_used_mb"], 0)
        self.assertTrue(winproc.list_disks())
        d = winproc.disk_usage(Path(tempfile.mkdtemp()) / "not" / "yet")
        self.assertGreater(d["total_gb"], 0)
        self.assertTrue(winproc.cpu_name())

    def test_single_instance_lock(self):
        d = Path(tempfile.mkdtemp())
        a = winproc.SingleInstance("TestApp", d)
        b = winproc.SingleInstance("TestApp", d)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        a.release()
        self.assertTrue(b.acquire())
        b.release()

    def test_windows_only_features_are_safe_noops(self):
        self.assertIsNone(winproc.run_elevated("cmd.exe", "/c exit 0"))
        self.assertFalse(winproc.set_autostart(True))
        self.assertIsNone(winproc.get_autostart())
        self.assertFalse(winproc.KillOnCloseJob().assign(os.getpid()))
        self.assertTrue(winproc.is_local_fixed_path("/srv/ark"))
        self.assertFalse(winproc.is_local_fixed_path("relative/path"))
        self.assertFalse(winproc.set_priority(os.getpid(), "realtime"))
        self.assertIn("--minimized", winproc.autostart_command())
        winproc.message_box("test")  # logs only

    def test_kill_tree_refuses_self(self):
        self.assertFalse(winproc.kill_tree(os.getpid()))


if __name__ == "__main__":
    unittest.main()
