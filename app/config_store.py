"""Versioned, validated, atomically-saved configuration (schema v2). See ARCHITECTURE.md §3.

Guarantees (audit C3):
* One in-process store, RLock-protected; readers get deep copies of the in-memory state and never read the
  file, so a save can never race a read.
* Atomic save: unique tmp file + fsync + ``os.replace`` (retried on Windows AV/indexer locks). Before every
  save the previous *known-good* content is written to ``config.json.bak``; there is never a moment without a
  valid ``config.json`` on disk.
* Never resets to defaults on a parse error: a corrupt file is renamed to ``config.corrupt-<ts>.json`` and the
  ``.bak`` is loaded (toast + notice). Only if no backup exists the store starts fresh – the damaged file is kept.
* Validation never bricks the app: `update()` only rejects errors *introduced* by the change, so a pre-existing
  problem (e.g. hand-edited file) does not block unrelated saves. Loading repairs what can be repaired
  (types, missing keys, duplicate ids) and reports the rest as notices.

Public API (stable): ConfigStore(path).get/update/server/install/cluster/servers/app, plus module functions
gen_id, gen_password, default_app, new_install, new_cluster, new_server, default_config, validate, find,
strip_secrets, public_server, public_install, ConfigError, SCHEMA.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import sim_guard
from .events import BUS, toast
from .util import atomic_write_bytes, gen_id, gen_password, to_bool, to_int

_log = logging.getLogger(__name__)
SCHEMA = 2

__all__ = ["SCHEMA", "ConfigError", "ConfigStore", "gen_id", "gen_password", "default_app", "new_install",
           "new_cluster", "new_server", "default_config", "validate", "find", "strip_secrets",
           "public_server", "public_install", "repair", "SECRET_FIELDS"]


class ConfigError(ValueError):
    """Raised by ConfigStore.update when the new config is invalid. `.errors` = list of messages."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


# =============================================================================
# defaults / factories
# =============================================================================
def default_app() -> dict:
    return {"lang": "auto", "theme": "auto", "autostart_windows": False, "start_minimized": False,
            "close_to_tray": False, "first_run_done": False, "curseforge_api_key": "",
            "steamcmd_dir": "", "default_install_root": "", "lan_access": False, "lan_pin": "",
            "telemetry": False, "backup_root": ""}


def default_transfer() -> dict:
    return {"PreventDownloadSurvivors": False, "PreventDownloadItems": False,
            "PreventDownloadDinos": False, "PreventUploadSurvivors": False,
            "PreventUploadItems": False, "PreventUploadDinos": False,
            "noTributeDownloads": False, "TributeCharacterExpirationSeconds": 0,
            "TributeDinoExpirationSeconds": 86400, "TributeItemExpirationSeconds": 86400,
            "MaxTributeDinos": 20, "MaxTributeItems": 50}


def new_install(path: str, name: str = "Hauptinstallation") -> dict:
    return {"id": gen_id("i"), "name": name, "path": path, "branch": "public", "buildid": None,
            "updated_at": None, "admin_password": gen_password(), "settings": {}, "raw_ini_guard": True}


def new_cluster(name: str, root_dir: str) -> dict:
    import secrets
    sep = "\\" if ("\\" in (root_dir or "") or os.name == "nt") else "/"
    return {"id": gen_id("c"), "name": name, "cluster_id": "si-" + secrets.token_hex(5),
            "dir": (root_dir.rstrip("\\/") + sep + "clusters") if root_dir else "", "platforms": "ALL",
            "no_transfer_from_filtering": True, "transfer": default_transfer(), "start_gap_s": 45}


def default_schedule() -> dict:
    return {"id": gen_id("j"), "kind": "restart", "enabled": True, "at": "05:00", "every_min": None,
            "days": [0, 1, 2, 3, 4, 5, 6], "countdown_min": 15, "command": "", "only_if_empty": False,
            "label": ""}


def new_server(name: str, map_id: str, install_id: str, game_port: int = 7777, rcon_port: int = 27020) -> dict:
    return {"id": gen_id("s"), "name": name, "map": map_id, "custom_map": "", "install_id": install_id,
            "cluster_id": None, "ports": {"game": game_port, "rcon": rcon_port},
            "session_name": name, "player_slots": 20, "server_password": "", "platforms": "ALL",
            "battleye": False, "mods": [], "passive_mods": [], "overrides": {}, "extra_args": "",
            "alt_save_dir": "", "autostart": False, "order": 1, "priority": "normal", "affinity": [],
            "auto_update": {"enabled": True, "check_every_min": 30, "countdown_min": 15, "mods_too": True,
                            "policy": "next_restart"},
            "watchdog": {"enabled": True, "hang_detection": True, "max_restarts": 3, "window_min": 30},
            "backup": {"dir": "", "keep_last": 24, "keep_daily": 7, "keep_weekly": 4, "on_stop": True,
                       "before_update": True, "every_min": 60, "include_cluster": True},
            "schedules": [default_schedule()],
            "messages_lang": "de", "restart_when_empty": False}


