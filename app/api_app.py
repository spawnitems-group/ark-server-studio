"""Core API endpoints (CORE): ping, quit, bootstrap, state, app settings, system info, export/import, open-url.

SSE (`/api/events`) is implemented directly in web/server.py.
"""
from __future__ import annotations

import logging
import os
import platform
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from . import APP_ID, APP_NAME, APP_SHORT, __version__, services, winproc
from .config_store import ConfigError, public_app, public_install, public_server, strip_secrets
from .jobs import JOBS
from .util import read_json, to_bool
from .web.router import ApiError, Request, body, route

_log = logging.getLogger(__name__)

STARTED_AT = time.time()

# keys of `app` that PUT /api/app may change, with a type check
_APP_TYPES: dict[str, type] = {
    "lang": str, "theme": str, "autostart_windows": bool, "start_minimized": bool,
    "first_run_done": bool, "curseforge_api_key": str, "steamcmd_dir": str, "default_install_root": str,
    "lan_access": bool, "lan_pin": str, "telemetry": bool, "backup_root": str,
}

# external links the UI may ask us to open in the system browser (BRANDING.md)
_OPEN_URL_RULES: list[tuple[str, str]] = [
    ("ko-fi.com", "/spawnitems"),
    ("spawnitems-group.gitlab.io", "/"),
    ("gitlab.com", "/spawnitems-group/"),
    ("www.curseforge.com", "/"),
    ("ark.wiki.gg", "/"),
]


# =============================================================================
# helpers
# =============================================================================
def _store() -> Any:
    return services.require("store")


def _bundled_json(name: str, default: Any) -> Any:
    try:
        from .paths import bundled_data
        return read_json(bundled_data(name), default=default)
    except Exception:
        return default


def _maps() -> list:
    cat = services.catalog
    for attr in ("maps", "get_maps", "list_maps"):
        fn = getattr(cat, attr, None) if cat is not None else None
        try:
            if callable(fn):
                v = fn()
                if isinstance(v, list):
                    return v
            elif isinstance(fn, list):
                return fn
        except Exception:
            _log.debug("catalog.%s failed", attr, exc_info=True)
    data = _bundled_json("maps.json", [])
    return data.get("maps", []) if isinstance(data, dict) else data


def _presets_meta() -> list[dict]:
    data = _bundled_json("presets.json", {})
    items = data.get("presets", []) if isinstance(data, dict) else data
    keys = ("id", "label_en", "label_de", "desc_en", "desc_de", "base", "icon", "tags")
    return [{k: p.get(k) for k in keys if k in p} | {"count": len(p.get("values", {}) or {})}
            for p in items if isinstance(p, dict)]


def _catalog_meta() -> dict:
    cat = services.catalog
    fn = getattr(cat, "meta", None) if cat is not None else None
    if callable(fn):
        try:
            v = fn()
            if isinstance(v, dict):
                return v
        except Exception:
            _log.debug("catalog.meta failed", exc_info=True)
    data = _bundled_json("settings_catalog.json", [])
    items = data.get("settings", []) if isinstance(data, dict) else data
    cats: dict[str, int] = {}
    for x in items:
        if isinstance(x, dict):
            c = str(x.get("category") or "Other")
            cats[c] = cats.get(c, 0) + 1
    return {"count": len(items), "categories": [{"id": k, "count": v} for k, v in cats.items()]}


def _runtimes() -> list:
    m = services.manager
    if m is None:
        return []
    try:
        return m.runtimes()
    except Exception:
        _log.exception("manager.runtimes failed")
        return []


def _resolved_lang(app: dict) -> str:
    lang = app.get("lang", "auto")
    if lang in ("de", "en"):
        return lang
    return "auto"


# =============================================================================
# endpoints
# =============================================================================
@route("GET", "/api/ping")
def ping(req: Request) -> dict:
    """Liveness probe (no token): also used by a second app start to find this instance."""
    return {"ok": True, "app": APP_ID, "app_id": APP_ID, "name": APP_NAME, "version": __version__,
            "pid": os.getpid()}


@route("POST", "/api/quit")
def quit_app(req: Request) -> dict:
    """Request a graceful shutdown of managed servers and the manager."""
    cb = services.quit_callback
    if cb is None:
        raise ApiError(503, "service_unavailable", "error.service_unavailable", service="quit")

    def _later() -> None:
        time.sleep(0.3)        # let the response go out first
        try:
            cb()
        except Exception:
            _log.exception("quit callback failed")
    threading.Thread(target=_later, name="quit", daemon=True).start()
    _log.info("quit requested via API")
    return {"ok": True, "servers_keep_running": False}


