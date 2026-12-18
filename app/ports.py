"""Port allocation + conflict detection for ASA server instances (ENGINE-A).

Rules (audit/07-cluster.md §2.5, §3.3; audit/03-asa-facts.md §3):
- game port (UDP) is allocated with a step of 2 starting at 7777 (game+1 is reserved, as Wildcard's own
  official servers do), RCON (TCP) from 27020 upward with a step of 1.
- a port is only offered when it is (a) inside 1025..49151 (outside the dynamic range), (b) not configured for
  another server, (c) not inside a Windows excluded port range (Hyper-V/WSL/Docker reservations) and
  (d) bindable right now (exclusive bind on Windows; on POSIX SO_REUSEADDR so TIME_WAIT is not a false positive).
- the bind test is a "free right now" snapshot only – it is repeated right before every start.

Linux-safe: the netsh query only runs on Windows; everything else is plain sockets.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
import threading
import time
from typing import Iterable, Optional

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

GAME_START, GAME_END = 7777, 9999          # inclusive search window for game ports (step 2)
RCON_START, RCON_END = 27020, 27999        # inclusive search window for RCON ports (step 1)
MIN_PORT, DYNAMIC_START = 1025, 49152      # allocate only below the IANA dynamic range

_excl_cache: dict[str, tuple[float, list[tuple[int, int]]]] = {}
_excl_lock = threading.Lock()
_EXCL_TTL = 120.0


# ------------------------------------------------------------------ low level
def excluded_ranges(proto: str = "udp", force: bool = False) -> list[tuple[int, int]]:
    """Windows excluded port ranges (`netsh int ipv4 show excludedportrange protocol=udp|tcp`). [] elsewhere."""
    if not IS_WINDOWS:
        return []
    proto = "tcp" if proto == "tcp" else "udp"
    with _excl_lock:
        c = _excl_cache.get(proto)
        if c and not force and time.time() - c[0] < _EXCL_TTL:
            return list(c[1])
    ranges: list[tuple[int, int]] = []
    try:
        out = subprocess.run(["netsh", "int", "ipv4", "show", "excludedportrange", f"protocol={proto}"],
                             capture_output=True, text=True, timeout=8, creationflags=CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, errors="replace").stdout or ""
        ranges = parse_excluded_ranges(out)
    except Exception:  # noqa: BLE001 - netsh missing/blocked -> no info, bind test still protects
        ranges = []
    with _excl_lock:
        _excl_cache[proto] = (time.time(), ranges)
    return list(ranges)


def parse_excluded_ranges(text: str) -> list[tuple[int, int]]:
    """Parse netsh output lines like '     50000       50059' (and '  5357  5357  *' for admin ranges)."""
    out = []
    for a, b in re.findall(r"^\s*(\d{1,5})\s+(\d{1,5})\b", text or "", re.M):
        lo, hi = int(a), int(b)
        if 0 < lo <= hi <= 65535:
            out.append((lo, hi))
    return out


def in_ranges(port: int, ranges: Iterable[tuple[int, int]]) -> Optional[tuple[int, int]]:
    for lo, hi in ranges:
        if lo <= port <= hi:
            return (lo, hi)
    return None


def bind_free(port: int, kind: str = "udp", host: str = "0.0.0.0") -> bool:
    """True if we can bind the port right now. kind: 'udp' | 'tcp'."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if kind == "udp" else socket.SOCK_STREAM)
    try:
        if IS_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            # without it Windows may let us bind a port another socket already holds
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        elif not IS_WINDOWS and kind == "tcp":
            # POSIX: ignore TIME_WAIT leftovers of a just-stopped server (an active listener still fails)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, int(port)))
        if kind == "tcp":
            s.listen(1)
        return True
    except OSError:          # EADDRINUSE / WSAEADDRINUSE 10048 / WSAEACCES 10013 (excluded range)
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


# ------------------------------------------------------------------ config level
def taken_ports(servers: Iterable[dict], exclude_sid: Optional[str] = None) -> dict[int, tuple[str, str]]:
    """{port: (server_id, kind)} for every configured server except exclude_sid. Game claims game and game+1."""
    taken: dict[int, tuple[str, str]] = {}
    for s in servers or []:
        sid = s.get("id")
        if exclude_sid is not None and sid == exclude_sid:
            continue
        p = s.get("ports") or {}
        g, r = p.get("game"), p.get("rcon")
        if isinstance(g, int):
            taken.setdefault(g, (sid, "game"))
            taken.setdefault(g + 1, (sid, "game+1"))
        if isinstance(r, int):
            taken.setdefault(r, (sid, "rcon"))
    return taken


