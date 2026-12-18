"""api_engine_b.py - HTTP endpoints for mods, players & chat, RCON console and network (ENGINE-B).

Rows of ARCHITECTURE §6 owned by ENGINE-B plus a few documented extras (see CONTRACT_CHANGES.md):
  GET  /api/mods/info?ids=1,2[&force=1]
  GET  /api/mods/resolve?q=<id|url|slug|list>
  GET  /api/servers/{sid}/mods                 (extra) mod rows + validation issues + pending updates
  POST /api/servers/{sid}/mods/check           (extra) {lookup?:true} full validation with CurseForge lookup
  POST /api/servers/{sid}/mods/check-updates   (extra) run the update check now
  GET  /api/servers/{sid}/players
  POST /api/servers/{sid}/players/{eos}/{kick|ban|unban|whitelist|unwhitelist|message}   body {text?, name?}
  POST /api/servers/{sid}/rcon                 {command, confirm?, timeout?} -> {output, ms, no_response}
  GET  /api/rcon/commands                      curated command list (de/en, dangerous flags)
  GET  /api/servers/{sid}/chat?limit=500 ; POST /api/servers/{sid}/chat {text}  (extra: ServerChat to all)
  GET  /api/network[?server_id=&force=1]
  GET  /api/servers/{sid}/firewall (extra) ; POST /api/servers/{sid}/firewall -> {job}
  GET  /api/servers/{sid}/listing[?force=1]
  GET  /api/servers/{sid}/join                 (extra)
"""
from __future__ import annotations

import logging
import time

from . import rcon as rconmod
from . import services
from .rcon import RconAuthError, RconConnectionError, RconError, RconTimeout
from .web.router import ApiError, Request, body, route

_log = logging.getLogger(__name__)

MAX_COMMAND_LEN = 2000


