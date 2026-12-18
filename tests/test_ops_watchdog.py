import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env  # noqa: E402

from app import watchdog as W  # noqa: E402
from app.analyzer import Analyzer  # noqa: E402


class T:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class WatchdogServiceTests(unittest.TestCase):
    def setUp(self):
        self.env = Env(with_save=False)
        self.clk = T()
        self.metrics = {"cpu": 12.5, "ram_mb": 9000}
        self.wd = W.Watchdog(self.env.manager, self.env.store, analyzer=Analyzer(), data_dir=self.env.data,
                             bus=self.env.bus, clock=self.clk, async_reports=False,
                             proc_metrics=lambda pid: dict(self.metrics),
                             sys_metrics=lambda: {"cpu": 30.0, "ram_used_mb": 20000, "ram_total_mb": 32000})
        for ev in ("started", "ready", "stopped", "crashed"):
            self.env.manager.on(ev, getattr(self.wd, "_on_" + ev))
        self.sid = self.env.sid
        self.log = self.env.paths.logs_dir / "ShooterGame.log"
        self.log.write_text("start\nCommandline: TheIsland_WP?ServerAdminPassword=supersecret\n")

    def tearDown(self):
        self.env.cleanup()

    def wd_events(self):
        return [e["data"]["event"] for e in self.env.types("watchdog")]

    def boot(self, ready=True):
        self.env.manager.running.add(self.sid)
        self.env.manager.fire("started", self.sid, {"pid": 4242})
        if ready:
            self.clk.t += 60
            self.env.manager.fire("ready", self.sid, {})

    def crash(self, code=-1073741819):
        self.env.manager.running.discard(self.sid)
        self.env.manager.fire("crashed", self.sid, {"exit_code": code})

    def test_crash_restart_backoff_and_report(self):
        self.boot()
        self.clk.t += 600
        self.crash()
        st = self.wd.status(self.sid)
        self.assertEqual(st["state"], "waiting_restart")
        self.assertEqual(st["restart_in_s"], 10)
        lc = self.wd.last_crash(self.sid)
        self.assertEqual(lc["exit_hex"], "0xC0000005")
        self.assertIsNotNone(lc["analysis_id"])
        rep = self.wd.latest_report(self.sid)
        self.assertNotIn("supersecret", (rep / "log_tail.txt").read_text())
        self.assertTrue((rep / "analysis.json").exists())
        self.assertIn("diagnosis", [e["type"] for e in self.env.events])
        self.clk.t += 11
        self.wd.tick()
        self.assertIn(("start", self.sid, {"reason": "watchdog", "safe_mode": False, "mods_override": None}),
                      self.env.manager.calls)
        self.assertEqual(self.wd.status(self.sid)["restarts_in_window"], 1)
        self.assertIn("restarted", self.wd_events())

    def test_crash_loop_suspends_and_reset(self):
        for i in range(4):
            self.boot()
            self.clk.t += 120
            self.crash()
            self.clk.t += 60
            self.wd.tick()
        st = self.wd.status(self.sid)
        self.assertTrue(st["suspended"])
        self.assertEqual(self.wd_events().count("crash"), 4)
        self.assertIn("crashloop", self.wd_events())
        self.assertEqual(len([c for c in self.env.manager.calls if c[0] == "start" and c[2]["reason"] == "watchdog"]), 3)
        self.wd.reset(self.sid)
        self.assertFalse(self.wd.status(self.sid)["suspended"])

    def test_crash_on_start_with_mods_suggests_bisect(self):
        self.env.server_update(mods=[{"id": "928793", "enabled": True}])
        self.boot(ready=False)
        self.clk.t += 40
        self.crash()
        lc = self.wd.last_crash(self.sid)
        self.assertTrue(lc["crash_on_start"])
        self.assertEqual(lc["suggest"], "find_broken_mod")

    def test_expected_stop_no_restart_and_disabled(self):
        self.boot()
        self.env.manager.stop(self.sid)
        self.clk.t += 100
        self.wd.tick()
        self.assertEqual(self.wd.status(self.sid)["state"], "stopped")
        self.env.server_update(watchdog={"enabled": False})
        self.boot()
        self.crash()
        self.clk.t += 100
        self.wd.tick()
        self.assertNotIn("watchdog", [c[2].get("reason") for c in self.env.manager.calls if c[0] == "start"])

    def test_memory_restart_exempt(self):
        self.env.server_update(watchdog={"max_restarts": 1})
        self.boot()
        self.clk.t += 3600
        self.crash(code=0)
        self.clk.t += 20
        self.wd.tick()
        self.boot()
        self.clk.t += 3600
        self.crash(code=0)
        self.assertFalse(self.wd.status(self.sid)["suspended"])

    def test_hang_detection(self):
        self.boot()
        self.env.manager.rcon_fn = lambda sid, cmd: (_ for _ in ()).throw(ConnectionError("dead"))
        for _ in range(30):
            self.clk.t += 16
            self.wd.tick()
            if "hang" in self.wd_events():
                break
        self.assertIn("hang", self.wd_events())
        self.assertIn("kill", self.env.manager.names())
        self.assertEqual(self.wd.status(self.sid)["state"], "waiting_restart")

    def test_rcon_dead_but_log_growing_is_no_hang(self):
        self.boot()
        self.env.manager.rcon_fn = lambda sid, cmd: (_ for _ in ()).throw(ConnectionError("dead"))
        for i in range(30):
            with open(self.log, "a") as f:
                f.write(f"tick {i}\n")
            self.clk.t += 16
            self.wd.tick()
        self.assertNotIn("hang", self.wd_events())

    def dead_rcon(self):
        self.boot()
        self.metrics["cpu"] = 0.1
        self.wd.tick_metrics()
        self.env.manager.rcon_fn = lambda sid, cmd: (_ for _ in ()).throw(ConnectionError("dead"))

    def test_idle_serverperf_and_missing_log_are_not_hangs(self):
        self.dead_rcon()
        for i in range(60):
            if i < 30:
                with self.log.open("a") as f:
                    f.write(f"ServerPerf: tick {i}\n")
            elif i == 30:
                self.log.unlink()
            self.clk.t += 16
            self.wd.tick()
        self.assertNotIn("kill", self.env.manager.names())
        self.assertIsNone(self.wd.last_crash(self.sid))

    def test_log_updated_during_ping(self):
        self.dead_rcon()
        for _ in range(19):
            self.clk.t += 16
            self.wd.tick()

        def ping(sid, cmd):
            self.log.write_text("ServerPerf: alive")
            raise ConnectionError()

        self.env.manager.rcon_fn = ping
        self.clk.t += 16
        self.wd.tick()
        self.assertNotIn("kill", self.env.manager.names())

    def test_hang_then_crash_hook_only_one_report(self):
        self.dead_rcon()
        for _ in range(20):
            self.clk.t += 16
            self.wd.tick()
        self.crash()
        self.assertEqual(self.wd_events(), ["hang"])
        self.assertEqual(len(self.wd.crash_reports(self.sid)), 1)
        self.clk.t += 11
        self.wd.tick()
        self.assertEqual(self.env.manager.names().count("start"), 1)

    def test_pause_and_reset_cancel_pending_restart(self):
        for action in (self.wd.pause, self.wd.reset, self.wd.cancel_pending_restart):
            self.boot()
            self.crash()
            action(self.sid)
            self.clk.t += 100
            self.wd.tick()
            self.assertIsNone(self.wd.status(self.sid)["restart_in_s"])
            self.wd.resume(self.sid)
        self.assertNotIn("start", self.env.manager.names())

    def test_failed_restart_counted_once_and_suspension_sticks(self):
        self.env.server_update(watchdog={"max_restarts": 1})
        self.env.manager.start_result = "failed"
        self.boot()
        self.crash()
        self.crash()
        self.clk.t += 11
        self.wd.tick()
        self.wd.tick()
        self.assertEqual(self.wd_events(), ["crash", "restarting", "restart_failed", "crashloop"])
        self.boot()
        self.crash()
        self.clk.t += 3600
        self.wd.tick()
        self.assertEqual(self.wd.status(self.sid)["state"], "suspended")
        self.assertEqual(self.env.manager.names().count("start"), 1)
        self.wd.reset(self.sid)
        self.assertEqual(self.wd.status(self.sid)["restarts_in_window"], 0)

    def test_core_idle_with_fresh_log(self):
        killed = []
        core = W.WatchdogCore(W.WatchdogConfig(), lambda pid: W.ProcSample(True),
                               lambda: True, lambda: None, killed.append, lambda *args: None,
                               log_path=lambda: self.log, clock=self.clk)
        core.notify_started(42)
        core.check()
        core.rcon_ping = lambda: False
        for _ in range(6):
            self.clk.t += 90
            with self.log.open("a") as f:
                f.write("ServerPerf\n")
            self.assertEqual(core.check(), "running")
        self.assertFalse(killed)

    def test_metrics_published(self):
        self.boot()
        self.env.manager.rt[self.sid] = {"state": "running", "pid": 4242}
        self.wd.tick_metrics()
        m = self.env.types("metrics")[-1]["data"]
        self.assertEqual((m["cpu"], m["ram_mb"], m["sys_ram_total_mb"], m["sys_cpu"]), (12.5, 9000, 32000, 30.0))
        self.assertEqual(len(self.wd.history(self.sid)), 1)

    def test_pause_ignores_crash(self):
        self.boot()
        self.wd.pause(self.sid, "mod_bisect")
        self.crash()
        self.assertEqual(self.wd.status(self.sid)["state"], "paused")
        self.assertNotIn("crash", self.wd_events())

    def test_crash_folder_collected(self):
        self.boot()
        cf = self.env.paths.crash_dir / "UECC-Windows-1234"
        cf.mkdir(parents=True)
        (cf / "CrashContext.runtime-xml").write_text(
            "<x>ShooterGame\\Binaries\\Win64\\ShooterGame\\Mods\\83374\\928793\\Mod.dll</x>")
        self.env.server_update(mods=[{"id": "928793", "enabled": True}])
        self.clk.t = time.time()
        self.crash()
        lc = self.wd.last_crash(self.sid)
        self.assertEqual(lc["finding_id"], "mod_in_callstack")
        self.assertEqual(lc["auto_fix"], "disable_mod:928793")
        self.assertEqual(len(self.wd.crash_reports(self.sid)), 1)


if __name__ == "__main__":
    unittest.main()
