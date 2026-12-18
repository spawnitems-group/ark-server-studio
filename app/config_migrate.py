"""Config migrations and import (CORE).

* `migrate(cfg)`      – called by ConfigStore when `schema != 2`: v1 (no schema key / schema 1) → v2.
                         Configs from a *newer* version raise ConfigError (never downgraded/overwritten).
* `is_v1(data)`       – heuristic detection of the v1 `data/config.json` (server.py era).
* `migrate_v1(v1, source_path)` → (v2 config, notes). One install + one server ("own" layout).
* `import_config(payload, store, backup_dir, dry_run)` – backend of ``POST /api/import`` for v1 or v2 JSON.

v1 → v2 mapping (v1 `orig/server.py`):
  server_name → server.name + session_name · map (adds `_WP`) · player_slots · port → ports.game
  (RCON was hard-coded 27020) · admin_password → install.admin_password · server_password ·
  install_dir (empty = ``E:\\Spiele\\ArkServer`` if E: exists else ``<v1 folder>\\ArkServer``; the game lived in
  ``<install_dir>\\server`` and SteamCMD in ``<install_dir>\\steamcmd``, so nothing is downloaded again) ·
  mods ("Name (928708)" → id) · eac → battleye **false** (v1's ``-EAC`` is no ASA switch) ·
  crossplay → platforms · pvp false → serverPVE true · the v1 settings keys (xp_rate, …) → catalog ids
  ``File|Section|Key``; values equal to the ASA default are dropped (settings are sparse).
"""
from __future__ import annotations

import copy
import json
import logging
import ntpath
import os
import posixpath
import re
from pathlib import Path
from typing import Any, Optional, Union

from . import config_store as cs
from .util import read_json, to_bool, to_float, to_int

_log = logging.getLogger(__name__)

GUS = "GameUserSettings.ini"
GAME = "Game.ini"
GUS_SECTION = "ServerSettings"
GAME_SECTION = "/script/shootergame.shootergamemode"

# v1 key -> (file, INI key, type, ASA default) – from orig/server.py SETTINGS_SCHEMA (defaults = ASA official)
V1_SETTINGS: dict[str, tuple[str, str, str, Any]] = {
    "difficulty_offset": (GUS, "DifficultyOffset", "float", 1.0),
    "override_difficulty": (GUS, "OverrideOfficialDifficulty", "float", 0.0),
    "xp_rate": (GUS, "XPMultiplier", "float", 1.0),
    "tame_rate": (GUS, "TamingSpeedMultiplier", "float", 1.0),
    "harvest_rate": (GUS, "HarvestAmountMultiplier", "float", 1.0),
    "harvest_health": (GUS, "HarvestHealthMultiplier", "float", 1.0),
    "respawn_rate": (GUS, "ResourcesRespawnPeriodMultiplier", "float", 1.0),
    "food_drain": (GUS, "DinoCharacterFoodDrainMultiplier", "float", 1.0),
    "stack_size": (GUS, "ItemStackSizeMultiplier", "float", 1.0),
    "mating_interval": (GAME, "MatingIntervalMultiplier", "float", 1.0),
    "mating_speed": (GAME, "MatingSpeedMultiplier", "float", 1.0),
    "egg_hatch": (GAME, "EggHatchSpeedMultiplier", "float", 1.0),
    "baby_mature": (GAME, "BabyMatureSpeedMultiplier", "float", 1.0),
    "cuddle_interval": (GAME, "BabyCuddleIntervalMultiplier", "float", 1.0),
    "cuddle_grace": (GAME, "BabyCuddleGracePeriodMultiplier", "float", 1.0),
    "cuddle_lose": (GAME, "BabyCuddleLoseImprintQualitySpeedMultiplier", "float", 1.0),
    "imprint_amount": (GAME, "BabyImprintAmountMultiplier", "float", 1.0),
    "imprint_stat_scale": (GAME, "BabyImprintingStatScaleMultiplier", "float", 1.0),
    "baby_food": (GAME, "BabyFoodConsumptionSpeedMultiplier", "float", 1.0),
    "imprint_anyone": (GUS, "AllowAnyoneBabyImprintCuddle", "bool", False),
    "imprint_disable_buff": (GUS, "DisableImprintDinoBuff", "bool", False),
    "speed_leveling": (GAME, "bAllowSpeedLeveling", "bool", False),
    "flyer_speed_leveling": (GAME, "bAllowFlyerSpeedLeveling", "bool", False),
    "unlimited_respecs": (GAME, "bAllowUnlimitedRespecs", "bool", False),
    "no_friendly_fire": (GAME, "bDisableFriendlyFire", "bool", False),
    "no_build_collision": (GAME, "bDisableStructurePlacementCollision", "bool", False),
    "auto_unlock_engrams": (GAME, "bAutoUnlockAllEngrams", "bool", False),
    "singleplayer_settings": (GAME, "bUseSingleplayerSettings", "bool", False),
    "soft_tame_limit": (GUS, "MaxTamedDinos_SoftTameLimit", "int", 5000),
    "destroy_over_soft_limit": (GUS, "DestroyTamesOverTheSoftTameLimit", "bool", False),
    "destroy_over_level": (GAME, "DestroyTamesOverLevelClamp", "int", 0),
}
V1_CORE_KEYS = {"server_name", "pvp", "map", "player_slots", "admin_password", "server_password", "port",
                "install_dir", "mods", "eac", "crossplay"}
