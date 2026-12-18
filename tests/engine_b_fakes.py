"""Shared fakes for ENGINE-B tests: FakeRcon (Source RCON server in 4 behaviour styles),
FakeManager (real RconClient per server), helpers to build a ConfigStore. No network."""
import os
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.rcon import RconClient, RconConnectionError  # noqa: E402


class FakeRcon:
    """Minimal RCON server.

    style:
      'srcds'      - empty RESPONSE_VALUE before AUTH_RESPONSE, splits >4096 bodies,
                     mirrors empty type-0 packets (+ the 0x00000100 tail packet)
      'ark'        - only AUTH_RESPONSE, one packet per answer (may be > 4096),
                     silently ignores type-0 packets
      'ark_exec0'  - like ark but answers type-0 packets like an empty command
      'ark_close0' - like ark but closes the connection when it sees a type-0 packet
    """

    def __init__(self, password="secret", style="ark", idle_close=None, delay=0.0):
        self.password, self.style, self.idle_close, self.delay = password, style, idle_close, delay
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        self.commands = []
        self.connections = 0
        self.responses = {
            "ListPlayers": "0. Alice, 0002a1b2c3d4e5f60718293a4b5c6d7e\n"
                           "1. Bob, the Builder, 00021111222233334444555566667777\n"
                           "2. Zoë 🦖, 0002ffffeeeeddddccccbbbbaaaa9999\n ",
            "SaveWorld": "World Saved",
            "Big": "".join(f"line {i:05d} " + "x" * 50 + "\n" for i in range(400)),  # ~25 KB
        }
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._stop = True
        try:
            self.srv.close()
        except OSError:
            pass

    def _accept(self):
        while not self._stop:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    @staticmethod
    def _send(c, rid, typ, body: bytes):
        c.sendall(struct.pack("<iii", len(body) + 10, rid, typ) + body + b"\x00\x00")

    @staticmethod
    def _recv_exact(c, n):
        b = b""
        while len(b) < n:
            ch = c.recv(n - len(b))
            if not ch:
                raise EOFError
            b += ch
        return b

    def _client(self, c):
        authed = False
        if self.idle_close:
            c.settimeout(self.idle_close)
        try:
            while True:
                try:
                    (size,) = struct.unpack("<i", self._recv_exact(c, 4))
                except socket.timeout:
                    return  # idle -> drop connection like a real server
                data = self._recv_exact(c, size)
                rid, typ = struct.unpack("<ii", data[:8])
                body = data[8:].rstrip(b"\x00").decode("utf-8")
                if typ == 3:
                    if self.style == "srcds":
                        self._send(c, rid, 0, b"")
                    if body == self.password:
                        authed = True
                        self._send(c, rid, 2, b"")
                    else:
                        self._send(c, -1, 2, b"")
                    continue
                if not authed:
                    self._send(c, -1, 2, b"")
                    continue
                if typ == 0:
                    if self.style == "srcds":
                        self._send(c, rid, 0, b"")
                        self._send(c, rid, 0, b"\x00\x00\x00\x01\x00\x00\x00\x00")
                    elif self.style == "ark_exec0":
                        self._send(c, rid, 0, b"Server received, But no response!! ")
                    elif self.style == "ark_close0":
                        c.close()
                        return
                    continue
                self.commands.append(body)
                if self.delay:
                    time.sleep(self.delay)
                if body.startswith("Echo "):
                    out = body[5:]
                elif body == "ListPlayersEmpty":
                    out = "No Players Connected "
                else:
                    out = self.responses.get(body, "Server received, But no response!! \n ")
                raw = out.encode("utf-8")
                if self.style == "srcds":
                    for i in range(0, max(len(raw), 1), 4096):
                        self._send(c, rid, 0, raw[i:i + 4096])
                else:
                    self._send(c, rid, 0, raw)
        except (EOFError, OSError):
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass



class FakeManager:
    """Minimal Manager contract (§4): is_running, rcon, paths, on, runtime."""

    def __init__(self):
        self.running = {}
        self.clients = {}
        self.hooks = {}
        self.calls = []
        self.roots = {}

    def add(self, sid, rcon_server=None, running=True, password="secret"):
        self.running[sid] = running
        if rcon_server is not None:
            self.clients[sid] = RconClient("127.0.0.1", rcon_server.port, password, timeout=3, quiet_window=0.1)

    def is_running(self, sid):
        return self.running.get(sid, False)

    def rcon(self, sid, command, timeout=10.0):
        self.calls.append((sid, command))
        if not self.running.get(sid) or sid not in self.clients:
            raise RconConnectionError("server is not running")
        return self.clients[sid].command(command, timeout=timeout)

    def paths(self, sid):
        class P:
            pass
        p = P()
        p.root = self.roots.get(sid)
        p.exe = os.path.join(p.root, "ShooterGame", "Binaries", "Win64", "ArkAscendedServer.exe") if p.root else None
        return p

    def on(self, event, fn):
        self.hooks.setdefault(event, []).append(fn)

    def fire(self, event, sid, info=None):
        for fn in self.hooks.get(event, []):
            fn(sid, info or {})

    def close(self):
        for c in self.clients.values():
            c.close()


def make_store(tmp, servers=1, **server_kw):
    """Real ConfigStore with one install and `servers` servers. Returns (store, [sids], install_id)."""
    from pathlib import Path
    from app import config_store as cs
    st = cs.ConfigStore(Path(tmp) / "config.json")
    sids = []

    def fn(cfg):
        inst = cs.new_install(str(Path(tmp) / "ArkServer"))
        cfg["installs"].append(inst)
        for n in range(servers):
            s = cs.new_server(f"Test Server {n + 1}", "TheIsland_WP", inst["id"], 7777 + 2 * n, 27020 + n)
            s.update(server_kw)
            cfg["servers"].append(s)
            sids.append(s["id"])
        fn.iid = inst["id"]
    st.update(fn)
    return st, sids, fn.iid


def fake_http(table):
    calls = []

    def get(url, headers=None, timeout=15, data=None, method=None):
        calls.append((url, headers, data, method))
        v = table.get(url)
        if callable(v):
            return v()
        return v if v is not None else (404, None)
    get.calls = calls
    return get
