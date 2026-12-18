"""Packaging sanity checks: bundled assets, build files and scripts (stdlib only, no network)."""
from __future__ import annotations

import ast
import json
import re
import struct
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "pkg"
ASSETS = ROOT / "assets"

MAP_IDS = ["TheIsland_WP", "ScorchedEarth_WP", "TheCenter_WP", "Aberration_WP", "Extinction_WP",
           "Ragnarok_WP", "Valguero_WP", "Genesis_WP", "LostColony_WP", "Dragontopia_WP"]


def _webp_size(data: bytes) -> tuple[int, int]:
    """Width/height of a WebP (VP8 / VP8L / VP8X)."""
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP", "not a WebP file"
    chunk = data[12:16]
    if chunk == b"VP8 ":
        w, h = struct.unpack("<HH", data[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if chunk == b"VP8L":
        b = int.from_bytes(data[21:25], "little")
        return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
    if chunk == b"VP8X":
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    raise AssertionError(f"unknown WebP chunk {chunk!r}")


class TestAssets(unittest.TestCase):
    def test_map_images(self):
        for mid in MAP_IDS:
            for sub, width, budget_kb in (("", 1280, 200), ("thumb", 640, 60)):
                p = ASSETS / "maps" / sub / f"{mid}.webp"
                with self.subTest(path=str(p.relative_to(ROOT))):
                    self.assertTrue(p.is_file(), "missing")
                    data = p.read_bytes()
                    w, h = _webp_size(data)
                    self.assertEqual(w, width)
                    self.assertTrue(0.5 < h / w < 0.65, (w, h))
                    self.assertLess(len(data), budget_kb * 1024)

    def test_no_unused_or_png_map_art(self):
        names = {p.name.lower() for p in (ASSETS / "maps").rglob("*") if p.is_file()}
        for bad in ("aberration2", "crystal", "fjordur"):
            self.assertFalse(any(bad in n for n in names), bad)
        self.assertFalse(any(n.endswith(".png") for n in names))
        total = sum(p.stat().st_size for p in ASSETS.rglob("*") if p.is_file())
        self.assertLess(total, 2 * 1024 * 1024, "assets budget (<2 MB) exceeded")

    def test_map_images_match_catalog(self):
        maps_json = ROOT / "data" / "maps.json"
        if not maps_json.is_file():
            self.skipTest("data/maps.json not present")
        data = json.loads(maps_json.read_text("utf-8"))
        items = data.get("maps", data) if isinstance(data, dict) else data
        ids = {m.get("id") for m in items if isinstance(m, dict)}
        for p in (ASSETS / "maps").glob("*.webp"):
            self.assertIn(p.stem, ids, f"{p.name} has no entry in data/maps.json")

    def test_app_icon_files(self):
        """Official SpawnItems logo (see BRANDING.md) - never a generated placeholder."""
        png = (ASSETS / "app.png").read_bytes()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        w, h = struct.unpack(">II", png[16:24])
        self.assertEqual(w, h)
        self.assertGreaterEqual(w, 256)

        ico = (ASSETS / "app.ico").read_bytes()
        reserved, kind, count = struct.unpack("<HHH", ico[:6])
        self.assertEqual((reserved, kind), (0, 1))
        sizes = set()
        for i in range(count):
            sw, sh = ico[6 + 16 * i], ico[7 + 16 * i]
            sizes.add((sw or 256, sh or 256))
        for s in (16, 32, 48, 256):
            self.assertIn((s, s), sizes)
        brand = ASSETS / "brand" / "spawnitems.ico"
        if brand.is_file():
            self.assertEqual(ico, brand.read_bytes(), "assets/app.ico must be the SpawnItems logo")


class TestBuildFiles(unittest.TestCase):
    def test_fresh_build_reaches_dependency_install(self):
        batch = (PKG / "build.bat").read_text("ascii")
        self.assertRegex(batch, r'(?m)^%PYTHON% -m venv "\.venv-build" \|\| goto :fail_venv\s+goto :venv_done$')
        self.assertEqual(batch.splitlines().count(":fail_venv"), 1)

    def test_python_build_files_compile(self):
        for p in (PKG / "ArkServerStudio.spec", PKG / "make_icon.py", PKG / "appinfo.py", ROOT / "tests" / "run_all.py"):
            with self.subTest(file=p.name):
                ast.parse(p.read_text("utf-8"), str(p))

    def test_spec_references_exist(self):
        spec = (PKG / "ArkServerStudio.spec").read_text("utf-8")
        for ref in ("version_info.txt", "make_icon.py", "appinfo.py"):
            self.assertIn(ref, spec)
            self.assertTrue((PKG / ref).is_file(), ref)
        for folder in ("web", "assets", "data", "tools"):
            self.assertIn(f'_tree("{folder}"', spec)
        self.assertIn('collect_submodules("app")', spec)
        self.assertIn("--run-tool", spec)
        self.assertTrue((ROOT / "app" / "__init__.py").is_file())

    def test_version_is_parseable(self):
        init = (ROOT / "app" / "__init__.py").read_text("utf-8")
        m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', init, re.M)
        self.assertIsNotNone(m)
        self.assertRegex(m.group(1), r"^\d+\.\d+\.\d+")
        vi = (PKG / "version_info.txt").read_text("utf-8")
        self.assertRegex(init, r'(?m)^APP_NAME\s*=\s*["\']')
        for placeholder in ("(2, 0, 0, 0)", "u'2.0.0.0'", "__APP_NAME__", "__EXE_NAME__", "Patrik Mozejko"):
            self.assertIn(placeholder, vi, "spec replaces these placeholders")

    def test_requirements_are_hash_pinned(self):
        text = (PKG / "requirements-build.txt").read_text("utf-8")
        reqs = re.findall(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", text, re.M)
        self.assertTrue(any(n.lower() == "pyinstaller" for n, _ in reqs))
        blocks = re.split(r"^(?=[A-Za-z0-9_.-]+==)", text, flags=re.M)[1:]
        self.assertEqual(len(blocks), len(reqs))
        for b in blocks:
            self.assertRegex(b, r"--hash=sha256:[0-9a-f]{64}", b.splitlines()[0])

    def test_app_identity_single_source(self):
        """Name/exe/version come only from app/__init__.py - nothing hard-coded in build files."""
        import runpy
        info = runpy.run_path(str(PKG / "appinfo.py"))["read_app_info"](ROOT)
        self.assertRegex(info["EXE_NAME"], r"^[A-Za-z0-9_.-]+$")
        self.assertTrue(info["APP_NAME"])
        for p in (PKG / "build.bat", PKG / "ArkServerStudio.spec", PKG / "version_info.txt"):
            text = p.read_text("utf-8")
            code = "\n".join(l for l in text.splitlines()
                             if not l.lstrip().lower().startswith(("rem", "#", "::")))
            with self.subTest(file=p.name):
                self.assertNotIn(info["EXE_NAME"] + ".exe", code)
                self.assertNotIn("ArkManager", text)

    def test_batch_files_crlf_ascii(self):
        bats = [PKG / "build.bat"] + sorted(ROOT.glob("*.bat"))
        self.assertGreaterEqual(len(bats), 7)
        for p in bats:
            with self.subTest(file=p.name):
                data = p.read_bytes()
                data.decode("ascii")  # no umlauts: codepage-independent output
                lf = data.count(b"\n")
                self.assertGreater(lf, 5)
                self.assertEqual(data.count(b"\r\n"), lf, "batch files need CRLF line endings")

    def test_build_bat_flow(self):
        s = (PKG / "build.bat").read_text("ascii")
        for needle in ("tests\\run_all.py", "--selftest", "Make_Release_Zip.bat", "RELEASE_ZIP", "appinfo.py",
                       "requirements-build.txt", "--require-hashes", "py -%%V", ":fail_tests"):
            self.assertIn(needle, s)
        labels = set(re.findall(r"^:(\w+)", s, re.M))
        for target in re.findall(r"goto :(\w+)", s):
            self.assertIn(target, labels, f"goto :{target} has no label")

    def test_gitlab_ci(self):
        text = (ROOT / ".gitlab-ci.yml").read_text("utf-8")
        for needle in ("pkg\\build.bat nopause", "saas-windows-medium-amd64", "tests/run_all.py",
                       "tools/test_release_oneclick.py", "--selftest --sim", "ruff check"):
            self.assertIn(needle, text)
        self.assertFalse((ROOT / ".github").exists(), "GitLab is the primary CI - no GitHub Actions")
        try:
            import yaml  # optional (not a dependency)
        except ImportError:
            self.skipTest("PyYAML not installed")
        d = yaml.safe_load(text)
        self.assertEqual(d["stages"], ["test", "build", "sign", "release"])
        self.assertEqual(d["unit_tests"]["parallel"]["matrix"][0]["PY"], ["3.12", "3.13", "3.14"])
        self.assertEqual(d["release"]["rules"][0]["when"], "manual")

    def test_release_zip_naming_is_consistent(self):
        import runpy
        info = runpy.run_path(str(PKG / "appinfo.py"))["read_app_info"](ROOT)
        cfg = json.loads((ROOT / "tools" / "release_project.json").read_text("utf-8"))
        ver = "v" + info["VERSION"].lstrip("v")
        self.assertEqual(cfg["zip"].replace("{ver}", ver), info["RELEASE_ZIP"])
        self.assertEqual(cfg["build_output"], f"dist/{info['EXE_NAME']}/{info['EXE_NAME']}.exe")
        mk = (ROOT / "Make_Release_Zip.bat").read_text("ascii")
        self.assertIn("pkg\\make_zip.py", mk)
        self.assertIn("from appinfo import ROOT, read_app_info", (PKG / "make_zip.py").read_text("utf-8"))
        self.assertIn("release\\SHA256SUMS.txt", mk)
        self.assertTrue((ROOT / "docs" / "release_notes" / f"RELEASE_NOTES_{ver}.md").is_file())

    def test_archive_excludes_server_and_user_data(self):
        import hashlib
        import subprocess
        import sys
        import tempfile
        import shutil
        import zipfile
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ('app/__init__.py', 'pkg/appinfo.py', 'pkg/make_zip.py', 'CREATE_DESKTOP_SHORTCUT.bat'):
                (root / name).parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(ROOT / name, root / name)
            dist = root / 'dist/ARK_Server_Studio'
            for name in ('_internal/web/index.html', 'data/config.json', 'simdata/log.txt', 'ARK_Server_Studio.exe'):
                (dist / name).parent.mkdir(parents=True, exist_ok=True)
                (dist / name).write_bytes(b'test')
            subprocess.run([sys.executable, str(root / 'pkg/make_zip.py')], check=True, capture_output=True)
            archive = next((root / 'release').glob('*.zip'))
            with zipfile.ZipFile(archive) as z:
                self.assertEqual(set(z.namelist()), {'_internal/web/index.html', 'ARK_Server_Studio.exe',
                                                     'CREATE_DESKTOP_SHORTCUT.bat'})
            sums = (root / 'release/SHA256SUMS.txt').read_text('ascii')
            self.assertIn(hashlib.sha256(archive.read_bytes()).hexdigest(), sums)

    def test_release_notes_format(self):
        notes = sorted((ROOT / "docs" / "release_notes").glob("RELEASE_NOTES_v*.md"))
        self.assertTrue(notes)
        for p in notes:
            text = p.read_text("utf-8")
            with self.subTest(file=p.name):
                self.assertRegex(text.splitlines()[0], r"^# .+ v\d+\.\d+\.\d+")
                self.assertIn("**Download:** `<add download link>`", text)
                self.assertIn("### Checksums & VirusTotal", text)
                self.assertIn("`<add VirusTotal link>`", text)
                self.assertIn("`<paste release/SHA256SUMS.txt>`", text)

    def test_publish_allow_list(self):
        import runpy
        import tempfile
        pf = runpy.run_path(str(ROOT / "tools" / "publish_files.py"))
        files = {f.as_posix() for f in pf["public_files"](ROOT)}
        for must in ("README.md", "LICENSE", "CHANGELOG.md", ".gitlab-ci.yml", "pyproject.toml", "Publish_GitLab.bat",
                     "pkg/build.bat", "tools/release_oneclick.py", "app/__init__.py"):
            self.assertIn(must, files)
        for f in files:
            name = f.rsplit("/", 1)[-1]
            self.assertNotIn(name, ("CONTRACT_CHANGES.md", "FRONTEND_ISSUES.md", "keys.dat", "CLAUDE.md"))
            self.assertFalse(name.startswith("i18n_keys_") or name.endswith(".pyc"), f)
            self.assertFalse(f.split("/")[0] in ("userdata", ".simdata", "dist", "build", "release", "Portable_Release"), f)
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "src", Path(td) / "Portable_Release"
            for rel, text in (("app/__init__.py", "x"), ("app/__pycache__/a.pyc", "x"), ("README.md", "r"),
                              ("CONTRACT_CHANGES.md", "secret"), ("tools/GitLab_Token.txt", "glpat"),
                              ("web/FRONTEND_CONTRACT.md", "internal"), ("data/config.json", "private"),
                              ("tests/frontend/screens/user.png", "private"),
                              ("docs/x_llm_kontextdatei.md", "ai"), ("a.bat", "@echo off")):
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text(text)
            (dst / ".git").mkdir(parents=True)
            (dst / ".git" / "HEAD").write_text("ref")
            (dst / "old.txt").write_text("deleted upstream")
            with self.assertRaises(SystemExit):
                pf["mirror"](src.parent, src)
            with self.assertRaises(FileNotFoundError):
                pf["mirror"](dst, src)
            (src / "tools/public-files.txt").write_text("README.md\na.bat\napp/__init__.py\n")
            (src / "app/private.txt").write_text("never upload")
            pf["mirror"](dst, src)
            got = sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file())
            self.assertEqual(got, [".git/HEAD", "README.md", "a.bat", "app/__init__.py"])

    def test_gitattributes(self):
        text = (ROOT / ".gitattributes").read_text("utf-8")
        self.assertRegex(text, r"(?m)^\*\.bat\s+text\s+eol=crlf")
        self.assertRegex(text, r"(?m)^\*\.ps1\s+text\s+eol=crlf")


if __name__ == "__main__":
    unittest.main()
