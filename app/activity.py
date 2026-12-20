"""Bounded local operational history. Only the allowlist below crosses a restart."""
from __future__ import annotations

import json
import logging
import math
import re
import threading
from pathlib import Path

from . import util

_LOG = logging.getLogger(__name__)
KINDS = {"autopilot", "update", "validate", "install", "backup", "backup_verify", "backup_trial", "scheduled_trial",
         "mod_bisect", "update_mods", "restore", "restore_player", "start", "stop", "restart", "save"}
END = {"failed", "cancelled", "done", "interrupted"}
MAX_ROWS = 160
MAX_BYTES = 2 * 1024 * 1024
_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_STEP = re.compile(r"(?:job\.step|trial\.step|backup\.step|bisect\.step)\.[a-z_]{1,64}")


ERRORS = {"trial.error." + k for k in (
    "missing", "occupied", "install", "wrong", "world", "guard", "binding",
    "exit", "timeout", "stop", "ports", "memory", "files", "changed",
)} | {"error.occupancy_changed", "error.maintenance_changed", "error.maintenance_disk",
     "error.install_busy", "error.update_backup_unavailable", "error.stop_rcon_unreachable"}


def _ident(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _ids(values):
    return [v for v in values[:64] if _ident(v)] if isinstance(values, list) else []


def _number(value):
    return value if type(value) in (float, int) and 0 <= value <= 32503680000 and math.isfinite(value) else None


def _build(value):
    return str(value) if re.fullmatch(r"[0-9]{1,20}", str(value)) else None


def _row(data):
    if (not isinstance(data, dict) or not _ident(data.get("id")) or data.get("kind") not in KINDS
            or data.get("state") not in END | {"running"} or _number(data.get("started")) is None):
        return None
    step = str(data.get("step") or "")
    obj = {"id": data["id"], "kind": data["kind"], "state": data["state"], "started": data["started"],
           "finished": _number(data.get("finished")), "server_id": _ident(data.get("server_id")),
           "install_id": _ident(data.get("install_id")), "install_ids": _ids(data.get("install_ids")),
           "step": step if _STEP.fullmatch(step) else None}
    if data.get("error_key") in ERRORS:
        obj["error_key"] = data["error_key"]
    result = data.get("result")
    if not isinstance(result, dict):
        result = {}
    obj["result"] = {"new_buildid": _build(result.get("new_buildid")), "old_buildid": _build(result.get("old_buildid")),
                     "ready": result.get("ready") is True, "backup_ts": _number(result.get("backup_ts")),
                     "tests": _number(result.get("tests")),
                     "seconds": _number(result.get("seconds")),
                     "culprit": _build(result.get("culprit")) if data["kind"] == "mod_bisect" else None,
                     "servers_restarted": _ids(result.get("servers_restarted"))}
    if result.get("reason") in ("latest_unknown", "up_to_date"):
        obj["result"]["reason"] = result["reason"]
    if result.get("start_status") in ("online", "failed", "timeout", "stopped"):
        obj["result"]["start_status"] = result["start_status"]
    if result.get("key") in ("bisect.found", "bisect.combination", "bisect.not_reproduced", "bisect.safe"):
        obj["result"]["key"] = result["key"]
    obj["groups"] = []
    for group in (data.get("groups") or [])[:64]:
        if isinstance(group, dict) and group.get("state") in END | {"queued", "running", "skipped"}:
            obj["groups"].append({"servers": _ids(group.get("servers")), "state": group["state"],
                                  "build": _build(group.get("build"))})
    return obj


class History:
    def __init__(self, data_dir, sim):
        self.path = Path(data_dir) / "state" / ("activity-sim.json" if sim else "activity.json")
        self.lock = threading.Lock()
        self.rows = []
        self.unsaved = False
        try:
            if self.path.is_file() and not self.path.is_symlink() and self.path.stat().st_size <= MAX_BYTES:
                value = util.read_json(self.path, [])
                for data in value[:MAX_ROWS] if isinstance(value, list) else []:
                    try:
                        item = _row(data)
                    except (ValueError, KeyError, TypeError):
                        continue
                    if item:
                        if item["state"] == "running":
                            item["state"] = "interrupted"
                        for group in item["groups"]:
                            if group["state"] in ("running", "queued"):
                                group["state"] = "interrupted"
                        self.rows.append(item)
        except (OSError, ValueError, RecursionError):
            self.unsaved = True

    def record(self, job):
        if job.kind not in KINDS:
            return
        try:
            item = _row(job.to_dict())
            if item is None:
                return
            with self.lock:
                self.rows = ([item] + [v for v in self.rows if v["id"] != job.id])[:MAX_ROWS]
                if self.path.is_symlink():
                    raise OSError("history is linked")
                # Sanitized rows only contain ASCII. Bound the exact serialized
                # size as well as the number of entries for large server fleets.
                rows, used = [], 3
                for row in self.rows:
                    used += len(json.dumps(row)) + 2
                    if used > MAX_BYTES:
                        break
                    rows.append(row)
                self.rows = rows
                util.atomic_write_json(self.path, rows, indent=None)
                self.unsaved = False
        except Exception:
            self.unsaved = True
            _LOG.warning("Could not save local activity history")

    def snapshot(self):
        with self.lock:
            return {"items": list(self.rows), "unsaved": self.unsaved}