def new_webhook(name: str = "Discord", url: str = "") -> dict:
    return {"id": gen_id("w"), "name": name, "url": url, "enabled": True,
            "events": ["start", "stop", "crash", "update", "backup_failed", "countdown", "player_join",
                       "player_leave"], "servers": []}


def default_config() -> dict:
    return {"schema": SCHEMA, "app": default_app(), "installs": [], "clusters": [], "servers": [],
            "notifications": {"discord": [], "windows_toasts": True}}


# =============================================================================
# repair / fill defaults
# =============================================================================
_SERVER_TEMPLATE_SKIP = ("id", "name", "session_name", "install_id", "schedules")


def _fill_defaults(cfg: dict, notes: list[str]) -> dict:
    """Add missing keys from defaults (forward compatible, never removes user data)."""
    base = default_config()
    for k, v in base.items():
        if k not in cfg or (isinstance(v, (dict, list)) and not isinstance(cfg[k], type(v))):
            cfg[k] = copy.deepcopy(v)
    for k, v in default_app().items():
        cfg["app"].setdefault(k, v)
    if not isinstance(cfg["notifications"].get("discord"), list):
        cfg["notifications"]["discord"] = []
    cfg["notifications"].setdefault("windows_toasts", True)
    tmpl = new_server("x", "TheIsland_WP", "i")
    for s in [s for s in cfg["servers"] if isinstance(s, dict)]:
        for k, v in tmpl.items():
            if k in _SERVER_TEMPLATE_SKIP:
                continue
            if k not in s:
                s[k] = copy.deepcopy(v)
            elif isinstance(v, dict) and isinstance(s[k], dict):
                for kk, vv in v.items():
                    s[k].setdefault(kk, copy.deepcopy(vv))
        s.setdefault("schedules", [])
        s.setdefault("name", "ARK Server")
        s.setdefault("session_name", s["name"])
    inst_tmpl = new_install("")
    for i in [i for i in cfg["installs"] if isinstance(i, dict)]:
        for k, v in inst_tmpl.items():
            if k not in ("id", "admin_password"):
                i.setdefault(k, copy.deepcopy(v))
        if not i.get("admin_password"):
            i["admin_password"] = gen_password()
            notes.append("generated missing installation password")
    for c in [c for c in cfg["clusters"] if isinstance(c, dict)]:
        c.setdefault("platforms", "ALL")
        c.setdefault("no_transfer_from_filtering", True)
        c.setdefault("start_gap_s", 45)
        c.setdefault("dir", "")
        t = c.setdefault("transfer", {})
        if isinstance(t, dict):
            for k, v in default_transfer().items():
                t.setdefault(k, v)
    for w in [w for w in cfg["notifications"]["discord"] if isinstance(w, dict)]:
        for k, v in new_webhook().items():
            if k != "id":
                w.setdefault(k, copy.deepcopy(v))
    return cfg


def _coerce_int(d: dict, key: str) -> None:
    if key in d and (not isinstance(d[key], int) or isinstance(d[key], bool)):
        v = to_int(d.get(key))
        if v is not None:
            d[key] = v


def repair(cfg: dict) -> list[str]:
    """Fix what can be fixed safely in place (types, ids, dangling references). Returns notes."""
    notes: list[str] = []
    _fill_defaults(cfg, notes)
    cfg["app"]["close_to_tray"] = False
    for coll in ("installs", "clusters", "servers"):
        kept = []
        for o in cfg[coll]:
            if isinstance(o, dict):
                kept.append(o)
            else:
                notes.append(f"{coll}: removed a malformed entry")
        cfg[coll] = kept
    seen: set[str] = set()
    prefix = {"installs": "i", "clusters": "c", "servers": "s"}
    for coll in ("installs", "clusters", "servers"):
        for o in cfg[coll]:
            if not o.get("id") or not isinstance(o["id"], str) or o["id"] in seen:
                old = o.get("id")
                o["id"] = gen_id(prefix[coll])
                notes.append(f"{coll}: gave entry {old!r} a new id {o['id']}")
            seen.add(o["id"])
    for s in cfg["servers"]:
        ports = s.get("ports") if isinstance(s.get("ports"), dict) else {}
        s["ports"] = ports
        for k in ("game", "rcon"):
            _coerce_int(ports, k)
        for k in ("player_slots", "order"):
            _coerce_int(s, k)
        if not isinstance(s.get("map"), str) or not s.get("map"):
            s["map"] = "TheIsland_WP"
            notes.append(f"server {s['id']}: map was missing – set to The Island")
        if not isinstance(s.get("mods"), list):
            s["mods"] = []
        s["mods"] = [{"id": str(m), "enabled": True} if isinstance(m, (str, int)) and not isinstance(m, bool)
                     else m for m in s["mods"]]
        for k in ("battleye", "autostart", "restart_when_empty"):
            if not isinstance(s.get(k), bool):
                s[k] = to_bool(s.get(k), False)
    inst_ids = [i["id"] for i in cfg["installs"]]
    if len(inst_ids) == 1:
        for s in cfg["servers"]:
            if s.get("install_id") not in inst_ids:
                s["install_id"] = inst_ids[0]
                notes.append(f"server {s['id']}: linked to the only installation")
    cl_ids = [c["id"] for c in cfg["clusters"]]
    for s in cfg["servers"]:
        if s.get("cluster_id") and s["cluster_id"] not in cl_ids:
            s["cluster_id"] = None
            notes.append(f"server {s['id']}: removed link to missing cluster")
    return notes


