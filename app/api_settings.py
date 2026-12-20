"""Settings, presets, effects, raw INI, maps and catalog endpoints (SETTINGS agent, ARCHITECTURE.md §6).

All handlers are defensive: missing services -> 503, unknown server -> 404, invalid values -> 400 with
per-setting errors, INI edits while a server of the install runs -> 409 (`settings.error.ini_running`).
"""
from __future__ import annotations

import copy
import logging
from functools import wraps
from typing import Optional

from pathlib import Path

from . import ini_merge, services, ue_ini
from .catalog import MAX_RAW_INI
from .web.router import ApiError, Request, Response, body, route

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------------------------- helpers
def _settings_write(fn):
    @wraps(fn)
    def protected(req):
        from .manager import ManagerError
        guard = getattr(services.manager, "settings_guard", None)
        if not callable(guard):
            return fn(req)
        try:
            with guard(req.params["sid"]):
                return fn(req)
        except ManagerError as exc:
            raise ApiError(exc.status, exc.code, exc.key, exc.message, **exc.params) from None
        except KeyError:
            raise ApiError(404, "server_not_found", "settings.error.server_not_found") from None
    return protected


def _cat():
    return services.require("catalog")


def _store():
    return services.require("store")


def _lang(req: Request) -> str:
    lang = (req.query or {}).get("lang") or (req.json.get("lang") if isinstance(req.json, dict) else None)
    if not lang:
        try:
            lang = (services.store.app() or {}).get("lang") if services.store else None
        except Exception:
            lang = None
        if lang in (None, "auto"):
            hdr = ""
            try:
                hdr = (req.headers.get("Accept-Language") or "") if req.headers is not None else ""
            except Exception:
                hdr = ""
            lang = "de" if hdr.lower().startswith("de") else "en"
    return "de" if str(lang).lower().startswith("de") else "en"


def _ctx(sid: str) -> tuple[dict, dict, dict, list, list]:
    """-> (cfg, server, install, servers, clusters) as copies."""
    cfg = _store().get()
    server = next((s for s in cfg.get("servers", []) if s.get("id") == sid), None)
    if server is None:
        raise ApiError(404, "server_not_found", "settings.error.server_not_found", "Server not found", sid=sid)
    install = next((i for i in cfg.get("installs", []) if i.get("id") == server.get("install_id")), None)
    if install is None:
        raise ApiError(404, "install_not_found", "settings.error.install_not_found", "Installation not found",
                       install_id=server.get("install_id"))
    return cfg, server, install, cfg.get("servers", []), cfg.get("clusters", [])


def _cluster_of(server: dict, clusters: list) -> Optional[dict]:
    cid = server.get("cluster_id")
    return next((c for c in clusters if c.get("id") == cid), None) if cid else None


def _install_servers(install: dict, servers: list) -> list[dict]:
    return [s for s in servers if s.get("install_id") == install.get("id")]


def _validation_error(errors: dict) -> ApiError:
    return ApiError(400, "invalid_settings", "settings.error.invalid", "Some values are invalid",
                    errors={k: v["text"] for k, v in errors.items()}, error_details=errors)


def _persist(install_id: str, new_settings: Optional[dict], overrides: Optional[dict[str, dict]],
             *, expected_install=None) -> dict:
    """Store install.settings and server.overrides atomically. -> new cfg."""
    from .config_store import ConfigError  # local import: tests may stub the store

    def fn(cfg):
        if expected_install is not None and expected_install not in cfg.get("installs", []):
            raise ue_ini.IniChanged()
        for i in cfg.get("installs", []):
            if i.get("id") == install_id and new_settings is not None:
                i["settings"] = copy.deepcopy(new_settings)
        for s in cfg.get("servers", []):
            if overrides and s.get("id") in overrides:
                if s.get("install_id") != install_id:
                    raise ue_ini.IniChanged()
                s["overrides"] = copy.deepcopy(overrides[s["id"]])
        return cfg

    try:
        return _store().update(fn, changed=["installs", "servers"])
    except ue_ini.IniChanged:
        raise ApiError(409, "ini_changed", "settings.error.ini_changed") from None
    except ConfigError as e:
        raise ApiError(400, "invalid_config", "settings.error.save_failed", str(e), reason="; ".join(e.errors))
    except OSError as e:
        raise ApiError(500, "save_failed", "settings.error.save_failed", str(e), reason=str(e))


