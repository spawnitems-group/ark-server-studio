"""Tests for app/steam.py (ported from audit/test_ref.py + v2 additions). No network."""
import json
import os
import socket
import stat
import struct
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import steam as S  # noqa: E402
from engine_b_fakes import fake_http  # noqa: E402


# =================================================================== Steam / VDF
ACF = r'''
"AppState"
{
	"appid"		"2430930"
	"Universe"		"1"
	"name"		"ARK: Survival Ascended Dedicated Server"
	"StateFlags"		"4"
	"installdir"		"ARK Survival Ascended Dedicated Server"
	"LastUpdated"		"1797220000"
	"SizeOnDisk"		"12345678901"
	"buildid"		"27369476"
	"LastOwner"		"0"
	"BytesToDownload"		"9371487164"
	"BytesDownloaded"		"9371487164"
	"AutoUpdateBehavior"		"0"
	"InstalledDepots"
	{
		"2430931"
		{
			"manifest"		"1234567890123456789"
			"size"		"12345678901"
		}
	}
	"UserConfig" { }
	"MountedConfig" { "language" "english" }
}
'''

APP_INFO_OUTPUT = r'''Redirecting stderr to 'C:\steamcmd\logs\stderr.txt'
[  0%] Checking for available updates...
[----] Verifying installation...
Steam Console Client (c) Valve Corporation - version 1765497601
-- type 'quit' to exit --
Loading Steam API...OK
Connecting anonymously to Steam Public...OK
Waiting for client config...OK
Waiting for user info...OK
AppID : 2430930, change number : 42230085/0, last change : Mon Dec 14 2026 10:00:00
"2430930"
{
	"common"
	{
		"name"		"ARK: Survival Ascended Dedicated Server"
		"type"		"Tool"
	}
	"config" { "installdir" "ARK Survival Ascended Dedicated Server" }
	"depots"
	{
		"2430931" { "config" { "oslist" "windows" } }
		"branches"
		{
			"public"
			{
				"buildid"		"27369476"
				"timeupdated"		"1797220406"
			}
			"public_test_realm"
			{
				"buildid"		"26164521"
				"description"		"Try out the \"new\" stuff"
				"pwdrequired"		"1"
				"timeupdated"		"1792778215"
			}
		}
	}
}
Unloading Steam API...OK
'''

# trimmed real response of https://api.steamcmd.net/v1/info/2430930 (2026-12-15)
STEAMCMD_NET_JSON = {"data": {"2430930": {"_change_number": 42230085, "appid": "2430930",
                     "common": {"name": "ARK: Survival Ascended Dedicated Server"},
                     "depots": {"branches": {
                         "public": {"buildid": "27369476", "timebuildupdated": "1797213572",
                                    "timeupdated": "1797220406"},
                         "public_test_realm": {"buildid": "26164521", "description": "Try out the new stuff",
                                               "timebuildupdated": "1792770733",
                                               "timeupdated": "1792778215"}}}}},
                     "status": "success"}

UPDATE_OUTPUT = """Redirecting stderr to 'C:\\steamcmd\\logs\\stderr.txt'
[  0%] Checking for available updates...
[----] Downloading update (0 of 59,815 KB)...
[ 45%] Downloading update (27,000 of 59,815 KB)...
[----] Verifying installation...
Steam Console Client (c) Valve Corporation - version 1765497601
Connecting anonymously to Steam Public...OK
Waiting for client config...OK
Waiting for user info...OK
 Update state (0x3) reconfiguring, progress: 0.00 (0 / 0)
 Update state (0x61) downloading, progress: 0.60 (56039216 / 9371487164)
 Update state (0x61) downloading, progress: 45.12 (4228415000 / 9371487164)
 Update state (0x81) verifying update, progress: 98.10 (9193429000 / 9371487164)
 Update state (0x101) committing, progress: 99.99 (9371000000 / 9371487164)
Success! App '2430930' fully installed.
"""


class SteamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_vdf_parser(self):
        v = S.parse_vdf(ACF)
        self.assertEqual(S.vget(v, "appstate", "BUILDID"), "27369476")
        self.assertEqual(S.vget(v, "AppState", "InstalledDepots", "2430931", "manifest"), "1234567890123456789")
        v2 = S.parse_vdf('// c\n"a" { "b" "x\\"y" k v "e" {} [$WIN32] }')
        self.assertEqual(v2, {"a": {"b": 'x"y', "k": "v", "e": {}}})
        with self.assertRaises(S.VdfError):
            S.parse_vdf('"a" { "b" "c"')

    def test_read_manifest(self):
        (self.d / "steamapps").mkdir()
        (self.d / "steamapps" / "appmanifest_2430930.acf").write_text(ACF, encoding="utf-8")
        m = S.read_app_manifest(self.d)
        self.assertEqual(m.buildid, 27369476)
        self.assertTrue(m.healthy)
        self.assertFalse(m.update_pending)
        self.assertEqual(m.branch, "public")
        # update pending + truncated file -> regex fallback
        bad = ACF.replace('"StateFlags"\t\t"4"', '"StateFlags"\t\t"6"').rsplit("}", 2)[0]
        (self.d / "steamapps" / "appmanifest_2430930.acf").write_text(bad, encoding="utf-8")
        m = S.read_app_manifest(self.d)
        self.assertEqual(m.buildid, 27369476)
        self.assertTrue(m.update_pending)
        self.assertIn("UpdateRequired", m.states)
        self.assertIsNone(S.read_app_manifest(self.d / "nope"))

    def test_parse_app_info_print(self):
        app = S.parse_app_info_print(APP_INFO_OUTPUT)
        self.assertEqual(S.branch_build_from_appinfo(app)["buildid"], 27369476)
        self.assertEqual(S.branch_build_from_appinfo(app, "public_test_realm")["buildid"], 26164521)
        self.assertIsNone(S.parse_app_info_print("No app info for AppID 2430930 found"))
        self.assertIsNone(S.parse_app_info_print(APP_INFO_OUTPUT[:APP_INFO_OUTPUT.index('"branches"')]))

    def test_resolver_steamcmd_net_and_cache(self):
        http = fake_http({S.STEAMCMD_NET_URL.format(appid=2430930): (200, STEAMCMD_NET_JSON)})
        r = S.LatestBuildResolver(http_get=http, order=("steamcmd_net",))
        res = r.latest()
        self.assertEqual((res["buildid"], res["source"]), (27369476, "steamcmd_net"))
        r.latest()
        self.assertEqual(len(http.calls), 1)          # cached
        r.latest(force=True)
        self.assertEqual(len(http.calls), 2)

    def test_resolver_fallback_to_steamcmd(self):
        exe = self._fake_steamcmd(APP_INFO_OUTPUT, 0)
        http = fake_http({S.STEAMCMD_NET_URL.format(appid=2430930): (503, None)})
        r = S.LatestBuildResolver(steamcmd_exe=exe, http_get=http)
        res = r.latest()
        self.assertEqual((res["buildid"], res["source"]), (27369476, "steamcmd"))
        self.assertTrue(any("steamcmd_net" in e for e in r.errors))

    def test_check_server_update(self):
        (self.d / "steamapps").mkdir()
        (self.d / "steamapps" / "appmanifest_2430930.acf").write_text(
            ACF.replace("27369476", "27000000"), encoding="utf-8")
        js = json.loads(json.dumps(STEAMCMD_NET_JSON))
        http = fake_http({S.STEAMCMD_NET_URL.format(appid=2430930): (200, js)})
        r = S.LatestBuildResolver(http_get=http, order=("steamcmd_net",))
        res = S.check_server_update(self.d, r)
        self.assertTrue(res["update_available"])
        self.assertEqual(res["reason"], "27000000 -> 27369476")
        r2 = S.LatestBuildResolver(http_get=fake_http({}), order=("steamcmd_net",))
        self.assertIsNone(S.check_server_update(self.d, r2)["update_available"])
        self.assertEqual(S.check_server_update(self.d / "x", r)["reason"], "not installed")

    def test_parse_steamcmd_lines(self):
        evs = [S.parse_steamcmd_line(line) for line in UPDATE_OUTPUT.splitlines()]
        prog = [e for e in evs if e and e["kind"] == "progress"]
        self.assertEqual(len(prog), 5)
        self.assertAlmostEqual(prog[2]["percent"], 45.12)
        self.assertEqual(prog[2]["state"], 0x61)
        self.assertEqual(prog[2]["total"], 9371487164)
        self.assertEqual(prog[3]["phase"], "verifying update")
        sup = [e for e in evs if e and e["kind"] == "selfupdate"]
        self.assertEqual(sup[2]["percent"], 45.0)
        self.assertEqual(evs[-1]["kind"], "success")
        e = S.parse_steamcmd_line("Error! App '2430930' state is 0x202 after update job.")
        self.assertEqual((e["code"], e["retryable"]), (0x202, False))
        e = S.parse_steamcmd_line("Error! App '2430930' state is 0x602 after update job.")
        self.assertTrue(e["retryable"])
        e = S.parse_steamcmd_line("ERROR! Failed to install app '2430930' (No subscription)")
        self.assertFalse(e["retryable"])
        e = S.parse_steamcmd_line("Success! App '2430930' already up to date.")
        self.assertTrue(e["already_up_to_date"])
        self.assertIsNone(S.parse_steamcmd_line("   "))

    # ---- runner with a fake steamcmd executable (python script)
    def _fake_steamcmd(self, output, code, sep="\n", counter_fail_first=None, sleep=0.0):
        script = self.d / f"steamcmd_{len(list(self.d.iterdir()))}.py"
        cnt = self.d / (script.name + ".cnt")
        script.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import sys, time, os
            cnt = {str(cnt)!r}
            n = int(open(cnt).read()) + 1 if os.path.exists(cnt) else 1
            open(cnt, "w").write(str(n))
            out = {output!r}
            fail = {counter_fail_first!r}
            if fail and n == 1:
                out = fail
            for line in out.splitlines():
                sys.stdout.write(line + {sep!r}); sys.stdout.flush(); time.sleep({sleep})
            sys.exit({code} if not (fail and n == 1) else 8)
            """))
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        if os.name == "nt":
            bat = script.with_suffix(".bat")
            bat.write_text(f'@"{sys.executable}" "{script}" %*\n')
            return str(bat)
        return str(script)

    def test_runner_progress_and_success(self):
        exe = self._fake_steamcmd(UPDATE_OUTPUT, 0, sep="\r")   # \r separated like a live console
        events = []
        res = S.SteamCmd(exe).app_update(str(self.d / "srv"), on_event=events.append, retries=0)
        self.assertTrue(res.ok, res)
        pcts = [e["percent"] for e in events if e["kind"] == "progress"]
        self.assertEqual(pcts, [0.0, 0.6, 45.12, 98.1, 99.99])

    def test_runner_retry_then_success(self):
        fail = "Error! App '2430930' state is 0x602 after update job.\n"
        exe = self._fake_steamcmd(UPDATE_OUTPUT, 0, counter_fail_first=fail)
        events = []
        res = S.SteamCmd(exe).app_update(str(self.d), on_event=events.append, retries=2, retry_delay=0.05)
        self.assertTrue(res.ok)
        self.assertEqual(res.attempts, 2)
        self.assertTrue(any(e["kind"] == "retry" for e in events))

    def test_runner_non_retryable(self):
        exe = self._fake_steamcmd("Error! App '2430930' state is 0x202 after update job.\n", 8)
        res = S.SteamCmd(exe).app_update(str(self.d), retries=3, retry_delay=0.01)
        self.assertFalse(res.ok)
        self.assertEqual(res.attempts, 1)
        self.assertEqual(res.error["code"], 0x202)

    def test_runner_no_success_line_is_failure(self):
        exe = self._fake_steamcmd("[  0%] Checking for available updates...\n", 7)
        res = S.SteamCmd(exe).app_update(str(self.d), retries=1, retry_delay=0.01)
        self.assertFalse(res.ok)
        self.assertEqual(res.attempts, 2)

    def test_fake_failure_even_when_current(self):
        import contextlib
        import io
        from unittest.mock import patch
        from tools.fake_steamcmd import app_update
        with patch.dict(os.environ, FAKE_STEAMCMD_SECONDS="0"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app_update(self.d, self.d, False), 0)
            (self.d / "fail_next").write_text("0x202")
            self.assertEqual(app_update(self.d, self.d, False), 8)
            self.assertEqual(app_update(self.d, self.d, False), 0)

    def test_runner_idle_timeout_and_cancel(self):
        exe = self._fake_steamcmd("a\nb\nc\nd\n", 0, sleep=2)
        res = S.SteamCmd(exe).run(["+quit"], idle_timeout=0.8, retries=0)
        self.assertTrue(res.timed_out)
        self.assertFalse(res.ok)
        sc = S.SteamCmd(exe)
        threading.Timer(0.5, sc.cancel).start()
        t0 = time.monotonic()
        res = sc.run(["+quit"], retries=0)
        self.assertTrue(res.cancelled)
        self.assertLess(time.monotonic() - t0, 5)

    # ---- mods
    CFW = {"id": 928708, "title": "Custom Dino Levels", "summary": "Level distribution mod. ",
           "urls": {"curseforge": "https://www.curseforge.com/ark-survival-ascended/mods/custom-dino-levels"},
           "thumbnail": "https://83374.media.forgecdn.net/avatars/thumbnails/895/998/256/256/x.png",
           "files": [
               {"id": 9416336, "name": "custom-dino-levels-windowsserver-3.zip", "uploaded_at": "2026-11-03T08:57:14.073Z"},
               {"id": 9416337, "name": "custom-dino-levels-ps5-4.zip", "uploaded_at": "2026-11-04T08:57:13.903Z"},
               {"id": 6601211, "name": "custom dino levels-windowsserver 3.zip", "uploaded_at": "2025-05-31T14:07:48.97Z"}],
           "download": {"id": 9416337}}

    def test_mods_keyless_cfwidget(self):
        http = fake_http({"https://api.cfwidget.com/928708": (200, self.CFW),
                          "https://api.cfwidget.com/111111": (404, None)})
        c = S.ModInfoClient(cache_file=str(self.d / "mods.json"), http_get=http)
        res = c.get_mods(["Custom Dino Levels (928708)", "111111", "928708"])
        self.assertEqual(list(res), [928708, 111111])
        m = res[928708]
        self.assertEqual((m.name, m.latest_file_id, m.source), ("Custom Dino Levels", 9416336, "cfwidget"))
        self.assertTrue(m.thumbnail.startswith("https://"))
        self.assertFalse(res[111111].found)
        n = len(http.calls)
        c.get_mods([928708])
        self.assertEqual(len(http.calls), n)              # served from cache
        c2 = S.ModInfoClient(cache_file=str(self.d / "mods.json"), http_get=fake_http({}), ttl=0)
        # network down -> stale cache instead of nothing
        c2.http_get = lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))
        m2 = c2.get_mods([928708])[928708]
        self.assertEqual((m2.source, m2.latest_file_id), ("cache", 9416336))

    def test_mods_cfwidget_202_then_200(self):
        seq = [(202, None), (200, self.CFW)]
        http = fake_http({"https://api.cfwidget.com/928708": lambda: seq.pop(0)})
        orig = S.time.sleep
        S.time.sleep = lambda s: None
        try:
            m = S.ModInfoClient(http_get=http).get_mods([928708])[928708]
        finally:
            S.time.sleep = orig
        self.assertEqual(m.latest_file_id, 9416336)

    def test_mods_with_api_key_and_fallback(self):
        cf = {"data": [{"id": 928708, "gameId": 83374, "name": "Custom Dino Levels", "summary": "s",
                        "logo": {"thumbnailUrl": "https://t/x.png"},
                        "links": {"websiteUrl": "https://www.curseforge.com/ark-survival-ascended/mods/cdl"},
                        "dateModified": "2026-11-03T09:00:00Z",
                        "latestFiles": [
                            {"id": 9416335, "fileName": "cdl-ps5-3.zip", "fileDate": "2026-11-03T08:57:13Z",
                             "gameVersions": ["PS5"]},
                            {"id": 9416336, "fileName": "cdl-3.zip", "fileDate": "2026-11-03T08:57:14Z",
                             "gameVersions": ["WindowsServer"]}]}]}
        http = fake_http({S.CF_API + "/v1/mods": (200, cf),
                          "https://api.cfwidget.com/222222": (200, dict(self.CFW, id=222222, title="Other"))})
        res = S.ModInfoClient(api_key="k", http_get=http).get_mods([928708, 222222])
        self.assertEqual((res[928708].source, res[928708].latest_file_id), ("curseforge", 9416336))
        self.assertEqual(http.calls[0][1], {"x-api-key": "k"})
        self.assertEqual(json.loads(http.calls[0][2]), {"modIds": [928708, 222222], "filterPcOnly": False})
        self.assertFalse(res[222222].found)                   # CF answered -> authoritative
        # invalid key (403) -> transparently falls back to cfwidget
        http2 = fake_http({S.CF_API + "/v1/mods": (403, None),
                           "https://api.cfwidget.com/928708": (200, self.CFW)})
        m = S.ModInfoClient(api_key="bad", http_get=http2).get_mods([928708])[928708]
        self.assertEqual(m.source, "cfwidget")

    def test_mod_update_tracker(self):
        t = S.ModUpdateTracker(str(self.d / "base.json"))
        infos = {928708: S.ModInfo(928708, latest_file_id=1, source="cfwidget"),
                 5555: S.ModInfo(5555, latest_file_id=7, source="cfwidget")}
        t.mark_started(infos)
        self.assertEqual(t.check(infos), [])
        infos[928708] = S.ModInfo(928708, latest_file_id=2, source="cfwidget")
        infos[9999] = S.ModInfo(9999, latest_file_id=3, source="cfwidget")   # newly added: ignored
        self.assertEqual([m.id for m in S.ModUpdateTracker(str(self.d / "base.json")).check(infos)], [928708])

    def test_scan_installed_mods(self):
        base = self.d / "ShooterGame" / "Binaries" / "Win64" / "ShooterGame"
        (base / "Mods" / "83374" / "CustomDinoLevels").mkdir(parents=True)
        (base / "Mods" / "83374" / "CustomDinoLevels" / "a.pak").write_bytes(b"x")
        (base / "ModsUserData" / "83374").mkdir(parents=True)
        (base / "ModsUserData" / "83374" / "library.json").write_text(json.dumps(
            {"installedMods": [{"details": {"iD": 928708, "name": "Custom Dino Levels"},
                                "installedFile": {"iD": 9416336, "fileDate": "2026-11-03T08:57:14Z"}}]}),
            encoding="utf-8")
        r = S.scan_installed_mods(self.d)
        self.assertEqual(r["folders"][0]["name"], "CustomDinoLevels")
        self.assertEqual(r["library"]["928708"]["file_id"], 9416336)


class SteamV2Tests(unittest.TestCase):
    def test_log_progress_only_new_complete_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "logs" / "console_log.txt"
            path.parent.mkdir()
            line = b"[10:40] Update state (0x61) downloading, progress: 10.00 (10 / 100)"
            path.write_bytes(line + b"\n")
            tail = S._SteamProgressLog(tmp)
            self.assertIsNone(tail.poll())
            with path.open("ab") as f:
                f.write(line)
            self.assertIsNone(tail.poll())
            with path.open("ab") as f:
                f.write(b"\r\nSuccess! App '2430930' fully installed.\n")
            self.assertEqual(tail.poll()["done"], 10)
            self.assertIsNone(tail.poll())
            path.write_bytes(line + b"\n")
            self.assertEqual(tail.poll()["done"], 10)
            path.unlink()
            self.assertIsNone(tail.poll())

    def test_buffered_steam_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "buffered.py"
            script.write_text(textwrap.dedent("""
                import time
                from pathlib import Path
                Path('logs').mkdir()
                line = 'Update state (0x61) downloading, progress: 50.00 (50 / 100)'
                Path('logs/console_log.txt').write_text(line + chr(10))
                time.sleep(2)
                print(line.replace('50', '25'))
                print(line)
                print("Success! App '2430930' fully installed.")
            """))
            events = []
            runner = S.SteamCmd(sys.executable, tmp)
            result = runner.run([str(script), "+app_update", "2430930"], retries=0,
                                on_event=lambda e: events.append((e, runner._proc.poll())))
            self.assertTrue(result.ok, result.output)
            self.assertEqual([(e["done"], rc) for e, rc in events if e["kind"] == "progress"], [(50, None)])

    CFW = SteamTests.CFW

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_modinfo_extras_and_api_shape(self):
        js = dict(self.CFW, downloads={"total": 7838778, "monthly": 0},
                  members=[{"title": "Owner", "username": "kitzykatty"}], categories=["Creatures"],
                  created_at="2023-10-28T14:29:42.323Z")
        http = fake_http({"https://api.cfwidget.com/928708": (200, js)})
        m = S.ModInfoClient(http_get=http).get_mods([928708])[928708]
        self.assertEqual((m.downloads, m.authors, m.slug), (7838778, ["kitzykatty"], "custom-dino-levels"))
        self.assertEqual(m.platforms, ["windowsserver", "ps5"])
        self.assertTrue(m.crossplay)
        api = m.to_api()
        for k in ("id", "name", "summary", "thumb", "url", "updated", "downloads", "authors", "server_file_id",
                  "crossplay"):
            self.assertIn(k, api)
        self.assertEqual(api["id"], "928708")
        self.assertEqual(api["server_file_id"], 9416336)

    def test_pc_only_mod_and_other_game(self):
        pc = dict(self.CFW, files=[{"id": 1, "name": "x-windowsserver-1.zip", "uploaded_at": "2026"},
                                   {"id": 2, "name": "x-windows-1.zip", "uploaded_at": "2026"}])
        mc = dict(self.CFW, id=238222, urls={"curseforge": "https://www.curseforge.com/minecraft/mc-mods/jei"})
        http = fake_http({"https://api.cfwidget.com/928708": (200, pc), "https://api.cfwidget.com/238222": (200, mc)})
        res = S.ModInfoClient(http_get=http).get_mods([928708, 238222])
        self.assertIs(res[928708].crossplay, False)
        self.assertFalse(res[238222].found)
        self.assertEqual(res[238222].error_code, "not_asa")

    def test_error_codes(self):
        http = fake_http({"https://api.cfwidget.com/111111": (404, None)})
        c = S.ModInfoClient(http_get=http)
        self.assertEqual(c.get_mods([111111])[111111].error_code, "not_found")
        c.http_get = lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))
        m = c.get_mods([222222])[222222]
        self.assertEqual((m.found, m.error_code), (False, "network"))

    def test_slug_lookup_cfwidget_and_cache(self):
        js = dict(self.CFW, id=1005639, title="Club ARK",
                  urls={"curseforge": "https://www.curseforge.com/ark-survival-ascended/mods/club-ark"})
        http = fake_http({"https://api.cfwidget.com/ark-survival-ascended/mods/club-ark": (200, js)})
        cache = str(self.d / "c.json")
        c = S.ModInfoClient(cache_file=cache, http_get=http)
        m = c.id_for_slug("club-ark")
        self.assertEqual((m.id, m.name), (1005639, "Club ARK"))
        self.assertIsNone(c.id_for_slug("does-not-exist"))
        self.assertIsNone(c.id_for_slug("Bad Slug!"))
        # persisted slug map -> second client resolves without network
        c2 = S.ModInfoClient(cache_file=cache, http_get=fake_http({}))
        self.assertEqual(c2.id_for_slug("club-ark").id, 1005639)
        data = json.loads(Path(cache).read_text())
        self.assertEqual(data["__slugs__"], {"club-ark": 1005639})

    def test_slug_lookup_with_api_key(self):
        url = S.CF_API + "/v1/mods/search?gameId=83374&slug=cdl"
        cf = {"data": [{"id": 928708, "gameId": 83374, "slug": "cdl", "name": "CDL", "downloadCount": 5,
                        "authors": [{"name": "kitzy"}], "latestFiles": [
                            {"id": 7, "fileName": "cdl-windowsserver-1.zip", "fileDate": "2026-01-01"}]}]}
        http = fake_http({url: (200, cf)})
        m = S.ModInfoClient(api_key="k", http_get=http).id_for_slug("cdl")
        self.assertEqual((m.id, m.latest_file_id, m.authors, m.crossplay), (928708, 7, ["kitzy"], False))

    def test_old_cache_format_loads(self):
        cache = self.d / "old.json"
        cache.write_text(json.dumps({"928708": {"id": 928708, "name": "Old", "latest_file_id": 5,
                                                "fetched_at": time.time(), "future_field": 1}}))
        m = S.ModInfoClient(cache_file=str(cache), http_get=fake_http({})).get_mods([928708])[928708]
        self.assertEqual((m.name, m.latest_file_id), ("Old", 5))

    def test_tracker_keeps_baseline_of_unreachable_mods(self):
        t = S.ModUpdateTracker(str(self.d / "sub" / "b.json"))
        t.mark_started({1111: S.ModInfo(1111, latest_file_id=1, source="cfwidget"),
                        2222: S.ModInfo(2222, latest_file_id=2, source="cfwidget")})
        t.mark_started({1111: S.ModInfo(1111, latest_file_id=3, source="cfwidget"),
                        2222: S.ModInfo(2222, found=False, error_code="network")})
        self.assertEqual(t.baseline["2222"]["file_id"], 2)
        self.assertEqual(t.baseline["1111"]["file_id"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
