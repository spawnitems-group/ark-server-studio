import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env  # noqa: E402

from app import discord as D  # noqa: E402
from app import logtail as L  # noqa: E402
from app import opsutil as U  # noqa: E402
from app.config_store import find  # noqa: E402

URL = "https://discord.com/api/" "webhooks/123456789012345678/" + "A" * 68
URL2 = "https://discord.com/api/" "webhooks/223456789012345678/" + "B" * 68


class Transport:
    def __init__(self, status=204):
        self.calls = []
        self.status = status

    def __call__(self, url, body):
        self.calls.append((url, json.loads(body)))
        return self.status, {}, b""


class DiscordServiceTests(unittest.TestCase):
    def setUp(self):
        self.env = Env(with_save=False)
        self.tr = Transport()
        self.n = D.DiscordNotifier(self.env.store, bus=self.env.bus, transport=self.tr, sleep=lambda s: None)
        self.n.start()
        self.n.replace({"discord": [{"id": "w_a", "name": "Main", "url": URL, "events": ["crash", "start", "stop",
                                     "player_join", "update", "countdown", "backup_failed"]}]})

    def tearDown(self):
        self.n.stop()
        self.env.cleanup()

    def sent(self):
        for _u, c in self.n._clients.values():
            c.flush(3)
        return [c[1]["embeds"][0] for c in self.tr.calls]

    def test_masking_and_keep_secret_on_put(self):
        v = self.n.view()
        self.assertNotIn("AAAA", json.dumps(v))
        self.assertTrue(v["discord"][0]["url_set"])
        self.n.replace({"discord": [{**v["discord"][0]}]})          # masked url sent back -> kept
        self.assertEqual(self.env.store.get()["notifications"]["discord"][0]["url"], URL)
        self.assertIn("AAAA", json.dumps(self.n.view(reveal=True)))
        with self.assertRaises(U.OpsError):
            self.n.replace({"discord": [{"id": "w_b", "url": "https://evil.example/x"}]})

    def test_runtime_transitions(self):
        sid = self.env.sid
        self.env.bus.publish("runtime", {"id": sid, "state": "stopped"}, sid)          # baseline
        self.env.bus.publish("runtime", {"id": sid, "state": "starting"}, sid)
        self.env.bus.publish("runtime", {"id": sid, "state": "running", "online_at": 1.0, "players": 0}, sid)
        self.env.bus.publish("runtime", {"id": sid, "state": "running", "online_at": 1.0,
                                         "countdown": {"action": "restart", "ends_at": time.time() + 600,
                                                       "reason": "schedule"}}, sid)
        self.env.bus.publish("runtime", {"id": sid, "state": "stopped"}, sid)
        titles = [e["title"] for e in self.sent()]
        self.assertEqual(titles, ["Server startet", "Server ist online", "Neustart geplant", "Server gestoppt"])
        self.assertEqual(self.sent()[0]["footer"]["text"], D.FOOTER)
        self.assertEqual(self.sent()[0]["author"]["name"], "Test ARK")

    def test_watchdog_players_jobs_and_filters(self):
        sid = self.env.sid
        self.env.bus.publish("watchdog", {"event": "crash", "exit_hex": "0xC0000005",
                                          "log_tail": ["ServerAdminPassword=x"]}, sid)
        self.env.bus.publish("players", {"players": [1, 2], "joined": [{"name": "@everyone"}], "left": [{"name": "Bob"}]}, sid)
        self.env.bus.publish("job", {"kind": "backup", "state": "failed", "error": "disk"}, sid)
        self.env.bus.publish("job", {"kind": "backup", "state": "done", "result": {"size": 1}}, sid)   # not enabled
        self.env.bus.publish("job", {"kind": "autopilot", "state": "done", "result": {"buildid": "123"}}, sid)
        titles = [e["title"] for e in self.sent()]
        self.assertEqual(titles[0], "Server abgestuerzt")
        self.assertIn("Spieler beigetreten: @\u200beveryone", titles[1])
        self.assertEqual(titles[2:], ["Backup fehlgeschlagen", "Update installiert"])
        # server filter
        def fn(c):
            c["notifications"]["discord"][0]["servers"] = ["s_other"]   # a different server only
        self.env.store.update(fn)
        self.tr.calls.clear()
        self.env.bus.publish("watchdog", {"event": "crash"}, sid)
        self.assertEqual(self.sent(), [])

    def test_english_and_multi_join(self):
        def fn(c):
            c["app"]["lang"] = "en"
        self.env.store.update(fn)
        self.env.bus.publish("players", {"joined": ["A", "B", "C"]}, self.env.sid)
        e = self.sent()[0]
        self.assertEqual(e["title"], "3 players joined")
        self.assertIn("A, B, C", e["description"])

    def test_test_button(self):
        self.assertTrue(self.n.test("w_a")["ok"])
        self.tr.status = 404
        r = self.n.test("w_a")
        self.assertEqual(r["key"], D.K_TEST_GONE)
        self.assertEqual(self.n.test(url="nope")["key"], D.K_TEST_INVALID)
        with self.assertRaises(U.OpsError):
            self.n.test("missing")


