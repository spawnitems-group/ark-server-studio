"""Both directions of mode isolation, using only synthetic files in an owned directory."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config_store as cs
from app import jobs, manager, paths, sim_guard as guard
from app.__main__ import open_store, run_tool
from tools import fake_asa, fake_steamcmd


class SimulationGuard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "profile"
        self.install = self.root / "manual install"
        self.exe = self.install / guard.EXE
        self.manifest = self.install / guard.MANIFEST
        self.world = self.install / "ShooterGame/Saved/SavedArks/TheIsland_WP/TheIsland_WP.ark"

    def write(self, path, content):
        self.assertTrue(path.resolve().is_relative_to(self.root))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def state(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None for p in self.root.rglob("*")}

    def profile(self, *, backup=False):
        cfg = cs.default_config()
        inst = cs.new_install(str(self.install))
        server = cs.new_server("Synthetic", "TheIsland_WP", inst["id"])
        cfg["installs"].append(inst)
        cfg["servers"].append(server)
        self.write(self.data / ("config.json.bak" if backup else "config.json"), json.dumps(cfg).encode())
        return server["id"]

    def isolated_manager(self, sim):
        with patch.object(paths, "v1_config_candidates", return_value=[]):
            store = open_store(self.data, sim)
        m = manager.Manager(store, sim=sim, data_dir=self.data)
        self.addCleanup(m.shutdown)
        return m

    def test_explicit_live_profile_refused_before_any_sim_write(self):
        self.profile()
        self.write(self.exe, b"MZ production fixture")
        self.write(self.world, b"preserve")
        before = self.state()
        with patch.object(paths, "_writable") as probe, self.assertRaises(guard.ModeError):
            paths.init_data_dir(self.data, sim=True)
        probe.assert_not_called()
        with self.assertRaises(guard.ModeError):
            open_store(self.data, True)
        self.assertEqual(self.state(), before)

    def test_live_config_fallback_is_not_treated_as_an_empty_simulation(self):
        self.profile(backup=True)
        self.write(self.manifest, b"real fixture")
        before = self.state()
        with self.assertRaises(guard.ModeError):
            open_store(self.data, True)
        self.assertEqual(self.state(), before)

    def test_v1_file_inside_selected_profile_is_not_migrated_by_simulator(self):
        self.write(self.data / "config.json", b'{"schema":1,"servers":[]}')
        before = self.state()
        with self.assertRaises(guard.ModeError):
            open_store(self.data, True)
        self.assertEqual(self.state(), before)

    def test_empty_sim_profile_remains_identifiable_across_restarts(self):
        self.assertEqual(open_store(self.data, True).servers(), [])
        self.assertEqual(open_store(self.data, True).servers(), [])
        before = self.state()
        with self.assertRaises(guard.ModeError):
            open_store(self.data, False)
        self.assertEqual(self.state(), before)

    def test_manually_selected_legacy_live_install_still_works(self):
        sid = self.profile()
        self.write(self.exe, b"MZ production fixture")
        self.write(self.manifest, b"production build")
        m = self.isolated_manager(False)
        self.assertEqual(m.paths(sid).root, self.install)
        self.assertFalse((self.data / guard.PROFILE).exists())
        self.assertFalse((self.install / guard.INSTALL).exists())

    def test_manually_selected_legacy_sim_profile_is_accepted_only_in_sim_mode(self):
        sid = self.profile()
        self.write(self.exe, b"MZ fake ArkAscendedServer.exe placeholder (simulation)\n")
        self.write(self.manifest, b"2.1 simulated build")
        self.write(self.world, b"2.1 simulated world")
        before = self.state()
        with self.assertRaises(guard.ModeError):
            open_store(self.data, False)
        self.assertEqual(self.state(), before)
        m = self.isolated_manager(True)
        self.assertEqual(m.paths(sid).root, self.install)
        self.assertEqual(self.world.read_bytes(), b"2.1 simulated world")

    def test_manual_install_selection_refuses_existing_data_in_either_mode(self):
        simulation = self.isolated_manager(True)
        self.write(self.world, b"offline world")
        before = self.state()
        with self.assertRaises(manager.ManagerError) as err:
            simulation.create_install(str(self.install))
        self.assertEqual(err.exception.key, "error.sim_install_live")
        self.assertEqual(self.state(), before)
        self.data = self.root / "other profile"
        live = self.isolated_manager(False)
        self.write(self.exe, guard.FAKE_EXE)
        before = self.state()
        with self.assertRaises(manager.ManagerError) as err:
            live.create_install(str(self.install))
        self.assertEqual(err.exception.key, "error.sim_install_fake")
        self.assertEqual(self.state(), before)

    def test_new_sim_install_then_swapped_exe_never_reaches_mutating_actions(self):
        m = self.isolated_manager(True)
        install = m.create_install(str(self.install))
        server = cs.new_server("Synthetic", "TheIsland_WP", install["id"])
        m.store.update(lambda cfg: cfg["servers"].append(server))
        m._sync_runtimes()
        sid = server["id"]
        self.write(self.exe, b"MZ replacement")
        self.write(self.world, b"keep")
        before = self.state()
        with patch.object(m, "apply_config") as apply, patch.object(manager.winproc, "spawn_detached") as launch, \
                patch.object(m, "_run_app_update") as updater, patch.object(manager.shutil, "rmtree") as remove:
            with self.assertRaises(jobs.JobFailed):
                m._do_start(jobs.Job("start"), sid, "test")
            with self.assertRaises(jobs.JobFailed):
                m._steam_update(jobs.Job("install"), install["id"], validate=True, prange=(0, 100))
            with self.assertRaises(manager.ManagerError), m.settings_guard(sid):
                self.fail("writer admitted")
            with self.assertRaises(manager.ManagerError), m.restore_guard(sid, ["saves"]):
                self.fail("restore admitted")
            with self.assertRaises(manager.ManagerError):
                m.delete_server(sid, delete_files=True)
            for hook in (apply, launch, updater, remove):
                hook.assert_not_called()
        self.assertEqual(self.state(), before)

    def test_server_and_steam_helpers_refuse_existing_directories_before_first_write(self):
        self.write(self.world, b"world fixture")
        self.write(self.manifest, b"build fixture")
        before = self.state()
        with patch.object(sys, "path", list(sys.path)):
            self.assertEqual(run_tool(["tools/fake_asa.py", f"-simroot={self.install}", "TheIsland_WP"]), 8)
            self.assertEqual(run_tool(["tools/fake_steamcmd.py", f"-simstate={self.data}", "+force_install_dir",
                                       str(self.install), "+app_update", "2430930", "+quit"]), 8)
        self.assertEqual(self.state(), before)

    def test_existing_game_tree_cannot_be_chosen_for_simulator_state_or_a_fresh_install(self):
        self.write(self.world, b"keep")
        before = self.state()
        nested = self.world.parent / "empty target"
        with self.assertRaises(guard.ModeError):
            guard.check_profile(nested, True, claim=True)
        with self.assertRaises(guard.ModeError):
            guard.check_install(nested, True, claim=True)
        self.assertEqual(self.state(), before)

    def test_legacy_default_simulation_before_the_first_install_stays_usable(self):
        self.data = self.root / ".simdata"
        self.write(self.data / "config.json", json.dumps(cs.default_config()).encode())
        self.assertFalse(open_store(self.data, True).servers())

    def test_simulator_cannot_use_an_existing_steamcmd_directory(self):
        self.write(self.data / "steamcmd.exe", b"fixture")
        before = self.state()
        with self.assertRaises(guard.ModeError):
            fake_steamcmd.main([f"-simstate={self.data}", "+quit"])
        self.assertEqual(self.state(), before)

    def test_steam_update_rechecks_destination_before_commit(self):
        self.data.mkdir()
        guard.check_install(self.install, True, claim=True)
        self.write(self.exe, guard.FAKE_EXE)

        def replace_exe(*_):
            self.exe.write_bytes(b"other binary")

        with patch.object(fake_steamcmd.time, "sleep", side_effect=replace_exe), \
                patch.object(fake_steamcmd, "out"), self.assertRaises(guard.ModeError):
            fake_steamcmd.app_update(self.install, self.data, True)
        self.assertEqual(self.exe.read_bytes(), b"other binary")
        self.assertFalse(self.manifest.exists())

    def test_reject_crosslinked_world_even_with_fake_executable(self):
        self.write(self.exe, guard.FAKE_EXE)
        external = self.root / "separate fixture"
        self.write(external, b"keep")
        self.world.parent.mkdir(parents=True)
        try:
            self.world.hardlink_to(external)
        except OSError:
            self.skipTest("volume does not support hard links")
        with self.assertRaises(guard.ModeError):
            fake_asa.FakeServer(fake_asa.parse_args([f"-simroot={self.install}", "TheIsland_WP"]))
        self.assertEqual(external.read_bytes(), b"keep")

    def test_main_config_update_cannot_silently_switch_simulation_to_other_install(self):
        m = self.isolated_manager(True)
        m.create_install(str(self.install))
        second = self.root / "other"
        self.write(second / guard.EXE, b"production fixture")
        before = self.state()
        with self.assertRaises(cs.ConfigError):
            m.store.update(lambda cfg: cfg["installs"][0].update(path=str(second)))
        self.assertEqual(self.state(), before)

