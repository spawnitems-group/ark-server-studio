import unittest
from unittest.mock import Mock, patch, call

from app.instance import ServerRuntime
from app.rcon import RconConnectionError


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.rt = ServerRuntime("test", ".", Mock(), Mock())
        self.rt.pid = 42
        self.rt.launch = dict(rcon=27020, admin_password="test-secret")
        self.addCleanup(self.rt.close_rcon)

    def test_adopted_masked_command(self):
        launch = dict(self.rt.launch, cmdline_masked=(
            '"C:\\ASA Server\\server.exe" Map?ServerAdminPassword=******** -MultiHome="192.168.1.8"'))
        with patch.object(self.rt, "persist"), patch.object(self.rt, "set_state"):
            self.rt.attach(42, None, launch, adopted=True)
        client = self.rt.rcon_client()
        self.assertEqual(client.host, "192.168.1.8")
        self.assertTrue(client.local_only)

    def test_config_and_cache(self):
        self.rt.launch.update(extra_args="-MULTIHOME=10.1.2.3")
        old = self.rt.rcon_client()
        self.assertEqual(old.host, "10.1.2.3")
        self.rt.launch.update(cmdline='Map?SessionName="foo -MULTIHOME=10.0.0.2" -MULTIHOME=10.0.0.1')
        self.assertEqual(self.rt.rcon_client().host, "10.0.0.1")
        self.assertIsNot(old, self.rt.rcon_client())

    def test_loopback(self):
        for opts in ({}, dict(sim=True, rcon_host="10.0.0.1"),
                     dict(cmdline="-MULTIHOME=0.0.0.0"),
                     dict(safe_mode=True, extra_args="-MULTIHOME=10.0.0.1")):
            self.rt.launch = dict(rcon=27020, **opts)
            self.assertEqual(self.rt.rcon_client().host, "127.0.0.1")

    @patch("app.rcon.socket.socket")
    def test_invalid_no_leak(self, socket):
        for value in ("test-secret.example", "224.1.2.3", "255.255.255.255"):
            self.rt.launch.update(cmdline="-MULTIHOME=" + value)
            with self.assertRaises(RconConnectionError) as error:
                self.rt.rcon_client().connect()
            self.assertNotIn(value, str(error.exception))
        socket.assert_not_called()

    @patch("app.rcon.socket.socket")
    def test_reverify_before_reconnect(self, socket):
        host = "192.168.1.8"
        self.rt.launch.update(rcon_host=host)
        client = self.rt.rcon_client()
        sock = socket.return_value
        with patch.object(client, "_auth") as auth:
            client.connect()
            sock.assert_has_calls([call.bind((host, 0)), call.connect((host, 27020))])
            client.close()
            sock.bind.side_effect = OSError("address no longer local")
            with self.assertRaises(RconConnectionError):
                client.connect()
            sock.connect.assert_called_once()
            auth.assert_called_once()
