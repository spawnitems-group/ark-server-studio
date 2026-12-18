"""PlayerService tests with a real fake RCON server (no network)."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import events  # noqa: E402
from app.players import PlayerActionError, PlayerService  # noqa: E402
from engine_b_fakes import FakeManager, FakeRcon, make_store  # noqa: E402

A = "0002a1b2c3d4e5f60718293a4b5c6d7e"
B = "00021111222233334444555566667777"


class PlayerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self.sids, _ = make_store(self.tmp.name)
        self.sid = self.sids[0]
        self.rcon = FakeRcon(style="ark")
        self.rcon.responses["ListPlayers"] = f"0. Alice, {A}\n "
        self.rcon.responses["GetChat"] = "Server received, But no response!! "
        self.mgr = FakeManager()
        self.mgr.add(self.sid, self.rcon, running=True)
        self.mgr.roots[self.sid] = self.tmp.name
        self.events = []
        events.BUS.listen(self._ev)
        self.svc = PlayerService(self.mgr, self.store, self.tmp.name, poll_players=10, poll_chat=3)

    def _ev(self, ev):
        if ev["server_id"] == getattr(self, "sid", None) and ev["type"] in ("players", "chat"):
            self.events.append(ev)

    def tearDown(self):
        self.svc.stop()
        self.mgr.close()
        self.rcon.close()
        self.tmp.cleanup()

    def test_partial_state_keeps_valid_records(self):
        path = self.svc._players_file(self.sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"recent": {"invalid": None}, "banned": [None, {"eos_id": A}],
                                    "pending": [42, {"action": "kick", "eos_id": A}]}), "utf8")
        snap = self.svc.snapshot(self.sid)
        self.assertEqual([x["eos_id"] for x in snap["banned"]], [A])
        self.assertEqual(snap["pending"], [])
        self.assertEqual(snap["recent"], [])

    def test_join_leave_and_persistence(self):
        t = 1000.0
        self.svc.poll_server(self.sid, now=t)                 # baseline: Alice already online, no join spam
        self.assertEqual([p["name"] for p in self.svc.online(self.sid)], ["Alice"])
        self.assertEqual(self.events[-1]["data"]["joined"], [])
        joins = []
        self.svc.on("join", lambda sid, p: joins.append(p["name"]))
        self.rcon.responses["ListPlayers"] = f"0. Alice, {A}\n1. Bob, the Builder, {B}\n "
        self.svc.poll_server(self.sid, now=t + 5)             # not due yet
        self.assertEqual(self.svc.count(self.sid), 1)
        self.svc.poll_server(self.sid, now=t + 11)
        self.assertEqual(joins, ["Bob, the Builder"])
        self.assertEqual(self.events[-1]["data"]["count"], 2)
        self.rcon.responses["ListPlayers"] = "No Players Connected "
        self.svc.poll_server(self.sid, now=t + 120)
        left = self.events[-1]["data"]["left"]
        self.assertEqual(sorted(p["name"] for p in left), ["Alice", "Bob, the Builder"])
        snap = self.svc.snapshot(self.sid)
        self.assertEqual(snap["online"], [])
        bob = [r for r in snap["recent"] if r["eos_id"] == B][0]
        self.assertEqual((bob["sessions"], bob["playtime_s"]), (1, 109))
        self.svc.stop()
        data = json.loads((Path(self.tmp.name) / "state" / f"players_{self.sid}.json").read_text())
        self.assertIn(B, data["recent"])
        svc2 = PlayerService(self.mgr, self.store, self.tmp.name)
        self.assertEqual(len(svc2.snapshot(self.sid)["recent"]), 2)

    def test_chat_polling_ring_and_file(self):
        self.rcon.responses["GetChat"] = "Alice (Ali): hello\nSERVER: restart soon\n "
        self.svc.poll_server(self.sid, now=1000.0)
        chat = self.svc.chat(self.sid)
        self.assertEqual([(c["name"], c["text"]) for c in chat], [("Alice", "hello"), ("SERVER", "restart soon")])
        self.assertEqual(sum(1 for e in self.events if e["type"] == "chat"), 2)
        svc2 = PlayerService(self.mgr, self.store, self.tmp.name)
        self.assertEqual(len(svc2.chat(self.sid)), 2)                       # reloaded from chat_<sid>.jsonl

    def test_server_stop_closes_sessions(self):
        self.svc.poll_server(self.sid, now=1000.0)
        self.mgr.running[self.sid] = False
        self.svc.poll_server(self.sid, now=1100.0)
        self.assertEqual(self.svc.count(self.sid), 0)
        self.assertEqual(self.events[-1]["data"].get("reason"), "stopped")

    def test_rcon_failure_backoff(self):
        self.mgr.clients.pop(self.sid).close()          # RCON unreachable (e.g. map still loading)
        self.svc.poll_server(self.sid, now=1000.0)
        st = self.svc._state(self.sid)
        self.assertEqual(st.errors, 1)
        self.assertGreater(st.next_players, 1010.0)
        self.assertIsNotNone(self.svc.snapshot(self.sid)["polling"]["last_error"])

    def test_actions_running(self):
        self.svc.poll_server(self.sid, now=1000.0)
        r = self.svc.action(self.sid, A, "kick")
        self.assertTrue(r["applied"])
        self.svc.action(self.sid, A, "ban")
        self.svc.action(self.sid, B, "whitelist", name="Bob")
        self.svc.action(self.sid, A, "message", text="hi\nthere")
        self.assertEqual(self.rcon.commands[-4:], [f"KickPlayer {A}", f"BanPlayer {A}",
                                                   f"AllowPlayerToJoinNoCheck {B}", f'ServerChatTo "{A}" hi there'])
        snap = self.svc.snapshot(self.sid)
        self.assertEqual([(b["eos_id"], b["name"]) for b in snap["banned"]], [(A, "Alice")])
        self.assertEqual(snap["whitelist"][0]["name"], "Bob")
        self.svc.action(self.sid, A, "unban")
        self.assertEqual(self.svc.snapshot(self.sid)["banned"], [])
        self.assertEqual(self.svc.chat(self.sid)[-1]["kind"], "server_private")

    def test_action_validation(self):
        for eos, act, kw, status in (("bad id!", "kick", {}, 400), (A, "explode", {}, 404),
                                     (A, "message", {"text": "  "}, 400), (A, "message", {"text": "x" * 600}, 400)):
            with self.assertRaises(PlayerActionError) as cm:
                self.svc.action(self.sid, eos, act, **kw)
            self.assertEqual(cm.exception.status, status)
        with self.assertRaises(KeyError):
            self.svc.action("s_nope", A, "kick")

    def test_queue_while_stopped_and_apply_on_start(self):
        self.mgr.running[self.sid] = False
        with self.assertRaises(PlayerActionError) as cm:
            self.svc.action(self.sid, A, "kick")
        self.assertEqual(cm.exception.status, 409)
        r = self.svc.action(self.sid, A, "ban", name="Alice")
        self.assertFalse(r["applied"])
        self.svc.action(self.sid, B, "whitelist")
        self.svc.action(self.sid, B, "unwhitelist")              # replaces the queued whitelist
        snap = self.svc.snapshot(self.sid)
        self.assertEqual([(p["action"], p["eos_id"]) for p in snap["pending"]], [("ban", A), ("unwhitelist", B)])
        self.assertTrue(snap["banned"][0]["pending"])
        self.mgr.running[self.sid] = True
        self.svc.poll_server(self.sid, now=2000.0)
        self.assertIn(f"BanPlayer {A}", self.rcon.commands)
        self.assertIn(f"DisallowPlayerToJoinNoCheck {B}", self.rcon.commands)
        snap = self.svc.snapshot(self.sid)
        self.assertEqual(snap["pending"], [])
        self.assertFalse(snap["banned"][0]["pending"])

    def test_ban_and_whitelist_files_merged(self):
        win = Path(self.tmp.name) / "ShooterGame" / "Binaries" / "Win64"
        win.mkdir(parents=True)
        (win / "BanList.txt").write_text(f"{B}\r\n", encoding="utf-8")
        (win / "PlayersJoinNoCheckList.txt").write_text(f"﻿{A}\n", encoding="utf-8")
        snap = self.svc.snapshot(self.sid)
        self.assertEqual([(b["eos_id"], b["source"]) for b in snap["banned"]], [(B, "file")])
        self.assertEqual(snap["whitelist"][0]["eos_id"], A)

    def test_background_thread(self):
        svc = PlayerService(self.mgr, self.store, self.tmp.name, tick=0.05)
        svc.start()
        try:
            end = time.time() + 5
            while time.time() < end and svc.count(self.sid) == 0:
                time.sleep(0.05)
            self.assertEqual(svc.count(self.sid), 1)
            self.assertIn("stopped", self.mgr.hooks)
        finally:
            svc.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
