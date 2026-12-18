"""api_engine_b route tests (handlers called through the router; services faked, no network)."""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import api_engine_b  # noqa: E402,F401  (registers routes)
from app import services  # noqa: E402
from app.mods import ModService  # noqa: E402
from app.network import NetworkService  # noqa: E402
from app.players import PlayerService  # noqa: E402
from app.web.router import ApiError, Request, match  # noqa: E402
from engine_b_fakes import FakeManager, FakeRcon, fake_http, make_store  # noqa: E402

A = "0002a1b2c3d4e5f60718293a4b5c6d7e"


def call(method, path, query=None, body=None):
    fn, params, exists = match(method, path)
    if fn is None:
        raise AssertionError(f"no route {method} {path} (exists={exists})")
    return fn(Request(method=method, path=path, params=params, query=query or {},
                      json=body if body is not None else {}))


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(services, k) for k in ("store", "manager", "mods", "players", "network")}
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self.sids, _ = make_store(self.tmp.name)
        self.sid = self.sids[0]
        self.rcon = FakeRcon(style="ark")
        self.rcon.responses["ListPlayers"] = f"0. Alice, {A}\n "
        self.mgr = FakeManager()
        self.mgr.add(self.sid, self.rcon, running=True)
        http = fake_http({"https://api.cfwidget.com/928708": (200, {
            "id": 928708, "title": "CDL", "urls": {
                "curseforge": "https://www.curseforge.com/ark-survival-ascended/mods/cdl"},
            "files": [{"id": 5, "name": "cdl-windowsserver-1.zip", "uploaded_at": "2026"}]})})
        services.store = self.store
        services.manager = self.mgr
        services.mods = ModService(self.store, self.tmp.name, http_get=http, maps=[])
        services.players = PlayerService(self.mgr, self.store, self.tmp.name)
        services.network = NetworkService(
            self.store, self.mgr, sim=True, is_windows=False, upnp=lambda: None,
            http_text=lambda url, timeout=6.0: (200, "198.51.100.4"),
            open_stream=lambda url, timeout=20.0: io.BytesIO(json.dumps([
                {"Name": "Test Server 1", "IP": "198.51.100.4", "Port": 7777, "BuildId": 101,
                 "MinorBuildId": 27}]).encode()))

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(services, k, v)
        self.mgr.close()
        self.rcon.close()
        self.tmp.cleanup()

    def assertApiError(self, status, key, fn, *a, **kw):
        with self.assertRaises(ApiError) as cm:
            fn(*a, **kw)
        self.assertEqual(cm.exception.status, status)
        if key:
            self.assertEqual(cm.exception.key, key)
        return cm.exception

    def test_mods_routes(self):
        res = call("GET", "/api/mods/info", {"ids": "928708"})
        self.assertEqual(res[0]["name"], "CDL")
        self.assertEqual(call("GET", "/api/mods/info", {"ids": ""}), [])
        r = call("GET", "/api/mods/resolve", {"q": "https://steamcommunity.com/sharedfiles/filedetails/?id=1"})
        self.assertEqual(r["error_key"], "mods.error.ase")
        self.assertIn("results", r)
        o = call("GET", f"/api/servers/{self.sid}/mods")
        self.assertIn("issues", o)
        v = call("POST", f"/api/servers/{self.sid}/mods/check", body={"mods": [{"id": "928708", "enabled": True}],
                                                                      "platforms": "ALL"})
        self.assertEqual([i["key"] for i in v["issues"]], ["mods.issue.not_crossplay"])
        self.assertEqual(call("POST", f"/api/servers/{self.sid}/mods/check-updates")["updates"], [])

    def test_unknown_server_404(self):
        self.assertApiError(404, "error.server_not_found", call, "GET", "/api/servers/s_nope/players")

    def test_players_routes(self):
        services.players.poll_server(self.sid)
        p = call("GET", f"/api/servers/{self.sid}/players")
        for k in ("online", "recent", "banned", "whitelist"):
            self.assertIn(k, p)
        self.assertEqual(p["online"][0]["eos_id"], A)
        self.assertTrue(call("POST", f"/api/servers/{self.sid}/players/{A}/kick")["ok"])
        self.assertApiError(400, "players.error.invalid_id", call, "POST", f"/api/servers/{self.sid}/players/x/kick")
        self.assertTrue(call("POST", f"/api/servers/{self.sid}/players/{A}/message", body={"text": "hi"})["ok"])
        self.assertIsInstance(call("GET", f"/api/servers/{self.sid}/chat", {"limit": "10"}), list)
        self.assertTrue(call("POST", f"/api/servers/{self.sid}/chat", body={"text": "hello all"})["ok"])
        self.assertIn("ServerChat hello all", self.rcon.commands)

    def test_rcon_console(self):
        r = call("POST", f"/api/servers/{self.sid}/rcon", body={"command": "SaveWorld"})
        self.assertEqual(r["output"], "World Saved")
        self.assertFalse(r["no_response"])
        r = call("POST", f"/api/servers/{self.sid}/rcon", body={"command": "SetTimeOfDay 08:00"})
        self.assertTrue(r["no_response"])
        e = self.assertApiError(409, "rcon.error.confirm_required", call, "POST", f"/api/servers/{self.sid}/rcon",
                                body={"command": "DestroyWildDinos"})
        self.assertEqual(e.params["command"], "DestroyWildDinos")
        call("POST", f"/api/servers/{self.sid}/rcon", body={"command": "DestroyWildDinos", "confirm": True})
        self.assertApiError(400, "rcon.error.bad_command", call, "POST", f"/api/servers/{self.sid}/rcon",
                            body={"command": "ListPlayers\nDoExit"})
        self.assertApiError(400, "error.missing_field", call, "POST", f"/api/servers/{self.sid}/rcon", body={})
        # GetChat is answered from the chat log, never stolen from the poller
        n = len(self.rcon.commands)
        r = call("POST", f"/api/servers/{self.sid}/rcon", body={"command": "GetChat"})
        self.assertTrue(r["from_chat_log"])
        self.assertEqual(len(self.rcon.commands), n)
        self.mgr.running[self.sid] = False
        self.assertApiError(409, "rcon.error.not_running", call, "POST", f"/api/servers/{self.sid}/rcon",
                            body={"command": "ListPlayers"})

    def test_rcon_error_mapping(self):
        self.mgr.clients[self.sid].password = "wrong"
        self.mgr.clients[self.sid].close()
        self.assertApiError(502, "rcon.error.auth", call, "POST", f"/api/servers/{self.sid}/rcon",
                            body={"command": "ListPlayers"})

    def test_rcon_commands(self):
        cmds = call("GET", "/api/rcon/commands", {"lang": "de"})
        self.assertGreaterEqual(len(cmds), 30)
        self.assertTrue(all("description" in c and "dangerous" in c for c in cmds))

    def test_network_routes(self):
        o = call("GET", "/api/network", {"server_id": self.sid})
        self.assertEqual(o["public_ip"], "198.51.100.4")
        self.assertEqual(o["join"]["pc"], "open 198.51.100.4:7777")
        self.assertFalse(o["firewall"]["rule_present"])
        j = call("POST", f"/api/servers/{self.sid}/firewall")["job"]
        from app.jobs import JOBS
        job = JOBS.get(j["id"])
        self.assertTrue(job.wait(10))
        self.assertEqual(job.state, "done")
        self.assertTrue(call("GET", f"/api/servers/{self.sid}/firewall")["rule_present"])
        lst = call("GET", f"/api/servers/{self.sid}/listing")
        self.assertTrue(lst["listed"])
        self.assertIn("checked_at", lst)
        self.assertEqual(call("GET", f"/api/servers/{self.sid}/join")["port"], 7777)

    def test_service_missing_503(self):
        services.network = None
        self.assertApiError(503, None, call, "GET", "/api/network")


if __name__ == "__main__":
    unittest.main(verbosity=2)
