"""NetworkService tests: public IP fallbacks, CGNAT, server-list stream parsing, firewall (mocked)."""
import io
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import network as N  # noqa: E402
from app.jobs import JobFailed  # noqa: E402
from engine_b_fakes import FakeManager, make_store  # noqa: E402


def text_http(table):
    calls = []

    def get(url, timeout=6.0):
        calls.append(url)
        v = table.get(url)
        if isinstance(v, Exception):
            raise v
        return v if v is not None else (404, "")
    get.calls = calls
    return get


def entry(name, ip, port, build=101, minor=27, **kw):
    e = {"Name": name, "SessionName": f"{name} - (v{build}.{minor})", "IP": ip, "Port": port, "MapName": "TheIsland_WP",
         "NumPlayers": 1, "MaxPlayers": 20, "BuildId": build, "MinorBuildId": minor, "PlatformType": "PC+PS5+XSX+WINGDK",
         "HasPassword": False, "Battleye": 0, "ModIDs": "", "Description": "x" * 50}
    e.update(kw)
    return e


class StreamParserTests(unittest.TestCase):
    def test_numbers_and_array_separators(self):
        raw = io.BytesIO(b"[123,-4.5e+2,0]")
        self.assertEqual(list(N.iter_json_array(raw, chunk_size=1)), [123, -450, 0])
        for bad in (b"[{},]", b"[{}{}]", b"[,1]", b"[1,,2]"):
            with self.assertRaises(ValueError):
                list(N.iter_json_array(io.BytesIO(bad), chunk_size=1))

    def test_small_chunks_and_unicode(self):
        data = [entry(f"Srv {i} ü 🦖 {{[,]}}", "1.2.3.4", 7000 + i) for i in range(300)]
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        for cs in (1, 7, 64, 4096):
            out = list(N.iter_json_array(io.BytesIO(raw), chunk_size=cs))
            self.assertEqual(out, data, cs)

    def test_whitespace_empty_and_errors(self):
        self.assertEqual(list(N.iter_json_array(io.BytesIO(b"  [ ]  "))), [])
        self.assertEqual(list(N.iter_json_array(io.BytesIO(b'[\n {"a":1} ,\n {"b":2}\n]'), chunk_size=3)),
                         [{"a": 1}, {"b": 2}])
        with self.assertRaises(ValueError):
            list(N.iter_json_array(io.BytesIO(b'{"a":1}')))
        with self.assertRaises(ValueError):
            list(N.iter_json_array(io.BytesIO(b'[{"a":1}, {"b":')))
        with self.assertRaises(ValueError):
            list(N.iter_json_array(io.BytesIO(b"")))

    def test_classify(self):
        self.assertEqual(N.classify_ip("100.70.1.1"), "cgnat")
        self.assertEqual(N.classify_ip("192.168.1.10"), "private")
        self.assertEqual(N.classify_ip("8.8.8.8"), "public")
        self.assertEqual(N.classify_ip("127.0.0.1"), "loopback")
        self.assertEqual(N.classify_ip("nope"), "invalid")


class NetworkServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self.sids, self.iid = make_store(self.tmp.name, servers=2)
        self.mgr = FakeManager()
        self.mgr.add(self.sids[0], running=True)
        self.http = text_http({"https://api.ipify.org": OSError("down"),
                               "https://ifconfig.me/ip": (200, "2001:db8::1\n"),
                               "https://ipv4.icanhazip.com": (200, "203.0.113.7\n")})
        self.streams = []
        self.list_data = [entry("Someone Else", "198.51.100.1", 7777),
                          entry("Test Server 1", "203.0.113.7", 7777, minor=20),
                          entry("Test Server 2", "198.51.100.9", 7777),
                          entry("Mine Other Port", "203.0.113.7", 7790)]
        self.net = self.make()

    def make(self, **kw):
        def opener(url, timeout=20.0):
            self.streams.append(url)
            return io.BytesIO(json.dumps(self.list_data).encode())
        kw.setdefault("http_text", self.http)
        kw.setdefault("open_stream", opener)
        kw.setdefault("upnp", lambda: None)
        kw.setdefault("is_windows", False)
        return N.NetworkService(self.store, self.mgr, **kw)

    def tearDown(self):
        self.tmp.cleanup()

    def test_public_ip_fallback_and_cache(self):
        self.assertEqual(self.net.public_ip(), "203.0.113.7")          # ipify down, ifconfig gave IPv6
        n = len(self.http.calls)
        self.assertEqual(self.net.public_ip(), "203.0.113.7")
        self.assertEqual(len(self.http.calls), n)
        # all providers down -> keep last known value
        self.net._http_text = text_http({})
        self.assertEqual(self.net.public_ip(force=True), "203.0.113.7")
        net2 = self.make(http_text=text_http({}))
        self.assertIsNone(net2.public_ip())

    def test_cgnat(self):
        self.assertEqual(self.make(upnp=lambda: "203.0.113.7").cgnat_info()["status"], "ok")
        self.assertIs(self.make(upnp=lambda: "203.0.113.7").cgnat_info()["cgnat"], False)
        self.assertEqual(self.make(upnp=lambda: "100.64.3.4").cgnat_info()["status"], "double_nat")
        self.assertEqual(self.make(upnp=lambda: "198.51.100.200").cgnat_info()["status"], "likely")
        self.assertEqual(self.make().cgnat_info()["status"], "unknown")
        self.assertIsNone(self.make().cgnat_info()["cgnat"])
        cg = self.make(http_text=text_http({"https://api.ipify.org": (200, "100.80.0.1")})).cgnat_info()
        self.assertEqual((cg["status"], cg["cgnat"]), ("cgnat", True))

    def test_listing_ip_port_match_and_hints(self):
        r = self.net.listing(self.sids[0])
        self.assertTrue(r["listed"])
        self.assertEqual(r["match"], "ip_port")
        self.assertEqual(r["entry"]["version"], "101.20")
        self.assertEqual(r["common_version"], "101.27")
        self.assertIn("network.listing.hint.outdated", [h["key"] for h in r["hints"]])
        self.assertNotIn("Description", r["entry"])                 # trimmed
        # cached: second call does not download again
        self.net.listing(self.sids[0])
        self.net.listing(self.sids[1])                                # covered by the same fetch (wanted set)
        self.assertEqual(len(self.streams), 1)
        self.net.listing(self.sids[0], force=True)
        self.assertEqual(len(self.streams), 2)

    def test_listing_not_listed_name_elsewhere(self):
        r = self.net.listing(self.sids[1])                           # port 7779, name exists on another IP
        self.assertFalse(r["listed"])
        self.assertEqual(r["same_name_elsewhere"], 1)
        keys = [h["key"] for h in r["hints"]]
        self.assertIn("network.listing.hint.name_taken", keys)
        self.assertIn("network.listing.hint.not_running", keys)
        self.assertIn("network.listing.hint.other_port", keys)

    def test_listing_requires_session_at_endpoint_and_a_valid_feed(self):
        self.list_data = [entry("Previous server", "203.0.113.7", 7777)]
        result = self.net.listing(self.sids[0])
        self.assertIsNone(result["listed"])
        self.assertTrue(result["name_mismatch"])
        self.assertIsNone(result["entry"])
        self.list_data = []
        self.assertIsNone(self.net.listing(self.sids[0], force=True)["listed"])
        self.list_data = [entry("Test Server 1", "203.0.113.7", 7777)]
        offline = self.make(http_text=text_http({}))
        self.assertIsNone(offline.listing(self.sids[0])["listed"])

    def test_listing_fetch_failure(self):
        def boom(url, timeout=20.0):
            raise OSError("no internet")
        r = self.make(open_stream=boom).listing(self.sids[0])
        self.assertIsNone(r["listed"])
        self.assertEqual(r["error_key"], "network.listing.fetch_failed")

    def test_join_info(self):
        j = self.net.join_info(self.sids[0], public_ip="203.0.113.7", lan_ip="192.168.1.5")
        self.assertEqual(j["pc"], "open 203.0.113.7:7777")
        self.assertEqual(j["pc_lan"], "open 192.168.1.5:7777")
        self.assertTrue(j["consoles_allowed"])
        self.assertIn("Test Server 1", j["console_hint"])

        def fn(cfg):
            cfg["servers"][0]["platforms"] = "PC"
            cfg["servers"][0]["server_password"] = "test-password"
        self.store.update(fn)
        sid = self.store.servers()[0]["id"]
        locked = self.net.join_info(sid, "1.1.1.1", "192.168.1.5")
        self.assertFalse(locked["consoles_allowed"])
        self.assertIsNone(locked["pc"])
        self.assertIsNone(locked["pc_lan"])
        self.assertIn("Show Password Protected Servers", locked["pc_text"])
        self.assertNotIn("test-password", str(locked))

    def test_overview_shape(self):
        o = self.net.overview()
        for k in ("lan_ips", "public_ip", "cgnat", "firewall", "join"):
            self.assertIn(k, o)
        self.assertIn("rule_present", o["firewall"])
        self.assertIn("pc", o["join"])
        self.assertIsInstance(o["lan_ips"], list)

    def test_german_netsh_encodings(self):
        from app import network
        from unittest.mock import patch
        text = "Profile: \u00d6ffentlich"
        with patch.object(network.subprocess, "run") as run, patch.object(network, "_oem_encoding", return_value="cp850"):
            run.return_value.returncode = 0
            run.return_value.stderr = b""
            for encoding in ("utf-8", "cp850"):
                run.return_value.stdout = text.encode(encoding)
                self.assertEqual(network._run_netsh([]), (0, text))

    def test_sim_firewall(self):
        net = self.make(sim=True)
        self.assertFalse(net.firewall_status(self.sids[0])["rule_present"])
        st = net.create_firewall_rule(self.sids[0])
        self.assertTrue(st["rule_present"])
        self.assertTrue(st["simulated"])
        with self.assertRaises(JobFailed):
            self.make(sim=False).create_firewall_rule(self.sids[0])

    def test_rule_name_branding(self):
        from app import APP_NAME
        self.assertEqual(N.NetworkService.rule_name("s_ab12"), f"{APP_NAME} \u2013 s_ab12")
        with self.assertRaises(ValueError):
            N.NetworkService.rule_name('s_x" & calc')


