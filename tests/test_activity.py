"""Job receipts never persist commands, names, credentials or arbitrary text."""
import json
import tempfile
import unittest
from unittest.mock import patch

from app import activity, jobs


class ActivityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.history = activity.History(self.root, True)
        self.registry = jobs.JobRegistry()
        self.registry.history = self.history

    def test_receipt_allows_only_operational_fields(self):
        marker = "PrivateMarker"
        job = self.registry.create("scheduled_trial", server_id="srv_01")
        job.message = job.step = marker
        job.step_params = {"password": marker}
        self.registry.run(job, lambda j: {"ready": True, "seconds": 20, "backup_ts": 120,
                                         "file": marker, "new_buildid": marker, "params": marker}, sync=True)
        self.history.record(jobs.Job("rcon"))
        self.assertNotIn(marker, self.history.path.read_text("utf8"))
        self.assertFalse(activity.History(self.root, False).snapshot()["items"])
        item, = activity.History(self.root, True).snapshot()["items"]
        self.assertEqual(item["state"], "done")
        self.assertEqual(item["server_id"], "srv_01")
        self.assertEqual(item["result"]["backup_ts"], 120)
        self.assertIsNone(item["step"])

    def test_failure_retains_only_safe_hint(self):
        def fail(_):
            raise jobs.JobFailed("PrivateMarker", "trial.error.occupied", name="PrivateMarker")
        self.registry.run(self.registry.create("scheduled_trial"), fail, sync=True)
        self.assertNotIn("PrivateMarker", self.history.path.read_text("utf8"))
        self.assertEqual(self.history.snapshot()["items"][0]["error_key"], "trial.error.occupied")

    def test_damaged_entry_and_interruption(self):
        job = jobs.Job("autopilot")
        job.state = "running"
        job.groups = [{"state": s, "servers": ["srv_01"]} for s in ("done", "running", "queued")]
        self.history.record(job)
        data = self.history.snapshot()["items"]
        self.history.path.write_text(json.dumps([None, {}, dict(data[0], kind=[]), *data]), "utf8")
        item, = activity.History(self.root, True).snapshot()["items"]
        self.assertEqual(item["state"], "interrupted")
        self.assertEqual([g["state"] for g in item["groups"]], ["done", "interrupted", "interrupted"])

    def test_history_survives_write_error_and_trims_large_fleets(self):
        job = jobs.Job("validate")
        job.state = "done"
        with patch.object(activity.util, "atomic_write_json", side_effect=OSError), self.assertLogs("app.activity"):
            self.history.record(job)
        self.assertTrue(self.history.snapshot()["unsaved"])
        with patch.object(activity, "MAX_BYTES", 2400):
            for _ in range(8):
                self.registry.run(self.registry.create("install"), lambda j: {}, sync=True)
            self.assertLessEqual(self.history.path.stat().st_size, activity.MAX_BYTES)
            rows = activity.History(self.root, True).snapshot()["items"]
            self.assertTrue(0 < len(rows) < 8)
            self.assertFalse(self.history.snapshot()["unsaved"])
