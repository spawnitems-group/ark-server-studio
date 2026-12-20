"""Tests of tools/release_oneclick.py against fake GitLab + VirusTotal servers (no network, no real keys).
Run: python -m unittest tools/test_release_oneclick.py"""
import json
import io
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import release_oneclick as R  # noqa: E402

CALLS = []
STATE = {"release_exists": False, "vt_polls": 0, "vt_malicious": 0, "gh_release_exists": False, "gh_push_perm": True}


def _write(path, mode, data):
    with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
        f.write(data)


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        CALLS.append(("GET", self.path, {k.lower(): v for k, v in self.headers.items()}))
        p = self.path
        if re.fullmatch(r"/api/v4/projects/spawnitems-group%2F[\w-]+", p):
            if self.headers.get("PRIVATE-TOKEN") != "glpat-good":
                return self._send(401, {"message": "401 Unauthorized"})
            return self._send(200, {"permissions": {"project_access": None, "group_access": {"access_level": 50}}})
        if re.match(r"/api/v4/projects/spawnitems-group%2F[\w-]+/releases/", p):
            return self._send(200 if STATE["release_exists"] else 404, {})
        if p.startswith("/api/v3/users/"):
            return self._send(200 if self.headers.get("x-apikey") == "vt-good" else 401, {})
        if p.startswith("/api/v3/analyses/"):
            STATE["vt_polls"] += 1
            done = STATE["vt_polls"] >= 2
            return self._send(200, {"data": {"attributes": {"status": "completed" if done else "queued",
                                                            "stats": {"malicious": STATE["vt_malicious"], "suspicious": 0,
                                                                      "undetected": 62, "harmless": 0}}}})
        if re.fullmatch(r"/repos/spawnitems-group/[\w-]+", p):
            if self.headers.get("Authorization") != "Bearer gh-good":
                return self._send(401, {"message": "Bad credentials"})
            return self._send(200, {"full_name": p[len("/repos/"):], "permissions": {"push": STATE["gh_push_perm"], "pull": True}})
        if re.match(r"/repos/spawnitems-group/[\w-]+/releases/tags/", p):
            if STATE["gh_release_exists"]:
                return self._send(200, {"id": 42, "tag_name": "v9.9.9", "assets": [{"id": 99, "name": "SweetSpot-Tuner-v9.9.9-windows.zip"}]})
            return self._send(404, {"message": "Not Found"})
        return self._send(404, {"message": "not found"})

    def do_PATCH(self):
        body = self._body()
        CALLS.append(("PATCH", self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        return self._send(200, {"id": 42, "tag_name": "v9.9.9"})

    def do_DELETE(self):
        CALLS.append(("DELETE", self.path, {k.lower(): v for k, v in self.headers.items()}))
        return self._send(204, None)

    def do_PUT(self):
        body = self._body()
        CALLS.append(("PUT", self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        if "/packages/generic/" in self.path:
            return self._send(201, {"message": "201 Created"})
        return self._send(200, {"tag_name": "v9.9.9"})

    def do_POST(self):
        body = self._body()
        CALLS.append(("POST", self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        if self.path == "/api/v3/files":
            return self._send(200, {"data": {"id": "analysis-1"}})
        if "/releases/" in self.path and "/assets?name=" in self.path:
            name = self.path.split("?name=", 1)[1]
            return self._send(201, {"id": 101, "name": name, "browser_download_url": f"https://github.com/dl/{name}"})
        if self.path.startswith("/repos/") and self.path.endswith("/releases"):
            return self._send(201, {"id": 77, "tag_name": json.loads(body).get("tag_name", "v9.9.9"), "assets": []})
        if self.path.endswith("/releases"):
            return self._send(409 if STATE["release_exists"] else 201, {"message": "exists"} if STATE["release_exists"] else {"tag_name": "v9.9.9"})
        return self._send(201, {})


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        CALLS.clear()
        STATE.update(release_exists=False, vt_polls=0, vt_malicious=0, gh_release_exists=False, gh_push_perm=True)


class TestPieces(Base):
    def test_gitlab_token_check(self):
        self.assertIsNone(R.GitLab("glpat-good", self.url).check())
        self.assertIn("401", R.GitLab("glpat-bad", self.url).check())

    def test_vt_key_check(self):
        self.assertIsNone(R.VirusTotal("vt-good", self.url).check())
        self.assertIn("rejected", R.VirusTotal("vt-bad", self.url).check())

    def test_github_token_and_release_assets(self):
        gh = R.GitHub("gh-good", "spawnitems-group/rdna4-sweetspot-tuner", self.url, self.url, self.url)
        self.assertIsNone(gh.check())
        self.assertIn("401", R.GitHub("gh-bad", "spawnitems-group/rdna4-sweetspot-tuner", self.url, self.url, self.url).check())
        STATE["gh_push_perm"] = False
        self.assertIn("no push", gh.check())
        STATE["gh_push_perm"] = True

        rel = gh.release("v9.9.9", "Tuner v9.9.9", "body")
        self.assertEqual(rel["id"], 77)
        STATE["gh_release_exists"] = True
        rel2 = gh.release("v9.9.9", "Tuner v9.9.9", "updated")
        self.assertEqual(rel2["id"], 42)
        with tempfile.TemporaryDirectory() as td:
            z = os.path.join(td, "SweetSpot-Tuner-v9.9.9-windows.zip")
            _write(z, "wb", b"PK zipdata")
            dl = gh.upload_asset(rel2, z)
        self.assertTrue(dl.endswith("SweetSpot-Tuner-v9.9.9-windows.zip"))
        self.assertTrue(any(c[0] == "DELETE" and c[1].endswith("/releases/assets/99") for c in CALLS))

    def test_package_upload_url_and_auth(self):
        with tempfile.TemporaryDirectory() as td:
            z = os.path.join(td, "SweetSpot-Tuner-v9.9.9-windows.zip")
            _write(z, "wb", b"PK zipdata")
            url = R.GitLab("glpat-good", self.url).upload_package("v9.9.9", z)
        put = [c for c in CALLS if c[0] == "PUT"][0]
        self.assertEqual(put[1], "/api/v4/projects/spawnitems-group%2Fsweetspot-tuner/packages/generic/sweetspot-tuner/9.9.9/SweetSpot-Tuner-v9.9.9-windows.zip")
        self.assertEqual(put[2]["private-token"], "glpat-good")
        self.assertEqual(put[3], b"PK zipdata")
        self.assertTrue(url.endswith("/9.9.9/SweetSpot-Tuner-v9.9.9-windows.zip"))

    def test_existing_release_is_updated_not_duplicated(self):
        STATE["release_exists"] = True
        R.GitLab("glpat-good", self.url).release("v9.9.9", "n", "d", [{"name": "a", "url": "u"}])
        kinds = [(c[0], c[1].split("/projects/")[1]) for c in CALLS]
        self.assertIn(("PUT", "spawnitems-group%2Fsweetspot-tuner/releases/v9.9.9"), kinds)
        self.assertIn(("POST", "spawnitems-group%2Fsweetspot-tuner/releases/v9.9.9/assets/links"), kinds)

    def test_virustotal_upload_and_wait(self):
        vt = R.VirusTotal("vt-good", self.url)
        with tempfile.TemporaryDirectory() as td:
            z = os.path.join(td, "x.zip")
            _write(z, "wb", b"zip")
            aid = vt.upload(z)
        self.assertEqual(aid, "analysis-1")
        post = [c for c in CALLS if c[0] == "POST"][0]
        self.assertIn(b'name="file"; filename="x.zip"', post[3])
        stats = vt.wait(aid, sleep=lambda s: None)
        self.assertEqual(stats["undetected"], 62)

    def test_description_fills_every_placeholder(self):
        notes = "# T\n\n**Download:** `<add download link>`\n\n**SHA-256:**\n```\n<paste release/SHA256SUMS.txt>\n```\n**VirusTotal:** `<add VirusTotal link>`\n"
        d = R.release_description(notes, "https://dl/z.zip", "z.zip", "abc  z.zip\n", "[VirusTotal scan](https://vt/x)")
        self.assertNotIn("<", d.replace("<!--", ""))
        self.assertIn("**Download:** [z.zip](https://dl/z.zip)", d)
        self.assertIn("abc  z.zip", d)
        self.assertIn("**VirusTotal:** [VirusTotal scan](https://vt/x)", d)

    def test_keys_round_trip_outside_the_repo(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "k", "keys.dat")
            R.save_keys({"gitlab": "glpat-secret", "virustotal": "vt-secret"}, p)
            with open(p, "rb") as f:
                raw = f.read()
            self.assertNotIn(b"glpat-secret", raw)                  # never stored as plain text
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SWEETSPOT_GITLAB_TOKEN", None)
                os.environ.pop("SWEETSPOT_VT_KEY", None)
                self.assertEqual(R.load_keys(p)["gitlab"], "glpat-secret")
        self.assertFalse(R.KEY_FILE.startswith(R.ROOT))            # key file is not inside the tuner folder


GPU_NOTES = ("# R\n**Download:** `<add download link>`\n```\n<paste release/SHA256SUMS.txt>\n```\n"
             "**VirusTotal:** `<add VirusTotal link>`\n")


class TestFullRun(Base):
    def _run(self, malicious=0, build_ok=True, argv=(), cfg=None, ver="v9.9.9", notes=GPU_NOTES, notes_ver=None,
             env=None, token_files=None, project_files=None):
        """Runs main() in a fake project folder <tmp>/project; token_files go into <tmp> (the folder above)."""
        STATE["vt_malicious"] = malicious
        c = dict(R.DEFAULT_CONFIG, **(cfg or {}))
        self.out, self.saved = io.StringIO(), None
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "project")
            os.makedirs(os.path.join(root, "docs", "release_notes"))
            os.makedirs(os.path.join(root, "release"))
            if cfg:
                os.makedirs(os.path.join(root, "tools"))
                _write(os.path.join(root, "tools", "release_project.json"), "w", json.dumps(cfg))
            _write(os.path.join(root, "app_ui.py"), "w", f'APP_VERSION = "{ver}"\n')
            _write(os.path.join(root, "docs", "release_notes", f"RELEASE_NOTES_{notes_ver or ver}.md"), "w", notes)
            for name, text in (token_files or {}).items():
                _write(os.path.join(td, name), "w", text)
            for name, text in (project_files or {}).items():
                _write(os.path.join(root, name), "w", text)
            ran = []
            zip_path = os.path.join(root, R.fill(c["zip"], ver))
            sums_path = os.path.join(root, R.fill(c["sums"], ver))

            def fake_run(cmd, env=None):
                ran.append((cmd, (env or {}).get("SWEETSPOT_AUTO")))
                if cmd[2:] == c["build"] and build_ok:
                    _write(os.path.join(root, c["build_output"] or "x.exe"), "wb", b"exe")
                    for x in c.get("vt_extra", []):
                        _write(os.path.join(root, x), "wb", b"bridge")
                if cmd[2:] == c["publish"] or cmd[2:] == c["build"] and c.get("publish_after_scan"):
                    _write(zip_path, "wb", b"zip")
                    _write(sums_path, "w", f"abc  {os.path.basename(zip_path)}\n")
                return 0 if build_ok or cmd[2:] != c["build"] or c.get("build_output") else 1
            self.key_file = os.path.join(td, "appdata", "keys.dat")
            envs = {"SWEETSPOT_GITLAB_TOKEN": "glpat-good", "SWEETSPOT_VT_KEY": "vt-good"} if env is None else env
            with mock.patch.object(R, "ROOT", root), mock.patch.object(R, "GITLAB", self.url), \
                    mock.patch.object(R, "VT", self.url), mock.patch.object(R, "GITHUB_API", self.url), \
                    mock.patch.object(R, "GITHUB_UPLOAD", self.url), mock.patch.object(R, "GITHUB_WEB", self.url), \
                    mock.patch.object(R.GitHub, "push_mirror", lambda _self, _d: CALLS.append(("GH_PUSH", _self.repo, _d))), \
                    mock.patch.object(R, "run", fake_run), \
                    mock.patch.object(R, "KEY_FILE", self.key_file), \
                    mock.patch.object(R, "OLD_KEY_FILE", os.path.join(td, "old", "keys.dat")), \
                    mock.patch.object(R.getpass, "getpass", side_effect=AssertionError("asked for a key")), \
                    mock.patch.object(R.webbrowser, "open"), mock.patch.object(R.time, "sleep"), \
                    mock.patch.dict(os.environ, envs), mock.patch("sys.stdout", self.out):
                for k in ("SWEETSPOT_GITLAB_TOKEN", "SWEETSPOT_VT_KEY", "SWEETSPOT_GITHUB_TOKEN"):
                    if k not in envs:
                        os.environ.pop(k, None)
                rc = R.main(list(argv))
                self.saved = R.load_keys(self.key_file) if os.path.exists(self.key_file) else None
                if self.saved:
                    with open(self.key_file, "rb") as f:
                        self.key_raw = f.read()
            self.left = sorted(n for n in os.listdir(td) if n.endswith(".txt"))
            return rc, ran

    def _release(self):
        rel = [c for c in CALLS if c[0] == "POST" and c[1].endswith("/releases")][0]
        return json.loads(rel[3])

    def test_one_click_release(self):
        rc, ran = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual([c[0][-1] for c in ran], ["tests", "Build_Windows.bat", "Publish_GitLab.bat"])
        self.assertEqual(ran[2][1], "1")                                   # publish runs in automatic mode
        rel = [c for c in CALLS if c[0] == "POST" and c[1].endswith("/releases")][0]
        payload = json.loads(rel[3])
        self.assertEqual((payload["tag_name"], payload["ref"]), ("v9.9.9", "main"))
        self.assertIn("0 / 62 engines flag it", payload["description"])
        self.assertIn("[SweetSpot-Tuner-v9.9.9-windows.zip](", payload["description"])
        self.assertEqual(payload["assets"]["links"][0]["direct_asset_path"], "/SweetSpot-Tuner-v9.9.9-windows.zip")

    def test_studio_waits_for_scan_before_publishing_source(self):
        rc, ran = self._run(malicious=9, cfg={"publish_after_scan": True, "require_scan": True})
        self.assertNotEqual(rc, 0)
        self.assertNotIn("Publish_GitLab.bat", [c[0][-1] for c in ran])

    def test_zero_completed_engine_verdicts_do_not_pass(self):
        vt = mock.Mock()
        vt.wait.return_value = {"timeout": 12}
        self.assertIsNone(R.scan(vt, "archive.zip"))

    def test_many_detections_stop_before_the_release(self):
        rc, _ran = self._run(malicious=5)
        self.assertEqual(rc, 1)
        self.assertFalse([c for c in CALLS if c[0] == "POST" and c[1].endswith("/releases")])
        self.assertFalse([c for c in CALLS if c[0] == "PUT"])               # nothing uploaded to GitLab

    def test_failed_build_stops(self):
        rc, ran = self._run(build_ok=False)
        self.assertEqual(rc, 1)
        self.assertEqual([c[0][-1] for c in ran], ["tests", "Build_Windows.bat"])  # no push after a failed build

    def test_keys_taken_over_from_the_txt_files_once(self):
        tokens = {"GitLab_Token.txt": "\ufeffglpat-good\r\n", "Virustotal_Token.txt": "  vt-good \n\n"}
        rc, ran = self._run(argv=["--dry-run"], env={}, token_files=tokens)
        self.assertEqual(rc, 0)
        self.assertEqual(self.saved, {"gitlab": "glpat-good", "virustotal": "vt-good"})
        self.assertNotIn(b"glpat-good", self.key_raw)                       # stored encoded, not as the plain text
        out = self.out.getvalue()
        self.assertNotIn("glpat-good", out)                                 # the values are never printed
        self.assertNotIn("vt-good", out)
        self.assertIn("you can delete", out)
        self.assertEqual(self.left, ["GitLab_Token.txt", "Virustotal_Token.txt"])   # never deleted by the tool
        self.assertFalse([c for c in CALLS if c[0] in ("PUT", "POST")])

    def test_wrong_keys_from_the_txt_files_are_not_saved(self):
        rc, _ran = self._run(argv=["--dry-run"], env={},
                             token_files={"GitLab_Token.txt": "glpat-bad", "Virustotal_Token.txt": "vt-good"})
        self.assertEqual(rc, 1)
        self.assertIsNone(self.saved)
        self.assertNotIn("glpat-bad", self.out.getvalue())

    def test_token_files_inside_the_project_are_ignored(self):
        with self.assertRaises(AssertionError):                             # falls through to asking (getpass)
            self._run(argv=["--dry-run"], env={},
                      project_files={"GitLab_Token.txt": "glpat-good", "Virustotal_Token.txt": "vt-good"})
        self.assertIsNone(self.saved)

    def test_cpu_tuner_config(self):
        cfg = {"product": "Ryzen 9000 Sweet-Spot Tuner", "project": "spawnitems-group/ryzen9000-sweetspot-tuner",
               "package": "ryzen9000-sweetspot-tuner", "tests": [["{py}", "tests/test_engine.py"]],
               "build": ["Build_Windows.bat", "nopause"], "build_output": "",
               "zip": "release/Ryzen9000-SweetSpot-Tuner-{ver}-windows.zip", "sums": "release/SHA256SUMS_{ver}.txt",
               "notes": "docs/release_notes/RELEASE_NOTES_{notesver}.md", "vt_extra": ["zen5_smu_bridge.exe"], "reddit": ""}
        notes = ("# T\n\n**Download:** `<add download link>`\n\n### Checksums & VirusTotal\n"
                 "- **VirusTotal:** `<add VirusTotal link>`\n- **SHA-256:** `<paste release/SHA256SUMS_v1.1.5-alpha.txt>`\n")
        rc, ran = self._run(cfg=cfg, ver="v1.1.5-alpha", notes=notes, notes_ver="v1.1.5")
        self.assertEqual(rc, 0, self.out.getvalue())
        self.assertEqual(ran[0][0], [sys.executable, "tests/test_engine.py"])
        self.assertEqual([c[0][2:] for c in ran[1:]], [["Build_Windows.bat", "nopause"], ["Publish_GitLab.bat"]])
        puts = [c[1] for c in CALLS if c[0] == "PUT"]
        self.assertEqual(puts[0], "/api/v4/projects/spawnitems-group%2Fryzen9000-sweetspot-tuner/packages/generic/"
                                  "ryzen9000-sweetspot-tuner/1.1.5-alpha/Ryzen9000-SweetSpot-Tuner-v1.1.5-alpha-windows.zip")
        p = self._release()
        self.assertEqual((p["tag_name"], p["name"]), ("v1.1.5-alpha", "Ryzen 9000 Sweet-Spot Tuner v1.1.5-alpha"))
        d = p["description"]
        self.assertNotIn("<", d.replace("<!--", ""))                       # every placeholder filled
        self.assertIn("VirusTotal: zen5_smu_bridge.exe", d)                 # the bridge is scanned too
        self.assertIn("```\nabc  Ryzen9000-SweetSpot-Tuner-v1.1.5-alpha-windows.zip\n```", d)
        self.assertEqual(p["assets"]["links"][1]["name"], "SHA256SUMS_v1.1.5-alpha.txt")
        self.assertNotIn("REDDIT_POST", self.out.getvalue())               # CPU tuners have no Reddit post

    def test_build_before_tests_when_the_tests_use_the_exes(self):
        rc, ran = self._run(cfg={"build_before_tests": True})
        self.assertEqual(rc, 0, self.out.getvalue())
        self.assertEqual([c[0][-1] for c in ran], ["Build_Windows.bat", "tests", "Publish_GitLab.bat"])
        rc, ran = self._run(cfg={"build_before_tests": True}, argv=["--dry-run"])
        self.assertEqual((rc, [c[0][-1] for c in ran]), (0, ["tests"]))     # dry run never builds

    def test_notes_without_placeholders_get_the_download_block(self):
        rc, _ran = self._run(notes="# Tuner v9.9.9\n\n* better\n")
        self.assertEqual(rc, 0)
        d = self._release()["description"]
        self.assertIn("### Download & checksums", d)
        self.assertIn("- **Download:** [SweetSpot-Tuner-v9.9.9-windows.zip](", d)
        self.assertIn("- **VirusTotal:** [VirusTotal scan](", d)
        self.assertIn("abc  SweetSpot-Tuner-v9.9.9-windows.zip", d)

    def test_published_version_is_never_changed(self):
        STATE["release_exists"] = True
        rc, ran = self._run()
        self.assertEqual(rc, 1)
        self.assertEqual(ran, [])                                            # stops before tests, build and push
        self.assertFalse([c for c in CALLS if c[0] in ("PUT", "POST")])

    def test_full_release_also_publishes_to_github(self):
        env = {"SWEETSPOT_GITLAB_TOKEN": "glpat-good", "SWEETSPOT_VT_KEY": "vt-good", "SWEETSPOT_GITHUB_TOKEN": "gh-good"}
        rc, _ran = self._run(env=env)
        self.assertEqual(rc, 0, self.out.getvalue())
        self.assertTrue(any(c[0] == "GH_PUSH" and c[1] == "spawnitems-group/rdna4-sweetspot-tuner" for c in CALLS))
        gh_rels = [c for c in CALLS if c[0] == "POST" and c[1] == "/repos/spawnitems-group/rdna4-sweetspot-tuner/releases"]
        self.assertEqual(len(gh_rels), 1)
        gh_assets = [c for c in CALLS if c[0] == "POST" and "/releases/77/assets?name=" in c[1]]
        self.assertEqual(len(gh_assets), 2)

    def test_github_token_file_imported_and_github_sync_mode(self):
        tokens = {"GitHub_Token.txt": "  gh-good\n"}
        rc, ran = self._run(
            argv=["--github-sync"], env={}, token_files=tokens,
            project_files={"release/SweetSpot-Tuner-v9.9.9-windows.zip": "zip", "release/SHA256SUMS.txt": "abc  SweetSpot-Tuner-v9.9.9-windows.zip\n"},
        )
        self.assertEqual(rc, 0, self.out.getvalue())
        self.assertEqual(ran, [])                                            # no build/tests/GitLab push in --github-sync
        self.assertEqual(self.saved, {"github": "gh-good"})
        self.assertNotIn("gh-good", self.out.getvalue())
        self.assertTrue(any(c[0] == "GH_PUSH" for c in CALLS))
        self.assertTrue(any(c[0] == "POST" and "/releases/77/assets?name=" in c[1] for c in CALLS))


class TestArkServerStudioConfig(unittest.TestCase):
    """This repository's tools/release_project.json (SpawnItems ARK Server Studio)."""
    REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_version_from_app_init_gets_v_prefix(self):
        cfg = R.load_config(self.REPO)
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "app"))
            _write(os.path.join(td, "app", "__init__.py"), "w", '"""x"""\n__version__ = "2.3.4-beta1"\nAPP_NAME = "X"\n')
            self.assertEqual(R.app_version(td, cfg), "v2.3.4-beta1")
            _write(os.path.join(td, "app", "__init__.py"), "w", "__version__ = 'v2.3.5'\n")
            self.assertEqual(R.app_version(td, cfg), "v2.3.5")          # no double prefix

    def test_repo_config_matches_the_build(self):
        cfg = R.load_config(self.REPO)
        ver = R.app_version(self.REPO, cfg)
        self.assertRegex(ver, r"^v\d+\.\d+\.\d+")
        self.assertEqual(cfg["project"], "spawnitems-group/arkserver-studio")
        self.assertEqual(R.fill(cfg["zip"], ver), f"release/ARK-Server-Studio-{ver}-windows.zip")
        self.assertEqual(cfg["build_output"], "dist/ARK_Server_Studio/ARK_Server_Studio.exe")
        for script in (cfg["build"][0], cfg["publish"][0]):
            self.assertTrue(os.path.isfile(os.path.join(self.REPO, script.replace("\\", os.sep))), script)
        self.assertTrue(os.path.isfile(os.path.join(self.REPO, R.fill(cfg["notes"], ver))), "release notes missing")

    def test_default_version_source_unchanged_for_the_other_tools(self):
        with tempfile.TemporaryDirectory() as td:
            _write(os.path.join(td, "app_ui.py"), "w", 'APP_VERSION = "v3.5.33"\n')
            self.assertEqual(R.app_version(td, dict(R.DEFAULT_CONFIG)), "v3.5.33")


class StudioPublishing(unittest.TestCase):
    def test_conflicting_release_modes_never_load_keys(self):
        with mock.patch.object(R, "get_keys") as keys, mock.patch.object(R, "say"):
            for args in (["--dry-run", "--github-sync"], ["--setup", "--github-sync"],
                         ["--skip-build"], ["--skip-build", "--dry-run"]):
                with self.subTest(args=args):
                    self.assertEqual(R.main(args), 1)
            keys.assert_not_called()

    def test_index_checks_staged_content_as_well_as_paths(self):
        import publish_files as policy
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td, mock.patch.object(policy.subprocess, "check_output") as cmd, \
                mock.patch.dict(os.environ, {"ARKSTUDIO_APPROVED_SOURCE": ""}):
            root = Path(td)
            (root / "tools").mkdir()
            (root / "tools/public-files.txt").write_text("README.md\n")
            (root / "README.md").write_bytes(b"ok\r\n")
            index = b"100644 abc 0\tREADME.md\0"
            cmd.side_effect = [index, b"abc blob 3\nok\n\n", index, b"abc blob 5\nother\n"]
            policy.verify_index(root)
            with self.assertRaisesRegex(SystemExit, "Index differs"):
                policy.verify_index(root)
            os.environ["ARKSTUDIO_APPROVED_SOURCE"] = policy.source_digest(root)
            (root / "README.md").write_bytes(b"edited")
            with self.assertRaisesRegex(SystemExit, "sources changed"):
                policy.verify_index(root)

    def test_service_upload_uses_only_approved_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "file.zip")
            _write(path, "wb", b"reviewed")
            for service in (R.GitLab("dummy"), R.VirusTotal("dummy"), R.GitHub("dummy", "example/project")):
                service.approved = {"file.zip": R.sha256(path)}
                self.assertEqual(R.upload_bytes(service, path), b"reviewed")
                _write(path, "wb", b"swapped")
                with self.assertRaises(ValueError):
                    R.upload_bytes(service, path)
                _write(path, "wb", b"reviewed")

    def test_studio_release_conflict_never_updates(self):
        gl = R.GitLab("dummy")
        with mock.patch.object(gl, "api", return_value=(409, {})) as api:
            with self.assertRaises(RuntimeError):
                gl.release("v1.0.0", "t", "d", [], "a" * 40)
            self.assertEqual(api.call_count, 1)
            self.assertEqual(api.call_args.args[2]["ref"], "a" * 40)

    def test_studio_mirror_pushes_only_one_reviewed_commit_and_tag(self):
        gh = R.GitHub("dummy", "example/project")
        with tempfile.TemporaryDirectory() as td, mock.patch.object(R.subprocess, "run") as git:
            os.mkdir(os.path.join(td, ".git"))
            git.return_value.returncode = 0
            gh.push_mirror(td, "v1.2.3", "b" * 40)
            git.assert_called_once()
            args = git.call_args.args[0]
            self.assertNotIn("--tags", args)
            self.assertIn("--atomic", args)
            self.assertEqual(args[-2:], ["b" * 40 + ":refs/heads/main", "b" * 40 + ":refs/tags/v1.2.3"])

    def test_immutable_assets_match_or_abort_without_delete(self):
        gh = R.GitHub("dummy", "example/project")
        gh.immutable = True
        with tempfile.TemporaryDirectory() as td, mock.patch.object(R, "http") as api:
            path = os.path.join(td, "file.zip")
            _write(path, "wb", b"test")
            asset = {"id": 13, "name": "file.zip", "digest": "sha256:" + R.sha256(path), "state": "uploaded"}
            rel = {"tag_name": "v1.2.3", "assets": [asset]}
            self.assertTrue(gh.upload_asset(rel, path).endswith("file.zip"))
            asset["digest"] += "0"
            with self.assertRaises(RuntimeError):
                gh.upload_asset(rel, path)
            api.assert_not_called()

    def test_studio_sync_requires_gitlab_commit_and_exact_asset(self):
        cfg = {"project": R.STUDIO}
        gl = mock.Mock()
        commit = "d" * 40
        with mock.patch.object(R, "reviewed_commit", return_value=commit), \
                mock.patch.object(R.urllib.request, "urlopen") as request, tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "z.zip")
            _write(path, "wb", b"same")
            gl.api.return_value = (200, {"commit": {"id": "c" * 40}})
            with self.assertRaises(RuntimeError):
                R.verify_published(gl, cfg, "v1.0.0", [path])
            request.assert_not_called()
            gl.api.return_value = (200, {"commit": {"id": commit}})
            data = request.return_value.__enter__.return_value
            data.read.return_value = b"diff"
            with self.assertRaises(RuntimeError):
                R.verify_published(gl, cfg, "v1.0.0", [path])
            data.read.return_value = b"same"
            self.assertEqual(R.verify_published(gl, cfg, "v1.0.0", [path]), commit)


if __name__ == "__main__":
    unittest.main()
