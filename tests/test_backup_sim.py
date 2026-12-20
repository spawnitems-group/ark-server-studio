"""Manager restore integration. The only process this fixture may launch is fake_asa."""
import os
import secrets
import sys
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env, wait_for  # noqa: E402

from app import backup_players, backups, catalog, manager, paths, ports, services, ue_ini  # noqa: E402
from app import config_store as cs  # noqa: E402
from app.sim_guard import FAKE_EXE  # noqa: E402

XP = "GameUserSettings.ini|ServerSettings|XPMultiplier"


class TemporaryManagerCase(unittest.TestCase):
    def setUp(self):
        self.fixture = fx = ExitStack()
        self.addCleanup(fx.close)
        self.e = e = Env(with_save=False)
        fx.callback(e.cleanup)
        self.sid = sid = e.sid
        for _ in range(50):
            preferred = {"game": 22001 + 2 * secrets.randbelow(3000), "rcon": 31000 + secrets.randbelow(10000)}
            if ports.suggest([], prefer=preferred) == preferred:
                e.server_update(ports=preferred, backup={"on_stop": False})
                break
        else:
            self.fail("no free loopback ports for the simulator")
        fx.enter_context(patch.dict(os.environ, FAKE_ASA_STARTUP_S="0.5", FAKE_ASA_EXIT_DELAY="0.2",
                                    FAKE_ASA_SAVE_S="0.1", FAKE_ASA_PLAYER_TICK="0.3", FAKE_ASA_PLAYERS="1",
                                    FAKE_ASA_SEED="profile-recovery", FAKE_ASA_CRASH_AFTER="", FAKE_ASA_HANG_AFTER=""))
        fx.enter_context(patch.multiple(manager, JOBS=e.jobs, BUS=e.bus))
        cat = catalog.SettingsCatalog(paths.bundle_dir(), e.data)
        self.set_xp(2)
        self.m = m = manager.Manager(e.store, sim=True, data_dir=e.data)
        self.svc = backups.BackupService(m, e.store, data_dir=e.data, jobs=e.jobs, bus=e.bus,
                                         min_free_bytes=0, settle_s=0.1, save_timeout_s=8, stop_wait_s=40)
        fx.enter_context(patch.multiple(services, manager=m, store=e.store, backups=self.svc, catalog=cat,
                                        sim=True, players=None, watchdog=None, scheduler=None, network=None, mods=None))
        # The manager's install check needs a path. This placeholder is not executable.
        root = m.paths(sid)
        self.assertTrue(root.exe.resolve().is_relative_to(e.tmp.resolve()))
        root.binaries_dir.mkdir(parents=True)
        root.exe.write_bytes(FAKE_EXE)
        original = manager.winproc.spawn_detached
        self.launches = []

        def simulator_only(command, cwd, *args, **kwargs):
            self.assertTrue(m.sim)
            self.assertIsInstance(command, list)
            self.assertEqual(Path(cwd).resolve(), root.binaries_dir.resolve())
            self.assertIn(str(paths.bundle_dir() / "tools" / "fake_asa.py"), command)
            self.assertIn("-simroot=" + str(e.install_dir), command)
            self.launches.append(sid)
            return original(command, cwd, *args, **kwargs)

        fx.enter_context(patch.object(manager.winproc, "spawn_detached", simulator_only))
        # No process discovery, no Steam download, no external listener.
        with patch.object(m, "_adopt_all", return_value=None):
            m.start_background()
        fx.callback(m.shutdown)
        fx.callback(self.stop_simulator)

    def set_xp(self, multiplier):
        def apply(data):
            cs.find(data, "installs", self.e.iid)["settings"] = {XP: multiplier}
        self.e.store.update(apply)

    def stop_simulator(self):
        if self.m.is_running(self.sid):
            try:
                self.done(self.m.stop(self.sid, backup=False))
            finally:
                rt = self.m._runtimes[self.sid]
                if rt.pid:
                    rt.kill("simulation cleanup")
                    wait_for(lambda: not self.m.is_running(self.sid), 10)

    def done(self, job):
        self.assertTrue(job.wait(55), job.kind)
        self.assertEqual(job.state, "done", job.error)
        self.assertTrue(wait_for(lambda: not self.m.is_busy(self.sid), 3))
        return job.result


