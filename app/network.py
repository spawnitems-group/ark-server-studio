"""network.py - connectivity helpers for ASA servers (ENGINE-B).

* LAN addresses (all private IPv4 of this PC, default-route address first)
* public IP via several HTTPS providers with fallbacks and caching
* CGNAT / double-NAT detection (public IP range + best-effort UPnP router WAN IP)
* Windows firewall: program-scoped inbound UDP rule per server, one elevated call
  (one UAC prompt) via winproc.run_elevated, idempotent (delete + add), detection of
  Windows-created *block* rules for ArkAscendedServer.exe (they beat allow rules)
* "listed in the server browser?" via Wildcard's unofficial server list
  (https://cdn2.arkdedicated.com/servers/asa/unofficialserverlist.json, ~45 MB:
  stream-parsed, only matches kept, cached 2 min)
* join info: PC `open IP:Port`, console players search the exact session name.

Everything is stdlib only and import-safe on Linux; Windows-only parts are behind IS_WINDOWS.
ASA facts used (audit/03-asa-facts.md): only the UDP game port must be opened/forwarded;
QueryPort/peer port are unused; RCON must not be exposed; ASA servers do no UPnP.
"""
from __future__ import annotations

import codecs
import collections
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from . import APP_NAME
from .events import BUS, toast
from .jobs import JOBS, Job, JobFailed

_log = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"
USER_AGENT = "SpawnItemsArkServerStudio/2.0"
SERVER_LIST_URL = "https://cdn2.arkdedicated.com/servers/asa/unofficialserverlist.json"
PUBLIC_IP_PROVIDERS = ("https://api.ipify.org", "https://ifconfig.me/ip", "https://ipv4.icanhazip.com")
RULE_PREFIX = APP_NAME                 # BRANDING.md: firewall rule prefix
RULE_SEP = " \u2013 "                  # en dash, as in BRANDING.md
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_BAD_PATH_CHARS = set('"&|<>^%!\r\n')
_BLOCK_WORDS = re.compile(r"\b(block|blockieren|bloquer|bloquear|blocca|blokuj|blokkeren|blokovat|"
                          r"блокировать|engelle)\b", re.I)


# =============================================================== small HTTP helpers (injectable)
def _http_get_text(url: str, timeout: float = 6.0, max_bytes: int = 4096) -> Tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/plain"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(max_bytes).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""


