"""HTTP handlers of app/api_settings.py, called directly with a real ConfigStore (no network)."""
import email.message
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import api_settings as api  # noqa: E402
from app import services  # noqa: E402
from app.catalog import SettingsCatalog  # noqa: E402
from app.config_store import ConfigStore, new_install, new_server  # noqa: E402
from app.ue_ini import IniDocument  # noqa: E402
from app.web.router import ApiError, Request, Response, match  # noqa: E402

GUS = "GameUserSettings.ini|ServerSettings|"
GAME = "Game.ini|/script/shootergame.shootergamemode|"


def hdrs(**kw):
    m = email.message.Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


class Api(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        root = Path(self.td.name)
        self.saved = {k: getattr(services, k) for k in ("store", "catalog", "manager")}
        services.store = ConfigStore(root / "config.json")
        services.catalog = SettingsCatalog(ROOT / "data", root)
        services.manager = None
        self.running = set()
        services.catalog.is_running = lambda sid: sid in self.running
        inst = new_install(str(root / "ark"))
        srv = new_server("Island", "TheIsland_WP", inst["id"])
        srv2 = new_server("Center", "TheCenter_WP", inst["id"], 7779, 27021)
        srv2["order"] = 2

        def add(cfg):
            cfg["installs"].append(inst)
            cfg["servers"] += [srv, srv2]
        services.store.update(add)
        self.iid, self.sid, self.sid2 = inst["id"], srv["id"], srv2["id"]
        self.paths = services.catalog.ini_paths(inst)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(services, k, v)
        self.td.cleanup()

    def call(self, method, path, json=None, query=None, headers=None):
        fn, params, exists = match(method, path)
        self.assertIsNotNone(fn, f"no route {method} {path}")
        return fn(Request(method=method, path=path, params=params, query=query or {},
                          json=json if json is not None else {}, headers=headers or hdrs()))

    def install(self):
        return services.store.install(self.iid)

    # -------------------------------------------------------------- catalog & meta
    def test_catalog_etag(self):
        r = self.call("GET", "/api/catalog")
        self.assertIsInstance(r, Response)
        self.assertEqual(r.status, 200)
        self.assertGreater(len(r.body), 100000)
        r2 = self.call("GET", "/api/catalog", headers=hdrs(If_None_Match=r.headers["ETag"]))
        self.assertEqual(r2.status, 304)
        self.assertEqual(r2.body, b"")

    def test_maps_presets_dinos_meta(self):
        self.assertEqual(len(self.call("GET", "/api/maps")), 30)
        self.assertEqual(len(self.call("GET", "/api/presets")), 6)
        self.assertEqual(len(self.call("GET", "/api/dinos")["species"]), 131)
        self.assertEqual(self.call("GET", "/api/catalog/meta")["essentials"][0], GUS + "ShowFloatingDamageText")

    def test_effects(self):
        r = self.call("POST", "/api/effects", {"values": {"TamingSpeedMultiplier": 5, "XPMultiplier": "x"}, "lang": "de"})
        self.assertEqual(r["taming"]["factor"], 5)
        self.assertIn(GUS + "XPMultiplier", r["errors"])
        self.assertIn("Zähmen", r["taming"]["text"]["text"])

    # -------------------------------------------------------------- settings flow
    def test_get_settings(self):
        r = self.call("GET", f"/api/servers/{self.sid}/settings")
        self.assertEqual(r["values"][GUS + "XPMultiplier"], 1.0)
        self.assertEqual(r["shared_with"], [self.sid2])
        self.assertEqual(r["preset"]["id"], None)
        self.assertIn("gus", r["ini_paths"])
        with self.assertRaises(ApiError) as cm:
            self.call("GET", "/api/servers/s_nope/settings")
        self.assertEqual(cm.exception.status, 404)

    def test_preview_put_history_undo(self):
        pv = self.call("POST", f"/api/servers/{self.sid}/settings/preview",
                       {"values": {"XPMultiplier": 2.5, "ShowFloatingDamageText": True}})
        self.assertEqual({c["key"] for c in pv["changes"]}, {"XPMultiplier", "ShowFloatingDamageText"})
        self.assertEqual(pv["errors"], {})
        self.assertFalse(pv["restart_required"])
        r = self.call("PUT", f"/api/servers/{self.sid}/settings",
                      {"values": {"XPMultiplier": 2.5, "ShowFloatingDamageText": True}})
        self.assertTrue(r["saved"])
        self.assertTrue(r["written"])
        self.assertEqual(self.install()["settings"][GUS + "XPMultiplier"], 2.5)
        g = IniDocument.load(self.paths["gus"])
        self.assertEqual(g.get("ServerSettings", "ShowFloatingDamageText"), "True")
        # nothing changed -> no-op
        self.assertFalse(self.call("PUT", f"/api/servers/{self.sid}/settings", {"values": {"XPMultiplier": 2.5}})["saved"])
        # reset back to default removes it from storage and INI
        self.call("PUT", f"/api/servers/{self.sid}/settings", {"reset": ["XPMultiplier"]})
        self.assertNotIn(GUS + "XPMultiplier", self.install()["settings"])
        self.assertIsNone(IniDocument.load(self.paths["gus"]).get("ServerSettings", "XPMultiplier"))
        hist = self.call("GET", f"/api/servers/{self.sid}/settings/history")["entries"]
        self.assertEqual(len(hist), 2)
        u = self.call("POST", f"/api/servers/{self.sid}/settings/undo", {})
        self.assertTrue(u["restored"])
        self.assertEqual(self.install()["settings"][GUS + "XPMultiplier"], 2.5)
        self.call("POST", f"/api/servers/{self.sid}/settings/undo", {})
        self.assertEqual(self.install()["settings"], {})
        with self.assertRaises(ApiError) as cm:
            self.call("POST", f"/api/servers/{self.sid}/settings/undo", {})
        self.assertEqual(cm.exception.status, 409)

    def test_put_invalid(self):
        with self.assertRaises(ApiError) as cm:
            self.call("PUT", f"/api/servers/{self.sid}/settings",
                      {"values": {"XPMultiplier": "lots", "ServerAdminPassword": "x", "BanListURL": "a\nb"}})
        self.assertEqual(cm.exception.status, 400)
        errs = cm.exception.params["errors"]
        self.assertEqual(set(errs), {GUS + "XPMultiplier", GUS + "ServerAdminPassword", GUS + "BanListURL"})
        self.assertEqual(self.install()["settings"], {})
        with self.assertRaises(ApiError):
            self.call("PUT", f"/api/servers/{self.sid}/settings", {"values": [1, 2]})

    def test_overrides_per_map(self):
        r = self.call("PUT", f"/api/servers/{self.sid}/settings",
                      {"values": {"XPMultiplier": 2}, "overrides": {"XPMultiplier": 4}})
        self.assertTrue(r["saved"])
        s = services.store.server(self.sid)
        self.assertEqual(s["overrides"], {GUS + "XPMultiplier": 4.0})
        got = self.call("GET", f"/api/servers/{self.sid}/settings")
        self.assertEqual(got["values"][GUS + "XPMultiplier"], 4.0)
        self.assertEqual(got["cmdline_preview"]["overrides"], ["?XPMultiplier=4.0"])
        other = self.call("GET", f"/api/servers/{self.sid2}/settings")
        self.assertEqual(other["cmdline_preview"]["overrides"], ["?XPMultiplier=2.0"])
        with self.assertRaises(ApiError):
            self.call("PUT", f"/api/servers/{self.sid}/settings", {"overrides": {"BabyMatureSpeedMultiplier": 3}})

    def test_running_server_defers_ini(self):
        self.running = {self.sid2}
        r = self.call("PUT", f"/api/servers/{self.sid}/settings", {"values": {"XPMultiplier": 3}})
        self.assertTrue(r["saved"])
        self.assertFalse(r["written"])
        self.assertTrue(r["restart_required"])
        self.assertFalse(Path(self.paths["gus"]).exists())
        self.assertIn("settings.warn.ini_running", [w["key"] for w in r["warnings"]])

    def test_preset_dry_run_and_apply(self):
        d = self.call("POST", f"/api/servers/{self.sid}/preset", {"preset": "boosted_x10", "dry_run": True})
        self.assertTrue(d["dry_run"])
        self.assertEqual(d["mode"], "replace")
        self.assertIn("XPMultiplier", {c["key"] for c in d["changes"]})
        self.assertEqual(self.install()["settings"], {})
        a = self.call("POST", f"/api/servers/{self.sid}/preset", {"preset": "boosted_x10"})
        self.assertTrue(a["saved"])
        self.assertEqual(self.install()["settings"][GUS + "XPMultiplier"], 10.0)
        self.assertEqual(self.call("GET", f"/api/servers/{self.sid}/settings")["preset"]["id"], "boosted_x10")
        m = self.call("POST", f"/api/servers/{self.sid}/preset", {"preset": "fast_breeding", "mode": "merge"})
        self.assertTrue(m["saved"])
        st = self.install()["settings"]
        self.assertEqual(st[GUS + "XPMultiplier"], 10.0)
        self.assertEqual(st[GAME + "BabyMatureSpeedMultiplier"], 125.0)
        with self.assertRaises(ApiError) as cm:
            self.call("POST", f"/api/servers/{self.sid}/preset", {"preset": "nope"})
        self.assertEqual(cm.exception.status, 404)

    # -------------------------------------------------------------- raw INI
    def test_merge_and_preview_revision(self):
        path = f"/api/servers/{self.sid}/ini/gus"
        basis = "[ServerSettings]\nXPMultiplier=2\nTamingSpeedMultiplier=3\n"
        self.call("PUT", path, {"text": basis})
        file = Path(self.call("GET", path)["path"])
        other = basis.replace("Multiplier=3", "Multiplier=5") + "; changed on disk\n"
        file.write_bytes(other.encode())
        req = {"base": basis, "text": basis.replace("Multiplier=2", "Multiplier=4")}
        preview = self.call("PUT", path, dict(req, dry_run=True))
        self.assertTrue(preview["external"])
        self.assertEqual(preview["merged"], 1)
        self.assertEqual(preview["revision"], self.call("GET", path)["revision"])
        self.assertEqual(file.read_bytes(), other.encode())
        req["revision"] = preview["revision"]
        self.assertTrue(self.call("PUT", path, req)["saved"])
        self.assertEqual(file.read_bytes(), other.replace("Multiplier=2", "Multiplier=4").encode())
        self.assertEqual(self.install()["settings"][GUS + "TamingSpeedMultiplier"], 5)
        with self.assertRaises(ApiError) as changed:
            self.call("PUT", path, req)
        self.assertEqual(changed.exception.status, 409)

    def test_same_field_must_choose_then_recheck(self):
        path = f"/api/servers/{self.sid}/ini/gus"
        basis = "[ServerSettings]\nXPMultiplier=2\n"
        self.call("PUT", path, {"text": basis.replace("2", "4")})
        req = {"base": basis, "text": basis.replace("2", "8")}
        plan = self.call("PUT", path, dict(req, dry_run=True))
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["conflicts"][0]["line"], 2)
        with self.assertRaises(ApiError):
            self.call("PUT", path, dict(req, force=True, revision=plan["revision"]))
        result = self.call("PUT", path, dict(req, choices={"2": "draft"}, revision=plan["revision"]))
        self.assertEqual(result["merged"], 1)
        self.assertEqual(self.install()["settings"][GUS + "XPMultiplier"], 8)

    def test_disk_changes_during_history_and_store_failure(self):
        from unittest.mock import patch
        path = f"/api/servers/{self.sid}/ini/gus"
        basis = "[ServerSettings]\nXPMultiplier=2\n"
        self.call("PUT", path, {"text": basis})
        file = Path(self.call("GET", path)["path"])
        req = {"base": basis, "text": basis.replace("2", "8")}
        req["revision"] = self.call("PUT", path, dict(req, dry_run=True))["revision"]
        preserved = file.read_bytes()
        with patch.object(services.store, "update", side_effect=OSError()), self.assertRaises(ApiError):
            self.call("PUT", path, req)
        self.assertEqual(file.read_bytes(), preserved)
        self.assertEqual(self.install()["settings"][GUS + "XPMultiplier"], 2)
        with patch.object(services.catalog, "history_push", side_effect=lambda *a: file.write_bytes(b"; newer\n")), \
                self.assertRaises(ApiError) as changed:
            self.call("PUT", path, req)
        self.assertEqual(changed.exception.status, 409)
        self.assertEqual(file.read_bytes(), b"; newer\n")

    def test_raw_ini(self):
        self.call("PUT", f"/api/servers/{self.sid}/settings", {"values": {"XPMultiplier": 2}})
        g = self.call("GET", f"/api/servers/{self.sid}/ini/gus")
        self.assertTrue(g["exists"])
        self.assertTrue(g["editable"])
        text = g["text"].replace("XPMultiplier=2.0", "XPMultiplier=6\nTamingSpeedMultiplier=3")
        r = self.call("PUT", f"/api/servers/{self.sid}/ini/gus", {"text": text})
        self.assertTrue(r["saved"])
        st = self.install()["settings"]
        self.assertEqual(st[GUS + "XPMultiplier"], 6.0)
        self.assertEqual(st[GUS + "TamingSpeedMultiplier"], 3.0)
        with self.assertRaises(ApiError) as cm:
            self.call("PUT", f"/api/servers/{self.sid}/ini/gus", {"text": "[ServerSettings]\nXPMultiplier=abc\n"})
        self.assertEqual(cm.exception.status, 400)
        self.running = {self.sid}
        with self.assertRaises(ApiError) as cm:
            self.call("PUT", f"/api/servers/{self.sid}/ini/game", {"text": "[/Script/ShooterGame.ShooterGameMode]\n"})
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(cm.exception.key, "settings.error.ini_running")
        self.assertFalse(self.call("GET", f"/api/servers/{self.sid}/ini/gus")["editable"])
        self.running = set()
        versions = self.call("GET", f"/api/servers/{self.sid}/ini/gus/history")["versions"]
        self.assertGreaterEqual(len(versions), 1)
        old = self.call("POST", f"/api/servers/{self.sid}/ini/gus/restore", {"version": versions[0]["version"]})
        self.assertIn("XPMultiplier=2.0", old["text"])
        with self.assertRaises(ApiError) as cm:
            self.call("GET", f"/api/servers/{self.sid}/ini/engine")
        self.assertEqual(cm.exception.status, 404)

    def test_import_damage_reset_preserves_unselected_values(self):
        p = Path(self.paths["gus"])
        p.parent.mkdir(parents=True)
        p.write_bytes(b"[ServerSettings]\r\nShowFloatingDamageText=True\r\nXPMultiplier=3\r\n")
        url = f"/api/servers/{self.sid}/settings"
        sid = GUS + "ShowFloatingDamageText"
        result = self.call("POST", url + "/import-ini", {"ids": [sid]})
        self.assertEqual(result["imported"], [sid])
        self.assertIs(self.install()["settings"][sid], True)
        self.call("PUT", url, {"values": {sid: False}})
        doc = IniDocument.load(p)
        self.assertIsNone(doc.get("ServerSettings", "ShowFloatingDamageText"))
        self.assertEqual(doc.get("ServerSettings", "XPMultiplier"), "3")

    def test_invalid_import_selection_never_imports_everything(self):
        p = Path(self.paths["gus"])
        p.parent.mkdir(parents=True)
        p.write_bytes(b"[ServerSettings]\nXPMultiplier=3\n")
        for ids in ("XPMultiplier", None, [{}]):
            with self.assertRaises(ApiError) as error:
                self.call("POST", f"/api/servers/{self.sid}/settings/import-ini", {"ids": ids})
            self.assertEqual(error.exception.status, 400)
        self.assertFalse(self.install()["settings"])

    def test_import_foreign_ini_values(self):
        p = Path(self.paths["gus"])
        p.parent.mkdir(parents=True)
        p.write_bytes(b"[ServerSettings]\r\nserverPVE=True\r\nXPMultiplier=3.000000\r\n")
        got = self.call("GET", f"/api/servers/{self.sid}/settings")
        self.assertEqual(set(got["ini_foreign"]), {GUS + "serverPVE", GUS + "XPMultiplier"})
        r = self.call("POST", f"/api/servers/{self.sid}/settings/import-ini", {})
        self.assertEqual(r["count"], 2)
        self.assertEqual(self.install()["settings"][GUS + "XPMultiplier"], 3.0)
        self.assertEqual(self.call("GET", f"/api/servers/{self.sid}/settings")["ini_foreign"], {})

    def test_service_missing_503(self):
        services.catalog = None
        with self.assertRaises(ApiError) as cm:
            self.call("GET", "/api/maps")
        self.assertEqual(cm.exception.status, 503)


if __name__ == "__main__":
    unittest.main()
