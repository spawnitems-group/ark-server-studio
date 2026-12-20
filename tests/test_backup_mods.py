"""Regression tests for the offline restore preview and isolated staging."""
import json
import sys
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env, MAP  # noqa: E402

from app import api_ops, backup_mods, backups, services  # noqa: E402,F401
from app.web.router import ApiError, Request, match  # noqa: E402


class BackupModTests(unittest.TestCase):
    def setUp(self):
        self.e = Env()
        self.addCleanup(self.e.cleanup)
        self.s = backups.BackupService(self.e.manager, self.e.store, data_dir=self.e.data, jobs=self.e.jobs,
                                       bus=self.e.bus, min_free_bytes=0)
        self.sid = self.e.sid
        self.lib = (self.e.install_dir / "ShooterGame" / "Binaries" / "Win64" / "ShooterGame"
                    / "ModsUserData" / "83374" / "library.json")
        self.lib.parent.mkdir(parents=True)
        self.lib.write_text("{}")

    def library(self, versions):
        self.lib.write_text(json.dumps({"installedMods": [
            {"details": {"iD": mid, "name": "Local " + mid}, "installedFile": {"iD": file_id, "version": "1.0"}}
            for mid, file_id in versions.items()]}), encoding="utf-8-sig")

    def select(self, active=(), passive=()):
        self.e.server_update(mods=[{"id": mid, "enabled": True} for mid in active], passive_mods=list(passive))

    def make(self):
        return self.s.create_sync(self.sid, label="manual")["id"]

    def old(self, files):
        config = replace(self.s.config_for(self.sid), mod_snapshot=None)
        return backups.make_bid(self.sid, backups.create_backup(config, extra_blobs=files))

    def get(self, bid):
        path = f"/api/backups/{bid}/mods"
        fn, params, _ = match("GET", path)
        self.assertIsNotNone(fn)
        with patch.object(services, "backups", self.s):
            return fn(Request(method="GET", path=path, params=params, query={}, json={}))

    def test_preview_runs_without_rcon_network_or_install_scan(self):
        self.e.server_update(mods=[{"id": "12345"}, {"id": "22222", "enabled": False}],
                             passive_mods=["12345", "33333"], server_password="private")
        self.library({"12345": 77777, "33333": 99999, "22222": 12312})
        with patch("socket.socket.connect", side_effect=AssertionError("network")), \
                patch("app.steam.scan_installed_mods", side_effect=AssertionError("full disk scan")):
            bid = self.make()
            self.e.manager.running.add(self.sid)
            _, path = self.s.resolve(bid)
            initial = backups.sha256_file(path)
            report = self.get(bid)
            self.assertEqual(report["status"], "match")
            self.assertEqual(report["source"], "inventory")
            self.assertEqual([r["id"] for r in report["rows"]], ["12345", "33333"])
            self.assertEqual(report["rows"][0]["before"], {"position": 1, "mode": "active", "file_id": "77777"})
            self.assertEqual(report["rows"][1]["before"], {"position": 1, "mode": "passive", "file_id": "99999"})
            self.assertNotIn("private", json.dumps(report))
            self.assertNotIn("install", json.dumps(report))
            with zipfile.ZipFile(path) as z:
                inv = json.loads(z.read(backup_mods.MEMBER))
            self.assertEqual(inv, {"format": 1, "mods": [
                {"id": "12345", "mode": "active", "file_id": "77777"},
                {"id": "33333", "mode": "passive", "file_id": "99999"}]})
            self.assertEqual(initial, backups.sha256_file(path))
            self.assertFalse(self.e.manager.calls)

    def test_membership_mode_order_and_installed_file_ids(self):
        self.select(["11111", "22222", "33333", "44444"], ["55555"])
        self.library({"11111": 70001, "22222": 70002, "33333": 70003, "55555": 70005})
        bid = self.make()
        self.select(["99999", "33333", "11111", "55555"], ["22222"])
        self.library({"11111": 80001, "22222": 70002, "33333": 70003})
        report = self.get(bid)
        self.assertEqual(report["status"], "changed")
        flags = {r["id"]: r["flags"] for r in report["rows"]}
        self.assertEqual(flags, {"11111": ["order", "version"], "22222": ["mode"], "33333": ["order"],
                                 "44444": ["missing"], "55555": ["mode", "unknown"], "99999": ["extra"]})
        self.assertEqual(report["counts"]["changed"], 6)
        self.assertEqual(report["counts"]["unknown"], 1)

    def test_front_insertion_is_not_a_reorder(self):
        self.select(["10101", "10102"], ["10103", "10104"])
        bid = self.make()
        self.select(["20202", "10101", "10102"], ["20204", "10103", "10104"])
        report = self.get(bid)
        self.assertEqual(report["counts"]["order"], 0)
        self.assertEqual(report["counts"]["extra"], 2)
        self.assertEqual(report["counts"]["unknown"], 4)

    def test_mod_map_is_included_for_normal_launch(self):
        server = {"map": "TheIsland_WP", "mods": [{"id": "11111"}], "passive_mods": ["22222"]}
        with patch("app.instance.map_mod_id", return_value="22222"):
            rows = json.loads(backup_mods.snapshot(server, self.e.install_dir))["mods"]
        self.assertEqual([m["id"] for m in rows], ["22222", "11111"])
        self.assertEqual([m["mode"] for m in rows], ["active", "active"])

    def test_missing_or_damaged_library_never_confirms_unknown_versions(self):
        self.select(["11111"])
        self.lib.unlink()
        bid = self.make()
        self.assertEqual(self.get(bid)["status"], "partial")
        self.library({"11111": 55555})
        self.assertEqual(self.get(bid)["rows"][0]["flags"], ["unknown"])
        bid = self.make()
        self.lib.write_bytes(b"{broken")
        self.assertEqual(self.get(bid)["status"], "partial")

    def test_empty_legacy_and_missing_data_are_distinct(self):
        self.assertEqual(self.get(self.make())["status"], "match")
        self.assertEqual(self.get(self.old({}))["status"], "unavailable")
        self.select(["11111"])
        info = {"server": {"map": MAP, "mods": [{"id": "11111", "enabled": True}], "passive_mods": [],
                           "extra_args": "?ServerPassword=private", "schedules": ["private"]},
                "install": {"path": "private", "admin_password": "private"}}
        bid = self.old({backup_mods.LEGACY_MEMBER: json.dumps(info)})
        report = self.get(bid)
        self.assertEqual(report["source"], "legacy")
        self.assertEqual(report["status"], "partial")
        self.assertNotIn("private", json.dumps(report))
        self.select()
        self.assertEqual(self.get(bid)["counts"]["missing"], 1)

    def test_invalid_or_oversized_inventory_does_not_leak_data(self):
        for doc in ({"format": 1, "mods": [{"id": "private", "mode": "active"}]},
                    {"format": 2, "mods": []}, {}, {"format": 1, "mods": ["bad"]}):
            bid = self.old({backup_mods.MEMBER: json.dumps(doc)})
            report = self.get(bid)
            self.assertEqual(report["status"], "unavailable")
            self.assertNotIn("private", json.dumps(report))
        with patch.object(backup_mods, "MAX_RECORD", 8):
            self.assertEqual(self.get(self.make())["status"], "unavailable")

    def test_tampered_snapshot_is_rejected_even_when_zip_crc_matches(self):
        self.select(["11111"])
        bid = self.make()
        _, path = self.s.resolve(bid)
        with zipfile.ZipFile(path) as z:
            files = {f: z.read(f) for f in z.namelist()}
        files[backup_mods.MEMBER] = files[backup_mods.MEMBER].replace(b"11111", b"12345")
        with zipfile.ZipFile(path, "w") as z:
            for name, blob in files.items():
                z.writestr(name, blob)
        with self.assertRaises(ApiError) as err:
            self.get(bid)
        self.assertEqual(err.exception.status, 400)
        self.assertFalse(self.e.manager.calls)

    def test_pre_restore_preserves_current_loadout(self):
        self.select(["11111"])
        bid = self.make()
        self.select(["22222"])
        self.library({"22222": 33333})
        job = self.s.restore(bid, parts=["saves"])
        self.assertTrue(job.wait(15))
        self.assertEqual(job.state, "done", job.error)
        pre = job.result["pre_restore_backup"]
        preview = self.get(pre)
        self.assertEqual(preview["status"], "match")
        self.assertEqual(preview["rows"][0]["before"]["file_id"], "33333")
        self.assertEqual(self.get(bid)["status"], "changed")

    def test_restore_with_missing_mod_can_leave_server_offline(self):
        self.select(["11111"])
        bid = self.make()
        self.select()
        self.e.manager.running.add(self.sid)
        self.assertEqual(self.get(bid)["counts"]["missing"], 1)
        job = self.s.restore(bid, stop=True, start_after=False, parts=["saves"])
        self.assertTrue(job.wait(15))
        self.assertEqual(job.state, "done", job.error)
        self.assertFalse(job.result["started"])
        self.assertFalse(self.e.manager.is_running(self.sid))
        self.assertNotIn("start", self.e.manager.names())

    def test_malformed_legacy_records_do_not_confirm_a_match(self):
        for mods in ([{}], [{"id": ""}], ["xxx"], [{"id": "12345", "enabled": "false"}]):
            bid = self.old({backup_mods.LEGACY_MEMBER: json.dumps({"server": {"mods": mods}})})
            self.assertEqual(self.get(bid)["status"], "unavailable")

    def test_trial_stages_only_saves(self):
        _, path = self.s.resolve(self.make())
        stage = self.e.tmp / "trial"
        report = backups.verify_backup(self.s.config_for(self.sid), path, staging=stage, saves_only=True)
        self.assertIn("config", report["parts"])
        self.assertEqual([p.name for p in stage.iterdir()], ["SavedArks"])
        self.assertTrue((stage / "SavedArks" / MAP / f"{MAP}.ark").is_file())