V1_IGNORED_KEYS = {"level_max", "auto_online"}


# =============================================================================
# catalog lookup
# =============================================================================
_catalog_cache: Optional[list[dict]] = None


def _catalog() -> list[dict]:
    global _catalog_cache
    if _catalog_cache is None:
        try:
            from .paths import bundled_data
            data = read_json(bundled_data("settings_catalog.json"), default=[])
        except Exception:
            data = []
        if isinstance(data, dict):
            data = data.get("settings", [])
        _catalog_cache = [x for x in data if isinstance(x, dict) and x.get("id")]
    return _catalog_cache


def catalog_entry(file: str, key: str) -> Optional[dict]:
    """Catalog entry for an INI key (case-insensitive), preferring the given file."""
    matches = [x for x in _catalog() if str(x.get("key", "")).lower() == key.lower()]
    for x in matches:
        if str(x.get("file", "")).lower() == file.lower():
            return x
    return matches[0] if matches else None


def setting_id(file: str, key: str) -> tuple[str, Any]:
    """(catalog id, catalog default or None) – synthesized id if the catalog is unavailable."""
    e = catalog_entry(file, key)
    if e:
        return str(e["id"]), e.get("default")
    section = GUS_SECTION if file == GUS else GAME_SECTION
    return f"{file}|{section}|{key}", None


