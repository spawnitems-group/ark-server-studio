"""Offline comparison of configured ASA loadouts. Never query CurseForge for installed versions."""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path

from . import instance, steam

MEMBER = "Manager/mods.json"
LEGACY_MEMBER = "Manager/server.json"
MAX_MODS = 2048
MAX_RECORD = 4 << 20
MAX_LIBRARY = 32 << 20
MOD_ID = re.compile(r"[0-9]{1,12}")
FILE_ID = re.compile(r"[1-9][0-9]{0,18}")


def _library(root: Path) -> dict:
    """Read only local library metadata. No recursive mod folder scans or network calls."""
    game = Path(root) / "ShooterGame"
    for base in (game / "Binaries" / "Win64" / "ShooterGame", game):
        library = base / "ModsUserData" / str(steam.ASA_CURSEFORGE_GAME_ID) / "library.json"
        try:
            with library.open("rb") as f:
                raw = f.read(MAX_LIBRARY + 1)
            if len(raw) > MAX_LIBRARY:
                return {}
            installed = {}
            steam._walk_library(json.loads(raw), installed)
            return installed
        except FileNotFoundError:
            continue
        except (ValueError, RecursionError, OSError):
            # A partial write or inaccessible primary library cannot establish the installed build.
            return {}
    return {}


def _loadout(server: dict, installed: dict) -> list[dict] | None:
    if not isinstance(server, dict) or not isinstance(server.get("mods"), list):
        return None
    if not isinstance(server.get("passive_mods", []), list):
        return None
    if len(server["mods"]) + len(server.get("passive_mods", [])) > MAX_MODS:
        return None
    for item in [*server["mods"], *server.get("passive_mods", [])]:
        mid = item.get("id") if isinstance(item, dict) else item
        if not isinstance(mid, (str, int)) or not MOD_ID.fullmatch(str(mid)):
            return None
        if isinstance(item, dict) and not isinstance(item.get("enabled", True), bool):
            return None
    try:
        active, passive = instance.mods_for(server)
    except ValueError:
        return None
    rows = []
    for mode, ids in (("active", active), ("passive", passive)):
        for mid in ids:
            if not MOD_ID.fullmatch(mid):
                return None
            file_id = str(installed.get(mid, {}).get("file_id"))
            rows.append({"id": mid, "mode": mode, "file_id": file_id if FILE_ID.fullmatch(file_id) else None})
    return rows


def snapshot(server: dict, root: Path) -> bytes:
    """A small, allowlisted snapshot. No paths, free text, credentials, command lines or remote metadata."""
    rows = _loadout(server, _library(root))
    return json.dumps({"format": 1, "mods": rows}, separators=(",", ":")).encode("ascii")


def _saved(z: zipfile.ZipFile, manifest: dict) -> tuple[str, list[dict] | None]:
    entries = {entry["path"]: entry for entry in manifest["files"]}
    name = MEMBER if MEMBER in entries else LEGACY_MEMBER
    if name not in entries or z.getinfo(name).file_size > MAX_RECORD:
        return "unavailable", None
    raw = z.read(name)
    if hashlib.sha256(raw).hexdigest() != entries[name]["sha256"]:
        raise ValueError("metadata checksum mismatch")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return "unavailable", None
    if not isinstance(data, dict):
        return "unavailable", None
    if name == LEGACY_MEMBER:
        rows = _loadout(data.get("server"), {})
        return ("legacy", rows) if rows is not None else ("unavailable", None)
    mods = data.get("mods")
    if data.get("format") != 1 or not isinstance(mods, list) or len(mods) > MAX_MODS:
        return "unavailable", None
    rows, seen = [], set()
    for entry in mods:
        if not isinstance(entry, dict):
            return "unavailable", None
        mid, mode, version = entry.get("id"), entry.get("mode"), entry.get("file_id")
        if (not isinstance(mid, str) or not MOD_ID.fullmatch(mid) or mid in seen
                or mode not in ("active", "passive")):
            return "unavailable", None
        seen.add(mid)
        rows.append({"id": mid, "mode": mode, "file_id": version if isinstance(version, str)
                     and FILE_ID.fullmatch(version) else None})
    return "inventory", rows


def _positions(rows: list[dict]) -> dict:
    counts = {"active": 0, "passive": 0}
    out = {}
    for row in rows:
        mode = row["mode"]
        counts[mode] += 1
        out[row["id"]] = {"mode": mode, "position": counts[mode], "file_id": row["file_id"]}
    return out


def _relative_ranks(items: dict, other: dict) -> dict:
    # Insertions, removals and mode switches should not flag all following mods as reordered.
    ranks = {}
    counts = {"active": 0, "passive": 0}
    for mid, row in items.items():
        mode = row["mode"]
        if other.get(mid, {}).get("mode") == mode:
            counts[mode] += 1
            ranks[mid] = counts[mode]
    return ranks


def compare(z: zipfile.ZipFile, manifest: dict, server: dict, root: Path) -> dict:
    """Compare the archived launch configuration with the next normal launch configuration."""
    source, saved = _saved(z, manifest)
    library = _library(root)
    current = _loadout(server, library)
    if saved is None or current is None:
        return {"source": "unavailable", "status": "unavailable", "rows": [], "counts": {}}

    before, now = _positions(saved), _positions(current)
    old_rank, new_rank = _relative_ranks(before, now), _relative_ranks(now, before)
    counts = dict.fromkeys(("missing", "extra", "mode", "order", "version", "unknown", "changed"), 0)
    rows = []
    for mid in dict.fromkeys([*before, *now]):
        old, new = before.get(mid), now.get(mid)
        flags = []
        if not new:
            flags.append("missing")
        elif not old:
            flags.append("extra")
        else:
            if old["mode"] != new["mode"]:
                flags.append("mode")
            elif old_rank[mid] != new_rank[mid]:
                flags.append("order")
            if not old["file_id"] or not new["file_id"]:
                flags.append("unknown")
            elif old["file_id"] != new["file_id"]:
                flags.append("version")
        for flag in flags:
            counts[flag] += 1
        if any(flag != "unknown" for flag in flags):
            counts["changed"] += 1
        label = library.get(mid, {}).get("name")
        # Only read display names from the local library, never arbitrary archive text.
        if not isinstance(label, str) or not label.isprintable() or len(label) > 100:
            label = ""
        rows.append({"id": mid, "name": label, "before": old, "current": new, "flags": flags})
    status = "changed" if counts["changed"] else "partial" if counts["unknown"] else "match"
    return {"source": source, "status": status, "counts": counts, "rows": rows,
            "saved_count": len(before), "current_count": len(now)}
