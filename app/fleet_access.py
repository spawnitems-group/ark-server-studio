"""Private-LAN grants. New grants cover an explicit snapshot of server IDs."""
from __future__ import annotations

import time

ACTIONS = ("start", "stop", "backup")
DURATIONS = (0, 1, 24, 168)


def scope(servers, role, selection=None):
    """None defaults to all current servers for callers using the original local API."""
    if selection is None:
        selection = {"servers": [row["id"] for row in servers],
                     "actions": list(ACTIONS) if role == "control" else [], "hours": 0}
    if not isinstance(selection, dict) or set(selection) != {"servers", "actions", "hours"}:
        raise ValueError()
    ids, actions, hours = selection["servers"], selection["actions"], selection["hours"]
    valid = {s["id"] for s in servers}
    if not (isinstance(ids, list) and 0 < len(ids) <= len(valid) and
            all(isinstance(s, str) and s in valid for s in ids) and len(ids) == len(set(ids))):
        raise ValueError()
    if not (isinstance(actions, list) and all(a in ACTIONS for a in actions)
            and len(actions) == len(set(actions)) and bool(actions) == (role == "control")):
        raise ValueError()
    if type(hours) is not int or hours not in DURATIONS:
        raise ValueError()
    return {"servers": list(ids), "actions": list(actions), "expires": int(time.time()) + hours * 3600 if hours else 0}


def active(row):
    if "scope" not in row:
        return True  # Existing grants keep their original capabilities until restricted or revoked.
    grant = row.get("scope")
    if not isinstance(grant, dict):
        return False
    expiry = grant.get("expires")
    return (type(expiry) is int and (expiry == 0 or time.time() < expiry)
            and isinstance(grant.get("servers"), list) and isinstance(grant.get("actions"), list))


def visible(row, sid):
    return active(row) and ("scope" not in row or sid in row["scope"]["servers"])


def actions_for(row, sid):
    if not visible(row, sid) or row.get("role") != "control":
        return []
    return [a for a in ACTIONS if "scope" not in row or a in row["scope"]["actions"]]
