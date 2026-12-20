"""Maintenance routes with a real simulated process, RCON and local backups.

Only the Steam transport is replaced. This fixture has no external installations.
"""
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import make_sqlite_ark, wait_for  # noqa: E402
from test_backup_sim import TemporaryManagerCase  # noqa: E402

from app import api_servers, backups, operations  # noqa: E402
from app import config_store as cs  # noqa: E402
from app.web import router  # noqa: E402


class MaintenanceSimulation(TemporaryManagerCase):
    def setUp(self):
        super().setUp()
        self.fixture.enter_context(patch.object(operations, "JOBS", self.e.jobs))
        self.peer = cs.new_server("Standby", "Ragnarok_WP", self.e.iid, 28801, 29891)
        self.e.store.update(lambda cfg: cfg["servers"].append(self.peer))
        self.m._sync_runtimes()
        self.peer_sid = self.peer["id"]
        self.standby = self.m.paths(self.peer_sid).save_dir / "Ragnarok_WP.ark"
        make_sqlite_ark(self.standby)
        self.base = {"operation": "autopilot", "installs": [self.e.iid]}
        self.traces = []
        self.updates = []
        self.install = self.fixture.enter_context(patch.object(self.m, "_steam_update", self.simulated_update))
        runtime = self.m._rt(self.sid)
        rcon = runtime.rcon

        def observe(command, *args, **kwargs):
            self.traces.append(command.split(" ", 1)[0])
            return rcon(command, *args, **kwargs)

        self.fixture.enter_context(patch.object(runtime, "rcon", observe))

    def simulated_update(self, job, iid, *, validate, prange):
        self.traces.append("update")
        self.updates.append((iid, validate, self.m.is_running(self.sid),
                             self.m.is_running(self.peer_sid), self.backup_counts()))
        return {"new_buildid": "123456"}

    def backup_counts(self):
        return [len([row for row in self.svc.list(sid)["backups"] if row["label"] == "pre-update"])
                for sid in (self.sid, self.peer_sid)]

    def launch(self, players):
        os.environ["FAKE_ASA_PLAYERS"] = str(players)
        self.done(self.m.start(self.sid, wait_online=True))
        self.m.rcon(self.sid, "ListPlayers")
        self.assertEqual(self.m.runtime(self.sid)["players"], players)
        self.traces.clear()
        return self.m.runtime(self.sid)["pid"]

    def post(self, endpoint, payload):
        path = "/api/maintenance/" + endpoint
        fn, params, _ = router.match("POST", path)
        self.assertIs(fn, getattr(api_servers, "maintenance_" + endpoint))
        return fn(router.Request("POST", path, params=params, json=payload))

    def start_plan(self, preview, *, countdown=0, allow_occupied=False):
        result = self.post("start", dict(self.base, confirm=True, token=preview["token"],
                                         countdown_min=countdown, allow_occupied=allow_occupied))
        return self.e.jobs.get(result["job"]["id"])

    def test_empty_server_saved_standby_backed_up_only_live_restarted(self):
        self.launch(0)
        plan = self.post("preview", self.base)
        self.assertEqual(plan["issues"], [])
        self.assertEqual((plan["running"], plan["players"], plan["unknown"]), (1, 0, 0))
        self.assertEqual(plan["total"], 2)
        self.assertTrue(all(r["backup_required"] for r in plan["groups"][0]["rows"]))
        self.assertGreater(plan["backup_bytes"], 0)
        standby_hash = backups.sha256_file(self.standby)
        job = self.start_plan(plan)
        result = self.done(job)
        self.assertEqual(result["servers_restarted"], [self.sid])
        self.assertEqual(job.groups[0]["state"], "done")
        self.assertEqual(self.updates, [(self.e.iid, False, False, False, [1, 1])])
        self.assertLess(self.traces.index("SaveWorld"), self.traces.index("DoExit"))
        self.assertLess(self.traces.index("DoExit"), self.traces.index("update"))
        self.assertIn("ListPlayers", self.traces[self.traces.index("SaveWorld"):self.traces.index("DoExit")])
        self.assertEqual(self.launches, [self.sid, self.sid])
        self.assertEqual(self.m.runtime(self.sid)["phase"], "online")
        self.assertIn("No Players Connected", self.m.rcon(self.sid, "ListPlayers"))
        self.assertFalse(self.m.is_running(self.peer_sid))
        self.assertEqual(backups.sha256_file(self.standby), standby_hash)
        for sid in (self.sid, self.peer_sid):
            row = self.svc.list(sid)["backups"][0]
            self.assertTrue(row["protected"])
            self.assertFalse(row["hot"])
            archive = self.svc.resolve(row["id"])[1]
            self.assertIn("saves", backups.verify_backup(self.svc.config_for(sid), archive)["parts"])

    def test_occupied_confirmation_and_countdown_abort_keep_same_process(self):
        pid = self.launch(1)
        plan = self.post("preview", self.base)
        self.assertEqual(plan["players"], 1)
        with self.assertRaises(router.ApiError) as raised:
            self.start_plan(plan)
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(raised.exception.key, "error.occupancy_changed")
        job = self.start_plan(plan, countdown=1, allow_occupied=True)
        self.assertTrue(wait_for(lambda: job.step == "job.step.countdown" or job.finished, timeout=12))
        self.assertFalse(job.finished, job.error)
        self.e.jobs.cancel(job.id)
        self.assertTrue(job.wait(15))
        self.assertEqual(job.state, "cancelled", job.error)
        self.assertEqual(job.groups[0]["state"], "cancelled")
        self.assertEqual(self.m.runtime(self.sid)["pid"], pid)
        self.assertNotIn("SaveWorld", self.traces)
        self.assertNotIn("DoExit", self.traces)
        self.assertFalse(self.updates)
        self.assertEqual(self.backup_counts(), [0, 0])

    def test_cancellation_after_shutdown_recovers_original_process_under_reservation(self):
        self.launch(0)
        plan = self.post("preview", self.base)
        backup = self.svc.create_sync
        restart = self.m._restart_servers
        held = []

        def cancel_after_first(*args, **kwargs):
            result = backup(*args, **kwargs)
            for row in self.e.jobs.list(active_only=True):
                if row["kind"] == "autopilot":
                    self.e.jobs.cancel(row["id"])
            return result

        def inspect(job, *args, **kwargs):
            held.append(self.m._install_busy.get(self.e.iid) is job)
            return restart(job, *args, **kwargs)

        with patch.object(self.svc, "create_sync", cancel_after_first), \
                patch.object(self.m, "_restart_servers", inspect):
            job = self.start_plan(plan)
            self.assertTrue(job.wait(55))
        self.assertEqual(job.state, "cancelled", job.error)
        self.assertFalse(self.updates)
        self.assertEqual(self.launches, [self.sid, self.sid])
        self.assertEqual(self.m.runtime(self.sid)["phase"], "online")
        self.assertFalse(self.m.is_running(self.peer_sid))
        self.assertEqual(held, [True])
        self.assertFalse(self.m.is_busy(self.sid))

    def test_standby_with_only_orphan_files_blocks_preview(self):
        self.standby.rename(self.standby.with_name("orphan.ark"))
        preview = self.post("preview", self.base)
        self.assertIn("backup", preview["issues"])
        self.assertFalse(self.launches)
        self.assertFalse(self.updates)

    def test_cancel_before_worker_entry_leaves_no_queued_groups(self):
        plan = self.post("preview", self.base)
        original_run = self.e.jobs.run

        def cancel_before_dispatch(job, fn):
            self.assertTrue(self.e.jobs.cancel(job.id))
            return original_run(job, fn, sync=True)

        with patch.object(self.e.jobs, "run", cancel_before_dispatch):
            job = self.start_plan(plan)
        self.assertEqual(job.state, "cancelled")
        self.assertIn(job.groups[0]["state"], ("skipped", "cancelled"))
        self.assertFalse(self.updates)
        self.assertFalse(self.m.is_busy(self.sid))

    def test_standby_disappears_during_save_aborts_before_stop(self):
        pid = self.launch(0)
        plan = self.post("preview", self.base)
        save = self.m.save_world

        def move_standby(*args, **kwargs):
            result = save(*args, **kwargs)
            self.standby.parent.rename(self.standby.parent.with_name("moved_aside"))
            return result

        with patch.object(self.m, "save_world", move_standby):
            job = self.start_plan(plan)
            self.assertTrue(job.wait(45))
        self.assertEqual(job.state, "failed", job.error)
        self.assertEqual(job.error_key, "error.maintenance_changed")
        self.assertEqual(self.m.runtime(self.sid)["pid"], pid)
        self.assertIn("SaveWorld", self.traces)
        self.assertNotIn("DoExit", self.traces)
        self.assertFalse(self.updates)
        self.assertFalse(self.m.is_busy(self.sid))

    def test_standby_disappears_after_stop_recovers_running_server(self):
        self.launch(0)
        plan = self.post("preview", self.base)
        backup = self.m._pre_update_backups

        def move_standby(*args, **kwargs):
            self.assertFalse(self.m.is_running(self.sid))
            self.standby.parent.rename(self.standby.parent.with_name("moved_aside"))
            return backup(*args, **kwargs)

        with patch.object(self.m, "_pre_update_backups", move_standby):
            job = self.start_plan(plan)
            self.assertTrue(job.wait(55))
        self.assertEqual(job.state, "failed", job.error)
        self.assertEqual(job.error_key, "error.update_backup_failed")
        self.assertIn("DoExit", self.traces)
        self.assertFalse(self.updates)
        self.assertEqual(self.launches, [self.sid, self.sid])
        self.assertEqual(self.m.runtime(self.sid)["phase"], "online")
        self.assertFalse(self.m.is_running(self.peer_sid))
        self.assertFalse(self.m.is_busy(self.sid))

