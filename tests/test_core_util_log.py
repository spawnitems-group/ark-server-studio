import logging
import tempfile
import threading
import unittest
from pathlib import Path

import _core_helpers  # noqa: F401
from app import events, util
from app import log as applog


class UtilTest(unittest.TestCase):
    def test_atomic_write_concurrent(self):
        p = Path(tempfile.mkdtemp()) / "f.json"

        def w(i):
            util.atomic_write_json(p, {"i": i, "pad": "x" * 5000})
        ts = [threading.Thread(target=w, args=(i,)) for i in range(50)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertIn(util.read_json(p)["i"], range(50))
        self.assertEqual([x.name for x in p.parent.iterdir()], ["f.json"])  # no tmp leftovers

    def test_coercion(self):
        self.assertEqual(util.to_float(10 ** 400, 42), 42)
        self.assertEqual(util.to_int("7777.0"), 7777)
        self.assertIsNone(util.to_int(True))
        self.assertIsNone(util.to_int("7.5"))
        self.assertEqual(util.to_float("1,5"), 1.5)
        self.assertIsNone(util.to_float("nan"))
        self.assertTrue(util.to_bool("ja"))
        self.assertFalse(util.to_bool("False"))
        self.assertIsNone(util.to_bool("maybe"))

    def test_misc(self):
        self.assertEqual(util.safe_name("Mein Ärk/Server: CON"), "Mein_Ark_Server_CON")
        self.assertTrue(util.safe_name("CON").startswith("unnamed"))
        self.assertEqual(util.human_bytes(1536), "1.5 KB")
        self.assertEqual(util.human_duration(3725), "1h 2m")
        self.assertRegex(util.gen_id("s"), r"^s_[0-9a-f]{8}$")
        self.assertRegex(util.gen_password(20), r"^[A-Za-z0-9]{20}$")
        self.assertEqual(util.redact({"admin_password": "x", "a": [{"url": "u"}]}),
                         {"admin_password": "***", "a": [{"url": "***"}]})
        self.assertEqual(util.deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"b": 3}}), {"a": {"b": 3, "c": 2}})


class LogTest(unittest.TestCase):
    def test_file_ring_and_bus(self):
        d = Path(tempfile.mkdtemp())
        path = applog.setup_logging(d, console=False)
        sub = events.BUS.subscribe()
        lg = logging.getLogger("app.testmod")
        lg.info("hello-ring", extra={"server_id": "s_1"})
        lg.debug("debug-not-on-bus")
        got = None
        for _ in range(50):
            ev = sub.get(timeout=0.1)
            if ev and ev["type"] == "log" and "hello-ring" in ev["data"]["line"]:
                got = ev
                break
        sub.close()
        self.assertIsNotNone(got)
        self.assertEqual(got["server_id"], "s_1")
        self.assertEqual(got["data"]["source"], "manager")
        self.assertTrue(any("hello-ring" in r["line"] for r in applog.recent(50, server_id="s_1")))
        for h in logging.getLogger().handlers:
            h.flush()
        self.assertIn("hello-ring", path.read_text("utf-8"))
        self.assertTrue(any("hello-ring" in x for x in applog.tail_file(20)))

    def test_stdio_capture_does_not_recurse(self):
        d = Path(tempfile.mkdtemp())
        applog.setup_logging(d, console=False)
        s = applog._StreamToLogger(logging.getLogger("stdout"), logging.INFO)
        s.write("line one\nline two\n")
        s.flush()
        self.assertTrue(any("line two" in r["line"] for r in applog.recent(20)))


if __name__ == "__main__":
    unittest.main()
