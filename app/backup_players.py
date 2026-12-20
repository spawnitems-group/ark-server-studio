"""Restore exactly one local ASA profile, never a renamed or cross-server upload.

Account identity comes from the archive member and server, not a display name.
Whole-world ownership and transfer state cannot be inferred from a profile alone.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import unicodedata
import uuid
from dataclasses import replace
from pathlib import Path, PurePosixPath

from . import backup_history as history
from . import backup_restore as restore
from . import backups as B
from . import opsutil as U
from . import services

_ID = re.compile(r"(?:[a-fA-F0-9]{32}|[0-9]{17})")
_MAX_PROFILE = 32 * 1024 * 1024
_MAX_RESULTS = 50
_TRIBES = {".arktribe", ".arktributetribe"}
K_PLAYER = U.msg("backup.player.invalid", "This profile is missing, ambiguous or unreadable.",
                 "Das Profil fehlt, ist mehrdeutig oder lässt sich nicht lesen.")
K_ORIGIN = U.msg("backup.player.origin", "Choose a Studio backup made for this server, map and cluster.",
                 "Wähle ein Studio-Backup dieses Servers, dieser Karte und dieses Clusters.")
K_OFFLINE = U.msg("backup.player.offline", "Stop this server and all maps in its cluster, then refresh the preview.",
                  "Stoppe diesen Server und alle Karten seines Clusters. Aktualisiere anschließend die Vorschau.")
K_DUPLICATE = U.msg("backup.player.duplicate",
                    "This account also has a profile on another map in the cluster. Resolve the conflict first.",
                    "Dieses Konto hat auch ein Profil auf einer anderen Clusterkarte. Kläre zuerst den Konflikt.")
K_TRANSFER = U.msg("backup.player.transfer",
                   "Transfer data for this account exists in the cluster or backup. Check transfers first.",
                   "Im Cluster oder Backup gibt es Transferdaten für dieses Konto. Prüfe zuerst die Transfers.")
K_IDENTITY = U.msg("backup.player.identity",
                   "The character or tribe IDs conflict. Use a matching save or inspect a copy manually.",
                   "Charakter- oder Stammes-IDs widersprechen sich. Wähle einen passenden Stand oder prüfe eine Kopie.")
K_SAME = U.msg("backup.player.same", "This profile is already identical to the backup.",
               "Das Profil stimmt bereits mit dem Backup überein.")
K_CONFIRM = U.msg("backup.player.confirm", "Review the account ID and ownership warning before restoring.",
                  "Prüfe vor dem Einspielen die Konto-ID und den Hinweis zum Besitz.")
K_WORLD = U.msg("backup.player.world", "This map needs a current world save before a single profile can be restored.",
                "Für ein einzelnes Profil braucht diese Karte zunächst einen aktuellen Weltspielstand.")
K_UNDO = U.msg("backup.player.undo_changed",
               "The profile, tribes or world changed since recovery. Automatic removal is no longer safe.",
               "Profil, Stämme oder Welt haben sich seit der Rettung geändert. Automatisches Entfernen ist nicht mehr sicher.")
K_ROLLBACK = U.msg("backup.player.rollback",
                   "Another file took the profile’s place. Keep the server stopped and inspect the safety ZIP and .studio-player-*.old file.",
                   "Eine fremde Datei hat das Profil ersetzt. Lass den Server gestoppt und prüfe die Sicherheitskopie und die Datei .studio-player-*.old.")
T_DONE = U.msg("backup.player.done", "Player profile restored. The server remains stopped.",
               "Spielerprofil wiederhergestellt. Der Server bleibt gestoppt.")
T_UNDONE = U.msg("backup.player.undone", "Newly added profile removed after a safety backup.",
                 "Das neu hinzugefügte Profil wurde nach einer Sicherung entfernt.")


def _require(test, key, status=409):
    if not test:
        raise U.OpsError(status, "player_restore", key)


def _archive(svc, bid):
    sid, path = svc.resolve(bid)
    cfg = svc.config_for(sid)
    man = B.read_manifest_safe(path)
    _require(man and not svc._known_bad(path), B.K_BAD_ARCHIVE, 400)
    _require(not man.get("recovery_only"), B.K_RECOVERY_ONLY)
    _require(man.get("server_id") == sid and man["map"] == cfg.map_id, K_ORIGIN)
    _require(any(f["path"] == cfg.world_member and f.get("size", 0) > 0 for f in man["files"]), B.K_BAD_ARCHIVE)
    return cfg, path, man


def _plausible(pid):
    return (isinstance(pid, str) and _ID.fullmatch(pid) and pid.lower() not in ("0" * 32, "f" * 32)
            and (len(pid) == 32 or pid.startswith("76561")))


def _account(name):
    stem, dot, suffix = name.rpartition(".")
    return stem.lower() if dot and suffix.lower() == "arkprofile" and _plausible(stem) else None


def _profiles(man):
    prefix = f"SavedArks/{man['map']}/"
    rows = {}
    ignored = 0
    for f in man["files"]:
        if not f["path"].startswith(prefix) or not f["path"].casefold().endswith(".arkprofile"):
            continue
        pid = _account(f["path"][len(prefix):])
        if not pid or not 0 < f.get("size", 0) <= _MAX_PROFILE:
            ignored += 1
            continue
        _require(pid not in rows, K_PLAYER)
        rows[pid] = f
    return rows, ignored


def _names(sid):
    if services.players is None:
        return {}
    data = U.safe(services.players.snapshot, sid, default={}) or {}
    names = {}
    for p in [*data.get("recent", []), *data.get("online", [])]:
        pid = str(p.get("eos_id") or "").lower()
        if _ID.fullmatch(pid):
            name = str(p.get("name") or "")
            names[pid] = "".join(c for c in name if unicodedata.category(c)[0] != "C")[:80].strip()
    return names


def list_players(svc, bid, query="", offset=0):
    cfg, _, man = _archive(svc, bid)
    names = _names(cfg.server_id)
    profiles, ignored = _profiles(man)
    q = str(query or "")[:100].strip().casefold()
    rows = [{"id": pid, "name": names.get(pid, ""), "size": entry["size"]}
            for pid, entry in profiles.items() if q in pid or q in names.get(pid, "").casefold()]
    rows.sort(key=lambda p: (not p["name"], p["name"].casefold(), p["id"]))
    return {"items": rows[offset:offset + _MAX_RESULTS], "offset": offset, "total": len(rows),
            "ignored": ignored, "map": cfg.map_id}


def _tag_number(data, key, kind):
    """Recognise an unambiguous length-prefixed integer tag. Absence means unknown.

    Never interpret arbitrary offsets, rewrite profile bytes or infer an owner
    from a display name. These hints can veto a change but cannot authorise it.
    """
    def fstring(word):
        return struct.pack("<I", len(word) + 1) + word.encode("ascii") + b"\0"

    size = 8 if kind == "UInt64Property" else 4
    marker = fstring(key) + fstring(kind) + struct.pack("<II", size, 0)
    pos = data.find(marker)
    if pos < 0 or data.find(marker, pos + 1) >= 0:
        return None
    pos += len(marker)
    if pos + size > len(data):
        return None
    value = int.from_bytes(data[pos:pos + size], "little", signed=kind == "IntProperty")
    return value if value > 0 else None


def _hints(data):
    return {"character": _tag_number(data, "PlayerDataID", "UInt64Property")
                         or _tag_number(data, "PlayerId", "UInt32Property"),
            "tribe": _tag_number(data, "TribeID", "IntProperty")}


def _file_stamp(path):
    if B._plain_path(path):
        raise B.BackupError("file expected", B.K_LIVE_PATH)
    stat = path.lstat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def _existing(cfg, pid):
    _require(cfg.save_dir.resolve().is_relative_to(Path(cfg.server_root).resolve()), B.K_LIVE_PATH)
    _require(os.path.lexists(cfg.save_dir) and B._plain_path(cfg.save_dir), K_WORLD)
    world = cfg.save_dir / f"{cfg.map_id}.ark"
    _require(os.path.lexists(world) and _file_stamp(world)[3] > 0, K_WORLD)
    candidates = [p for p in cfg.save_dir.iterdir() if _account(p.name) == pid]
    _require(len(candidates) <= 1, K_PLAYER)
    path = candidates[0] if candidates else None
    if path:
        _require(_file_stamp(path)[3] <= _MAX_PROFILE, K_PLAYER)
    return path, world


def _tribes(cfg, man):
    prefix = f"SavedArks/{cfg.map_id}/"
    saved = {f["path"][len(prefix):].lower(): f["sha256"] for f in man["files"]
             if f["path"].startswith(prefix) and PurePosixPath(f["path"]).suffix.lower() in _TRIBES}
    live = {}
    for path in cfg.save_dir.iterdir():
        if path.suffix.lower() not in _TRIBES:
            continue
        _file_stamp(path)
        live[path.name.lower()] = B.sha256_file(path)
    return saved, live


def _transfer(name, pid):
    lower = name.casefold()
    return lower == pid or lower.startswith(pid + ".") or lower.startswith(pid + "_")


def _cluster_warning(svc, cfg, pid, path, man):
    sid = cfg.server_id
    srv = svc._server(sid)
    cid = srv.get("cluster_id")
    snapshot = restore._small_member(path, man, "Manager/server.json", 4 * 1024 * 1024)
    if snapshot is None:
        return K_ORIGIN
    server = json.loads(snapshot)["server"]
    if server["id"] != sid or server.get("cluster_id") != cid or U.effective_map(server) != cfg.map_id:
        return K_ORIGIN
    for folder in ("PlayerUploads", "PlayerDownloads", "Players"):
        root = cfg.save_dir / folder
        if os.path.lexists(root):
            _require(B._plain_path(root), B.K_LIVE_PATH)
            if any(_transfer(name.name, pid) for name in B._live_tree(root)):
                return K_TRANSFER
    if not cid:
        if man.get("cluster_origin") or any(f["path"].startswith("Cluster/") for f in man["files"]):
            return K_ORIGIN
        return None
    directory = svc._cluster_dir(dict(srv, backup={"include_cluster": True}))
    if directory is None:
        return K_ORIGIN
    restore.check_cluster(replace(cfg, cluster_origin={"id": cid, "cluster_id": directory.name}), path, man)
    for peer in restore._peers(svc, sid, "cluster_id"):
        if svc.manager.is_running(peer["id"]):
            return K_OFFLINE
        other = svc.config_for(peer["id"])
        root = other.save_dir
        if os.path.lexists(root):
            _require(root.resolve().is_relative_to(Path(other.server_root).resolve()) and B._plain_path(root),
                     B.K_LIVE_PATH)
            if any(_account(p.name) == pid for p in root.iterdir()):
                return K_DUPLICATE
    if any(f["path"].startswith("Cluster/") and _transfer(PurePosixPath(f["path"]).name, pid) for f in man["files"]):
        return K_TRANSFER
    if os.path.lexists(directory):
        _require(B._plain_path(directory), B.K_LIVE_PATH)
        if any(_transfer(name.name, pid) for name in B._live_tree(directory)):
            return K_TRANSFER
    return None


def _fingerprint(world, digest, tribes, world_hash=None):
    state = [_file_stamp(world), digest, tribes, world_hash]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _inspect(svc, bid, pid):
    _require(_plausible(pid), K_PLAYER, 400)
    pid = pid.lower()
    cfg, path, man = _archive(svc, bid)
    sid = cfg.server_id
    profiles, _ = _profiles(man)
    source = profiles.get(pid)
    undo = None if source else history.undo_addition(svc, sid, bid, pid)
    _require(source or undo, K_PLAYER, 404)
    existing, world = _existing(cfg, pid)
    live = existing.read_bytes() if existing else None
    live_hash = hashlib.sha256(live).hexdigest() if live is not None else None
    data = restore._small_member(path, man, source["path"], _MAX_PROFILE) if source else None
    saved_id, live_id = _hints(data or b""), _hints(live or b"")
    archived, current = _tribes(cfg, man)
    changes = sum(archived.get(name) != current.get(name) for name in archived.keys() | current.keys())
    blocked = _cluster_warning(svc, cfg, pid, path, man)
    fingerprint = _fingerprint(world, live_hash, current, B.sha256_file(world) if undo else None)
    if svc.manager.is_running(sid):
        blocked = K_OFFLINE
    elif undo and (existing is None or undo != fingerprint):
        blocked = K_UNDO
    elif source and source["sha256"] == live_hash:
        blocked = K_SAME
    elif any(saved_id[key] and live_id[key] and saved_id[key] != live_id[key] for key in saved_id):
        blocked = K_IDENTITY
    elif saved_id["tribe"] and f"{saved_id['tribe']}.arktribe" not in current:
        blocked = K_IDENTITY
    target = existing
    if source and target is None:
        target = cfg.save_dir / PurePosixPath(source["path"]).name
    action = "remove" if undo else "replace" if existing else "add"
    result = {"id": pid, "name": _names(sid).get(pid, ""), "map": cfg.map_id, "action": action,
              "profile_size": len(data or b""), "current_size": len(live or b""), "blocked": blocked,
              "cluster": bool(svc._server(sid).get("cluster_id")), "tribes": len(current),
              "saved_tribes": len(archived), "different_tribes": changes,
              "saved_tribe": saved_id["tribe"], "live_tribe": live_id["tribe"]}
    if not blocked:
        # Tie confirmation to the selected bytes, world, tribe inventory and account.
        bound = [restore._token(svc, sid, cfg, path, man), fingerprint, result, str(target)]
        result["token"] = hashlib.sha256(json.dumps(bound, sort_keys=True).encode()).hexdigest()
    return result, cfg, path, man, target, data, live_hash


def _inspect_safe(svc, bid, pid):
    try:
        return _inspect(svc, bid, pid)
    except B.BackupError as exc:
        raise U.OpsError(409, "player_restore", exc.key or K_PLAYER, **exc.params) from exc
    except (*B._ARCHIVE_ERRORS, OSError, TypeError, AttributeError) as exc:
        raise U.OpsError(409, "player_restore", K_PLAYER) from exc


def preview(svc, bid, pid):
    return _inspect_safe(svc, bid, pid)[0]


def _publish(source, target):
    """Claim a name without replacing a file created after the last inspection."""
    if os.name == "nt":
        os.rename(source, target)
    else:
        os.link(source, target)
        source.unlink()


def _exchange(target, data, expected):
    """Swap on the save volume and keep the original until the result is verified."""
    stamp = uuid.uuid4().hex
    temp = target.with_name(f".studio-player-{stamp}.tmp")
    old = target.with_name(f".studio-player-{stamp}.old")
    temporary = moved = installed = False
    try:
        if data is not None:
            with temp.open("xb") as stream:
                temporary = True
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            digest = hashlib.sha256(data).hexdigest()
            _require(B.sha256_file(temp) == digest, K_PLAYER)
            owned = _file_stamp(temp)[:2]
        if expected is not None:
            _publish(target, old)
            moved = True
            _file_stamp(old)
            _require(B.sha256_file(old) == expected, B.K_PREVIEW)
        if data is not None:
            _publish(temp, target)
            installed, temporary = True, False
            _require(_file_stamp(target)[:2] == owned and B.sha256_file(target) == digest, K_PLAYER)
        else:
            _require(not os.path.lexists(target), B.K_PREVIEW)
        if moved:
            old.unlink()
    except Exception as exc:
        try:
            if installed:
                # Never remove a file substituted by an outside writer.
                if _file_stamp(target)[:2] != owned:
                    raise OSError("the published profile was replaced")
                target.unlink()
            if moved:
                _publish(old, target)
        except (OSError, B.BackupError) as rollback:
            raise B.BackupError("profile rollback incomplete", K_ROLLBACK) from rollback
        if isinstance(exc, OSError):
            raise B.BackupError("profile exchange failed", B.K_LIVE_PATH) from exc
        raise
    finally:
        if temporary:
            U.safe(temp.unlink)


def schedule(svc, bid, pid, body):
    token = body.get("token")
    _require(_plausible(pid) and body.get("confirm_id") == pid
             and body.get("acknowledge") is True and isinstance(token, str) and len(token) == 64, K_CONFIRM, 400)
    sid, _ = svc.resolve(bid)
    pid = pid.lower()

    def checked():
        plan = _inspect_safe(svc, bid, pid)
        _require(not plan[0]["blocked"], plan[0]["blocked"])
        _require(plan[0]["token"] == token, B.K_PREVIEW)
        return plan

    def action(job, entry):
        details, cfg, archive, man, target, data, original = checked()
        entry["action"] = details["action"]
        signature = svc._archive_key(archive)
        progress = lambda f: job.update(progress=2 + f * 38, step=B.S_CHECK, message=U.text(B.S_CHECK))
        try:
            B.verify_backup(cfg, archive, expected_manifest=man, progress=progress)
        except B.BackupError as exc:
            if exc.key in (B.K_BAD_ARCHIVE, B.K_UNSAFE, B.K_CHECKSUM):
                svc._remember_check(signature, False)
            raise
        svc._remember_check(signature, True)
        B._check_backup_location(cfg)
        B._restore_inventory(cfg, (), None)
        B.check_disk_space(cfg.save_dir, len(data or b""), cfg.min_free_bytes, svc.disk_usage)
        job.update(progress=45, step=B.S_PRE_RESTORE, message=U.text(B.S_PRE_RESTORE))
        pre = B.create_backup(cfg, label="pre-restore", clock=svc.clock, disk_usage=svc.disk_usage,
                              extra_blobs={"Manager/server.json": svc._snapshot_blob(sid)})
        safety = B.read_manifest(pre)
        B.verify_backup(cfg, pre, expected_manifest=safety)
        entry["pre_restore_backup"] = B.make_bid(sid, pre)
        member = f"SavedArks/{cfg.map_id}/{target.name}"
        before = next((f for f in safety["files"] if f["path"] == member), None)
        _require((before or {}).get("sha256") == original, B.K_PREVIEW)
        entry["pre_recovery_only"] = bool(before and not before.get("size"))
        job.update(progress=90, step=B.S_SWAP, message=U.text(B.S_SWAP))
        checked()
        if details["action"] == "add":
            world = cfg.save_dir / f"{cfg.map_id}.ark"
            world_hash = next(f["sha256"] for f in safety["files"] if f["path"] == cfg.world_member)
            entry["fingerprint"] = _fingerprint(world, hashlib.sha256(data).hexdigest(), _tribes(cfg, man)[1], world_hash)
        if not history.record(svc, sid, job, entry, checkpoint=True) and details["action"] == "add":
            raise B.BackupError("no durable undo record", history.K_WRITE)
        _exchange(target, data, original)
        svc._toast("success", T_UNDONE if data is None else T_DONE, sid)
        return {"restored": bid, "parts": ["player"], "player_id": pid, "action": details["action"],
                "pre_restore_backup": entry["pre_restore_backup"], "pre_recovery_only": entry["pre_recovery_only"],
                "started": False, "start_status": "stopped"}

    return restore.submit(svc, sid, bid, ["player", "cluster"], action, player_id=pid)

