"""Tests for app/ue_ini.py – lossless UE INI model (ARCHITECTURE §7, audit 01 §C5)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import ue_ini  # noqa: E402
from app.ue_ini import IniDocument, IniValueError, format_float, format_value  # noqa: E402

GOLD = Path(__file__).resolve().parent / "golden_settings"


class RoundTrip(unittest.TestCase):
    def test_golden_files_byte_identical(self):
        for name in ("GameUserSettings_asa.ini", "Game_asa.ini", "GameUserSettings_utf16.ini",
                     "GameUserSettings_mixedcase.ini"):
            data = (GOLD / name).read_bytes()
            self.assertEqual(IniDocument.from_bytes(data).to_bytes(), data, name)

    def test_variants_byte_identical(self):
        samples = [
            b"[A]\nx=1\n", b"[A]\r\nx=1", b"\xef\xbb\xbf[A]\r\nx=1\r\n", b"; only a comment",
            b"", b"[A]\r\nx=1\n\ny=2\r\n\r\n", b"  [ Spaced ]  \r\n  k = v  \r\n", b"[A]\rx=1\r",
            "[A]\r\nName=Jürgen\r\n".encode("cp1252"),
            b"\xff\xfe" + "[A]\r\nN=ä\U0001F996\r\n".encode("utf-16-le"),
            "[A]\r\nN=x\r\n".encode("utf-16-le"),  # BOM-less UTF-16
        ]
        for s in samples:
            self.assertEqual(IniDocument.from_bytes(s).to_bytes(), s, s)

    def test_encoding_detection(self):
        self.assertEqual(ue_ini.detect_encoding(b"\xff\xfe[\x00")[0], "utf-16-le")
        self.assertEqual(ue_ini.detect_encoding(b"\xef\xbb\xbf[A]"), ("utf-8", True))
        self.assertEqual(ue_ini.detect_encoding("[A]\r\nk=v".encode("utf-16-le")), ("utf-16-le", False))
        self.assertEqual(ue_ini.detect_encoding("é".encode("cp1252"))[0], "cp1252")
        self.assertEqual(ue_ini.detect_encoding(b"[A]"), ("utf-8", False))


class Editing(unittest.TestCase):
    def gus(self):
        return IniDocument.from_bytes((GOLD / "GameUserSettings_asa.ini").read_bytes())

    def test_new_key_goes_into_its_section_not_last(self):
        d = self.gus()
        d.set("ServerSettings", "TamingSpeedMultiplier", 3.0)
        text = d.to_text()
        sec = text.split("[ServerSettings]")[1].split("[/Script/Engine.GameSession]")[0]
        self.assertIn("TamingSpeedMultiplier=3.0\r\n", sec)
        self.assertNotIn("TamingSpeedMultiplier", text.split("[MessageOfTheDay]")[1])
        # inserted before the blank separator line
        self.assertIn("ServerCrosshair=True\r\nTamingSpeedMultiplier=3.0\r\n\r\n[/Script/Engine.GameSession]", text)

    def test_case_insensitive_keeps_casing_and_removes_duplicates(self):
        d = IniDocument.from_bytes((GOLD / "GameUserSettings_mixedcase.ini").read_bytes())
        self.assertEqual(d.get("ServerSettings", "XPMULTIPLIER"), "2")
        self.assertEqual(d.get("serversettings", "serverpve"), "False")
        d.set("ServerSettings", "XPMultiplier", 5.0)
        t = d.to_text()
        self.assertIn("xpmultiplier=5.0", t)
        self.assertEqual(t.lower().count("xpmultiplier"), 1)
        self.assertEqual(d.sections().count("ServerSettings"), 1)  # no new section created
        d.set("SERVERsettings", "ServerPVE", True)
        self.assertIn("ServerPVE=True", d.to_text())

    def test_unchanged_value_is_noop(self):
        d = self.gus()
        self.assertFalse(d.set("ServerSettings", "serverPVE", "True"))

    def test_create_section(self):
        d = IniDocument.parse("[A]\r\nx=1")
        d.set("B", "y", True)
        self.assertEqual(d.to_text(), "[A]\r\nx=1\r\n\r\n[B]\r\ny=True\r\n")
        e = IniDocument()
        e.set("ServerSettings", "XPMultiplier", 2.0)
        self.assertEqual(e.to_text(), "[ServerSettings]\r\nXPMultiplier=2.0\r\n")

    def test_lf_file_stays_lf(self):
        d = IniDocument.parse("[A]\nx=1\n")
        d.set("A", "y", 2)
        d.set("C", "z", 3)
        self.assertNotIn("\r", d.to_text())

    def test_injection_rejected(self):
        d = IniDocument()
        for bad in ("Pwn\nServerAdminPassword=hacked", "a\rb", "x\x00y", "x\x1by"):
            with self.assertRaises(IniValueError):
                d.set("ServerSettings", "SessionName", bad)
        for badkey in ("A=B", "[X]", "a b", "", "x\ny"):
            with self.assertRaises(IniValueError):
                d.set("ServerSettings", badkey, "1")
        for badsec in ("A]\n[B", "", "x]"):
            with self.assertRaises(IniValueError):
                d.set(badsec, "k", "1")
        self.assertEqual(d.to_text(), "")

    def test_backslashes_and_regex_specials_literal(self):
        d = IniDocument.parse("[SessionSettings]\r\nSessionName=x\r\n")
        for v in (r"My\Server", r"A\1B", r"x\g<0>", "$1 (.*)"):
            d.set("SessionSettings", "SessionName", v)
            self.assertEqual(d.get("SessionSettings", "SessionName"), v)

    def test_float_format(self):
        self.assertEqual(format_float(0.000001), "0.000001")
        self.assertEqual(format_float(1e20), "100000000000000000000.0")
        self.assertEqual(format_float(3), "3.0")
        self.assertEqual(format_float(2.50), "2.5")
        self.assertEqual(format_float(-0.0), "0.0")
        self.assertEqual(format_value(True), "True")
        self.assertEqual(format_value(False), "False")
        self.assertEqual(format_value(7), "7")
        for bad in (float("nan"), float("inf")):
            with self.assertRaises(IniValueError):
                format_float(bad)

    def test_repeated_keys(self):
        d = IniDocument.from_bytes((GOLD / "Game_asa.ini").read_bytes())
        sec = "/script/shootergame.shootergamemode"
        self.assertEqual(len(d.get_all(sec, "ConfigOverrideItemMaxQuantity")), 2)
        new = ['(ItemClassString="PrimalItemResource_Metal_C",Quantity=(MaxItemQuantity=300,bIgnoreMultiplier=True))']
        self.assertTrue(d.set_all(sec, "ConfigOverrideItemMaxQuantity", new))
        self.assertFalse(d.set_all(sec, "ConfigOverrideItemMaxQuantity", new))  # idempotent
        self.assertEqual(d.get_all(sec, "ConfigOverrideItemMaxQuantity"), new)
        t = d.to_text()
        # placed where the first old line was, other keys untouched
        self.assertLess(t.index("PerLevelStatsMultiplier_Player[8]"), t.index("ConfigOverrideItemMaxQuantity"))
        self.assertIn("UnknownModKey=Something", t)
        self.assertTrue(d.set_all(sec, "ConfigOverrideItemMaxQuantity", []))
        self.assertNotIn("ConfigOverrideItemMaxQuantity", d.to_text())

    def test_array_keys(self):
        d = IniDocument.from_bytes((GOLD / "Game_asa.ini").read_bytes())
        sec = "/Script/ShooterGame.ShooterGameMode"
        self.assertEqual(d.find_array(sec, "PerLevelStatsMultiplier_Player"), {7: "2.0", 8: "1.5"})
        d.set(sec, "PerLevelStatsMultiplier_Player[3]", 4.0)
        self.assertEqual(d.remove_array(sec, "PerLevelStatsMultiplier_Player", keep=[3]), 2)
        self.assertEqual(d.find_array(sec, "PerLevelStatsMultiplier_Player"), {3: "4.0"})
        self.assertEqual(d.get(sec, "PerLevelStatsMultiplier_Player[ 3 ]"), "4.0")

    def test_operator_lines_kept(self):
        d = IniDocument.parse("[S]\r\n+Arr=a\r\n-Arr=b\r\nArr=c\r\n")
        self.assertEqual(d.get("S", "Arr"), "c")
        self.assertEqual(d.get_all("S", "Arr"), ["a", "c"])
        self.assertEqual(d.items("S")[0], ("+Arr", "a"))


class Encoding(unittest.TestCase):
    def test_utf16_preserved(self):
        d = IniDocument.from_bytes((GOLD / "GameUserSettings_utf16.ini").read_bytes())
        self.assertEqual(d.get("SessionSettings", "SessionName"), "Jürgens Ärk 🦖")
        d.set("ServerSettings", "XPMultiplier", 2.0)
        out = d.to_bytes()
        self.assertTrue(out.startswith(b"\xff\xfe"))
        self.assertIn("XPMultiplier=2.0\r\n", out[2:].decode("utf-16-le"))

    def test_ascii_file_switches_to_utf16_for_non_ascii(self):
        d = IniDocument.from_bytes(b"[SessionSettings]\r\nSessionName=A\r\n")
        d.set("SessionSettings", "SessionName", "Jürgen 🦖")
        out = d.to_bytes()
        self.assertTrue(out.startswith(b"\xff\xfe"))
        self.assertEqual(IniDocument.from_bytes(out).get("SessionSettings", "SessionName"), "Jürgen 🦖")

    def test_utf8_bom_and_utf8_non_ascii_stay_utf8(self):
        d = IniDocument.from_bytes(b"\xef\xbb\xbf[A]\r\nk=v\r\n")
        d.set("A", "k", "Ä")
        self.assertTrue(d.to_bytes().startswith(b"\xef\xbb\xbf[A]"))
        d = IniDocument.from_bytes("[A]\r\nk=Ö\r\n".encode("utf-8"))
        d.set("A", "k", "Ä")
        self.assertEqual(d.to_bytes(), "[A]\r\nk=Ä\r\n".encode("utf-8"))

    def test_nul_text_rejected(self):
        with self.assertRaises(ue_ini.IniError):
            IniDocument.parse("[A]\x00")


class Persistence(unittest.TestCase):
    def test_save_atomic_history_and_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg" / "GameUserSettings.ini"
            hist = Path(td) / "hist"
            d = IniDocument.load(p)
            self.assertFalse(d.existed)
            d.set("ServerSettings", "XPMultiplier", 1.5)
            self.assertTrue(d.save(p, history_dir=hist))
            self.assertEqual(ue_ini.list_history(hist, p.name), [])  # nothing to back up the first time
            for i in range(25):
                d = IniDocument.load(p)
                d.set("ServerSettings", "XPMultiplier", float(i + 2))
                self.assertTrue(d.save(p, history_dir=hist))
                self.assertFalse(IniDocument.load(p).save(p, history_dir=hist))  # identical -> no write
            versions = ue_ini.list_history(hist, p.name)
            self.assertEqual(len(versions), ue_ini.HISTORY_KEEP)
            newest = (hist / versions[0]["file"]).read_bytes()
            self.assertIn(b"XPMultiplier=25.0", newest)
            self.assertFalse([f for f in os.listdir(p.parent) if f.endswith(".tmp")])


if __name__ == "__main__":
    unittest.main()