# =============================================================================
# validation
# =============================================================================
_BAD_TEXT = ('?', '"', "\n", "\r", "\0")
CLUSTER_ID_RX = re.compile(r"[A-Za-z0-9_-]{4,32}")
MAP_RX = re.compile(r"[A-Za-z0-9_\-]{1,64}")
PLATFORMS_RX = re.compile(r"[A-Z0-9]+(\+[A-Z0-9]+)*")
TIME_RX = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
MOD_ID_RX = re.compile(r"\d{1,12}")
ALT_SAVE_RX = re.compile(r"[A-Za-z0-9_\-]{0,64}")
SCHEDULE_KINDS = ("restart", "stop", "start", "backup", "trial", "update", "rcon", "broadcast")
PRIORITIES = ("idle", "below_normal", "normal", "above_normal", "high")
SECRET_FIELDS = {"servers": ("server_password",), "installs": ("admin_password",),
                 "app": ("curseforge_api_key", "lan_pin")}


def _is_int(v: Any, lo: Optional[int] = None, hi: Optional[int] = None) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and (lo is None or v >= lo) and (hi is None or v <= hi)


def _path_err(p: Any, allow_empty: bool = True, allow_unc: bool = True) -> Optional[str]:
    if not isinstance(p, str):
        return "must be text"
    if not p:
        return None if allow_empty else "must not be empty"
    if any(c in p for c in ('"', "\n", "\r", "\0", "<", ">", "|", "*", "?")):
        return 'contains forbidden characters (" < > | * ? newline)'
    if p.endswith(("\\", "/")) and len(p) > 3:
        return "must not end with a slash"
    if not allow_unc and p.startswith(("\\\\", "//")):
        return "network (UNC) paths are not allowed here"
    if len(p) > 240:
        return "is too long (max 240 characters)"
    return None


def _text_err(v: Any, max_len: int, allow_empty: bool = True, extra_bad: tuple = ()) -> Optional[str]:
    if not isinstance(v, str):
        return "must be text"
    if not v and not allow_empty:
        return "must not be empty"
    if any(c in v for c in _BAD_TEXT + extra_bad):
        return 'contains forbidden characters (? " newline)'
    if len(v) > max_len:
        return f"is too long (max {max_len})"
    return None


def _label_err(v: Any, max_len: int = 64) -> Optional[str]:
    """Display names: any printable text (1..max_len), no control characters."""
    if not isinstance(v, str) or not v.strip():
        return "must not be empty"
    if re.search(r"[\x00-\x1f\x7f]", v):
        return "must not contain line breaks or control characters"
    if len(v) > max_len:
        return f"is too long (max {max_len})"
    return None


def _validate_app(app: Any, errs: list[str]) -> None:
    if not isinstance(app, dict):
        errs.append("app: must be an object")
        return
    if app.get("lang") not in ("auto", "de", "en"):
        errs.append("app.lang: must be auto, de or en")
    if app.get("theme") not in ("auto", "dark", "light"):
        errs.append("app.theme: must be auto, dark or light")
    for k in ("autostart_windows", "start_minimized", "close_to_tray", "first_run_done", "lan_access", "telemetry"):
        if not isinstance(app.get(k), bool):
            errs.append(f"app.{k}: must be true/false")
    for k in ("steamcmd_dir", "default_install_root", "backup_root"):
        e = _path_err(app.get(k), allow_unc=(k == "backup_root"))
        if e:
            errs.append(f"app.{k}: {e}")
    pin = app.get("lan_pin")
    if not isinstance(pin, str) or (pin and not re.fullmatch(r"\d{4,8}", pin)):
        errs.append("app.lan_pin: must be empty or 4-8 digits")
    key = app.get("curseforge_api_key")
    if not isinstance(key, str) or len(key) > 200 or any(c in key for c in "\r\n\0 "):
        errs.append("app.curseforge_api_key: invalid")


