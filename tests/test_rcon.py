"""Tests for app/rcon.py (ported from audit/test_ref.py + v2 additions). No network."""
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

from app import rcon as R  # noqa: E402
from engine_b_fakes import FakeRcon  # noqa: E402


class RconTests(unittest.TestCase):
    def setUp(self):
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()

    def srv(self, **kw):
        s = FakeRcon(**kw)
        self.servers.append(s)
        return s

    def client(self, s, **kw):
        kw.setdefault("timeout", 3)
        kw.setdefault("quiet_window", 0.15)
        return R.RconClient("127.0.0.1", s.port, "secret", **kw)

    def test_styles_basic_and_big(self):
        big = None
        for style in ("ark", "srcds", "ark_exec0", "ark_close0"):
            with self.subTest(style=style):
                s = self.srv(style=style)
                with self.client(s) as rc:
                    self.assertEqual(rc.command("SaveWorld").strip(), "World Saved")
                    out = rc.command("Big")
                    big = big or s.responses["Big"]
                    self.assertEqual(out, big, style)
                    self.assertGreater(len(out.encode()), 4096)
                    self.assertTrue(R.is_no_response(rc.command("DestroyWildDinos")))
                    self.assertEqual(rc.command("Echo hällo wörld"), "hällo wörld")

    def test_connection_reused(self):
        s = self.srv(style="ark")
        with self.client(s) as rc:
            for i in range(20):
                self.assertEqual(rc.command(f"Echo {i}"), str(i))
        self.assertEqual(s.connections, 1)

    def test_srcds_sentinel_learned_and_no_leak(self):
        s = self.srv(style="srcds")
        with self.client(s) as rc:
            for i in range(10):
                self.assertEqual(rc.command(f"Echo n{i}"), f"n{i}")
            self.assertTrue(rc._sentinel_echo_seen)

    def test_exec0_sentinel_reply_does_not_leak(self):
        s = self.srv(style="ark_exec0")
        with self.client(s) as rc:
            outs = [rc.command(f"Echo v{i}") for i in range(10)]
        self.assertEqual(outs, [f"v{i}" for i in range(10)])

    def test_wrong_password(self):
        for style in ("ark", "srcds"):
            s = self.srv(style=style)
            rc = R.RconClient("127.0.0.1", s.port, "nope", timeout=2)
            with self.assertRaises(R.RconAuthError):
                rc.command("ListPlayers")
            self.assertFalse(rc.connected)

    def test_connection_refused(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        rc = R.RconClient("127.0.0.1", port, "x", connect_timeout=1)
        with self.assertRaises(R.RconConnectionError):
            rc.command("ListPlayers")
        self.assertIsNone(rc.try_command("ListPlayers"))

    def test_reconnect_after_idle_close(self):
        s = self.srv(style="ark", idle_close=0.3)
        rc = self.client(s)
        self.assertEqual(rc.command("Echo a"), "a")
        time.sleep(0.6)                       # server drops idle connection
        self.assertEqual(rc.command("Echo b"), "b")
        self.assertEqual(s.connections, 2)
        self.assertEqual(s.commands.count("Echo b"), 1)   # not executed twice
        rc.close()

    def test_timeout(self):
        s = self.srv(style="ark", delay=1.5)
        rc = self.client(s, timeout=0.5)
        with self.assertRaises(R.RconTimeout):
            rc.command("SaveWorld")
        self.assertFalse(rc.connected)
        # per-command timeout override works
        self.assertEqual(rc.command("SaveWorld", timeout=5).strip(), "World Saved")
        rc.close()

    def test_thread_safety(self):
        s = self.srv(style="srcds")
        rc = self.client(s)
        errors, results = [], {}

        def worker(n):
            try:
                for j in range(15):
                    k = f"t{n}-{j}"
                    results[k] = rc.command("Echo " + k)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        ts = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        rc.close()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 90)
        self.assertTrue(all(k == v for k, v in results.items()))

    def test_list_players(self):
        s = self.srv(style="ark")
        with self.client(s) as rc:
            ps = rc.list_players()
            self.assertEqual([p.name for p in ps], ["Alice", "Bob, the Builder", "Zoë 🦖"])
            self.assertEqual(ps[1].player_id, "00021111222233334444555566667777")
            self.assertTrue(all(p.id_kind == "eos" for p in ps))
            self.assertEqual(R.parse_list_players(rc.command("ListPlayersEmpty")), [])

    def test_parsers_and_validation(self):
        self.assertEqual(R.parse_list_players("0. Old, 76561198000000001\n")[0].id_kind, "steam")
        self.assertEqual(R.parse_list_players(""), [])
        self.assertEqual(R.parse_list_players("garbage line\n"), [])
        self.assertTrue(R.is_no_response("Server received, But no response!! \n "))
        self.assertFalse(R.is_no_response("World Saved"))
        self.assertEqual(R.quote_arg('a"b\nc'), "\"a'b c\"")
        rc = R.RconClient("127.0.0.1", 1, "x")
        with self.assertRaises(ValueError):
            rc.command("Broadcast a\nDoExit")
        with self.assertRaises(ValueError):
            rc.kick("abc; DoExit")


