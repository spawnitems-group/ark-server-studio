"""SettingsCatalog: data integrity, validation, effects numbers, presets, history."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.catalog import SettingsCatalog, fmt_duration  # noqa: E402

GUS = "GameUserSettings.ini|ServerSettings|"
GAME = "Game.ini|/script/shootergame.shootergamemode|"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory()
        cls.cat = SettingsCatalog(ROOT / "data", Path(cls.td.name))

    @classmethod
    def tearDownClass(cls):
        cls.td.cleanup()


class Data(Base):
    def test_catalog_integrity(self):
        c = self.cat
        self.assertEqual(len(c.entries), 427)
        self.assertEqual(len(c.by_id), 427)
        for e in c.entries:
            for f in ("id", "key", "file", "section", "type", "category_id", "label_en", "label_de", "importance",
                      "basic", "aliases"):
                self.assertIn(f, e, e["id"])
            if e["type"] in ("int", "float") and isinstance(e["default"], (int, float)) and e["min"] is not None:
                lo = e.get("hard_min", e["min"])
                hi = e.get("hard_max", e["max"])
                self.assertTrue(lo <= e["default"] <= hi, e["id"])

    def test_damage_numbers_wish(self):
        sid = GUS + "ShowFloatingDamageText"
        e = self.cat.get(sid)
        self.assertTrue(e["basic"])
        self.assertEqual(e["importance"], max(x["importance"] for x in self.cat.entries))
        self.assertEqual(self.cat.essentials()[0], sid)
        for a in ("Schaden", "Schadenszahlen", "damage numbers", "floating damage", "DMG"):
            self.assertIn(a, e["aliases"])
        self.assertEqual(e["label_de"], "Schadenszahlen anzeigen")

    def test_essentials_and_categories(self):
        ess = self.cat.essentials()
        self.assertTrue(20 <= len(ess) <= 30)
        self.assertFalse(any(self.cat.get(i).get("managed") for i in ess))
        cats = self.cat.categories()
        self.assertGreaterEqual(len(cats), 15)
        for c in cats:
            self.assertTrue(c["name_en"] and c["name_de"] and c["icon"])
        meta = self.cat.meta()
        self.assertEqual(meta["count"], sum(c["count"] for c in cats))

    def test_presets_valid(self):
        self.assertEqual(len(self.cat.presets), 6)
        names = {p["id"]: p for p in self.cat.presets_meta()}
        self.assertNotIn("spawnitems_classic", names)
        self.assertEqual(names["fast_breeding"]["name_de"], "Schnellzucht (SpawnItems)")
        self.assertEqual(names["fast_breeding"]["name_en"], "Fast Breeding (SpawnItems)")
        for p in self.cat.presets_meta():
            self.assertTrue(p["name_de"] and p["name_en"] and p["description_de"] and p["icon"])
            vals = self.cat.preset_values(p["id"])
            self.assertEqual(self.cat.validate_values(vals), {}, p["id"])

    def test_maps_clean(self):
        maps = self.cat.maps()
        self.assertTrue(all(m["map_name"] for m in maps))
        self.assertEqual(len({m["id"] for m in maps}), len(maps))
        with_img = {m["id"] for m in maps if m["image"]}
        self.assertEqual(with_img, {"TheIsland_WP", "ScorchedEarth_WP", "TheCenter_WP", "Aberration_WP", "Extinction_WP",
                                    "Ragnarok_WP", "Valguero_WP", "Genesis_WP", "LostColony_WP", "Dragontopia_WP"})
        for m in maps:
            for f in ("image", "thumb"):
                if m[f] and (ROOT / "assets" / "maps").is_dir():
                    self.assertTrue((ROOT / m[f]).exists(), m[f])
            self.assertIn(m["type"], ("free", "dlc", "mod"))
            if m["type"] == "mod":
                self.assertTrue(m["mod_id"])
            self.assertTrue(m["name_de"] and m["name_en"] and m["description_en"])
            self.assertGreater(m["ram_gb_hint"], 0)

    def test_dinos(self):
        d = self.cat.dinos()
        self.assertEqual(len(d["species"]), 131)
        ids = {s["id"] for s in d["species"]}
        for p in ("rex", "giganotosaurus", "argentavis", "wyvern", "raptor", "dodo", "ankylosaurus",
                  "therizinosaur", "quetzal", "shadowmane"):
            self.assertIn(p, d["popular"])
            self.assertIn(p, ids)

    def test_resolve_id(self):
        c = self.cat
        self.assertEqual(c.resolve_id("XPMultiplier"), GUS + "XPMultiplier")
        self.assertEqual(c.resolve_id("xpmultiplier"), GUS + "XPMultiplier")
        self.assertEqual(c.resolve_id(GAME + "BabyMatureSpeedMultiplier"), GAME + "BabyMatureSpeedMultiplier")
        self.assertEqual(c.resolve_id("-NoWildBabies"), "cmdline|-switch|-NoWildBabies")
        self.assertIsNone(c.resolve_id("NoSuchKey"))


class I18n(Base):
    def test_all_message_keys_listed(self):
        from app.catalog import MSG
        import json
        for language in ("de", "en"):
            shipped = json.loads((ROOT / "web" / "i18n" / language / "core.json").read_text(encoding="utf-8"))
            self.assertEqual({key for key in MSG if not shipped.get(key)}, set(), language)
        for k, (en, de) in MSG.items():
            self.assertTrue(en and de, k)


class Validation(Base):
    def v(self, values, **kw):
        return self.cat.validate_values(values, **kw)

    def test_ok_values(self):
        self.assertEqual(self.v({"XPMultiplier": 2.5, "serverPVE": "true", "MaxPersonalTamedDinos": "500",
                                 "MatingIntervalMultiplier": 0.000001, "-ActiveEvent": "summer",
                                 "PerLevelStatsMultiplier_Player": {"7": 2}, "TamingSpeedMultiplier": None,
                                 "HarvestAmountMultiplier": "2,5"}), {})
        e = self.cat.get(GUS + "XPMultiplier")
        self.assertEqual(self.cat.coerce(e, "3"), 3.0)
        self.assertEqual(self.cat.coerce(self.cat.get("cmdline|-switch|-ActiveEvent"), "summer"), "Summer")

    def test_type_errors(self):
        e = self.v({"XPMultiplier": "abc", "serverPVE": "maybe", "MaxPersonalTamedDinos": 1.5,
                    "XPMultiplierX": 1, "OverrideOfficialDifficulty": -1, "ItemStackSizeMultiplier": 0.5,
                    "-ActiveEvent": "Halloween2099", "XPMultiplier ": True})
        self.assertEqual(e[GUS + "XPMultiplier"]["key"], "settings.error.type_number")
        self.assertEqual(e[GUS + "serverPVE"]["key"], "settings.error.type_bool")
        self.assertEqual(e[GUS + "MaxPersonalTamedDinos"]["key"], "settings.error.type_int")
        self.assertEqual(e["XPMultiplierX"]["key"], "settings.error.unknown")
        self.assertEqual(e[GUS + "OverrideOfficialDifficulty"]["key"], "settings.error.min")
        self.assertEqual(e[GUS + "ItemStackSizeMultiplier"]["key"], "settings.error.min")
        self.assertEqual(e["cmdline|-switch|-ActiveEvent"]["key"], "settings.error.option")

    def test_hard_limits_beyond_slider(self):
        self.assertEqual(self.v({"XPMultiplier": 200}), {})  # slider max 50, hard max 1000
        self.assertEqual(self.v({"XPMultiplier": 5000})[GUS + "XPMultiplier"]["key"], "settings.error.max")

    def test_forbidden_chars_and_injection(self):
        e = self.v({"BanListURL": "http://x\nServerAdminPassword=hacked",
                    "SpectatorPassword": 'a"b?c', "GameUserSettings.ini|MessageOfTheDay|Message": "[Admin] hi"})
        self.assertEqual(e[GUS + "BanListURL"]["key"], "settings.error.newline")
        self.assertEqual(e[GUS + "SpectatorPassword"]["key"], "settings.error.chars")
        self.assertEqual(e["GameUserSettings.ini|MessageOfTheDay|Message"]["key"], "settings.error.chars")

    def test_motd_multiline_is_escaped(self):
        e = self.cat.get("GameUserSettings.ini|MessageOfTheDay|Message")
        self.assertEqual(self.cat.coerce(e, "Hallo\nViel Spaß"), "Hallo\\nViel Spaß")

    def test_managed_and_overrides(self):
        e = self.v({"ServerAdminPassword": "x", "SessionName": "y", "-port": 7777})
        self.assertEqual({v["key"] for v in e.values()}, {"settings.error.managed"})
        e = self.v({"BabyMatureSpeedMultiplier": 5, "XPMultiplier": 2}, overrides=True)
        self.assertEqual(e[GAME + "BabyMatureSpeedMultiplier"]["key"], "settings.error.not_per_map")
        self.assertNotIn(GUS + "XPMultiplier", e)

    def test_arrays_and_structured(self):
        e = self.v({"PerLevelStatsMultiplier_Player": {"12": 1}, "ItemStatClamps": [None, 70000]})
        self.assertEqual(e[GAME + "PerLevelStatsMultiplier_Player"]["key"], "settings.error.index")
        self.assertEqual(e[GAME + "ItemStatClamps"]["key"], "settings.error.max")
        ent = self.cat.get(GAME + "ConfigOverrideItemMaxQuantity")
        ok = self.cat.coerce(ent, 'ConfigOverrideItemMaxQuantity=(ItemClassString="A",Quantity=(MaxItemQuantity=5))\n\n')
        self.assertEqual(ok, ['(ItemClassString="A",Quantity=(MaxItemQuantity=5))'])
        e = self.v({"ConfigOverrideItemMaxQuantity": ["(ItemClassString=\"A\""], "OverridePlayerLevelEngramPoints": ["x"]})
        self.assertEqual(e[GAME + "ConfigOverrideItemMaxQuantity"]["key"], "settings.error.syntax")
        self.assertEqual(e[GAME + "OverridePlayerLevelEngramPoints"]["key"], "settings.error.syntax")
        e = self.v({"ConfigOverrideItemMaxQuantity": ['(ItemClassString="A",Quantity=(MaxItemQuantity=5)']})
        self.assertIn(e[GAME + "ConfigOverrideItemMaxQuantity"]["key"], ("settings.error.syntax", "settings.error.brackets"))
        self.assertEqual(self.cat.coerce(self.cat.get(GAME + "OverridePlayerLevelEngramPoints"), [5, "7"]), ["5", "7"])


class Effects(Base):
    def rex(self, fx):
        return next(d for d in fx["breeding"]["dinos"] if d["id"] == "rex")

    def test_official_numbers(self):
        fx = self.cat.effects({})
        rex = self.rex(fx)
        self.assertEqual(rex["maturation_s"], 333300)          # wiki: 3 d 20 h 35 min
        self.assertEqual(rex["maturation_text"], "3 d 20 h 35 min")
        self.assertEqual(rex["incubation_text"], "4 h 59 min")
        self.assertEqual(rex["imprint"], "full")
        self.assertAlmostEqual(rex["imprint_per_cuddle_pct"], 8.8, places=1)
        self.assertEqual(fx["breeding"]["cuddle_interval_text"], "8 h")
        self.assertEqual(fx["breeding"]["mating_cooldown_text"], "18 h – 2 d")
        self.assertEqual(fx["breeding"]["not_imprintable"], [])
        self.assertEqual(fx["difficulty"]["max_wild_level"], 120)
        self.assertEqual(fx["taming"]["sixty_min_tame_s"], 3600)
        giga = next(d for d in fx["breeding"]["dinos"] if d["id"] == "giganotosaurus")
        self.assertGreater(giga["maturation_s"], rex["maturation_s"])

    def test_fast_breeding_v1_vs_v2(self):
        v1 = self.cat.effects({"BabyMatureSpeedMultiplier": 125, "BabyCuddleIntervalMultiplier": 0.0232,
                               "BabyImprintAmountMultiplier": 4, "EggHatchSpeedMultiplier": 1000,
                               "MatingIntervalMultiplier": 0.000001})
        self.assertEqual(len(v1["breeding"]["not_imprintable"]), 10)
        self.assertIn("Dodo", v1["breeding"]["not_imprintable"])
        self.assertIn("settings.warn.mating_flood", {w["key"] for w in v1["warnings"]})
        self.assertAlmostEqual(self.rex(v1)["maturation_s"] / 60, 44.4, places=1)
        v2 = self.cat.effects(self.cat.preset_values("fast_breeding"))
        self.assertEqual(v2["breeding"]["not_imprintable"], [])
        self.assertEqual(v2["breeding"]["partially_imprintable"], [])
        self.assertLess(self.rex(v2)["incubation_s"], 20)

    def test_v1_original_preset_breaks_38_species(self):
        fx = self.cat.effects({"BabyMatureSpeedMultiplier": 5, "EggHatchSpeedMultiplier": 3})
        self.assertEqual(len(fx["breeding"]["not_imprintable"]), 38)

    def test_all_presets_imprintable(self):
        for p in self.cat.presets:
            fx = self.cat.effects(self.cat.preset_values(p["id"]))
            self.assertEqual(fx["breeding"]["not_imprintable"], [], p["id"])

    def test_difficulty(self):
        self.assertEqual(self.cat.effects({"OverrideOfficialDifficulty": 5})["difficulty"]["max_wild_level"], 150)
        fx = self.cat.effects({"OverrideOfficialDifficulty": 5, "DifficultyOffset": 0.2})
        self.assertIn("settings.warn.offset_ignored", {w["key"] for w in fx["warnings"]})
        self.assertEqual(self.cat.effects({"DifficultyOffset": 0.2})["difficulty"]["max_wild_level"], 36)
        fx = self.cat.effects({"OverrideOfficialDifficulty": 5, "DestroyTamesOverLevelClamp": 200})
        self.assertIn("settings.warn.level_clamp", {w["key"] for w in fx["warnings"]})

    def test_hints_and_lang(self):
        fx = self.cat.effects({"TamingSpeedMultiplier": 5, "XPMultiplier": 2.5, "ShowFloatingDamageText": True}, lang="de")
        h = fx["hints"]
        self.assertEqual(h[GUS + "TamingSpeedMultiplier"]["text"], "Eine 60-Minuten-Zähmung dauert 12 min")
        self.assertIn("2,5×", h[GUS + "XPMultiplier"]["text"])
        self.assertEqual(h[GUS + "ShowFloatingDamageText"]["key"], "fx.hint.damage_numbers_on")
        self.assertTrue(h[GUS + "HarvestAmountMultiplier"]["same_as_official"])
        fx = self.cat.effects({"BabyMatureSpeedMultiplier": 2}, lang="de")
        self.assertIn("1 T 22 h", fx["hints"][GAME + "BabyMatureSpeedMultiplier"]["text"])

    def test_singleplayer_warning(self):
        fx = self.cat.effects({"bUseSingleplayerSettings": True})
        self.assertIn("settings.warn.singleplayer", {w["key"] for w in fx["warnings"]})
        self.assertGreater(len(fx["breeding"]["not_imprintable"]), 10)

    def test_fmt_duration(self):
        self.assertEqual(fmt_duration(0.2), "< 1 s")
        self.assertEqual(fmt_duration(18), "18 s")
        self.assertEqual(fmt_duration(444), "7 min 24 s")
        self.assertEqual(fmt_duration(7980), "2 h 13 min")
        self.assertEqual(fmt_duration(86400 * 12 + 61), "12 d")
        self.assertEqual(fmt_duration(90000, "de"), "1 T 1 h")


class PresetsAndHistory(Base):
    def test_preset_replace_and_merge(self):
        install = {"id": "i_p", "settings": {GUS + "XPMultiplier": 7.0, GUS + "ShowFloatingDamageText": True}}
        vals, replace = self.cat.preset_changes("casual_x3")
        self.assertTrue(replace)
        pv = self.cat.preview(install, None, vals, replace=True)
        ids = {c["id"]: c for c in pv["changes"]}
        self.assertEqual(ids[GUS + "XPMultiplier"]["new"], 3.0)
        self.assertIn(GUS + "ShowFloatingDamageText", ids)             # reset by replace
        self.assertEqual(self.cat.detect_preset(pv["settings"])["id"], "casual_x3")
        vals, replace = self.cat.preset_changes("fast_breeding")
        self.assertFalse(replace)
        pv = self.cat.preview(install, None, vals, replace=replace)
        self.assertNotIn(GUS + "XPMultiplier", {c["id"] for c in pv["changes"]})
        self.assertEqual(pv["settings"][GUS + "XPMultiplier"], 7.0)
        self.assertFalse(pv["restart_required"])
        pv = self.cat.preview(install, None, vals, running=True)
        self.assertTrue(pv["restart_required"])

    def test_official_preset_drops_defaults(self):
        vals, _ = self.cat.preset_changes("official")
        pv = self.cat.preview({"id": "i", "settings": {}}, None, vals, replace=True)
        self.assertNotIn(GUS + "XPMultiplier", pv["settings"])  # 1.0 == default -> sparse
        self.assertEqual(pv["settings"][GUS + "OverrideOfficialDifficulty"], 5.0)

    def test_preview_requires_warning(self):
        pv = self.cat.preview({"id": "i", "settings": {}}, None, {"bAllowFlyerSpeedLeveling": True})
        self.assertIn("settings.warn.requires", {w["key"] for w in pv["warnings"]})
        pv = self.cat.preview({"id": "i", "settings": {}}, None, {"bAllowFlyerSpeedLeveling": True,
                                                                 "bAllowSpeedLeveling": True})
        self.assertNotIn("settings.warn.requires", {w["key"] for w in pv["warnings"]})

    def test_history_keeps_20(self):
        inst = {"id": "i_hist", "settings": {}}
        for i in range(25):
            inst["settings"] = {GUS + "XPMultiplier": float(i + 2)}
            self.cat.history_push(inst, [], "user")
        lst = self.cat.history_list("i_hist")
        self.assertEqual(len(lst), 20)
        snap = self.cat.history_pop("i_hist")
        self.assertEqual(snap["settings"][GUS + "XPMultiplier"], 26.0)
        self.assertEqual(len(self.cat.history_list("i_hist")), 19)
        snap = self.cat.history_pop("i_hist", 0)
        self.assertEqual(snap["settings"][GUS + "XPMultiplier"], 7.0)
        self.assertEqual(self.cat.history_list("i_hist"), [])
        self.assertIsNone(self.cat.history_pop("i_hist"))


if __name__ == "__main__":
    unittest.main()