def _validate_server(s: dict, inst_ids: set, cl_ids: set, errs: list[str]) -> None:
    sid = s.get("id")
    p = f"server {sid}"
    if not isinstance(s.get("install_id"), str) or s["install_id"] not in inst_ids:
        errs.append(f"{p}: unknown install")
    if s.get("cluster_id") is not None and (not isinstance(s["cluster_id"], str) or s["cluster_id"] not in cl_ids):
        errs.append(f"{p}: unknown cluster")
    e = _label_err(s.get("name"))
    if e:
        errs.append(f"{p}: name {e}")
    for f, ml in (("session_name", 63), ("server_password", 64)):
        e = _text_err(s.get(f, ""), ml, allow_empty=(f != "session_name"))
        if e:
            errs.append(f"{p}: {f} {e}")
    if isinstance(s.get("server_password"), str) and " " in s["server_password"]:
        errs.append(f"{p}: server_password must not contain spaces")
    if not isinstance(s.get("map"), str) or not MAP_RX.fullmatch(s.get("map", "")):
        errs.append(f"{p}: map must be a map id like TheIsland_WP")
    if not isinstance(s.get("custom_map", ""), str) or (s.get("custom_map") and not MAP_RX.fullmatch(s["custom_map"])):
        errs.append(f"{p}: custom_map must be a map id")
    slots = s.get("player_slots")
    if not _is_int(slots, 1, 255):
        errs.append(f"{p}: player_slots must be 1..255")
    if not isinstance(s.get("platforms"), str) or not PLATFORMS_RX.fullmatch(s.get("platforms", "")):
        errs.append(f"{p}: platforms must look like ALL or PC+XSX+WINGDK")
    if not isinstance(s.get("battleye"), bool):
        errs.append(f"{p}: battleye must be true/false")
    mods = s.get("mods")
    if not isinstance(mods, list):
        errs.append(f"{p}: mods must be a list")
    else:
        seen_mods: set[str] = set()
        for m in mods:
            if not isinstance(m, dict) or not MOD_ID_RX.fullmatch(str(m.get("id", ""))):
                errs.append(f"{p}: invalid mod entry {m!r} (CurseForge project id expected)")
                continue
            if str(m["id"]) in seen_mods:
                errs.append(f"{p}: mod {m['id']} listed twice")
            seen_mods.add(str(m["id"]))
    pm = s.get("passive_mods", [])
    if not isinstance(pm, list) or any(not MOD_ID_RX.fullmatch(str(x.get("id") if isinstance(x, dict) else x)) for x in pm):
        errs.append(f"{p}: passive_mods must be a list of mod ids")
    if not isinstance(s.get("overrides", {}), dict):
        errs.append(f"{p}: overrides must be an object")
    ea = s.get("extra_args", "")
    if not isinstance(ea, str) or any(c in ea for c in "\r\n\0") or len(ea) > 1000:
        errs.append(f"{p}: extra_args must be a single line (max 1000 chars)")
    asd = s.get("alt_save_dir", "")
    if not isinstance(asd, str) or not ALT_SAVE_RX.fullmatch(asd):
        errs.append(f"{p}: alt_save_dir may only contain letters, digits, _ and -")
    if s.get("priority", "normal") not in PRIORITIES:
        errs.append(f"{p}: priority must be one of {', '.join(PRIORITIES)}")
    aff = s.get("affinity", [])
    if not isinstance(aff, list) or any(not _is_int(c, 0, 1023) for c in aff):
        errs.append(f"{p}: affinity must be a list of CPU numbers")
    if not _is_int(s.get("order", 1), -100000, 100000):
        errs.append(f"{p}: order must be a number")
    au = s.get("auto_update")
    if not isinstance(au, dict) or not _is_int(au.get("check_every_min"), 5, 1440) \
            or not _is_int(au.get("countdown_min"), 0, 120):
        errs.append(f"{p}: auto_update needs check_every_min 5..1440 and countdown_min 0..120")
    elif au.get("policy", "next_restart") not in ("next_restart", "when_empty", "ask", "now"):
        errs.append(f"{p}: auto_update.policy must be next_restart, when_empty, ask or now")
    wd = s.get("watchdog")
    if not isinstance(wd, dict) or not _is_int(wd.get("max_restarts"), 0, 100) \
            or not _is_int(wd.get("window_min"), 1, 1440):
        errs.append(f"{p}: watchdog needs max_restarts 0..100 and window_min 1..1440")
    bk = s.get("backup")
    if not isinstance(bk, dict):
        errs.append(f"{p}: backup must be an object")
    else:
        for k, lo, hi in (("keep_last", 0, 10000), ("keep_daily", 0, 3650), ("keep_weekly", 0, 520),
                          ("every_min", 0, 10080)):
            if not _is_int(bk.get(k), lo, hi):
                errs.append(f"{p}: backup.{k} must be {lo}..{hi}")
        e = _path_err(bk.get("dir", ""))
        if e:
            errs.append(f"{p}: backup.dir {e}")
    if s.get("messages_lang", "de") not in ("de", "en", "both"):
        errs.append(f"{p}: messages_lang must be de, en or both")
    scheds = s.get("schedules")
    if not isinstance(scheds, list):
        errs.append(f"{p}: schedules must be a list")
        return
    sched_ids: set = set()
    for j in scheds:
        if not isinstance(j, dict) or not j.get("id"):
            errs.append(f"{p}: schedule without id")
            continue
        jp = f"{p} schedule {j['id']}"
        if j["id"] in sched_ids:
            errs.append(f"{jp}: duplicate id")
        sched_ids.add(j["id"])
        if j.get("kind") not in SCHEDULE_KINDS:
            errs.append(f"{jp}: kind must be one of {', '.join(SCHEDULE_KINDS)}")
        at, every = j.get("at"), j.get("every_min")
        if at is None and every is None:
            errs.append(f"{jp}: needs a time (at) or an interval (every_min)")
        if at is not None and (not isinstance(at, str) or not TIME_RX.fullmatch(at)):
            errs.append(f"{jp}: at must be HH:MM")
        if j.get("kind") == "trial" and every is not None and not _is_int(every, 360, 10080):
            errs.append(f"{jp}: backup trials need at least a six-hour interval")
        if every is not None and not _is_int(every, 1, 10080):
            errs.append(f"{jp}: every_min must be 1..10080")
        days = j.get("days", [])
        if not isinstance(days, list) or any(not _is_int(d, 0, 6) for d in days):
            errs.append(f"{jp}: days must be numbers 0..6")
        if not _is_int(j.get("countdown_min", 0), 0, 120):
            errs.append(f"{jp}: countdown_min must be 0..120")
        cmd = j.get("command", "")
        if not isinstance(cmd, str) or any(c in cmd for c in "\r\n\0") or len(cmd) > 500:
            errs.append(f"{jp}: command must be a single line")


