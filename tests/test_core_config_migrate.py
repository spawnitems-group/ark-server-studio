import copy
import json
import tempfile
import unittest
from pathlib import Path

from _core_helpers import V1_FALLBACK
from app import config_migrate as cm
from app import config_store as cs

GUS = "GameUserSettings.ini|ServerSettings|"
GAME = "Game.ini|/script/shootergame.shootergamemode|"


def _v1():
    return copy.deepcopy(V1_FALLBACK)


class MigrateTest(unittest.TestCase):
    def test_invalid_collections_preserve_current_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = cs.ConfigStore(Path(tmp) / "config.json")
            store.update(lambda c: c["app"].update(lang="de"))
            before = store.path.read_bytes()
            for bad in ({"servers": {}}, {"servers": [None]}, {"installs": [{"id": []}]},
                        {"servers": [], "notifications": {"discord": 1}}):
                with self.assertRaises(cs.ConfigError):
                    cm.import_config(bad, store)
                self.assertEqual(store.path.read_bytes(), before)
                self.assertEqual(store.app()["lang"], "de")

    def test_detect(self):
        self.assertTrue(cm.is_v1(_v1()))
        self.assertFalse(cm.is_v1(cs.default_config()))
        self.assertFalse(cm.is_v1({"foo": 1}))

    def test_fixture_migration(self):
        v1 = _v1()
        cfg, notes = cm.migrate_v1(v1, source_path=Path("/x/ArkServerManager/data/config.json"))
        self.assertEqual(cs.validate(cfg), [])
        inst, srv = cfg["installs"][0], cfg["servers"][0]
        self.assertEqual(inst["admin_password"], v1["admin_password"])
        self.assertEqual(srv["name"], v1["server_name"])
        self.assertEqual(srv["session_name"], v1["server_name"])
        self.assertEqual(srv["ports"], {"game": 7777, "rcon": 27020})
        self.assertEqual(srv["player_slots"], v1["player_slots"])
        self.assertFalse(srv["battleye"])                       # -EAC -> battleye false
        self.assertEqual(srv["platforms"], "ALL")
        self.assertTrue(inst["path"].endswith("server"))          # v1 layout: <install_dir>/server
        st = inst["settings"]
        self.assertEqual(st[GUS + "XPMultiplier"], 2.0)
        self.assertEqual(st[GAME + "BabyMatureSpeedMultiplier"], 125.0)
        self.assertNotIn(GAME + "MatingIntervalMultiplier", st)    # equals ASA default -> dropped
        self.assertNotIn(GUS + "MaxTamedDinos_SoftTameLimit", st)
        self.assertNotIn(GUS + "serverPVE", st)                    # pvp true = default
        self.assertTrue(any("EAC" in n for n in notes))

    def test_install_dir_mods_pve_map(self):
        v1 = _v1()
        v1.update(install_dir="D:\\Games\\Ark\\", mods=["Cool Mod (928708)", "929420", "x 928708"],
                  pvp=False, map="Ragnarok", port="7790", crossplay="pc+xsx")
        cfg, _ = cm.migrate_v1(v1)
        inst, srv = cfg["installs"][0], cfg["servers"][0]
        self.assertEqual(inst["path"], "D:\\Games\\Ark\\server")
        self.assertEqual(cfg["app"]["steamcmd_dir"], "D:\\Games\\Ark\\steamcmd")
        self.assertEqual([m["id"] for m in srv["mods"]], ["928708", "929420"])
        self.assertTrue(inst["settings"][GUS + "serverPVE"])
        self.assertEqual(srv["map"], "Ragnarok_WP")
        self.assertEqual(srv["ports"]["game"], 7790)
        self.assertEqual(srv["platforms"], "PC+XSX")

    def test_bad_values_are_sanitised(self):
        v1 = _v1()
        v1.update(server_name='Evil?"Name\n', admin_password="has space", server_password="a b?",
                  port=99999, player_slots=999, xp_rate="abc")
        cfg, notes = cm.migrate_v1(v1)
        self.assertEqual(cs.validate(cfg), [])
        srv = cfg["servers"][0]
        self.assertEqual(srv["name"], "EvilName")
        self.assertEqual(srv["server_password"], "ab")
        self.assertEqual(srv["ports"]["game"], 7777)
        self.assertEqual(srv["player_slots"], 255)
        self.assertNotEqual(cfg["installs"][0]["admin_password"], "has space")

    def test_store_migrates_v1_in_place(self):
        tmp = Path(tempfile.mkdtemp())
        p = tmp / "config.json"
        p.write_text(json.dumps(_v1()), "utf-8")
        s = cs.ConfigStore(p)
        self.assertEqual(s.get()["schema"], 2)
        self.assertEqual(len(s.servers()), 1)

    def test_store_finds_v1_candidate(self):
        tmp = Path(tempfile.mkdtemp())
        old = tmp / "old" / "data" / "config.json"
        old.parent.mkdir(parents=True)
        old.write_text(json.dumps(_v1()), "utf-8")
        s = cs.ConfigStore(tmp / "new" / "config.json", migrate_from=[old])
        self.assertEqual(len(s.servers()), 1)
        self.assertTrue(any(n["key"] == "toast.config_migrated_v1" for n in s.notices))
        self.assertTrue(old.exists())  # source untouched

    def test_import_v1_merge_and_v2_roundtrip(self):
        tmp = Path(tempfile.mkdtemp())
        s = cs.ConfigStore(tmp / "config.json")
        r = cm.import_config(json.dumps(_v1()).encode(), s, backup_dir=tmp / "bk")
        self.assertEqual((r["format"], r["mode"], r["servers"]), ("v1", "replace", 1))
        r = cm.import_config(_v1(), s, backup_dir=tmp / "bk")
        self.assertEqual((r["mode"], r["servers"]), ("merge", 2))
        self.assertEqual(cs.validate(s.get()), [])
        # export without secrets -> import keeps current passwords
        pw = s.get()["installs"][0]["admin_password"]
        exported = cs.strip_secrets(s.get())
        exported["_export"] = {"x": 1}
        r = cm.import_config({"config": exported}, s, backup_dir=tmp / "bk")
        self.assertEqual(r["format"], "v2")
        self.assertTrue(Path(r["backup"]).exists())
        self.assertEqual(s.get()["installs"][0]["admin_password"], pw)

    def test_import_rejects_garbage(self):
        tmp = Path(tempfile.mkdtemp())
        s = cs.ConfigStore(tmp / "config.json")
        for bad in (b"{nope", {"hello": 1}, {"schema": 5, "servers": []}):
            with self.assertRaises(cs.ConfigError):
                cm.import_config(bad, s)

    def test_dry_run_changes_nothing(self):
        tmp = Path(tempfile.mkdtemp())
        s = cs.ConfigStore(tmp / "config.json")
        r = cm.import_config(_v1(), s, dry_run=True)
        self.assertFalse(r["applied"])
        self.assertEqual(s.servers(), [])


if __name__ == "__main__":
    unittest.main()