def _apply_to_ini(cfg: dict, install_id: str, lang: str) -> dict:
    """Write the INIs if no server of the install runs; else mark servers 'needs restart'."""
    cat = _cat()
    install = next(i for i in cfg["installs"] if i["id"] == install_id)
    servers = cfg.get("servers", [])
    running = cat.install_running(install_id, servers)
    if running:
        mgr = services.manager
        for sid in running:
            fn = getattr(mgr, "mark_needs_restart", None) if mgr is not None else None
            if callable(fn):
                try:
                    fn(sid)
                except Exception:
                    _log.exception("mark_needs_restart failed")
        return {"written": False, "running": running,
                "warnings": [cat_msg("settings.warn.ini_running", lang)]}
    try:
        rep = cat.write_install_ini_report(install, servers, cfg.get("clusters", []), lang=lang)
    except Exception as e:  # never lose the saved settings because of an INI problem
        _log.exception("write_install_ini failed")
        return {"written": False, "running": [], "warnings": [cat_msg("settings.warn.ini_write_failed", lang,
                                                                       file="INI", reason=str(e))]}
    return {"written": rep["written"], "running": [], "warnings": rep["warnings"], "changed_files": rep["changed"]}


def cat_msg(key: str, lang: str = "en", /, **params) -> dict:
    from .catalog import msg
    return msg(key, lang, **params)


# ---------------------------------------------------------------------------------------------- catalog/meta
@route("GET", "/api/catalog")
def get_catalog(req: Request):
    cat = _cat()
    inm = ""
    try:
        inm = (req.headers.get("If-None-Match") or "") if req.headers is not None else ""
    except Exception:
        inm = ""
    hdrs = {"ETag": cat.etag, "Cache-Control": "no-cache"}
    if inm and cat.etag in [t.strip() for t in inm.split(",")]:
        return Response(status=304, body=b"", content_type="application/json; charset=utf-8", headers=hdrs)
    return Response(status=200, body=cat.catalog_bytes(), content_type="application/json; charset=utf-8", headers=hdrs)


@route("GET", "/api/catalog/meta")
def get_catalog_meta(req: Request):
    return _cat().meta()


@route("GET", "/api/maps")
def get_maps(req: Request):
    return _cat().maps()


@route("GET", "/api/presets")
def get_presets(req: Request):
    return _cat().presets_meta()


@route("GET", "/api/dinos")
def get_dinos(req: Request):
    return _cat().dinos()


@route("POST", "/api/effects")
def post_effects(req: Request):
    data = body(req)
    cat = _cat()
    lang = _lang(req)
    values = data.get("values") or {}
    if not isinstance(values, dict):
        raise ApiError(400, "bad_values", "settings.error.type_list", "values must be an object")
    base = {}
    sid = data.get("server_id")
    if sid:
        _, server, install, _, _ = _ctx(str(sid))
        base = cat.sparse({k: v for k, v in cat.effective(install, server).items() if v is not None})
    merged = dict(base)
    for k, v in values.items():
        rid = cat.resolve_id(k) or k
        merged[rid] = v
    errors = cat.validate_values(values, lang=lang)
    fx = cat.effects(merged, lang=lang)
    fx["errors"] = {k: v["text"] for k, v in errors.items()}
    return fx


# ---------------------------------------------------------------------------------------------- per-server settings
@route("GET", "/api/servers/{sid}/settings")
def get_settings(req: Request):
    cat = _cat()
    lang = _lang(req)
    cfg, server, install, servers, clusters = _ctx(req.params["sid"])
    eff = cat.effective(install, server)
    stored, warns = cat.clean_settings(install.get("settings") or {})
    ov, _ = cat.clean_settings(server.get("overrides") or {})
    shared = [s["id"] for s in _install_servers(install, servers) if s["id"] != server["id"]]
    try:
        foreign = cat.ini_foreign(install, servers)
    except Exception:
        _log.exception("ini_foreign failed")
        foreign = {}
    running = cat.install_running(install["id"], servers)
    cluster = _cluster_of(server, clusters)
    fx = cat.effects(eff, lang=lang)
    return {
        "values": eff,
        "install_values": stored,
        "overrides": ov,
        "sources": cat.sources(install, server),
        "defaults_changed": sorted(stored.keys() | ov.keys()),
        "shared_with": shared,
        "ini_paths": cat.ini_paths(install),
        "ini_foreign": foreign,
        "preset": cat.detect_preset(install.get("settings") or {}),
        "cluster": {"id": cluster["id"], "name": cluster.get("name"),
                    "managed_ids": [e["id"] for e in cat.entries if e.get("cluster_transfer")]} if cluster else None,
        "running": bool(running),
        "running_servers": running,
        "effects": fx,
        "hints": fx["hints"],
        "warnings": warns,
        "history_count": len(cat.history_load(install["id"])),
        "cmdline_preview": {"overrides": cat.cmdline_overrides(server, install, servers),
                            "switches": cat.cmdline_switches(server, install)},
    }


