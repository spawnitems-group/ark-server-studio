"""Shared automatic maintenance rules. Decisions use the whole affected group."""
from __future__ import annotations

import time

from . import opsutil as U

PLAYER_TTL = 60.0


def affected(servers, install_ids):
    """Include cluster neighbours of the selected installations, preserving order."""
    ids = list(dict.fromkeys(install_ids))
    # Each newly reached installation can connect a second cluster.
    while True:
        clusters = {s["cluster_id"] for s in servers if s.get("install_id") in ids and s.get("cluster_id")}
        peers = [s["install_id"] for s in servers if s.get("cluster_id") in clusters and s["install_id"] not in ids]
        if not peers:
            return ids
        ids.extend(dict.fromkeys(peers))


def occupancy(rt, now=None):
    """An initial zero, RCON failure, malformed reply or stale sample never proves emptiness."""
    checked = rt.get("players_checked_at")
    if rt.get("rcon_ok") is not True or not isinstance(checked, (int, float)):
        return None
    age = (time.time() if now is None else now) - checked
    if not 0 <= age <= PLAYER_TTL:
        return None
    count = rt.get("players")
    return count if type(count) is int and count >= 0 else None


def scope(manager, servers, iid, *, now=None, is_busy=True, exact=None):
    ids = exact if exact is not None else affected(servers, [iid])
    rows = []
    for server in servers:
        if server.get("install_id") not in ids:
            continue
        sid = server["id"]
        live = manager.is_running(sid)
        rt = U.runtime(manager, sid) if live else {}
        au = server.get("auto_update") or {}
        policy = au.get("policy", "next_restart")
        rows.append({
            "id": sid, "name": server.get("name", ""), "map": U.effective_map(server),
            "install_id": server["install_id"], "running": live, "players": occupancy(rt, now) if live else 0,
            "busy": bool(is_busy and U.is_busy(manager, sid)),
            "policy": policy, "enabled": bool(au.get("enabled")),
            "countdown_min": int(au.get("countdown_min") or 0),
            "empty_only": bool(server.get("restart_when_empty") or policy == "when_empty"),
            "before_update": bool((server.get("backup") or {}).get("before_update", True)),
        })
    return rows


def decision(rows, *, scheduled=False, only_empty=False):
    """Manual confirmation is explicit. Never broaden automatic permissions."""
    live = [r for r in rows if r["running"]]
    if any(r["busy"] for r in rows):
        return "busy"
    if any(not r["enabled"] for r in live):
        return "disabled"
    if any(r["policy"] not in ("next_restart", "when_empty", "now") for r in live):
        return "ask"
    if only_empty or any(r["empty_only"] for r in live):
        if any(r["players"] is None for r in live):
            return "unknown"
        if any(r["players"] != 0 for r in live):
            return "occupied"
    if not scheduled and any(r["policy"] == "next_restart" for r in live):
        return "scheduled"
    return "ready"


def requires_empty(rows):
    return any(r["running"] and r["empty_only"] for r in rows)
