import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env, make_sqlite_ark  # noqa: E402

from app import api_ops  # noqa: E402,F401  (registers routes)
from app import services  # noqa: E402
from app.analyzer import Analyzer  # noqa: E402
from app.backups import BackupService  # noqa: E402
from app.discord import DiscordNotifier  # noqa: E402
from app.doctor import Doctor  # noqa: E402
from app.jobs import JobRegistry  # noqa: E402
from app.logtail import LogTailService  # noqa: E402
from app.scheduler import SchedulerService  # noqa: E402
from app.watchdog import Watchdog  # noqa: E402
from app.web.router import ApiError, Request, Response, match  # noqa: E402

URL = "https://discord.com/api/" "webhooks/123456789012345678/" + "A" * 68


def call(method, path, json=None, query=None):
    fn, params, exists = match(method, path)
    if fn is None:
        raise AssertionError(f"no route {method} {path} (exists={exists})")
    return fn(Request(method=method, path=path, params=params, query=query or {}, json=json if json is not None else {}))


class ApiOpsTests(unittest.TestCase):
    def setUp(self):
        self.env = e = Env()
        self.saved = {k: getattr(services, k) for k in ("store", "manager", "backups", "scheduler", "watchdog",
                                                         "discord", "doctor", "analyzer", "logtail", "data_dir")}
        jobs = JobRegistry()
        services.store, services.manager, services.data_dir = e.store, e.manager, e.data
        services.analyzer = Analyzer()
        services.backups = BackupService(e.manager, e.store, data_dir=e.data, jobs=jobs, bus=e.bus, min_free_bytes=0)
        services.scheduler = SchedulerService(e.manager, e.store, data_dir=e.data, bus=e.bus, backups=services.backups)
        services.watchdog = Watchdog(e.manager, e.store, analyzer=services.analyzer, data_dir=e.data, bus=e.bus)
        services.discord = DiscordNotifier(e.store, bus=e.bus, transport=lambda u, b: (204, {}, b""))
        services.doctor = Doctor(e.manager, e.store, data_dir=e.data, jobs=jobs, bus=e.bus, is_windows=False)
        services.logtail = LogTailService(e.manager, e.store, bus=e.bus)
        self.sid = e.sid
        (e.paths.logs_dir / "ShooterGame.log").write_text(
            "Error querying server mods: serverUnreachable\nServerAdminPassword=secret99 x\n")

    def tearDown(self):
        services.scheduler.stop()
        for k, v in self.saved.items():
            setattr(services, k, v)
        self.env.cleanup()

    def test_backup_routes(self):
        r = call("POST", f"/api/servers/{self.sid}/backups", {"label": "manual", "note": "before wipe"})
        job = services.backups.jobs.get(r["job"]["id"])
        self.assertTrue(job.wait(20))
        lst = call("GET", f"/api/servers/{self.sid}/backups")
        bid = lst["backups"][0]["id"]
        self.assertEqual(lst["backups"][0]["note"], "before wipe")
        verify = call("POST", f"/api/backups/{bid}/verify", {})["job"]
        self.assertEqual(verify["kind"], "backup_verify")
        self.assertTrue(verify["cancellable"])
        checked = services.backups.jobs.get(verify["id"])
        self.assertTrue(checked.wait(20))
        self.assertEqual(checked.state, "done", checked.error)
        self.assertEqual(checked.result["profiles"], 1)
        dl = call("GET", f"/api/backups/{bid}/download")
        self.assertIsInstance(dl, Response)
        self.assertTrue(Path(dl.file_path).is_file())
        self.env.manager.running.add(self.sid)
        with self.assertRaises(ApiError) as cm:
            call("POST", f"/api/backups/{bid}/restore", {})
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(call("DELETE", f"/api/backups/{bid}"), {"deleted": bid})
        with self.assertRaises(ApiError) as cm:
            call("GET", f"/api/backups/{bid}/download")
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(ApiError):
            call("GET", "/api/servers/s_nope/backups")

    def test_restore_invalid_selection_and_stop_flag(self):
        job = services.backups.create(self.sid)
        self.assertTrue(job.wait(20))
        url = f"/api/backups/{job.result['id']}/restore"
        for parts in ([], "config", ["typo"], ["saves", {}]):
            with self.subTest(parts=parts), self.assertRaises(ApiError) as cm:
                call("POST", url, {"parts": parts})
            self.assertEqual(cm.exception.status, 400)
        self.env.manager.running.add(self.sid)
        with self.assertRaises(ApiError) as cm:
            call("POST", url, {"stop": "false"})
        self.assertEqual(cm.exception.status, 409)

    def test_schedule_routes(self):
        r = call("PUT", f"/api/servers/{self.sid}/schedules", {"schedules": [{"kind": "restart", "at": "05:00"}]})
        self.assertEqual(len(r["schedules"]), 1)
        self.assertEqual(len(r["next_runs"]), 1)
        self.assertEqual(call("GET", f"/api/servers/{self.sid}/schedules")["schedules"][0]["at"], "05:00")
        with self.assertRaises(ApiError) as cm:
            call("PUT", f"/api/servers/{self.sid}/schedules", {"schedules": [{"kind": "restart"}]})
        self.assertEqual(cm.exception.status, 400)
        self.assertTrue(cm.exception.params["errors"])

    def test_notification_routes(self):
        r = call("PUT", "/api/notifications", {"discord": [{"name": "Main", "url": URL}]})
        hid = r["discord"][0]["id"]
        self.assertNotIn("AAAA", str(r))
        self.assertTrue(call("POST", "/api/notifications/test", {"webhook_id": hid})["ok"])
        self.assertIn("AAAA", str(call("GET", "/api/notifications", query={"reveal": "1"})))

    def test_logs_redacted(self):
        r = call("GET", f"/api/servers/{self.sid}/logs", query={"source": "game", "tail": "10"})
        self.assertEqual(r["count"], 2)
        self.assertNotIn("secret99", str(r))
        call("GET", f"/api/servers/{self.sid}/logs", query={"source": "manager"})
        call("GET", f"/api/servers/{self.sid}/logs", query={"source": "stdout"})
        with self.assertRaises(ApiError):
            call("GET", f"/api/servers/{self.sid}/logs", query={"source": "x"})

    def test_doctor_diagnose_watchdog(self):
        r = call("POST", f"/api/servers/{self.sid}/doctor", {"only": ["passwords", "session_name"]})
        self.assertTrue(services.doctor.jobs.get(r["job"]["id"]).wait(10))
        self.assertEqual(len(call("GET", f"/api/servers/{self.sid}/doctor/last")["checks"]), 2)
        fx = call("POST", "/api/doctor/fix", {"server_id": self.sid, "action": "set_nobattleye"})
        self.assertTrue(fx["ok"])
        with self.assertRaises(ApiError):
            call("POST", "/api/doctor/fix", {"server_id": self.sid})
        d = call("GET", f"/api/servers/{self.sid}/diagnose", query={"lang": "de"})
        self.assertEqual(d["findings"][0]["id"], "mods_curseforge_unreachable")
        self.assertEqual(d["findings"][0]["auto_fix"], "install_amazon_certs")
        ex = call("POST", "/api/diagnose/explain", {"text": "foo", "exit_code": "-1073741795"})
        self.assertEqual(ex["exit"]["hex"], "0xC000001D")
        self.assertIn("restarts_in_window", call("GET", f"/api/servers/{self.sid}/watchdog"))
        self.assertFalse(call("POST", f"/api/servers/{self.sid}/watchdog/reset", {})["suspended"])
        self.assertEqual(call("GET", f"/api/servers/{self.sid}/crashes"), {"reports": []})
        self.assertIn("history", call("GET", f"/api/servers/{self.sid}/metrics"))
        with self.assertRaises(ApiError) as cm:                    # no mods -> 409
            call("POST", f"/api/servers/{self.sid}/mod-bisect", {})
        self.assertEqual(cm.exception.status, 409)

    def test_service_missing_is_503(self):
        services.backups = None
        with self.assertRaises(ApiError) as cm:
            call("GET", f"/api/servers/{self.sid}/backups")
        self.assertEqual(cm.exception.status, 503)


if __name__ == "__main__":
    unittest.main()