def _changes_from_body(data: dict) -> dict:
    for f in ("values", "overrides"):
        if f in data and data[f] is not None and not isinstance(data[f], dict):
            raise ApiError(400, "bad_values", "settings.error.type_list", f"{f} must be an object", field=f)
    for f in ("reset", "reset_overrides"):
        if f in data and data[f] is not None and not isinstance(data[f], list):
            raise ApiError(400, "bad_values", "settings.error.type_list", f"{f} must be a list", field=f)
    return {"values": data.get("values") or {}, "reset": data.get("reset") or [],
            "overrides": data.get("overrides") or {}, "reset_overrides": data.get("reset_overrides") or []}


@route("POST", "/api/servers/{sid}/settings/preview")
def preview_settings(req: Request):
    cat = _cat()
    lang = _lang(req)
    data = body(req)
    ch = _changes_from_body(data)
    cfg, server, install, servers, clusters = _ctx(req.params["sid"])
    running = bool(cat.install_running(install["id"], servers))
    pv = cat.preview(install, server, ch["values"], ch["reset"], ch["overrides"], ch["reset_overrides"],
                     running=running, cluster=_cluster_of(server, clusters), lang=lang)
    pv.pop("settings", None)
    pv.pop("overrides", None)
    return pv


@route("PUT", "/api/servers/{sid}/settings")
@_settings_write
def put_settings(req: Request):
    cat = _cat()
    lang = _lang(req)
    data = body(req)
    ch = _changes_from_body(data)
    cfg, server, install, servers, clusters = _ctx(req.params["sid"])
    new_s, new_ov, errors = cat.apply_changes(install, server, ch["values"], ch["reset"], ch["overrides"],
                                              ch["reset_overrides"])
    if errors:
        raise _validation_error(errors)
    changes = cat.diff(install, server, new_s, new_ov, lang)
    if not changes:
        return {"saved": False, "changes": [], "restart_required": False, "warnings": [], "written": False}
    undo_ts = cat.history_push(install, servers, "user")
    cfg2 = _persist(install["id"], new_s, {server["id"]: new_ov}, expected_install=install)
    res = _apply_to_ini(cfg2, install["id"], lang)
    eff = cat.effective(dict(install, settings=new_s), dict(server, overrides=new_ov))
    warnings = res["warnings"] + cat.dependency_warnings(eff, {c["id"] for c in changes}, lang)
    return {"saved": True, "undo_ts": undo_ts, "changes": changes, "restart_required": bool(res.get("running")),
            "written": res["written"], "warnings": warnings}


@route("GET", "/api/servers/{sid}/settings/history")
def get_history(req: Request):
    cat = _cat()
    _, server, install, _, _ = _ctx(req.params["sid"])
    return {"entries": cat.history_list(install["id"], _lang(req))}


@route("POST", "/api/servers/{sid}/settings/undo")
@_settings_write
def post_undo(req: Request):
    cat = _cat()
    lang = _lang(req)
    data = req.json if isinstance(req.json, dict) else {}
    cfg, server, install, servers, clusters = _ctx(req.params["sid"])
    entries = cat.history_load(install["id"])
    index = data.get("index")
    if index is not None:
        if not isinstance(index, int) or isinstance(index, bool):
            raise ApiError(400, "bad_index", "settings.error.unknown_version", "index must be an integer")
        # API index is the stored index (history_list returns it)
    if index is None:
        index = len(entries) - 1
    snap = entries[index] if 0 <= index < len(entries) else None
    if snap is None:
        raise ApiError(409 if not entries else 404, "no_history", "settings.error.no_history", "Nothing to undo")
    member_ids = {s["id"] for s in _install_servers(install, servers)}
    ov = {k: v for k, v in (snap.get("overrides") or {}).items() if k in member_ids}
    before_server = server
    if data.get("ts") is not None and data["ts"] != snap.get("ts"):
        raise ApiError(409, "history_changed", "settings.error.unknown_version")
    cfg2 = _persist(install["id"], snap.get("settings") or {}, ov, expected_install=install)
    try:
        # Only consume the snapshot after the Store has accepted the change.
        cat.history_pop(install["id"], index, expected=entries)
    except OSError:
        _log.warning("Settings restored but could not trim undo history")
    new_install = next(i for i in cfg2["installs"] if i["id"] == install["id"])
    new_server = next(s for s in cfg2["servers"] if s["id"] == server["id"])
    changes = cat.diff(install, before_server, new_install.get("settings") or {}, new_server.get("overrides") or {}, lang)
    res = _apply_to_ini(cfg2, install["id"], lang)
    return {"restored": True, "changes": changes, "written": res["written"],
            "restart_required": bool(res.get("running")), "warnings": res["warnings"]}


