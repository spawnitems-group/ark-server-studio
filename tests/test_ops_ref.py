"""Reference behaviour tests (ported from audit/test_ref_ops.py) for the OPS modules' core parts:
app.backups (create/restore/retention), app.scheduler (Scheduler, countdown, graceful stop),
app.watchdog (WatchdogCore, probes, PlayerTracker), app.discord (WebhookClient, payloads)."""
import datetime as dt
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from collections import namedtuple
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import backups as rb    # noqa: E402
from app import discord as rd    # noqa: E402
from app import scheduler as rs  # noqa: E402
from app import watchdog as rw   # noqa: E402

MAP = "TheIsland_WP"


class FakeClock:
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


class Mono:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# =============================================================================== backup
def make_sqlite_ark(p: Path, rows=10):
    if p.exists():
        p.unlink()
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE game (key BLOB PRIMARY KEY, value BLOB)")
    con.executemany("INSERT INTO game VALUES (?,?)", [(os.urandom(16), os.urandom(64)) for _ in range(rows)])
    con.commit()
    con.close()


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "server"
        self.cfg = rb.BackupConfig(server_root=self.root, map_id=MAP, backup_dir=self.tmp / "backups",
                                   cluster_dir=self.tmp / "cluster", min_free_bytes=0, settle_s=2,
                                   save_timeout_s=30, manager_files=[self.tmp / "config.json"])
        sd = self.cfg.save_dir
        sd.mkdir(parents=True)
        make_sqlite_ark(sd / f"{MAP}.ark")
        (sd / "0002abcdef0123456789abcdef012345.arkprofile").write_bytes(b"P" * 100)
        (sd / "1234567.arktribe").write_bytes(b"T" * 50)
        (sd / f"{MAP}_14.12.2026_22.00.00.ark").write_bytes(b"old snapshot")   # server's own
        (sd / f"{MAP}_AntiCorruptionBackup.bak").write_bytes(b"bak")
        (sd / "x.arkprofile.profilebak").write_bytes(b"pb")
        self.cfg.config_dir.mkdir(parents=True)
        (self.cfg.config_dir / "GameUserSettings.ini").write_text("[ServerSettings]\nRCONEnabled=True\n")
        (self.cfg.config_dir / "Game.ini").write_text("[/script/shootergame.shootergamemode]\n")
        (self.tmp / "cluster" / "mycluster").mkdir(parents=True)
        (self.tmp / "cluster" / "mycluster" / "0002abcdef").write_bytes(b"obelisk")
        (self.tmp / "config.json").write_text('{"map": "TheIsland_WP"}')
        self.clock = FakeClock()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_retention_reports_only_successful_deletions(self):
        from unittest.mock import patch
        self.cfg.keep_last = self.cfg.keep_daily = self.cfg.keep_weekly = 0
        first = rb.create_backup(self.cfg, clock=self.clock)
        rb.create_backup(self.cfg, clock=self.clock)
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertEqual(rb.apply_retention(self.cfg), [])
        self.assertTrue(first.exists())
        self.assertEqual([b.path for b in rb.apply_retention(self.cfg)], [first])

    def test_sqlite_uri_special_characters(self):
        path = self.tmp / "Spiel #1 %20.ark"
        make_sqlite_ark(path)
        self.assertEqual(rb.verify_ark_copy(path), "sqlite-ok")

    def test_restore_incomplete_or_unlisted(self):
        archive = rb.create_backup(self.cfg)
        with zipfile.ZipFile(archive) as z:
            files = {name: z.read(name) for name in z.namelist()}
        world = self.cfg.save_dir / f"{MAP}.ark"
        world.write_bytes(b"live")
        for missing in (True, False):
            bad = self.tmp / "bad.zip"
            with zipfile.ZipFile(bad, "w") as z:
                for name, blob in files.items():
                    if not (missing and name.endswith(".ark")):
                        z.writestr(name, blob)
                if not missing:
                    z.writestr(f"SavedArks/{MAP}/extra.ark", b"extra")
            with self.assertRaises(rb.BackupError):
                rb.restore_backup(self.cfg, bad, lambda: False)
            self.assertEqual(world.read_bytes(), b"live")

    def test_restore_failure_rolls_back_all_parts(self):
        from unittest.mock import patch
        archive = rb.create_backup(self.cfg)
        world = self.cfg.save_dir / f"{MAP}.ark"
        ini = self.cfg.config_dir / "Game.ini"
        cluster = self.cfg.cluster_dir / "mycluster" / "0002abcdef"
        for path in (world, ini, cluster):
            path.write_bytes(b"live")
        move = shutil.move

        def fail_cluster(src, dst):
            if Path(dst) == self.cfg.cluster_dir:
                Path(dst).mkdir()
                raise OSError("copy failed")
            return move(src, dst)

        with patch.object(shutil, "move", fail_cluster), self.assertRaisesRegex(OSError, "copy failed"):
            rb.restore_backup(self.cfg, archive, lambda: False)
        for path in (world, ini, cluster):
            self.assertEqual(path.read_bytes(), b"live")

    def fake_rcon(self):
        ark = self.cfg.save_dir / f"{MAP}.ark"
        calls = []

        def rcon(cmd):
            calls.append(cmd)
            if cmd == "SaveWorld":
                make_sqlite_ark(ark, rows=12)
                os.utime(ark, ns=(time.time_ns() + 10 ** 9, time.time_ns() + 10 ** 9))
                return "World Saved"
            return ""
        return rcon, calls

    def test_collect_excludes_server_snapshots(self):
        names = [a for _, a in rb.collect_sources(self.cfg)]
        self.assertIn(f"SavedArks/{MAP}/{MAP}.ark", names)
        self.assertIn(f"SavedArks/{MAP}/1234567.arktribe", names)
        self.assertIn("Config/WindowsServer/Game.ini", names)
        self.assertIn("Cluster/mycluster/0002abcdef", names)
        self.assertIn("Manager/config.json", names)
        self.assertFalse(any("14.12.2026" in n or n.endswith((".bak", ".profilebak")) for n in names))

    def test_hot_backup_with_saveworld(self):
        rcon, calls = self.fake_rcon()
        z = rb.create_backup(self.cfg, rcon=rcon, label="auto", clock=self.clock)
        self.assertEqual(calls, ["SaveWorld"])
        self.assertTrue(z.exists() and rb.NAME_RE.match(z.name))
        m = rb.read_manifest(z)
        self.assertTrue(m["save"]["save_confirmed"])
        ark = [f for f in m["files"] if f["path"].endswith(f"{MAP}.ark")][0]
        self.assertEqual(ark["check"], "sqlite-ok")
        with zipfile.ZipFile(z) as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(zf.getinfo(ark["path"]).compress_type, zipfile.ZIP_DEFLATED)
        self.assertFalse(list(self.cfg.backup_dir.glob(".staging*")))
        self.assertFalse(list(self.cfg.backup_dir.glob("*.partial")))

    def test_rcon_down_still_backs_up(self):
        def dead(cmd):
            raise ConnectionRefusedError("no rcon")
        z = rb.create_backup(self.cfg, rcon=dead, clock=self.clock)
        self.assertFalse(rb.read_manifest(z)["save"]["save_sent"])

    def test_corrupt_ark_rejected(self):
        ark = self.cfg.save_dir / f"{MAP}.ark"
        data = bytearray(ark.read_bytes())
        data[100:4096] = b"\xff" * (4096 - 100)          # trash header/page 1 after magic
        ark.write_bytes(bytes(data))
        with self.assertRaises((rb.BackupError, sqlite3.DatabaseError)):
            rb.create_backup(self.cfg, clock=self.clock)
        self.assertFalse(list(self.cfg.backup_dir.glob("*.zip")))

    def test_non_sqlite_ark_is_accepted_unchecked(self):
        (self.cfg.save_dir / f"{MAP}.ark").write_bytes(b"ASE-style binary save")
        z = rb.create_backup(self.cfg, clock=self.clock)
        checks = [f.get("check") for f in rb.read_manifest(z)["files"] if f["path"].endswith(".ark")]
        self.assertEqual(checks, ["not-sqlite"])

    def test_disk_space_check(self):
        Usage = namedtuple("Usage", "total used free")
        with self.assertRaises(rb.BackupError):
            rb.create_backup(self.cfg, clock=self.clock, disk_usage=lambda p: Usage(10, 10, 100))

    def test_no_save_raises(self):
        shutil.rmtree(self.cfg.save_dir)
        with self.assertRaises(rb.BackupError):
            rb.create_backup(self.cfg, clock=self.clock)

    def test_retention_gfs(self):
        bs = []
        start = dt.datetime(2026, 11, 1, 0, 0)
        for h in range(0, 24 * 45, 6):                      # 45 days, every 6 h
            w = start + dt.timedelta(hours=h)
            bs.append(rb.BackupInfo(Path(f"b{h}.zip"), MAP, w, "auto", 100))
        bs.append(rb.BackupInfo(Path("manual.zip"), MAP, start, "manual", 100))
        keep, delete = rb.plan_retention(bs, keep_last=4, keep_daily=7, keep_weekly=4)
        kept = {b.path.name for b in keep}
        self.assertIn("manual.zip", kept)                   # protected
        newest = max(bs, key=lambda b: b.when)
        self.assertIn(newest.path.name, kept)
        self.assertLessEqual(len(keep), 4 + 7 + 4 + 1)
        self.assertEqual(len(keep) + len(delete), len(bs))
        days = {b.when.date() for b in keep if b.label == "auto"}
        self.assertGreaterEqual(len(days), 7)

    def test_retention_size_cap(self):
        now = dt.datetime(2026, 12, 15)
        bs = [rb.BackupInfo(Path(f"{i}.zip"), MAP, now - dt.timedelta(hours=i), "auto", 100) for i in range(10)]
        keep, _ = rb.plan_retention(bs, keep_last=10, keep_daily=0, keep_weekly=0, max_total_bytes=350)
        self.assertEqual([b.path.name for b in keep], ["0.zip", "1.zip", "2.zip"])

    def test_apply_retention_deletes_files(self):
        self.cfg.keep_last, self.cfg.keep_daily, self.cfg.keep_weekly = 2, 0, 0
        for i in range(5):
            self.clock.advance(minutes=10)
            rb.create_backup(self.cfg, clock=self.clock)
        deleted = rb.apply_retention(self.cfg)
        self.assertEqual(len(deleted), 3)
        self.assertEqual(len(rb.list_backups(self.cfg.backup_dir, MAP)), 2)

    def test_restore_roundtrip(self):
        z = rb.create_backup(self.cfg, clock=self.clock, label="manual")
        orig = (self.cfg.save_dir / f"{MAP}.ark").read_bytes()
        make_sqlite_ark(self.cfg.save_dir / f"{MAP}.ark", rows=3)    # later "bad" state
        (self.cfg.save_dir / "new.arktribe").write_bytes(b"x")
        state = {"running": True}
        self.clock.advance(minutes=5)
        rep = rb.restore_backup(self.cfg, z, is_running=lambda: state["running"],
                                stop_server=lambda: state.update(running=False), clock=self.clock)
        self.assertEqual((self.cfg.save_dir / f"{MAP}.ark").read_bytes(), orig)
        self.assertFalse((self.cfg.save_dir / "new.arktribe").exists())
        self.assertTrue(Path(rep["pre_restore_backup"]).exists())
        self.assertIn("pre-restore", rep["pre_restore_backup"])
        self.assertFalse(list(self.cfg.save_dir.parent.glob("*.restore-old-*")))

    def test_restore_refuses_running_without_stop(self):
        z = rb.create_backup(self.cfg, clock=self.clock)
        with self.assertRaises(rb.BackupError):
            rb.restore_backup(self.cfg, z, is_running=lambda: True, clock=self.clock)

    def test_restore_rejects_zip_slip_and_bad_hash(self):
        evil = self.cfg.backup_dir / "ASA_TheIsland_WP_20261215-030000_evil.zip"
        self.cfg.backup_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("manifest.json", json.dumps({"map": MAP, "files": []}))
            z.writestr("../../escape.txt", "x")
        with self.assertRaises(rb.BackupError):
            rb.restore_backup(self.cfg, evil, is_running=lambda: False, clock=self.clock)
        self.assertFalse((self.tmp / "escape.txt").exists())
        bad = self.cfg.backup_dir / "ASA_TheIsland_WP_20261215-030001_bad.zip"
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("manifest.json", json.dumps({"map": MAP, "files": [
                {"path": f"SavedArks/{MAP}/{MAP}.ark", "sha256": "0" * 64}]}))
            z.writestr(f"SavedArks/{MAP}/{MAP}.ark", "tampered")
        before = (self.cfg.save_dir / f"{MAP}.ark").read_bytes()
        with self.assertRaises(rb.BackupError):
            rb.restore_backup(self.cfg, bad, is_running=lambda: False, clock=self.clock)
        self.assertEqual((self.cfg.save_dir / f"{MAP}.ark").read_bytes(), before)

    def test_restore_wrong_map(self):
        z = rb.create_backup(self.cfg, clock=self.clock)
        self.cfg.map_id = "Ragnarok_WP"
        with self.assertRaises(rb.BackupError):
            rb.restore_backup(self.cfg, z, is_running=lambda: False, clock=self.clock)


