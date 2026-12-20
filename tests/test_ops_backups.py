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

    def test_verify_read_only_while_running(self):
        sid = self.env.sid
        (self.env.paths.save_dir / "123.arktribe").write_bytes(b"tribe")
        bid = self.run_job(self.svc.create(sid)).result["id"]
        _, path = self.svc.resolve(bid)
        self.env.manager.running.add(sid)
        world = self.env.paths.save_dir / f"{MAP}.ark"
        world.write_bytes(b"newer save")
        before = B.sha256_file(path)
        self.svc.disk_usage = lambda _: self.fail("read-only check should not need free space")
        job = self.run_job(self.svc.verify(bid))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(job.result["parts"], ["config", "saves"])
        self.assertEqual(job.result["profiles"], 1)
        self.assertEqual(job.result["tribes"], 1)
        self.assertEqual(job.result["bytes"], sum(f["size"] for f in B.read_manifest(path)["files"]))
        self.assertEqual(B.sha256_file(path), before)
        self.svc.disk_usage = B.shutil.disk_usage
        self.assertTrue(self.svc.list(sid)["backups"][0]["verified"])
        os.utime(path, (time.time() - 5, time.time() - 5))
        self.assertNotIn("verified", self.svc.list(sid)["backups"][0])
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(world.read_bytes(), b"newer save")
        self.assertFalse(self.env.manager.calls)

    def test_corrupt_content_never_stops_running_server(self):
        sid = self.env.sid
        bid = self.run_job(self.svc.create(sid)).result["id"]
        _, path = self.svc.resolve(bid)
        self.env.manager.running.add(sid)
        with zipfile.ZipFile(path) as z:
            files = {f: z.read(f) for f in z.namelist()}
        world = f"SavedArks/{MAP}/{MAP}.ark"
        files[world] = b"!" * len(files[world])  # valid CRC and size, different SHA-256
        with zipfile.ZipFile(path, "w") as z:
            for name, blob in files.items():
                z.writestr(name, blob)
        for job in (self.run_job(self.svc.verify(bid)), self.run_job(self.svc.restore(bid, stop=True))):
            self.assertEqual(job.state, "failed")
            self.assertEqual(job.error_key, B.K_CHECKSUM)
            self.assertEqual(job.result["params"]["file"], world)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertTrue(self.env.manager.is_running(sid))
        self.assertTrue(self.svc.list(sid)["backups"][0]["invalid"])
        self.assertFalse(self.env.manager.calls)

    def test_restore_disk_reserve_checked_before_stop(self):
        from types import SimpleNamespace
        sid = self.env.sid
        bid = self.run_job(self.svc.create(sid)).result["id"]
        self.env.manager.running.add(sid)
        for free in (0, 12000):
            self.svc.disk_usage = lambda _, n=free: SimpleNamespace(free=n)
            job = self.run_job(self.svc.restore(bid, stop=True))
            self.assertEqual(job.error_key, B.K_DISK)
            self.assertFalse(self.env.manager.calls)
            self.assertFalse(list(self.svc.backup_dir(sid).glob(".restore-*")))

    def test_shared_folder_only_purges_own_archives(self):
        from dataclasses import replace
        sid = self.env.sid
        cfg = replace(self.svc.config_for(sid), keep_last=1, keep_daily=0, keep_weekly=0)
        foreign = B.create_backup(replace(cfg, server_id="other"), label="auto")
        legacy = B.create_backup(replace(cfg, server_id=None), label="auto")
        old = B.create_backup(cfg, label="auto")
        latest = B.create_backup(cfg, label="auto")
        self.assertEqual([b.path for b in B.apply_retention(cfg)], [old])
        self.assertTrue(foreign.exists())
        self.assertTrue(legacy.exists())
        self.assertEqual({b["file"] for b in self.svc.list(sid)["backups"]}, {legacy.name, latest.name})
        for action in (self.svc.resolve, self.svc.delete, self.svc.restore, self.svc.verify):
            with self.assertRaises(U.OpsError):
                action(B.make_bid(sid, foreign))
        self.assertTrue(foreign.exists())
        self.assertEqual(self.run_job(self.svc.verify(B.make_bid(sid, legacy))).state, "done")

    def test_cancel_verify_and_block_conflicting_operations(self):
        from threading import Event
        from unittest.mock import patch
        sid = self.env.sid
        bid = self.run_job(self.svc.create(sid)).result["id"]
        entered, release = Event(), Event()
        original = B.verify_backup

        def slow_check(*args, **kwargs):
            entered.set()
            release.wait(5)
            return original(*args, **kwargs)

        with patch.object(B, "verify_backup", slow_check):
            j = self.svc.verify(bid)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.svc.cleanup(sid), [])
                for action in (self.svc.delete, self.svc.restore, self.svc.verify):
                    with self.assertRaises(U.OpsError) as err:
                        action(bid)
                    self.assertEqual(err.exception.code, "backup_busy")
                self.assertTrue(self.env.jobs.cancel(j.id))
            finally:
                release.set()
            self.assertEqual(self.run_job(j).state, "cancelled")
        self.assertEqual(self.run_job(self.svc.verify(bid)).state, "done")

    def test_corrupt_live_save_preserved_for_manual_recovery(self):
        sid = self.env.sid
        world = self.env.paths.save_dir / f"{MAP}.ark"
        good = world.read_bytes()
        bid = self.run_job(self.svc.create(sid)).result["id"]
        damaged = B.SQLITE_MAGIC + b"broken" * 100
        world.write_bytes(damaged)
        self.assertEqual(self.run_job(self.svc.create(sid)).error_key, B.K_CORRUPT)
        job = self.run_job(self.svc.restore(bid))
        self.assertEqual(job.state, "done", job.error)
        self.assertEqual(world.read_bytes(), good)
        self.assertTrue(job.result["pre_recovery_only"])
        before = job.result["pre_restore_backup"]
        _, archive = self.svc.resolve(before)
        with zipfile.ZipFile(archive) as z:
            self.assertEqual(z.read(f"SavedArks/{MAP}/{MAP}.ark"), damaged)
        self.assertEqual(self.run_job(self.svc.verify(before)).error_key, B.K_RECOVERY_ONLY)
        with self.assertRaises(U.OpsError):
            self.svc.restore(before)
        self.assertEqual(world.read_bytes(), good)

    def test_failed_rollback_never_restarts_partial_world(self):
        from unittest.mock import patch
        sid = self.env.sid
        bid = self.run_job(self.svc.create(sid)).result["id"]
        self.env.manager.running.add(sid)
        real_replace = os.replace

        def fail_rollback(src, dst):
            if ".restore-old-" in str(src):
                raise PermissionError("locked")
            return real_replace(src, dst)

        with patch.object(B.shutil, "move", side_effect=OSError("copy failed")), \
                patch.object(B.os, "replace", fail_rollback), self.assertLogs("app.backups", level="ERROR"):
            j = self.run_job(self.svc.restore(bid, stop=True))
        self.assertEqual(j.error_key, B.K_ROLLBACK)
        self.assertNotIn("start", self.env.manager.names())
        self.assertTrue(list(self.env.paths.save_dir.parent.glob("*.restore-old-*")))
        self.assertTrue(any(b["label"] == "pre-restore" for b in self.svc.list(sid)["backups"]))

    def test_no_backup_folder_inside_live_world(self):
        sid = self.env.sid
        dest = self.env.paths.save_dir / "backups"
        self.env.server_update(backup={"dir": str(dest)})
        self.assertEqual(self.run_job(self.svc.create(sid)).error_key, B.K_OVERLAP)
        self.assertFalse(dest.exists())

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
        _, pre = self.svc.resolve(job.result["pre_restore_backup"])
        self.assertEqual(B.read_manifest(pre)["server_id"], self.env.sid)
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
        from unittest.mock import patch
        self.env.manager.running.update({sid, "peer"})
        with patch.object(self.env.store, "servers", return_value=[{"id": "peer", "cluster_id": cl["id"]}]):
            restore = self.run_job(self.svc.restore(job.result["id"], stop=True, parts=["cluster"]))
            self.assertEqual(restore.error_key, B.K_SHARED_CLUSTER)
            self.assertNotIn("stop", self.env.manager.names())


if __name__ == "__main__":
    unittest.main()