@route("POST", "/api/servers/{sid}/settings/import-ini")
@_settings_write
def post_import_ini(req: Request):
    """Take over catalog values found in the INI files that the manager does not know yet."""
    cat = _cat()
    lang = _lang(req)
    data = body(req)
    ids = data.get("ids")
    if "ids" in data and (not isinstance(ids, list) or not all(isinstance(k, str) for k in ids)):
        raise ApiError(400, "bad_values", "settings.error.type_list", "ids must be a list of strings", field="ids")
    cfg, server, install, servers, clusters = _ctx(req.params["sid"])
    foreign = cat.ini_foreign(install, servers)
    if ids is not None:
        selected = set(ids)
        foreign = {k: v for k, v in foreign.items() if k in selected}
    if not foreign:
        return {"imported": [], "count": 0}
    cur, _ = cat.clean_settings(install.get("settings") or {})
    cur.update(foreign)
    cat.history_push(install, servers, "import")
    _persist(install["id"], cat.sparse(cur), None, expected_install=install)
    cat.mark_imported(install["id"], foreign)
    return {"imported": sorted(foreign), "count": len(foreign),
            "warnings": [cat_msg("settings.warn.imported", lang, count=len(foreign))]}


@route("POST", "/api/servers/{sid}/preset")
@_settings_write
def post_preset(req: Request):
    cat = _cat()
    lang = _lang(req)
    data = body(req, "preset")
    mode = data.get("mode")
    if mode not in (None, "merge", "replace"):
        raise ApiError(400, "bad_mode", "settings.error.option", "mode must be merge or replace", options="merge, replace")
    try:
        values, replace = cat.preset_changes(str(data["preset"]), mode)
    except KeyError:
        raise ApiError(404, "unknown_preset", "settings.error.unknown_preset", "Unknown preset", preset=data["preset"])
    cfg, server, install, servers, clusters = _ctx(req.params["sid"])
    running = bool(cat.install_running(install["id"], servers))
    pv = cat.preview(install, server, values, replace=replace, running=running,
                     cluster=_cluster_of(server, clusters), lang=lang)
    if pv["error_details"]:
        raise _validation_error(pv["error_details"])
    p = cat.preset(str(data["preset"]))
    pname = p.get("name_de" if lang == "de" else "name_en") or p["id"]
    if data.get("dry_run"):
        out = {k: v for k, v in pv.items() if k not in ("settings", "overrides")}
        out.update(dry_run=True, preset=p["id"], mode="replace" if replace else "merge")
        return out
    if not pv["changes"]:
        return {"saved": False, "changes": [], "preset": p["id"], "warnings": [], "written": False,
                "restart_required": False}
    cat.history_push(install, servers, "preset", {"preset": pname})
    cfg2 = _persist(install["id"], pv["settings"], None, expected_install=install)
    res = _apply_to_ini(cfg2, install["id"], lang)
    return {"saved": True, "preset": p["id"], "mode": "replace" if replace else "merge", "changes": pv["changes"],
            "written": res["written"], "restart_required": bool(res.get("running")),
            "warnings": res["warnings"] + pv["warnings"]}


# ---------------------------------------------------------------------------------------------- raw INI
def _which(req: Request) -> str:
    w = str(req.params.get("file", "")).lower()
    aliases = {"gus": "gus", "gameusersettings": "gus", "gameusersettings.ini": "gus", "game": "game", "game.ini": "game"}
    if w not in aliases:
        raise ApiError(404, "unknown_file", "settings.error.unknown_file", "Unknown INI file", file=w)
    return aliases[w]


@route("GET", "/api/servers/{sid}/ini/{file}")
def get_raw_ini(req: Request):
    cat = _cat()
    which = _which(req)
    cfg, server, install, servers, clusters = _ctx(req.params["sid"])
    try:
        info = cat.read_raw(install, which)
    except OSError as e:
        raise ApiError(500, "read_failed", "settings.error.save_failed", str(e), reason=str(e))
    running = cat.install_running(install["id"], servers)
    info["running"] = bool(running)
    info["editable"] = not running or not install.get("raw_ini_guard", True)
    info["target"] = ini_merge.target(install, which)
    return info


