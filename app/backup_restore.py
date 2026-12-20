"""Preview, scope checks and lifecycle of a Studio restore.

Filesystem staging/rollback lives in backups. No shutdown or change to Studio's
configuration is allowed until every archive member has passed verification.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import zipfile
from contextlib import nullcontext
from pathlib import Path

from . import backup_history
from . import backups as B
from . import config_store as cs
from . import opsutil as U
from . import paths, services, ue_ini
from .catalog import FILES, GUS, MAX_RAW_INI, SettingsCatalog
from .jobs import JobFailed


_PREVIEW_KEY = secrets.token_bytes(32)


def _token(svc, sid, cfg, archive, manifest, *, live=True):
    """Bind the preview to the target, archive and settings without exposing secrets."""
    srv = svc._server(sid)
    install = svc.store.install(srv["install_id"])
    members = [{k: s.get(k) for k in ("id", "install_id", "cluster_id", "overrides", "name", "session_name",
                                       "server_password", "ports", "order", "mods", "passive_mods")}
               for s in svc.store.servers() if s.get("install_id") == srv["install_id"]
               or (srv.get("cluster_id") and srv["cluster_id"] == s.get("cluster_id"))]
    bound = [sid, srv["install_id"], srv.get("cluster_id"), cfg.map_id, cfg.cluster_origin,
             str(cfg.server_root), str(cfg.save_dir), str(cfg.config_dir), str(cfg.cluster_dir),
             str(cfg.backup_dir), members, install.get("settings"), install.get("admin_password"),
             svc._archive_key(archive), manifest]
    if live:
        # ASA rewrites its INIs when shutting down. Recheck these up to the
        # controlled stop, then continue checking the pinned installation.
        bound.append(svc.manager.is_running(sid))
        bound.extend(svc._archive_key(cfg.config_dir / name) for name in B.CONFIG_FILES)
    # A reusable public hash would allow offline guesses of the password fields.
    payload = json.dumps(bound, sort_keys=True, separators=(",", ":")).encode()
    return hmac.digest(_PREVIEW_KEY, payload, "sha256").hex()


def _small_member(path, manifest, name, maximum):
    """A read-only preview never extracts an archive or trusts claimed file sizes."""
    record = next((f for f in manifest["files"] if f["path"] == name), None)
    if record is None:
        return None
    with zipfile.ZipFile(path) as archive:
        if archive.getinfo(name).file_size > maximum:
            raise ValueError("oversized member")
        with archive.open(name) as stream:
            raw = stream.read(maximum + 1)
    if len(raw) > maximum or hashlib.sha256(raw).hexdigest() != record["sha256"]:
        raise ValueError("member changed")
    return raw


def check_cluster(cfg, path, manifest):
    """Old archives carry the stable and native cluster IDs in Manager/server.json."""
    if not cfg.cluster_origin:
        raise B.BackupError("missing cluster", B.K_CLUSTER_ID)
    try:
        saved = manifest.get("cluster_origin")
        raw = _small_member(path, manifest, "Manager/server.json", 4 * 1024 * 1024)
        if raw is not None:
            snapshot = json.loads(raw)
            cluster, server = snapshot["cluster"], snapshot["server"]
            origin = {"id": cluster["id"], "cluster_id": cluster["cluster_id"]}
            if (server["id"] != cfg.server_id or server["cluster_id"] != origin["id"]
                    or (saved is not None and saved != origin)):
                raise ValueError("inconsistent origin")
            saved = origin
        if saved != cfg.cluster_origin:
            raise ValueError("foreign cluster")
    except (*B._ARCHIVE_ERRORS, OSError, TypeError) as exc:
        raise B.BackupError("unknown or foreign cluster", B.K_CLUSTER_ID) from exc


def _peers(svc, sid, field):
    value = svc._server(sid).get(field)
    return [s for s in svc.store.servers() if value and s["id"] != sid and s.get(field) == value]


def _check_peers(svc, sid, parts):
    for part, field, key in (("config", "install_id", B.K_SHARED_CONFIG),
                             ("cluster", "cluster_id", B.K_SHARED_CLUSTER)):
        if part in parts and any(svc.manager.is_running(s["id"]) for s in _peers(svc, sid, field)):
            raise B.BackupError("target in use", key)


def _keep_access(doc, install, members, live):
    """Current credentials and RCON settings take precedence even with no restart."""
    section = "ServerSettings"
    if live.is_symlink() or (live.exists() and (B._plain_path(live) or live.stat().st_size > ue_ini.MAX_INI_BYTES)):
        raise B.BackupError("invalid active INI", B.K_LIVE_PATH)
    current = ue_ini.IniDocument.load(live)
    primary = sorted(members, key=lambda s: (s.get("order", 0), s.get("name", ""), s["id"]))[0]
    passwords = {str(s.get("server_password") or "") for s in members}
    protected = {
        "ServerPassword": next(iter(passwords)) if len(passwords) == 1 else None,
        "ServerAdminPassword": install.get("admin_password") or current.get(section, "ServerAdminPassword"),
        "RCONEnabled": True, "RCONPort": (primary.get("ports") or {}).get("rcon"),
    }
    for key in ("SpectatorPassword", "AdminListURL", "AllowedCheatersURL", "BanListURL",
                "CustomDynamicConfigUrl", "CustomLiveTuningUrl", "BadWordListURL", "BadWordWhiteListURL"):
        setting = f"{GUS}|{section}|{key}"
        protected[key] = (install.get("settings") or {}).get(setting, current.get(section, key))
    for key, value in protected.items():
        doc.remove(section, key)
        if value:
            doc.set(section, key, value)
    doc.remove("SessionSettings", "SessionName")
    for key in ("Port", "QueryPort"):
        doc.remove("SessionSettings", key)
        value = current.get("SessionSettings", key)
        if value:
            doc.set("SessionSettings", key, value)
    name = primary.get("session_name") or primary.get("name")
    if name:
        doc.set("SessionSettings", "SessionName", name)


def _settings(svc, sid, cfg, path, manifest, staging=None):
    """Use the same catalog import semantics in preview, staging and raw INI edits."""
    try:
        cat = services.catalog or SettingsCatalog(paths.bundle_dir(), svc.data_dir)
        if not cat.entries:
            raise ValueError("empty catalog")
        srv = svc._server(sid)
        install = svc.store.install(srv["install_id"])
        members = [srv, *_peers(svc, sid, "install_id")]
        settings = install.get("settings") or {}
        extras = {key: value for key, value in settings.items() if key not in cat.by_id}
        for which, name in (*FILES.items(), ("engine", "Engine.ini")):
            member = f"Config/WindowsServer/{name}"
            if staging is None:
                raw = _small_member(path, manifest, member, MAX_RAW_INI)
                if raw is None:
                    continue
            else:
                target = staging / member
                if not target.is_file():
                    continue
                if target.stat().st_size > MAX_RAW_INI:
                    raise ValueError("oversized INI")
                raw = target.read_bytes()
            text, encoding, bom = ue_ini.decode_bytes(raw)
            if "\x00" in text or "\ufffd" in text:
                raise ValueError("invalid INI text")
            doc = ue_ini.IniDocument.parse(text, encoding, bom)
            if doc.problems() or (name == GUS and not text.strip()):
                raise ValueError("malformed INI")
            if which == "engine":
                continue
            if name == GUS:
                _keep_access(doc, install, members, cfg.config_dir / name)
                if staging is not None:
                    target.write_bytes(doc.to_bytes())
            values, problems = cat.read_ini_values({name: doc}, file=name)
            if problems:
                raise ValueError("invalid INI settings")
            settings = cat.merge_raw_values(dict(install, settings=settings), which, values)
        settings = {**extras, **settings}
        changes = cat.diff(install, None, settings, None)
    except (*B._ARCHIVE_ERRORS, OSError, TypeError, IndexError, OverflowError) as exc:
        raise B.BackupError("invalid settings", B.K_CONFIG) from exc

    def commit():
        def apply(data):
            row = cs.find(data, "installs", srv["install_id"])
            if row != install:
                raise B.BackupError("installation changed", B.K_PREVIEW)
            row["settings"] = settings

        if settings != (install.get("settings") or {}):
            try:
                svc.store.update(apply, changed=["installs"])
            except (cs.ConfigError, OSError, KeyError) as exc:
                raise B.BackupError("settings could not be saved", B.K_CONFIG) from exc

    # No free-form INI text (including paths, names or passwords) crosses the API.
    def numeric(v):
        return v if isinstance(v, (int, float)) else None

    summary = {"total": len(changes),
               "changes": [{"key": change["key"], "before": numeric(change["old"]),
                            "after": numeric(change["new"])} for change in changes[:64]],
               "overrides": sum(len(s.get("overrides") or {}) for s in members)}
    return summary, commit


def preview(svc, bid):
    sid, path = svc.resolve(bid)
    cfg = svc.config_for(sid)
    manifest = B.read_manifest_safe(path)
    if not manifest or manifest.get("server_id", sid) != sid:
        raise U.OpsError(400, "bad_archive", B.K_BAD_ARCHIVE)
    if manifest.get("map") != cfg.map_id:
        raise U.OpsError(409, "wrong_map", B.K_WRONG_MAP, backup_map=manifest["map"], map=cfg.map_id)
    if manifest.get("recovery_only"):
        raise U.OpsError(400, "recovery_only", B.K_RECOVERY_ONLY)
    if not any(f["path"] == cfg.world_member and f.get("size", 1) for f in manifest["files"]):
        raise U.OpsError(400, "bad_archive", B.K_BAD_ARCHIVE)
    token = _token(svc, sid, cfg, path, manifest)
    result = {"token": token, "running": svc.manager.is_running(sid)}
    for part, prefix, field in (("config", "Config/WindowsServer/", "install_id"),
                                ("cluster", "Cluster/", "cluster_id")):
        if not any(f["path"].startswith(prefix) for f in manifest["files"]):
            continue
        row = {"others": [s.get("name", "") for s in _peers(svc, sid, field)]}
        try:
            if part == "cluster":
                check_cluster(cfg, path, manifest)
            else:
                details, _ = _settings(svc, sid, cfg, path, manifest)
                row.update(details)
            _check_peers(svc, sid, [part])
        except B.BackupError as exc:
            row["blocked"] = exc.key
        result[part] = row
    if token != _token(svc, sid, svc.config_for(sid), path, manifest):
        raise U.OpsError(409, "preview_changed", B.K_PREVIEW)
    return result


def _restart(svc, sid, job, reason):
    job.update(progress=95, step=B.S_STARTING, message=U.text(B.S_STARTING))
    result = {"started": False, "start_status": "failed", "start_job": None}
    try:
        sj = U.call_compat(svc.manager.start, sid, reason=reason, wait_online=True)
        result["start_job"] = getattr(sj, "id", None)
        state = U.wait_job(sj, 27 * 60)
        details = getattr(sj, "result", None)
        if state is None and sj is not None:
            result["start_status"] = "timeout"
        elif (state == "done" and svc.manager.is_running(sid)
              and (not hasattr(sj, "result") or isinstance(details, dict) and details.get("online") is True)):
            result.update(started=True, start_status="online")
    except Exception:  # noqa: BLE001 - data is committed even if the manager cannot start
        B._log.exception("Could not confirm startup after restore")
    return result


def _run_reserved(svc, sid, bid, path, manifest, parts, stop, countdown_min, start_after, token, job, entry):
    cfg = svc.config_for(sid)
    stopped_by_us = False
    verified = False
    stable_token = _token(svc, sid, cfg, path, manifest, live=False)

    def checked_running():
        expected = stable_token if stopped_by_us else token
        if expected != _token(svc, sid, svc.config_for(sid), path, manifest, live=not stopped_by_us):
            raise B.BackupError("target changed", B.K_PREVIEW)
        _check_peers(svc, sid, parts)
        return svc.manager.is_running(sid)

    def stop_server():
        nonlocal stopped_by_us
        sj = U.call_compat(svc.manager.stop, sid, countdown_min=countdown_min, reason="restore", backup=False)
        # A server still booting may need the full online timeout before SaveWorld.
        state = U.wait_job(sj, countdown_min * 60 + svc.stop_wait_s + 25 * 60)
        stopped_by_us = (state == "done" and (getattr(sj, "result", None) or {}).get("was_running") is not False
                         and not svc.manager.is_running(sid))
        if not stopped_by_us:
            raise B.BackupError("stop failed", B.K_STOP_FAILED)

    def prepare(staging):
        nonlocal verified
        verified = True
        if "config" in parts:
            _, commit = _settings(svc, sid, cfg, path, manifest, staging)
            return commit
        return None

    def remember_safety(path, recovery_only):
        entry.update(pre_restore_backup=B.make_bid(sid, path) if path else None, pre_recovery_only=recovery_only)
        backup_history.record(svc, sid, job, entry, checkpoint=True)

    signature = svc._archive_key(path)
    try:
        was_running = checked_running()
        if path.is_symlink() or svc.resolve(bid) != (sid, path):
            raise B.BackupError("archive changed", B.K_PREVIEW)
        result = B.restore_backup(
            cfg, path, is_running=checked_running, parts=tuple(parts),
            stop_server=stop_server if was_running and stop else None, clock=svc.clock, disk_usage=svc.disk_usage,
            progress=lambda s, p: job.update(progress=p, step=s, message=U.text(s)),
            expected_manifest=manifest, prepare=prepare, safety_ready=remember_safety,
            safety_blobs=lambda: {"Manager/server.json": svc._snapshot_blob(sid)})
    except Exception as exc:
        key = getattr(exc, "key", None)
        if not verified and key in (B.K_BAD_ARCHIVE, B.K_CHECKSUM, B.K_UNSAFE, B.K_CORRUPT):
            svc._remember_check(signature, False)
        if stopped_by_us and start_after is not False and key not in (B.K_ROLLBACK, B.K_PREVIEW):
            if not _restart(svc, sid, job, "restore_failed")["started"]:
                svc._toast("warn", B.K_RECOVERY_START, sid)
        raise
    svc._remember_check(signature, True)
    pre = result.get("pre_restore_backup")
    result.update(pre_restore_backup=B.make_bid(sid, Path(pre)) if pre else None, restored=bid,
                  started=False, start_status="stopped")
    restart = stopped_by_us if start_after is None else start_after
    if restart:
        result.update(_restart(svc, sid, job, "restore"))
        if not result["started"]:
            svc._toast("warn", B.K_START_FAILED, sid)
            return result
    svc._toast("success", B.T_RESTORED, sid)
    return result


def schedule(svc, sid, bid, path, manifest, parts, stop, countdown_min, start_after, preview_token):
    token = _token(svc, sid, svc.config_for(sid), path, manifest)
    if preview_token is not None and preview_token != token:
        raise U.OpsError(409, "preview_changed", B.K_PREVIEW)
    countdown_min = max(0, min(60, int(countdown_min or 0)))

    def action(job, entry):
        return _run_reserved(svc, sid, bid, path, manifest, parts, stop, countdown_min, start_after, token, job, entry)

    return submit(svc, sid, bid, parts, action)


def submit(svc, sid, bid, parts, action, *, player_id=None):
    """Whole worlds and individual profiles share one restore queue and audit trail."""
    with svc._guard:
        if svc.busy(sid):
            raise U.OpsError(409, "backup_busy", B.K_BUSY)
        job = svc.jobs.create("restore_player" if player_id else "restore", server_id=sid)
        svc._active[sid] = job

    def run(job):
        from .manager import ManagerError
        entry = {"backup": bid, "parts": ["player"] if player_id else list(parts), "status": "failed"}
        if player_id:
            entry["player_id"] = player_id
        try:
            guard = getattr(svc.manager, "restore_guard", None)
            with guard(sid, parts) if callable(guard) else nullcontext():
                lock = svc._lock_for(sid)
                if not lock.acquire(timeout=svc.stop_wait_s):
                    raise B.BackupError("backup in progress", B.K_BUSY)
                try:
                    result = action(job, entry)
                    status = result.get("start_status", "stopped")
                    entry["status"] = "unconfirmed" if status in ("failed", "timeout") else status
                    return result
                finally:
                    lock.release()
        except (B.BackupError, U.OpsError, ManagerError) as exc:
            key = exc.key or B.K_RESTORE_FAILED
            entry["error_key"] = key
            params = {name: value for name, value in exc.params.items() if name not in {"key", "sid", "level"}}
            fallback = U.text(key, "en", **params)
            if isinstance(exc, ManagerError) and fallback == key:
                fallback = exc.message if exc.message != exc.code else U.text(B.K_BUSY)
            params.setdefault("error", fallback)
            svc._toast("error", key, sid, **params)
            raise JobFailed(params["error"], key, **params) from exc
        except Exception as exc:  # noqa: BLE001
            B._log.exception("Restore failed")
            entry["error_key"] = B.K_RESTORE_FAILED
            reason = type(exc).__name__
            svc._toast("error", B.T_RESTORE_FAILED, sid, error=reason)
            raise JobFailed(U.text(B.K_RESTORE_FAILED, error=reason), B.K_RESTORE_FAILED, error=reason) from exc
        finally:
            backup_history.record(svc, sid, job, entry)

    return svc.jobs.run(job, run)

