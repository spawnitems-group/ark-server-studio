"""ModService tests: resolve, validation, update tracking (mocked HTTP, no network)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import events  # noqa: E402
from app.mods import ModService, parse_mod_input  # noqa: E402
from engine_b_fakes import FakeManager, fake_http, make_store  # noqa: E402

CF = "https://api.cfwidget.com/"


def cfw(mid, title, slug, files=None):
    return {"id": mid, "title": title, "summary": "s",
            "urls": {"curseforge": f"https://www.curseforge.com/ark-survival-ascended/mods/{slug}"},
            "thumbnail": "https://x/t.png", "downloads": {"total": 10},
            "files": files or [{"id": 100, "name": f"{slug}-windowsserver-1.zip", "uploaded_at": "2026-11-01T00:00:00Z"},
                               {"id": 101, "name": f"{slug}-ps5-1.zip", "uploaded_at": "2026-11-01T00:00:01Z"}]}


class ParseTests(unittest.TestCase):
    def test_project_url_validation(self):
        for url in ("https://fakecurseforge.com/projects/928708", "ftp://curseforge.com/projects/928708",
                    "https://curseforge.com/projects/0", "https://curseforge.com/?projectId=1"):
            self.assertEqual(parse_mod_input(url)["kind"], "invalid", url)
        for suffix in ("projects/00928708", "?projectId=00928708", "projects/731604991"):
            self.assertEqual(parse_mod_input("https://curseforge.com/" + suffix),
                             parse_mod_input(suffix.split("/")[-1].split("=")[-1]))

    def test_parse_inputs(self):
        P = parse_mod_input
        self.assertEqual(P("928708"), {"kind": "id", "id": "928708"})
        self.assertEqual(P("Custom Dino Levels (928708)")["id"], "928708")
        self.assertEqual(P("#928708")["id"], "928708")
        self.assertEqual(P("https://www.curseforge.com/ark-survival-ascended/mods/club-ark"),
                         {"kind": "slug", "slug": "club-ark"})
        self.assertEqual(P("curseforge.com/ark-survival-ascended/mods/club-ark/files/123")["slug"], "club-ark")
        self.assertEqual(P("https://www.curseforge.com/projects/928708")["id"], "928708")
        self.assertEqual(P("https://steamcommunity.com/sharedfiles/filedetails/?id=731604991")["kind"], "ase")
        self.assertEqual(P("731604991")["kind"], "ase")
        self.assertEqual(P("https://www.curseforge.com/ark-survival-evolved/mods/x")["kind"], "ase")
        self.assertEqual(P("https://www.curseforge.com/minecraft/mc-mods/jei")["kind"], "other_game")
        self.assertEqual(P("https://evil.example.com/ark-survival-ascended/mods/x")["kind"], "invalid")
        self.assertEqual(P("12")["kind"], "invalid")
        self.assertEqual(P("")["kind"], "empty")
        self.assertEqual(P("custom-dino-levels"), {"kind": "slug", "slug": "custom-dino-levels"})
        self.assertEqual(P("hello world")["kind"], "invalid")


class ModServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.store, self.sids, _ = make_store(self.tmp.name)
        self.table = {CF + "928708": (200, cfw(928708, "Custom Dino Levels", "custom-dino-levels")),
                      CF + "1005639": (200, cfw(1005639, "Club ARK", "club-ark")),
                      CF + "ark-survival-ascended/mods/club-ark": (200, cfw(1005639, "Club ARK", "club-ark")),
                      CF + "111111": (404, None)}
        self.http = fake_http(self.table)
        self.svc = ModService(self.store, self.d, http_get=self.http,
                              maps=[{"id": "BobsMissions_WP", "map_name": "BobsMissions_WP", "name": "Club ARK",
                                     "mod_id": 1005639}])

    def tearDown(self):
        self.svc.stop()
        self.tmp.cleanup()

    def set_server(self, **kw):
        sid = self.sids[0]

        def fn(cfg):
            for s in cfg["servers"]:
                if s["id"] == sid:
                    s.update(kw)
        self.store.update(fn)
        return sid

    def test_info_and_negative_cache(self):
        res = self.svc.info(["928708", "111111"])
        self.assertEqual([r["id"] for r in res], ["928708", "111111"])
        self.assertEqual(res[0]["name"], "Custom Dino Levels")
        self.assertTrue(res[0]["crossplay"])
        self.assertEqual(res[1]["error_code"], "not_found")
        n = len(self.http.calls)
        self.svc.info(["928708", "111111"])
        self.assertEqual(len(self.http.calls), n)      # positive + negative cache

    def test_info_parallel_keyless(self):
        res = self.svc.info(["928708", "1005639", "111111"])
        self.assertEqual(len(res), 3)

    def test_resolve(self):
        r = self.svc.resolve("https://www.curseforge.com/ark-survival-ascended/mods/club-ark")
        self.assertTrue(r["ok"])
        self.assertEqual(r["id"], "1005639")
        self.assertEqual(r["info"]["name"], "Club ARK")
        r = self.svc.resolve("731604991")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_key"], "mods.error.ase")
        r = self.svc.resolve("111111")
        self.assertEqual(r["error_key"], "mods.error.not_found")
        r = self.svc.resolve("928708, 1005639\n928708")
        self.assertEqual([x["id"] for x in r["results"]], ["928708", "1005639"])
        r = self.svc.resolve("Custom Dino Levels (928708)")
        self.assertEqual(len(r["results"]), 1)
        self.assertEqual(r["id"], "928708")

    def test_resolve_offline_id_is_accepted_with_warning(self):
        self.svc._client.http_get = lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))
        r = self.svc.resolve("555555")
        self.assertTrue(r["ok"])
        self.assertEqual(r["warnings"][0]["key"], "mods.warn.unverified")
        r = self.svc.resolve("https://www.curseforge.com/ark-survival-ascended/mods/foo-bar")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_key"], "mods.error.network")

    def test_validate(self):
        srv = dict(self.store.server(self.sids[0]))
        srv.update(map="BobsMissions_WP", platforms="ALL",
                        mods=[{"id": "928708", "enabled": True}, {"id": "928708", "enabled": True},
                              {"id": "731604991", "enabled": True}, {"id": "abc", "enabled": True},
                              {"id": "111111", "enabled": True}],
                        passive_mods=["928708"])
        v = self.svc.validate(srv, lookup=True)   # unsaved draft (the store itself rejects such lists)
        keys = sorted(i["key"] for i in v["issues"])
        self.assertIn("mods.issue.duplicate", keys)
        self.assertIn("mods.issue.ase_id", keys)
        self.assertIn("mods.issue.invalid_id", keys)
        self.assertIn("mods.issue.map_mod_missing", keys)
        self.assertIn("mods.issue.not_found", keys)
        self.assertIn("mods.issue.active_and_passive", keys)
        self.assertFalse(v["ok"])
        fix = [i["fix"] for i in v["issues"] if i["key"] == "mods.issue.map_mod_missing"][0]
        self.assertEqual(fix, {"action": "add_mod", "mod_id": "1005639"})
        # every issue carries an English fallback text
        self.assertTrue(all(i["text"] for i in v["issues"]))

    def test_validate_crossplay_warning(self):
        self.table[CF + "222222"] = (200, cfw(222222, "PC Only", "pc-only", files=[
            {"id": 1, "name": "pc-only-windowsserver-1.zip", "uploaded_at": "2026"}]))
        self.set_server(platforms="ALL", mods=[{"id": "222222", "enabled": True}], passive_mods=[])
        v = self.svc.validate(self.sids[0], lookup=True)
        self.assertEqual([i["key"] for i in v["issues"]], ["mods.issue.not_crossplay"])
        self.assertTrue(v["ok"])
        self.set_server(platforms="PC")
        self.assertEqual(self.svc.validate(self.sids[0], lookup=True)["issues"], [])
        # offline validation uses the cache only
        self.svc._client.http_get = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network allowed"))
        self.set_server(platforms="ALL")
        self.assertEqual(len(self.svc.validate(self.sids[0])["issues"]), 1)

    def test_update_tracking(self):
        sid = self.set_server(mods=[{"id": "928708", "enabled": True}])
        mgr = FakeManager()
        mgr.add(sid, running=True)
        self.svc.attach(mgr)
        got, cb = [], []
        events.BUS.listen(lambda ev: got.append(ev), "mods_update")
        self.svc.on_update(lambda s, mods: cb.append((s, mods)))
        self.svc.mark_started(sid)
        self.assertEqual(self.svc.check_updates(sid), [])
        # a new server file appears
        self.table[CF + "928708"] = (200, cfw(928708, "Custom Dino Levels", "custom-dino-levels", files=[
            {"id": 200, "name": "cdl-windowsserver-2.zip", "uploaded_at": "2026-12-01T00:00:00Z"}]))
        ups = self.svc.check_updates(sid)
        self.assertEqual([(u["id"], u["file_id"]) for u in ups], [("928708", 200)])
        self.assertEqual(self.svc.updates_available(sid)[0]["id"], "928708")
        mine = [e for e in got if e["server_id"] == sid]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["data"]["server_id"], sid)
        self.assertEqual(cb[0][0], sid)
        # same update again -> no duplicate announcement
        self.svc.check_updates(sid)
        self.assertEqual(len([e for e in got if e["server_id"] == sid]), 1)
        # restart = new baseline -> cleared (+ an empty mods_update so the UI drops the badge)
        self.svc.mark_started(sid)
        self.assertEqual(self.svc.updates_available(sid), [])
        self.assertEqual(got[-1]["data"]["mods"], [])

    def test_tick_respects_interval_and_running(self):
        sid = self.set_server(mods=[{"id": "928708", "enabled": True}])
        mgr = FakeManager()
        mgr.add(sid, running=False)
        self.svc.attach(mgr)
        self.svc.tick(now=10_000_000_000)
        self.assertIsNone(self.svc.last_check(sid))
        mgr.running[sid] = True
        self.svc.tick(now=10_000_000_000)
        self.assertIsNotNone(self.svc.last_check(sid))       # first check creates the baseline
        self.assertTrue(self.svc.tracker(sid).baseline)
        last = self.svc.last_check(sid)
        self.svc.tick(now=last + 60)                         # < 15 min -> no new check
        self.assertEqual(self.svc.last_check(sid), last)

    def test_manager_started_hook(self):
        sid = self.set_server(mods=[{"id": "928708", "enabled": True}])
        mgr = FakeManager()
        self.svc.attach(mgr)
        self.svc.mark_started_async = self.svc.mark_started   # synchronous for the test
        self.svc.attach(mgr)
        mgr.fire("started", sid)
        self.assertEqual(self.svc.tracker(sid).baseline["928708"]["file_id"], 100)

    def test_api_key_used_when_configured(self):
        def fn(cfg):
            cfg["app"]["curseforge_api_key"] = "secret-key"
        self.store.update(fn)
        from app import steam
        self.table[steam.CF_API + "/v1/mods"] = (200, {"data": [{"id": 928708, "gameId": 83374, "name": "CDL",
                                                                  "latestFiles": []}]})
        res = self.svc.info(["928708"], force=True)
        self.assertEqual(res[0]["source"], "curseforge")
        self.assertEqual(self.http.calls[-1][1], {"x-api-key": "secret-key"})

    def test_server_mods_overview(self):
        sid = self.set_server(mods=[{"id": "928708", "enabled": False}], passive_mods=["1005639"])
        self.svc.info(["928708"])
        o = self.svc.server_mods(sid)
        self.assertEqual([(m["id"], m["enabled"], m["passive"]) for m in o["mods"]],
                         [("928708", False, False), ("1005639", True, True)])
        self.assertEqual(o["mods"][0]["info"]["name"], "Custom Dino Levels")


if __name__ == "__main__":
    unittest.main(verbosity=2)
