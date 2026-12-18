import hashlib
import json
import sys
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env, FakeJob, wait_for  # noqa: E402

from app import doctor as D  # noqa: E402
from app import opsutil as U  # noqa: E402
from app.analyzer import Analyzer, exit_hex, merge_rules  # noqa: E402
from app.jobs import JobRegistry  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class AnalyzerTests(unittest.TestCase):
    def setUp(self):
        self.a = Analyzer()

    def test_data_file_complete(self):
        data = json.loads((ROOT / "data" / "known_errors.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(data["rules"]), 47)
        ids = [r["id"] for r in data["rules"]]
        self.assertEqual(len(ids), len(set(ids)))
        for r in data["rules"]:
            for k in ("pattern", "title_de", "title_en", "explain_de", "explain_en", "fix_de", "fix_en", "scope"):
                self.assertTrue(r.get(k), (r["id"], k))
        self.assertEqual(ids[-3:], ["fatal_access_violation", "fatal_generic", "steamcmd_generic_state"])
        codes = {e["code"] for e in data["exit_codes"]}
        self.assertTrue({-1073741819, -1073741795, -1073740791, -1073741515} <= codes)
        self.assertEqual(self.a.rule_count(), len(data["rules"]))

    def test_exit_codes(self):
        self.assertEqual(exit_hex(-1073741819), "0xC0000005")
        self.assertEqual(exit_hex(3221225477), "0xC0000005")
        self.assertTrue(self.a.exit_info(3221225477)["known"])
        f = self.a.analyze({}, exit_code=-1073741795)
        self.assertEqual(f[0]["id"], "exit_illegal_instruction")
        f = self.a.analyze({}, exit_code=-1073741515)
        self.assertEqual(f[0]["auto_fix"], "install_prerequisites")
        f = self.a.analyze({}, exit_code=12345)
        self.assertTrue(f[0]["id"].startswith("exit_0x"))

    def test_scopes_ranking_evidence_redaction(self):
        res = self.a.analyze({"log": ["No machine id was found",
                                      "Error querying server mods: serverUnreachable ServerAdminPassword=topsecret",
                                      "LowLevelFatalError [File:x]"],
                              "steamcmd": ["Error! App '2430930' state is 0x202 after update job."],
                              "ini:GameUserSettings": ["ActiveMapMod=0"]})
        ids = [f["id"] for f in res]
        self.assertIn("mods_curseforge_unreachable", ids)
        self.assertIn("steamcmd_disk_space", ids)
        self.assertIn("mods_activemapmod_zero", ids)
        self.assertEqual(res[-1]["severity"], "info")                 # benign last
        self.assertFalse(res[-1]["problem"])
        ev = json.dumps(res)
        self.assertNotIn("topsecret", ev)
        loc = self.a.localize(res[0], "de")
        self.assertTrue(loc["title"] and loc["fix"])

    def test_mod_in_callstack_only_for_used_mods(self):
        line = "x\\ShooterGame\\Mods\\83374\\928793\\Plugin.dll"
        f = self.a.analyze({"crashcallstack": [line]}, context={"mods": ["928793"]})
        self.assertEqual(f[0]["auto_fix"], "disable_mod:928793")
        self.assertIn("928793", f[0]["title_en"])
        f = self.a.analyze({"crashcallstack": [line]}, context={"mods": ["111111"]})
        self.assertNotIn("mod_in_callstack", [x["id"] for x in f])
        f = self.a.analyze({}, context={"mods": ["1"], "crashes_on_start": 2})
        self.assertEqual(f[0]["auto_fix"], "find_broken_mod")

    def test_merge_and_user_rules(self):
        base = {"rules": [{"id": "a", "pattern": "x"}, {"id": "fatal_generic", "pattern": "y"}]}
        out = merge_rules(base, [{"id": "b", "regex": "z", "title_en": "B"}, {"id": "a", "pattern": "q", "title_de": "A"},
                                 {"id": "bad", "pattern": "("}])
        self.assertEqual([r["id"] for r in out["rules"]], ["a", "b", "fatal_generic"])
        self.assertEqual(out["rules"][0]["pattern"], "x")
        self.assertEqual(out["rules"][0]["title_de"], "A")


class DoctorEnv(unittest.TestCase):
    def setUp(self):
        self.env = Env(with_save=False)
        self.jobs = JobRegistry()
        self.dl = []

        def downloader(url, dst, timeout=0):
            self.dl.append(url)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(b"x")
            return dst
        self.doc = D.Doctor(self.env.manager, self.env.store, data_dir=self.env.data, jobs=self.jobs, bus=self.env.bus,
                            downloader=downloader, is_windows=False)
        self.sid = self.env.sid

    def tearDown(self):
        self.env.cleanup()


class DoctorTests(DoctorEnv):
    @patch.object(D, "cert_status")
    def test_present_m02_is_not_expiry_evidence(self, status):
        self.doc.is_windows = True
        status.return_value = {"root_ca1": True, "old_m02_cert": True, "crl": {"r2m02": True, "r2m04": True}}
        result = self.doc._c_certs(None)
        self.assertEqual(result["status"], "ok")
        self.assertIsNone(result["fix"])
        status.return_value["crl"]["r2m04"] = False
        with patch.object(D, "is_windows_server", return_value=False):
            missing = self.doc._c_certs(None)
        self.assertEqual(missing["fix"]["action"], "check_crls")
        self.assertFalse(missing["fix"]["safe"])
        report = self.doc._summary(self.sid, [result, missing])
        self.assertEqual(report["summary_params"], {"ok": 1, "fail": 0, "warn": 1, "skip": 0})

    def test_firewall_missing_named_rule_is_inconclusive(self):
        from unittest.mock import Mock
        doctor, ctx = Mock(), Mock(sid="qa")
        status = {"supported": True, "port": 7779, "rule_present": False}
        doctor._svc.return_value.firewall_status.return_value = status
        result = D.Doctor._c_firewall(doctor, ctx)
        self.assertEqual(result["status"], "warn")
        self.assertIsNone(result["fix"])
        status.update(rule_present=True, port_ok=True, program_ok=True)
        self.assertEqual(D.Doctor._c_firewall(doctor, ctx)["status"], "ok")
        status.update(ok=False)
        self.assertEqual(D.Doctor._c_firewall(doctor, ctx)["status"], "warn")
        status.update(ok=True, rule_present=False, program_rule_present=True, program_rule_profiles=["Private", "Domain"])
        result = D.Doctor._c_firewall(doctor, ctx)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["params"]["profiles"], "Private, Domain")
        status.update(block_rules=1)
        self.assertEqual(D.Doctor._c_firewall(doctor, ctx)["status"], "fail")

    def test_run_checks(self):
        exe = self.env.paths.exe
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")
        self.env.manager.update_info = {"update_available": True, "installed": "1", "latest": "2"}
        self.env.server_update(server_password="pw", session_name="My 🦖 Server")
        job = self.doc.run(self.sid)
        self.assertTrue(job.wait(30))
        self.assertEqual(job.state, "done", job.error)
        checks = {c["id"]: c for c in job.result["checks"]}
        self.assertEqual(set(checks), set(D.Doctor.CHECKS))
        self.assertEqual(checks["installed"]["status"], "ok")
        self.assertEqual(checks["build"]["status"], "fail")
        self.assertEqual(checks["build"]["fix"]["action"], "update_server")
        self.assertEqual(checks["session_name"]["status"], "warn")
        self.assertEqual(checks["vcredist"]["status"], "skip")
        self.assertEqual(checks["listing"]["status"], "skip")
        for c in checks.values():
            self.assertIn(c["status"], ("ok", "warn", "fail", "skip"))
            self.assertTrue(c["title"] and c["detail"])
        self.assertEqual(self.doc.last(self.sid)["counts"], job.result["counts"])

    def test_password_same_and_mods(self):
        from app.config_store import find

        def fn(c):
            pw = c["installs"][0]["admin_password"]
            find(c, "servers", self.sid)["server_password"] = pw
        self.env.store.update(fn)
        r = self.doc.run_sync(self.sid, ["passwords"])
        self.assertEqual(r["checks"][0]["status"], "fail")
        self.assertEqual(r["checks"][0]["detail_key"], "doctor.passwords.same")

    def test_fixes_config(self):
        self.env.server_update(extra_args="-crossplay ?QueryPort=27015 -NoTransferFromFiltering", battleye=True,
                               mods=[{"id": "928793", "enabled": True}, {"id": "111111", "enabled": True}])
        r = self.doc.fix(self.sid, "rewrite_launch_args")
        self.assertTrue(r["ok"])
        self.assertEqual(self.env.store.server(self.sid)["extra_args"], "-NoTransferFromFiltering")
        self.doc.fix(self.sid, "set_nobattleye")
        self.assertFalse(self.env.store.server(self.sid)["battleye"])
        r = self.doc.fix(self.sid, "disable_mod:928793")
        self.assertTrue(r["restart_required"])
        mods = {m["id"]: m["enabled"] for m in self.env.store.server(self.sid)["mods"]}
        self.assertEqual(mods, {"928793": False, "111111": True})
        r = self.doc.fix(self.sid, "disable_missing_mods", params={"evidence": ["Failed to retrieve mod 111111"]})
        self.assertTrue(r["ok"])
        r = self.doc.fix(self.sid, "reassign_ports")
        self.assertTrue(r["ok"])
        self.assertIn("game", r["params"])
        with self.assertRaises(U.OpsError):
            self.doc.fix(self.sid, "rm_rf")

    def test_fixes_ini_and_running_guard(self):
        gus = self.env.paths.gus_ini
        gus.write_text("SessionName=Foo\nDifficultyOffset=1\n[ServerSettings]\nActiveMapMod=0\nMaxPlayers=42\n")
        self.assertTrue(self.doc.fix(self.sid, "ini_remove_activemapmod")["ok"])
        self.assertTrue(self.doc.fix(self.sid, "repair_ini_sections")["ok"])
        txt = gus.read_text()
        self.assertNotIn("ActiveMapMod", txt)
        self.assertTrue(txt.startswith("[ServerSettings]\nDifficultyOffset=1"))
        self.assertIn("[SessionSettings]\nSessionName=Foo", txt)
        self.assertTrue(list((self.env.data / "state" / "ini_history").rglob("*.ini")))
        self.doc.fix(self.sid, "sync_winlive_maxplayers")
        self.assertEqual(self.env.store.server(self.sid)["player_slots"], 42)
        self.env.manager.running.add(self.sid)
        r = self.doc.fix(self.sid, "ini_remove_activemapmod")
        self.assertEqual(r["key"], D.R["stop_first"])

    def test_delegating_fixes(self):
        self.doc.fix(self.sid, "repair_install")
        self.assertEqual(self.env.manager.calls[-1][2]["validate"], True)
        r = self.doc.fix(self.sid, "safe_mode_start")
        self.assertTrue(r["ok"])
        self.assertTrue(self.env.manager.calls[-1][2]["safe_mode"])
        r = self.doc.fix(self.sid, "start_without_asaapi")           # falls back to safe mode
        self.assertTrue(self.env.manager.calls[-1][2]["safe_mode"])
        self.assertEqual(self.doc.fix(self.sid, "install_amazon_certs")["key"], D.R["windows_only"])
        m = self.doc.fix(self.sid, "disable_plugin")
        self.assertTrue(m["manual"] and m["steps"][0])
        self.assertEqual(self.doc.fix(self.sid, "fix_map_name")["ui"], "settings")

    def test_restore_last_good_needs_confirm(self):
        from ops_fakes import make_sqlite_ark
        from app.backups import BackupService
        make_sqlite_ark(self.env.paths.save_dir / "TheIsland_WP.ark")
        bk = BackupService(self.env.manager, self.env.store, data_dir=self.env.data, jobs=self.jobs, bus=self.env.bus,
                           min_free_bytes=0)
        from app import services
        old = services.backups
        services.backups = bk
        try:
            r = self.doc.fix(self.sid, "restore_last_good_backup")
            self.assertEqual(r["key"], D.R["no_good_backup"])
            self.assertTrue(bk.create(self.sid).wait(20))
            r = self.doc.fix(self.sid, "restore_last_good_backup")
            self.assertTrue(r["needs_confirm"])
            r = self.doc.fix(self.sid, "restore_last_good_backup", confirm=True)
            self.assertTrue(self.jobs.get(r["job"]["id"]).wait(20))
            self.assertEqual(self.jobs.get(r["job"]["id"]).state, "done")
        finally:
            services.backups = old

    @patch.object(D, "_reg_get", return_value=b"root")
    @patch.object(D, "_run")
    @patch.object(D, "_elevated")
    def test_cert_german(self, elevate, run, reg):
        self.doc.is_windows = True
        section = "======= Zertifikatsperrliste 0 =======\r\nAussteller: CN=Amazon RSA 2048 {}, O=Amazon, C=US"
        run.side_effect = [(0, section.format("M02")), (0, section.format("M04"))] * 2
        self.assertEqual(self.doc._c_certs(None)["status"], "ok")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(self.doc.fix(self.sid, "install_amazon_certs")["key"], D.R["already_present"])
        self.assertFalse(self.dl)
        elevate.assert_not_called()

    @patch.object(D, "_elevated")
    @patch.object(D, "cert_status", return_value={"root_ca1": True, "crl": {"r2m02": True, "r2m04": False}})
    def test_cert_missing_crl(self, status, elevate):
        self.doc.is_windows = True
        self.assertTrue(self.doc.fix(self.sid, "install_amazon_certs")["manual"])
        status.side_effect = OSError("store")
        self.assertEqual(self.doc.fix(self.sid, "install_amazon_certs")["key"], D.R["store_unreadable"])
        elevate.assert_not_called()
        self.assertFalse(self.dl)

    @patch.object(D, "_reg_get", return_value=None)
    @patch.object(D, "_run")
    def test_cert_boundaries(self, run, reg):
        run.side_effect = [(0, "=== CRL 0 ===\nIssuer: CN=Amazon RSA 2048 M02\n"
                               "=== Certificate 1 ===\nIssuer: CN=Amazon RSA 2048 M04"),
                           (0, "=== Zertifikat 0 ===\nAntragsteller: CN=Amazon RSA 2048 M02\n" + D.AMAZON_ROOT_CA1_SHA1)]
        self.assertEqual(D.cert_status(), {"root_ca1": False, "crl": {"r2m02": True, "r2m04": False},
                                           "old_m02_cert": False})

    @patch.object(D, "_elevated", return_value=0)
    @patch.object(D, "cert_status", return_value={"root_ca1": False})
    @patch.object(D, "AMAZON_ROOT_CA1_SHA1", hashlib.sha1(b"x").hexdigest().upper())
    @patch.dict("os.environ", {"SystemRoot": "C:/Windows"})
    def test_cert_postcheck(self, status, elevate):
        self.doc.is_windows = True
        job = self.jobs.get(self.doc.fix(self.sid, "install_amazon_certs")["job"]["id"])
        self.assertTrue(job.wait(10))
        self.assertEqual(job.error_key, D.R["root_missing"])
        elevate.assert_called_once()

    @patch.object(D, "cert_status", return_value={"root_ca1": False})
    @patch.object(D, "_elevated")
    def test_cert_fix_verifies_thumbprint(self, elevate, status):
        self.doc.is_windows = True
        r = self.doc.fix(self.sid, "install_amazon_certs")
        job = self.jobs.get(r["job"]["id"])
        self.assertTrue(job.wait(10))
        self.assertEqual(job.state, "failed")
        self.assertEqual(job.error_key, D.R["verify_failed"])          # fake download != Amazon Root CA 1
        self.assertEqual(self.dl[0], D.AMAZON_ROOT_CA1_URL)

    def test_cpu_features_shape(self):
        f = D.cpu_features()
        self.assertIn("known", f)


class BisectTests(DoctorEnv):
    def test_finds_culprit(self):
        self.env.server_update(mods=[{"id": str(i), "enabled": True} for i in (101, 202, 303, 404, 505)])
        bad = "404"
        m = self.env.manager
        self.doc.start()
        self.doc.bisect.stable_s = 0.05
        self.doc.bisect.poll_s = 0.01

        def on_start(sid, kw):
            mods = kw["mods_override"]
            m.running.add(sid)

            def later():
                time.sleep(0.02)
                if mods is not None and bad in mods:
                    m.running.discard(sid)
                    m.fire("crashed", sid, {"exit_code": -1073741819})
                else:
                    m.fire("ready", sid, {})
            threading.Thread(target=later, daemon=True).start()
            return FakeJob("start", sid)
        m.on_start = on_start
        job = self.doc.fix(self.sid, "find_broken_mod")
        j = self.jobs.get(job["job"]["id"])
        self.assertTrue(j.wait(30))
        self.assertEqual(j.state, "done", j.error)
        self.assertEqual(j.result["culprit"], bad)
        mods = {x["id"]: x["enabled"] for x in self.env.store.server(self.sid)["mods"]}
        self.assertFalse(mods[bad])
        self.assertTrue(all(v for k, v in mods.items() if k != bad))
        overrides = [c[2]["mods_override"] for c in m.calls if c[0] == "start"]
        self.assertEqual(overrides[0], [])                              # vanilla first
        self.assertIsNone(overrides[-1])                                 # normal start at the end

    def test_vanilla_crash_means_not_a_mod(self):
        self.env.server_update(mods=[{"id": "101", "enabled": True}])
        m = self.env.manager
        self.doc.start()
        self.doc.bisect.poll_s = 0.01

        def on_start(sid, kw):
            threading.Timer(0.02, lambda: m.fire("crashed", sid, {"exit_code": 1})).start()
            return FakeJob("start", sid)
        m.on_start = on_start
        j = self.doc.bisect.run(self.sid)
        self.assertTrue(j.wait(30))
        self.assertEqual(j.state, "failed")
        self.assertEqual(j.error_key, D.B["vanilla_fails"])
        with self.assertRaises(U.OpsError):
            self.env.server_update(mods=[])
            self.doc.bisect.run(self.sid)


if __name__ == "__main__":
    unittest.main()
