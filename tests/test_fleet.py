"""Real TLS round trips on loopback, with a temporary studio and fake game server."""
import json
import os
import secrets
import socket
import ssl
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_fakes import Env  # noqa: E402

from app import fleet as f  # noqa: E402
from app import services  # noqa: E402
from app.backups import BackupService  # noqa: E402
from app.web.router import ApiError, Request, match  # noqa: E402


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Restrictions(unittest.TestCase):
    def test_allowed_addresses(self):
        for addr in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "169.254.0.1", "example.org",
                     "192.0.2.3", "100.128.0.1", "172.32.0.1", "[::]", "010.0.0.1", "10.0.0.1:8515"):
            self.assertFalse(f._address(addr, False), addr)
        for addr in ("192.168.3.1", "10.10.0.8", "172.16.0.2", "100.80.1.1"):
            self.assertTrue(f._address(addr, False))
            self.assertFalse(f._address(addr, True))

    def test_without_psk_no_plaintext_fallback(self):
        with patch.object(f.ssl, "HAS_PSK", False, create=True):
            fleet = f.FleetService(None, None, None, Path("."), sim=True)
            self.assertFalse(fleet.describe()["supported"])
            with self.assertRaises(ApiError):
                fleet.host(True, "127.0.0.1", 8515)
            self.assertIsNone(fleet.listener)


def _profile_available():
    """Probe the real user store before deciding how to test the protocol."""
    try:
        protected = f._dpapi(b"studio-test")
    except OSError:
        return False
    return f._dpapi(protected, decrypt=True) == b"studio-test"


@unittest.skipUnless(os.name == "nt" and getattr(ssl, "HAS_PSK", False), "Windows with TLS-PSK")
class WindowsCredentials(unittest.TestCase):
    def setUp(self):
        env = Env()
        self.addCleanup(env.cleanup)
        self.node = f.FleetService(None, None, None, env.data, sim=True)
        self.addCleanup(self.node.stop)

    def assert_closed(self):
        port = free_port()
        with self.assertRaises(ApiError) as err:
            self.node.host(True, "127.0.0.1", port)
        self.assertEqual(err.exception.code, "fleet_storage")
        self.assertIsNone(self.node.listener)
        self.assertFalse(self.node.cfg["enabled"])
        self.assertFalse(self.node.path.exists())
        with socket.socket() as check:
            check.bind(("127.0.0.1", port))

    def test_storage_error_never_leaves_a_listener_or_plaintext(self):
        with patch.object(f, "_dpapi", side_effect=OSError("profile unavailable")):
            self.assert_closed()

    def test_native_user_profile(self):
        if not _profile_available():
            self.assert_closed()
            self.skipTest("No user DPAPI profile. Failure closed, native round trip unavailable.")
        self.node.host(True, "127.0.0.1", free_port())
        stored = self.node.path.read_bytes()
        self.assertNotIn(self.node.cfg["instance"].encode(), stored)
        record = json.loads(f._dpapi(stored, decrypt=True))
        self.assertEqual(record, {"schema": 2, "payload": self.node.cfg})
        self.assertNotIn("clients", record)
        self.assertNotIn("sim", record)


