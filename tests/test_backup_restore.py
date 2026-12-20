"""Restore invariants. All paths and queues belong to private temporary fixtures."""
import json
import os
import sys
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import MAP, Env, FakeJob, make_sqlite_ark  # noqa: E402

from app import backups as B  # noqa: E402
from app import config_store as cs  # noqa: E402
from app import opsutil as U  # noqa: E402
from app import paths, ue_ini  # noqa: E402
from app.catalog import SettingsCatalog  # noqa: E402

XP = "GameUserSettings.ini|ServerSettings|XPMultiplier"


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.env = env = Env()
        self.addCleanup(env.cleanup)
        self.svc = B.BackupService(env.manager, env.store, data_dir=env.data, jobs=env.jobs,
                                   bus=env.bus, min_free_bytes=0, settle_s=0.01)
        self.sid = env.sid
        self.saves = env.paths.save_dir
        self.world = self.saves / (MAP + ".ark")
        self.gus = env.paths.config_dir / "GameUserSettings.ini"

    def done(self, job, expected="done"):
        self.assertTrue(job.wait(15))
        self.assertEqual(job.state, expected, job.error)
        return job

    def snapshot(self):
        return self.done(self.svc.create(self.sid)).result["id"]

    def rewrite(self, bid, edit):
        _, archive = self.svc.resolve(bid)
        with zipfile.ZipFile(archive) as z:
            files = {f: z.read(f) for f in z.namelist()}
        manifest = json.loads(files["manifest.json"])
        edit(files, manifest)
        files["manifest.json"] = json.dumps(manifest).encode()
        with zipfile.ZipFile(archive, "w") as z:
            for name, blob in files.items():
                z.writestr(name, blob)

    def test_only_canonical_main_world_accepted(self):
        bid = self.snapshot()
        self.world.rename(self.saves / "old.ark")
        self.assertEqual(self.done(self.svc.create(self.sid), "failed").error_key, B.K_NO_SAVE)

        def replace(files, manifest):
            prefix = f"SavedArks/{MAP}/"
            name = prefix + MAP + ".ark"
            entry = next(f for f in manifest["files"] if f["path"] == name)
            entry["path"] = prefix + "other.ark"
            files[entry["path"]] = files.pop(name)

        self.rewrite(bid, replace)
        self.env.manager.running.add(self.sid)
        self.assertEqual(self.done(self.svc.verify(bid), "failed").error_key, B.K_BAD_ARCHIVE)
        self.assertEqual(self.done(self.svc.restore(bid, stop=True), "failed").error_key, B.K_BAD_ARCHIVE)
        self.assertNotIn("stop", self.env.manager.names())
        self.assertFalse(self.world.exists())

    def test_nested_mod_state_and_rotations_remain_local(self):
        original = self.world.read_bytes()
        bid = self.snapshot()
        make_sqlite_ark(self.world, rows=42)
        names = ["Mods/889/untracked.bin", "local.db", "mod.tmp", "snapshot.arkrbf", "something.bak"]
        for name in names:
            target = self.saves / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(name.encode())
        newest = self.saves / "new.arkprofile"
        newest.write_bytes(b"new")
        result = self.done(self.svc.restore(bid, parts=["saves"])).result
        self.assertEqual(self.world.read_bytes(), original)
        self.assertFalse(newest.exists())
        for name in names:
            self.assertEqual((self.saves / name).read_bytes(), name.encode())
        self.assertEqual(result["preserved_entries"], len(names) + 1)
        _, pre = self.svc.resolve(result["pre_restore_backup"])
        with zipfile.ZipFile(pre) as archive:
            self.assertEqual(archive.read(f"SavedArks/{MAP}/new.arkprofile"), b"new")
            self.assertFalse(any("untracked.bin" in f for f in archive.namelist()))
            self.assertIn("Manager/server.json", archive.namelist())

    def test_failed_config_commit_rolls_back_world_ini_and_mod_data(self):
        self.gus.write_text("[ServerSettings]\nXPMultiplier=2\n")
        bid = self.snapshot()
        self.gus.write_text("[ServerSettings]\nXPMultiplier=5\n")
        make_sqlite_ark(self.world, rows=77)
        original = self.world.read_bytes()
        extra = self.saves / "mod" / "state"
        extra.parent.mkdir()
        extra.write_bytes(b"mine")
        with patch.object(self.env.store, "update", side_effect=OSError("disk full")):
            job = self.done(self.svc.restore(bid, parts=["saves", "config"]), "failed")
        self.assertEqual(job.error_key, B.K_CONFIG)
        self.assertEqual(self.world.read_bytes(), original)
        self.assertEqual(extra.read_bytes(), b"mine")
        self.assertIn("XPMultiplier=5", self.gus.read_text())
        self.assertFalse(list(self.saves.parent.glob("*.restore-old-*")))

    def test_external_hardlink_blocks_before_shutdown(self):
        bid = self.snapshot()
        source = self.env.tmp / "private.txt"
        source.write_bytes(b"unrelated")
        os.link(source, self.saves / "extra")
        self.env.manager.running.add(self.sid)
        job = self.done(self.svc.restore(bid, stop=True, parts=["saves"]), "failed")
        self.assertEqual(job.error_key, B.K_LIVE_PATH)
        self.assertNotIn("stop", self.env.manager.names())
        self.assertEqual(source.read_bytes(), b"unrelated")

    def test_file_added_immediately_before_rename_is_not_deleted(self):
        bid = self.snapshot()
        late = self.saves / "late.arkprofile"
        original = os.replace

        def race(src, dst):
            if Path(src) == self.saves:
                late.write_bytes(b"added during swap")
            return original(src, dst)

        with patch.object(B.os, "replace", race):
            job = self.done(self.svc.restore(bid, parts=["saves"]), "failed")
        self.assertEqual(job.error_key, B.K_PREVIEW)
        self.assertEqual(late.read_bytes(), b"added during swap")
        self.assertTrue(self.world.exists())

    def test_settings_survive_reapply_with_current_access(self):
        self.gus.write_text("[ServerSettings]\nXPMultiplier=2\nServerPassword=OldJoin\n"
                            "ServerAdminPassword=OldAdmin\nRCONPort=12345\nRCONEnabled=False\n"
                            "SpectatorPassword=OldSpectator\n[Mod]\nValue=leave-me-alone\n")
        bid = self.snapshot()
        self.gus.write_text("[ServerSettings]\nXPMultiplier=5\nSpectatorPassword=CurrentSpectator\n")

        def update(data):
            cs.find(data, "installs", self.env.iid).update(settings={XP: 5}, admin_password="NewAdmin")
            cs.find(data, "servers", self.sid)["server_password"] = "NewJoin"

        self.env.store.update(update)
        before = self.gus.read_bytes()
        preview = self.svc.restore_preview(bid)
        self.assertEqual(before, self.gus.read_bytes())
        self.assertNotIn("OldJoin", json.dumps(preview))
        self.assertNotIn("NewAdmin", json.dumps(preview))
        self.assertNotIn("blocked", preview["config"])
        self.assertIn({"key": "XPMultiplier", "before": 5, "after": 2}, preview["config"]["changes"])
        self.done(self.svc.restore(bid, parts=["config"], preview_token=preview["token"]))
        install = self.env.store.install(self.env.iid)
        self.assertEqual(install["settings"][XP], 2)
        cat = SettingsCatalog(paths.bundle_dir(), self.env.data)
        cat.is_running = lambda _: False
        for apply in (False, True):
            if apply:
                cat.write_install_ini(install, self.env.store.servers(), [])
            doc = ue_ini.IniDocument.load(self.gus)
            self.assertEqual(float(doc.get("ServerSettings", "XPMultiplier")), 2)
            self.assertEqual(doc.get("ServerSettings", "ServerPassword"), "NewJoin")
            self.assertEqual(doc.get("ServerSettings", "ServerAdminPassword"), "NewAdmin")
            self.assertEqual(doc.get("ServerSettings", "SpectatorPassword"), "CurrentSpectator")
            self.assertEqual(doc.get("ServerSettings", "RCONPort"), "27020")
            self.assertTrue(ue_ini.parse_bool(doc.get("ServerSettings", "RCONEnabled")))
            self.assertEqual(doc.get("Mod", "Value"), "leave-me-alone")

    def test_shared_installation_only_blocks_config(self):
        bid = self.snapshot()
        peer = cs.new_server("Peer", "Ragnarok_WP", self.env.iid, 7799, 27999)
        self.env.store.update(lambda data: data["servers"].append(peer))
        self.env.manager.running.update({self.sid, peer["id"]})
        row = self.svc.restore_preview(bid)["config"]
        self.assertEqual(row["others"], ["Peer"])
        self.assertEqual(row["blocked"], B.K_SHARED_CONFIG)
        job = self.done(self.svc.restore(bid, stop=True, parts=["config"]), "failed")
        self.assertEqual(job.error_key, B.K_SHARED_CONFIG)
        self.assertNotIn("stop", self.env.manager.names())
        self.done(self.svc.restore(bid, stop=True, parts=["saves"]))

    def test_invalid_ini_blocks_config_before_downtime(self):
        self.gus.write_text("[ServerSettings]\nXPMultiplier=invalid\n")
        bid = self.snapshot()
        self.env.manager.running.add(self.sid)
        self.assertEqual(self.svc.restore_preview(bid)["config"]["blocked"], B.K_CONFIG)
        job = self.done(self.svc.restore(bid, stop=True, parts=["config"]), "failed")
        self.assertEqual(job.error_key, B.K_CONFIG)
        self.assertNotIn("stop", self.env.manager.names())

    def test_garbage_config_and_corrupt_safety_copy_do_not_damage_healthy_source(self):
        self.gus.write_text("not an ini file")
        bid = self.snapshot()
        self.assertEqual(self.svc.restore_preview(bid)["config"]["blocked"], B.K_CONFIG)
        before = self.world.read_bytes()
        verify = B.verify_backup

        def faulty_safety(*args, **kwargs):
            if kwargs.get("_safety_check"):
                raise B.BackupError("damaged pre-restore", B.K_CHECKSUM, file="pre")
            return verify(*args, **kwargs)

        with patch.object(B, "verify_backup", faulty_safety):
            job = self.done(self.svc.restore(bid, parts=["saves"]), "failed")
        self.assertEqual(job.error_key, B.K_CHECKSUM)
        self.assertEqual(before, self.world.read_bytes())
        self.assertFalse(self.svc._known_bad(self.svc.resolve(bid)[1]))

    def test_cold_backup_refuses_linked_source(self):
        outside = self.env.tmp / "private"
        outside.write_bytes(b"do not include me")
        os.link(outside, self.saves / "new.arkprofile")
        self.assertEqual(self.done(self.svc.create(self.sid), "failed").error_key, B.K_LIVE_PATH)
        self.assertFalse(self.svc.list(self.sid)["backups"])

    def cluster(self, name):
        row = cs.new_cluster(name, str(self.env.tmp))
        target = Path(row["dir"]) / row["cluster_id"]
        target.mkdir(parents=True)
        player = target / "0002abc"
        player.write_text(name)

        def assign(data):
            data["clusters"].append(row)
            cs.find(data, "servers", self.sid)["cluster_id"] = row["id"]

        self.env.store.update(assign)
        return player

    def test_cluster_identity_checked_even_without_preview(self):
        old = self.cluster("Alpha")
        bid = self.snapshot()
        new = self.cluster("Beta")
        self.env.manager.running.add(self.sid)
        self.assertEqual(self.svc.restore_preview(bid)["cluster"]["blocked"], B.K_CLUSTER_ID)
        job = self.done(self.svc.restore(bid, stop=True, parts=["cluster"]), "failed")
        self.assertEqual(job.error_key, B.K_CLUSTER_ID)
        self.assertNotIn("stop", self.env.manager.names())
        self.assertEqual(old.read_text(), "Alpha")
        self.assertEqual(new.read_text(), "Beta")

    def test_legacy_cluster_uses_verified_manager_copy(self):
        player = self.cluster("Alpha")
        bid = self.snapshot()
        self.rewrite(bid, lambda _, man: man.pop("cluster_origin"))
        player.write_bytes(b"new")
        self.assertNotIn("blocked", self.svc.restore_preview(bid)["cluster"])
        self.done(self.svc.restore(bid, parts=["cluster"]))
        self.assertEqual(player.read_text(), "Alpha")

    def test_changed_target_invalidates_preview(self):
        bid = self.snapshot()
        token = self.svc.restore_preview(bid)["token"]
        self.cluster("Beta")
        with self.assertRaises(U.OpsError) as raised:
            self.svc.restore(bid, parts=["saves"], preview_token=token)
        self.assertEqual(raised.exception.key, B.K_PREVIEW)

    def test_preview_rejects_live_access_ini_and_state_changes(self):
        bid = self.snapshot()

        def admin(data):
            cs.find(data, "installs", self.env.iid)["admin_password"] = "NewAdmin"

        for change in (lambda: self.env.server_update(server_password="NewJoin"),
                       lambda: self.env.store.update(admin),
                       lambda: self.env.server_update(ports={"rcon": 27123}),
                       lambda: self.gus.write_text("[ServerSettings]\nXPMultiplier=30\n"),
                       lambda: self.env.manager.running.add(self.sid)):
            preview = self.svc.restore_preview(bid)
            change()
            with self.assertRaises(U.OpsError) as raised:
                self.svc.restore(bid, stop=True, parts=["config"], preview_token=preview["token"])
            self.assertEqual(raised.exception.key, B.K_PREVIEW)
        self.assertNotIn("stop", self.env.manager.names())

    def test_failed_safety_copy_restarts_original_and_keeps_ini(self):
        bid = self.snapshot()
        self.env.manager.running.add(self.sid)
        make_sqlite_ark(self.world, rows=33)
        original = self.world.read_bytes()
        self.gus.write_text("[ServerSettings]\nXPMultiplier=5\n")
        with patch.object(B, "create_backup", side_effect=B.BackupError("disk full", B.K_DISK)):
            job = self.done(self.svc.restore(bid, stop=True, parts=["saves", "config"]), "failed")
        self.assertEqual(job.error_key, B.K_DISK)
        self.assertIn("XPMultiplier=5", self.gus.read_text())
        self.assertEqual(self.world.read_bytes(), original)
        self.assertTrue(self.env.manager.is_running(self.sid))
        self.assertEqual(self.env.manager.calls[-1][2]["reason"], "restore_failed")

    def test_disappearing_process_is_not_an_authorized_stop(self):
        bid = self.snapshot()
        self.env.manager.running.add(self.sid)
        make_sqlite_ark(self.world, rows=33)
        original = self.world.read_bytes()

        def stop(sid, **options):
            self.env.manager.running.discard(sid)
            job = FakeJob("stop", sid)
            job.result = {"was_running": False}
            return job

        with patch.object(self.env.manager, "stop", stop):
            job = self.done(self.svc.restore(bid, stop=True), "failed")
        self.assertEqual(job.error_key, B.K_STOP_FAILED)
        self.assertEqual(self.world.read_bytes(), original)
        self.assertNotIn("start", self.env.manager.names())

    def test_manager_conflict_preserves_translatable_error(self):
        from app.manager import ManagerError
        bid = self.snapshot()
        conflict = ManagerError(409, "restore_in_progress", "error.restore_in_progress", sid=self.sid)
        with patch.object(self.env.manager, "restore_guard", side_effect=conflict, create=True):
            job = self.done(self.svc.restore(bid), "failed")
        self.assertEqual(job.error_key, conflict.key)
        self.assertEqual(self.env.types("toast")[-1]["data"]["key"], conflict.key)
        for language in ("en", "de"):
            path = paths.bundle_dir() / "web" / "i18n" / language / "core.json"
            self.assertTrue(json.loads(path.read_text(encoding="utf-8"))[conflict.key])

    def test_target_rechecked_inside_guard(self):
        bid = self.snapshot()
        self.env.manager.running.add(self.sid)

        @contextmanager
        def guard(sid, parts):
            self.cluster("Beta")
            yield

        with patch.object(self.env.manager, "restore_guard", guard, create=True):
            job = self.done(self.svc.restore(bid, stop=True), "failed")
        self.assertEqual(job.error_key, B.K_PREVIEW)
        self.assertNotIn("stop", self.env.manager.names())

    def test_guard_covers_online_wait_and_refuses_false_success(self):
        bid = self.snapshot()
        self.env.manager.running.add(self.sid)
        events = []

        @contextmanager
        def guard(sid, parts):
            events.append("enter")
            yield
            events.append("exit")

        def start(sid, reason, wait_online):
            events.append((reason, wait_online))
            self.env.manager.running.add(sid)
            job = FakeJob("start", sid)
            job.result = {"online": False}
            job.wait = lambda timeout: events.append("wait") or True
            return job

        with patch.object(self.env.manager, "restore_guard", guard, create=True), \
                patch.object(self.env.manager, "start", start):
            result = self.done(self.svc.restore(bid, stop=True)).result
        self.assertEqual(events, ["enter", ("restore", True), "wait", "exit"])
        self.assertFalse(result["started"])
        self.assertEqual(result["start_status"], "failed")
        self.assertIsNotNone(result["pre_restore_backup"])
        keys = [ev["data"].get("key") for ev in self.env.types("toast")]
        self.assertIn(B.K_START_FAILED, keys)
        self.assertNotIn(B.T_RESTORED, keys)

