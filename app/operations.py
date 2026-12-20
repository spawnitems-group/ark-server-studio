"""Preview exactly which servers will be affected by an operation on shared files."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets

from . import backups, instance, maintenance, opsutil as U, services, winproc
from .jobs import JOBS, JobCancelled, JobFailed
from .web.router import ApiError

_KEY = secrets.token_bytes(32)


def _stamp(value):
    return hmac.digest(_KEY, json.dumps(value, sort_keys=True, separators=(",", ":")).encode(), "sha256").hex()


def partition(servers, requested, operation):
    """Keep connected clusters together, preserve the operator's first-group choice."""
    pending = list(dict.fromkeys(requested))
    groups = []
    while pending:
        group = maintenance.affected(servers, pending[:1]) if operation == "autopilot" else pending[:1]
        groups.append(group)
        pending = [i for i in pending if i not in group]
    return groups


def _disk(svc, sid, budgets, running):
    config = svc.config_for(sid)
    backups._check_backup_location(config)
    items = backups.collect_sources(config)
    if not running and not any(member == config.world_member and path.stat().st_size for path, member in items):
        raise ValueError("missing world")
    size = sum(path.stat().st_size for path, _ in items)
    parent = backups._existing_parent(config.backup_dir)
    key = parent.stat().st_dev
    free = svc.disk_usage(str(parent)).free
    entry = budgets.setdefault(key, {"free": free, "size": 0, "reserve": 0})
    entry["free"] = min(free, entry["free"])
    entry["size"] += 2 * size
    entry["reserve"] = max(entry["reserve"], config.min_free_bytes)
    return size


def _config(cfg, ids):
    members = [s for s in cfg["servers"] if s["install_id"] in ids]
    clusters = {s["cluster_id"] for s in members if s.get("cluster_id")}
    return [members, [i for i in cfg["installs"] if i["id"] in ids],
            [c for c in cfg.get("clusters", []) if c["id"] in clusters], cfg.get("app", {}).get("backup_root")]


def _group(manager, cfg, ids, operation, budgets, *, busy):
    servers, installs, clusters, _ = config = _config(cfg, ids)
    srv = {s["id"]: s for s in servers}
    rows = maintenance.scope(manager, cfg["servers"], ids[0], exact=ids, is_busy=busy)
    rows.sort(key=lambda r: (srv[r["id"]].get("cluster_id") or "", srv[r["id"]].get("order", 0), r["name"]))
    problems, notes, live, estimates = set(), set(), [], []
    svc = services.backups
    for row in rows:
        sid = row["id"]
        server = srv[sid]
        status = U.runtime(manager, sid)
        paths = manager.paths(sid)
        active, passive = instance.mods_for(server)
        row.update(mods=len(active) + len(passive), pending=bool(status.get("needs_restart")),
                   cluster=next((c["name"] for c in clusters if c["id"] == server.get("cluster_id")), ""),
                   backup_size=None, backup_required=bool(row["before_update"] and
                                                          (row["running"] or paths.save_dir.exists())))
        if row["busy"] or (svc is not None and svc.busy(sid)):
            problems.add("busy")
        if row["pending"]:
            notes.add("settings")
        if row["running"]:
            live.append((sid, status.get("pid"), status.get("started_at")))
            if status.get("state") in ("starting", "stopping", "restarting"):
                problems.add("busy")
            if status.get("rcon_ok") is False:
                problems.add("rcon")
            if row["players"] is None:
                notes.add("unknown")
            if status.get("mods_update_available"):
                notes.add("mods")
            estimates.append(instance.ram_estimate_gb(row["map"]))
        if row["backup_required"]:
            if svc is None:
                problems.add("backup")
            else:
                try:
                    row["backup_size"] = _disk(svc, sid, budgets, row["running"])
                except (backups.BackupError, OSError, U.OpsError, ValueError):
                    problems.add("backup")
        elif not row["before_update"]:
            notes.add("unprotected")
    builds = [str(i.get("buildid") or "") for i in installs]
    if len(set(i.get("branch") or "public" for i in installs)) > 1:
        problems.add("branch")
    if len(set(builds)) > 1:
        notes.add("builds")
    state = _stamp([operation, ids, config, live, [(r["id"], r["backup_required"]) for r in rows]])
    token = _stamp([state, [(r["id"], r["players"]) for r in rows]])
    return {"installs": ids, "builds": builds, "rows": rows, "issues": sorted(problems),
            "warnings": sorted(notes), "ram_gb": sum(estimates), "state": state, "token": token,
            "automatic": maintenance.decision(rows)}


