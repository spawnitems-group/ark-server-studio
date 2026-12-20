"""Servers, installs, clusters and actions endpoints (ENGINE-A rows of ARCHITECTURE.md §6).

All handlers return JSON-serialisable values; expected problems raise ApiError with an i18n key.
"""
from __future__ import annotations

from pathlib import Path

from . import services
from .config_store import ConfigError, public_install, public_server
from .instance import EXE_REL, CmdlineError, build_cmdline, mask_cmdline
from .web.router import ApiError, Request, body, route


# ------------------------------------------------------------------ helpers
def _mgr():
    return services.require("manager")


def _store():
    return services.require("store")


def _call(fn, *a, **kw):
    """Run a manager call and translate expected errors into ApiError."""
    from .manager import ManagerError
    try:
        return fn(*a, **kw)
    except ApiError:
        raise
    except ManagerError as e:
        raise ApiError(e.status, e.code, e.key, e.message, **e.params) from None
    except KeyError as e:
        raise ApiError(404, "not_found", "error.not_found", f"not found: {e}", id=str(e).strip("'")) from None
    except CmdlineError as e:
        raise ApiError(400, "invalid_field", e.key, str(e), **e.params) from None
    except ConfigError as e:
        raise ApiError(400, "invalid_config", "error.invalid_config", "; ".join(e.errors),
                       errors="; ".join(e.errors)) from None


def _json(req: Request) -> dict:
    if req.json in (None, b"", "", {}):
        return {}
    return body(req)


def _flag(data: dict, key: str) -> bool:
    value = data.get(key, False)
    if not isinstance(value, bool):
        raise ApiError(400, "invalid_field", "error.invalid_field", f"{key} must be a boolean", field=key)
    return value


def _num(data: dict, key: str, default: float = 0, lo: float = 0, hi: float = 120) -> float:
    v = data.get(key, default)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise ApiError(400, "invalid_field", "error.invalid_field", f"{key} must be a number {lo}..{hi}",
                       field=key, min=lo, max=hi)
    return v


def _job(j) -> dict:
    return {"job": j.to_dict() if hasattr(j, "to_dict") else j}


def _server_view(s: dict, m) -> dict:
    out = public_server(s)
    try:
        out["runtime"] = m.runtime(s["id"])
    except Exception:  # noqa: BLE001
        out["runtime"] = None
    return out


def _cmdline_preview(m, sid: str) -> dict:
    st = _store()
    srv = st.server(sid)
    try:
        inst = st.install(srv["install_id"])
    except KeyError:
        return {"cmdline": None, "error": {"key": "error.install_missing", "params": {}}}
    cluster = None
    if srv.get("cluster_id"):
        try:
            cluster = st.cluster(srv["cluster_id"])
        except KeyError:
            cluster = None
    warnings: list = []
    try:
        cmd = build_cmdline(m.paths(sid).exe, srv, inst, cluster, mask=True, warnings=warnings,
                            servers=st.servers())
        return {"cmdline": mask_cmdline(cmd), "warnings": warnings}
    except CmdlineError as e:
        return {"cmdline": None, "error": {"key": e.key, "params": e.params}}


# ------------------------------------------------------------------ servers
@route("GET", "/api/servers")
def list_servers(req: Request) -> list:
    m = _mgr()
    return [_server_view(s, m) for s in _store().servers()]


@route("POST", "/api/servers")
def create_server(req: Request) -> dict:
    """{name, map, install:"new"|"<iid>", cluster_id?, preset?, install_path?, session_name?, server_password?,
    player_slots?, custom_map?, start_install?:bool} → {server, install, created_install, job, warnings}"""
    m = _mgr()
    d = body(req, "name", "map")
    kw = {k: d[k] for k in ("cluster_id", "preset", "install_path", "session_name", "server_password",
                            "player_slots", "custom_map") if d.get(k) not in (None, "")}
    res = _call(m.create_server, d["name"], d["map"], d.get("install") or "new", **kw)
    job = None
    if d.get("start_install") and not Path(res["install"]["path"]).joinpath(*EXE_REL).exists():
        job = _call(m.install, res["install"]["id"])
    return {"server": _server_view(res["server"], m), "install": public_install(res["install"]),
            "created_install": res["created_install"], "job": job.to_dict() if job else None,
            "warnings": res.get("warnings", [])}