def validate(cfg: dict) -> list[str]:
    """Structural validation. Returns list of human-readable error strings (empty = ok)."""
    errs: list[str] = []
    if not isinstance(cfg, dict):
        return ["config must be an object"]
    if cfg.get("schema") != SCHEMA:
        errs.append("schema must be 2")
    for coll in ("installs", "clusters", "servers"):
        if not isinstance(cfg.get(coll, []), list):
            errs.append(f"{coll}: must be a list")
            return errs
    _validate_app(cfg.get("app", {}), errs)
    ids: set = set()
    for coll in ("installs", "clusters", "servers"):
        for o in cfg.get(coll, []):
            if not isinstance(o, dict) or not isinstance(o.get("id"), str) or not o["id"]:
                errs.append(f"{coll}: entry without id")
                continue
            if o["id"] in ids:
                errs.append(f"duplicate id {o['id']}")
            ids.add(o["id"])
    inst_ids = {i.get("id") for i in cfg.get("installs", []) if isinstance(i, dict) and isinstance(i.get("id"), str)}
    cl_ids = {c.get("id") for c in cfg.get("clusters", []) if isinstance(c, dict) and isinstance(c.get("id"), str)}
    used_ports: dict[int, str] = {}
    for s in cfg.get("servers", []):
        if not isinstance(s, dict):
            continue
        sid = s.get("id")
        _validate_server(s, inst_ids, cl_ids, errs)
        ports = s.get("ports") if isinstance(s.get("ports"), dict) else {}
        for kind in ("game", "rcon"):
            pt = ports.get(kind)
            if not _is_int(pt, 1025, 65534):
                errs.append(f"server {sid}: invalid {kind} port (1025..65534)")
                continue
            claim = [pt, pt + 1] if kind == "game" else [pt]
            for q in claim:
                if q in used_ports and used_ports[q] != sid:
                    errs.append(f"server {sid}: port {q} already used by {used_ports[q]}")
                elif q in used_ports and used_ports[q] == sid and kind == "rcon":
                    errs.append(f"server {sid}: RCON port {q} collides with its own game port")
                used_ports[q] = sid
    for i in cfg.get("installs", []):
        if not isinstance(i, dict):
            continue
        iid = i.get("id")
        pw = i.get("admin_password", "")
        if not isinstance(pw, str) or any(c in pw for c in _BAD_TEXT + (" ",)) or not 4 <= len(pw) <= 64:
            errs.append(f"install {iid}: admin password must be 4-64 characters without spaces, ? or \"")
        e = _path_err(i.get("path", ""), allow_empty=False, allow_unc=False)
        if e:
            errs.append(f"install {iid}: path {e}")
        e = _label_err(i.get("name", ""))
        if e:
            errs.append(f"install {iid}: name {e}")
        if not isinstance(i.get("settings", {}), dict):
            errs.append(f"install {iid}: settings must be an object")
        br = i.get("branch", "public")
        if not isinstance(br, str) or not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", br):
            errs.append(f"install {iid}: branch name invalid")
    for c in cfg.get("clusters", []):
        if not isinstance(c, dict):
            continue
        if not CLUSTER_ID_RX.fullmatch(str(c.get("cluster_id", ""))):
            errs.append(f"cluster {c.get('id')}: cluster_id must be 4-32 chars A-Z a-z 0-9 _ -")
        e = _path_err(c.get("dir", ""))
        if e:
            errs.append(f"cluster {c.get('id')}: dir {e}")
        if not _is_int(c.get("start_gap_s", 45), 0, 3600):
            errs.append(f"cluster {c.get('id')}: start_gap_s must be 0..3600")
        if not isinstance(c.get("transfer", {}), dict):
            errs.append(f"cluster {c.get('id')}: transfer must be an object")
    cids = [str(c.get("cluster_id", "")).lower() for c in cfg.get("clusters", []) if isinstance(c, dict)]
    if len(cids) != len(set(cids)):
        errs.append("two clusters use the same cluster_id")
    notif = cfg.get("notifications", {})
    if not isinstance(notif, dict) or not isinstance(notif.get("discord", []), list):
        errs.append("notifications.discord must be a list")
    else:
        for w in notif.get("discord", []):
            if not isinstance(w, dict) or not isinstance(w.get("id"), str) or not w["id"]:
                errs.append("notifications.discord: entry without id")
                continue
            url = w.get("url", "")
            if not isinstance(url, str) or (url and not url.startswith("https://")) or any(c in url for c in "\r\n \"") \
                    or len(url) > 500:
                errs.append(f"webhook {w['id']}: url must be empty or an https:// link")
            if not isinstance(w.get("events", []), list) or not isinstance(w.get("servers", []), list):
                errs.append(f"webhook {w['id']}: events/servers must be lists")
    return errs


