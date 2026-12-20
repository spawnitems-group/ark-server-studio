"""Opt-in PC-to-PC management for ARK Server Studio.

The web UI/API stays on loopback. A separate TLS 1.3 PSK listener accepts one
bounded request per authenticated connection. No HTTP, proxying, shell or RCON.
Pairing uses a short-lived single-use PSK. Each paired PC gets a new random key.
Secrets live outside config exports, encrypted with the Windows user's DPAPI.
"""
from __future__ import annotations

import base64
import ctypes
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import socketserver
import ssl
import threading
import time
from pathlib import Path

from . import __version__, services
from .util import atomic_write_bytes
from .web.router import ApiError, route

_log = logging.getLogger(__name__)
DEFAULT_PORT = 8515
MAX_PCS = 24
NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in
                 ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"))
ERRORS = {"unsupported", "invalid", "busy", "offline", "disabled", "denied", "invite", "exists",
          "missing", "storage", "bind", "timeout", "failed"}
ROLES = ("read", "control")
ACTIONS = ("start", "stop", "backup")
IDENTITY = re.compile(r"[0-9a-f]{16}")
JOB_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
KEY = re.compile(r"[a-zA-Z0-9_-]{43}")
TIMEOUT = 5.0


def _error(code, status=400):
    return ApiError(status, "fleet_" + code, "fleet.error." + code)


def _require(condition, code="invalid", status=400):
    if not condition:
        raise _error(code, status)


def _name(value):
    _require(isinstance(value, str) and value.isprintable() and 1 <= len(value.strip()) <= 48)
    return value.strip()


def _address(value, sim):
    if sim:
        return value == "127.0.0.1"
    if not isinstance(value, str):
        return False
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return str(addr) == value and any(addr in net for net in NETWORKS)


def _port(value):
    return type(value) is int and 1025 <= value <= 65535


def _key_bytes(value):
    _require(isinstance(value, str) and KEY.fullmatch(value), "invite")
    return base64.urlsafe_b64decode(value + "=")


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(raw: bytes, decrypt=False) -> bytes:
    """User scope only. No fallback to a plaintext credentials file."""
    buf = ctypes.create_string_buffer(raw)
    src, dst = _Blob(len(raw), ctypes.addressof(buf)), _Blob()
    dll = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = dll.CryptUnprotectData if decrypt else dll.CryptProtectData
    # CRYPTPROTECT_UI_FORBIDDEN. No machine-wide sharing.
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise OSError("Windows credential storage unavailable")
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.memset(dst.data, 0, dst.size)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def _send(sock, obj):
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    _require(len(data) <= 256 * 1024)
    sock.sendall(len(data).to_bytes(4, "big") + data)


def _recv(sock, limit):
    deadline = time.monotonic() + TIMEOUT

    def exact(n):
        data = bytearray()
        while len(data) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            sock.settimeout(left)
            part = sock.recv(n - len(data))
            if not part:
                raise ConnectionError
            data.extend(part)
        return data

    size = int.from_bytes(exact(4), "big")
    _require(0 < size <= limit)
    obj = json.loads(exact(size).decode("utf-8"))
    _require(isinstance(obj, dict))
    return obj


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        owner = self.server.owner
        who = {}

        def credential(identity):
            if not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
                return b""
            secret = owner.lookup(self.server, identity)
            if not secret:
                return b""
            who.update(identity=identity, secret=secret)
            return _key_bytes(secret)

        self.request.settimeout(TIMEOUT)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.num_tickets = 0
        ctx.set_psk_server_callback(credential)
        try:
            with ctx.wrap_socket(self.request, server_side=True) as conn:
                if not who or not conn.session_reused:
                    return
                try:
                    msg = _recv(conn, 4096)
                    result = owner.dispatch(self.server, who["identity"], who["secret"], msg)
                except ApiError as exc:
                    result = {"error": exc.code.removeprefix("fleet_")}
                except Exception:
                    result = {"error": "failed"}
                _send(conn, result)
        except (OSError, ApiError, ValueError):
            return


