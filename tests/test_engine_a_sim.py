"""ENGINE-A end-to-end in simulation mode: fake SteamCMD install → fake ASA start → online → RCON → graceful stop →
crash detection → adoption after a manager restart → safe mode → patch-day autopilot, build guard, steam failure
→ cluster start/stop → countdown cancel → port conflict → HTTP handlers."""
import json
import os
import secrets
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.update(FAKE_ASA_STARTUP_S="1.2", FAKE_STEAMCMD_SECONDS="0.4", FAKE_ASA_EXIT_DELAY="0.4",
                  FAKE_ASA_PLAYER_TICK="0.3", FAKE_ASA_SAVE_S="0.1")

from app import ports, services  # noqa: E402
from app.config_store import ConfigStore  # noqa: E402
from app.jobs import JOBS  # noqa: E402
from app.manager import Manager, ManagerError  # noqa: E402


def wait_for(pred, timeout=30.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


class SimFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = {k: getattr(services, k) for k in ("catalog", "backups", "watchdog", "scheduler", "mods",
                                                        "manager", "store")}
        for k in ("catalog", "backups", "watchdog", "scheduler", "mods"):
            setattr(services, k, None)
        cls.d = Path(tempfile.mkdtemp(prefix="asm-ea-"))
        cls.store = ConfigStore(cls.d / "config.json")
        from unittest.mock import Mock
        services.backups = Mock(spec=["create_sync"])
        cls.m = Manager(cls.store, sim=True, data_dir=cls.d)
        cls.hooks = []
        for ev in ("started", "stopped", "crashed", "ready", "updated", "update_failed"):
            cls.m.on(ev, lambda sid, info, ev=ev: cls.hooks.append((ev, sid, info)))
        cls.m.start_background()
        services.manager, services.store = cls.m, cls.store
        out = cls.m.first_run_setup("Sim Island", "TheIsland_WP")
        cls.sid = out["server"]["id"]
        cls.iid = out["install"]["id"]
        cls.install_job = JOBS.get(out["job"]["id"])
        cls.install_job.wait(60)
        cls.assign_test_ports(cls.sid)

    @classmethod
    def assign_test_ports(cls, sid):
        # Windows and WSL can forward each other's localhost ports. Keep this
        # multi-restart fixture off the default game and RCON ports throughout.
        for _ in range(50):
            preferred = {"game": 12001 + 2 * secrets.randbelow(4000), "rcon": 31000 + secrets.randbelow(12000)}
            if ports.suggest(cls.store.servers(), exclude_sid=sid, prefer=preferred) == preferred:
                cls.m.update_server(sid, {"ports": preferred})
                return
        raise RuntimeError("no isolated ports available for simulation")

    @classmethod
    def tearDownClass(cls):
        for s in cls.store.servers():
            rt = cls.m._runtimes.get(s["id"])
            if rt and rt.pid:
                rt.kill("test-cleanup")
        cls.m.shutdown()
        for k, v in cls._saved.items():
            setattr(services, k, v)

    # -------------------------------------------------------------- helpers
    def start_online(self, sid=None, **kw):
        sid = sid or self.sid
        j = self.m.start(sid, **kw)
        self.assertTrue(j.wait(30))
        self.assertEqual(j.state, "done", j.error)
        self.assertTrue(wait_for(lambda: self.m.runtime(sid)["phase"] == "online", 30), self.m.runtime(sid))
        return j

    def stop(self, sid=None):
        j = self.m.stop(sid or self.sid)
        self.assertTrue(j.wait(60))
        self.assertEqual(j.state, "done", j.error)
        return j

    def hook(self, ev, sid=None):
        return [i for e, s, i in self.hooks if e == ev and (sid is None or s == sid)]

    # -------------------------------------------------------------- tests (ordered by name)
    def test_01_install(self):
        j = self.install_job
        self.assertEqual(j.state, "done", j.error)
        self.assertEqual(j.result["new_buildid"], "27369476")
        self.assertTrue(j.result["build_check"]["ok"])
        rt = self.m.runtime(self.sid)
        self.assertEqual(rt["state"], "stopped")
        self.assertEqual(rt["buildid"], "27369476")
        self.assertTrue(self.m.paths(self.sid).exe.exists())
        self.assertEqual(self.store.install(self.iid)["buildid"], "27369476")

    def test_01b_older_directory_build_does_not_trigger_repair(self):
        from unittest.mock import patch
        with patch.object(self.m, "_latest_build", return_value=27369475):
            self.assertFalse(self.m.update_check(self.iid, force=True)["update_available"])
            job = self.m.update(self.iid, validate=True)
            self.assertTrue(job.wait(60))
            self.assertEqual(job.state, "done", job.error)
            check = job.result["installs"][self.iid]["build_check"]
            self.assertTrue(check["ok"])
            self.assertFalse(check["repaired"])

    def test_02_start_online_rcon_stop(self):
        j = self.start_online()
        self.assertEqual(self.m._rt(self.sid).rcon_client().multi_packet, "quiet")
        self.assertIn("-port=", j.result["cmdline"])
        self.assertNotIn(self.store.install(self.iid)["admin_password"], j.result["cmdline"])
        rt = self.m.runtime(self.sid)
        self.assertEqual(rt["state"], "running")
        self.assertIsNotNone(rt["pid"])
        self.assertTrue(self.hook("started", self.sid))
        self.assertTrue(wait_for(lambda: self.hook("ready", self.sid), 5))
        self.assertTrue(wait_for(lambda: "No Players" not in self.m.rcon(self.sid, "ListPlayers"), 10))
        self.assertTrue(self.m.save_world(self.sid))
        self.m.broadcast(self.sid, "Hallo\nWelt")
        ark = self.m.paths(self.sid).save_dir / "TheIsland_WP.ark"
        self.assertTrue(ark.exists())
        j = self.stop()
        self.assertTrue(j.result["saved"])
        self.assertFalse(j.result["forced"])
        self.assertEqual(self.m.runtime(self.sid)["state"], "stopped")
        info = self.hook("stopped", self.sid)[-1]
        self.assertEqual(info["reason"], "user")
        self.assertFalse(info["forced"] if "forced" in info else False)

    def test_02b_pending_ini_applied_on_direct_restart(self):
        from app.catalog import SettingsCatalog
        cat = SettingsCatalog(Path(__file__).resolve().parents[1] / "data", self.d / "qa_settings")
        previous = services.catalog
        services.catalog = cat
        key = "GameUserSettings.ini|ServerSettings|ShowFloatingDamageText"
        def set_value(config):
            next(i for i in config["installs"] if i["id"] == self.iid)["settings"][key] = True
        try:
            self.start_online()
            self.store.update(set_value)
            self.assertTrue(cat.server_running(self.sid))
            self.assertIn("warn.ini_deferred_running", self.m.apply_config(self.sid))
            j = self.m.restart(self.sid, countdown_min=0)
            self.assertTrue(j.wait(60))
            self.assertEqual(j.state, "done", j.error)
            self.assertTrue(wait_for(lambda: self.m.runtime(self.sid)["phase"] == "online"))
            gus = next(Path(self.store.install(self.iid)["path"]).rglob("GameUserSettings.ini"))
            self.assertIn(b"ShowFloatingDamageText=True", gus.read_bytes())
        finally:
            services.catalog = previous
            if self.m.is_running(self.sid):
                self.stop()

    def test_03_crash_detection(self):
        os.environ["FAKE_ASA_CRASH_AFTER"] = "5"
        try:
            self.start_online()
        finally:
            del os.environ["FAKE_ASA_CRASH_AFTER"]
        self.assertTrue(wait_for(lambda: self.m.runtime(self.sid)["state"] == "crashed", 15))
        rt = self.m.runtime(self.sid)
        self.assertEqual(rt["last_crash"]["exit_code"], -1073741819 if os.name == "nt" else 5)
        self.assertTrue(self.hook("crashed", self.sid))
        crash_dir = self.m.paths(self.sid).crash_dir
        self.assertTrue(any(crash_dir.iterdir()))

    def test_04_adoption_after_manager_restart(self):
        self.start_online()
        pid = self.m.runtime(self.sid)["pid"]
        self.m.shutdown()                                                   # never stops game servers
        m2 = Manager(self.store, sim=True, data_dir=self.d)
        m2.start_background()
        try:
            rt = m2.runtime(self.sid)
            self.assertEqual(rt["pid"], pid)
            self.assertEqual(rt["state"], "running")
            self.assertIn("ListPlayers".lower(), "listplayers")
            self.assertIsInstance(m2.rcon(self.sid, "ListPlayers"), str)
            # adoption without persisted state: scan by exe/root + -port=
            m2.shutdown()
            (self.d / "state" / "runtime" / f"{self.sid}.json").unlink()
            m3 = Manager(self.store, sim=True, data_dir=self.d)
            m3.start_background()
            try:
                self.assertEqual(m3.runtime(self.sid)["pid"], pid)
                self.assertTrue(wait_for(lambda: m3.runtime(self.sid)["phase"] == "online", 15))
                j = m3.stop(self.sid)
                self.assertTrue(j.wait(60))
                self.assertEqual(j.state, "done", j.error)
                self.assertFalse(m3.is_running(self.sid))
            finally:
                m3.shutdown()
        finally:
            m2.shutdown()
            self.m.start_background()
        self.assertFalse(self.m.is_running(self.sid))

    def test_05_safe_mode_and_mods_override(self):
        self.m.update_server(self.sid, {"mods": [{"id": "928793", "enabled": True}]})
        j = self.start_online(safe_mode=True)
        self.assertNotIn("928793", j.result["cmdline"])
        self.assertTrue(self.m.runtime(self.sid)["safe_mode"])
        self.stop()
        j = self.start_online(mods_override=["111"])
        self.assertIn("-mods=111", j.result["cmdline"])
        self.stop()
        self.m.update_server(self.sid, {"mods": []})

    def test_06_patch_day_autopilot(self):
        self.start_online()
        old_pid = self.m.runtime(self.sid)["pid"]
        (self.m.steamcmd_dir() / "latest_buildid").write_text("27400000", encoding="utf-8")
        chk = self.m.update_check(self.iid, force=True)
        self.assertTrue(chk["update_available"])
        self.assertEqual(chk["latest"], "27400000")
        j = self.m.autopilot_update(self.iid, reason="test", countdown_min=0)
        self.assertTrue(j.wait(120))
        self.assertEqual(j.state, "done", j.error)
        self.assertTrue(j.result["updated"])
        self.assertEqual(j.result["new_buildid"], "27400000")
        rt = self.m.runtime(self.sid)
        self.assertEqual(rt["state"], "running")
        self.assertEqual(rt["phase"], "online")
        self.assertNotEqual(rt["pid"], old_pid)
        self.assertEqual(rt["buildid"], "27400000")
        self.assertFalse(rt["update_available"])
        self.assertTrue(self.hook("updated", self.sid))
        # already up to date → no-op
        j = self.m.autopilot_update(self.iid, reason="test", countdown_min=0)
        self.assertTrue(j.wait(30))
        self.assertEqual(j.result["reason"], "up_to_date")
        self.stop()

    def test_07_build_guard_repairs_stale_update(self):
        sdir = self.m.steamcmd_dir()
        (sdir / "latest_buildid").write_text("27500000", encoding="utf-8")
        (sdir / "fail_next").write_text("stale", encoding="utf-8")
        j = self.m.update(self.iid)
        self.assertTrue(j.wait(60))
        self.assertEqual(j.state, "done", j.error)
        bc = j.result["installs"][self.iid]["build_check"]
        self.assertTrue(bc["repaired"])
        self.assertTrue(wait_for(lambda: any(e["new_buildid"] == "27500000" and not e["online"]
                                             for e in self.hook("updated", self.sid)), 3))
        self.assertTrue(bc["ok"])
        self.assertEqual(self.m.runtime(self.sid)["build_check"]["installed"], "27500000")

    def test_07_validation_error_is_preserved(self):
        from unittest.mock import patch
        original = self.m._run_app_update

        def run(job, root, branch, validate, prange):
            if validate:
                (self.m.steamcmd_dir() / "fail_next").write_text("0x202", encoding="utf-8")
            return original(job, root, branch, validate, prange)

        with patch.object(self.m, "_latest_build", return_value=29999999), \
                patch.object(self.m, "_run_app_update", side_effect=run):
            j = self.m.update(self.iid)
            self.assertTrue(j.wait(30))
            self.assertEqual(j.error_key, "error.steam_disk_space")

    def test_08_steam_failure_restarts_old_build(self):
        self.start_online()
        sdir = self.m.steamcmd_dir()
        (sdir / "latest_buildid").write_text("27600000", encoding="utf-8")
        (sdir / "fail_next").write_text("0x202", encoding="utf-8")
        j = self.m.update(self.iid)
        self.assertTrue(j.wait(120))
        self.assertEqual(j.state, "failed")
        self.assertEqual(j.error_key, "error.steam_disk_space")
        self.assertTrue(wait_for(lambda: self.m.runtime(self.sid)["phase"] == "online", 30))
        self.assertEqual(self.m.runtime(self.sid)["buildid"], "27500000")
        self.assertTrue(self.hook("update_failed", self.sid)[-1]["restarted_old_build"])
        self.assertTrue(self.hook("update_failed", self.sid)[-1]["restarted"])
        self.assertEqual(self.hook("update_failed", self.sid)[-1]["failed_install_id"], self.iid)
        self.stop()
        (sdir / "latest_buildid").write_text("27500000", encoding="utf-8")

    def test_09_cluster_start_stop_all(self):
        res = self.m.create_server("Sim Scorched", "ScorchedEarth_WP", install=self.iid)
        sid2 = res["server"]["id"]
        self.assign_test_ports(sid2)
        self.assertNotEqual(res["server"]["ports"]["game"], self.store.server(self.sid)["ports"]["game"])
        cl = self.m.create_cluster("Sim Cluster", members=[self.sid, sid2], dir=str(self.d / "clusters"))
        self.m.update_cluster(cl["id"], {"start_gap_s": 0})
        j = self.m.cluster_action(cl["id"], "start_all")
        self.assertTrue(j.wait(90))
        self.assertEqual(j.state, "done", j.error)
        for s in (self.sid, sid2):
            self.assertEqual(self.m.runtime(s)["phase"], "online")
        cmd = self.m.runtime(sid2)
        self.assertEqual(cmd["cluster_id"], cl["id"])
        launch = self.m._rt(sid2).launch["cmdline_masked"]
        self.assertIn(f"-clusterid={self.store.cluster(cl['id'])['cluster_id']}", launch)
        self.assertTrue((self.d / "clusters" / self.store.cluster(cl["id"])["cluster_id"]).is_dir())
        j = self.m.cluster_action(cl["id"], "stop_all")
        self.assertTrue(j.wait(90))
        self.assertEqual(j.state, "done", j.error)
        self.assertFalse(self.m.is_running(self.sid) or self.m.is_running(sid2))
        self.m.delete_cluster(cl["id"])
        self.m.delete_server(sid2)

    def test_10_countdown_cancel_keeps_running(self):
        self.start_online()
        self.assertTrue(wait_for(lambda: "No Players" not in self.m.rcon(self.sid, "ListPlayers"), 10))
        j = self.m.stop(self.sid, countdown_min=0.2)
        self.assertTrue(wait_for(lambda: self.m.runtime(self.sid)["countdown"] is not None, 10))
        self.assertEqual(self.m.runtime(self.sid)["phase"], "countdown")
        self.assertTrue(self.m.cancel_countdown(self.sid))
        self.assertTrue(j.wait(10))
        self.assertEqual(j.state, "cancelled")
        self.assertTrue(self.m.is_running(self.sid))
        self.assertIsNone(self.m.runtime(self.sid)["countdown"])
        self.stop()

    def test_11_port_conflict_and_running_guards(self):
        g = self.store.server(self.sid)["ports"]["game"]
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.bind(("0.0.0.0", g))
        try:
            j = self.m.start(self.sid)
            self.assertTrue(j.wait(20))
            self.assertEqual(j.state, "failed")
            self.assertEqual(j.error_key, "error.port_in_use")
        finally:
            u.close()
        self.assertEqual(self.m.runtime(self.sid)["state"], "stopped")
        self.start_online()
        with self.assertRaises(ManagerError):
            self.m.delete_server(self.sid)
        with self.assertRaises(ManagerError):
            self.m.install(self.iid)
        r = self.m.update_server(self.sid, {"player_slots": 30})
        self.assertTrue(r["restart_required"])
        self.assertTrue(self.m.runtime(self.sid)["needs_restart"])
        j = self.m.restart(self.sid)
        self.assertTrue(j.wait(60))
        self.assertEqual(j.state, "done", j.error)
        self.assertFalse(self.m.runtime(self.sid)["needs_restart"])
        kj = self.m.kill(self.sid)
        self.assertTrue(kj.wait(30))
        self.assertEqual(kj.state, "done", kj.error)
        self.assertEqual(self.m.runtime(self.sid)["state"], "stopped")

    def test_12_http_handlers(self):
        from app import api_servers  # noqa: F401 - registers routes
        from app.web.router import ApiError, Request, match

        def call(method, path, js=None, query=None):
            fn, params, exists = match(method, path)
            self.assertIsNotNone(fn, f"{method} {path}")
            return fn(Request(method, path, params=params, query=query or {}, json=js if js is not None else {}))

        lst = call("GET", "/api/servers")
        self.assertTrue(lst and lst[0]["server_password"] == "")
        full = call("GET", f"/api/servers/{self.sid}")
        self.assertTrue(full["admin_password"])
        self.assertIn("ServerAdminPassword=********", full["launch"]["cmdline"])
        with self.assertRaises(ApiError) as ctx:
            call("PATCH", f"/api/servers/{self.sid}", {"session_name": "bad?name"})
        self.assertEqual(ctx.exception.key, "error.session_name_invalid")
        with self.assertRaises(ApiError) as ctx:
            call("PATCH", f"/api/servers/{self.sid}", {"bogus": 1})
        self.assertEqual(ctx.exception.status, 400)
        cl = call("POST", f"/api/servers/{self.sid}/clone", {"name": "Klon"})["server"]
        self.assertEqual(cl["alt_save_dir"], cl["id"])
        self.assertEqual(call("DELETE", f"/api/servers/{cl['id']}", {})["deleted"], cl["id"])
        sug = call("GET", "/api/ports/suggest")
        self.assertIn("game", sug)
        uc = call("GET", f"/api/installs/{self.iid}/update-check", query={"force": "1"})
        self.assertIn("update_available", uc)
        self.assertTrue(call("GET", "/api/installs")[0]["installed"])
        with self.assertRaises(ApiError) as ctx:
            call("POST", f"/api/servers/{self.sid}/actions/cancel_countdown", {})
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(ApiError) as ctx:
            call("GET", "/api/servers/s_nope")
        self.assertEqual(ctx.exception.status, 404)
        c = call("POST", "/api/clusters", {"name": "API Cluster", "members": [self.sid]})["cluster"]
        self.assertEqual(c["members"], [self.sid])
        w = call("PATCH", f"/api/clusters/{c['id']}", {"transfer": {"TributeDinoExpirationSeconds": 900000}})
        self.assertTrue(any(x["key"] == "warn.transfer_expiry_long" for x in w["warnings"]))
        call("POST", f"/api/clusters/{c['id']}/members", {"server_id": self.sid, "action": "remove"})
        call("DELETE", f"/api/clusters/{c['id']}", {})
        job = call("POST", f"/api/servers/{self.sid}/actions/start", {})["job"]
        self.assertTrue(JOBS.get(job["id"]).wait(30))
        self.assertTrue(wait_for(lambda: self.m.runtime(self.sid)["phase"] == "online", 20))
        job = call("POST", f"/api/servers/{self.sid}/actions/save", {})["job"]
        self.assertTrue(JOBS.get(job["id"]).wait(30))
        self.assertEqual(JOBS.get(job["id"]).state, "done")
        job = call("POST", f"/api/servers/{self.sid}/actions/stop", {"countdown_min": 0})["job"]
        self.assertTrue(JOBS.get(job["id"]).wait(60))
        self.assertEqual(JOBS.get(job["id"]).state, "done")
        snap = json.loads(json.dumps(self.m.runtime(self.sid)))      # snapshot is JSON-serialisable
        for k in ("state", "phase", "pid", "players", "ports", "buildid", "latest_buildid", "update_available",
                  "countdown", "job", "last_crash", "watchdog", "next_schedule", "rcon_ok", "needs_restart",
                  "warnings", "build_check", "safe_mode"):
            self.assertIn(k, snap)


if __name__ == "__main__":
    unittest.main()
