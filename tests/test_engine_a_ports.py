"""ENGINE-A: port allocator + conflict detection."""
import os
import socket
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ports  # noqa: E402


def s(sid, g, r):
    return {"id": sid, "ports": {"game": g, "rcon": r}}


class Ports(unittest.TestCase):
    def test_parse_excluded_ranges(self):
        text = """
Protocol udp Port Exclusion Ranges

Start Port    End Port
----------    --------
     50000       50059     *
      7780        7780
* - Administered port exclusions.
"""
        self.assertEqual(ports.parse_excluded_ranges(text), [(50000, 50059), (7780, 7780)])
        self.assertEqual(ports.in_ranges(50010, [(50000, 50059)]), (50000, 50059))

    def test_suggest_skips_configured_ports_step_two(self):
        got = ports.suggest([s("a", 7777, 27020), s("b", 7779, 27021)], check_bind=False)
        self.assertEqual(got, {"game": 7781, "rcon": 27022})
        # game+1 of an existing server is reserved as well
        got = ports.suggest([s("a", 7778, 27020)], check_bind=False)
        self.assertEqual(got["game"], 7781)   # 7777 would collide with 7778, 7779 is taken

    def test_suggest_keeps_preferred_when_free(self):
        got = ports.suggest([s("a", 7777, 27020)], check_bind=False, prefer={"game": 7801, "rcon": 27050})
        self.assertEqual(got, {"game": 7801, "rcon": 27050})

    def test_excluded_and_bound_ports_are_skipped(self):
        orig = ports.excluded_ranges
        ports.excluded_ranges = lambda proto="udp", force=False: [(7777, 7780)] if proto == "udp" else []
        try:
            self.assertEqual(ports.suggest([], check_bind=False)["game"], 7781)
            p = ports.port_problem(7778, "udp", {}, ports.excluded_ranges("udp"), check_bind=False)
            self.assertEqual(p["key"], "error.port_reserved_windows")
        finally:
            ports.excluded_ranges = orig
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.bind(("0.0.0.0", 0))
        busy = u.getsockname()[1]
        try:
            self.assertFalse(ports.bind_free(busy, "udp"))
            prob = ports.port_problem(busy, "udp", {}, [], check_bind=True, allow_dynamic=True)
            self.assertEqual(prob["key"], "error.port_in_use")
        finally:
            u.close()

    def test_check_server_ports(self):
        servers = [s("a", 7777, 27020), s("b", 7777, 27021)]
        probs = ports.check_server_ports(servers[1], servers, check_bind=False)
        self.assertEqual(probs[0]["key"], "error.port_taken_by_server")
        self.assertEqual(probs[0]["params"]["server_id"], "a")
        probs = ports.check_server_ports(s("c", 7790, 7791), [], check_bind=False)
        self.assertTrue(any(p["key"] == "error.port_rcon_equals_game" for p in probs))
        from unittest.mock import patch
        # Hosts can reserve UDP 50000. Exercise each outcome independently.
        with patch.object(ports, "excluded_ranges", return_value=[]):
            probs = ports.check_server_ports(s("d", 50000, 27030), [], check_bind=False)
        self.assertEqual([p["level"] for p in probs], ["warn"])
        with patch.object(ports, "excluded_ranges", return_value=[(50000, 50010)]):
            blocked = ports.check_server_ports(s("d", 50000, 27030), [], check_bind=False)
        self.assertEqual([p["level"] for p in blocked], ["error", "warn"])
        self.assertEqual(ports.port_problem(80, "udp", {}, [])["key"], "error.port_out_of_range")
        self.assertEqual(ports.port_problem("7777", "udp", {}, [])["key"], "error.port_invalid")


if __name__ == "__main__":
    unittest.main()