class _Listener(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 12

    def __init__(self, owner, addr):
        self.owner = owner
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(addr, _Handler)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def verify_request(self, request, client_address):
        return _address(client_address[0], self.owner.sim) and self.slots.acquire(blocking=False)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def _rpc(peer, body):
    """No DNS, redirects, proxy or opportunistic downgrade. One call, no automatic retry."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    # No CA roots are loaded. Only TLS 1.3 external PSK authentication is accepted.
    ctx.set_psk_client_callback(lambda hint: (peer["id"], _key_bytes(peer["secret"])))
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
            raw.settimeout(TIMEOUT)
            raw.connect((peer["address"], peer["port"]))
            with ctx.wrap_socket(raw) as conn:
                _require(conn.session_reused, "denied", 403)
                _send(conn, body)
                result = _recv(conn, 256 * 1024)
    except TimeoutError:
        raise _error("timeout", 504) from None
    except ssl.SSLError:
        raise _error("denied", 403) from None
    except (OSError, ValueError, RecursionError):
        raise _error("offline", 502) from None
    code = result.get("error")
    if code:
        raise _error(code if isinstance(code, str) and code in ERRORS else "failed", 409)
    return result


def _job(job):
    return {"id": job.id, "kind": job.kind, "state": job.state, "server_id": job.server_id,
            "progress": getattr(job, "progress", None)}


def _safe_job(row):
    _require(isinstance(row, dict) and row.get("kind") in ACTIONS
             and row.get("state") in ("queued", "running", "done", "cancelled", "failed"), "failed")
    for field in ("id", "server_id"):
        _require(isinstance(row.get(field), str) and JOB_NAME.fullmatch(row[field]), "failed")
    pct = row.get("progress")
    _require(pct is None or (type(pct) in (float, int) and 0 <= pct <= 100), "failed")
    return {f: row.get(f) for f in ("id", "kind", "state", "server_id", "progress")}


def _server(row):
    _require(isinstance(row, dict) and isinstance(row.get("id"), str)
             and JOB_NAME.fullmatch(row["id"]), "failed")
    out = {"id": row["id"], "busy": bool(row.get("busy"))}
    for k in ("name", "state", "map"):
        out[k] = row[k][:128] if isinstance(row.get(k), str) else ""
    for k in ("players", "max_players"):
        n = row.get(k)
        out[k] = n if type(n) is int and 0 <= n <= 100000 else None
    return out


class FleetService:
    def __init__(self, manager, store, backups, data_dir, sim=False):
        self.manager, self.store, self.backups = manager, store, backups
        self.sim = bool(sim)
        self.supported = bool((os.name == "nt" or self.sim) and getattr(ssl, "HAS_PSK", False))
        self.path = Path(data_dir) / ("fleet-sim.dat" if self.sim else "fleet.dat")
        self.lock = threading.RLock()
        self.listeners = threading.Lock()
        self.listener = None
        self.invitation = None
        self.actions = {}
        self.jobs = {}
        self.storage_error = False
        self.cfg = {"enabled": False, "address": "", "port": DEFAULT_PORT,
                    "peers": {}, "clients": {}, "instance": secrets.token_hex(16)}
        if self.supported and self.path.exists() and os.name == "nt":
            try:
                _require(self.path.stat().st_size <= 256 * 1024)
                cfg = json.loads(_dpapi(self.path.read_bytes(), decrypt=True))
                _require(cfg["sim"] is self.sim and isinstance(cfg["instance"], str))
                _require(isinstance(cfg["clients"], dict) and isinstance(cfg["peers"], dict))
                self.cfg = cfg
            except Exception:
                self.storage_error = True

    def _commit(self, **changes):
        config = {**self.cfg, **changes, "sim": self.sim}
        _require(not self.storage_error, "storage", 503)
        try:
            if os.name == "nt":
                atomic_write_bytes(self.path, _dpapi(json.dumps(config).encode()))
            elif not self.sim:
                raise OSError
        except OSError:
            raise _error("storage", 503) from None
        self.cfg = config

    def _check(self):
        _require(self.supported, "unsupported", 503)
        _require(not self.storage_error, "storage", 503)

    def addresses(self):
        if self.sim:
            return ["127.0.0.1"]
        try:
            ips = [v[4][0] for v in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        except OSError:
            ips = []
        return list(dict.fromkeys(ip for ip in ips if _address(ip, False)))

    def start(self):
        if self.supported and self.cfg["enabled"] and not self.storage_error:
            try:
                self.host(True, self.cfg["address"], self.cfg["port"])
            except ApiError:
                _log.warning("Remote listener unavailable, check the selected local address and port")

    def stop(self):
        with self.listeners:
            self._shutdown()

    def _shutdown(self):
        with self.lock:
            old, self.listener = self.listener, None
            self.invitation = None
        if old is not None:
            old.shutdown()
            old.server_close()

    def host(self, enabled, address=None, port=None):
        self._check()
        _require(type(enabled) is bool)
        if enabled:
            _require(_address(address, self.sim) and address in self.addresses() and _port(port))
        with self.listeners:
            if not enabled:
                self._shutdown()
                with self.lock:
                    self._commit(enabled=False)
                return {"ok": True}
            if self.listener and self.listener.server_address == (address, port):
                return {"ok": True}
            try:
                server = _Listener(self, (address, port))
            except OSError:
                raise _error("bind", 409) from None
            try:
                with self.lock:
                    self._commit(enabled=True, address=address, port=port)
            except Exception:
                server.server_close()
                raise
            self._shutdown()
            with self.lock:
                self.listener = server
            threading.Thread(target=server.serve_forever, args=(.12,), name="studio-fleet", daemon=True).start()
        return {"ok": True}

    def describe(self):
        if self.storage_error:
            raise _error("storage", 503)
        addresses = self.addresses()
        with self.lock:
            c = self.cfg
            invite = self._pending()
            clients = [{k: row[k] for k in ("id", "name", "role")} for row in c["clients"].values()]
            peers = [{k: row[k] for k in ("id", "name", "role", "address", "port")}
                     for row in c["peers"].values()]
            return {"supported": self.supported, "sim": self.sim, "addresses": addresses, "peers": peers,
                    "host": {"enabled": c["enabled"], "address": c["address"], "port": c["port"],
                             "online": self.listener is not None, "clients": clients,
                             "invite_until": invite["expires"] if invite else 0}}

    def _pending(self):
        if self.invitation and (self.invitation["deadline"] <= time.monotonic()
                                or self.invitation["expires"] <= time.time()):
            self.invitation = None
        return self.invitation

    def invite(self, role):
        self._check()
        _require(role in ROLES)
        with self.lock:
            _require(self.listener is not None, "disabled", 409)
            _require(len(self.cfg["clients"]) < MAX_PCS, "busy", 409)
            ident, key = secrets.token_hex(8), secrets.token_urlsafe(32)
            until = int(time.time()) + 300
            self.invitation = {"id": ident, "secret": key, "role": role, "expires": until,
                               "deadline": time.monotonic() + 300}
            addr, port = self.listener.server_address
            return {"code": f"ASS1|{addr}|{port}|{role}|{ident}|{key}", "expires": until}

    def lookup(self, listener, identity):
        with self.lock:
            if self.listener is not listener:
                return None
            invite = self._pending()
            if invite and invite["id"] == identity:
                return invite["secret"]
            return self.cfg["clients"].get(identity, {}).get("secret")

    def remove(self, group, ident):
        self._check()
        with self.lock:
            items = self.cfg[group].copy()
            _require(ident in items, "missing", 404)
            del items[ident]
            self._commit(**{group: items})
            if group == "clients":
                self.jobs.pop(ident, None)
                self.actions.pop(ident, None)
            return {"ok": True}

    def dispatch(self, listener, identity, secret, msg):
        # Recheck credentials under the same lock as revoke, disable and submit.
        with self.lock:
            _require(self.listener is not None and self.listener is listener, "disabled", 409)
            current = self.lookup(listener, identity)
            _require(current and secrets.compare_digest(current, secret), "denied", 403)
            invite = self._pending()
            if invite and identity == invite["id"]:
                _require(set(msg) == {"op", "name", "instance", "role"} and msg["op"] == "pair"
                         and msg["role"] == invite["role"], "invite")
                _require(msg["instance"] != self.cfg["instance"], "exists", 409)
                _require(isinstance(msg["instance"], str) and re.fullmatch("[0-9a-f]{32}", msg["instance"]))
                name = _name(msg["name"])
                clients = self.cfg["clients"].copy()
                _require(len(clients) < MAX_PCS, "busy", 409)
                _require(all(v["name"].casefold() != name.casefold() for v in clients.values()), "exists", 409)
                new_id = secrets.token_hex(8)
                grant = {"id": new_id, "role": invite["role"], "secret": secrets.token_urlsafe(32)}
                clients[new_id] = {**grant, "name": name}
                self._commit(clients=clients)
                self.invitation = None
                _log.info("Fleet client paired (%s)", grant["role"])
                return grant

            row = self.cfg["clients"].get(identity)
            _require(row is not None, "denied", 403)
            if msg == {"op": "status"}:
                rows = []
                for s in self.store.servers():
                    sid = s["id"]
                    rt = self.manager.runtime(sid)
                    rows.append(_server({"id": sid, "name": s["name"], "map": s["map"],
                                         "state": rt.get("state"), "players": rt.get("players"),
                                         "max_players": rt.get("max_players") or s.get("player_slots"),
                                         "busy": self.manager.is_busy(sid) or self.backups.busy(sid)}))
                return {"servers": rows, "version": __version__,
                        "jobs": [_job(j) for j in self.jobs.get(identity, [])]}
            _require(row["role"] == "control", "denied", 403)
            _require(set(msg) == {"op", "action", "server_id", "confirm", "countdown_min", "nonce"}
                     and msg["op"] == "action")
            _validate_action(msg)
            nonce = msg["nonce"]
            _require(isinstance(nonce, str) and re.fullmatch("[0-9a-f]{32}", nonce))
            now = time.monotonic()
            recent = {n: ts for n, ts in self.actions.get(identity, {}).items() if now - ts < 600}
            _require(nonce not in recent and len(recent) < 60, "busy", 409)
            action = msg["action"]
            sid = msg["server_id"]
            _require(any(s["id"] == sid for s in self.store.servers()), "missing", 404)
            _require(not (self.manager.is_busy(sid) or self.backups.busy(sid)), "busy", 409)
            _require(action == "backup" or self.manager.is_running(sid) == (action == "stop"), "busy", 409)
            recent[nonce] = now
            self.actions[identity] = recent
            if action == "backup":
                job = self.backups.create(sid, label="manual", reason="fleet")
            elif action == "stop":
                job = self.manager.stop(sid, reason="fleet", countdown_min=msg["countdown_min"])
            else:
                job = self.manager.start(sid, reason="fleet")
            self.jobs[identity] = (self.jobs.get(identity, []) + [job])[-12:]
            _log.info("Fleet action %s on %s, job %s", action, sid, job.id)
            return {"job": _job(job)}

    def pair(self, name, client_name, code):
        self._check()
        name, client_name = _name(name), _name(client_name)
        _require(isinstance(code, str) and len(code) < 160, "invite")
        parts = code.strip().split("|")
        _require(len(parts) == 6 and parts[0] == "ASS1", "invite")
        _, host, port, role, identity, key = parts
        _require(_address(host, self.sim) and re.fullmatch(r"[0-9]{4,5}", port)
                 and _port(int(port)) and role in ROLES and IDENTITY.fullmatch(identity), "invite")
        _key_bytes(key)
        address = (host, int(port))

        def check_new():
            peers = self.cfg["peers"]
            _require(len(peers) < MAX_PCS, "busy", 409)
            _require(not any((p["address"], p["port"]) == address or p["name"].casefold() == name.casefold()
                             for p in peers.values()), "exists", 409)
            _require(not self.listener or self.listener.server_address != address, "exists", 409)

        with self.lock:
            check_new()
        temp = {"id": identity, "address": host, "port": int(port), "secret": key}
        try:
            grant = _rpc(temp, {"op": "pair", "name": client_name, "role": role, "instance": self.cfg["instance"]})
        except ApiError as exc:
            if exc.code == "fleet_denied":
                raise _error("invite") from None
            raise
        _require(grant.get("role") == role and isinstance(grant.get("id"), str)
                 and IDENTITY.fullmatch(grant["id"]), "invite")
        _key_bytes(grant.get("secret"))
        with self.lock:
            check_new()
            peers = self.cfg["peers"].copy()
            _require(grant["id"] not in peers, "exists", 409)
            peers[grant["id"]] = {**temp, "name": name, "role": role, "id": grant["id"], "secret": grant["secret"]}
            self._commit(peers=peers)
        return {"ok": True}

    def query(self, ident, action=None):
        self._check()
        with self.lock:
            peer = self.cfg["peers"].get(ident)
            _require(peer and _address(peer["address"], self.sim) and _port(peer["port"]), "missing", 404)
            if action is not None:
                _require(peer["role"] == "control", "denied", 403)
                _validate_action(action)
                body = {"op": "action", "action": action["action"], "server_id": action["server_id"],
                        "confirm": True, "countdown_min": action.get("countdown_min", 0),
                        "nonce": secrets.token_hex(16)}
            else:
                body = {"op": "status"}
        reply = _rpc(peer, body)
        if action is not None:
            return {"job": _safe_job(reply.get("job"))}
        _require(isinstance(reply.get("servers"), list) and isinstance(reply.get("jobs"), list)
                 and isinstance(reply.get("version"), str), "failed")
        return {"servers": [_server(s) for s in reply["servers"]], "version": reply["version"][:32],
                "jobs": [_safe_job(j) for j in reply["jobs"]]}


def _validate_action(obj):
    _require(isinstance(obj, dict) and obj.get("confirm") is True
             and obj.get("action") in ACTIONS and isinstance(obj.get("server_id"), str)
             and JOB_NAME.fullmatch(obj["server_id"]))
    countdown = obj.get("countdown_min", 0)
    _require(type(countdown) is int and countdown in (0, 1, 5, 15))


def _body(req):
    _require(isinstance(req.json, dict))
    return req.json


@route("GET", "/api/fleet")
def fleet_info(req):
    return services.require("fleet").describe()


@route("POST", "/api/fleet/host")
def fleet_host(req):
    b = _body(req)
    return services.require("fleet").host(b.get("enabled"), b.get("address"), b.get("port"))


@route("POST", "/api/fleet/invite")
def fleet_invite(req):
    return services.require("fleet").invite(_body(req).get("role"))


@route("DELETE", "/api/fleet/invite")
def fleet_cancel_invite(req):
    svc = services.require("fleet")
    with svc.lock:
        svc.invitation = None
    return {"ok": True}


@route("DELETE", "/api/fleet/clients/{id}")
def fleet_revoke(req):
    return services.require("fleet").remove("clients", req.params["id"])


@route("POST", "/api/fleet/peers")
def fleet_pair(req):
    b = _body(req)
    return services.require("fleet").pair(b.get("name"), b.get("client_name"), b.get("code"))


@route("DELETE", "/api/fleet/peers/{id}")
def fleet_forget(req):
    return services.require("fleet").remove("peers", req.params["id"])


@route("GET", "/api/fleet/peers/{id}")
def fleet_status(req):
    return services.require("fleet").query(req.params["id"])


@route("POST", "/api/fleet/peers/{id}/action")
def fleet_action(req):
    return services.require("fleet").query(req.params["id"], _body(req))
