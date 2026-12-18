import unittest
from unittest.mock import Mock, patch
from app import doctor, router_check
from test_ops_analyzer_doctor import DoctorEnv


class GuardTests(DoctorEnv):
    def test_game_password_response_is_narrow(self):
        from app import api_servers
        with patch.object(api_servers, "_store") as store:
            store.return_value.server.return_value = {"server_password": "game", "admin_password": "admin"}
            result = api_servers.game_password(Mock(params={"sid": self.sid}))
            self.assertEqual(result, {"server_password": "game"})
            store.return_value.server.assert_called_once_with(self.sid)

    @patch("app.rcon_guard.guard")
    def test_confirm_and_verify(self, guard):
        self.doc.is_windows = True
        self.doc._svc = Mock(return_value=Mock(sim=False))
        ctx = doctor.Ctx(self.doc, self.sid)
        guard.return_value = "missing"
        fix = self.doc._c_rcon_guard(ctx)["fix"]
        self.assertFalse(fix["safe"])
        self.assertTrue(fix["confirm"])
        guard.reset_mock()
        self.assertFalse(self.doc.fix(self.sid, "protect_rcon", False, fix["params"])["ok"])
        self.assertFalse(self.doc.fix(self.sid, "protect_rcon", True, {"port": 1})["ok"])
        guard.assert_not_called()
        self.assertFalse(self.doc.fix(self.sid, "protect_rcon", True, fix["params"])["ok"])
        guard.return_value = "protected"
        self.assertTrue(self.doc.fix(self.sid, "protect_rcon", True, fix["params"])["ok"])
        self.assertEqual(self.doc._c_rcon_guard(ctx)["status"], "ok")

    def test_listing_unavailable_vs_missing(self):
        net = Mock()
        self.doc._svc = Mock(return_value=net)
        c = Mock(running=True, online=True, rt={"online_at": 1}, srv={"ports": {"game": 7777}})
        net.listing.return_value = {"listed": None}
        self.assertEqual(self.doc._c_listing(c)["detail_key"], "doctor.listing.unverified")
        net.listing.return_value = {"listed": False, "public_ip": "203.0.113.1"}
        self.assertEqual(self.doc._c_listing(c)["detail_key"], "doctor.listing.search_open")
        c.srv["server_password"] = "test-only"
        result = self.doc._c_listing(c)
        self.assertEqual(result["status"], "warn")
        self.assertEqual(result["detail_key"], "doctor.listing.search_locked")
        self.assertNotIn("test-only", str(result))
        net.listing.return_value = {"listed": True}
        self.assertEqual(self.doc._c_listing(c)["status"], "ok")


class RouterTests(unittest.TestCase):
    @patch("app.router_check.route", return_value=("192.168.1.2", "192.168.1.1"))
    @patch("app.router_check.query")
    def test_gateway(self, query, route):
        mapped = {"NewInternalClient": "192.168.1.2", "NewInternalPort": "7777", "NewEnabled": "1"}
        for wan, result, state in [("", mapped, "no_wan"), ("203.0.113.1", mapped, "mapped"),
                                   ("", {"errorCode": "714"}, "missing"), ("", {"errorCode": "403"}, "unknown"),
                                   ("", dict(mapped, NewInternalPort="7778"), "mismatch"),
                                   ("", dict(mapped, NewEnabled="0"), "mismatch")]:
            query.side_effect = [{"NewExternalIPAddress": wan}, result]
            self.assertEqual(router_check.inspect_port(7777)[0], state)
        query.side_effect = TimeoutError
        self.assertEqual(router_check.inspect_port(7777)[0], "unknown")
