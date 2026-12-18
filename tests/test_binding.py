import unittest
from unittest.mock import patch
from app.binding import inspect_binding
from app.manager import Manager, JobFailed
from test_ops_analyzer_doctor import DoctorEnv


@patch("app.binding.active_addresses", return_value={"192.168.1.2"})
class BindingTests(DoctorEnv):
    def test_modes(self, active):
        for arg, status in [("", "auto"), ("0.0.0.0", "auto"), ("127.0.0.1", "limited"),
                            ("192.168.1.2", "ok"), ("192.168.1.3", "stale"), ("999.2.3.4", "invalid"),
                            ("192.168.1.2 -multihome=1.2.3.4", "duplicate")]:
            extra = "-MULTIHOME=" + arg if arg else ""
            self.assertEqual(inspect_binding(extra)[0], status)
            if status in ("stale", "invalid", "duplicate"):
                with self.assertRaises(JobFailed):
                    Manager._check_binding({"extra_args": extra}, False)
                Manager._check_binding({"extra_args": extra}, True)
        active.return_value = None
        self.assertEqual(inspect_binding("-multihome=192.168.1.3"), ("unknown", "192.168.1.3", None))

    def test_repair(self, active):
        from app.doctor import Ctx
        original = '-foo="x y" -MultiHome="192.168.1.3" -log'
        self.doc._update_server_cfg(self.sid, lambda s: s.update(extra_args=original))
        fix = self.doc._c_binding(Ctx(self.doc, self.sid))["fix"]
        self.assertFalse(fix["safe"])
        self.assertTrue(fix["confirm"])

        def repair(confirm):
            return self.doc.fix(self.sid, fix["action"], confirm, fix["params"])["ok"]

        self.assertFalse(repair(False))
        active.return_value.add("192.168.1.3")
        self.assertFalse(repair(True))
        self.assertEqual(self.env.store.server(self.sid)["extra_args"], original)
        active.return_value.remove("192.168.1.3")
        self.assertTrue(repair(True))
        self.assertEqual(self.env.store.server(self.sid)["extra_args"], '-foo="x y"  -log')
        self.assertFalse(repair(True))