# =============================================================================
# secrets
# =============================================================================
def public_server(s: dict) -> dict:
    """Copy of a server without secrets; adds `<field>_set: bool` for each removed secret."""
    out = copy.deepcopy(s)
    for f in SECRET_FIELDS["servers"]:
        out[f + "_set"] = bool(out.get(f))
        out[f] = ""
    return out


def public_install(i: dict) -> dict:
    out = copy.deepcopy(i)
    for f in SECRET_FIELDS["installs"]:
        out[f + "_set"] = bool(out.get(f))
        out[f] = ""
    return out


def public_app(a: dict) -> dict:
    out = copy.deepcopy(a)
    for f in SECRET_FIELDS["app"]:
        out[f + "_set"] = bool(out.get(f))
        out[f] = ""
    return out


def strip_secrets(cfg: dict) -> dict:
    """Deep copy of a whole config with every secret blanked (passwords, API key, PIN, webhook URLs)."""
    out = copy.deepcopy(cfg)
    out["servers"] = [public_server(s) for s in out.get("servers", [])]
    out["installs"] = [public_install(i) for i in out.get("installs", [])]
    out["app"] = public_app(out.get("app", {}))
    for w in out.get("notifications", {}).get("discord", []):
        w["url_set"] = bool(w.get("url"))
        w["url"] = ""
    return out