@route("PUT", "/api/servers/{sid}/ini/{file}")
@_settings_write
def put_raw_ini(req: Request):
    cat = _cat()
    lang = _lang(req)
    which = _which(req)
    data = body(req, "text")
    cfg, server, install, servers, clusters = _ctx(req.params["sid"])
    running = cat.install_running(install["id"], servers)
    if running and install.get("raw_ini_guard", True):
        raise ApiError(409, "ini_running", "settings.error.ini_running", "Stop the server first", servers=running)
    try:
        with cat._install_lock(install["id"]):
            if "target" in data and data["target"] != ini_merge.target(install, which):
                raise ApiError(409, "ini_target", "settings.error.ini_target")
            path = Path(cat.ini_paths(install)[which])
            previous = path.read_bytes() if path.exists() else None
            revision = ini_merge.revision(install, which, previous)
            if data.get("revision") is not None and data["revision"] != revision:
                raise ue_ini.IniChanged()
            text = data["text"]
            plan = {}
            if "base" in data:
                selections = data.get("choices") or {}
                if (not isinstance(selections, dict) or len(selections) > 64 or
                        (selections or not data.get("dry_run")) and not data.get("revision")):
                    raise ue_ini.IniChanged()
                current = ue_ini.decode_bytes(previous or b"")[0]
                for raw in (data["base"], text, current):
                    if (not isinstance(raw, str) or "\x00" in raw or "\ufffd" in raw
                            or len(raw.encode("utf-8", "replace")) > MAX_RAW_INI):
                        raise ApiError(400, "ini_invalid", "settings.error.ini_invalid")
                text, plan = ini_merge.merge(data["base"], text, current, selections)
                if text is None:
                    if data.get("dry_run"):
                        return {"ok": False, "revision": revision, **plan}
                    raise ue_ini.IniChanged()
            v = cat.validate_raw(text, which, lang)
            if not v["ok"] and data.get("force") is not True:
                raise ApiError(400, "ini_invalid", "settings.error.ini_invalid", "INI has errors",
                               errors=v["errors"], warnings=v["warnings"])
            if v["ok"] and "base" in data:
                try:
                    cat.check_raw_merge(install, which, data["base"], data["text"], v["values"])
                except ue_ini.IniChanged:
                    raise ApiError(409, "ini_pending", "settings.error.ini_pending") from None
            if data.get("dry_run"):
                return {**v, "revision": revision, **plan}
            cat.history_push(install, servers, "raw_ini", {"file": path.name})
            res = cat.write_raw(install, which, text, expected=previous, base=data.get("base"),
                                draft=data["text"] if "base" in data else None,
                                commit=lambda values: _persist(install["id"], values, None,
                                                               expected_install=install))
    except ue_ini.IniChanged:
        raise ApiError(409, "ini_changed", "settings.error.ini_changed") from None
    except ue_ini.IniRollbackError:
        raise ApiError(409, "ini_rollback", "settings.error.ini_rollback") from None
    except OSError as exc:
        raise ApiError(500, "save_failed", "settings.error.save_failed", reason=type(exc).__name__) from None
    return {"saved": True, "changed": res["changed"], "warnings": v["warnings"], "errors": v["errors"],
            "imported": res["imported"], **plan}


@route("GET", "/api/servers/{sid}/ini/{file}/history")
def get_raw_history(req: Request):
    cat = _cat()
    which = _which(req)
    _, server, install, _, _ = _ctx(req.params["sid"])
    return {"versions": cat.read_raw(install, which).get("history", [])}


@route("POST", "/api/servers/{sid}/ini/{file}/restore")
def post_raw_restore(req: Request):
    """Returns the text of an old version; with apply:true it is validated and written like a PUT."""
    cat = _cat()
    which = _which(req)
    data = body(req, "version")
    _, server, install, _, _ = _ctx(req.params["sid"])
    try:
        old = cat.restore_raw(install, which, str(data["version"]))
    except (KeyError, OSError):
        raise ApiError(404, "unknown_version", "settings.error.unknown_version", "Unknown version")
    if data.get("apply") is not True:
        return old
    req.json = {"text": old["text"], "force": data.get("force") is True, "lang": data.get("lang"),
                "revision": data.get("revision"), "target": data.get("target", ini_merge.target(install, which))}
    out = put_raw_ini(req)
    out["version"] = old["version"]
    return out
