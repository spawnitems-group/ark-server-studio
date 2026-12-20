"""Merge tests for duplicate keys, Unreal arrays, formatting and no secrets in errors."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from app import ini_merge, ue_ini


class MergeTests(unittest.TestCase):
    def test_external_layout_preserved(self):
        basis = "[S]\nA=1\nB=2\n"
        disk = "; Hi!\n[s]\n\nB=5\nA=1\n+List=a\n+List=b\n"
        text, meta = ini_merge.merge(basis, basis.replace("=1", "=4"), disk)
        self.assertEqual(text, disk.replace("=1", "=4"))
        self.assertTrue(meta["external"])

    def test_no_values_in_error_and_explicit_choice(self):
        basis = "[ServerSettings]\nServerPassword=one"
        draft, disk = basis.replace("one", "two"), basis.replace("one", "three")
        text, meta = ini_merge.merge(basis, draft, disk)
        self.assertIsNone(text)
        for word in ("one", "two", "three"):
            self.assertNotIn(word, str(meta))
        self.assertEqual(ini_merge.merge(basis, draft, disk, {"2": "disk"})[0], disk)
        self.assertEqual(ini_merge.merge(basis, draft, disk, {"2": "draft"})[0], draft)

    def test_ambiguous_edits_always_need_a_manual_review(self):
        for basis in ["[S]\n+List=1", "[S]\nA=1\na=3", "[S]\nA=1\n[s]\nB=2", "[S]\n; 1", "A=1"]:
            with self.subTest(basis=basis):
                text, meta = ini_merge.merge(basis, basis.replace("1", "2"), basis + "\n; newer")
                self.assertIsNone(text)
                self.assertTrue(meta["manual"])
        basis = "[S]\nA=1"
        for disk in ("[S]\nB=3", "[S]\nA=1\n+A=2", "[S]\nA=1\nA=2"):
            text, meta = ini_merge.merge(basis, basis.replace("1", "2"), disk)
            self.assertTrue(meta["manual"])

    def test_guarded_replace_never_writes_a_stale_snapshot(self):
        with TemporaryDirectory() as root:
            p = Path(root) / "Game.ini"
            p.write_bytes(b"fresh")
            with self.assertRaises(ue_ini.IniChanged):
                ue_ini.atomic_write_bytes(p, b"draft", expected=b"stale")
            self.assertEqual(p.read_bytes(), b"fresh")
            self.assertEqual(list(p.parent.iterdir()), [p])
