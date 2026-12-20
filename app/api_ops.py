"""OPS HTTP endpoints (ARCHITECTURE §6): backups, schedules, notifications, logs, doctor, diagnose
(+ watchdog reset, crash reports, metrics history, mod bisect, analyzer explain)."""
from __future__ import annotations

from pathlib import Path

from . import opsutil as U
from . import services
from .web.router import ApiError, Response, body, route


def _svc(name: str):
    return services.require(name)


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except U.OpsError as e:
        raise ApiError(e.status, e.code, e.key, str(e), **e.params) from None
    except KeyError:
        raise ApiError(404, "not_found", "error.not_found", "unknown server") from None


def _server(sid: str) -> dict:
    try:
        return services.store.server(sid)
    except KeyError:
        raise ApiError(404, "unknown_server", "error.unknown_server", "unknown server", sid=sid) from None


def _lang(req) -> str:
    q = (req.query or {}).get("lang")
    if q in ("de", "en"):
        return q
    return U.app_lang(services.store, default_auto="en") if services.store else "en"


def _int(v, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------------------------------ backups
@route("GET", "/api/servers/{sid}/backups")
def list_backups(req):
    _server(req.params["sid"])
    return _call(_svc("backups").list, req.params["sid"])


@route("POST", "/api/servers/{sid}/backups")
def create_backup(req):
    sid = req.params["sid"]
    _server(sid)
    b = req.json if isinstance(req.json, dict) else {}
    job = _call(_svc("backups").create, sid, label=str(b.get("label") or "manual"), note=str(b.get("note") or ""))
    return {"job": U.job_dict(job)}


@route("GET", "/api/backups/{bid}/mods")
def backup_mods(req):
    return _call(_svc("backups").compare_mods, req.params["bid"])


@route("POST", "/api/backups/{bid}/verify")
def verify_backup(req):
    job = _call(_svc("backups").verify, req.params["bid"])
    return {"job": U.job_dict(job)}


@route("GET", "/api/backups/{bid}/restore-preview")
def preview_restore(req):
    return _call(_svc("backups").restore_preview, req.params["bid"])


@route("GET", "/api/backups/{bid}/players")
def backup_players(req):
    from . import backup_players
    query = req.query or {}
    return _call(backup_players.list_players, _svc("backups"), req.params["bid"],
                 query.get("q", ""), _int(query.get("offset"), 0, 0, 1_000_000))


@route("GET", "/api/backups/{bid}/players/{pid}/restore-preview")
def preview_player_restore(req):
    from . import backup_players
    return _call(backup_players.preview, _svc("backups"), req.params["bid"], req.params["pid"])


@route("POST", "/api/backups/{bid}/players/{pid}/restore")
def restore_player(req):
    from . import backup_players
    b = req.json if isinstance(req.json, dict) else {}
    job = _call(backup_players.schedule, _svc("backups"), req.params["bid"], req.params["pid"], b)
    return {"job": U.job_dict(job)}


@route("POST", "/api/backups/{bid}/restore")
def restore_backup(req):
    b = req.json if isinstance(req.json, dict) else {}
    parts = b.get("parts")
    start_after = b.get("start_after") if isinstance(b.get("start_after"), bool) else None
    job = _call(_svc("backups").restore, req.params["bid"], stop=b.get("stop") is True,
                countdown_min=_int(b.get("countdown_min"), 0, 0, 60), parts=parts, start_after=start_after,
                preview_token=b.get("preview_token"))
    return {"job": U.job_dict(job)}


@route("DELETE", "/api/backups/{bid}")
def delete_backup(req):
    return _call(_svc("backups").delete, req.params["bid"])


@route("GET", "/api/backups/{bid}/download")
def download_backup(req):
    _sid, path = _call(_svc("backups").resolve, req.params["bid"])
    return Response(200, content_type="application/zip", file_path=str(path),
                    headers={"Content-Disposition": f'attachment; filename="{Path(path).name}"',
                             "Cache-Control": "no-store"})


# ---------------------------------------------------------------------------------------- schedules
@route("GET", "/api/servers/{sid}/schedules")
def get_schedules(req):
    _server(req.params["sid"])
    return _call(_svc("scheduler").api_view, req.params["sid"])


@route("PUT", "/api/servers/{sid}/schedules")
def put_schedules(req):
    sid = req.params["sid"]
    _server(sid)
    items = req.json.get("schedules") if isinstance(req.json, dict) else req.json
    if not isinstance(items, list):
        raise ApiError(400, "bad_json", "error.bad_json", "schedules list expected")
    return _call(_svc("scheduler").replace, sid, items)


# ------------------------------------------------------------------------------------ notifications
@route("GET", "/api/notifications")
def get_notifications(req):
    reveal = str((req.query or {}).get("reveal", "")).lower() in ("1", "true", "yes")
    return _svc("discord").view(reveal=reveal)


@route("PUT", "/api/notifications")
def put_notifications(req):
    return _call(_svc("discord").replace, body(req))


@route("POST", "/api/notifications/test")
def test_notification(req):
    b = req.json if isinstance(req.json, dict) else {}
    return _call(_svc("discord").test, webhook_id=b.get("webhook_id"), url=b.get("url"))


# --------------------------------------------------------------------------------------------- logs
@route("GET", "/api/servers/{sid}/logs")
def get_logs(req):
    sid = req.params["sid"]
    _server(sid)
    q = req.query or {}
    source = q.get("source") or "game"
    n = _int(q.get("tail"), 500, 1, 5000)
    lines: list = []
    if source == "game":
        lt = services.logtail
        if lt is not None:
            lines = lt.tail(sid, n)
        else:
            lines = U.tail_file(U.server_paths(services.manager, services.store, sid).game_log, n)
    elif source == "stdout":
        lines = U.tail_file(U.server_paths(services.manager, services.store, sid).stdout_log, n)
    elif source == "manager":
        try:
            from . import log as applog
            recs = applog.recent(n, server_id=sid)
            lines = [r.get("line", "") if isinstance(r, dict) else str(r) for r in recs]
        except Exception:  # noqa: BLE001
            from .events import BUS
            lines = [e["data"].get("line", "") for e in BUS.since(0)
                     if e["type"] == "log" and e["data"].get("source") == "manager" and e.get("server_id") in (None, sid)][-n:]
    else:
        raise ApiError(400, "bad_source", "error.bad_source", "source must be game|manager|stdout")
    return {"source": source, "lines": U.redact_lines(lines), "count": len(lines)}


# ------------------------------------------------------------------------------------------- doctor
@route("POST", "/api/servers/{sid}/doctor")
def run_doctor(req):
    sid = req.params["sid"]
    _server(sid)
    b = req.json if isinstance(req.json, dict) else {}
    only = b.get("only") if isinstance(b.get("only"), list) else None
    return {"job": U.job_dict(_call(_svc("doctor").run, sid, only))}


@route("GET", "/api/servers/{sid}/doctor/last")
def doctor_last(req):
    _server(req.params["sid"])
    return _svc("doctor").last(req.params["sid"]) or {"checks": [], "at": None}


@route("POST", "/api/doctor/fix")
def doctor_fix(req):
    b = body(req, "server_id", "action")
    _server(str(b["server_id"]))
    params = b.get("params") if isinstance(b.get("params"), dict) else {}
    return _call(_svc("doctor").fix, str(b["server_id"]), str(b["action"]), confirm=b.get("confirm") is True, params=params)


@route("POST", "/api/servers/{sid}/mod-bisect")
def mod_bisect(req):
    sid = req.params["sid"]
    _server(sid)
    b = req.json if isinstance(req.json, dict) else {}
    return _call(_svc("doctor").bisect.request, sid, b.get("confirm") is True, b.get("token"))


# ----------------------------------------------------------------------------------------- diagnose
def diagnose_server(sid: str, lang: str = "en") -> dict:
    an = _svc("analyzer")
    wd = services.watchdog
    lc = U.safe(wd.last_crash, sid) if wd is not None else None
    report = None
    rep_dir = U.safe(wd.latest_report, sid) if wd is not None else None
    if rep_dir is not None:
        report = U.read_json(Path(rep_dir) / "analysis.json", default=None)
    lines = services.logtail.tail(sid, 2000) if services.logtail is not None else \
        U.tail_file(U.server_paths(services.manager, services.store, sid).game_log, 2000)
    srv = services.store.server(sid)
    sources = {"log": lines, "launch_args": [srv.get("extra_args") or ""]}
    gus = U.server_paths(services.manager, services.store, sid).gus_ini
    if gus and Path(gus).is_file():
        try:
            sources.update(an.ini_sources(Path(gus).read_text(encoding="utf-8", errors="replace")))
        except OSError:
            pass
    mods = [str(m.get("id")) for m in srv.get("mods") or [] if isinstance(m, dict) and m.get("enabled", True)]
    live = an.analyze(sources, context={"mods": mods})
    seen, merged = set(), []
    for f in (report or {}).get("findings", []) + live:
        if f["id"] not in seen:
            seen.add(f["id"])
            merged.append(f)
    merged.sort(key=lambda f: (0 if f.get("problem", True) else 1))
    return {"findings": [an.localize(f, lang) for f in merged], "crash": lc,
            "report_id": (report or {}).get("id"), "exit": (report or {}).get("exit"), "lang": lang,
            "rules": an.rule_count(), "nothing_found": not any(f.get("problem", True) for f in merged),
            "nothing_key": "analyzer.nothing_found"}


@route("GET", "/api/servers/{sid}/diagnose")
def diagnose(req):
    sid = req.params["sid"]
    _server(sid)
    return diagnose_server(sid, _lang(req))


@route("POST", "/api/diagnose/explain")
def explain(req):
    """Paste any log text / exit code -> findings (UI 'Explain' button, support helper)."""
    b = body(req)
    text = str(b.get("text") or "")[:2_000_000]
    scope = b.get("scope") if b.get("scope") in ("log", "crashcallstack", "steamcmd", "launch_args") else "log"
    code = b.get("exit_code")
    try:
        code = int(code) if code not in (None, "") else None
    except (TypeError, ValueError):
        code = None
    an = _svc("analyzer")
    res = an.analyze({scope: text.splitlines()}, exit_code=code)
    lang = _lang(req)
    return {"findings": [an.localize(f, lang) for f in res], "exit": an.exit_info(code)}


# ------------------------------------------------------------------------------- watchdog / metrics
@route("GET", "/api/servers/{sid}/watchdog")
def watchdog_status(req):
    sid = req.params["sid"]
    _server(sid)
    wd = _svc("watchdog")
    return {**wd.status(sid), "last_crash": wd.last_crash(sid)}


@route("POST", "/api/servers/{sid}/watchdog/reset")
def watchdog_reset(req):
    sid = req.params["sid"]
    _server(sid)
    return _svc("watchdog").reset(sid)


@route("GET", "/api/servers/{sid}/crashes")
def crash_list(req):
    sid = req.params["sid"]
    _server(sid)
    return {"reports": _svc("watchdog").crash_reports(sid)}


@route("GET", "/api/servers/{sid}/metrics")
def metrics_history(req):
    sid = req.params["sid"]
    _server(sid)
    wd = _svc("watchdog")
    return {"current": wd.metrics(sid), "history": wd.history(sid), "system": wd.last_sys}