@route("GET", "/api/servers/{sid}")
def get_server(req: Request) -> dict:
    """Full server incl. secrets (local, token-protected) + admin password of its install + runtime + paths."""
    m = _mgr()
    sid = req.params["sid"]
    srv = _call(_store().server, sid)
    out = dict(srv)
    try:
        inst = _store().install(srv["install_id"])
        out["admin_password"] = inst.get("admin_password", "")
        out["install"] = {"id": inst["id"], "name": inst.get("name"), "path": inst.get("path"),
                          "buildid": inst.get("buildid"), "branch": inst.get("branch")}
        out["shared_with"] = [s["id"] for s in _store().servers()
                              if s.get("install_id") == inst["id"] and s["id"] != sid]
    except KeyError:
        out["admin_password"] = ""
        out["shared_with"] = []
    out["runtime"] = m.runtime(sid)
    try:
        out["paths"] = m.paths(sid).to_dict()
    except KeyError:
        out["paths"] = None
    out["launch"] = _cmdline_preview(m, sid)
    return out


@route("GET", "/api/servers/{sid}/game-password")
def game_password(req: Request) -> dict:
    """Explicit local copy action. Never return the install's administrator credentials."""
    srv = _call(_store().server, req.params["sid"])
    return {"server_password": srv.get("server_password") or ""}


@route("PATCH", "/api/servers/{sid}")
def patch_server(req: Request) -> dict:
    m = _mgr()
    res = _call(m.update_server, req.params["sid"], body(req))
    return {"server": public_server(res["server"]), "restart_required": res["restart_required"],
            "warnings": res["warnings"], "runtime": m.runtime(req.params["sid"])}


@route("DELETE", "/api/servers/{sid}")
def delete_server(req: Request) -> dict:
    d = _json(req)
    return _call(_mgr().delete_server, req.params["sid"], delete_files=_flag(d, "delete_files"))


@route("POST", "/api/servers/{sid}/clone")
def clone_server(req: Request) -> dict:
    m = _mgr()
    d = _json(req)
    new = _call(m.clone_server, req.params["sid"], d.get("name") or None)
    return {"server": _server_view(new, m)}


@route("GET", "/api/servers/{sid}/cmdline")
def server_cmdline(req: Request) -> dict:
    """Masked launch line for the expert view (what we would start right now)."""
    m = _mgr()
    _call(_store().server, req.params["sid"])
    return _cmdline_preview(m, req.params["sid"])


@route("POST", "/api/servers/{sid}/actions/{action}")
def server_action(req: Request) -> dict:
    """start|stop|restart|kill|save|cancel_countdown ;
    body {countdown_min?, reason?, safe_mode?, mods_override?, allow_kill?, backup?} → {job}"""
    m = _mgr()
    sid, action = req.params["sid"], req.params["action"]
    _call(_store().server, sid)
    d = _json(req)
    reason = str(d.get("reason") or "user")[:40]
    cd = _num(d, "countdown_min", 0, 0, 120)
    if action == "start":
        mo = d.get("mods_override")
        if mo is not None and not isinstance(mo, list):
            raise ApiError(400, "invalid_field", "error.mods_invalid", "mods_override must be a list")
        return _job(_call(m.start, sid, reason=reason, safe_mode=bool(d.get("safe_mode")), mods_override=mo))
    if action == "stop":
        backup = d.get("backup")
        return _job(_call(m.stop, sid, countdown_min=cd, reason=reason,
                          backup=backup if isinstance(backup, bool) else None, allow_kill=_flag(d, "allow_kill")))
    if action == "restart":
        return _job(_call(m.restart, sid, countdown_min=cd, reason=reason, safe_mode=bool(d.get("safe_mode"))))
    if action == "kill":
        return _job(_call(m.kill, sid))
    if action == "save":
        return _job(_call(m.save, sid))
    if action == "cancel_countdown":
        if not _call(m.cancel_countdown, sid):
            raise ApiError(409, "no_countdown", "error.no_countdown", "no countdown is running")
        return {"ok": True}
    raise ApiError(404, "unknown_action", "error.unknown_action", f"unknown action {action}", action=action)


# ------------------------------------------------------------------ installs
def _install_view(m, i: dict) -> dict:
    out = public_install(i)
    out["servers"] = [s["id"] for s in _store().servers() if s.get("install_id") == i["id"]]
    out["update"] = m._update_cache.get(i["id"])
    out["build_check"] = m._build_check.get(i["id"])
    bj = m._install_busy.get(i["id"])
    out["job"] = bj.to_dict() if bj is not None and bj.finished is None else None
    out["installed"] = bool(i.get("path")) and Path(i["path"]).joinpath(*EXE_REL).exists()
    return out


@route("GET", "/api/installs")
def list_installs(req: Request) -> list:
    m = _mgr()
    return [_install_view(m, i) for i in _store().get()["installs"]]


@route("POST", "/api/installs")
def create_install(req: Request) -> dict:
    """{path, name?} – register a folder (an existing ASA install is detected via its appmanifest)."""
    m = _mgr()
    d = body(req, "path")
    inst = _call(m.create_install, d["path"], d.get("name") or "Installation")
    return {"install": _install_view(m, inst)}