def _open_stream(url: str, timeout: float = 20.0):
    """Return a binary file-like response (caller closes)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                               "Accept-Encoding": "identity"})
    return urllib.request.urlopen(req, timeout=timeout)


def _is_ipv4(s: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(s.strip()), ipaddress.IPv4Address)
    except ValueError:
        return False


def classify_ip(ip: str) -> str:
    """'loopback' | 'link_local' | 'cgnat' | 'private' | 'public' | 'invalid'."""
    try:
        a = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return "invalid"
    if a.is_loopback:
        return "loopback"
    if a.is_link_local:
        return "link_local"
    if isinstance(a, ipaddress.IPv4Address) and a in CGNAT_NET:
        return "cgnat"
    if any(a in n for n in _PRIVATE_NETS if n.version == a.version):
        return "private"
    if a.is_multicast or a.is_unspecified or a.is_reserved:
        return "invalid"
    return "public"


# =============================================================== server list stream parser
def iter_json_array(fp, chunk_size: int = 1 << 20, deadline: Optional[float] = None) -> Iterator[Any]:
    """Yield the elements of a (huge) top-level JSON array read from binary fp, one by one.

    Memory stays at ~2 chunks.  Raises ValueError on malformed data, TimeoutError past deadline.
    """
    dec = json.JSONDecoder()
    utf8 = codecs.getincrementaldecoder("utf-8")("replace")
    buf, pos, eof, started = "", 0, False, False

    need_comma = after_comma = False

    def more() -> bool:
        nonlocal buf, pos, eof
        if eof:
            return False
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("server list download took too long")
        data = fp.read(chunk_size)
        if not data:
            eof = True
            buf = buf[pos:] + utf8.decode(b"", final=True)
        else:
            buf = buf[pos:] + utf8.decode(data)
        pos = 0
        return True

    while True:
        # skip whitespace
        while True:
            while pos < len(buf) and buf[pos] in " \t\r\n":
                pos += 1
            if pos < len(buf):
                break
            if not more():
                if not started:
                    raise ValueError("empty server list")
                raise ValueError("unterminated server list")
        if not started:
            if buf[pos] != "[":
                raise ValueError("server list is not a JSON array")
            started = True
            pos += 1
            continue
        if buf[pos] == "]":
            if after_comma:
                raise ValueError("trailing comma in server list")
            return
        if need_comma:
            if buf[pos] != ",":
                raise ValueError("missing comma in server list")
            pos += 1
            need_comma, after_comma = False, True
            continue
        if buf[pos] == ",":
            raise ValueError("missing server list entry")
        try:
            obj, end = dec.raw_decode(buf, pos)
        except json.JSONDecodeError:
            if not more():
                raise ValueError("truncated server list")
            continue
        # A number can look complete at a chunk boundary, even before its exponent.
        if type(obj) in (int, float) and (end == len(buf) or buf[end] in ".eE"):
            if more():
                continue
        pos = end
        need_comma, after_comma = True, False
        yield obj


_ENTRY_KEYS = ("Name", "SessionName", "IP", "Port", "MapName", "NumPlayers", "MaxPlayers", "BuildId",
               "MinorBuildId", "PlatformType", "HasPassword", "Battleye", "ModIDs", "SessionIsPve",
               "ClusterId", "LastUpdated")


def _trim_entry(e: dict) -> dict:
    out = {k: e.get(k) for k in _ENTRY_KEYS if k in e}
    try:
        out["version"] = f"{int(e.get('BuildId'))}.{int(e.get('MinorBuildId'))}"
    except (TypeError, ValueError):
        out["version"] = None
    return out


def _name_matches(entry: dict, expected: str) -> bool:
    session = _norm_name(entry.get("SessionName"))
    return bool(expected) and (_norm_name(entry.get("Name")) == expected or session == expected
                              or (session.startswith(expected + " - (v") and session.endswith(")")))


def _norm_name(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


# =============================================================== elevated helper fallback
def _run_elevated(file: str, params: str) -> Optional[int]:
    """One UAC prompt via winproc.run_elevated (CORE): exit code, or None if the user cancelled
    UAC / not on Windows."""
    from . import winproc
    return winproc.run_elevated(file, params)


def _oem_encoding() -> str:
    if IS_WINDOWS:
        try:
            import ctypes
            return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
        except Exception:  # noqa: BLE001
            pass
    return "utf-8"


def _run_netsh(args: List[str], timeout: float = 25.0) -> Tuple[int, str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(["netsh"] + args, capture_output=True, timeout=timeout, creationflags=flags,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return -1, str(e)
    raw = (p.stdout or b"") + (p.stderr or b"")
    try:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode(_oem_encoding(), "replace")
    except LookupError:
        text = raw.decode("utf-8", "replace")
    return p.returncode, text


# =============================================================== UPnP (best effort, read-only)
def upnp_external_ip(timeout: float = 2.0) -> Optional[str]:
    """Ask the router (UPnP IGD) for its WAN IP. Read-only; None if no UPnP router answers."""
    st_list = ("urn:schemas-upnp-org:service:WANIPConnection:1", "urn:schemas-upnp-org:service:WANIPConnection:2",
               "urn:schemas-upnp-org:service:WANPPPConnection:1")
    locations: List[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.settimeout(0.3)
        try:
            for st in st_list:
                msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
                       f"MX: 1\r\nST: {st}\r\n\r\n").encode()
                s.sendto(msg, ("239.255.255.250", 1900))
            end = time.monotonic() + timeout
            while time.monotonic() < end and len(locations) < 4:
                try:
                    data, addr = s.recvfrom(4096)
                except socket.timeout:
                    continue
                m = re.search(rb"^location:\s*(\S+)", data, re.I | re.M)
                if not m:
                    continue
                loc = m.group(1).decode("ascii", "replace")
                host = urllib.parse.urlsplit(loc).hostname or ""
                if classify_ip(host) in ("private", "link_local") and loc not in locations:
                    locations.append(loc)
        finally:
            s.close()
    except OSError:
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # LAN: never via proxy
    import xml.etree.ElementTree as ET
    for loc in locations:
        try:
            with opener.open(loc, timeout=timeout) as r:
                xml = r.read(256 * 1024)
            root = ET.fromstring(xml)
            for svc in root.iter():
                if not svc.tag.endswith("service"):
                    continue
                vals = {c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in svc}
                stype = vals.get("serviceType", "")
                if "WANIPConnection" not in stype and "WANPPPConnection" not in stype:
                    continue
                ctrl = urllib.parse.urljoin(loc, vals.get("controlURL", ""))
                if urllib.parse.urlsplit(ctrl).hostname != urllib.parse.urlsplit(loc).hostname:
                    continue
                body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                        f'<u:GetExternalIPAddress xmlns:u="{stype}"/></s:Body></s:Envelope>').encode()
                req = urllib.request.Request(ctrl, data=body, method="POST", headers={
                    "Content-Type": 'text/xml; charset="utf-8"',
                    "SOAPAction": f'"{stype}#GetExternalIPAddress"'})
                with opener.open(req, timeout=timeout) as r:
                    m = re.search(rb"<NewExternalIPAddress>\s*([0-9.]+)\s*<", r.read(64 * 1024))
                if m and _is_ipv4(m.group(1).decode()):
                    return m.group(1).decode()
        except Exception as e:  # noqa: BLE001 - routers are creative
            _log.debug("upnp %s: %s", loc, e)
    return None


# =============================================================== service
class NetworkService:
    """Connectivity information and fixes. All public methods are thread-safe."""

    PUBLIC_IP_TTL = 600.0
    PUBLIC_IP_FAIL_TTL = 60.0
    LISTING_TTL = 120.0
    FIREWALL_TTL = 30.0

    def __init__(self, store, manager=None, *, sim: bool = False,
                 http_text: Optional[Callable[..., Tuple[int, str]]] = None,
                 open_stream: Optional[Callable[..., Any]] = None,
                 netsh: Optional[Callable[..., Tuple[int, str]]] = None,
                 run_elevated: Optional[Callable[[str, str], Optional[int]]] = None,
                 upnp: Optional[Callable[[], Optional[str]]] = None,
                 is_windows: Optional[bool] = None):
        self.store = store
        self._manager = manager
        self.sim = sim
        self._http_text = http_text or _http_get_text
        self._open_stream = open_stream or _open_stream
        self._netsh = netsh or _run_netsh
        self._run_elevated = run_elevated or _run_elevated
        self._upnp = upnp or upnp_external_ip
        self.is_windows = IS_WINDOWS if is_windows is None else is_windows
        self._lock = threading.RLock()
        self._pub: Dict[str, Any] = {"ip": None, "at": 0.0, "ok": False, "source": None}
        self._pub_lock = threading.Lock()
        self._wan: Dict[str, Any] = {"ip": None, "at": 0.0}
        self._wan_lock = threading.Lock()
        self._listing: Dict[str, Any] = {}
        self._listing_lock = threading.Lock()
        self._fw_cache: Dict[str, Tuple[float, dict, str]] = {}
        self._program_cache: Dict[str, Tuple[float, List[dict]]] = {}
        self._sim_rules: Dict[str, int] = {}

    # ------------------------------------------------------------------ helpers
    @property
    def manager(self):
        if self._manager is not None:
            return self._manager
        from . import services
        return services.manager

    def _server(self, sid: str) -> dict:
        return self.store.server(sid)      # KeyError if unknown

    def server_exe(self, sid: str) -> Optional[str]:
        """Absolute path of ArkAscendedServer.exe used by this server."""
        mgr = self.manager
        if mgr is not None:
            try:
                p = mgr.paths(sid)
                exe = getattr(p, "exe", None) or (p.get("exe") if isinstance(p, dict) else None)
                if exe:
                    return str(exe)
            except Exception:  # noqa: BLE001
                pass
        try:
            srv = self._server(sid)
            inst = self.store.install(srv.get("install_id"))
        except KeyError:
            return None
        root = str(inst.get("path") or "").rstrip("\\/")
        if not root:
            return None
        sep = "\\" if ("\\" in root or self.is_windows) else "/"
        return sep.join([root, "ShooterGame", "Binaries", "Win64", "ArkAscendedServer.exe"])

    # ------------------------------------------------------------------ LAN
    def lan_details(self) -> List[dict]:
        ips: Dict[str, dict] = {}
        primary = None
        for target in ("8.8.8.8", "1.1.1.1"):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    s.connect((target, 53))            # no packet is sent for UDP connect
                    primary = s.getsockname()[0]
                finally:
                    s.close()
                break
            except OSError:
                continue
        cands: List[str] = [primary] if primary else []
        try:
            for fam, _, _, _, sa in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                cands.append(sa[0])
        except OSError:
            pass
        for ip in cands:
            if not ip or ip in ips:
                continue
            kind = classify_ip(ip)
            if kind in ("loopback", "invalid", "link_local"):
                continue
            ips[ip] = {"ip": ip, "primary": ip == primary,
                       "kind": {"private": "lan", "cgnat": "vpn_or_cgnat"}.get(kind, kind)}
        return sorted(ips.values(), key=lambda d: (not d["primary"], d["kind"] != "lan", d["ip"]))

    def lan_ips(self) -> List[str]:
        return [d["ip"] for d in self.lan_details() if d["kind"] in ("lan", "public")]

    def primary_lan_ip(self) -> Optional[str]:
        ips = self.lan_ips()
        return ips[0] if ips else None

    # ------------------------------------------------------------------ public IP
    def public_ip(self, force: bool = False) -> Optional[str]:
        with self._pub_lock:
            age = time.time() - self._pub["at"]
            ttl = self.PUBLIC_IP_TTL if self._pub["ok"] else self.PUBLIC_IP_FAIL_TTL
            if not force and self._pub["at"] and age < ttl:
                return self._pub["ip"]
            ip, src = None, None
            for url in PUBLIC_IP_PROVIDERS:
                try:
                    status, text = self._http_text(url, timeout=6.0)
                except Exception as e:  # noqa: BLE001 - try the next provider
                    _log.debug("public ip via %s failed: %s", url, e)
                    continue
                cand = (text or "").strip().split()[0] if (text or "").strip() else ""
                if status == 200 and _is_ipv4(cand):
                    ip, src = cand, url
                    break
            if ip is None and self._pub["ip"]:
                ip = self._pub["ip"]               # keep the last known value when offline
                self._pub.update(at=time.time(), ok=False)
                return ip
            self._pub.update(ip=ip, at=time.time(), ok=ip is not None, source=src)
            return ip

    # ------------------------------------------------------------------ CGNAT
    def router_wan_ip(self, force: bool = False) -> Optional[str]:
        with self._wan_lock:
            if not force and self._wan["at"] and time.time() - self._wan["at"] < 600:
                return self._wan["ip"]
            try:
                ip = self._upnp()
            except Exception:  # noqa: BLE001
                ip = None
            self._wan.update(ip=ip, at=time.time())
            return ip

    def cgnat_info(self, force: bool = False) -> dict:
        """{'cgnat': True|False|None, 'status', 'key', 'text', 'public_ip', 'router_wan_ip'}"""
        pub = self.public_ip(force=force)
        wan = self.router_wan_ip(force=force)
        res = {"public_ip": pub, "router_wan_ip": wan}
        if pub and classify_ip(pub) == "cgnat":
            res.update(cgnat=True, status="cgnat", key="network.cgnat.yes",
                       text="Your internet provider shares one public IP between many customers (CGNAT). "
                            "Port forwarding cannot work - ask your provider for a public IPv4 address "
                            "or use a VPN/tunnel service.")
        elif wan and classify_ip(wan) in ("cgnat", "private"):
            res.update(cgnat=True, status="double_nat", key="network.cgnat.double_nat",
                       text="Your router itself only has a private/CGNAT address ({wan}). Friends from the "
                            "internet cannot reach the server until the upstream router or provider forwards "
                            "the port (or you get a public IPv4).")
        elif wan and pub and wan == pub:
            res.update(cgnat=False, status="ok", key="network.cgnat.no",
                       text="Your router has the public IP itself - port forwarding will work.")
        elif wan and pub and wan != pub:
            res.update(cgnat=True, status="likely", key="network.cgnat.likely",
                       text="Your router reports a different internet address ({wan}) than the internet sees "
                            "({pub}). That usually means CGNAT or a second router - port forwarding may not work.")
        else:
            res.update(cgnat=None, status="unknown", key="network.cgnat.unknown",
                       text="Could not ask the router (UPnP off). Compare the WAN/Internet IP shown in your router "
                            "with your public IP {pub}: if they differ, your provider uses CGNAT.")
        res["params"] = {"wan": wan or "", "pub": pub or ""}
        return res

    # ------------------------------------------------------------------ firewall
    @staticmethod
    def rule_name(sid: str) -> str:
        if not _SID_RE.match(str(sid)):
            raise ValueError("invalid server id")
        return f"{RULE_PREFIX}{RULE_SEP}{sid}"

    def _program_rules(self, exe: str, force: bool) -> List[dict]:
        """Cache inbound rules per executable. Servers sharing it may use different ports."""
        key = exe.lower()
        cached = self._program_cache.get(key)
        if cached and not force and time.time() - cached[0] < self.FIREWALL_TTL:
            return cached[1]
        rc, out = self._netsh(["advfirewall", "firewall", "show", "rule", "name=all", "dir=in", "verbose"],
                              timeout=40.0)
        if rc:
            return []
        rules = []
        for block in re.split(r"(?im)^(?=[ \t]*(?:regelname|rule name)\s*:)|\r?\n\s*\r?\n", out):
            fields = {}
            for line in block.splitlines():
                label, sep, value = line.partition(":")
                if sep:
                    fields[re.sub(r"[\s-]", "", label.lower())] = value.strip().lower()
            program = fields.get("programm", fields.get("program", ""))
            # Preserve block detection for other localized netsh field names.
            if not program and key in fields.values() and any(
                    _BLOCK_WORDS.fullmatch(v) for v in fields.values()):
                rules.append({"action": "block"})
                continue
            if program.removeprefix('"').removesuffix('"') != key:
                continue
            enabled = fields.get("aktiviert", fields.get("enabled"))
            direction = fields.get("richtung", fields.get("direction"))
            if enabled in ("nein", "no") or direction in ("out", "ausgehend"):
                continue
            rules.append(fields)
        self._program_cache[key] = (time.time(), rules)
        return rules

    @staticmethod
    def _allow_profiles(rule: dict, port: int) -> List[str]:
        """Profiles configured for UDP, independent of the current network category."""
        if (rule.get("aktiviert", rule.get("enabled")) not in ("ja", "yes")
                or rule.get("richtung", rule.get("direction")) not in ("eingehend", "ein", "in")
                or rule.get("aktion", rule.get("action")) not in ("zulassen", "allow")
                or rule.get("protokoll", rule.get("protocol")) != "udp"):
            return []
        unrestricted = {"any", "beliebig", "alle", "*"}
        local = rule.get("lokalerport", rule.get("lokalport", rule.get("localport")))
        if local not in unrestricted and str(port) not in [v.strip() for v in (local or "").split(",")]:
            return []
        for field in ("remoteport", "remoteip", "remoteipadresse", "lokaleipadresse", "localip", "lokaleip", "lokalesip", "lokalerip", "lokalip",
                      "interfacetypes", "schnittstellentypen", "service", "dienst", "remotecomputer",
                      "remoteuser", "localuser", "remotebenutzer", "lokalerbenutzer"):
            if field in rule and rule[field] not in unrestricted:
                return []
        if rule.get("sicherheit", rule.get("security", "notrequired")).replace(" ", "") not in (
                "notrequired", "nichterforderlich"):
            return []
        profiles = rule.get("profile", rule.get("profiles", ""))
        names = {"öffentlich": "public", "privat": "private", "domäne": "domain", "alle": "all"}
        values = [names.get(v.strip(), v.strip()) for v in profiles.split(",")]
        return values if set(values) <= {"public", "private", "domain", "all"} else []

    def firewall_status(self, sid: str, force: bool = False) -> dict:
        srv = self._server(sid)
        port = int((srv.get("ports") or {}).get("game") or 7777)
        name = self.rule_name(sid)
        base = {"supported": self.is_windows or self.sim, "rule_name": name, "port": port, "protocol": "UDP",
                "rule_present": None, "port_ok": None, "program_ok": None, "block_rules": 0,
                "program_rule_present": False, "program_rule_profiles": [],
                "checked_at": time.time(), "simulated": False}
        if not self.is_windows:
            if self.sim:
                p = self._sim_rules.get(sid)
                base.update(rule_present=p is not None, port_ok=p == port, program_ok=p is not None,
                            simulated=True)
            return base
        exe = self.server_exe(sid) or ""
        c = self._fw_cache.get(sid)
        if (c and not force and time.time() - c[0] < self.FIREWALL_TTL
                and c[1].get("port") == port and c[2] == exe):
            return {**c[1], "program_rule_profiles": list(c[1]["program_rule_profiles"])}
        rc, out = self._netsh(["advfirewall", "firewall", "show", "rule", f"name={name}", "verbose"])
        # netsh output is OEM-encoded: the en dash may come back mangled -> match on the (ASCII) id
        present = rc == 0 and re.search(rf"(?<![A-Za-z0-9_-]){re.escape(sid)}(?![A-Za-z0-9_-])", out) is not None
        base["rule_present"] = present
        if present:
            base["port_ok"] = re.search(rf"(?<![0-9]){port}(?![0-9])", out) is not None
            base["program_ok"] = bool(exe) and any(
                line.partition(":")[2].strip().strip('"').lower() == exe.lower() for line in out.splitlines())
        if exe:
            try:
                rules = self._program_rules(exe, force)
                base["block_rules"] = sum(
                    bool(_BLOCK_WORDS.fullmatch(r.get("aktion", r.get("action", ""))))
                    and r.get("protokoll", r.get("protocol", "")) not in ("tcp", "6") for r in rules)
                profiles = sorted({profile for r in rules for profile in self._allow_profiles(r, port)})
                base.update(program_rule_present=bool(profiles), program_rule_profiles=profiles)
                if profiles and not present:
                    base.update(port_ok=True, program_ok=True)
            except Exception as e:  # noqa: BLE001
                _log.debug("block rule scan failed: %s", e)
        base["ok"] = bool((base["program_rule_present"] or (present and base["port_ok"] and base["program_ok"]))
                          and not base["block_rules"])
        self._fw_cache[sid] = (time.time(), {**base, "program_rule_profiles": list(base["program_rule_profiles"])}, exe)
        return base

    def build_firewall_script(self, sids: Iterable[str], exe: str, clean_program_rules: bool) -> str:
        """cmd.exe parameter string (one elevated call). Only validated values reach it."""
        if not exe or any(ch in _BAD_PATH_CHARS for ch in exe):
            raise JobFailed("server path contains characters the firewall command cannot handle",
                            key="network.firewall.bad_path", path=exe)
        parts = []
        # Never erase unrelated rules, including TCP management restrictions.
        if clean_program_rules:
            raise JobFailed("Review blocking UDP rules in Windows Firewall.", key="network.firewall.review")
        for sid in sids:
            srv = self._server(sid)
            port = int((srv.get("ports") or {}).get("game") or 7777)
            if not 1 <= port <= 65535:
                raise JobFailed("invalid game port", key="network.firewall.bad_port", port=port)
            name = self.rule_name(sid)
            parts.append(f'netsh advfirewall firewall delete rule name="{name}" >nul 2>&1')
            label = "".join(ch for ch in str(srv.get("name") or sid) if ch not in _BAD_PATH_CHARS)[:60]
            parts.append(f'netsh advfirewall firewall add rule name="{name}" dir=in action=allow protocol=UDP '
                         f'localport={port} program="{exe}" profile=any enable=yes '
                         f'description="ARK game port of {label} (UDP {port})"')
        # /s: cmd strips exactly the outer quote pair; inner quotes survive
        return '/d /s /c "' + " & ".join(parts) + '"'

    def servers_sharing_exe(self, sid: str) -> List[str]:
        exe = (self.server_exe(sid) or "").lower()
        out = []
        for s in self.store.servers():
            if s["id"] == sid or ((self.server_exe(s["id"]) or "").lower() == exe and exe):
                out.append(s["id"])
        return out

    def create_firewall_rule(self, sid: str, job: Optional[Job] = None) -> dict:
        """Blocking: one UAC prompt. Returns the new firewall status. Raises JobFailed."""
        srv = self._server(sid)
        port = int((srv.get("ports") or {}).get("game") or 7777)
        if job:
            job.update(progress=10, step="network.firewall.step.checking", message="Checking the current rules…")
        if not self.is_windows:
            if self.sim:
                time.sleep(0.2)
                self._sim_rules[sid] = port
                return self.firewall_status(sid, force=True)
            raise JobFailed("Firewall rules can only be created on Windows", key="network.firewall.unsupported")
        exe = self.server_exe(sid)
        if not exe:
            raise JobFailed("The server is not installed yet", key="network.firewall.not_installed")
        before = self.firewall_status(sid, force=True)
        sids = self.servers_sharing_exe(sid)
        clean = bool(before.get("block_rules"))
        params = self.build_firewall_script(sids if clean else [sid], exe, clean)
        if job:
            job.update(progress=30, step="network.firewall.step.uac",
                       message="Please confirm the Windows prompt (administrator rights for this one step)…")
        try:
            rc = self._run_elevated("cmd.exe", params)
        except OSError as e:
            raise JobFailed(f"Windows refused to start the firewall command: {e}", key="network.firewall.failed",
                            code=getattr(e, "winerror", None))
        if rc is None:
            raise JobFailed("The Windows administrator prompt was cancelled - no firewall rule was created.",
                            key="network.firewall.uac_cancelled")
        if job:
            job.update(progress=80, step="network.firewall.step.verifying", message="Verifying…")
        self._program_cache.clear()
        for s in sids:
            self._fw_cache.pop(s, None)
        after = self.firewall_status(sid, force=True)
        if not after.get("rule_present"):
            raise JobFailed(f"The firewall command failed (exit code {rc}).", key="network.firewall.failed", code=rc)
        BUS.publish("network", {"firewall": after}, sid)
        return after

    def firewall_job(self, sid: str) -> Job:
        self._server(sid)                     # KeyError early
        job = JOBS.create("firewall", server_id=sid)

        def run(j: Job):
            st = self.create_firewall_rule(sid, j)
            toast("success", "network.firewall.created", "Firewall rule created for UDP port {port}.",
                  server_id=sid, port=st.get("port"))
            return {"firewall": st}
        return JOBS.run(job, run)

    # ------------------------------------------------------------------ server list
    def _wanted(self) -> Tuple[set, set]:
        names, ipports = set(), set()
        pub = self.public_ip()
        for s in self.store.servers():
            n = _norm_name(s.get("session_name") or s.get("name"))
            if n:
                names.add(n)
            port = int((s.get("ports") or {}).get("game") or 7777)
            if pub:
                ipports.add((pub, port))
        return names, ipports

    def _fetch_listing(self, names: set, ipports: set, pub: Optional[str]) -> dict:
        t0 = time.monotonic()
        by_name: Dict[str, List[dict]] = collections.defaultdict(list)
        by_ipport: Dict[Tuple[str, int], dict] = {}
        same_ip: List[dict] = []
        versions: collections.Counter = collections.Counter()
        total = 0
        fp = self._open_stream(SERVER_LIST_URL, timeout=20.0)
        try:
            for e in iter_json_array(fp, deadline=time.monotonic() + 150):
                if not isinstance(e, dict):
                    continue
                total += 1
                b, mb = e.get("BuildId"), e.get("MinorBuildId")
                if isinstance(b, int) and isinstance(mb, int):
                    versions[(b, mb)] += 1
                ip = str(e.get("IP") or "")
                try:
                    port = int(e.get("Port") or 0)
                except (TypeError, ValueError):
                    port = 0
                if (ip, port) in ipports:
                    by_ipport[(ip, port)] = _trim_entry(e)
                elif pub and ip == pub and len(same_ip) < 10:
                    same_ip.append(_trim_entry(e))
                n = _norm_name(e.get("Name"))
                sn = _norm_name(e.get("SessionName"))
                for want in names:
                    if n == want or sn == want or (sn.startswith(want + " - (v") and sn.endswith(")")):
                        if len(by_name[want]) < 25:
                            by_name[want].append(_trim_entry(e))
                        break
        finally:
            try:
                fp.close()
            except Exception:  # noqa: BLE001
                pass
        common = versions.most_common(1)
        newest = max(versions) if versions else None
        return {"at": time.time(), "names": set(names), "ipports": set(ipports), "public_ip": pub,
                "by_name": dict(by_name), "by_ipport": by_ipport, "same_ip": same_ip, "total": total,
                "common_version": f"{common[0][0][0]}.{common[0][0][1]}" if common else None,
                "newest_version": f"{newest[0]}.{newest[1]}" if newest else None,
                "seconds": round(time.monotonic() - t0, 1)}

    def listing(self, sid: str, force: bool = False) -> dict:
        srv = self._server(sid)
        port = int((srv.get("ports") or {}).get("game") or 7777)
        session = srv.get("session_name") or srv.get("name") or ""
        want_name = _norm_name(session)
        pub = self.public_ip()
        requested_at = time.time()
        with self._listing_lock:          # concurrent callers wait for one download
            c = self._listing
            fresh = c and time.time() - c.get("at", 0) < self.LISTING_TTL
            covered = c and want_name in c.get("names", ()) and (not pub or (pub, port) in c.get("ipports", ()))
            if not fresh or not covered or (force and c["at"] < requested_at):
                names, ipports = self._wanted()
                names.add(want_name)
                if pub:
                    ipports.add((pub, port))
                try:
                    self._listing = c = self._fetch_listing(names, ipports, pub)
                except Exception as e:  # noqa: BLE001
                    _log.info("server list check failed: %s", e)
                    return {"listed": None, "match": None, "entry": None, "checked_at": time.time(),
                            "error_key": "network.listing.fetch_failed",
                            "error": "Could not download the official server list. Try again in a minute.",
                            "detail": str(e)[:200]}
        entry = c["by_ipport"].get((pub, port)) if pub else None
        mismatch = bool(entry and not _name_matches(entry, want_name))
        if mismatch:
            entry = None
        named = c["by_name"].get(want_name, [])
        match = "ip_port" if entry else None
        if not entry and named:
            # same name somewhere else: it is ours only if the IP matches
            own = [e for e in named if pub and e.get("IP") == pub]
            if own and any(e.get("Port") == port for e in own):
                entry, match = next(e for e in own if e.get("Port") == port), "name_ip"
        others = [e for e in named if e is not entry and (not pub or e.get("IP") != pub)]
        running = None
        try:
            running = bool(self.manager.is_running(sid)) if self.manager is not None else None
        except Exception:  # noqa: BLE001
            pass
        # The public list can still contain a previous host on the same port.
        # Missing public IPv4 or a conflicting name gives no reliable verdict.
        verified = bool(pub and c["total"] and (entry or not mismatch))
        res = {"listed": (entry is not None) if verified else None, "name_mismatch": mismatch and not entry,
               "match": match, "entry": entry, "checked_at": c["at"],
               "public_ip": pub, "port": port, "session_name": session, "running": running,
               "same_name_elsewhere": len(others), "same_name_examples": others[:3],
               "same_ip_other_ports": [e for e in c["same_ip"] if e.get("Port") != port][:5],
               "list_size": c["total"], "common_version": c["common_version"],
               "newest_version": c["newest_version"], "hints": []}
        hints = res["hints"]
        if entry is None:
            if running is False:
                hints.append({"key": "network.listing.hint.not_running", "text": "The server is not running."})
            else:
                hints.append({"key": "network.listing.hint.wait", "text": "A freshly started server can take up "
                              "to 5 minutes until it shows up in the list."})
            if res["same_ip_other_ports"]:
                hints.append({"key": "network.listing.hint.other_port", "params": {
                    "ports": ", ".join(str(e.get("Port")) for e in res["same_ip_other_ports"])},
                    "text": "Servers with your IP are listed on other ports ({ports}) - is the game port right?"})
        else:
            if entry.get("version") and c["newest_version"] and entry["version"] != c["newest_version"] \
                    and entry["version"] != c["common_version"]:
                hints.append({"key": "network.listing.hint.outdated",
                              "params": {"yours": entry["version"], "current": c["common_version"]},
                              "text": "Your server runs version {yours}, most servers run {current}. Players with "
                                      "the newest game version cannot join - update the server."})
        if others:
            hints.append({"key": "network.listing.hint.name_taken", "params": {"count": len(others)},
                          "text": "{count} other server(s) use the same name. Console players search by name - "
                                  "pick a unique session name."})
        return res

    # ------------------------------------------------------------------ join info
    def join_info(self, sid: str, public_ip: Optional[str] = None, lan_ip: Optional[str] = None) -> dict:
        srv = self._server(sid)
        port = int((srv.get("ports") or {}).get("game") or 7777)
        pub = public_ip if public_ip is not None else self.public_ip()
        lan = lan_ip if lan_ip is not None else self.primary_lan_ip()
        session = srv.get("session_name") or srv.get("name") or ""
        plat = str(srv.get("platforms") or "ALL").upper()
        consoles = plat == "ALL" or "PS5" in plat or "XSX" in plat
        locked = bool(srv.get("server_password"))
        search = (f'Join ARK → Unofficial → Show Player Servers → Show Password Protected Servers → '
                  f'search for "{session}" and enter the game password.')
        return {"port": port, "public_ip": pub, "lan_ip": lan, "session_name": session,
                "pc": f"open {pub}:{port}" if pub and not locked else None,
                "pc_lan": f"open {lan}:{port}" if lan and not locked else None,
                "pc_key": "network.join.locked" if locked else "network.join.pc",
                "pc_params": {"name": session},
                "pc_text": search if locked else "PC players: open the console in the main menu (Tab or ~) and enter the command.",
                "password_required": bool(srv.get("server_password")),
                "consoles_allowed": consoles,
                "console_hint": (search if locked else f'Console players: Join ARK → Unofficial → enable "Show Player Servers" → search '
                                 f'exactly "{session}".') if consoles else
                                "Console players cannot join: the server only allows PC (change the platform setting).",
                "console_hint_key": ("network.join.locked" if locked else "network.join.console")
                                    if consoles else "network.join.console_blocked",
                "console_hint_params": {"name": session}}

    # ------------------------------------------------------------------ overview
    def overview(self, server_id: Optional[str] = None, force: bool = False) -> dict:
        lan = self.lan_details()
        lan_ips = [d["ip"] for d in lan if d["kind"] in ("lan", "public")]
        pub = self.public_ip(force=force)
        cg = self.cgnat_info(force=force)
        servers = self.store.servers()
        sid = server_id or (servers[0]["id"] if servers else None)
        fw_all: Dict[str, dict] = {}
        for s in servers:
            if server_id and s["id"] != server_id:
                continue
            try:
                fw_all[s["id"]] = self.firewall_status(s["id"], force=force)
            except Exception as e:  # noqa: BLE001
                fw_all[s["id"]] = {"error": str(e)}
        fw = fw_all.get(sid) or {}
        res = {"lan_ips": lan_ips, "lan": lan, "public_ip": pub, "cgnat": cg.get("cgnat"), "cgnat_detail": cg,
               "firewall": {"rule_present": fw.get("rule_present"), **fw, "servers": fw_all},
               "server_id": sid, "join": self.join_info(sid, pub, lan_ips[0] if lan_ips else None) if sid else None,
               "forward": None}
        if sid:
            srv = self._server(sid)
            port = int((srv.get("ports") or {}).get("game") or 7777)
            res["forward"] = {"protocol": "UDP", "port": port, "to_ip": lan_ips[0] if lan_ips else None,
                              "key": "network.forward.howto",
                              "text": "In your router, forward UDP port {port} to {ip}. Do NOT forward the RCON port."}
        return res