@route("GET", "/api/bootstrap")
def bootstrap(req: Request) -> dict:
    """Everything the UI needs for its first render (no secrets)."""
    store = _store()
    cfg = store.get()
    app = cfg.get("app", {})
    from .web import server as web_server
    return {
        "version": __version__, "app_id": APP_ID, "app_name": APP_NAME, "app_short": APP_SHORT,
        "sim": bool(services.sim), "platform": "windows" if os.name == "nt" else sys.platform,
        "lang": _resolved_lang(app), "first_run": not app.get("first_run_done", False),
        "app": public_app(app),
        "maps": _maps(), "presets": _presets_meta(), "catalog_meta": _catalog_meta(),
        "installs": [public_install(i) for i in cfg.get("installs", [])],
        "clusters": cfg.get("clusters", []),
        "servers": [public_server(s) for s in cfg.get("servers", [])],
        "runtimes": _runtimes(), "jobs": JOBS.list(),
        "notices": list(getattr(store, "notices", [])),
        "startup_issues": list(getattr(services, "startup_issues", []) or []),
        "api_modules": {"loaded": list(web_server.LOADED_API_MODULES),
                        "failed": dict(web_server.FAILED_API_MODULES)},
        "data_dir": str(services.data_dir or ""), "port": services.http_port,
        "started_at": STARTED_AT,
    }


@route("GET", "/api/state")
def state(req: Request) -> dict:
    """Cheap periodic state (fallback when SSE is unavailable)."""
    cfg = _store().get()
    return {"runtimes": _runtimes(), "jobs": JOBS.list(),
            "installs": [public_install(i) for i in cfg.get("installs", [])],
            "clusters": cfg.get("clusters", [])}


def _app_view(app: dict) -> dict:
    out = dict(app)
    out["autostart_registered"] = winproc.get_autostart() is not None if os.name == "nt" else None
    out["data_dir"] = str(services.data_dir or "")
    out["autostart_supported"] = os.name == "nt"
    return out


@route("GET", "/api/app")
def get_app(req: Request) -> dict:
    """App settings including secrets (token-protected, local only – the UI edits them)."""
    return _app_view(_store().app())


@route("PUT", "/api/app")
def put_app(req: Request) -> dict:
    """Partial update of app settings. Toggling `autostart_windows` writes the HKCU Run key."""
    data = body(req)
    patch: dict[str, Any] = {}
    for k, v in data.items():
        if k not in _APP_TYPES:
            continue
        t = _APP_TYPES[k]
        if t is bool and not isinstance(v, bool):
            b = to_bool(v, None)
            if b is None:
                raise ApiError(400, "invalid_field", "error.invalid_field", f"{k} must be true/false", field=k)
            v = b
        elif t is str and not isinstance(v, str):
            raise ApiError(400, "invalid_field", "error.invalid_field", f"{k} must be text", field=k)
        patch[k] = v.strip() if isinstance(v, str) and k != "curseforge_api_key" else v
    if not patch:
        raise ApiError(400, "nothing_to_change", "error.nothing_to_change", "no known app setting in body")
    store = _store()
    before = store.app()
    warnings: list[dict] = []
    if "autostart_windows" in patch and patch["autostart_windows"] != before.get("autostart_windows"):
        if os.name == "nt":
            if not winproc.set_autostart(patch["autostart_windows"]):
                raise ApiError(500, "autostart_failed", "error.autostart_failed",
                               "Could not change 'start with Windows'")
        else:
            warnings.append({"key": "warn.autostart_windows_only", "params": {}})

    def fn(cfg: dict) -> None:
        cfg["app"].update(patch)

    try:
        new = store.update(fn, changed=["app"])
    except ConfigError:
        if "autostart_windows" in patch and os.name == "nt":
            winproc.set_autostart(bool(before.get("autostart_windows")))   # roll back the registry
        raise
    out = _app_view(new["app"])
    out["warnings"] = warnings
    return out


@route("GET", "/api/system")
def system(req: Request) -> dict:
    """Machine overview for the UI (Dashboard / Doctor / About)."""
    sm = winproc.system_metrics()
    disks = winproc.list_disks()
    seen = {d["path"].rstrip("\\/").lower() for d in disks}
    try:
        for i in _store().installs():
            p = i.get("path") or ""
            d = winproc.disk_usage(p) if p else None
            if d and d["path"].rstrip("\\/").lower() not in seen:
                d["install_id"] = i.get("id")
                disks.append(d)
                seen.add(d["path"].rstrip("\\/").lower())
    except Exception:
        _log.debug("install disk lookup failed", exc_info=True)
    return {
        "os": f"{platform.system()} {platform.release()}", "os_version": platform.version(),
        "machine": platform.machine(), "cpu_name": winproc.cpu_name(), "cores": os.cpu_count() or 1,
        "cpu": sm["cpu"], "ram_total_mb": sm["ram_total_mb"], "ram_used_mb": sm["ram_used_mb"],
        "disks": disks, "python": platform.python_version(), "frozen": bool(getattr(sys, "frozen", False)),
        "sim": bool(services.sim), "admin": winproc.is_admin(), "version": __version__,
        "data_dir": str(services.data_dir or ""), "uptime_s": round(time.time() - STARTED_AT),
    }