# =============================================================================== scheduler
class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.clock = FakeClock(dt.datetime(2026, 12, 15, 3, 0, 0))
        self.ran = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sched(self):
        return rs.Scheduler(self.tmp / "jobs.json", lambda j, t: self.ran.append((j.id, t)) or "done",
                            clock=self.clock, on_log=lambda m: None)

    def test_next_daily_and_weekdays(self):
        j = rs.Job("r", "daily", "restart", at="04:00")
        self.assertEqual(rs.next_nominal(j, dt.datetime(2026, 12, 15, 3, 0)), dt.datetime(2026, 12, 15, 4, 0))
        self.assertEqual(rs.next_nominal(j, dt.datetime(2026, 12, 15, 4, 0)), dt.datetime(2026, 12, 16, 4, 0))
        j.weekdays = [6]                                    # Sundays only; 2026-12-15 is a Tuesday
        self.assertEqual(rs.next_nominal(j, dt.datetime(2026, 12, 15, 3, 0)), dt.datetime(2026, 12, 20, 4, 0))
        j2 = rs.Job("r", "daily", "restart", at="04:00", lead_s=1800)
        # at 03:45 the 04:00 run is already "in countdown" -> next is tomorrow
        self.assertEqual(rs.next_nominal(j2, dt.datetime(2026, 12, 15, 3, 45)), dt.datetime(2026, 12, 16, 4, 0))

    @unittest.skipUnless(hasattr(time, "tzset"), "tzset only on POSIX")
    def test_dst_gap_normalised(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        try:
            j = rs.Job("r", "daily", "restart", at="02:30")
            # 2027-03-28 02:00-03:00 does not exist in Berlin -> runs at 03:30 wall clock
            n = rs.next_nominal(j, dt.datetime(2027, 3, 28, 1, 0))
            self.assertEqual(n, dt.datetime(2027, 3, 28, 3, 30))
            n2 = rs.next_nominal(j, n)
            self.assertEqual(n2, dt.datetime(2027, 3, 29, 2, 30))
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_interval_anchored_no_drift(self):
        j = rs.Job("b", "interval", "backup", every_s=3600, next_run="2026-12-15T01:00:00")
        self.assertEqual(rs.next_nominal(j, dt.datetime(2026, 12, 15, 3, 20)), dt.datetime(2026, 12, 15, 4, 0))

    def test_daily_fires_with_lead_and_target(self):
        s = self.sched()
        s.upsert(rs.Job("r", "daily", "restart", at="04:00", lead_s=1800))
        self.clock.advance(minutes=29)
        self.assertEqual(s.tick(), [])
        self.clock.advance(minutes=1)                       # 03:30
        res = s.tick()
        self.assertEqual(res[0][0], "r")
        self.assertEqual(self.ran, [("r", dt.datetime(2026, 12, 15, 4, 0))])
        self.assertEqual(s.jobs["r"].next_run, "2026-12-16T04:00:00")

    def test_catchup_skip_vs_run_once_and_persistence(self):
        s = self.sched()
        s.upsert(rs.Job("r", "daily", "restart", at="04:00"))
        s.upsert(rs.Job("b", "interval", "backup", every_s=1800))
        # manager was off from 03:00 to 09:10 -> restart missed (skip), backup run ONCE (coalesced)
        self.clock.advance(hours=6, minutes=10)
        s2 = self.sched()                                   # reload from disk
        res = dict(s2.tick())
        self.assertEqual(res["r"], "missed")
        self.assertTrue(res["b"].startswith("ok"))
        self.assertEqual([r[0] for r in self.ran], ["b"])
        self.assertEqual(s2.jobs["r"].next_run, "2026-12-16T04:00:00")
        self.assertEqual(s2.jobs["b"].next_run, "2026-12-15T09:30:00")
        self.assertEqual(s2.tick(), [])

    def test_within_grace_still_runs(self):
        s = self.sched()
        s.upsert(rs.Job("r", "daily", "restart", at="04:00", grace_s=300))
        self.clock.advance(hours=1, minutes=3)
        self.assertTrue(dict(s.tick())["r"].startswith("ok"))

    def test_busy_lock_defers_not_drops(self):
        lock = threading.Lock()
        s = rs.Scheduler(self.tmp / "jobs.json", lambda j, t: self.ran.append(j.id) or "x",
                         clock=self.clock, lock=lock, on_log=lambda m: None)
        s.upsert(rs.Job("r", "daily", "restart", at="04:00", grace_s=60, retry_s=60))
        self.clock.advance(hours=1)
        lock.acquire()
        self.assertEqual(dict(s.tick())["r"], "deferred")
        self.clock.advance(seconds=30)
        self.assertEqual(s.tick(), [])                      # still deferred
        lock.release()
        self.clock.advance(minutes=5)                       # now > grace, but delay was ours
        self.assertTrue(dict(s.tick())["r"].startswith("ok"))
        self.assertEqual(self.ran, ["r"])

    def test_once_job_disables(self):
        s = self.sched()
        s.upsert(rs.Job("o", "once", "rcon", at="2026-12-15T03:05:00", params={"cmd": "Broadcast hi"}))
        self.clock.advance(minutes=5)
        s.tick()
        self.assertFalse(s.jobs["o"].enabled)
        self.assertIsNone(s.jobs["o"].next_run)

    def test_execute_error_is_recorded(self):
        def boom(j, t):
            raise RuntimeError("rcon down")
        s = rs.Scheduler(self.tmp / "jobs.json", boom, clock=self.clock, on_log=lambda m: None)
        s.upsert(rs.Job("o", "interval", "backup", every_s=60))
        self.clock.advance(seconds=60)
        self.assertEqual(dict(s.tick())["o"], "error: rcon down")

    def test_corrupt_store_recovers(self):
        (self.tmp / "jobs.json").write_text("{not json")
        s = self.sched()
        self.assertEqual(s.jobs, {})
        self.assertTrue((self.tmp / "jobs.corrupt.json").exists())

    def test_countdown_messages(self):
        self.assertEqual(rs.countdown_message(600, "de"), "Server-Neustart in 10 Minuten.")
        self.assertEqual(rs.countdown_message(60, "en"), "Server restart in 1 minute! Please log out safely.")
        self.assertEqual(rs.countdown_message(30, "en"), "Server restart in 30 seconds!")
        both = rs.countdown_message(300, "both", reason="Update")
        self.assertIn("5 Minuten", both)
        self.assertIn("5 minutes", both)
        self.assertIn("Grund: Update", both)
        custom = {"en": {"min": "Reboot in {n} min"}}
        self.assertEqual(rs.countdown_message(900, "en", templates=custom), "Reboot in 15 min")

    def test_countdown_sequence_timing(self):
        target = self.clock.now() + dt.timedelta(minutes=30)
        sent = []
        ok = rs.run_countdown(target, lambda m: sent.append((self.clock.now(), m)), clock=self.clock,
                              warnings=[1800, 900, 600, 300, 60, 30], lang="en")
        self.assertTrue(ok)
        offsets = [int((target - t).total_seconds()) for t, _ in sent]
        self.assertEqual(offsets, [1800, 900, 600, 300, 60, 30, 0])
        self.assertIn("restarting now", sent[-1][1])
        self.assertGreaterEqual(self.clock.now(), target)

    def test_countdown_late_start_announces_immediately(self):
        target = self.clock.now() + dt.timedelta(minutes=12, seconds=20)
        sent = []
        rs.run_countdown(target, lambda m: sent.append(m), clock=self.clock, lang="en",
                         warnings=[1800, 900, 600, 300, 60])
        self.assertEqual(sent[0], "Server restart in 12 minutes.")
        self.assertEqual(sent[1], "Server restart in 10 minutes.")

    def test_countdown_cancel(self):
        target = self.clock.now() + dt.timedelta(minutes=10)
        cancel = threading.Event()
        sent = []

        def bc(m):
            sent.append(m)
            if len(sent) == 2:
                cancel.set()
        ok = rs.run_countdown(target, bc, clock=self.clock, lang="de", cancel=cancel)
        self.assertFalse(ok)
        self.assertEqual(sent[-1], "Server-Neustart abgebrochen.")

    def test_countdown_empty_server_short_circuit(self):
        target = self.clock.now() + dt.timedelta(minutes=30)
        sent = []
        ok = rs.run_countdown(target, sent.append, clock=self.clock, players=lambda: 0)
        self.assertTrue(ok)
        self.assertEqual(sent, [])
        self.assertLess(self.clock.now(), target)

    def test_countdown_rcon_errors_do_not_abort(self):
        def bc(m):
            raise ConnectionResetError
        target = self.clock.now() + dt.timedelta(minutes=2)
        self.assertTrue(rs.run_countdown(target, bc, clock=self.clock))

    # graceful stop ----------------------------------------------------------------
    def test_graceful_stop_clean(self):
        st = {"alive": True, "cmds": []}

        def rcon(c):
            st["cmds"].append(c)
            if c == "DoExit":
                st["exit_at"] = self.clock.time() + 20
            return "World Saved" if c == "SaveWorld" else "Exiting..."

        def alive():
            return not ("exit_at" in st and self.clock.time() >= st["exit_at"])
        rep = rs.graceful_stop(rcon, alive, lambda: self.fail("must not kill"), clock=self.clock)
        self.assertEqual(st["cmds"], ["SaveWorld", "DoExit"])
        self.assertFalse(rep["killed"])
        self.assertIn("exited", rep["steps"])

    def test_graceful_stop_timeout_kills(self):
        st = {"alive": True}
        rep = rs.graceful_stop(lambda c: "", lambda: st["alive"], lambda: st.update(alive=False),
                               clock=self.clock, exit_timeout_s=60)
        self.assertTrue(rep["killed"])
        self.assertEqual(rep["steps"][-1], "killed")

    def test_graceful_stop_rcon_dead_kills(self):
        st = {"alive": True}

        def rcon(c):
            raise ConnectionRefusedError
        rep = rs.graceful_stop(rcon, lambda: st["alive"], lambda: st.update(alive=False),
                               clock=self.clock, exit_timeout_s=30)
        self.assertTrue(rep["killed"])
        self.assertTrue(rep["steps"][0].startswith("SaveWorld failed"))

    def test_scheduler_thread_runs(self):
        real = rs.Scheduler(self.tmp / "t.json", lambda j, t: self.ran.append(j.id), on_log=lambda m: None)
        real.upsert(rs.Job("i", "once", "rcon", at=(dt.datetime.now() + dt.timedelta(seconds=1)).isoformat()))
        real.start()
        try:
            for _ in range(40):
                if self.ran:
                    break
                time.sleep(0.1)
        finally:
            real.stop()
        self.assertEqual(self.ran, ["i"])


# =============================================================================== watchdog
class FakeProc:
    def __init__(self):
        self.alive = True
        self.cpu = 0.0

    def __call__(self, pid):
        return rw.ProcSample(self.alive, self.cpu, 8 << 30, 9 << 30, None if self.alive else 3)


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.log = self.tmp / "ShooterGame.log"
        self.log.write_text("\n".join(f"line {i}" for i in range(100)) + "\n")
        self.mono = Mono()
        self.proc = FakeProc()
        self.rcon_ok = True
        self.events = []
        self.killed = []
        self.next_pid = 200

        def restart():
            self.next_pid += 1
            self.proc.alive = True
            return self.next_pid
        self.wd = rw.WatchdogCore(rw.WatchdogConfig(), probe=self.proc, rcon_ping=lambda: self.rcon_ok,
                              restart=restart, kill=self.killed.append,
                              emit=lambda e, d: self.events.append((e, d)),
                              log_path=lambda: self.log, clock=self.mono)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def step(self, s=15):
        self.mono.t += s
        self.proc.cpu += s * 2         # busy process
        return self.wd.check()

    def ev(self):
        return [e for e, _ in self.events]

    def test_start_ready(self):
        self.wd.notify_started(100)
        self.assertEqual(self.step(), "running")
        self.assertEqual(self.ev(), ["ready"])

    def test_crash_restart_with_backoff(self):
        self.wd.notify_started(100)
        self.step()
        self.proc.alive = False
        self.assertEqual(self.step(), "waiting_restart")
        crash = self.events[-1][1]
        self.assertEqual(crash["restart_in_s"], 10)
        self.assertEqual(crash["log_tail"][-1], "line 99")
        self.assertEqual(len(crash["log_tail"]), 40)
        self.assertEqual(crash["exit_code"], 3)
        self.assertEqual(self.step(5), "waiting_restart")
        self.assertEqual(self.step(5), "starting")
        self.assertEqual(self.ev()[-1], "restarted")
        self.step()
        self.proc.alive = False
        self.step()
        self.assertEqual(self.events[-1][1]["restart_in_s"], 20)   # exponential

    def test_expected_stop_no_restart(self):
        self.wd.notify_started(100)
        self.step()
        self.wd.notify_stopping()
        self.proc.alive = False
        self.assertEqual(self.step(), "stopped")
        self.assertNotIn("crash", self.ev())

    def test_crash_loop_stops_restarting(self):
        self.wd.notify_started(100)
        for _ in range(3):
            self.step()
            self.proc.alive = False
            self.step()
            while self.wd.state == "waiting_restart":
                self.step(10)
        self.assertEqual(self.wd.state, "crashloop")
        self.assertEqual(self.ev().count("crash"), 3)
        self.assertEqual(self.ev()[-1], "crashloop")
        self.wd.reset_crashloop()
        self.assertEqual(self.wd.state, "stopped")

    def test_stable_uptime_resets_backoff(self):
        self.wd.notify_started(100)
        self.step()
        self.proc.alive = False
        self.step()
        self.step(20)                                   # restarted
        self.step()                                     # ready
        self.assertEqual(len(self.wd.crashes), 1)
        self.step(31 * 60)
        self.assertEqual(len(self.wd.crashes), 0)

    def test_hang_detection_requires_stale_log(self):
        self.wd.notify_started(100)
        self.step()
        self.rcon_ok = False
        for _ in range(6):                              # RCON dead but log keeps growing -> no hang
            with open(self.log, "a") as f:
                f.write("tick\n")
            self.assertEqual(self.step(), "running")
        for _ in range(25):                             # log frozen for > 5 min
            st = self.step()
            if st != "running":
                break
        self.assertEqual(self.ev()[-1], "hang")
        self.assertEqual(self.killed, [100])
        self.assertEqual(self.wd.state, "waiting_restart")

    def test_startup_timeout_is_hang(self):
        self.rcon_ok = False
        self.wd.notify_started(100)
        self.step(60)
        self.assertEqual(self.wd.state, "starting")
        self.step(20 * 60)
        self.assertEqual(self.ev()[-1], "hang")
        self.assertEqual(self.events[-1][1]["reason"], "startup timeout")

    def test_restart_failure_counts(self):
        self.wd.restart = lambda: None
        self.wd.notify_started(100)
        self.step()
        self.proc.alive = False
        for _ in range(20):
            self.step(700)
        self.assertEqual(self.wd.state, "crashloop")

    def test_resource_stats(self):
        self.wd.notify_started(100)
        self.step()
        self.step()
        self.assertIsNotNone(self.wd.last_stats["cpu_pct"])
        self.assertEqual(self.wd.last_stats["rss"], 8 << 30)

    def test_cpu_meter(self):
        clk = Mono()
        m = rw.CpuMeter(ncpu=4, clock=clk)
        self.assertIsNone(m.update(10.0))
        clk.t += 10
        self.assertAlmostEqual(m.update(30.0), 50.0)      # 20 cpu-s in 10 s on 4 cores

    def test_tail_lines_large_file(self):
        big = self.tmp / "big.log"
        with open(big, "w") as f:
            for i in range(200000):
                f.write(f"row {i} " + "x" * 20 + "\n")
        t = rw.tail_lines(big, 5, max_bytes=4096)
        self.assertEqual(len(t), 5)
        self.assertTrue(t[-1].startswith("row 199999"))
        self.assertEqual(rw.tail_lines(self.tmp / "missing.log"), [])

    def test_linux_probe_self(self):
        if rw.IS_WIN:
            s = rw.sample(os.getpid())
        else:
            s = rw.proc_sample_linux(os.getpid())
        self.assertTrue(s.alive)
        self.assertGreater(s.rss, 0)
        self.assertFalse(rw.sample(2 ** 22 + 12345).alive)

    def test_powershell_fallback_parsing(self):
        class R:
            stdout = "12,5|1073741824|2147483648\n"
        s = rw.powershell_sample(1, runner=lambda *a, **k: R())
        self.assertTrue(s.alive)
        self.assertEqual(s.cpu_time_s, 12.5)
        self.assertEqual(s.rss, 1 << 30)

    def test_player_tracker(self):
        t = rw.PlayerTracker()
        a = "0002" + "a" * 28
        b = "0002" + "b" * 28
        self.assertEqual(t.update(f"0. Alice, {a}\n"), [])          # baseline
        ev = t.update(f"0. Alice, {a}\n1. Bob, the, Builder, {b}\n")
        self.assertEqual(ev, [("join", b, "Bob, the, Builder")])
        self.assertEqual(t.update(None), [])                          # RCON hiccup: no fake leaves
        self.assertEqual(t.update("No Players Connected"), [("leave", a, "Alice"), ("leave", b, "Bob, the, Builder")])


# =============================================================================== discord
URL = "https://discord.com/api/" "webhooks/123456789012345678/" + "A" * 68


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, body):
        self.calls.append(json.loads(body))
        r = self.responses.pop(0) if self.responses else (204, {}, b"")
        if isinstance(r, Exception):
            raise r
        return r


