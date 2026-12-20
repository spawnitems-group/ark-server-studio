import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ops_fakes import Env

from app import config_store as cs
from app import operations as ops
from app import services
from app.backups import BackupService
from app.jobs import JobFailed
from app.manager import Manager
from app.web.router import ApiError


class Plans(unittest.TestCase):
    def setUp(self):
        self.e = e = Env(with_save=True)
        self.addCleanup(e.cleanup)
        self.m = Manager(e.store, sim=True, data_dir=e.data)
        self.addCleanup(self.m.shutdown)
        self.b = BackupService(self.m, e.store, data_dir=e.data, jobs=e.jobs, bus=e.bus, min_free_bytes=0)
        self.addCleanup(setattr, services, "backups", services.backups)
        services.backups = self.b
        self.request = {"operation": "autopilot", "installs": [e.iid], "confirm": True}
        self.e.server_update(server_password="world-secret")

    def plan(self):
        plan = ops.preview(self.m, self.request["installs"], self.request["operation"])
        self.request["token"] = plan["token"]
        return plan

    def add_group(self):
        install = cs.new_install(str(self.e.tmp / "second"))
        other = cs.new_server("B", "ScorchedEarth_WP", install["id"], 7779, 27021)

        def add(cfg):
            cfg["installs"].append(install)
            cfg["servers"].append(other)

        self.e.store.update(add)
        self.request["installs"].append(install["id"])
        return other

    def test_preview_has_budget_but_no_private_data(self):
        plan = self.plan()
        self.assertEqual(plan["issues"], [])
        self.assertGreater(plan["backup_bytes"], 0)
        self.assertNotIn("world-secret", json.dumps(plan))
        self.assertNotIn(str(self.e.tmp), str(plan))
        self.assertFalse(list(self.e.data.glob("backups/*")))

    def test_preview_rejects_missing_backup_space_and_service_before_stop(self):
        self.b.disk_usage = lambda p: SimpleNamespace(free=0)
        self.assertIn("disk", self.plan()["issues"])
        with self.assertRaises(ApiError):
            ops.start(self.m, self.request)
        services.backups = None
        self.assertIn("backup", self.plan()["issues"])

    def test_profile_changed_after_confirmation(self):
        self.plan()
        self.e.server_update(name="Changed")
        with self.assertRaises(ApiError):
            ops.start(self.m, self.request)

    def test_unprotected_map_requires_a_separate_acknowledgement(self):
        self.e.server_update(backup={"before_update": False})
        self.assertIn("unprotected", self.plan()["warnings"])
        with self.assertRaises(ApiError):
            ops.start(self.m, dict(self.request, allow_occupied=True))
        with patch.object(self.m, "_orchestrate", return_value={"new_buildid": "123"}):
            job = ops.start(self.m, dict(self.request, allow_unprotected=True))
            self.assertTrue(job.wait(5))
            self.assertEqual(job.state, "done")

    def test_unknown_occupancy_requires_explicit_acknowledgement(self):
        with patch.object(self.m, "is_running", return_value=True), patch.object(
                self.m, "runtime", return_value={"state": "running", "players": 0}):
            plan = self.plan()
            self.assertEqual(plan["unknown"], 1)
            with self.assertRaises(ApiError):
                ops.start(self.m, self.request)

    def test_new_player_invalidates_confirmation(self):
        rt = {"state": "running", "players": 0, "rcon_ok": True, "players_checked_at": time.time()}
        with patch.object(self.m, "is_running", return_value=True), patch.object(self.m, "runtime", return_value=rt):
            self.assertFalse(self.plan()["unknown"])
            rt["players"] = 1
            with self.assertRaises(ApiError):
                ops.start(self.m, self.request)

    def test_group_failure_skips_remaining_installs(self):
        self.add_group()
        self.assertEqual(len(self.plan()["groups"]), 2)
        with patch.object(self.m, "_orchestrate", side_effect=JobFailed("simulated", "error.test")) as run:
            job = ops.start(self.m, self.request)
            self.assertTrue(job.wait(5))
            self.assertEqual(job.state, "failed")
            self.assertEqual(run.call_count, 1)
            self.assertEqual([g["state"] for g in job.groups], ["failed", "skipped"])

    def test_next_group_changed_during_first_update(self):
        second = self.add_group()
        self.plan()

        def apply(segment, ids, **kwargs):
            self.e.store.update(lambda cfg: cs.find(cfg, "servers", second["id"]).update(name="changed"))
            return {"new_buildid": "123"}

        with patch.object(self.m, "_orchestrate", side_effect=apply) as run:
            job = ops.start(self.m, self.request)
            self.assertTrue(job.wait(5))
            self.assertEqual(job.state, "failed")
            self.assertEqual(job.error_key, "error.maintenance_changed")
            self.assertEqual(run.call_count, 1)

    def test_reviewed_change_runs_with_real_claim_and_backups(self):
        self.plan()
        with patch.object(self.m, "_steam_update", return_value={"new_buildid": "123"}):
            job = ops.start(self.m, self.request)
            self.assertTrue(job.wait(25))
            self.assertEqual(job.state, "done", job.error)
            self.assertEqual(job.groups[0]["state"], "done")
            self.assertEqual(self.b.list(self.e.sid)["backups"][0]["label"], "pre-update")
            self.assertNotIn("stopping", job.phases)
            self.assertIn("backup", job.phases)
            self.assertFalse(self.m.is_busy(self.e.sid))