@route("GET", "/api/export")
def export(req: Request) -> Any:
    """Download the config as JSON. `?secrets=1` includes passwords, API key and webhook URLs."""
    from .web.server import json_download
    cfg = _store().get()
    with_secrets = to_bool(req.query.get("secrets"), False)
    out = cfg if with_secrets else strip_secrets(cfg)
    out = dict(out)
    out["_export"] = {"app": APP_ID, "version": __version__, "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "secrets": bool(with_secrets)}
    name = f"ark-server-studio-config-{time.strftime('%Y%m%d-%H%M')}{'-with-secrets' if with_secrets else ''}.json"
    return json_download(out, name)


@route("POST", "/api/import")
def import_(req: Request) -> dict:
    """Import a v1 (old manager) or v2 config.

    Body: the config object itself, or ``{"config": {...}}``, or ``{"path": "C:\\\\...\\\\config.json"}``;
    optional ``"dry_run": true`` returns the report without applying. v2 imports back up the current
    config first (``<data>/backups/config/``).
    """
    from . import config_migrate
    data = req.json
    if not isinstance(data, dict):
        raise ApiError(400, "bad_json", "error.bad_json", "JSON object expected")
    dry = bool(to_bool(data.get("dry_run"), False) or to_bool(req.query.get("dry_run"), False))
    payload: Any
    if isinstance(data.get("path"), str) and "config" not in data and "servers" not in data:
        p = Path(data["path"].strip().strip('"'))
        if p.suffix.lower() != ".json" or not p.is_file():
            raise ApiError(400, "import_file_missing", "error.import_file_missing",
                           "Please choose an existing .json file", path=str(p))
        if p.stat().st_size > 50 * 1024 * 1024:
            raise ApiError(413, "too_large", "error.too_large", "File too large")
        payload = p.read_bytes()
    else:
        payload = {k: v for k, v in data.items() if k != "dry_run"}
    backup_dir = Path(services.data_dir) / "backups" / "config" if services.data_dir else None
    try:
        report = config_migrate.import_config(payload, _store(), backup_dir=backup_dir, dry_run=dry)
    except ConfigError as e:
        raise ApiError(422, "import_invalid", "error.import_invalid", str(e), errors=e.errors[:30]) from None
    if report.get("applied") and services.manager is not None:
        for hook in ("reload_config", "on_config_replaced"):
            fn = getattr(services.manager, hook, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    _log.exception("manager.%s failed after import", hook)
                break
    return report


def url_allowed(url: str) -> bool:
    """True if `url` is one of the allow-listed https destinations (BRANDING.md)."""
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        return False
    if u.scheme != "https" or u.username is not None or u.password is not None or port not in (None, 443):
        return False
    host = (u.hostname or "").lower()
    path = u.path or "/"
    if any(c in url for c in "\r\n\t \"'<>\\"):
        return False
    for h, prefix in _OPEN_URL_RULES:
        if host != h:
            continue
        if prefix == "/" or path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


def _open_in_browser(url: str) -> bool:
    if os.name == "nt":
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        except OSError:
            _log.exception("could not open %s", url)
            return False
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or sys.platform == "darwin"):
        _log.info("no desktop session – not opening %s", url)
        return False
    import webbrowser
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


@route("POST", "/api/open-url")
def open_url(req: Request) -> dict:
    """Open an allow-listed external link (Ko-fi, website, GitLab, CurseForge, wiki) in the system browser.

    The Edge ``--app`` window does not handle new tabs well, so the UI asks the backend.
    """
    data = body(req, "url")
    url = str(data["url"]).strip()
    if not url_allowed(url):
        raise ApiError(403, "url_not_allowed", "error.url_not_allowed", "This link cannot be opened", url=url[:200])
    ok = _open_in_browser(url)
    return {"opened": ok, "url": url}


@route("GET", "/api/activity")
def activity(req: Request) -> dict:
    return JOBS.history.snapshot() if JOBS.history else {"items": [], "unsaved": False}


@route("GET", "/api/jobs")
def list_jobs(req: Request) -> list:
    """All known jobs (newest last); ?active=1 for running ones only, ?server_id= to filter."""
    return JOBS.list(active_only=to_bool(req.query.get("active", "0")), server_id=req.query.get("server_id") or None)


@route("POST", "/api/jobs/{jid}/cancel")
def cancel_job(req: Request) -> dict:
    """Cancel a running cancellable job (install/update/patch day). 404 unknown, 409 not cancellable/finished."""
    job = JOBS.get(req.params["jid"])
    if job is None:
        raise ApiError(404, "job_not_found", "error.job_not_found", "job not found")
    if not JOBS.cancel(job.id):
        raise ApiError(409, "job_not_cancellable", "error.job_not_cancellable", "this job can no longer be cancelled")
    job.publish(force=True)
    return {"ok": True, "job": job.to_dict()}