class DiscordTests(unittest.TestCase):
    def mk(self, responses, **kw):
        self.sleeps = []
        self.tr = FakeTransport(responses)
        return rd.WebhookClient(URL, transport=self.tr, sleep=self.sleeps.append, **kw)

    def test_url_validation_and_mask(self):
        with self.assertRaises(ValueError):
            rd.WebhookClient("https://evil.example/api/webhooks/1/2")
        n = self.mk([])
        self.assertNotIn("AAAA", repr(n))

    def test_payload_shape_and_safety(self):
        p = rd.build_payload("player_join", {"name": "@everyone *bold*", "players": 3}, lang="en",
                             server_name="My ARK")
        self.assertEqual(p["allowed_mentions"], {"parse": []})
        e = p["embeds"][0]
        self.assertEqual(e["color"], rd.COLORS["player_join"])
        self.assertIn("\\*bold\\*", e["title"])
        self.assertNotIn("@everyone", e["title"])
        self.assertEqual(e["fields"][0], {"name": "Players", "value": "3", "inline": True})
        dt.datetime.fromisoformat(e["timestamp"])

    def test_limits_enforced(self):
        p = rd.build_payload("crash", {"description": "d" * 10000, "reason": "r" * 5000,
                                       "log_tail": ["x" * 300] * 50, "exit_code": 1}, lang="de")
        e = p["embeds"][0]
        self.assertLessEqual(len(e["description"]), 4096)
        self.assertTrue(all(len(f["value"]) <= 1024 for f in e["fields"]))
        self.assertLessEqual(rd._embed_len(e), 6000)
        self.assertTrue(e["fields"][-1]["value"].startswith("```"))

    def test_time_format(self):
        p = rd.build_payload("crash", {"uptime_s": 3725, "restart_in_s": 40}, lang="en")
        vals = {f["name"]: f["value"] for f in p["embeds"][0]["fields"]}
        self.assertEqual(vals["Uptime"], "1h 2m")
        self.assertEqual(vals["Restart in"], "40s")

    def test_success(self):
        n = self.mk([(204, {}, b"")])
        self.assertTrue(n.notify("start", map="The Island"))
        self.assertTrue(n.flush())
        self.assertEqual(n.sent, 1)
        self.assertEqual(self.tr.calls[0]["embeds"][0]["title"], "Server startet")

    def test_429_retry_after_body(self):
        n = self.mk([(429, {"retry-after": "9"}, b'{"message":"You are being rate limited.","retry_after":1.5,"global":false}'),
                     (204, {}, b"")])
        n.notify("backup_ok", size=10 * 1024 ** 2)
        n.flush()
        self.assertEqual(n.sent, 1)
        self.assertAlmostEqual(self.sleeps[0], 1.55)
        self.assertEqual(len(self.tr.calls), 2)
        self.assertEqual(self.tr.calls[0], self.tr.calls[1])          # same message retried

    def test_429_header_fallback(self):
        n = self.mk([(429, {"retry-after": "2"}, b"<html>cloudflare</html>"), (204, {}, b"")])
        n.notify("stop")
        n.flush()
        self.assertAlmostEqual(self.sleeps[0], 2.05)

    def test_404_disables(self):
        n = self.mk([(404, {}, b'{"message":"Unknown Webhook","code":10015}')])
        n.notify("stop")
        n.flush()
        self.assertEqual(n.disabled_reason, "HTTP 404")
        self.assertFalse(n.notify("start"))
        self.assertEqual(len(self.tr.calls), 1)

    def test_5xx_and_network_backoff(self):
        n = self.mk([(502, {}, b""), OSError("dns"), (204, {}, b"")])
        n.notify("crash", reason="x")
        n.flush()
        self.assertEqual(n.sent, 1)
        self.assertEqual(self.sleeps, [2.0, 4.0])

    def test_gives_up(self):
        n = self.mk([(500, {}, b"")] * 3, max_attempts=3)
        n.notify("crash")
        n.flush()
        self.assertEqual(n.sent, 0)
        self.assertEqual(len(self.tr.calls), 3)
        n.notify("stop")
        n.flush()
        self.assertEqual(n.sent, 1)                                   # worker still alive

    def test_event_filter_and_queue_full(self):
        n = self.mk([], events={"crash"})
        self.assertFalse(n.notify("player_join", name="x"))
        self.assertTrue(n.notify("crash"))
        n.flush()

    def test_bucket_exhausted_waits(self):
        n = self.mk([(204, {"x-ratelimit-remaining": "0", "x-ratelimit-reset-after": "0.2"}, b""),
                     (204, {}, b"")])
        n.notify("start")
        n.notify("ready")
        n.flush()
        self.assertEqual(n.sent, 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertGreater(self.sleeps[0], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