class RconV2Tests(unittest.TestCase):
    def test_parse_chat(self):
        lines = R.parse_chat("Bob (Bobby): hi: there\nSERVER: Restart in 5\nAlice joined this ARK!\n"
                             "AdminCmd: SaveWorld (PlayerName: x)\nServer received, But no response!! \n ")
        self.assertEqual([(c.name, c.kind) for c in lines],
                         [("Bob", "chat"), ("SERVER", "server"), ("", "system"), ("", "system")])
        self.assertEqual(lines[0].text, "hi: there")
        self.assertEqual(lines[0].character, "Bobby")
        self.assertEqual(R.parse_chat("Server received, But no response!! "), [])
        self.assertEqual(R.parse_chat(None), [])
        c = R.parse_chat("Bob, the (x) Builder (Char): yo")[0]
        self.assertEqual((c.name, c.character, c.text), ("Bob, the (x) Builder", "Char", "yo"))

    def test_catalog_and_danger(self):
        self.assertGreaterEqual(len(R.COMMAND_CATALOG), 30)
        names = [c["command"] for c in R.COMMAND_CATALOG]
        self.assertEqual(len(names), len(set(names)))
        for c in R.COMMAND_CATALOG:
            self.assertTrue(c["desc"]["de"] and c["desc"]["en"], c["command"])
        self.assertTrue(R.is_dangerous("DoExit"))
        self.assertTrue(R.is_dangerous("cheat destroywilddinos"))
        self.assertFalse(R.is_dangerous("ListPlayers"))
        self.assertEqual(R.command_info("admincheat SaveWorld")["command"], "SaveWorld")
        self.assertIsNone(R.command_info("Nope"))

    def test_helpers_and_id_check(self):
        self.assertEqual(R.check_player_id(" 0002a1b2c3d4e5f60718293a4b5c6d7e "), "0002a1b2c3d4e5f60718293a4b5c6d7e")
        for bad in ("", "abc", "x" * 70, "0002a1b2; DoExit"):
            with self.assertRaises(ValueError):
                R.check_player_id(bad)
        s = FakeRcon(style="ark")
        try:
            with R.RconClient("127.0.0.1", s.port, "secret", timeout=3, quiet_window=0.1) as rc:
                rc.server_chat_to("0002a1b2c3d4e5f60718293a4b5c6d7e", "hi\nDoExit")
                rc.allow_join("0002a1b2c3d4e5f60718293a4b5c6d7e")
                rc.disallow_join("0002a1b2c3d4e5f60718293a4b5c6d7e")
                rc.server_chat_to_player('Bob "B"', "yo")
            self.assertEqual(s.commands, ['ServerChatTo "0002a1b2c3d4e5f60718293a4b5c6d7e" hi DoExit',
                                          "AllowPlayerToJoinNoCheck 0002a1b2c3d4e5f60718293a4b5c6d7e",
                                          "DisallowPlayerToJoinNoCheck 0002a1b2c3d4e5f60718293a4b5c6d7e",
                                          "ServerChatToPlayer \"Bob 'B'\" yo"])
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