# =============================================================================
# store
# =============================================================================
class ConfigStore:
    """Thread-safe owner of config.json. See module docstring for guarantees.

    `notices` collects user-facing load-time messages (recovered from backup, migrated from v1, repaired …)
    as ``{"level", "key", "text", "params"}``; ``/api/bootstrap`` exposes them.
    """

    def __init__(self, path: Path, migrate_from: Optional[Iterable[Path]] = None, *,
                 simulation: Optional[bool] = None):
        self.path = Path(path)
        self.simulation = simulation
        self.bak = self.path.with_name(self.path.name + ".bak")
        self._lock = threading.RLock()
        self._reservations: dict[object, tuple] = {}
        self.notices: list[dict] = []
        self._last_good: Optional[bytes] = None
        self._migrate_from = list(migrate_from or [])
        self._cfg = self._load()

    # ---------------------------------------------------------------- notices
    def _notice(self, level: str, key: str, text: str, **params: Any) -> None:
        self.notices.append({"level": level, "key": key, "text": text, "params": params, "ts": time.time()})
        toast(level, key, text, **params)
        (_log.warning if level in ("warn", "error") else _log.info)("%s", text)

    # ---------------------------------------------------------------- load/save
    @staticmethod
    def _read(p: Path) -> dict:
        with open(p, "rb") as f:
            raw = f.read()
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("config root is not an object")
        return data

    def _try_v1_migration(self) -> Optional[dict]:
        from . import config_migrate
        for cand in self._migrate_from:
            try:
                data = self._read(Path(cand))
            except Exception:
                continue
            if not config_migrate.is_v1(data):
                continue
            try:
                cfg, notes = config_migrate.migrate_v1(data, source_path=Path(cand))
            except Exception:
                _log.exception("v1 migration from %s failed", cand)
                continue
            self._notice("success", "toast.config_migrated_v1",
                         f"Imported your settings from the old manager ({cand}).", path=str(cand), notes=notes)
            return cfg
        return None

    def _load(self) -> dict:
        corrupt = False
        if not self.path.exists():
            if self.bak.exists():
                try:
                    cfg = self._read(self.bak)
                    self._notice("warn", "toast.config_restored_from_backup",
                                 "config.json was missing – restored the last good version.")
                    return self._finish_load(cfg, write=True)
                except Exception:
                    _log.error("config.json missing and backup unreadable")
            cfg = self._try_v1_migration() or default_config()
            return self._finish_load(cfg, write=True)
        try:
            cfg = self._read(self.path)
        except Exception as e:
            corrupt = True
            _log.error("config unreadable (%s) – trying backup", e)
            ts = time.strftime("%Y%m%d-%H%M%S")
            dest = self.path.with_name(f"config.corrupt-{ts}.json")
            try:
                os.replace(self.path, dest)
            except OSError:
                _log.exception("could not rename corrupt config")
            try:
                cfg = self._read(self.bak)
                self._notice("warn", "toast.config_restored_from_backup",
                             "Your config file was damaged – restored the last good version. "
                             f"The damaged file was kept as {dest.name}.", file=dest.name)
            except Exception:
                cfg = default_config()
                self._notice("error", "toast.config_reset",
                             "Your config file was damaged and no backup existed – started fresh. "
                             f"The damaged file was kept as {dest.name}.", file=dest.name)
        return self._finish_load(cfg, write=corrupt)

    def _finish_load(self, cfg: dict, write: bool) -> dict:
        from . import config_migrate
        if cfg.get("schema") != SCHEMA:
            try:
                before = cfg.get("schema")
                cfg = config_migrate.migrate(cfg, source_path=self.path)
                write = True
                if before is None or before == 1:
                    self._notice("success", "toast.config_migrated_v1",
                                 "Converted your old settings to the new format.")
            except ConfigError as e:
                # e.g. a config written by a NEWER version: never overwrite it
                _log.error("config migration refused: %s", e)
                self._notice("error", "toast.config_newer_version",
                             "This config was written by a newer version of the manager. "
                             "Running with a temporary empty config – your file is untouched.")
                self.path = self.path.with_name("config.readonly-fallback.json")
                self.bak = self.path.with_name(self.path.name + ".bak")
                cfg = default_config()
                write = True
        notes = repair(cfg)
        if self.simulation is not None:
            sim_guard.check_config(cfg, self.simulation)
        if notes:
            write = True
            _log.warning("config repaired: %s", "; ".join(notes))
        errs = validate(cfg)
        if errs:
            self._notice("warn", "toast.config_has_problems",
                         f"Your config has {len(errs)} problem(s) – please check the settings.",
                         errors=errs[:20])
        if write:
            data = self._serialize(cfg)
            self._write_bytes(data, backup_previous=False)
            self._last_good = data
        else:
            self._last_good = self._serialize(cfg)
        return cfg

    @staticmethod
    def _serialize(cfg: dict) -> bytes:
        return (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    def _write_bytes(self, data: bytes, backup_previous: bool = True) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if backup_previous and self._last_good is not None:
            try:
                atomic_write_bytes(self.bak, self._last_good)
            except OSError:
                _log.warning("could not write config backup", exc_info=True)
        atomic_write_bytes(self.path, data)

    def _write(self, cfg: dict) -> None:
        """Compatibility helper (lead API): serialise + write with backup of the previous version."""
        data = self._serialize(cfg)
        self._write_bytes(data)
        self._last_good = data

    # ---------------------------------------------------------------- public API
    def get(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._cfg)

    @contextmanager
    def pin_installation(self, sid: str, include_cluster: bool = False):
        """Freeze only the affected rows during a restore, including membership changes.

        Do not hold the config lock across game I/O. Only the restore thread may
        synchronise settings while this reservation exists.
        """
        token = object()
        with self._lock:
            cfg = copy.deepcopy(self._cfg)
            target = find(cfg, "servers", sid)
            cluster = target.get("cluster_id") if include_cluster else None
            installs = {target["install_id"]}
            if cluster:
                installs.update(s["install_id"] for s in cfg["servers"] if s.get("cluster_id") == cluster)
            if any(installs & held for _, held, _ in self._reservations.values()):
                raise ConfigError(["Restore in progress. Wait for the restore to finish."])
            self._reservations[token] = (threading.get_ident(), installs, cluster)
        try:
            yield cfg, installs
        finally:
            with self._lock:
                del self._reservations[token]

    def _check_pins(self, candidate):
        for owner, installs, cid in self._reservations.values():
            if owner == threading.get_ident():
                continue

            def protected(cfg):
                servers = [s for s in cfg.get("servers", []) if s.get("install_id") in installs
                           or (cid and s.get("cluster_id") == cid)]
                clusters = {s.get("cluster_id") for s in servers}
                return (servers, [i for i in cfg.get("installs", []) if i.get("id") in installs],
                        [c for c in cfg.get("clusters", []) if c.get("id") in clusters],
                        (cfg.get("app") or {}).get("backup_root"))

            if protected(candidate) != protected(self._cfg):
                raise ConfigError(["Restore in progress. Wait for the restore to finish."])

    def update(self, fn: Callable[[dict], Optional[dict]], changed: Optional[list[str]] = None) -> dict:
        """Apply fn to a copy, validate, persist atomically, publish `config`. Returns the new config.

        Raises ConfigError if the change introduces validation errors (pre-existing ones are tolerated),
        OSError if the file cannot be written (in-memory state then stays unchanged).
        """
        with self._lock:
            before_errs = set(validate(self._cfg))
            cfg = copy.deepcopy(self._cfg)
            res = fn(cfg)
            if isinstance(res, dict):
                cfg = res
            if not isinstance(cfg, dict):
                raise ConfigError(["config must be an object"])
            self._check_pins(cfg)
            new_errs = [e for e in validate(cfg) if e not in before_errs]
            if new_errs:
                raise ConfigError(new_errs)
            if self.simulation is not None:
                try:
                    sim_guard.check_config(cfg, self.simulation)
                except sim_guard.ModeError as exc:
                    raise ConfigError([str(exc)]) from None
            data = self._serialize(cfg)
            if data != self._last_good:
                self._write_bytes(data)
                self._last_good = data
            self._cfg = copy.deepcopy(cfg)
            out = copy.deepcopy(cfg)
        BUS.publish("config", {"changed": list(changed or [])})
        return out

    def replace(self, new_cfg: dict, backup_dir: Optional[Path] = None, reason: str = "import") -> Optional[Path]:
        """Replace the whole config (import). Writes a dated copy of the current config into `backup_dir`
        (default: next to config.json) first and returns its path. Raises ConfigError if invalid."""
        cfg = copy.deepcopy(new_cfg)
        repair(cfg)
        errs = validate(cfg)
        if errs:
            raise ConfigError(errs)
        with self._lock:
            if self._reservations:
                raise ConfigError(["Cannot import a configuration during restore."])
            dest_dir = Path(backup_dir) if backup_dir else self.path.parent
            ts = time.strftime("%Y%m%d-%H%M%S")
            dest = dest_dir / f"config.before-{reason}-{ts}-{time.time_ns()}.json"
            if self._last_good is not None:
                atomic_write_bytes(dest, self._last_good)
            else:
                dest = None  # type: ignore[assignment]
            data = self._serialize(cfg)
            self._write_bytes(data)
            self._last_good = data
            self._cfg = cfg
        BUS.publish("config", {"changed": ["app", "installs", "clusters", "servers", "notifications"]})
        return dest

    def _find(self, coll: str, oid: str) -> dict:
        with self._lock:
            for o in self._cfg.get(coll, []):
                if o.get("id") == oid:
                    return copy.deepcopy(o)
        raise KeyError(oid)

    def server(self, sid: str) -> dict:
        return self._find("servers", sid)

    def install(self, iid: str) -> dict:
        return self._find("installs", iid)

    def cluster(self, cid: str) -> dict:
        return self._find("clusters", cid)

    def servers(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(sorted(self._cfg["servers"], key=lambda s: (s.get("order", 0), s.get("name", ""))))

    def installs(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._cfg["installs"])

    def clusters(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._cfg["clusters"])

    def app(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._cfg["app"])


def find(cfg: dict, coll: str, oid: str) -> dict:
    """Return the live dict inside cfg (for use inside update(fn))."""
    for o in cfg.get(coll, []):
        if o.get("id") == oid:
            return o
    raise KeyError(oid)
