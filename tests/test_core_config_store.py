import json
import tempfile
import threading
import unittest
from pathlib import Path

import _core_helpers  # noqa: F401
from app import config_store as cs


def _cfg_with_server():
    cfg = cs.default_config()
    i = cs.new_install(r"E:\Spiele\ArkServer")
    cfg["installs"].append(i)
    cfg["servers"].append(cs.new_server("Mein Server", "TheIsland_WP", i["id"]))
    return cfg


class ConfigStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "config.json"

    def test_repair_unique_stable_passwords_and_boolean_text(self):
        cfg = _cfg_with_server()
        cfg["installs"].append(cs.new_install(str(self.tmp)))
        for inst in cfg["installs"]:
            del inst["admin_password"]
        cfg["servers"][0]["autostart"] = "false"
        self.path.write_text(json.dumps(cfg), "utf8")
        store = cs.ConfigStore(self.path)
        self.assertFalse(store.servers()[0]["autostart"])
        self.assertEqual(len({i["admin_password"] for i in store.installs()}), 2)
        self.assertEqual(store.installs(), cs.ConfigStore(self.path).installs())

    def test_update_detaches_callback_and_import_backups_are_unique(self):
        store = cs.ConfigStore(self.path)
        cfg = _cfg_with_server()
        store.update(lambda _: cfg)
        cfg["servers"].clear()
        self.assertEqual(len(store.servers()), 1)
        first = store.replace(cfg)
        second = store.replace(cfg)
        self.assertNotEqual(first, second)
        self.assertEqual(len(json.loads(first.read_bytes())["servers"]), 1)

    def test_invalid_reference_types_reported(self):
        cfg = _cfg_with_server()
        cfg["servers"][0].update(install_id=[], cluster_id={})
        self.assertTrue(cs.validate(cfg))
        cs.repair(cfg)

    def test_creates_default(self):
        s = cs.ConfigStore(self.path)
        self.assertTrue(self.path.exists())
        self.assertEqual(s.get()["schema"], 2)
        self.assertEqual(cs.validate(s.get()), [])

    def test_get_returns_copy(self):
        s = cs.ConfigStore(self.path)
        c = s.get()
        c["app"]["lang"] = "xx"
        self.assertEqual(s.get()["app"]["lang"], "auto")

    def test_update_persists_and_backup(self):
        s = cs.ConfigStore(self.path)
        s.update(lambda c: c["app"].update(lang="de"))
        s.update(lambda c: c["app"].update(theme="dark"))
        disk = json.loads(self.path.read_text("utf-8"))
        self.assertEqual(disk["app"]["theme"], "dark")
        bak = json.loads((self.tmp / "config.json.bak").read_text("utf-8"))
        self.assertEqual(bak["app"]["lang"], "de")
        self.assertEqual(bak["app"]["theme"], "auto")

    def test_invalid_update_rejected_and_unchanged(self):
        s = cs.ConfigStore(self.path)
        with self.assertRaises(cs.ConfigError):
            s.update(lambda c: c["app"].update(lang="klingon"))
        self.assertEqual(s.get()["app"]["lang"], "auto")
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["app"]["lang"], "auto")

    def test_race_200_concurrent_updates_never_lose_data(self):
        s = cs.ConfigStore(self.path)
        s.update(lambda c: c.__setitem__("installs", [cs.new_install("/srv/ark")]))
        errors = []

        def worker(n):
            try:
                def fn(c):
                    c["app"].setdefault("x_counter", 0)
                    c["app"]["x_counter"] += 1
                    c["app"][f"x_k{n}"] = n
                s.update(fn)
                got = s.get()
                if f"x_k{n}" not in got["app"] or not got["installs"]:
                    errors.append(f"lost data in {n}")
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(200)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(s.get()["app"]["x_counter"], 200)
        reloaded = cs.ConfigStore(self.path).get()
        self.assertEqual(reloaded["app"]["x_counter"], 200)
        self.assertEqual(len(reloaded["installs"]), 1)
        self.assertEqual(sum(1 for k in reloaded["app"] if k.startswith("x_k")), 200)

    def test_corrupt_file_loads_bak_and_keeps_corrupt(self):
        s = cs.ConfigStore(self.path)
        s.update(lambda c: c["app"].update(lang="de"))
        s.update(lambda c: c["app"].update(lang="en"))
        self.path.write_text("{ broken json", "utf-8")
        s2 = cs.ConfigStore(self.path)
        self.assertEqual(s2.get()["app"]["lang"], "de")  # last good (.bak)
        self.assertTrue(list(self.tmp.glob("config.corrupt-*.json")))
        self.assertTrue(any(n["key"] == "toast.config_restored_from_backup" for n in s2.notices))
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["app"]["lang"], "de")

    def test_corrupt_without_backup_starts_fresh_but_keeps_file(self):
        self.path.write_text("not json at all", "utf-8")
        s = cs.ConfigStore(self.path)
        self.assertEqual(s.get()["servers"], [])
        corrupt = list(self.tmp.glob("config.corrupt-*.json"))
        self.assertEqual(len(corrupt), 1)
        self.assertEqual(corrupt[0].read_text("utf-8"), "not json at all")

    def test_missing_config_restored_from_bak(self):
        s = cs.ConfigStore(self.path)
        s.update(lambda c: c["app"].update(lang="de"))
        s.update(lambda c: c["app"].update(lang="en"))
        self.path.unlink()
        self.assertEqual(cs.ConfigStore(self.path).get()["app"]["lang"], "de")

    def test_repair_on_load(self):
        cfg = _cfg_with_server()
        cfg["servers"][0]["ports"] = {"game": "7777", "rcon": 27020.0}
        cfg["servers"][0]["map"] = None
        self.path.write_text(json.dumps(cfg), "utf-8")
        s = cs.ConfigStore(self.path)
        srv = s.servers()[0]
        self.assertEqual(srv["ports"], {"game": 7777, "rcon": 27020})
        self.assertEqual(srv["map"], "TheIsland_WP")

    def test_preexisting_error_does_not_block_unrelated_update(self):
        cfg = _cfg_with_server()
        cfg["servers"][0]["session_name"] = 'bad?"name'
        self.path.write_text(json.dumps(cfg), "utf-8")
        s = cs.ConfigStore(self.path)
        s.update(lambda c: c["app"].update(lang="de"))  # must not raise
        self.assertEqual(s.app()["lang"], "de")

    def test_newer_schema_never_overwritten(self):
        self.path.write_text(json.dumps({"schema": 99, "servers": []}), "utf-8")
        cs.ConfigStore(self.path)
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["schema"], 99)

    def test_validate_rules(self):
        cfg = _cfg_with_server()
        self.assertEqual(cs.validate(cfg), [])
        s2 = cs.new_server("Zwei", "Ragnarok_WP", cfg["installs"][0]["id"], 7778, 27021)
        cfg["servers"].append(s2)
        self.assertTrue(any("already used" in e for e in cs.validate(cfg)))
        cfg["servers"].pop()
        cfg["servers"][0]["server_password"] = 'a?b'
        cfg["clusters"].append(cs.new_cluster("C", "/x"))
        cfg["clusters"][0]["cluster_id"] = "x"
        cfg["installs"][0]["path"] = r"\\evil\share"
        errs = " | ".join(cs.validate(cfg))
        self.assertIn("server_password", errs)
        self.assertIn("cluster_id", errs)
        self.assertIn("UNC", errs)

    def test_strip_secrets(self):
        cfg = _cfg_with_server()
        cfg["servers"][0]["server_password"] = "geheim"
        cfg["notifications"]["discord"].append(cs.new_webhook(url="https://discord.com/api/webhooks/1/x"))
        out = cs.strip_secrets(cfg)
        dump = json.dumps(out)
        self.assertNotIn("geheim", dump)
        self.assertNotIn(cfg["installs"][0]["admin_password"], dump)
        self.assertNotIn("webhooks/1/x", dump)
        self.assertTrue(out["servers"][0]["server_password_set"])

    def test_replace_writes_backup_copy(self):
        s = cs.ConfigStore(self.path)
        dest = s.replace(_cfg_with_server(), backup_dir=self.tmp / "bk")
        self.assertTrue(dest and dest.exists())
        self.assertEqual(len(s.servers()), 1)


if __name__ == "__main__":
    unittest.main()