class RestoreSimulation(TemporaryManagerCase):
    def test_hot_backup_recover_one_then_restore_running_world(self):
        sid = self.sid
        self.assertTrue(self.done(self.m.start(sid, wait_online=True))["online"])
        self.assertNotIn("No Players Connected", self.m.rcon(sid, "ListPlayers"))
        snapshot = self.done(self.svc.create(sid))
        bid = snapshot["id"]
        self.assertTrue(backups.read_manifest(self.svc.resolve(bid)[1])["save"]["save_confirmed"])
        players = backup_players.list_players(self.svc, bid)
        self.assertEqual(players["total"], 1)
        pid = players["items"][0]["id"]
        root = self.m.paths(sid)
        profile = root.save_dir / (pid + ".arkprofile")
        original = profile.read_bytes()
        self.done(self.m.stop(sid, backup=False))
        world = root.save_dir / "TheIsland_WP.ark"
        before_world = backups.sha256_file(world)
        profile.write_bytes(b"damaged")
        plan = backup_players.preview(self.svc, bid, pid)
        self.assertFalse(plan["blocked"])
        self.done(backup_players.schedule(self.svc, bid, pid, {
            "confirm_id": pid, "acknowledge": True, "token": plan["token"]}))
        self.assertEqual(profile.read_bytes(), original)
        self.assertEqual(before_world, backups.sha256_file(world))
        self.assertFalse(self.m.is_running(sid))

        os.environ["FAKE_ASA_PLAYERS"] = "0"
        self.set_xp(5)
        self.assertTrue(self.done(self.m.start(sid, wait_online=True))["online"])
        extra = root.save_dir / "LocalMod" / "cache.dat"
        extra.parent.mkdir()
        extra.write_bytes(b"retain this")
        preview = self.svc.restore_preview(bid)
        self.assertTrue(preview["running"])
        self.assertIn({"key": "XPMultiplier", "before": 5, "after": 2}, preview["config"]["changes"])
        arrived, proceed = threading.Event(), threading.Event()
        move = backups.shutil.move

        def pause_swap(src, target):
            if Path(target) == root.save_dir:
                arrived.set()
                if not proceed.wait(10):
                    raise TimeoutError("test interlock timeout")
            return move(src, target)

        with patch.object(backups.shutil, "move", pause_swap):
            job = self.svc.restore(bid, stop=True, parts=["saves", "config"], preview_token=preview["token"])
            try:
                self.assertTrue(wait_for(lambda: arrived.is_set() or job.finished, timeout=40))
                self.assertTrue(arrived.is_set(), job.error)
                self.assertFalse(root.save_dir.exists())
                with self.assertRaises(manager.ManagerError) as conflict:
                    self.m.start(sid)
                self.assertEqual(conflict.exception.code, "restore_in_progress")
            finally:
                proceed.set()
            result = self.done(job)
        self.assertTrue(result["started"])
        self.assertEqual(result["start_status"], "online")
        self.assertEqual(self.m.runtime(sid)["phase"], "online")
        self.assertIn("No Players Connected", self.m.rcon(sid, "ListPlayers"))
        self.assertEqual(self.e.store.install(self.e.iid)["settings"][XP], 2)
        self.assertEqual(float(ue_ini.IniDocument.load(root.gus_ini).get("ServerSettings", "XPMultiplier")), 2)
        self.assertEqual(extra.read_bytes(), b"retain this")
        self.assertEqual(profile.read_bytes(), original)
        self.assertEqual(self.launches, [sid, sid, sid])
        self.assertEqual([row["status"] for row in self.svc.list(sid)["history"]], ["online", "stopped"])
        self.assertTrue(self.svc.resolve(result["pre_restore_backup"])[1].is_file())
        self.done(self.m.stop(sid, backup=False))
        self.assertFalse(self.m.is_running(sid))