# ------------------------------------------------------------------ helpers
def _truthy(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _server(sid: str) -> dict:
    store = services.require("store")
    try:
        return store.server(sid)
    except KeyError:
        raise ApiError(404, "server_not_found", "error.server_not_found", "Server not found", sid=sid) from None


def _manager():
    return services.require("manager")


def _is_running(sid: str) -> bool:
    try:
        return bool(_manager().is_running(sid))
    except ApiError:
        raise
    except Exception:  # noqa: BLE001
        return False


def _require_running(sid: str) -> None:
    if not _is_running(sid):
        raise ApiError(409, "not_running", "rcon.error.not_running",
                       "The server is not running - start it first.", sid=sid)


def _rcon_error(e: Exception) -> ApiError:
    if isinstance(e, RconAuthError):
        return ApiError(502, "rcon_auth", "rcon.error.auth", "RCON login failed: the admin password does not match. "
                        "Restart the server so the manager can write the password again.")
    if isinstance(e, RconTimeout):
        return ApiError(504, "rcon_timeout", "rcon.error.timeout", "The server did not answer in time. It may still "
                        "be loading - try again in a moment.")
    if isinstance(e, (RconConnectionError, OSError)):
        return ApiError(502, "rcon_connection", "rcon.error.connection", "Cannot reach the server console (RCON). "
                        "It may still be starting.", detail=str(e)[:200])
    return ApiError(502, "rcon_failed", "rcon.error.failed", "The server did not answer the command: {detail}",
                    detail=str(e)[:200])


def _player_error(e) -> ApiError:
    return ApiError(e.status, e.key.rsplit(".", 1)[-1], e.key, e.text, **e.params)


# ------------------------------------------------------------------ mods
@route("GET", "/api/mods/info")
def mods_info(req: Request):
    mods = services.require("mods")
    raw = str(req.query.get("ids") or "")
    ids = [x for x in raw.replace(";", ",").replace(" ", ",").split(",") if x.strip()]
    if not ids:
        return []
    if len(ids) > 100:
        raise ApiError(400, "too_many_ids", "mods.error.too_many", "At most 100 mods per request.", max=100)
    return mods.info(ids, force=_truthy(req.query.get("force")))


@route("GET", "/api/mods/resolve")
def mods_resolve(req: Request):
    mods = services.require("mods")
    q = str(req.query.get("q") or "")
    if len(q) > 4000:
        raise ApiError(400, "too_long", "mods.error.invalid", "Input too long.")
    return mods.resolve(q, lookup=not _truthy(req.query.get("offline")))


@route("GET", "/api/servers/{sid}/mods")
def server_mods(req: Request):
    _server(req.params["sid"])
    return services.require("mods").server_mods(req.params["sid"], lookup=_truthy(req.query.get("lookup")))


@route("POST", "/api/servers/{sid}/mods/check")
def server_mods_check(req: Request):
    srv = _server(req.params["sid"])
    data = req.json if isinstance(req.json, dict) else {}
    # optional unsaved draft from the editor: {"mods": [...], "passive_mods": [...], "map": ...}
    for k in ("mods", "passive_mods", "map", "custom_map", "platforms"):
        if k in data:
            srv[k] = data[k]
    return services.require("mods").validate(srv, lookup=data.get("lookup", True) is not False)


@route("POST", "/api/servers/{sid}/mods/check-updates")
def server_mods_check_updates(req: Request):
    sid = req.params["sid"]
    _server(sid)
    mods = services.require("mods")
    return {"updates": mods.check_updates(sid), "checked_at": mods.last_check(sid)}


# ------------------------------------------------------------------ players & chat
@route("GET", "/api/servers/{sid}/players")
def players_list(req: Request):
    sid = req.params["sid"]
    _server(sid)
    return services.require("players").snapshot(sid)


@route("POST", "/api/servers/{sid}/players/{eos}/{action}")
def players_action(req: Request):
    from .players import PlayerActionError
    sid = req.params["sid"]
    _server(sid)
    data = req.json if isinstance(req.json, dict) else {}
    try:
        return services.require("players").action(sid, req.params["eos"], req.params["action"],
                                                  text=data.get("text"), name=data.get("name"))
    except PlayerActionError as e:
        raise _player_error(e) from None


@route("GET", "/api/servers/{sid}/chat")
def chat_list(req: Request):
    sid = req.params["sid"]
    _server(sid)
    try:
        limit = int(req.query.get("limit") or 500)
    except ValueError:
        limit = 500
    return services.require("players").chat(sid, limit=limit)


@route("POST", "/api/servers/{sid}/chat")
def chat_send(req: Request):
    sid = req.params["sid"]
    _server(sid)
    text = " ".join(str(body(req, "text").get("text") or "").split())
    if not text:
        raise ApiError(400, "empty_message", "players.error.empty_message", "Please enter a message.")
    if len(text) > 500:
        raise ApiError(400, "message_too_long", "players.error.message_too_long", "The message is too long (max 500).")
    _require_running(sid)
    try:
        _manager().rcon(sid, "ServerChat " + text, timeout=10.0)
    except RconError as e:
        raise _rcon_error(e) from None
    return {"ok": True}


# ------------------------------------------------------------------ RCON console
@route("GET", "/api/rcon/commands")
def rcon_commands(req: Request):
    lang = str(req.query.get("lang") or "").lower()
    out = []
    for c in rconmod.COMMAND_CATALOG:
        d = dict(c, desc=dict(c["desc"]))
        if lang in ("de", "en"):
            d["description"] = c["desc"][lang]
        out.append(d)
    return out


@route("POST", "/api/servers/{sid}/rcon")
def rcon_exec(req: Request):
    sid = req.params["sid"]
    _server(sid)
    data = body(req, "command")
    cmd = str(data.get("command") or "").strip()
    if not cmd:
        raise ApiError(400, "empty_command", "rcon.error.empty", "Please enter a command.")
    if len(cmd) > MAX_COMMAND_LEN or any(ch in cmd for ch in "\x00\r\n"):
        raise ApiError(400, "bad_command", "rcon.error.bad_command",
                       "Only one single-line command at a time (max 2000 characters).")
    info = rconmod.command_info(cmd)
    if rconmod.is_dangerous(cmd) and data.get("confirm") is not True:
        raise ApiError(409, "confirm_required", "rcon.error.confirm_required",
                       "'{command}' can change or delete game data. Please confirm.",
                       command=(info or {}).get("command") or cmd.split(" ", 1)[0],
                       description=(info or {}).get("desc"))
    _require_running(sid)
    verb = rconmod._verb(cmd)
    if verb == "getchat":
        # GetChat is a destructive read owned by the chat poller -> answer from the collected chat
        players = services.players
        lines = players.chat(sid, limit=50) if players is not None else []
        txt = "\n".join(f"{c.get('name') + ': ' if c.get('name') else ''}{c.get('text', '')}" for c in lines)
        return {"output": txt, "ms": 0, "no_response": not txt, "from_chat_log": True}
    try:
        timeout = float(data.get("timeout") or (120.0 if verb == "saveworld" else 15.0))
    except (TypeError, ValueError, OverflowError):
        timeout = 15.0
    timeout = max(1.0, min(timeout, 300.0))
    t0 = time.monotonic()
    try:
        out = _manager().rcon(sid, cmd, timeout=timeout)
    except RconError as e:
        raise _rcon_error(e) from None
    except ValueError as e:
        raise ApiError(400, "bad_command", "rcon.error.bad_command", str(e)) from None
    ms = int((time.monotonic() - t0) * 1000)
    nr = rconmod.is_no_response(out)
    _log.info("console command on %s: %s", sid, verb)
    return {"output": "" if nr else (out or "").rstrip(), "ms": ms, "no_response": nr, "ok": True}


# ------------------------------------------------------------------ network
@route("GET", "/api/network")
def network_overview(req: Request):
    net = services.require("network")
    sid = req.query.get("server_id") or None
    if sid:
        _server(sid)
    return net.overview(server_id=sid, force=_truthy(req.query.get("force")))


@route("GET", "/api/servers/{sid}/firewall")
def firewall_status(req: Request):
    sid = req.params["sid"]
    _server(sid)
    return services.require("network").firewall_status(sid, force=_truthy(req.query.get("force")))


@route("POST", "/api/servers/{sid}/firewall")
def firewall_create(req: Request):
    sid = req.params["sid"]
    _server(sid)
    job = services.require("network").firewall_job(sid)
    return {"job": job.to_dict()}


@route("GET", "/api/servers/{sid}/listing")
def server_listing(req: Request):
    sid = req.params["sid"]
    _server(sid)
    return services.require("network").listing(sid, force=_truthy(req.query.get("force")))


@route("GET", "/api/servers/{sid}/join")
def server_join(req: Request):
    sid = req.params["sid"]
    _server(sid)
    return services.require("network").join_info(sid)