@route("DELETE", "/api/installs/{iid}")
def delete_install(req: Request) -> dict:
    d = _json(req)
    return _call(_mgr().delete_install, req.params["iid"], delete_files=_flag(d, "delete_files"))


@route("POST", "/api/installs/{iid}/actions/{action}")
def install_action(req: Request) -> dict:
    """install | update | validate | autopilot ; body {countdown_min?, reason?, force?}"""
    m = _mgr()
    iid, action = req.params["iid"], req.params["action"]
    _call(_store().install, iid)
    d = _json(req)
    reason = str(d.get("reason") or "user")[:40]
    cd = _num(d, "countdown_min", 0, 0, 120)
    if action == "install":
        return _job(_call(m.install, iid))
    if action == "update":
        return _job(_call(m.update, iid, countdown_min=cd, reason=reason))
    if action == "validate":
        return _job(_call(m.validate, iid, countdown_min=cd, reason=reason))
    if action == "autopilot":
        return _job(_call(m.autopilot_update, iid, reason=reason,
                          countdown_min=cd if "countdown_min" in d else None, force=_flag(d, "force")))
    raise ApiError(404, "unknown_action", "error.unknown_action", f"unknown action {action}", action=action)


@route("GET", "/api/installs/{iid}/update-check")
def update_check(req: Request) -> dict:
    force = str(req.query.get("force", "")).lower() in ("1", "true", "yes")
    return _call(_mgr().update_check, req.params["iid"], force=force)


@route("POST", "/api/maintenance/preview")
def maintenance_preview(req: Request) -> dict:
    from .operations import preview
    data = body(req, "installs", "operation")
    return _call(preview, _mgr(), data["installs"], data["operation"])


@route("POST", "/api/maintenance/start")
def maintenance_start(req: Request) -> dict:
    from .operations import start
    return _job(_call(start, _mgr(), body(req, "installs", "operation", "token")))


# ------------------------------------------------------------------ clusters
def _cluster_view(c: dict) -> dict:
    out = dict(c)
    out["members"] = [s["id"] for s in _store().servers() if s.get("cluster_id") == c["id"]]
    return out


@route("GET", "/api/clusters")
def list_clusters(req: Request) -> list:
    _mgr()
    return [_cluster_view(c) for c in _store().get()["clusters"]]


@route("POST", "/api/clusters")
def create_cluster(req: Request) -> dict:
    """{name, members?: [sid], dir?}"""
    d = body(req)
    members = d.get("members") or []
    if not isinstance(members, list):
        raise ApiError(400, "invalid_field", "error.invalid_field", "members must be a list", field="members")
    cl = _call(_mgr().create_cluster, d.get("name") or "Cluster", members=members, dir=d.get("dir") or None)
    return {"cluster": _cluster_view(cl)}


@route("GET", "/api/clusters/{cid}")
def get_cluster(req: Request) -> dict:
    return _cluster_view(_call(_store().cluster, req.params["cid"]))


@route("PATCH", "/api/clusters/{cid}")
def patch_cluster(req: Request) -> dict:
    res = _call(_mgr().update_cluster, req.params["cid"], body(req))
    return {"cluster": _cluster_view(res["cluster"]), "warnings": res["warnings"]}


@route("DELETE", "/api/clusters/{cid}")
def delete_cluster(req: Request) -> dict:
    return _call(_mgr().delete_cluster, req.params["cid"])


@route("POST", "/api/clusters/{cid}/members")
def cluster_members(req: Request) -> dict:
    """{server_id, action?: "add"|"remove"}"""
    d = body(req, "server_id")
    action = d.get("action") or "add"
    if action not in ("add", "remove"):
        raise ApiError(400, "invalid_field", "error.invalid_field", "action must be add|remove", field="action")
    res = _call(_mgr().set_cluster_member, req.params["cid"], str(d["server_id"]), add=action == "add")
    return {"server": public_server(res["server"]), "warnings": res["warnings"]}


@route("POST", "/api/clusters/{cid}/actions/{action}")
def cluster_action(req: Request) -> dict:
    d = _json(req)
    cd = _num(d, "countdown_min", 0, 0, 120)
    return _job(_call(_mgr().cluster_action, req.params["cid"], req.params["action"], countdown_min=cd,
                      reason=str(d.get("reason") or "user")[:40]))


# ------------------------------------------------------------------ ports
@route("GET", "/api/ports/suggest")
def ports_suggest(req: Request) -> dict:
    ex = req.query.get("exclude") or None
    try:
        return _call(_mgr().suggest_ports, ex)
    except RuntimeError as e:
        raise ApiError(409, "no_free_port", "error.no_free_port", str(e)) from None
