"""State changes after an operator review must not silently affect another scope."""
import sys
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env, FakeJob  # noqa: E402
from test_ops_scheduler import Clock  # noqa: E402

from app import api_settings, backups, catalog, config_store as cs, fleet, jobs, manager  # noqa: E402
from app import paths, scheduler, services, ue_ini  # noqa: E402
from app.web.router import ApiError, Request  # noqa: E402

XP = "GameUserSettings.ini|ServerSettings|XPMultiplier"


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        e = self.e = Env()
        stack.callback(e.cleanup)
        self.sid = e.sid

    def add_peer(self):
        peer = cs.new_server("Peer", "Ragnarok_WP", self.e.iid, 7779, 27021)
        peer["overrides"] = {XP: 4.0}
        self.e.store.update(lambda cfg: cfg["servers"].append(peer))
        return peer["id"]


class SharedSettings(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.cat = catalog.SettingsCatalog(paths.bundle_dir(), self.e.data)
        self.cat.is_running = self.e.manager.is_running
        self.stack.enter_context(patch.multiple(services, store=self.e.store, catalog=self.cat,
                                               manager=self.e.manager))

    def call(self, fn, method="PUT", **body):
        return fn(Request(method, "/", params={"sid": self.sid, "file": "gus"}, json=body))

    def test_undo_preserves_new_map_overrides(self):
        self.call(api_settings.put_settings, values={XP: 2})
        added = self.add_peer()
        self.call(api_settings.post_undo, "POST")
        self.assertNotIn(XP, self.e.store.install(self.e.iid)["settings"])
        self.assertEqual(self.e.store.server(added)["overrides"], {XP: 4.0})

    def test_old_undo_toast_does_not_consume_a_newer_change(self):
        first = self.call(api_settings.put_settings, values={XP: 2})
        second = self.call(api_settings.put_settings, values={XP: 3})
        before = self.cat.history_load(self.e.iid)
        with self.assertRaises(ApiError) as changed:
            self.call(api_settings.post_undo, "POST", ts=first["undo_ts"])
        self.assertEqual(changed.exception.status, 409)
        self.assertEqual(self.e.store.install(self.e.iid)["settings"][XP], 3)
        self.assertEqual(self.cat.history_load(self.e.iid), before)
        self.call(api_settings.post_undo, "POST", ts=second["undo_ts"])
        self.assertEqual(self.e.store.install(self.e.iid)["settings"][XP], 2)

    def test_failed_undo_keeps_snapshot_and_live_value_for_retry(self):
        self.call(api_settings.put_settings, values={XP: 2})
        before = self.cat.history_load(self.e.iid)
        self.assertTrue(before)
        with patch.object(self.e.store, "update", side_effect=OSError("test write refused")), \
                self.assertRaises(ApiError):
            self.call(api_settings.post_undo, "POST")
        self.assertEqual(self.e.store.install(self.e.iid)["settings"][XP], 2)
        self.assertEqual(self.cat.history_load(self.e.iid), before)
        self.call(api_settings.post_undo, "POST")
        self.assertNotIn(XP, self.e.store.install(self.e.iid)["settings"])

    def test_unrelated_raw_edit_must_not_erase_a_pending_catalog_change(self):
        self.call(api_settings.put_settings, values={XP: 2})
        self.e.manager.running.add(self.sid)
        queued = self.call(api_settings.put_settings, values={XP: 3})
        self.assertTrue(queued["restart_required"])
        self.e.manager.running.clear()
        path = self.e.paths.gus_ini
        self.assertEqual(float(ue_ini.IniDocument.load(path).get("ServerSettings", "XPMultiplier")), 2)
        before = path.read_bytes()
        info = self.call(api_settings.get_raw_ini, "GET")
        request = {"base": info["text"], "target": info["target"],
                   "text": info["text"] + "\n[CustomMod]\nBanner=Hello\n"}
        try:
            plan = self.call(api_settings.put_raw_ini, **request, dry_run=True)
            self.call(api_settings.put_raw_ini, **request, revision=plan["revision"])
        except ApiError as exc:
            self.assertEqual(exc.status, 409)
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.e.store.install(self.e.iid)["settings"][XP], 3)

    def test_catalog_update_after_raw_review_blocks_apply_without_writing(self):
        self.e.manager.running.clear()
        info = self.call(api_settings.get_raw_ini, "GET")
        req = {"base": info["text"], "target": info["target"], "text": info["text"] + "\n[Mod]\nCount=2\n"}
        plan = self.call(api_settings.put_raw_ini, **req, dry_run=True)
        self.e.manager.running.add(self.sid)
        self.call(api_settings.put_settings, values={XP: 3})
        self.e.manager.running.clear()
        before = self.e.paths.gus_ini.read_bytes()
        with self.assertRaises(ApiError) as changed:
            self.call(api_settings.put_raw_ini, **req, revision=plan["revision"])
        self.assertEqual(changed.exception.status, 409)
        self.assertEqual(self.e.paths.gus_ini.read_bytes(), before)
        self.assertEqual(self.e.store.install(self.e.iid)["settings"][XP], 3)

    def test_external_edit_conflicting_with_deferred_catalog_value_requires_a_decision(self):
        self.external_edit(pending=True)

    def test_external_edit_to_unmanaged_field_does_not_transfer_ownership(self):
        self.external_edit(pending=False)

    def external_edit(self, *, pending):
        if pending:
            self.call(api_settings.put_settings, values={XP: 2})
        path = self.e.paths.gus_ini
        mod = ue_ini.IniDocument.load(path)
        if not pending:
            mod.set("ServerSettings", "XPMultiplier", "2")
        mod.set("UserMod", "Banner", "Hello")
        mod.save(path)
        if pending:
            self.e.manager.running.add(self.sid)
            self.call(api_settings.put_settings, values={XP: 3})
            self.e.manager.running.clear()
        info = self.call(api_settings.get_raw_ini, "GET")
        request = {"base": info["text"], "target": info["target"],
                   "text": info["text"].replace("Banner=Hello", "Banner=New")}
        self.assertNotEqual(request["text"], request["base"])
        disk = ue_ini.IniDocument.load(path)
        disk.set("ServerSettings", "XPMultiplier", "5")
        disk.save(path)
        before = path.read_bytes()
        history = self.cat.history_load(self.e.iid)
        try:
            plan = self.call(api_settings.put_raw_ini, **request, dry_run=True)
            self.assertTrue(plan["external"])
            result = self.call(api_settings.put_raw_ini, **request, revision=plan["revision"])
        except ApiError as exc:
            self.assertEqual(exc.status, 409)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(self.cat.history_load(self.e.iid), history)
        else:
            self.assertNotIn(XP, result["imported"])
            current = ue_ini.IniDocument.load(path)
            self.assertEqual(current.get("UserMod", "Banner"), "New")
            self.assertEqual(float(current.get("ServerSettings", "XPMultiplier")), 5)
        if pending:
            self.assertEqual(self.e.store.install(self.e.iid)["settings"][XP], 3)
        else:
            self.assertNotIn(XP, self.e.store.install(self.e.iid)["settings"])
            self.assertNotIn(XP, self.cat._load_owned(self.e.iid))

    def test_active_ini_writer_excludes_launch_on_sibling_map(self):
        other = self.add_peer()
        m = manager.Manager(self.e.store, sim=True, data_dir=self.e.data)
        self.addCleanup(m.shutdown)
        with patch.object(manager, "JOBS", self.e.jobs), patch.object(m, "_do_start", return_value={}) as launch:
            with m.settings_guard(self.sid):
                try:
                    job = m.start(other)
                except manager.ManagerError as exc:
                    self.assertEqual(exc.status, 409)
                else:
                    self.assertTrue(job.wait(5))
                    self.assertEqual(job.state, "failed")
                launch.assert_not_called()

    def test_sibling_launch_excludes_new_ini_writer(self):
        other = self.add_peer()
        m = manager.Manager(self.e.store, sim=True, data_dir=self.e.data)
        self.addCleanup(m.shutdown)
        entered, release = threading.Event(), threading.Event()

        def launching(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return {}

        with patch.object(manager, "JOBS", self.e.jobs), patch.object(m, "_do_start", launching):
            job = m.start(other)
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(manager.ManagerError) as conflict, m.settings_guard(self.sid):
                    pass
                self.assertEqual(conflict.exception.status, 409)
            finally:
                release.set()
                self.assertTrue(job.wait(5))


class AutomaticMaintenance(IsolatedCase):
    def test_scheduled_or_mod_restart_does_not_power_on_an_already_stopped_map(self):
        m = manager.Manager(self.e.store, sim=True, data_dir=self.e.data)
        self.addCleanup(m.shutdown)
        for reason in ("schedule", "mods_update", "doctor_rcon"):
            with self.subTest(reason=reason), patch.object(manager, "JOBS", self.e.jobs), \
                    patch.object(m, "_do_start", return_value={}) as launch:
                job = m.restart(self.sid, reason=reason)
                self.assertTrue(job.wait(5))
                launch.assert_not_called()

    def test_doctor_restarts_wait_for_readiness_and_require_a_safe_stop(self):
        m = manager.Manager(self.e.store, sim=True, data_dir=self.e.data)
        self.addCleanup(m.shutdown)
        rt = m._rt(self.sid)
        with patch.object(manager, "JOBS", self.e.jobs), patch.object(rt, "is_running", return_value=True), \
                patch.object(rt, "graceful_stop", return_value={"was_running": True}) as stop, \
                patch.object(m, "_do_start", return_value={"online": True}) as launch:
            job = m.restart(self.sid, reason="doctor_rcon")
            self.assertTrue(job.wait(5))
            self.assertEqual(job.state, "done", job.error)
            self.assertTrue(stop.call_args.kwargs["strict"])
            self.assertFalse(stop.call_args.kwargs["allow_kill"])
            self.assertTrue(launch.call_args.kwargs["wait_online"])

    def test_transient_rejection_of_mod_restart_keeps_pending_work(self):
        self.e.server_update(auto_update={"enabled": True, "mods_too": True, "policy": "now"})
        self.e.manager.running.add(self.sid)
        service = scheduler.SchedulerService(self.e.manager, self.e.store, data_dir=self.e.data, bus=self.e.bus)
        service._on_bus({"type": "mods_update", "server_id": self.sid, "data": {"mods": ["928793"]}})
        self.assertEqual(service.status(self.sid)["pending_mods"], ["928793"])
        with patch.object(self.e.manager, "restart", side_effect=manager.ManagerError(
                409, "install_busy", "error.install_busy")) as attempt:
            service.aux_tick()
            attempt.assert_called_once()
        self.assertEqual(service.status(self.sid)["pending_mods"], ["928793"])

    def test_failed_mod_restart_remains_pending_without_restart_storm(self):
        self.e.server_update(auto_update={"enabled": True, "mods_too": True, "policy": "now"})
        self.e.manager.running.add(self.sid)
        clock = Clock()
        service = scheduler.SchedulerService(self.e.manager, self.e.store, data_dir=self.e.data,
                                             bus=self.e.bus, clock=clock)
        service._on_bus({"type": "mods_update", "server_id": self.sid, "data": {"mods": ["928793"]}})
        launch = FakeJob("restart", self.sid, state="running")
        with patch.object(self.e.manager, "restart", return_value=launch) as attempt:
            service.aux_tick()
            clock.advance(seconds=30)
            service.aux_tick()
            attempt.assert_called_once()
            launch.state, launch.finished = "failed", clock.time()
            clock.advance(seconds=30)
            service.aux_tick()
            self.assertEqual(service.status(self.sid)["pending_mods"], ["928793"])
            attempt.assert_called_once()
            clock.advance(minutes=6)
            attempt.return_value = FakeJob("restart", self.sid, state="done")
            service.aux_tick()
            self.assertEqual(attempt.call_count, 2)
            self.assertEqual(service.status(self.sid)["pending_mods"], [])

    def test_withdrawn_mod_notification_never_restarts_a_live_map(self):
        self.e.server_update(auto_update={"enabled": True, "mods_too": True, "policy": "now"})
        self.e.manager.running.add(self.sid)
        service = scheduler.SchedulerService(self.e.manager, self.e.store, data_dir=self.e.data, bus=self.e.bus)
        service._on_bus({"type": "mods_update", "server_id": self.sid, "data": {"mods": ["928793"]}})
        pending = service.pending_mods[self.sid]
        # A check was already scheduled when the mod service reported completion.
        service._on_bus({"type": "mods_update", "server_id": self.sid, "data": {"mods": []}})
        service._decide_mods(self.e.store.server(self.sid), pending, service.clock.time())
        self.assertNotIn("restart", self.e.manager.names())


class FleetGrantScope(IsolatedCase):
    def test_role_reduction_filters_previously_visible_jobs_and_next_action(self):
        other = self.add_peer()
        b = backups.BackupService(self.e.manager, self.e.store, data_dir=self.e.data, jobs=self.e.jobs, bus=self.e.bus)
        host = fleet.FleetService(self.e.manager, self.e.store, b, self.e.data, sim=True)
        host.listener = object()  # No listener socket or wire protocol is needed.
        host.supported = True
        grant = {"id": "test", "role": "control", "name": "Controller", "secret": "local-test-value",
                 "scope": {"servers": [self.sid, other], "actions": ["start"], "expires": int(time.time()) + 600}}
        host.cfg["clients"] = {grant["id"]: grant}
        host.jobs["test"] = [jobs.Job("start", server_id=self.sid), jobs.Job("start", server_id=other)]

        def dispatch(msg):
            return host.dispatch(host.listener, grant["id"], grant["secret"], msg)

        with patch.object(host, "_commit", side_effect=lambda **changes: host.cfg.update(changes)):
            host.restrict("test", {"servers": [self.sid], "actions": [], "hours": 0})
        status = dispatch({"op": "status"})
        self.assertEqual([row["id"] for row in status["servers"]], [self.sid])
        self.assertEqual(status["servers"][0]["allowed_actions"], [])
        self.assertEqual([job["server_id"] for job in status["jobs"]], [self.sid])
        self.assertEqual(host.cfg["clients"]["test"]["scope"]["expires"], grant["scope"]["expires"])
        with self.assertRaises(ApiError) as err:
            dispatch({"op": "action", "server_id": self.sid, "action": "start",
                      "nonce": "0" * 32, "confirm": True, "countdown_min": 0})
        self.assertEqual(err.exception.status, 403)
        self.assertFalse(self.e.manager.calls)