class LogTailTests(unittest.TestCase):
    def setUp(self):
        self.env = Env(with_save=False)
        self.lt = L.LogTailService(self.env.manager, self.env.store, bus=self.env.bus)
        self.log = self.env.paths.logs_dir / "ShooterGame.log"
        self.log.write_text("old line from previous run\n")
        self.seen = []
        self.lt.add_listener(lambda sid, ln, parsed: self.seen.append((ln, parsed)))

    def tearDown(self):
        self.env.cleanup()

    def lines(self):
        return [e["data"]["line"] for e in self.env.types("log")]

    def test_same_size_rewrite_and_append(self):
        self.log.write_bytes(b"a" * 70 + b"\n")
        tail = L._Tail(self.log)
        self.log.write_bytes(b"b" * 70 + b"\n")
        self.assertEqual(tail.poll(), ["b" * 70])
        with self.log.open("ab") as f:
            f.write(b"more\n")
        self.assertEqual(tail.poll(), ["more"])
        self.assertEqual(tail.poll(), [])

    def test_incremental_partial_rotation_truncation(self):
        self.lt.watch(self.env.sid, from_end=True)
        with open(self.log, "a") as f:
            f.write("[2026.12.15-03.00.00:000][  0]a line\npartial")
        self.lt.poll()
        self.assertEqual(self.lines(), ["[2026.12.15-03.00.00:000][  0]a line"])
        with open(self.log, "a") as f:
            f.write(" done\n")
        self.lt.poll()
        self.assertEqual(self.lines()[-1], "partial done")
        self.log.write_text("new\n")                         # truncated / rotated -> from start
        self.lt.poll()
        self.assertEqual(self.lines()[-1], "new")
        self.log.unlink()
        self.log.write_bytes("\ufeffrotated é\n".encode("utf-16-le").replace(b"", b"")[:0] + b"\xff\xfe" +
                             "rotated \u00e9\nServerAdminPassword=geheim\n".encode("utf-16-le"))
        self.lt.poll()
        self.assertIn("rotated é", self.lines())
        self.assertIn("ServerAdminPassword=***", self.lines())

    def test_parse_events_and_levels(self):
        self.lt.watch(self.env.sid, from_end=True)
        with open(self.log, "a", encoding="utf-8") as f:
            f.write("[2026.12.15-03.00.00:000][  0]Server has completed startup and is now advertising for join.\n"
                    "Bob [UniqueNetId:0002abc Platform:None] joined this ARK!\n"
                    "Alice (Rex Tamer): hello\n"
                    "LogTemp: Error: something failed\n"
                    "\xff broken \udc80?\n".encode("utf-8", "surrogateescape").decode("utf-8", "replace"))
        self.lt.poll()
        kinds = [e["data"]["kind"] for e in self.env.types("game_event")]
        self.assertEqual(kinds, ["ready", "join", "chat"])
        self.assertEqual(self.env.types("game_event")[1]["data"]["name"], "Bob")
        levels = [e["data"]["level"] for e in self.env.types("log")]
        self.assertIn("error", levels)
        self.assertEqual(len(self.seen), 5)
        self.assertEqual(len(self.lt.tail(self.env.sid, 3)), 3)

    def test_flood_is_capped(self):
        self.lt.watch(self.env.sid, from_end=True)
        with open(self.log, "a") as f:
            f.write("".join(f"line {i}\n" for i in range(1000)))
        self.lt.poll()
        logs = self.env.types("log")
        self.assertEqual(len(logs), L.MAX_LINES_PER_POLL + 1)
        self.assertEqual(logs[-1]["data"]["key"], "logtail.truncated")

    def test_hooks_watch_and_unwatch(self):
        self.lt.start()
        try:
            self.env.manager.running.add(self.env.sid)
            self.env.manager.fire("started", self.env.sid, {"pid": 1})
            self.assertIn(self.env.sid, self.lt.watching())
            self.env.manager.fire("stopped", self.env.sid, {})
            self.assertNotIn(self.env.sid, self.lt.watching())
        finally:
            self.lt.stop()


if __name__ == "__main__":
    unittest.main()
