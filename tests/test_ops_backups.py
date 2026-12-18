import json
import os
import sys
import time
import unittest
import zipfile
from collections import namedtuple
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import MAP, Env, make_sqlite_ark, wait_for  # noqa: E402

from app import backups as B  # noqa: E402
from app import opsutil as U  # noqa: E402


class BackupServiceTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.svc = B.BackupService(self.env.manager, self.env.store, data_dir=self.env.data, jobs=self.env.jobs,
                                   bus=self.env.bus, min_free_bytes=0, settle_s=0.2, save_timeout_s=5)

    def tearDown(self):
        self.env.cleanup()

    def run_job(self, job, timeout=20):
        self.assertTrue(job.wait(timeout))
        return job

    def test_cold_backup_list_and_secrets(self):
        cfg_hook = {"id": "w_1", "url": "https://discord.com/api/" "webhooks/123456789012345678/" + "T" * 68}

        def fn(c):
            c["notifications"]["discord"] = [dict(cfg_hook, name="D", enabled=True, events=[], servers=[])]
        self.env.store.update(fn)
        job = self.run_job(self.svc.create(self.env.sid, label="manual"))
        self.assertEqual(job.state, "done", job.error)
        lst = self.svc.list(self.env.sid)
        self.assertEqual(len(lst["backups"]), 1)
        b = lst["backups"][0]
        self.assertTrue(b["protected"])
        self.assertEqual(b["label"], "manual")
        self.assertTrue(b["id"].startswith(self.env.sid + "~"))
        sid, path = self.svc.resolve(b["id"])
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            snap = z.read("Manager/server.json").decode()
        self.assertIn(f"SavedArks/{MAP}/{MAP}.ark", names)
        self.assertFalse(any("14.12.2026" in n for n in names))           # server's own snapshots excluded
        self.assertNotIn("TTTTTTTT", snap)                                 # webhook never in archives
        self.assertNotIn("admin_password", snap)
        self.assertTrue(any(e["data"].get("key") == B.T_DONE for e in self.env.types("toast")))

    def test_hot_backup_uses_rcon_saveworld(self):
        self.env.manager.running.add(self.env.sid)
        ark = self.env.paths.save_dir / f"{MAP}.ark"

        def rcon(sid, cmd):
            if cmd == "SaveWorld":
                make_sqlite_ark(ark, rows=12)
                os.utime(ark, ns=(time.time_ns() + 10 ** 9, time.time_ns() + 10 ** 9))
                return "World Saved"
            return ""
        self.env.manager.rcon_fn = rcon
        job = self.run_job(self.svc.create(self.env.sid))
        self.assertEqual(job.state, "done", job.error)
        self.assertTrue(job.result["hot"])
        self.assertTrue(job.result["save_confirmed"])
        self.assertIn(("rcon", self.env.sid, {"command": "SaveWorld"}), self.env.manager.calls)

    def test_bid_validation(self):
        for bad in ("../../etc", f"{self.env.sid}~../../x", "x~ASA_TheIsland_WP_20260101-000000_auto", "",
                    f"{self.env.sid}~ASA_TheIsland_WP_20260101-000000_auto"):
            with self.assertRaises(U.OpsError):
                self.svc.resolve(bad)

    def test_no_save_is_explained(self):
        for p in self.env.paths.save_dir.iterdir():
            p.unlink()
        job = self.run_job(self.svc.create(self.env.sid))
        self.assertEqual(job.state, "failed")
        self.assertEqual(job.error_key, B.K_NO_SAVE)

    def test_disk_space_error_key(self):
        Usage = namedtuple("Usage", "total used free")
        self.svc.disk_usage = lambda p: Usage(10, 10, 100)
        job = self.run_job(self.svc.create(self.env.sid))
        self.assertEqual(job.state, "failed")
        self.assertEqual(job.error_key, B.K_DISK)

    def test_retention_after_backup(self):
        self.env.server_update(backup={"keep_last": 2, "keep_daily": 0, "keep_weekly": 0})
        import datetime as dt

        class Clock(B.RealClock):
            t = dt.datetime(2026, 12, 1, 3, 0)

            def now(self):
                Clock.t += dt.timedelta(minutes=10)
                return Clock.t
        self.svc.clock = Clock()
        for _ in range(4):
            self.assertEqual(self.run_job(self.svc.create(self.env.sid, label="auto")).state, "done")
        self.assertEqual(len(self.svc.list(self.env.sid)["backups"]), 2)

    def test_restore_running_requires_stop_flag(self):
        bid = self.run_job(self.svc.create(self.env.sid)).result["id"]
        self.env.manager.running.add(self.env.sid)
        with self.assertRaises(U.OpsError) as cm:
            self.svc.restore(bid)
        self.assertEqual(cm.exception.code, "server_running")

    def test_restore_stops_restores_and_restarts(self):
        ark = self.env.paths.save_dir / f"{MAP}.ark"
        orig = ark.read_bytes()
        bid = self.run_job(self.svc.create(self.env.sid)).result["id"]
        make_sqlite_ark(ark, rows=3)
        self.env.manager.running.add(self.env.sid)
        time.sleep(1.1)                                    # different archive timestamp for pre-restore
        job = self.run_job(self.svc.restore(bid, stop=True, countdown_min=2))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(ark.read_bytes(), orig)
        names = self.env.manager.names()
        self.assertIn("stop", names)
        self.assertIn("start", names)
        stop = [c for c in self.env.manager.calls if c[0] == "stop"][0]
        self.assertEqual(stop[2]["countdown_min"], 2)
        self.assertFalse(stop[2]["backup"])
        self.assertTrue(job.result["pre_restore_backup"].startswith(self.env.sid + "~"))
        self.assertTrue((self.env.paths.save_dir / f"{MAP}_14.12.2026_22.00.00.ark").exists())  # kept

    def test_restore_wrong_map_refused(self):
        bid = self.run_job(self.svc.create(self.env.sid)).result["id"]
        sid, path = self.svc.resolve(bid)
        data = {}
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                data[n] = z.read(n)
        m = json.loads(data["manifest.json"])
        m["map"] = "Ragnarok_WP"
        data["manifest.json"] = json.dumps(m).encode()
        with zipfile.ZipFile(path, "w") as z:
            for n, b in data.items():
                z.writestr(n, b)
        with self.assertRaises(U.OpsError) as cm:
            self.svc.restore(bid)
        self.assertEqual(cm.exception.code, "wrong_map")

    def test_delete(self):
        bid = self.run_job(self.svc.create(self.env.sid)).result["id"]
        self.svc.delete(bid)
        self.assertEqual(self.svc.list(self.env.sid)["backups"], [])

    def test_on_stop_hook_and_restart_reasons(self):
        self.svc.start()
        self.env.manager.fire("stopped", self.env.sid, {"reason": "restart"})
        self.assertFalse(self.svc.busy(self.env.sid))
        self.env.manager.fire("stopped", self.env.sid, {"reason": "user"})
        self.assertTrue(wait_for(lambda: len(self.svc.list(self.env.sid)["backups"]) == 1))
        self.assertEqual(self.svc.list(self.env.sid)["backups"][0]["label"], "on-stop")
        self.svc.stop()

    def test_interval_tick(self):
        self.env.server_update(backup={"every_min": 60})
        self.env.manager.running.add(self.env.sid)
        t = [1_000_000.0]
        self.svc.clock = type("C", (B.RealClock,), {"time": lambda s: t[0],
                                                    "sleep": lambda s, d: t.__setitem__(0, t[0] + d)})()
        self.assertEqual(self.svc.tick(), [])               # first tick: baseline
        t[0] += 59 * 60
        self.assertEqual(self.svc.tick(), [])
        t[0] += 2 * 60
        started = self.svc.tick()
        self.assertEqual(len(started), 1)
        self.assertTrue(wait_for(lambda: not self.svc.busy(self.env.sid)))

    def test_missing_cluster_does_not_select_shared_parent(self):
        from app import config_store as cs
        cl = cs.new_cluster("C", str(self.env.tmp))
        other = Path(cl["dir"]) / "other"
        other.mkdir(parents=True)
        (other / "player").write_bytes(b"other")

        def assign(c):
            c["clusters"].append(cl)
            cs.find(c, "servers", self.env.sid)["cluster_id"] = cl["id"]

        self.env.store.update(assign)
        cfg = self.svc.config_for(self.env.sid)
        self.assertEqual(cfg.cluster_dir, Path(cl["dir"]) / cl["cluster_id"])
        job = self.run_job(self.svc.create(self.env.sid))
        _, archive = self.svc.resolve(job.result["id"])
        with zipfile.ZipFile(archive) as z:
            self.assertFalse(any(name.startswith("Cluster/") for name in z.namelist()))

    def test_cluster_dir_included(self):
        cl_dir = self.env.tmp / "clusters"
        from app import config_store as cs
        cl = cs.new_cluster("C", str(self.env.tmp))
        (Path(cl["dir"]) / cl["cluster_id"]).mkdir(parents=True)
        (Path(cl["dir"]) / cl["cluster_id"] / "0002abc").write_bytes(b"obelisk")

        def fn(c):
            c["clusters"].append(cl)
            cs.find(c, "servers", self.env.sid)["cluster_id"] = cl["id"]
        self.env.store.update(fn)
        job = self.run_job(self.svc.create(self.env.sid))
        sid, path = self.svc.resolve(job.result["id"])
        with zipfile.ZipFile(path) as z:
            self.assertIn("Cluster/0002abc", z.namelist())
        self.assertTrue(cl_dir.exists())


if __name__ == "__main__":
    unittest.main()
