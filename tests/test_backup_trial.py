"""Disposable backup trials. All launches are the bundled simulator in temporary directories."""
import json
import os
import socket
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env, MAP, wait_for  # noqa: E402

from app import backup_trial as trial, backups, instance, jobs, ports, services  # noqa: E402
from app.web.router import ApiError, Request, match  # noqa: E402


class TrialTests(unittest.TestCase):
    def setUp(self):
        e = self.e = Env()
        self.addCleanup(e.cleanup)
        self.svc = backups.BackupService(e.manager, e.store, data_dir=e.data, jobs=e.jobs, bus=e.bus,
                                         min_free_bytes=0)
        self.start_patch(patch.multiple(services, backups=self.svc, sim=True))
        self.start_patch(patch.dict(os.environ, {"FAKE_ASA_STARTUP_S": ".1", "FAKE_ASA_PLAYERS": "0"}))
        self.start_patch(patch.object(trial, "_STABLE_S", .1))
        e.server_update(server_password="not-for-trials", extra_args="-port=7777 -clusterid=production")
        job = self.svc.create(e.sid)
        self.assertTrue(job.wait(10))
        self.assertEqual(job.state, "done", job.error)
        self.bid = job.result["id"]
        self.archive = self.svc.resolve(self.bid)[1]
        self.e.manager.running.add(self.e.sid)

    def start_patch(self, p):
        p.start()
        self.addCleanup(p.stop)

    def request(self, method="POST", payload=None):
        path = f"/api/backups/{self.bid}/trial"
        handler, params, _ = match(method, path)
        self.assertIsNotNone(handler)
        return handler(Request(method, path, params=params, json=payload))

    def start(self):
        result = self.request(payload={"confirm": True})
        job = self.e.jobs.get(result["job"]["id"])
        self.assertTrue(job.cancellable)
        self.assertEqual(job.kind, "backup_trial")
        return job

    def outcome(self, job, state, error=None):
        self.assertTrue(job.wait(15))
        self.assertEqual(job.state, state, job.error_key)
        self.assertEqual(job.error_key, error)
        self.assertFalse(list(self.e.data.glob("trial-*")))
        self.assertTrue(self.e.manager.is_running(self.e.sid))
        self.assertFalse(self.e.manager.calls)
        return job.result

    def test_preview_and_confirmation(self):
        plan = self.request("GET")
        self.assertTrue(plan["sim"])
        self.assertTrue(plan["live"])
        self.assertEqual(plan["map"], MAP)
        self.assertGreater(plan["required_bytes"], 0)
        self.assertNotIn("not-for-trials", json.dumps(plan))
        for payload in ({}, {"confirm": 1}, {"confirm": "true"}, [], None):
            with self.assertRaises(ApiError) as err:
                self.request(payload=payload)
            self.assertEqual(err.exception.status, 400)
        self.assertFalse(list(self.e.data.glob("trial-*")))

    def test_manual_trial_rejects_changed_mod_set_after_review(self):
        plan = self.request("GET")
        self.e.server_update(passive_mods=["423456"])
        with patch.object(trial, "_run_process") as launch:
            result = self.request(payload={"confirm": True, "revision": plan["revision"]})
            self.outcome(self.e.jobs.get(result["job"]["id"]), "failed", "trial.error.changed")
            launch.assert_not_called()

    def test_simulator_proves_isolated_start_while_live(self):
        original = trial._run_process
        live = self.e.paths.save_dir / f"{MAP}.ark"
        world, archive = live.read_bytes(), self.archive.read_bytes()
        live.write_bytes(b"new live state")
        self.e.server_update(mods=[{"id": "12345", "enabled": True}], passive_mods=["67890"])

        def inspect(job, paths, command, port, sim):
            self.assertTrue(sim)
            self.assertIn("fake_asa.py", " ".join(command))
            self.assertIn("-MULTIHOME=127.0.0.1", command)
            self.assertNotIn("production", " ".join(command))
            self.assertNotIn("not-for-trials", " ".join(command))
            self.assertNotIn("secret123", paths.gus_ini.read_text())
            self.assertIn("RCONEnabled=False", paths.gus_ini.read_text())
            self.assertIn("?RCONEnabled=False?", " ".join(command))
            self.assertIn("?ServerPassword=", " ".join(command))
            self.assertIn("-mods=12345", command)
            self.assertIn("-passivemods=67890", command)
            self.assertNotIn(port, ports.taken_ports(self.e.store.servers()))
            # Windows runners may use the short (8.3) name for TEMP. Check
            # the physical directory and the complete trial layout.
            root = paths.root.resolve(strict=True)
            self.assertFalse(root.is_relative_to(self.e.install_dir.resolve(strict=True)))
            self.assertEqual(root.name, "server")
            self.assertTrue(root.parent.name.startswith("trial-"))
            self.assertTrue(root.parent.parent.samefile(self.e.data))
            self.assertEqual((paths.save_dir / live.name).read_bytes(), world)
            self.assertFalse(paths.exe.exists())
            self.assertFalse(any(f.name in ("Cluster", "Manager") for f in paths.root.parent.rglob("*")))
            return original(job, paths, command, port, sim)

        with patch.object(trial, "_run_process", inspect):
            report = self.outcome(self.start(), "done")
        self.assertTrue(report["ready"] and report["sim"])
        self.assertEqual(report["mods"], 2)
        self.assertEqual(report["profiles"], 1)
        self.assertTrue(ports.bind_free(report["game_port"]))
        self.assertEqual(live.read_bytes(), b"new live state")
        self.assertEqual(self.archive.read_bytes(), archive)
        self.assertNotIn("Password", json.dumps(report))

    def test_cancel_stops_only_trial_and_rejects_parallel_job(self):
        with patch.dict(os.environ, {"FAKE_ASA_STARTUP_S": "30"}):
            job = self.start()
            try:
                self.assertTrue(wait_for(lambda: list(self.e.data.glob("trial-*/server/ShooterGame/Saved/Logs/*.log"))))
                with self.assertRaises(ApiError) as err:
                    self.start()
                self.assertEqual(err.exception.status, 409)
            finally:
                self.e.jobs.cancel(job.id)
                self.outcome(job, "cancelled")

    def test_timeout_and_start_failure_remove_copy(self):
        with patch.object(trial, "TIMEOUT_S", .25), patch.dict(os.environ, {"FAKE_ASA_STARTUP_S": "30"}):
            self.outcome(self.start(), "failed", "trial.error.timeout")
        with patch.dict(os.environ, {"FAKE_ASA_STARTUP_S": "30", "FAKE_ASA_CRASH_AFTER": ".15"}):
            self.outcome(self.start(), "failed", "trial.error.exit")

    def test_tamper_or_busy_never_launches(self):
        with zipfile.ZipFile(self.archive) as z:
            files = {f: z.read(f) for f in z.namelist()}
        path = "Config/WindowsServer/GameUserSettings.ini"
        files[path] = b"!" * len(files[path])
        with zipfile.ZipFile(self.archive, "w") as z:
            for name, blob in files.items():
                z.writestr(name, blob)
        with patch.object(trial, "_run_process") as launch:
            self.outcome(self.start(), "failed", backups.K_CHECKSUM)
            self.e.manager.busy.add(self.e.sid)
            self.outcome(self.start(), "failed", "trial.error.busy")
            launch.assert_not_called()

    def test_storage_and_port_failures_remove_copy(self):
        with patch.object(trial, "_run_process") as launch:
            with patch.object(self.svc, "disk_usage") as usage:
                usage.return_value.free = 0
                self.outcome(self.start(), "failed", backups.K_DISK)
            with patch.object(ports, "suggest", side_effect=RuntimeError("busy")):
                self.outcome(self.start(), "failed", "trial.error.ports")
            launch.assert_not_called()

    def test_copy_excludes_saves_api_configuration_and_hardlinks(self):
        root = self.e.install_dir
        exe = root.joinpath(*instance.EXE_REL)
        (root / "Engine").mkdir(parents=True, exist_ok=True)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"test data only")
        with self.assertRaises(jobs.JobFailed):
            list(trial._installation(root.resolve(), lambda: None))
        header = b"MZ" + bytes(58) + (64).to_bytes(4, "little") + b"PE\0\0\x64\x86" + bytes(16) + b"\x02\0\x0b\x02"
        exe.write_bytes(header)
        content = root / "ShooterGame" / "Content" / "Paks" / "WindowsServer"
        content.mkdir(parents=True)
        (content / "world.pak").write_bytes(b"pak")
        (exe.parent / "version.dll").write_bytes(b"proxy")
        (exe.parent / "AsaApi").mkdir()
        (exe.parent / "AsaApi" / "secret.json").write_bytes(b"secret")
        dest = self.e.tmp / "copy"
        files = list(trial._installation(root.resolve(), lambda: None))
        trial._copy_install(root.resolve(), dest, files, jobs.Job("backup_trial"))
        copied = dest.joinpath(*instance.EXE_REL)
        self.assertFalse((dest / "ShooterGame" / "Saved").exists())
        self.assertFalse((copied.parent / "version.dll").exists())
        self.assertFalse((copied.parent / "AsaApi").exists())
        self.assertFalse(exe.samefile(copied))
        copied.write_bytes(b"changed")
        self.assertEqual(exe.read_bytes(), header)
        self.assertTrue((dest / content.relative_to(root) / "world.pak").is_file())
        exe.write_bytes(b"live updated")
        with self.assertRaises(jobs.JobFailed):
            trial._copy_install(root.resolve(), self.e.tmp / "second-copy", files, jobs.Job("backup_trial"))

    def test_cleanup_rejects_replaced_root(self):
        folder = self.e.tmp / "trial-test"
        folder.mkdir()
        identity = trial._identity(folder)
        folder.rename(folder.with_name("old"))
        folder.mkdir()
        guard = folder / "must-stay"
        guard.write_text("keep")
        with self.assertRaises(jobs.JobFailed):
            trial._remove(folder, identity, self.e.tmp)
        self.assertEqual(guard.read_text(), "keep")

    @unittest.skipUnless(os.name == "nt", "Windows UDP owner check")
    def test_unrestricted_udp_binding_is_refused(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("0.0.0.0", 0))
            with self.assertRaises(jobs.JobFailed):
                trial._check_binding(os.getpid(), sock.getsockname()[1])


if __name__ == "__main__":
    unittest.main()
