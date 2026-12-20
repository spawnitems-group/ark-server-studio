import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env, FakeJob  # noqa: E402

from app import opsutil as U  # noqa: E402
from app import scheduler as S  # noqa: E402
from app.config_store import gen_id  # noqa: E402


class Clock:
    def __init__(self, start=dt.datetime(2026, 12, 15, 3, 0, 0)):
        self.t = start

    def now(self):
        return self.t

    def time(self):
        return self.t.timestamp()

    def sleep(self, s):
        self.t += dt.timedelta(seconds=max(s, 0.001))

    def advance(self, **kw):
        self.t += dt.timedelta(**kw)


class FakeBackups:
    def __init__(self):
        self.created = []

    def create(self, sid, label="manual", reason="user", **kw):
        self.created.append((sid, label))
        return FakeJob("backup", sid)

    def busy(self, sid):
        return False


class SchedulerServiceTests(unittest.TestCase):
    def setUp(self):
        self.env = Env(with_save=False)
        self.clock = Clock()
        self.bk = FakeBackups()
        self.svc = S.SchedulerService(self.env.manager, self.env.store, data_dir=self.env.data, clock=self.clock,
                                      bus=self.env.bus, backups=self.bk)

    def tearDown(self):
        self.env.cleanup()

    def put(self, items):
        return self.svc.replace(self.env.sid, items)

    def test_validation(self):
        cleaned, errs = S.validate_schedules([
            {"kind": "restart", "at": "25:00"}, {"kind": "nope", "at": "05:00"},
            {"kind": "backup", "at": "05:00", "every_min": 30}, {"kind": "rcon", "every_min": 60, "command": ""},
            {"kind": "restart", "at": "05:00", "days": []}, {"kind": "broadcast", "every_min": 2, "command": "hi"},
            {"kind": "restart", "at": "05:00", "countdown_min": 99}], gen_id)
        fields = {(e["index"], e["field"]) for e in errs}
        self.assertTrue({(0, "at"), (1, "kind"), (2, "at"), (3, "command"), (4, "days"), (5, "every_min"),
                         (6, "countdown_min")} <= fields)
        ok, errs = S.validate_schedules([{"kind": "restart", "at": " 05:00 ", "countdown_min": 15}], gen_id)
        self.assertEqual(errs, [])
        self.assertEqual(ok[0]["at"], "05:00")
        self.assertEqual(ok[0]["days"], list(range(7)))
        with self.assertRaises(U.OpsError):
            self.put([{"kind": "restart", "at": "x"}])

    def test_restart_fires_with_lead_and_countdown(self):
        self.env.manager.running.add(self.env.sid)
        view = self.put([{"kind": "restart", "at": "04:00", "countdown_min": 15}])
        self.assertEqual(len(view["next_runs"]), 1)
        nf = self.svc.next_for(self.env.sid)
        self.assertEqual(nf["kind"], "restart")
        self.assertEqual(nf["at"], dt.datetime(2026, 12, 15, 4, 0).timestamp())
        self.clock.advance(minutes=44)
        self.assertEqual(self.svc.core.tick(), [])
        self.clock.advance(minutes=1)                       # 03:45 = 04:00 - 15 min
        res = self.svc.core.tick()
        self.assertEqual(len(res), 1)
        call = [c for c in self.env.manager.calls if c[0] == "restart"][0]
        self.assertEqual(call[2], {"countdown_min": 15, "reason": "schedule"})

    def test_skips_and_only_if_empty(self):
        self.put([{"kind": "restart", "at": "03:10", "countdown_min": 0, "only_if_empty": True},
                  {"kind": "start", "at": "03:20"}])
        self.clock.advance(minutes=10)
        res = dict(self.svc.core.tick())
        self.assertIn("not running", list(res.values())[0])
        self.env.manager.running.add(self.env.sid)
        self.env.manager.rt[self.env.sid] = {"state": "running", "players": 3}
        self.clock.advance(minutes=10)
        res = dict(self.svc.core.tick())
        self.assertIn("already running", list(res.values())[0])
        self.assertNotIn("restart", self.env.manager.names())

    def test_busy_defers(self):
        self.env.manager.running.add(self.env.sid)
        self.put([{"kind": "stop", "at": "03:10", "countdown_min": 0}])
        self.env.manager.busy.add(self.env.sid)
        self.clock.advance(minutes=10)
        self.assertEqual(list(dict(self.svc.core.tick()).values()), ["deferred"])
        self.env.manager.busy.clear()
        self.clock.advance(minutes=2)
        self.assertTrue(list(dict(self.svc.core.tick()).values())[0].startswith("ok"))
        self.assertIn("stop", self.env.manager.names())

    def test_backup_rcon_broadcast(self):
        self.env.manager.running.add(self.env.sid)
        self.put([{"kind": "backup", "every_min": 30}, {"kind": "rcon", "at": "03:05", "command": "SaveWorld"},
                  {"kind": "broadcast", "at": "03:05", "command": "Hallo"}])
        self.clock.advance(minutes=5)
        self.svc.core.tick()
        self.clock.advance(minutes=25)
        self.svc.core.tick()
        self.assertEqual(self.bk.created, [(self.env.sid, "scheduled")])
        self.assertIn(("rcon", self.env.sid, {"command": "SaveWorld"}), self.env.manager.calls)
        self.assertIn(("broadcast", self.env.sid, {"text": "Hallo"}), self.env.manager.calls)

    def test_sync_keeps_state_and_removes(self):
        v = self.put([{"id": "j_a", "kind": "backup", "every_min": 30}])
        self.assertEqual(len(v["next_runs"]), 1)
        jid = f"{self.env.sid}:j_a"
        self.svc.core.jobs[jid].last_result = "ok: x"
        self.svc.sync()
        self.assertEqual(self.svc.core.jobs[jid].last_result, "ok: x")
        self.put([])
        self.assertEqual(self.svc.core.jobs, {})

    def test_persisted_state_survives_restart(self):
        self.put([{"id": "j_r", "kind": "restart", "at": "04:00"}])
        self.clock.advance(hours=6)                          # manager was off: restart missed
        svc2 = S.SchedulerService(self.env.manager, self.env.store, data_dir=self.env.data, clock=self.clock,
                                  bus=self.env.bus, backups=self.bk)
        res = dict(svc2.core.tick())
        self.assertEqual(list(res.values()), ["missed"])

    def test_auto_update_defers_to_scheduled_restart(self):
        self.env.manager.running.add(self.env.sid)
        self.env.manager.update_info = {"update_available": True, "latest": "2"}
        self.put([{"kind": "restart", "at": "03:40", "countdown_min": 10}])
        self.svc.aux_tick()
        self.assertNotIn("autopilot", self.env.manager.names())
        self.assertTrue(self.svc.status(self.env.sid)["pending_update"])
        self.clock.advance(minutes=30)                       # 03:30 = fire time
        self.svc.core.tick()
        ap = [c for c in self.env.manager.calls if c[0] == "autopilot"]
        self.assertEqual(len(ap), 1)
        self.assertEqual(ap[0][2]["countdown_min"], 10)
        self.assertNotIn("restart", self.env.manager.names())

    def test_auto_update_now_and_restart_when_empty(self):
        self.env.manager.running.add(self.env.sid)
        self.env.manager.update_info = {"update_available": True}
        self.env.server_update(restart_when_empty=True, auto_update={"policy": "now"})
        self.env.manager.rt[self.env.sid] = {"state": "running", "players": 2}
        self.svc.aux_tick()
        self.assertNotIn("autopilot", self.env.manager.names())
        self.clock.advance(minutes=1)
        self.env.manager.rt[self.env.sid] = {"state": "running", "players": 0, "rcon_ok": True,
                                             "players_checked_at": self.clock.time()}
        self.svc.aux_tick()
        ap = [c for c in self.env.manager.calls if c[0] == "autopilot"]
        self.assertEqual(ap[0][2]["countdown_min"], 0)
        # without restart_when_empty and no schedule nearby: immediate autopilot with config countdown
        self.env.server_update(restart_when_empty=False)
        self.env.manager.calls.clear()
        self.clock.advance(hours=1)
        self.svc.aux_tick()
        ap = [c for c in self.env.manager.calls if c[0] == "autopilot"]
        self.assertEqual(ap[0][2]["countdown_min"], 15)

    def test_mods_update_event_restarts(self):
        self.env.server_update(auto_update={"policy": "now"})
        self.env.manager.running.add(self.env.sid)
        self.svc.start()
        try:
            self.env.bus.publish("mods_update", {"server_id": self.env.sid, "mods": [{"id": "928793", "name": "X"}]},
                                 self.env.sid)
            self.assertEqual(self.svc.status(self.env.sid)["pending_mods"], ["928793"])
            self.svc.aux_tick()
            r = [c for c in self.env.manager.calls if c[0] == "restart"]
            self.assertEqual(r[0][2], {"countdown_min": 15, "reason": "mods_update"})
            self.assertEqual(self.svc.status(self.env.sid)["pending_mods"], [])
            self.env.bus.publish("mods_update", {"server_id": self.env.sid, "mods": [{"id": "1"}]}, self.env.sid)
            self.env.bus.publish("mods_update", {"server_id": self.env.sid, "mods": []}, self.env.sid)
            self.assertEqual(self.svc.status(self.env.sid)["pending_mods"], [])
        finally:
            self.svc.stop()

    def test_failed_autopilot_backs_off(self):
        self.env.server_update(auto_update={"policy": "now"})
        self.env.manager.running.add(self.env.sid)
        self.env.manager.update_info = {"update_available": True}
        self.env.manager.autopilot_update = lambda iid, reason="x", countdown_min=None: FakeJob("autopilot", state="failed")
        self.svc.aux_tick()
        self.clock.advance(minutes=31)
        self.svc.aux_tick()                                  # sees failure -> backoff
        st = self.svc.status(self.env.sid)
        self.assertEqual(st["autopilot_fails"], 1)
        self.assertGreater(st["autopilot_retry_after"], self.clock.time())


if __name__ == "__main__":
    unittest.main()
