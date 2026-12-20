"""Player rescue and undo use synthetic archives only, never production save data."""
import json
import os
import struct
import sys
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import MAP, Env  # noqa: E402

from app import api_ops, backup_history  # noqa: E402
from app import backup_players as P  # noqa: E402
from app import backups as B  # noqa: E402
from app import config_store as cs  # noqa: E402
from app import opsutil as U  # noqa: E402
from app import services  # noqa: E402
from app.web import router  # noqa: E402

PID = "0002abcdef0123456789abcdef012345"
OTHER = "0123456789abcdef0123456789abcdef"


def tagged(key, kind, value):
    def tag(text):
        return struct.pack("<I", len(text) + 1) + text.encode() + b"\x00"
    return tag(key) + tag(kind) + struct.pack("<III", 4, 0, value)


class PlayerTests(unittest.TestCase):
    def setUp(self):
        self.env = env = Env()
        self.addCleanup(env.cleanup)
        self.svc = B.BackupService(env.manager, env.store, data_dir=env.data, jobs=env.jobs,
                                   bus=env.bus, min_free_bytes=0, settle_s=0.01)
        self.sid = env.sid
        self.saves = env.paths.save_dir
        self.world = self.saves / (MAP + ".ark")
        self.profile = self.saves / (PID + ".arkprofile")
        self.other = self.saves / (OTHER + ".arkprofile")
        self.tribe = self.saves / "4242.arktribe"
        self.other.write_bytes(b"second survivor")
        self.tribe.write_bytes(b"tribe file")
        self.original = self.profile.read_bytes()
        callers = patch.multiple(services, backups=self.svc, players=None)
        callers.start()
        self.addCleanup(callers.stop)

    def done(self, job, expected="done"):
        self.assertTrue(job.wait(15))
        self.assertEqual(job.state, expected, job.error)
        return job

    def snapshot(self):
        return self.done(self.svc.create(self.sid)).result["id"]

    def body(self, bid, pid=PID):
        details = P.preview(self.svc, bid, pid)
        self.assertFalse(details["blocked"])
        return dict(confirm_id=pid, token=details["token"], acknowledge=True)

    def commit(self, bid, pid=PID):
        return self.done(P.schedule(self.svc, bid, pid, self.body(bid, pid))).result

    def cluster(self):
        cluster = cs.new_cluster("Test", str(self.env.tmp))
        target = Path(cluster["dir"]) / cluster["cluster_id"]
        target.mkdir(parents=True)
        peer = cs.new_server("Peer", "Ragnarok_WP", self.env.iid, 7799, 27999)
        peer["cluster_id"] = cluster["id"]

        def update(data):
            data["clusters"].append(cluster)
            cs.find(data, "servers", self.sid)["cluster_id"] = cluster["id"]
            data["servers"].append(peer)

        self.env.store.update(update)
        self.peer = peer["id"]
        return target

    def test_api_round_trip_preserves_others_and_history(self):
        bid = self.snapshot()
        self.profile.write_bytes(b"new")
        self.other.write_bytes(b"do not touch")
        self.tribe.write_bytes(b"changed")
        cfg = self.env.paths.gus_ini.read_bytes()
        world = self.world.read_bytes()
        base = f"/api/backups/{bid}/players"

        def request(method, url, body=None):
            fn, params, _ = router.match(method, url)
            return fn(router.Request(method, url, params=params, json=body))

        self.assertEqual(request("GET", base)["total"], 2)
        plan = request("GET", base + "/" + PID + "/restore-preview")
        self.assertEqual(plan["action"], "replace")
        self.assertEqual(plan["different_tribes"], 1)
        self.assertEqual(plan["tribes"], 1)
        body = {"confirm_id": PID, "acknowledge": True, "token": plan["token"], "path": str(self.other)}
        reply = request("POST", base + "/" + PID + "/restore", body)
        job = self.done(self.env.jobs.get(reply["job"]["id"]))
        self.assertEqual(self.profile.read_bytes(), self.original)
        self.assertEqual(self.other.read_bytes(), b"do not touch")
        self.assertEqual(self.tribe.read_bytes(), b"changed")
        self.assertEqual(self.env.paths.gus_ini.read_bytes(), cfg)
        self.assertEqual(self.world.read_bytes(), world)
        self.assertFalse(self.env.manager.calls)
        pre = job.result["pre_restore_backup"]
        row = self.svc.list(self.sid)["history"][0]
        self.assertEqual(row["parts"], ["player"])
        self.assertEqual(row["pre_restore_backup"], pre)
        self.assertEqual(row["status"], "stopped")
        self.commit(pre)
        self.assertEqual(self.profile.read_bytes(), b"new")

    def test_name_is_only_a_hint_and_search_is_bounded(self):
        (self.saves / "LocalPlayer.arkprofile").write_bytes(b"wrong format")
        for i in range(60):
            (self.saves / (str(76561198000000000 + i) + ".arkprofile")).write_bytes(b"steam")
        bid = self.snapshot()
        with patch.object(services, "players") as players:
            players.snapshot.return_value = {"recent": [{"eos_id": pid, "name": "Same\u202eName"}
                                                       for pid in (PID, OTHER)]}
            listing = P.list_players(self.svc, bid)
            self.assertEqual(len(listing["items"]), 50)
            self.assertEqual(listing["ignored"], 1)
            self.assertEqual(P.list_players(self.svc, bid, offset=50)["total"], 62)
            matches = P.list_players(self.svc, bid, "samename")
            self.assertEqual({p["id"] for p in matches["items"]}, {PID, OTHER})
            self.assertEqual(P.list_players(self.svc, bid, PID.upper())["total"], 1)
            with self.assertRaises(U.OpsError):
                P.preview(self.svc, bid, "SameName")

    def test_add_and_targeted_undo(self):
        bid = self.snapshot()
        self.profile.unlink()
        added = self.commit(bid)
        self.assertEqual(added["action"], "add")
        self.assertEqual(self.profile.read_bytes(), self.original)
        history = self.svc.list(self.sid)["history"]
        self.assertNotIn("fingerprint", history[0])
        removed = self.commit(added["pre_restore_backup"])
        self.assertEqual(removed["action"], "remove")
        self.assertFalse(self.profile.exists())
        self.commit(removed["pre_restore_backup"])
        self.assertEqual(self.profile.read_bytes(), self.original)

    def test_undo_never_deletes_a_since_changed_profile(self):
        bid = self.snapshot()
        self.profile.unlink()
        undo = self.commit(bid)["pre_restore_backup"]
        body = self.body(undo)
        self.profile.write_bytes(b"player rejoined")
        self.assertEqual(P.preview(self.svc, undo, PID)["blocked"], P.K_UNDO)
        job = self.done(P.schedule(self.svc, undo, PID, body), "failed")
        self.assertEqual(job.error_key, P.K_UNDO)
        self.assertEqual(self.profile.read_bytes(), b"player rejoined")

    def test_undo_compares_world_digest_even_when_metadata_is_identical(self):
        bid = self.snapshot()
        self.profile.unlink()
        undo = self.commit(bid)["pre_restore_backup"]
        st = self.world.stat()
        with self.world.open("r+b") as output:
            output.write(b"altered")
        os.utime(self.world, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(P.preview(self.svc, undo, PID)["blocked"], P.K_UNDO)
        self.assertTrue(self.profile.exists())

    def test_foreign_file_replacing_new_profile_is_never_deleted(self):
        self.profile.write_bytes(b"old")
        original = B.sha256_file
        external = self.saves / "foreign"
        external.write_bytes(b"someone else")

        def race(path):
            if path == self.profile:
                os.replace(external, self.profile)
            return original(path)

        with patch.object(B, "sha256_file", race), self.assertRaises(B.BackupError) as error:
            P._exchange(self.profile, b"mine", original(self.profile))
        self.assertEqual(error.exception.key, P.K_ROLLBACK)
        self.assertEqual(self.profile.read_bytes(), b"someone else")
        self.assertEqual(next(self.saves.glob(".studio-player-*.old")).read_bytes(), b"old")

    def test_empty_source_and_reserved_ids_are_not_restore_candidates(self):
        self.profile.write_bytes(b"")
        for invalid in ("0" * 32, "f" * 32, "00000000000000000"):
            (self.saves / (invalid + ".arkprofile")).write_bytes(b"unknown")
        bid = self.snapshot()
        self.assertEqual(P.list_players(self.svc, bid)["ignored"], 4)
        with self.assertRaises(U.OpsError):
            P.preview(self.svc, bid, PID)
        self.assertEqual(self.profile.read_bytes(), b"")

    def test_unchanged_source_can_repair_a_zero_byte_live_profile(self):
        bid = self.snapshot()
        self.profile.write_bytes(b"")
        result = self.commit(bid)
        self.assertEqual(self.profile.read_bytes(), self.original)
        self.assertTrue(result["pre_recovery_only"])
        _, pre = self.svc.resolve(result["pre_restore_backup"])
        with zipfile.ZipFile(pre) as archive:
            self.assertEqual(archive.read(f"SavedArks/{MAP}/{self.profile.name}"), b"")

    def test_cannot_send_wrong_id_or_bypass_confirmation(self):
        bid = self.snapshot()
        for pid in (None, {}, "", "LocalPlayer", "../" + PID, PID + ".arkprofile", "42", "F" * 10000):
            with self.assertRaises(U.OpsError):
                P.preview(self.svc, bid, pid)
        self.profile.write_bytes(b"one")
        self.other.write_bytes(b"two")
        body = self.body(bid)
        for override in ({"confirm_id": OTHER}, {"acknowledge": 1}, {"token": 10}):
            with self.assertRaises(U.OpsError):
                P.schedule(self.svc, bid, PID, {**body, **override})
        crossed = P.schedule(self.svc, bid, OTHER, {**body, "confirm_id": OTHER})
        self.assertEqual(self.done(crossed, "failed").error_key, B.K_PREVIEW)
        self.assertEqual(self.profile.read_bytes(), b"one")
        self.assertEqual(self.other.read_bytes(), b"two")

    def test_busy_or_same_never_writes(self):
        bid = self.snapshot()
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_SAME)
        self.profile.write_bytes(b"local")
        body = self.body(bid)
        self.env.manager.running.add(self.sid)
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_OFFLINE)
        self.assertEqual(self.done(P.schedule(self.svc, bid, PID, body), "failed").error_key, P.K_OFFLINE)
        self.assertFalse(self.env.manager.calls)
        self.assertEqual(len(self.svc.list(self.sid)["backups"]), 1)

    def test_tribe_and_character_conflicts_veto_changes(self):
        self.profile.write_bytes(tagged("PlayerId", "UInt32Property", 23) + tagged("TribeID", "IntProperty", 4242))
        bid = self.snapshot()
        self.profile.write_bytes(tagged("PlayerId", "UInt32Property", 24))
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_IDENTITY)
        self.profile.write_bytes(tagged("TribeID", "IntProperty", 4999))
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_IDENTITY)
        self.profile.unlink()
        self.assertEqual(P.preview(self.svc, bid, PID)["saved_tribe"], 4242)
        self.tribe.unlink()
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_IDENTITY)

    def test_transfer_collision_checked_even_without_cluster_archiving(self):
        transfers = self.cluster()
        self.env.server_update(backup={"include_cluster": False})
        bid = self.snapshot()
        self.profile.unlink()
        body = self.body(bid)
        (transfers / PID.upper()).write_bytes(b"upload")
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_TRANSFER)
        self.assertEqual(self.done(P.schedule(self.svc, bid, PID, body), "failed").error_key, P.K_TRANSFER)
        self.assertFalse(self.profile.exists())

    def test_duplicate_profile_on_cluster_peer_and_running_peer(self):
        self.cluster()
        bid = self.snapshot()
        self.profile.unlink()
        self.env.manager.running.add(self.peer)
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_OFFLINE)
        self.env.manager.running.clear()
        save = self.env.manager.paths(self.peer).save_dir
        save.mkdir(parents=True)
        (save / self.profile.name).write_bytes(b"elsewhere")
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_DUPLICATE)
        self.assertFalse(self.profile.exists())

    def test_unchanged_id_with_foreign_cluster_is_rejected(self):
        bid = self.snapshot()
        self.profile.unlink()
        self.cluster()
        self.assertEqual(P.preview(self.svc, bid, PID)["blocked"], P.K_ORIGIN)

    def test_rechecks_world_and_tribe_before_exchange(self):
        bid = self.snapshot()
        self.profile.write_bytes(b"local")
        body = self.body(bid)
        original = B.create_backup

        def race(*args, **kwargs):
            path = original(*args, **kwargs)
            self.tribe.write_bytes(b"new tribe")
            return path

        with patch.object(B, "create_backup", race):
            job = self.done(P.schedule(self.svc, bid, PID, body), "failed")
        self.assertEqual(job.error_key, B.K_PREVIEW)
        self.assertEqual(self.profile.read_bytes(), b"local")
        self.assertEqual(self.tribe.read_bytes(), b"new tribe")
        self.assertEqual(self.svc.list(self.sid)["history"][0]["status"], "failed")

    def test_failed_exchange_recovers_old_bytes_and_preserves_backup(self):
        bid = self.snapshot()
        self.profile.write_bytes(b"before")
        publish = P._publish

        def fail(src, dest):
            if src.suffix == ".tmp":
                raise OSError("sharing violation")
            publish(src, dest)

        with patch.object(P, "_publish", fail):
            job = self.done(P.schedule(self.svc, bid, PID, self.body(bid)), "failed")
        self.assertEqual(job.error_key, B.K_LIVE_PATH)
        self.assertEqual(self.profile.read_bytes(), b"before")
        self.assertFalse(list(self.saves.glob(".studio-player-*")))
        record = self.svc.list(self.sid)["history"][0]
        self.assertEqual(record["error_key"], B.K_LIVE_PATH)
        self.assertTrue(self.svc.resolve(record["pre_restore_backup"])[1].is_file())

    def test_hardlinked_profile_blocks_before_writes(self):
        bid = self.snapshot()
        outside = self.env.tmp / "outside"
        os.link(self.profile, outside)
        with self.assertRaises(U.OpsError) as raised:
            P.preview(self.svc, bid, PID)
        self.assertEqual(raised.exception.key, B.K_LIVE_PATH)
        self.assertEqual(outside.read_bytes(), self.original)

    def test_missing_world_and_corrupt_archive_never_change_local_profile(self):
        bid = self.snapshot()
        self.profile.write_bytes(b"local")
        _, path = self.svc.resolve(bid)
        with zipfile.ZipFile(path) as archive:
            files = {f: archive.read(f) for f in archive.namelist()}
        member = f"SavedArks/{MAP}/{OTHER}.arkprofile"
        files[member] = b"x" * len(files[member])
        with zipfile.ZipFile(path, "w") as archive:
            for file, data in files.items():
                archive.writestr(file, data)
        job = self.done(P.schedule(self.svc, bid, PID, self.body(bid)), "failed")
        self.assertEqual(job.error_key, B.K_CHECKSUM)
        self.assertEqual(self.profile.read_bytes(), b"local")
        good = self.snapshot()
        self.world.unlink()
        with self.assertRaises(U.OpsError) as raised:
            P.preview(self.svc, good, PID)
        self.assertEqual(raised.exception.key, P.K_WORLD)

    def test_guard_spans_final_swap(self):
        bid = self.snapshot()
        self.profile.unlink()
        events = []

        @contextmanager
        def scope(sid, parts):
            events.append((sid, "cluster" in parts, self.profile.exists()))
            yield
            events.append(self.profile.exists())

        with patch.object(self.env.manager, "restore_guard", scope, create=True):
            self.commit(bid)
        self.assertEqual(events, [(self.sid, True, False), True])

    def test_restore_history_is_bounded_and_excludes_secrets_or_paths(self):
        bid = self.snapshot()
        self.done(self.svc.restore(bid, parts=["saves"]))
        row = self.svc.list(self.sid)["history"][0]
        self.assertEqual(row["parts"], ["saves"])
        self.assertEqual(row["status"], "stopped")
        for i in range(backup_history.MAX_ROWS + 3):
            job = self.env.jobs.create("restore", server_id=self.sid)
            backup_history.record(self.svc, self.sid, job, dict(row, error="password=private", path=str(self.world)))
        rows = backup_history.recent(self.svc, self.sid)
        self.assertEqual(len(rows), backup_history.MAX_ROWS)
        raw = json.dumps(rows)
        self.assertNotIn("private", raw)
        self.assertNotIn(str(self.env.tmp.name), raw)
        self.assertTrue(api_ops.restore_player)

    def test_interrupted_restore_exposes_fallback_only_after_job_disappears(self):
        bid = self.snapshot()
        job = self.env.jobs.create("restore", server_id=self.sid)
        self.svc._active[self.sid] = job
        entry = {"backup": bid, "pre_restore_backup": bid, "parts": ["saves"]}
        self.assertTrue(backup_history.record(self.svc, self.sid, job, entry, checkpoint=True))
        self.assertFalse(backup_history.recent(self.svc, self.sid))
        self.svc._active.clear()
        row = backup_history.recent(self.svc, self.sid)[0]
        self.assertEqual(row["status"], "interrupted")
        self.assertEqual(row["pre_restore_backup"], bid)
        backup_history.record(self.svc, self.sid, job, dict(entry, status="stopped"))
        self.assertEqual(len(backup_history.recent(self.svc, self.sid)), 1)

    def test_unavailable_undo_storage_refuses_addition(self):
        bid = self.snapshot()
        self.profile.unlink()
        with patch.object(backup_history, "record", return_value=False):
            job = self.done(P.schedule(self.svc, bid, PID, self.body(bid)), "failed")
        self.assertEqual(job.error_key, backup_history.K_WRITE)
        self.assertFalse(self.profile.exists())

