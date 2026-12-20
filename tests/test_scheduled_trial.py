"""Scheduled restore rehearsals with a controllable scheduler clock and disposable game data."""
import datetime as dt
import json
import os
import sys
import threading
import time
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import MAP, Env  # noqa: E402
from test_ops_scheduler import Clock  # noqa: E402

from app import backup_trial as trial, backups, config_store as cs, events, jobs, manager, services  # noqa: E402
from app import opsutil as U  # noqa: E402
from app import scheduler  # noqa: E402


class ScheduledTrial(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        e = self.e = Env()
        stack.callback(e.cleanup)
        self.sid = e.sid
        self.clock = Clock()
        self.b = backups.BackupService(e.manager, e.store, data_dir=e.data, jobs=e.jobs, bus=e.bus,
                                       min_free_bytes=0, clock=self.clock)
        stack.enter_context(patch.multiple(services, backups=self.b, sim=True))
        stack.enter_context(patch.object(trial, "_STABLE_S", 0.1))
        stack.enter_context(patch.dict(os.environ, FAKE_ASA_STARTUP_S="0.2", FAKE_ASA_PLAYERS="0",
                                       FAKE_ASA_CRASH_AFTER="", FAKE_ASA_HANG_AFTER=""))
        self.toast = stack.enter_context(patch.object(events, "toast"))
        self.scheduler = self.load()
        self.interval = {"id": "copy", "kind": "trial", "every_min": 360}
        self.e.server_update(server_password="trial-source-secret")
        stack.callback(self.finish_jobs)

    def finish_jobs(self):
        for row in self.e.jobs.list(active_only=True):
            self.e.jobs.cancel(row["id"])
            self.assertTrue(self.e.jobs.get(row["id"]).wait(15))

    def load(self):
        return scheduler.SchedulerService(self.e.manager, self.e.store, data_dir=self.e.data,
                                          clock=self.clock, bus=self.e.bus, backups=self.b)

    def save(self, label="scheduled"):
        self.clock.advance(seconds=1)
        result = self.b.create_sync(self.sid, label=label, hot=False)
        return self.b.resolve(result["id"])[1]

    def finish(self, job, state="done", error=None):
        self.assertTrue(job.wait(15))
        self.assertEqual((job.state, job.error_key), (state, error), job.error)
        self.assertEqual(job.kind, "scheduled_trial")
        self.assertEqual(job.server_id, self.sid)
        self.assertFalse(list(self.e.data.glob("trial-*")))
        self.assertFalse(self.e.manager.calls)
        public = json.dumps(job.to_dict())
        for private in ("trial-source-secret", self.e.tmp.name, ".zip"):
            self.assertNotIn(private, public)
        return job.result

    def test_api_and_config_accept_daily_and_reject_short_intervals(self):
        for minutes in (1, 359, 10081):
            item = dict(self.interval, every_min=minutes)
            with self.assertRaises(U.OpsError) as error:
                self.scheduler.replace(self.sid, [item])
            self.assertEqual(error.exception.params["errors"][0]["key"], "schedule.error.trial_interval")
            with self.assertRaises(cs.ConfigError):
                self.e.server_update(schedules=[item])
        self.assertFalse(self.e.store.server(self.sid)["schedules"])
        daily = {"id": "night", "kind": "trial", "at": "04:10", "days": [self.clock.now().weekday()]}
        self.scheduler.replace(self.sid, [daily, dict(self.interval, every_min=10080, enabled=False)])
        current = self.load().next_runs(self.sid)
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["kind"], "trial")
        self.assertEqual(current[0]["at"], current[0]["fire_at"])
        self.assertEqual(dt.datetime.fromtimestamp(current[0]["at"]).hour, 4)

    def test_sleep_past_grace_never_replays_scheduled_copy(self):
        self.scheduler.replace(self.sid, [self.interval])
        self.clock.advance(hours=7)
        reopened = self.load()
        self.assertEqual(reopened.core.tick(), [(self.sid + ":copy", "missed")])
        self.assertEqual(reopened.core.tick(), [])
        self.assertFalse(self.e.jobs.list())
        self.assertEqual(reopened.next_for(self.sid)["at"], self.clock.time() + 5 * 3600)

    def test_real_scheduled_copy_uses_newest_eligible_world_without_touching_live_data(self):
        self.save()
        chosen = self.save()
        stamp = self.clock.time()
        self.save("pre-restore")
        invalid = self.save()
        self.b.list(self.sid)
        self.b._remember_check(self.b._archive_key(invalid), False)
        self.clock.advance(seconds=1)
        foreign = replace(self.b.config_for(self.sid), server_id="foreign")
        backups.create_backup(foreign, clock=self.clock, label="manual")
        self.assertEqual(trial.latest(self.b, self.sid)[1], chosen)
        current = self.e.paths.save_dir / (MAP + ".ark")
        current.write_bytes(b"live data after backup")
        archive = chosen.read_bytes()
        self.e.manager.running.add(self.sid)
        self.scheduler.replace(self.sid, [self.interval])
        self.clock.advance(hours=6)
        runs = self.scheduler.core.tick()
        self.assertEqual(len(runs), 1)
        row, = self.e.jobs.list()
        self.assertIn(row["id"], runs[0][1])
        result = self.finish(self.e.jobs.get(row["id"]))
        self.assertTrue(result["ready"] and result["sim"])
        self.assertEqual(result["backup_ts"], stamp)
        self.assertEqual(current.read_bytes(), b"live data after backup")
        self.assertEqual(chosen.read_bytes(), archive)
        self.assertTrue(self.e.manager.is_running(self.sid))
        self.assertEqual(self.toast.call_args.args[1], "trial.schedule_ok")

    def test_no_backup_reports_failure_without_copy_or_launch(self):
        self.save("pre-restore")
        with patch.object(trial, "_run_process") as launch:
            self.finish(trial.scheduled(self.b, self.sid), "failed", "trial.error.missing")
            launch.assert_not_called()
        self.assertEqual(self.toast.call_args.args[1], "trial.error.missing")

    def test_busy_or_parallel_trial_defers_then_retries_on_same_schedule(self):
        self.scheduler.replace(self.sid, [self.interval])
        self.clock.advance(hours=6)
        self.e.manager.busy.add(self.sid)
        expected = [(self.sid + ":copy", "deferred")]
        self.assertEqual(self.scheduler.core.tick(), expected)
        self.e.manager.busy.clear()
        self.clock.advance(minutes=1)
        proceed = threading.Event()
        concurrent = trial.submit(self.e.jobs, "other", "backup_trial", lambda _: proceed.wait(10))
        try:
            self.assertEqual(self.scheduler.core.tick(), expected)
        finally:
            proceed.set()
            self.assertTrue(concurrent.wait(10))
        self.clock.advance(minutes=1)
        outcome = self.scheduler.core.tick()
        row, = (job for job in self.e.jobs.list() if job["kind"] == "scheduled_trial")
        self.assertIn(row["id"], outcome[0][1])
        self.finish(self.e.jobs.get(row["id"]), "failed", "trial.error.missing")
        self.assertEqual(self.scheduler.core.tick(), [])

    def test_empty_rule_skips_players_and_unconfirmed_occupancy(self):
        self.scheduler.replace(self.sid, [dict(self.interval, only_if_empty=True)])
        self.e.manager.running.add(self.sid)
        for count, age, ok in ((3, 0, True), (0, 61, True), (0, 0, False)):
            self.clock.advance(hours=6)
            self.e.manager.rt[self.sid] = {"players": count, "players_checked_at": self.clock.time() - age,
                                           "rcon_ok": ok}
            self.assertEqual(len(self.scheduler.core.tick()), 1)
            self.assertFalse(self.e.jobs.list())

    def test_player_joins_during_copy_blocks_launch(self):
        self.save()
        self.e.manager.running.add(self.sid)
        self.e.manager.rt[self.sid] = {"players": 0, "players_checked_at": time.time(), "rcon_ok": True}
        world = trial._world
        self.e.manager._confirm_empty = manager.Manager._confirm_empty.__get__(self.e.manager)

        def player_joins(*args):
            world(*args)
            # The cached count still says zero. A fresh query is essential here.
            rcon.return_value = "0. BackupTester, 0002abcdef0123456789abcdef012345"

        with patch.object(trial, "_world", player_joins), patch.object(trial, "_run_process", return_value=0) as launch, \
                patch.object(self.e.manager, "rcon", return_value="No Players Connected") as rcon:
            self.finish(trial.scheduled(self.b, self.sid, only_empty=True), "failed", "trial.error.occupied")
            self.assertEqual(rcon.call_args.args, (self.sid, "ListPlayers"))
            launch.assert_not_called()

    def test_mod_drift_after_start_cannot_report_success(self):
        self.save()

        def change(*args, **kwargs):
            self.e.server_update(mods=[{"id": "12345", "enabled": True}])
            return 1

        with patch.object(trial, "_run_process", change):
            self.finish(trial.scheduled(self.b, self.sid), "failed", "trial.error.changed")

    def test_unattended_memory_headroom_required_even_with_no_live_server(self):
        chosen = self.save()
        for available in (None, 8192, 9215):
            plan = {"ram_mb": 8192, "available_mb": available}
            with patch.object(trial, "_prepare", return_value=(plan, None, [], [], [])), \
                    patch.object(trial, "_run_process") as launch, self.assertRaises(jobs.JobFailed) as err:
                trial._execute(jobs.Job("scheduled_trial"), self.b, self.sid, chosen, False, unattended=True)
            self.assertEqual(err.exception.key, "trial.error.memory")
            launch.assert_not_called()

    def test_cancellation_after_verification_cleans_up_without_launch(self):
        self.save()
        world = trial._world

        def cancel(*args):
            world(*args)
            self.e.jobs.cancel(self.e.jobs.list(active_only=True)[0]["id"])

        with patch.object(trial, "_world", cancel), patch.object(trial, "_run_process") as launch:
            self.finish(trial.scheduled(self.b, self.sid), "cancelled")
            launch.assert_not_called()
        self.toast.assert_not_called()

