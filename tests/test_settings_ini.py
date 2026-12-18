"""SettingsCatalog.write_install_ini (§7), raw INI editing, command-line overrides."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import ue_ini  # noqa: E402
from app.catalog import SettingsCatalog  # noqa: E402
from app.ue_ini import IniDocument  # noqa: E402

GOLD = Path(__file__).resolve().parent / "golden_settings"
GUS = "GameUserSettings.ini|ServerSettings|"
GAME = "Game.ini|/script/shootergame.shootergamemode|"
SEC = "/script/shootergame.shootergamemode"


class Env(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.cat = SettingsCatalog(ROOT / "data", self.root / "user")
        self.running = set()
        self.cat.is_running = lambda sid: sid in self.running
        self.install = {"id": "i_1", "path": str(self.root / "srv"), "admin_password": "NewAdmin123",
                        "settings": {}, "raw_ini_guard": True}
        self.s1 = {"id": "s_1", "install_id": "i_1", "name": "Island", "session_name": "SpawnItems Island",
                   "ports": {"game": 7777, "rcon": 27020}, "server_password": "", "overrides": {}, "order": 1,
                   "cluster_id": None}
        self.s2 = {"id": "s_2", "install_id": "i_1", "name": "Center", "session_name": "SpawnItems Center",
                   "ports": {"game": 7779, "rcon": 27021}, "server_password": "", "overrides": {}, "order": 2,
                   "cluster_id": None}
        self.paths = self.cat.ini_paths(self.install)

    def tearDown(self):
        self.td.cleanup()

    def golden(self, utf16=False):
        d = Path(self.paths["gus"]).parent
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy(GOLD / ("GameUserSettings_utf16.ini" if utf16 else "GameUserSettings_asa.ini"), self.paths["gus"])
        shutil.copy(GOLD / "Game_asa.ini", self.paths["game"])

    def write(self, servers=None, clusters=None, **kw):
        return self.cat.write_install_ini_report(self.install, servers or [self.s1], clusters or [], **kw)

    def gus(self):
        return IniDocument.load(self.paths["gus"])

    def game(self):
        return IniDocument.load(self.paths["game"])

    def setv(self, **vals):
        norm, errs = self.cat.normalize(vals)
        self.assertEqual(errs, {})
        self.install["settings"] = self.cat.sparse(norm)


class Writer(Env):
    def roundtrip_values(self, values):
        docs = {}
        for sid, value in values.items():
            entry = self.cat.by_id[sid]
            doc = docs.setdefault(entry["file"], IniDocument())
            self.cat._write_value(doc, self.cat._section(entry), entry, value)
        loaded = {name: IniDocument.from_bytes(doc.to_bytes()) for name, doc in docs.items()}
        actual, problems = self.cat.read_ini_values(loaded)
        self.assertEqual(problems, [])
        self.assertEqual(actual, values)

    def test_all_boolean_ini_values_roundtrip(self):
        for flag in (True, False):
            self.roundtrip_values({e["id"]: flag for e in self.cat.entries
                                   if e["type"] == "bool" and not e.get("managed") and e["file"] != "cmdline"})

    def test_all_presets_ini_roundtrip(self):
        self.setv(ShowFloatingDamageText=True)
        for preset in self.cat.presets:
            for mode in ("merge", "replace"):
                with self.subTest(preset=preset["id"], mode=mode):
                    vals, replace = self.cat.preset_changes(preset["id"], mode)
                    self.assertEqual(len(vals), len(preset["values"]))
                    self.assertEqual(replace, mode == "replace")
                    settings, _, errors = self.cat.apply_changes(self.install, self.s1, vals, replace=replace)
                    self.assertEqual(errors, {})
                    self.roundtrip_values({k: v for k, v in settings.items() if self.cat.by_id[k]["file"] != "cmdline"})

    def test_nonfinite_integer_does_not_block_damage_import(self):
        doc = IniDocument.parse("[ServerSettings]\nMaxTamedDinos_SoftTameLimit=1e999\nShowFloatingDamageText=1\n")
        values, problems = self.cat.read_ini_values({"GameUserSettings.ini": doc})
        self.assertIs(values[GUS + "ShowFloatingDamageText"], True)
        self.assertEqual([p["key"] for p in problems], ["MaxTamedDinos_SoftTameLimit"])
        self.assertTrue(self.cat.normalize({"XPMultiplier": 10**400})[1])

    def test_fresh_install_writes_both_files(self):
        self.setv(XPMultiplier=2.5, BabyMatureSpeedMultiplier=10, ShowFloatingDamageText=True)
        rep = self.write()
        self.assertTrue(rep["written"])
        g = self.gus()
        self.assertEqual(g.get("ServerSettings", "XPMultiplier"), "2.5")
        self.assertEqual(g.get("ServerSettings", "ShowFloatingDamageText"), "True")
        self.assertEqual(g.get("ServerSettings", "ServerAdminPassword"), "NewAdmin123")
        self.assertEqual(g.get("ServerSettings", "RCONEnabled"), "True")
        self.assertEqual(g.get("ServerSettings", "RCONPort"), "27020")
        self.assertEqual(g.get("SessionSettings", "SessionName"), "SpawnItems Island")
        self.assertEqual(self.game().get(SEC, "BabyMatureSpeedMultiplier"), "10.0")
        self.assertIn("[/Script/ShooterGame.ShooterGameMode]", self.game().to_text())
        self.assertTrue(Path(self.paths["gus"]).read_bytes().count(b"\r\n") > 3)

    def test_golden_asa_file_lossless_merge(self):
        self.golden()
        before = (GOLD / "GameUserSettings_asa.ini").read_text(encoding="utf-8")
        self.setv(TamingSpeedMultiplier=3, XPMultiplier=2)
        self.write()
        g = self.gus()
        text = g.to_text()
        # client section, scalability, comments, unknown keys untouched
        self.assertEqual(text.split("[ServerSettings]")[0], before.split("[ServerSettings]")[0].replace("\n", "\r\n")
                         if "\r\n" not in before else before.split("[ServerSettings]")[0])
        self.assertIn("; set by hand in 2024 - keep this comment", text)
        self.assertEqual(g.get("ServerSettings", "SomeFutureAsaKey"), "42")
        self.assertEqual(g.get("ServerSettings", "serverPVE"), "True")             # foreign value kept
        self.assertEqual(g.get("MessageOfTheDay", "Message"), "Welcome!\\nHave fun")
        # new key inside [ServerSettings], never in the last section
        ss = text.split("[ServerSettings]")[1].split("[/Script/Engine.GameSession]")[0]
        self.assertIn("TamingSpeedMultiplier=3.0", ss)
        self.assertNotIn("TamingSpeedMultiplier", text.split("[MessageOfTheDay]")[1])
        self.assertEqual(g.get("ServerSettings", "XPMultiplier"), "2.0")
        self.assertEqual(g.count("ServerSettings", "XPMultiplier"), 1)
        self.assertEqual(g.get("ServerSettings", "ServerAdminPassword"), "NewAdmin123")
        self.assertEqual(g.get("SessionSettings", "SessionName"), "SpawnItems Island")
        self.assertEqual(g.get("SessionSettings", "QueryPort"), "27015")
        game = self.game().to_text()
        self.assertIn("UnknownModKey=Something", game)
        self.assertIn("; breeding tweaks", game)
        self.assertIn("BabyMatureSpeedMultiplier=5.0", game)  # not owned -> untouched
        self.assertEqual(len(self.game().get_all(SEC, "ConfigOverrideItemMaxQuantity")), 2)

    def test_idempotent(self):
        self.golden()
        self.setv(XPMultiplier=2, PerLevelStatsMultiplier_Player={"7": 3.0},
                  ConfigOverrideItemMaxQuantity=['(ItemClassString="X",Quantity=(MaxItemQuantity=9,bIgnoreMultiplier=True))'])
        self.write()
        b1 = (Path(self.paths["gus"]).read_bytes(), Path(self.paths["game"]).read_bytes())
        hist = self.cat.ini_history_dir("i_1")
        n_hist = len(list(hist.iterdir()))
        rep = self.write()
        self.assertEqual(rep["changed"], [])
        self.assertEqual((Path(self.paths["gus"]).read_bytes(), Path(self.paths["game"]).read_bytes()), b1)
        self.assertEqual(len(list(hist.iterdir())), n_hist)
        self.assertEqual(n_hist, 2)  # the original golden files were backed up once

    def test_default_removes_owned_keys_only(self):
        self.golden()
        self.setv(XPMultiplier=2, BabyCuddleIntervalMultiplier=0.5)
        self.write()
        self.assertEqual(self.game().get(SEC, "BabyCuddleIntervalMultiplier"), "0.5")
        self.install["settings"] = {}
        self.write()
        self.assertIsNone(self.gus().get("ServerSettings", "XPMultiplier"))         # owned -> removed
        self.assertIsNone(self.game().get(SEC, "BabyCuddleIntervalMultiplier"))
        self.assertEqual(self.game().get(SEC, "BabyMatureSpeedMultiplier"), "5.0")  # never owned -> kept
        self.assertEqual(self.gus().get("ServerSettings", "ShowFloatingDamageText"), "True")

    def test_foreign_values_reported_and_importable(self):
        self.golden()
        foreign = self.cat.ini_foreign(self.install)
        self.assertEqual(foreign[GUS + "serverPVE"], True)
        self.assertEqual(foreign[GAME + "BabyMatureSpeedMultiplier"], 5.0)
        self.assertEqual(foreign[GAME + "PerLevelStatsMultiplier_Player"], {"7": 2.0, "8": 1.5})
        self.assertNotIn(GUS + "XPMultiplier", foreign)   # 1.000000 == default
        self.assertNotIn(GUS + "ServerAdminPassword", foreign)  # managed

    def test_arrays_partial_and_reset(self):
        self.golden()
        self.setv(PerLevelStatsMultiplier_Player={"7": 2.0, "8": 1.0, "3": 4.0})
        self.write()
        self.assertEqual(self.game().find_array(SEC, "PerLevelStatsMultiplier_Player"), {3: "4.0", 7: "2.0"})

    def test_refuses_while_running_unless_forced(self):
        self.setv(XPMultiplier=2)
        self.running = {"s_2"}
        rep = self.write(servers=[self.s1, self.s2])
        self.assertTrue(rep["skipped"])
        self.assertFalse(Path(self.paths["gus"]).exists())
        self.assertEqual(rep["warnings"][0]["key"], "settings.warn.ini_running")
        self.assertTrue(self.cat.write_install_ini(self.install, [self.s1, self.s2], []))
        rep = self.write(servers=[self.s1, self.s2], force=True)
        self.assertTrue(rep["written"])
        self.assertIn("settings.warn.ini_forced", [w["key"] for w in rep["warnings"]])

    def test_utf16_gus_survives(self):
        self.golden(utf16=True)
        self.setv(XPMultiplier=3)
        self.s1["session_name"] = "Jürgens Ärk 🦖 v2"
        self.write()
        raw = Path(self.paths["gus"]).read_bytes()
        self.assertTrue(raw.startswith(b"\xff\xfe"))
        g = self.gus()
        self.assertEqual(g.get("SessionSettings", "SessionName"), "Jürgens Ärk 🦖 v2")
        self.assertEqual(g.get("ServerSettings", "XPMultiplier"), "3.0")

    def test_invalid_stored_values_skipped_never_injected(self):
        self.install["settings"] = {GUS + "BanListURL": "x\nServerAdminPassword=hacked", GUS + "XPMultiplier": "nan",
                                    GUS + "ServerAdminPassword": "evil", "Nope|Nope|Nope": 1, GUS + "TamingSpeedMultiplier": 2}
        rep = self.write()
        self.assertTrue(rep["written"])
        text = self.gus().to_text()
        self.assertNotIn("hacked", text)
        self.assertNotIn("evil", text)
        self.assertIn("TamingSpeedMultiplier=2.0", text)
        self.assertEqual(sum(1 for w in rep["warnings"] if w["key"] == "settings.warn.invalid_stored"), 2)

    def test_bad_admin_password_does_not_inject(self):
        self.install["admin_password"] = "a\nRCONEnabled=False"
        rep = self.write()
        self.assertFalse(rep["written"])
        self.assertFalse(Path(self.paths["gus"]).exists())

    def test_cluster_transfer_and_passwords(self):
        cluster = {"id": "c_1", "name": "Mein Cluster", "cluster_id": "si-abc",
                   "transfer": {"PreventDownloadSurvivors": True, "PreventDownloadItems": False,
                                "TributeDinoExpirationSeconds": 999999999, "MaxTributeDinos": 20}}
        self.s1["cluster_id"] = self.s2["cluster_id"] = "c_1"
        self.s1["server_password"] = "join1"
        self.s2["server_password"] = "join2"
        self.setv(PreventDownloadDinos=True)  # ignored: cluster owns transfer keys
        rep = self.write(servers=[self.s1, self.s2], clusters=[cluster])
        g = self.gus()
        self.assertEqual(g.get("ServerSettings", "PreventDownloadSurvivors"), "True")
        self.assertIsNone(g.get("ServerSettings", "PreventDownloadDinos"))
        self.assertEqual(g.get("ServerSettings", "TributeDinoExpirationSeconds"), "31536000")
        self.assertIsNone(g.get("ServerSettings", "ServerPassword"))
        keys = {w["key"] for w in rep["warnings"]}
        self.assertIn("settings.warn.expiration_clamped", keys)
        self.assertIn("settings.warn.passwords_differ", keys)
        self.s2["server_password"] = "join1"
        self.write(servers=[self.s1, self.s2], clusters=[cluster])
        self.assertEqual(self.gus().get("ServerSettings", "ServerPassword"), "join1")
        opts = self.cat.cluster_transfer_options(cluster)
        self.assertIn("?PreventDownloadSurvivors=True", opts)
        self.assertIn("?TributeDinoExpirationSeconds=31536000", opts)

    def test_unreadable_ini_replaced_with_backup(self):
        Path(self.paths["gus"]).parent.mkdir(parents=True)
        Path(self.paths["gus"]).write_bytes(b"x" * (ue_ini.MAX_INI_BYTES + 1))
        rep = self.write()
        self.assertTrue(rep["written"])
        self.assertIn("settings.warn.ini_read_failed", [w["key"] for w in rep["warnings"]])


class Cmdline(Env):
    def test_overrides_explicit_on_all_siblings(self):
        self.setv(XPMultiplier=2)
        self.s1["overrides"] = {GUS + "XPMultiplier": 5.0, GUS + "serverPVE": True}
        servers = [self.s1, self.s2]
        self.assertEqual(self.cat.cmdline_overrides(self.s1, self.install, servers),
                         ["?serverPVE=True", "?XPMultiplier=5.0"])
        self.assertEqual(self.cat.cmdline_overrides(self.s2, self.install, servers),
                         ["?serverPVE=False", "?XPMultiplier=2.0"])

    def test_override_must_be_cmdline_capable(self):
        self.s1["overrides"] = {GAME + "BabyMatureSpeedMultiplier": 9.0}
        self.assertEqual(self.cat.cmdline_overrides(self.s1, self.install, [self.s1]), [])

    def test_switches(self):
        self.setv(**{"-NoWildBabies": True, "-ActiveEvent": "Summer", "-imprintlimit": 101})
        self.assertEqual(self.cat.cmdline_switches(self.s1, self.install), ["-ActiveEvent=Summer", "-NoWildBabies"])
        self.s1["overrides"] = {"cmdline|-switch|-NoWildBabies": False}
        self.assertEqual(self.cat.cmdline_switches(self.s1, self.install), ["-ActiveEvent=Summer"])

    def test_effective_and_sources(self):
        self.setv(XPMultiplier=2)
        self.s1["overrides"] = {GUS + "XPMultiplier": 4.0}
        eff = self.cat.effective(self.install, self.s1)
        self.assertEqual(eff[GUS + "XPMultiplier"], 4.0)
        self.assertEqual(eff[GUS + "TamingSpeedMultiplier"], 1.0)
        self.assertEqual(self.cat.sources(self.install, self.s1)[GUS + "XPMultiplier"], "server")


class Raw(Env):
    def test_validate_raw(self):
        text = ("[ServerSettings]\nXPMultiplier=abc\nTamingSpeedMultiplier=2\nTamingSpeedMultiplier=3\n"
                "RCONPort=1\nBabyMatureSpeedMultiplier=5\njunk line\n[ServerSetings]\nX=1\n")
        v = self.cat.validate_raw(text, "gus")
        self.assertFalse(v["ok"])
        self.assertEqual(v["errors"][0]["line"], 2)
        keys = [w["key"] for w in v["warnings"]]
        for k in ("settings.warn.ini_duplicate", "settings.warn.ini_managed", "settings.warn.ini_wrong_file",
                  "settings.warn.ini_no_equals", "settings.warn.ini_unknown_section"):
            self.assertIn(k, keys)
        self.assertFalse(self.cat.validate_raw("[A]\x00", "gus")["ok"])
        ok = self.cat.validate_raw((GOLD / "GameUserSettings_asa.ini").read_text(encoding="utf-8"), "gus")
        self.assertTrue(ok["ok"], ok["errors"])
        self.assertEqual(ok["values"][GUS + "ShowFloatingDamageText"], True)

    def test_write_raw_keeps_crlf_and_imports(self):
        self.golden()
        info = self.cat.read_raw(self.install, "gus")
        self.assertTrue(info["exists"])
        text = info["text"].replace("\r\n", "\n").replace("XPMultiplier=1.000000", "XPMultiplier=4")
        res = self.cat.write_raw(self.install, "gus", text)
        self.assertTrue(res["changed"])
        raw = Path(self.paths["gus"]).read_bytes()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        self.assertEqual(res["values"][GUS + "XPMultiplier"], 4.0)
        self.install["settings"] = self.cat.merge_raw_values(self.install, "gus", res["values"])
        self.assertEqual(self.install["settings"][GUS + "XPMultiplier"], 4.0)
        # next normal write keeps the user's edit
        self.write()
        self.assertEqual(self.gus().get("ServerSettings", "XPMultiplier"), "4")
        hist = self.cat.read_raw(self.install, "gus")["history"]
        self.assertGreaterEqual(len(hist), 1)
        old = self.cat.restore_raw(self.install, "gus", hist[-1]["version"])
        self.assertIn("XPMultiplier=1.000000", old["text"])


if __name__ == "__main__":
    unittest.main()