def preview(manager, requested, operation):
    if (operation not in ("autopilot", "validate") or not isinstance(requested, list)
            or not 1 <= len(requested) <= 64 or not all(isinstance(i, str) for i in requested)):
        raise ApiError(400, "bad_action", "error.bad_action")
    cfg = manager.store.get()
    if not set(requested) <= {i["id"] for i in cfg["installs"]}:
        raise ApiError(404, "not_found", "error.install_missing")
    budgets = {}
    groups = [_group(manager, cfg, ids, operation, budgets, busy=True)
              for ids in partition(cfg["servers"], requested, operation)]
    rows = [r for g in groups for r in g["rows"]]
    issues = {p for g in groups for p in g["issues"]}
    warnings = {p for g in groups for p in g["warnings"]}
    if any(v["free"] < v["size"] + v["reserve"] for v in budgets.values()):
        issues.add("disk")
    running = [r for r in rows if r["running"]]
    if not manager.sim and running:
        memory = (U.safe(winproc.system_metrics, default={}) or {}).get("ram_total_mb")
        if memory and 1024 * (4 + sum(g["ram_gb"] for g in groups)) > memory:
            warnings.add("memory")
    return {"groups": groups, "token": _stamp([g["token"] for g in groups]),
            "issues": sorted(issues), "warnings": sorted(warnings), "total": len(rows),
            "running": len(running), "unknown": sum(r["players"] is None for r in running),
            "players": sum(r["players"] or 0 for r in running),
            "backup_bytes": sum(v["size"] for v in budgets.values()),
            "countdown_min": max((r["countdown_min"] for r in running), default=0)}


def recheck(manager, ids, operation, state):
    cfg = manager.store.get()
    if operation == "autopilot" and set(maintenance.affected(cfg["servers"], ids)) != set(ids):
        raise JobFailed("Server group changed.", "error.maintenance_changed")
    budgets = {}
    group = _group(manager, cfg, ids, operation, budgets, busy=False)
    if state != group["state"] or group["issues"]:
        raise JobFailed("Maintenance plan changed.", "error.maintenance_changed")
    if any(v["free"] < v["size"] + v["reserve"] for v in budgets.values()):
        raise JobFailed("Not enough backup space.", "error.maintenance_disk")


class _Segment:
    """Let one real patch operation occupy a slice of the visible batch progress."""
    def __init__(self, job, index, total):
        self.parent, self.index, self.total = job, index, total

    def __getattr__(self, name):
        return getattr(self.parent, name)

    def update(self, progress=None, **options):
        if progress is not None:
            progress = (self.index * 100 + progress) / self.total
        self.parent.update(progress=progress, **options)


def start(manager, data):
    operation = data.get("operation")
    plan = preview(manager, data.get("installs"), operation)
    cd = data.get("countdown_min", 0)
    if type(cd) is not int or not 0 <= cd <= 120 or data.get("confirm") is not True:
        raise ApiError(400, "bad_action", "error.bad_action")
    if plan["issues"] or data.get("token") != plan["token"]:
        raise ApiError(409, "plan_changed", "error.maintenance_changed")
    if (plan["players"] or plan["unknown"]) and data.get("allow_occupied") is not True:
        raise ApiError(409, "players", "error.occupancy_changed")
    if "unprotected" in plan["warnings"] and data.get("allow_unprotected") is not True:
        raise ApiError(409, "unprotected", "plan.ackNoBackup")
    groups = plan["groups"]
    job = JOBS.create(operation, install_id=groups[0]["installs"][0], cancellable=True)
    job.install_ids = [iid for g in groups for iid in g["installs"]]
    job.groups = [{"servers": [r["id"] for r in group["rows"]], "state": "queued"} for group in groups]

    def run(j):
        results = []
        try:
            for index, group in enumerate(groups):
                j.check_cancel()
                record = j.groups[index]
                record["state"] = "running"
                segment = _Segment(j, index, len(groups))
                try:
                    ids = group["installs"]
                    before = preview(manager, ids, operation)
                    if before["issues"] or before["groups"][0]["token"] != group["token"]:
                        raise JobFailed("Maintenance plan changed.", "error.maintenance_changed")
                    empty = all(r["players"] == 0 for r in group["rows"] if r["running"])
                    reply = manager._orchestrate(segment, ids, countdown_min=cd, validate=operation == "validate",
                                                 reason="user", check_latest=False, backup=True,
                                                 require_empty=empty, review=(operation, group["state"]))
                    results.append(reply)
                    record.update(state="done", build=reply.get("new_buildid"))
                except JobCancelled:
                    record["state"] = "cancelled"
                    raise
                except Exception:
                    record["state"] = "failed"
                    raise
        finally:
            for record in j.groups:
                if record["state"] == "queued":
                    record["state"] = "skipped"
        return results[0] if len(groups) == 1 else {"completed": len(results),
                                                   "builds": [r.get("new_buildid") for r in results]}

    return JOBS.run(job, run)
