"""Cross-install policy, last-minute player checks and restore exclusion."""
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

from ops_fakes import Env
import test_ops_scheduler as schedules

from app import config_store as cs
from app import maintenance, scheduler
from app.instance import StopRefused
from app.jobs import Job, JobFailed
from app.manager import Manager, ManagerError


class MaintenanceTests(TestCase):
    def setUp(self):
        self.e = e = Env(with_save=False)
        self.addCleanup(e.cleanup)
        self.clock = schedules.Clock()
        self.s = scheduler.SchedulerService(e.manager, e.store, data_dir=e.data, clock=self.clock,
                                            bus=e.bus, backups=schedules.FakeBackups())
        e.manager.running.add(e.sid)
        e.manager.update_info = {"update_available": True, "latest": "3"}
        self.policy("now")

    def policy(self, policy):
        self.e.server_update(auto_update={"enabled": True, "policy": policy, "mods_too": True})

    def test_connected_installations_transitive(self):
        servers = [{"install_id": i, "cluster_id": c} for i, c in
                   [("a", "1"), ("b", "1"), ("b", "2"), ("c", "2"), ("c", "3"), ("d", None)]]
        self.assertEqual(maintenance.affected(servers, ["a", "a"]), ["a", "b", "c"])
        self.assertEqual(maintenance.affected(servers, ["d"]), ["d"])

    def test_ask_does_not_convert_scheduled_restart(self):
        e = self.e
        self.policy("ask")
        self.s.replace(e.sid, [{"kind": "restart", "at": "03:40", "countdown_min": 10}])
        self.s.aux_tick()
        self.clock.advance(minutes=30)
        self.s.core.tick()
        self.assertIn("restart", e.manager.names())
        self.assertNotIn("autopilot", e.manager.names())
        self.assertIn(e.iid, self.s.pending_update)

    def test_no_scheduled_restart_means_no_automatic_patch(self):
        self.policy("next_restart")
        self.s.aux_tick()
        self.clock.advance(hours=25)
        self.s.aux_tick()
        self.assertNotIn("autopilot", self.e.manager.names())

    def test_mod_restart_obeys_ask_and_empty_policy(self):
        e = self.e
        e.manager.update_info = {"update_available": False}
        self.s.pending_mods[e.sid] = {"mods": ["42"], "since": self.clock.time()}
        for policy in ("ask", "next_restart", "when_empty"):
            self.policy(policy)
            self.s.aux_tick()
            self.assertNotIn("restart", e.manager.names())
        e.manager.rt[e.sid] = dict(players=0, players_checked_at=self.clock.time(), rcon_ok=True)
        self.s.aux_tick()
        self.assertIn("restart", e.manager.names())

    def test_deadline_never_overrides_occupied_stale_unknown_or_failed_rcon(self):
        e = self.e
        self.policy("when_empty")
        self.s.aux_tick()
        self.clock.advance(hours=7)
        for count, ok, age in [(2, True, 0), (0, True, 61), (0, False, 0), (None, True, 0), (0, True, -5)]:
            e.manager.rt[e.sid] = dict(players=count, players_checked_at=self.clock.time() - age, rcon_ok=ok)
            self.s.aux_tick()
            self.assertNotIn("autopilot", e.manager.names())
        e.manager.rt[e.sid] = dict(players=0, players_checked_at=self.clock.time(), rcon_ok=True)
        self.s.aux_tick()
        self.assertIn("autopilot", e.manager.names())

    def test_shared_install_honours_opt_out_and_longest_warning(self):
        e = self.e
        peer = cs.new_server("B", "ScorchedEarth_WP", e.iid)
        peer["auto_update"].update(enabled=False, policy="now", countdown_min=45)
        peer["ports"] = {"game": 7783, "rcon": 27024}
        e.store.update(lambda cfg: cfg["servers"].append(peer))
        e.manager.running.add(peer["id"])
        self.s.aux_tick()
        self.assertNotIn("autopilot", e.manager.names())

        def opt_in(cfg):
            cfg["servers"][1]["auto_update"]["enabled"] = True

        e.store.update(opt_in)
        self.s.aux_tick()
        calls = [c[2] for c in e.manager.calls if c[0] == "autopilot"]
        self.assertEqual([c["countdown_min"] for c in calls], [45])


class ProtectionTests(TestCase):
    def setUp(self):
        self.e = e = Env(with_save=False)
        self.addCleanup(e.cleanup)
        self.m = Manager(e.store, sim=True, data_dir=e.data)
        self.addCleanup(self.m.shutdown)

    def test_restore_cannot_overlap_start_settings_or_install(self):
        m, e = self.m, self.e
        with ThreadPoolExecutor(max_workers=1) as pool, m.restore_guard(e.sid, ["saves"]):
            self.assertTrue(m.is_busy(e.sid))
            for fn in (lambda: m.start(e.sid), lambda: m.update(e.iid),
                       lambda: m.start(e.sid, reason="restore"), lambda: m.restart(e.sid)):
                with self.assertRaises(ManagerError):
                    pool.submit(fn).result(3)
            with self.assertRaises(ManagerError), m.settings_guard(e.sid):
                self.fail("admitted a concurrent INI writer")
            with self.assertRaises(ManagerError), m.restore_guard(e.sid, ["saves"]):
                self.fail("admitted a second restore")
            with self.assertRaises(cs.ConfigError):
                pool.submit(e.server_update, name="changed").result(3)
            e.server_update(name="owner")
        self.assertFalse(m.is_busy(e.sid))
        e.server_update(name="after")
        with m.settings_guard(e.sid), self.assertRaises(ManagerError), m.restore_guard(e.sid, ["config"]):
            self.fail("admitted a restore with an active INI writer")

    def test_leave_running_when_someone_arrives_during_save(self):
        rt = self.m._rt(self.e.sid)
        with patch.object(rt, "is_running", return_value=True), patch.object(
                rt, "rcon", side_effect=["World Saved", "0. Late, 1234"]) as rcon:
            with self.assertRaises(StopRefused):
                rt.graceful_stop(require_empty=True, strict=True)
            self.assertFalse(rt.expected_exit)
            self.assertEqual([c.args[0] for c in rcon.call_args_list], ["SaveWorld", "ListPlayers"])

    def test_rcon_check_requires_positive_evidence(self):
        m, e = self.m, self.e
        with patch.object(m, "rcon", side_effect=["", "unknown", "0. Name, 1234", "No Players Connected \n "]):
            for _ in range(3):
                with self.assertRaises(JobFailed):
                    m._confirm_empty([e.sid])
            m._confirm_empty([e.sid])

    def test_backup_service_missing_is_a_hard_stop(self):
        m, e = self.m, self.e
        with patch("app.services.backups", None), self.assertRaises(JobFailed):
            m._pre_update_backups(Job("update"), e.store.servers(), {}, [e.sid], "test", [], [])