@unittest.skipUnless(getattr(ssl, "HAS_PSK", False), "requires Python 3.13+ and TLS-PSK")
class FleetTests(unittest.TestCase):
    def setUp(self):
        self.e = e = Env()
        self.addCleanup(e.cleanup)
        self.bk = BackupService(e.manager, e.store, data_dir=e.data, jobs=e.jobs, bus=e.bus, min_free_bytes=0)
        if os.name == "nt" and not _profile_available():
            # A service account may lack a DPAPI profile. Exercise real TLS,
            # authorization and file IO using test-only opaque storage handles.
            # WindowsCredentials tests the actual system service independently.
            records = {}

            def test_store(raw, decrypt=False):
                if decrypt:
                    if raw not in records:
                        raise OSError("unknown test handle")
                    return records[raw]
                handle = secrets.token_bytes(32)
                records[handle] = raw
                return handle

            stub = patch.object(f, "_dpapi", test_store)
            stub.start()
            self.addCleanup(stub.stop)
        self.a, self.b = self.node("agent"), self.node("client")
        self.sid = e.sid
        self.port = free_port()
        self.a.host(True, "127.0.0.1", self.port)

    def node(self, folder):
        node = f.FleetService(self.e.manager, self.e.store, self.bk, self.e.tmp / folder, sim=True)
        self.addCleanup(node.stop)
        return node

    def pair(self, role="control"):
        code = self.a.invite(role)["code"]
        self.b.pair("Server A", "PC B", code)
        return self.b.describe()["peers"][0]["id"]

    def action(self, name):
        return {"action": name, "server_id": self.sid, "confirm": True}

    @unittest.skipUnless(os.name == "nt", "Windows user storage")
    def test_legacy_migration_and_unknown_schema_fail_closed(self):
        self.a.stop()
        original = {**self.a.cfg, "enabled": False}
        self.a.path.write_bytes(f._dpapi(json.dumps(original).encode()))
        new = self.node("agent")
        self.assertFalse(new.storage_error)
        self.assertEqual(new.cfg, original)
        new._commit(enabled=False)
        saved = json.loads(f._dpapi(new.path.read_bytes(), decrypt=True))
        self.assertNotIn("sim", saved)  # 2.1 requires this field at the top level
        self.assertEqual(saved["payload"], original)
        self.assertEqual(self.node("agent").cfg, original)
        saved["schema"] = 999
        self.a.path.write_bytes(f._dpapi(json.dumps(saved).encode()))
        unknown = self.node("agent")
        self.assertTrue(unknown.storage_error)
        self.assertFalse(unknown.cfg["enabled"])

    def test_local_store_failure_aborts_pending_host_grant(self):
        code = self.a.invite("control")["code"]
        with patch.object(self.b, "_commit", side_effect=f._error("storage", 503)), self.assertRaises(ApiError):
            self.b.pair("Server A", "PC B", code)
        self.assertEqual(self.b.describe()["peers"], [])
        self.assertEqual(self.a.describe()["host"]["clients"], [])
        self.assertIsNone(self.a.invitation)
        with self.assertRaises(ApiError):
            self.b.pair("Server A", "PC B", code)

    def test_host_commit_failure_rolls_back_client(self):
        code = self.a.invite("read")["code"]
        with patch.object(self.a, "_commit", side_effect=f._error("storage", 503)), self.assertRaises(ApiError):
            self.b.pair("Server A", "B", code)
        self.assertFalse(self.b.cfg["peers"])
        self.assertFalse(self.a.cfg["clients"])

    def test_pending_grant_cannot_read_or_operate_and_expires(self):
        code = self.a.invite("control")["code"]
        _, host, port, role, identity, key = code.split("|")
        sender = {"id": identity, "address": host, "port": int(port), "secret": key}
        pending = f._rpc(sender, {"op": "prepare", "name": "B", "role": role, "instance": self.b.cfg["instance"]})
        peer = {**sender, **pending}
        with self.assertRaises(ApiError):
            f._rpc(peer, {"op": "status"})
        with self.assertRaises(ApiError):
            f._rpc(peer, {"op": "action", "nonce": secrets.token_hex(16),
                          **self.action("start"), "countdown_min": 0})
        self.assertFalse(self.e.manager.calls)
        self.a.invitation["deadline"] = time.monotonic() - 1
        with self.assertRaises(ApiError):
            f._rpc(peer, {"op": "activate"})
        self.assertFalse(self.a.cfg["clients"])

    def test_lost_activation_response_recovers_by_read_only_status(self):
        rpc = f._rpc
        ops = []

        def lost(peer, payload):
            ops.append(payload["op"])
            response = rpc(peer, payload)
            if payload["op"] == "activate":
                raise f._error("timeout", 504)
            return response

        with patch.object(f, "_rpc", side_effect=lost):
            ident = self.pair("read")
        self.assertIn(ident, self.a.cfg["clients"])
        self.assertEqual(ops, ["prepare", "activate", "status"])

    def test_new_servers_are_private_and_restrictions_cannot_expand(self):
        from app import config_store as cs
        scope = {"servers": [self.sid], "actions": ["backup"], "hours": 1}
        self.b.pair("A", "B", self.a.invite("control", scope)["code"])
        ident = self.b.describe()["peers"][0]["id"]
        other = cs.new_server("Private", "ScorchedEarth_WP", self.e.iid, 7787, 27028)
        self.e.store.update(lambda cfg: cfg["servers"].append(other))
        status = self.b.query(ident)
        self.assertEqual([s["id"] for s in status["servers"]], [self.sid])
        self.assertEqual(status["servers"][0]["allowed_actions"], ["backup"])
        with self.assertRaises(ApiError):
            self.b.query(ident, {**self.action("backup"), "server_id": other["id"]})
        with self.assertRaises(ApiError):
            self.b.query(ident, self.action("start"))
        with self.assertRaises(ApiError):
            self.a.restrict(ident, {**scope, "actions": ["start"]})
        with self.assertRaises(ApiError):
            self.a.restrict(ident, {**scope, "servers": [self.sid, other["id"]]})
        before = self.a.cfg["clients"][ident]["scope"]["expires"]
        self.a.restrict(ident, {**scope, "actions": [], "hours": 0})
        self.assertEqual(self.a.cfg["clients"][ident]["scope"]["expires"], before)
        self.assertEqual(self.b.query(ident)["servers"][0]["allowed_actions"], [])
        with self.assertRaises(ApiError):
            self.b.query(ident, self.action("backup"))
        self.a.cfg["clients"][ident]["scope"]["expires"] = int(time.time()) - 1
        self.assertTrue(self.a.describe()["host"]["clients"][0]["expired"])
        with self.assertRaises(ApiError):
            self.b.query(ident)
        self.assertFalse(self.e.manager.calls)

    def test_pending_peer_is_hidden_and_cannot_be_forgotten(self):
        rpc = f._rpc

        def check(peer, body):
            if body["op"] == "activate":
                self.assertEqual(self.b.describe()["peers"], [])
                with self.assertRaises(ApiError):
                    self.b.remove("peers", peer["id"])
                with self.assertRaises(ApiError):
                    self.b.query(peer["id"])
                self.assertTrue(self.a.describe()["host"]["pairing"])
            return rpc(peer, body)

        with patch.object(f, "_rpc", side_effect=check):
            ident = self.pair()
        self.assertIn(ident, self.b.cfg["peers"])
        self.assertFalse(self.a.describe()["host"]["pairing"])

    def test_revocation_enforced_even_when_disk_is_full(self):
        ident = self.pair()
        with patch.object(self.a, "_commit", side_effect=f._error("storage", 503)):
            with self.assertRaises(ApiError) as err:
                self.a.restrict(ident, {"servers": [self.sid], "actions": [], "hours": 0})
            self.assertEqual(err.exception.code, "fleet_unsaved")
            self.assertTrue(self.a.describe()["host"]["unsaved"])
            with self.assertRaises(ApiError):
                self.b.query(ident, self.action("start"))
            with self.assertRaises(ApiError):
                self.a.remove("clients", ident)
            with self.assertRaises(ApiError):
                self.b.query(ident)
            with self.assertRaises(ApiError):
                self.a.host(False)
            self.assertFalse(self.a.describe()["host"]["enabled"])
        with patch.object(services, "fleet", self.a):
            f.fleet_retry(None)
        self.assertFalse(self.a.describe()["host"]["unsaved"])
        self.assertFalse(self.a.cfg["clients"])

    def test_scope_must_be_explicit_valid_and_match_role(self):
        scope = {"servers": [self.sid], "actions": ["backup"], "hours": 1}
        for changes in ({"servers": []}, {"servers": ["missing"]}, {"hours": True}, {"actions": ["rcon"]},
                        {"actions": ["start", "start"]}, {"actions": []}, {"extra": True}):
            with self.assertRaises(ApiError):
                self.a.invite("control", {**scope, **changes})
        with self.assertRaises(ApiError):
            self.a.invite("read", scope)

    def test_actual_status_control_and_revoke(self):
        ident = self.pair()
        self.e.manager.rt[self.sid] = {"state": "stopped", "secret": "never return this", "log": "private"}
        snap = self.b.query(ident)
        self.assertNotIn("private", json.dumps(snap))
        self.assertNotIn("secret", json.dumps(snap))
        self.assertEqual(len(snap["servers"]), 1)
        backup = self.b.query(ident, self.action("backup"))
        self.assertTrue(self.e.jobs.get(backup["job"]["id"]).wait(10))
        self.assertTrue(self.bk.list(self.sid)["backups"][0]["protected"])
        self.b.query(ident, self.action("start"))
        self.assertTrue(self.e.manager.is_running(self.sid))
        self.b.query(ident, {**self.action("stop"), "countdown_min": 5})
        self.assertEqual(self.e.manager.calls[-1][2]["countdown_min"], 5)
        self.assertFalse(self.e.manager.is_running(self.sid))
        self.assertEqual(len(self.b.query(ident)["jobs"]), 3)
        self.assertNotIn("result", json.dumps(self.b.query(ident)))
        self.a.remove("clients", ident)
        with self.assertRaises(ApiError):
            self.b.query(ident, self.action("start"))
        self.assertFalse(self.e.manager.is_running(self.sid))
        self.b.remove("peers", ident)
        self.assertEqual(self.b.describe()["peers"], [])

    def test_invite_expiry_replay_role_and_cancel(self):
        code = self.a.invite("read")["code"]
        with self.assertRaises(ApiError):
            self.b.pair("A", "B", code.replace("|read|", "|control|"))
        self.a.invitation["deadline"] = time.monotonic() - 1
        with self.assertRaises(ApiError):
            self.b.pair("A", "B", code)
        code = self.a.invite("read")["code"]
        with patch.object(services, "fleet", self.a):
            f.fleet_cancel_invite(None)
        with self.assertRaises(ApiError):
            self.b.pair("A", "B", code)
        code = self.a.invite("read")["code"]
        self.b.pair("A", "B", code)
        with self.assertRaises(ApiError):
            self.node("second").pair("A", "C", code)
        self.assertEqual(self.a.describe()["host"]["invite_until"], 0)

    def test_read_only_enforced_on_both_sides(self):
        ident = self.pair("read")
        self.assertTrue(self.b.query(ident)["servers"])
        with self.assertRaises(ApiError):
            self.b.query(ident, self.action("start"))
        peer = self.b.cfg["peers"][ident]
        with self.assertRaises(ApiError):
            f._rpc(peer, {"op": "action", "nonce": secrets.token_hex(16),
                          **self.action("start"), "countdown_min": 0})
        self.assertFalse(self.e.manager.calls)

    def test_invalid_actions_and_nonce_replay(self):
        ident = self.pair()
        peer = self.b.cfg["peers"][ident]
        for extra in ({"action": "rcon"}, {"action": "kill"}, {"confirm": 1}, {"confirm": False},
                      {"countdown_min": -1}, {"countdown_min": True}, {"server_id": "../bad"},
                      {"server_id": "missing"}, {"allow_kill": True}):
            with self.assertRaises(ApiError):
                f._rpc(peer, {"op": "action", "nonce": secrets.token_hex(16),
                              **self.action("start"), "countdown_min": 0, **extra})
        self.assertFalse(self.e.manager.calls)
        msg = {"op": "action", "nonce": secrets.token_hex(16), **self.action("start"), "countdown_min": 0}
        f._rpc(peer, msg)
        self.e.manager.running.clear()
        with self.assertRaises(ApiError):
            f._rpc(peer, msg)
        self.assertEqual(self.e.manager.names().count("start"), 1)

    def test_plaintext_wrong_keys_and_shutdown(self):
        ident = self.pair()
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(b"GET /api/app HTTP/1.1\r\n\r\n")
            try:
                self.assertNotIn(b"HTTP", sock.recv(256))
            except ConnectionResetError:
                pass
        peer = self.b.cfg["peers"][ident]
        with self.assertRaises(ApiError):
            f._rpc({**peer, "secret": secrets.token_urlsafe(32)}, {"op": "status"})
        self.assertTrue(self.b.query(ident)["servers"])
        self.a.host(False)
        self.assertIsNone(self.a.lookup(None, "unknown"))
        self.assertFalse(self.a.describe()["host"]["online"])
        with self.assertRaises(ApiError):
            self.b.query(ident)
        self.assertFalse(self.e.manager.calls)

    def test_two_hosts_independent(self):
        first = self.pair()
        other = self.node("other")
        other.host(True, "127.0.0.1", free_port())
        self.b.pair("C", "B", other.invite("read")["code"])
        second = self.b.describe()["peers"][1]["id"]
        self.assertTrue(self.b.query(first)["servers"])
        self.assertTrue(self.b.query(second)["servers"])
        self.a.stop()
        with self.assertRaises(ApiError):
            self.b.query(first)
        self.assertTrue(self.b.query(second)["servers"])
        self.assertFalse(self.b.query(second)["jobs"])

    def test_routes_redaction_and_storage(self):
        ident = self.pair()
        for node in (self.a, self.b):
            with patch.object(services, "fleet", node):
                fn, params, _ = match("GET", "/api/fleet")
                view = fn(Request(method="GET", path="/api/fleet", params=params))
                self.assertNotIn("secret", json.dumps(view))
                self.assertNotIn(self.a.cfg["clients"][ident]["secret"], json.dumps(view))
        if os.name == "nt":
            self.assertNotIn(self.a.cfg["clients"][ident]["secret"].encode(), self.b.path.read_bytes())
            self.assertTrue(self.node("client").query(ident)["servers"])
            self.b.path.write_bytes(b"bad")
            broken = self.node("client")
            with self.assertRaises(ApiError):
                broken.describe()
            self.assertIsNone(broken.listener)
            self.assertEqual(self.b.path.read_bytes(), b"bad")

    def test_bad_host_and_no_arbitrary_destinations(self):
        with patch.object(f, "_rpc") as rpc:
            for address in ("0.0.0.0", "192.168.0.5", "localhost", "::1", "example.org"):
                with self.assertRaises(ApiError):
                    self.a.host(True, address, 8515)
                with self.assertRaises(ApiError):
                    self.b.pair("A", "B", self.a.invite("control")["code"].replace("127.0.0.1", address))
            rpc.assert_not_called()
        for port in (None, -1, "8515", 1024, 65536, False):
            with self.assertRaises(ApiError):
                self.a.host(True, "127.0.0.1", port)
        self.assertEqual(self.a.describe()["host"]["port"], self.port)