def port_problem(port, kind: str, taken: dict, excluded: list, check_bind: bool = True,
                 allow_dynamic: bool = False) -> Optional[dict]:
    """None if usable, else {"key": i18n key, "params": {...}}. kind: 'udp' | 'tcp'."""
    if not isinstance(port, int) or isinstance(port, bool):
        return {"key": "error.port_invalid", "params": {"port": port}}
    hi = 65535 if allow_dynamic else DYNAMIC_START - 1
    if not MIN_PORT <= port <= hi:
        return {"key": "error.port_out_of_range", "params": {"port": port, "min": MIN_PORT, "max": hi}}
    if port in taken:
        sid, what = taken[port]
        return {"key": "error.port_taken_by_server", "params": {"port": port, "server_id": sid, "kind": what}}
    rng = in_ranges(port, excluded)
    if rng:
        return {"key": "error.port_reserved_windows", "params": {"port": port, "range": f"{rng[0]}-{rng[1]}"}}
    if check_bind and not bind_free(port, kind):
        return {"key": "error.port_in_use", "params": {"port": port, "protocol": kind.upper()}}
    return None


def suggest(servers: Iterable[dict], exclude_sid: Optional[str] = None, check_bind: bool = True,
            prefer: Optional[dict] = None) -> dict:
    """Next free {"game", "rcon"}. `prefer` (e.g. the server's current ports) is kept when still usable."""
    servers = list(servers or [])
    taken = taken_ports(servers, exclude_sid)
    ex_u, ex_t = excluded_ranges("udp"), excluded_ranges("tcp")

    def game_ok(p):
        # p and p+1 must be free; p+1 must also not be an RCON port of the new server (checked by caller)
        return (port_problem(p, "udp", taken, ex_u, check_bind) is None
                and port_problem(p + 1, "udp", taken, ex_u, check_bind) is None)

    game = None
    if prefer and isinstance(prefer.get("game"), int) and game_ok(prefer["game"]):
        game = prefer["game"]
    if game is None:
        game = next((p for p in range(GAME_START, GAME_END + 1, 2) if game_ok(p)), None)
    if game is None:
        raise RuntimeError("no free game port")
    taken2 = dict(taken)
    taken2[game] = ("_new", "game")
    taken2[game + 1] = ("_new", "game+1")
    rcon = None
    if prefer and isinstance(prefer.get("rcon"), int) and \
            port_problem(prefer["rcon"], "tcp", taken2, ex_t, check_bind) is None:
        rcon = prefer["rcon"]
    if rcon is None:
        rcon = next((p for p in range(RCON_START, RCON_END + 1)
                     if port_problem(p, "tcp", taken2, ex_t, check_bind) is None), None)
    if rcon is None:
        raise RuntimeError("no free rcon port")
    return {"game": game, "rcon": rcon}


def check_server_ports(server: dict, servers: Iterable[dict], check_bind: bool = True) -> list[dict]:
    """Problems for one server's configured ports, right before start.

    -> [{"level": "error"|"warn", "key", "params"}]. game and rcon problems are errors; game+1 only warns
    (ASA most likely does not use the old peer port, but we keep it reserved)."""
    out: list[dict] = []
    ports = server.get("ports") or {}
    g, r = ports.get("game"), ports.get("rcon")
    taken = taken_ports(servers, server.get("id"))
    ex_u, ex_t = excluded_ranges("udp"), excluded_ranges("tcp")
    pg = port_problem(g, "udp", taken, ex_u, check_bind, allow_dynamic=True)
    if pg:
        out.append({"level": "error", **pg})
    pr = port_problem(r, "tcp", taken, ex_t, check_bind, allow_dynamic=True)
    if pr:
        out.append({"level": "error", **pr})
    if isinstance(g, int) and isinstance(r, int) and (r == g or r == g + 1):
        out.append({"level": "error", "key": "error.port_rcon_equals_game", "params": {"port": r}})
    if isinstance(g, int) and not pg:
        p1 = port_problem(g + 1, "udp", taken, ex_u, check_bind, allow_dynamic=True)
        if p1:
            out.append({"level": "warn", "key": "warn.peer_port_busy", "params": {"port": g + 1}})
    for p in (g, r):
        if isinstance(p, int) and p >= DYNAMIC_START:
            out.append({"level": "warn", "key": "warn.port_dynamic_range", "params": {"port": p}})
    return out
