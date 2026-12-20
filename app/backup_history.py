"""Short local restore log. Never persist free-form error text, paths or access data."""
from __future__ import annotations

import logging
import re
import threading

from . import opsutil as U
from . import util

MAX_ROWS = 30
_LOCK = threading.RLock()
_LOG = logging.getLogger(__name__)
_PUBLIC = ("job", "time", "backup", "parts", "status", "pre_restore_backup", "pre_recovery_only",
           "error_key", "player_id", "action")
K_WRITE = U.msg("backup.error.history", "Could not save this entry to the restore history.",
                "Der Eintrag konnte nicht im Wiederherstellungsverlauf gespeichert werden.")


def _path(svc, sid):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", sid):
        raise ValueError("invalid server ID")
    return svc.data_dir / "state" / f"restores_{sid}.json"


def _rows(svc, sid):
    path = _path(svc, sid)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 512 * 1024:
        return []
    rows = util.read_json(path, [])
    if not isinstance(rows, list):
        return []
    return [r for r in rows[:MAX_ROWS] if isinstance(r, dict) and isinstance(r.get("parts"), list)
            and all(part in ("saves", "config", "cluster", "player") for part in r["parts"])
            and r.get("status") in ("stopped", "online", "failed", "unconfirmed", "interrupted")
            and isinstance(r.get("time"), (float, int)) and 0 <= r["time"] < 32503680000
            and isinstance(r.get("backup"), str) and r["backup"].startswith(sid + "~")
            and ("player_id" not in r or (isinstance(r["player_id"], str)
                                          and re.fullmatch(r"[a-f0-9]{32}|[0-9]{17}", r["player_id"])))]


def recent(svc, sid):
    try:
        with svc._guard:
            job = svc._active.get(sid)
            pending = job.id if job and job.finished is None else None
        with _LOCK:
            return [{k: row[k] for k in _PUBLIC if k in row} for row in _rows(svc, sid)
                    if row.get("status") != "interrupted" or row.get("job") != pending]
    except (OSError, ValueError, RecursionError):
        return []


def undo_addition(svc, sid, backup, pid):
    """Only Studio's own newly added profile can be undone by removing a file."""
    with _LOCK:
        for row in _rows(svc, sid):
            if row.get("status") == "failed":
                continue
            if "saves" in row["parts"]:
                break
            if row.get("player_id") == pid:
                if (row.get("status") == "stopped" and row.get("pre_restore_backup") == backup
                        and row.get("action") == "add"):
                    return row.get("fingerprint")
                break
    return None


def record(svc, sid, job, entry, *, checkpoint=False):
    """Write the rollback reference before the swap, then replace it with the outcome."""
    try:
        with _LOCK:
            rows = [r for r in _rows(svc, sid) if r.get("job") != job.id]
            item = {key: entry[key] for key in (*_PUBLIC, "fingerprint") if key in entry}
            item.update(job=job.id, time=svc.clock.time())
            if checkpoint:
                item["status"] = "interrupted"
            util.atomic_write_json(_path(svc, sid), [item, *rows[:MAX_ROWS - 1]])
            return True
    except Exception:  # noqa: BLE001 - history failure cannot change the filesystem outcome
        _LOG.exception("Could not save restore history")
        U.safe(svc._toast, "warn", K_WRITE, sid)
        return False