class WindowsFirewallTests(unittest.TestCase):
    """Windows code paths with mocked netsh / UAC."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store, self.sids, self.iid = make_store(self.tmp.name, servers=2)

        def fn(cfg):
            cfg["installs"][0]["path"] = "C:\\Ark Servers\\Main"
        self.store.update(fn)
        self.mgr = FakeManager()
        self.rules = {}           # name -> output text
        self.block = False
        self.elevated = []

    def tearDown(self):
        self.tmp.cleanup()

    def netsh(self, args, timeout=25.0):
        if "name=all" in args:
            out = getattr(self, "inbound", "")
            if self.block:
                out = ("Rule Name:   arkascendedserver.exe\n-----\nEnabled:  Yes\nDirection: In\n"
                       "Program:   C:\\Ark Servers\\Main\\ShooterGame\\Binaries\\Win64\\ArkAscendedServer.exe\n"
                       "Action:    Block\n\n")
            return 0, out
        name = [a for a in args if a.startswith("name=")][0][5:]
        if name in self.rules:
            return 0, self.rules[name]
        return 1, "No rules match the specified criteria.\n"

    def run_elevated(self, file, params):
        self.elevated.append((file, params))
        if self.cancel:
            return None
        for sid in self.sids:
            name = N.NetworkService.rule_name(sid)
            if f'name="{name}" dir=in action=allow' in params:
                port = 7777 + 2 * self.sids.index(sid)
                self.rules[name] = (f"Rule Name: {name.replace(chr(0x2013), '?')}\nLocalPort: {port}\n"
                                    f"Program: C:\\Ark Servers\\Main\\ShooterGame\\Binaries\\Win64\\ArkAscendedServer.exe\n")
        if "delete rule name=all" in params:
            self.block = False
        return 0

    def make(self):
        self.cancel = False
        return N.NetworkService(self.store, self.mgr, http_text=text_http({}), open_stream=None, netsh=self.netsh,
                                run_elevated=self.run_elevated, upnp=lambda: None, is_windows=True)

    def test_german_program_rules(self):
        net = self.make()
        sid, other = self.sids
        exe = net.server_exe(sid)
        udp = (f"Regelname: Ark\n-----\nAktiviert: Ja\nRichtung: Eingehend\nProfile: \u00d6ffentlich\n"
               f"Programm: {exe.upper()}\nLokale IP: Beliebig\nRemote-IP: Beliebig\n"
               "Protokoll: UDP\nLokaler Port: Beliebig\nRemoteport: Beliebig\n"
               "Sicherheit: Nicht erforderlich\nAktion: Zulassen\n")
        tcp = udp.replace("UDP", "TCP")
        self.inbound = (tcp + udp).replace("\n", "\r\n")
        status = net.firewall_status(sid)
        self.assertFalse(status["rule_present"])
        self.assertTrue(status["program_rule_present"] and status["ok"])
        self.assertEqual(status["program_rule_profiles"], ["public"])
        for old, new in (("Ja", "Nein"), ("Eingehend", "Ausgehend"), ("UDP", "TCP"),
                         (".EXE", ".EXE.bak"), ("Zulassen", "Blockieren"),
                         ("Port: Beliebig", "Port: 17777"), ("Remote-IP: Beliebig", "Remote-IP: LocalSubnet"),
                         ("Remoteport: Beliebig", "Remoteport: 7777"), ("Nicht erforderlich", "Erforderlich"),
                         ("Aktiviert:", "Unbekannt:"), ("Profile:", "Sonstiges:")):
            with self.subTest(field=old):
                self.inbound = tcp + udp.replace(old, new)
                self.assertFalse(net.firewall_status(sid, force=True)["ok"])
        self.inbound = udp.replace("Port: Beliebig", "Port: 7777")
        self.assertTrue(net.firewall_status(sid, force=True)["ok"])
        self.assertFalse(net.firewall_status(other)["ok"])
        block = udp.replace("Zulassen", "Blockieren")
        self.inbound = udp + block
        self.assertFalse(net.firewall_status(sid, force=True)["ok"])
        self.inbound = udp + block.replace("Ja", "Nein")
        self.assertTrue(net.firewall_status(sid, force=True)["ok"])
        self.assertEqual(self.elevated, [])

    def test_status_create_and_cancel(self):
        net = self.make()
        st = net.firewall_status(self.sids[0])
        self.assertFalse(st["rule_present"])
        self.cancel = True
        with self.assertRaises(JobFailed) as cm:
            net.create_firewall_rule(self.sids[0])
        self.assertEqual(cm.exception.key, "network.firewall.uac_cancelled")
        self.cancel = False
        st = net.create_firewall_rule(self.sids[0])
        self.assertTrue(st["rule_present"] and st["port_ok"] and st["program_ok"])
        self.assertTrue(st["ok"])
        file, params = self.elevated[-1]
        self.assertEqual(file, "cmd.exe")
        self.assertTrue(params.startswith('/d /s /c "') and params.endswith('"'))
        self.assertIn("protocol=UDP localport=7777", params)
        self.assertIn('program="C:\\Ark Servers\\Main\\ShooterGame\\Binaries\\Win64\\ArkAscendedServer.exe"', params)
        self.assertNotIn("name=all", params)          # no block rules -> no program-wide cleanup

    def test_preserve_non_game_firewall_rules(self):
        self.block = True
        net = self.make()
        with self.assertRaises(N.JobFailed):
            net.create_firewall_rule(self.sids[0])
        self.assertFalse(self.elevated)
        self.block = False
        self.inbound = (r"Program: C:\Ark Servers\Main\ShooterGame\Binaries\Win64\ArkAscendedServer.exe"
                        "\nProtocol: TCP\nAction: Block\n")
        self.assertEqual(net.firewall_status(self.sids[0], force=True)["block_rules"], 0)

    def test_bad_path_rejected(self):
        def fn(cfg):
            cfg["installs"][0]["path"] = "C:\\Ark & Co"
        self.store.update(fn)
        net = self.make()
        with self.assertRaises(JobFailed) as cm:
            net.create_firewall_rule(self.sids[0])
        self.assertEqual(cm.exception.key, "network.firewall.bad_path")
        self.assertEqual(self.elevated, [])

    def test_job_wrapper(self):
        net = self.make()
        job = net.firewall_job(self.sids[0])
        self.assertTrue(job.wait(10))
        self.assertEqual(job.state, "done", job.error)
        self.assertTrue(job.result["firewall"]["rule_present"])
        self.cancel = True
        self.rules.clear()
        job = net.firewall_job(self.sids[0])
        job.wait(10)
        self.assertEqual((job.state, job.error_key), ("failed", "network.firewall.uac_cancelled"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