def _known_map_ids() -> set[str]:
    try:
        from .paths import bundled_data
        data = read_json(bundled_data("maps.json"), default=[])
    except Exception:
        data = []
    if isinstance(data, dict):
        data = data.get("maps", [])
    return {str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")}


# =============================================================================
# detection / dispatch
# =============================================================================
def is_v1(data: Any) -> bool:
    """True for a v1 `data/config.json` (flat dict, no v2 `schema`, typical v1 keys)."""
    if not isinstance(data, dict):
        return False
    if data.get("schema") not in (None, 1):
        return False
    if "servers" in data or "installs" in data:
        return False
    return bool(set(data) & (V1_CORE_KEYS | set(V1_SETTINGS)))


def migrate(cfg: dict, source_path: Optional[Path] = None) -> dict:
    """Bring any older config to schema 2 (used by ConfigStore). Raises ConfigError for newer schemas."""
    schema = cfg.get("schema")
    if schema == cs.SCHEMA:
        return cfg
    if isinstance(schema, int) and not isinstance(schema, bool) and schema > cs.SCHEMA:
        raise cs.ConfigError([f"config schema {schema} is newer than this manager ({cs.SCHEMA})"])
    if is_v1(cfg):
        new, notes = migrate_v1(cfg, source_path=source_path)
        for n in notes:
            _log.info("migration: %s", n)
        return new
    out = copy.deepcopy(cfg)
    out["schema"] = cs.SCHEMA
    _log.warning("config without schema marker – treating it as v2")
    return out


# =============================================================================
# v1 -> v2
# =============================================================================
def _clean_text(v: Any, max_len: int, fallback: str) -> str:
    s = re.sub(r"[\x00-\x1f\x7f?\"]", "", str(v if v is not None else "")).strip()
    return s[:max_len].strip() or fallback


def _is_windows_path(p: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", p)) or p.startswith("\\\\") or "\\" in p


def _join(base: str, *parts: str) -> str:
    mod = ntpath if (_is_windows_path(base) or os.name == "nt") else posixpath
    return mod.join(base, *parts)


def _v1_install_root(v1: dict, source_path: Optional[Path]) -> tuple[str, Optional[str]]:
    """(install root, note). Reproduces v1's server_dir() fallback."""
    d = str(v1.get("install_dir") or "").strip().strip('"')
    if len(d) > 3:
        d = d.rstrip("\\/")
    if d:
        return d, None
    v1_root = source_path.parent.parent if source_path else None
    candidates = [r"E:\Spiele\ArkServer"]
    if v1_root is not None:
        candidates.append(str(v1_root / "ArkServer"))
    for c in candidates:
        if os.path.isdir(_join(c, "server", "ShooterGame")):
            return c, None
    if os.name == "nt" and os.path.exists("E:\\"):
        return candidates[0], "The old manager had no install folder set – using E:\\Spiele\\ArkServer like before."
    if v1_root is not None:
        return candidates[1], ("The old manager had no install folder set – using the ArkServer folder next "
                               "to it. Please check the installation path.")
    return candidates[0], "The old manager had no install folder set – please check the installation path."


def _mod_ids(mods: Any) -> list[str]:
    out: list[str] = []
    if isinstance(mods, str):
        mods = re.split(r"[,;\n]", mods)
    if not isinstance(mods, list):
        return out
    for m in mods:
        if isinstance(m, dict):
            m = m.get("id", "")
        nums = re.findall(r"\d{4,}", str(m))
        if nums and nums[-1] not in out:
            out.append(nums[-1])
    return out


def _norm_value(typ: str, v: Any) -> Any:
    if typ == "bool":
        return to_bool(v, None)
    if typ == "int":
        i = to_int(v)
        if i is None:
            f = to_float(v)
            i = int(round(f)) if f is not None else None
        return i
    return to_float(v)


def _equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return a == b


def migrate_v1(v1: dict, source_path: Optional[Path] = None) -> tuple[dict, list[str]]:
    """Convert a v1 config into a complete v2 config. Returns (config, human-readable notes)."""
    notes: list[str] = []
    cfg = cs.default_config()

    root, note = _v1_install_root(v1, source_path)
    if note:
        notes.append(note)
    inst = cs.new_install(_join(root, "server"), name="Hauptinstallation")
    cfg["app"]["default_install_root"] = root
    cfg["app"]["steamcmd_dir"] = _join(root, "steamcmd")
    cfg["app"]["first_run_done"] = True
    pw = str(v1.get("admin_password") or "")
    if pw and 4 <= len(pw) <= 64 and not any(c in pw for c in ' ?"\r\n\0'):
        inst["admin_password"] = pw
    else:
        notes.append("Generated a new admin password (the old one was empty or contained forbidden characters).")

    name = _clean_text(v1.get("server_name"), 63, "Mein ARK Server")
    raw_map = str(v1.get("map") or "TheIsland_WP").strip()
    known = _known_map_ids()
    map_id = raw_map
    if not raw_map.endswith("_WP") and ((known and raw_map + "_WP" in known) or not known):
        map_id = raw_map + "_WP"
    if not cs.MAP_RX.fullmatch(map_id):
        notes.append(f"Unknown map {raw_map!r} – using The Island.")
        map_id = "TheIsland_WP"
    port = to_int(v1.get("port"), 7777) or 7777
    if not 1025 <= port <= 65533:
        notes.append(f"Game port {v1.get('port')!r} was invalid – using 7777.")
        port = 7777
    rcon = 27020
    while rcon in (port, port + 1):
        rcon += 1
    srv = cs.new_server(name, map_id, inst["id"], game_port=port, rcon_port=rcon)
    slots = to_int(v1.get("player_slots"), 20) or 20
    srv["player_slots"] = max(1, min(255, slots))
    raw_spw = str(v1.get("server_password") or "")
    spw = re.sub(r"[\s?\"\x00-\x1f]", "", raw_spw)[:64]
    if spw != raw_spw:
        notes.append("Removed spaces/forbidden characters from the server password.")
    srv["server_password"] = spw
    srv["mods"] = [{"id": m, "enabled": True} for m in _mod_ids(v1.get("mods"))]
    srv["battleye"] = False
    if to_bool(v1.get("eac"), False):
        notes.append("The old option 'EAC' was not a real ASA switch. BattlEye is off now – you can enable "
                     "it in the server settings.")
    plat = str(v1.get("crossplay") or "ALL").strip().upper().replace(" ", "")
    srv["platforms"] = plat if cs.PLATFORMS_RX.fullmatch(plat) else "ALL"

    settings: dict[str, Any] = {}
    if to_bool(v1.get("pvp"), True) is False:
        sid_, _ = setting_id(GUS, "serverPVE")
        settings[sid_] = True
    for key, (file, ini_key, typ, asa_default) in V1_SETTINGS.items():
        if key not in v1:
            continue
        val = _norm_value(typ, v1[key])
        if val is None:
            notes.append(f"Ignored invalid value for {key}: {v1[key]!r}")
            continue
        cid, cat_default = setting_id(file, ini_key)
        default = cat_default if cat_default is not None else asa_default
        if _equal(val, default):
            continue
        settings[cid] = val
    inst["settings"] = settings
    skipped = sorted(k for k in v1 if k not in V1_CORE_KEYS and k not in V1_SETTINGS)
    if skipped:
        notes.append("Not taken over (no longer needed): " + ", ".join(skipped))
    cfg["installs"].append(inst)
    cfg["servers"].append(srv)
    notes.append(f"Imported server '{name}' ({map_id}, port {port}) with {len(settings)} changed setting(s) "
                 f"and {len(srv['mods'])} mod(s).")
    cs.repair(cfg)
    return cfg, notes


# =============================================================================
# import (POST /api/import)
# =============================================================================
def _parse_payload(payload: Union[dict, bytes, str]) -> dict:
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8-sig")
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise cs.ConfigError(["the import file must contain a JSON object"])
    if isinstance(payload.get("config"), dict):
        payload = payload["config"]
    return {k: v for k, v in payload.items() if not str(k).startswith("_")}


def _keep_secrets(new: dict, cur: dict) -> list[str]:
    """Exports without secrets have blank passwords: keep the current ones for matching ids."""
    kept: list[str] = []
    for coll, fields in (("servers", ("server_password",)), ("installs", ("admin_password",))):
        cur_by_id = {o.get("id"): o for o in cur.get(coll, []) if isinstance(o, dict)}
        for o in new.get(coll, []) or []:
            if not isinstance(o, dict):
                continue
            old = cur_by_id.get(o.get("id"))
            for f in fields:
                was_set = o.pop(f + "_set", None)
                if not o.get(f) and old and old.get(f) and was_set is not False:
                    o[f] = old[f]
                    kept.append(f"{coll}/{o.get('id')}/{f}")
    app = new.get("app") if isinstance(new.get("app"), dict) else {}
    for f in ("curseforge_api_key", "lan_pin"):
        was_set = app.pop(f + "_set", None)
        if not app.get(f) and cur.get("app", {}).get(f) and was_set is not False:
            app[f] = cur["app"][f]
    cur_hooks = {w.get("id"): w for w in cur.get("notifications", {}).get("discord", [])
                 if isinstance(w, dict) and isinstance(w.get("id"), str)}
    notif = new.get("notifications") if isinstance(new.get("notifications"), dict) else {}
    for w in notif.get("discord", []) or []:
        if isinstance(w, dict):
            w.pop("url_set", None)
            if not w.get("url") and cur_hooks.get(w.get("id"), {}).get("url"):
                w["url"] = cur_hooks[w["id"]]["url"]
    return kept


def _merge_v1_into(cur: dict, migrated: dict) -> tuple[dict, list[str]]:
    """Add the migrated install/server to an existing config (ports shifted if needed)."""
    out = copy.deepcopy(cur)
    notes: list[str] = []
    inst = migrated["installs"][0]
    srv = migrated["servers"][0]
    same = [i for i in out["installs"] if str(i.get("path", "")).lower() == str(inst["path"]).lower()]
    if same:
        srv["install_id"] = same[0]["id"]
        if inst["settings"] and not same[0].get("settings"):
            same[0]["settings"] = inst["settings"]
        notes.append(f"Using the existing installation '{same[0].get('name')}'.")
    else:
        out["installs"].append(inst)
    used: set[int] = set()
    for s in out["servers"]:
        p = s.get("ports", {})
        if isinstance(p.get("game"), int):
            used.update({p["game"], p["game"] + 1})
        if isinstance(p.get("rcon"), int):
            used.add(p["rcon"])
    g = srv["ports"]["game"]
    while g in used or g + 1 in used:
        g += 2
    r = srv["ports"]["rcon"]
    while r in used or r in (g, g + 1):
        r += 1
    if (g, r) != (srv["ports"]["game"], srv["ports"]["rcon"]):
        notes.append(f"Ports changed to {g}/{r} to avoid a conflict with existing servers.")
    srv["ports"] = {"game": g, "rcon": r}
    srv["order"] = max([s.get("order", 0) for s in out["servers"]] + [0]) + 1
    out["servers"].append(srv)
    return out, notes


def import_config(payload: Union[dict, bytes, str], store: "cs.ConfigStore", backup_dir: Optional[Path] = None,
                  dry_run: bool = False) -> dict:
    """Import a v1 or v2 config into `store`.

    v2: replaces the whole config (secrets missing from a secret-less export are kept from the current
    config); a dated copy of the current config is written first.
    v1: if no server exists yet the config is replaced, otherwise the old server is *added*.
    Returns ``{"format", "mode", "servers", "notes", "backup", "applied"}``. Raises ConfigError for bad input.
    """
    try:
        data = _parse_payload(payload)
    except (ValueError, UnicodeDecodeError) as e:
        raise cs.ConfigError([f"not a valid JSON file: {e}"]) from None
    cur = store.get()
    if is_v1(data):
        migrated, notes = migrate_v1(data)
        fmt = "v1"
        if cur.get("servers"):
            new, more = _merge_v1_into(cur, migrated)
            notes += more
            mode = "merge"
        else:
            mode = "replace"
            new = migrated
            keep = {k: v for k, v in cur.get("app", {}).items()
                    if k not in ("default_install_root", "steamcmd_dir", "first_run_done")}
            new["app"] = {**migrated["app"], **keep}
            new["notifications"] = cur.get("notifications", new["notifications"])
    else:
        fmt = "v2"
        if "servers" not in data and "installs" not in data:
            raise cs.ConfigError(["this file is neither an old (v1) nor a new (v2) manager config"])
        sch = data.get("schema")
        if isinstance(sch, int) and not isinstance(sch, bool) and sch > cs.SCHEMA:
            raise cs.ConfigError([f"this file was written by a newer version (schema {sch})"])
        # Reject malformed imports before repair can silently discard whole collections.
        notifications = data.get("notifications", {})
        if not isinstance(notifications, dict) or not isinstance(data.get("app", {}), dict):
            raise cs.ConfigError(["app and notifications must be objects"])
        for key in ("servers", "installs", "clusters", "discord"):
            rows = (notifications if key == "discord" else data).get(key, [])
            if not isinstance(rows, list) or any(not isinstance(row, dict) or
                                                 not isinstance(row.get("id", ""), str) for row in rows):
                raise cs.ConfigError([f"{key}: expected a list of objects with text ids"])
        new = copy.deepcopy(data)
        new["schema"] = cs.SCHEMA
        kept = _keep_secrets(new, cur)
        notes = [f"Kept {len(kept)} password(s) from the current config (the file had none)."] if kept else []
        mode = "replace"
    notes += cs.repair(new)
    errs = cs.validate(new)
    if errs:
        raise cs.ConfigError(errs)
    report = {"format": fmt, "mode": mode, "servers": len(new.get("servers", [])), "notes": notes,
              "backup": None, "applied": False}
    if dry_run:
        return report
    dest = store.replace(new, backup_dir=backup_dir, reason="import")
    report["backup"] = str(dest) if dest else None
    report["applied"] = True
    _log.info("imported %s config (%s): %s", fmt, mode, "; ".join(notes))
    return report
