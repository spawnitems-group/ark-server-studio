"""Start a disposable copy of a world, never a managed server or a program from the ZIP."""
from __future__ import annotations

import ctypes
import os
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from . import backup_mods, backups, instance, opsutil as U, ports, services, sim_guard, winproc
from .jobs import JobFailed
from .web.router import ApiError, route

TIMEOUT_S = 15 * 60
_STABLE_S = 3
_START = threading.Lock()
_active = None
# The trial uses only the configured installation and current mod IDs. Never accept
# a ZIP-provided command, executable, INI, cluster directory or server password.
_SKIP_DIRS = {"saved", "arkapi", "asaapi", "modsuserdata", "crashreports", "logs", ".git"}
_SKIP_SUFFIXES = {".bat", ".ps1", ".cmd", ".env", ".log", ".zip", ".7z", ".bak", ".pfx", ".pem", ".key"}
_SKIP_FILES = {"version.dll", "winmm.dll", "winhttp.dll", "gameusersettings.ini", "game.ini",
               "engine.ini", "defaultgameusersettings.ini", "server.json", "config.json", ".env"}


def _error(name, **params):
    return JobFailed("Backup trial failed", "trial.error." + name, **params)


def _identity(p: Path):
    st = p.lstat()
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
        raise _error("link")
    return st.st_dev, st.st_ino


def _validate_exe(exe: Path):
    """Reject missing, renamed text, truncated, non-x64 or DLL launchers, never autodiscover an alternative."""
    if not exe.is_file():
        raise _error("install")
    _identity(exe)
    with exe.open("rb") as stream:
        dos = stream.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            raise _error("install")
        offset, = struct.unpack_from("<I", dos, 60)
        stream.seek(offset)
        pe = stream.read(26)
        if (len(pe) != 26 or pe[:4] != b"PE\0\0" or struct.unpack_from("<H", pe, 4)[0] != 0x8664
                or struct.unpack_from("<H", pe, 22)[0] & 0x2002 != 2 or pe[24:26] != b"\x0b\x02"):
            raise _error("install")


def _installation(root: Path, check_cancel):
    """Enumerate regular files without following junctions, nested installs or Saved trees."""
    if not winproc.is_local_fixed_path(root) or root == Path(root.anchor):
        raise _error("location")
    _identity(root)
    executable = root.joinpath(*instance.EXE_REL)
    if not executable.resolve().is_relative_to(root):
        raise _error("link")
    _validate_exe(executable)
    folders = [root / "ShooterGame", root / "Engine"]
    while folders:
        folder = folders.pop()
        _identity(folder)
        for src in folder.iterdir():
            check_cancel()
            name = src.name.casefold()
            if (name in _SKIP_DIRS or name in _SKIP_FILES or src.suffix.casefold() in _SKIP_SUFFIXES
                    or (name.endswith(".exe") and src != executable)
                    or (name == "windowsserver" and folder.name.casefold() == "config")
                    or (name == "plugins" and folder == executable.parent)):
                continue
            identity = _identity(src)
            if src.is_dir():
                folders.append(src)
            elif src.is_file():
                st = src.stat()
                yield src.relative_to(root), identity, st.st_size, st.st_mtime_ns


def _copy_install(root, dest, files, job):
    total = sum(size for _, _, size, _ in files)
    done = 0
    for rel, identity, size, mtime in files:
        job.check_cancel()
        src, dst = root / rel, dest / rel
        if _identity(src) != identity or not src.resolve().is_relative_to(root):
            raise _error("link")
        dst.parent.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as reader, dst.open("xb") as writer:
            while chunk := reader.read(4 << 20):
                job.check_cancel()
                writer.write(chunk)
                done += len(chunk)
                job.update(progress=25 + 45 * done / max(total, 1), step="trial.step.copy")
            if writer.tell() != size or os.fstat(reader.fileno()).st_mtime_ns != mtime:
                raise _error("changed")


def _memory_mb():
    stats = winproc.system_metrics()
    return max(0, stats["ram_total_mb"] - stats["ram_used_mb"]) if stats["ram_total_mb"] else None


def _prepare(svc, sid, archive, sim, check_cancel):
    srv = svc.store.server(sid)
    cfg = svc.config_for(sid)
    parent = Path(svc.data_dir).resolve()
    root = Path(cfg.server_root).resolve()
    if not winproc.is_local_fixed_path(parent) or parent.is_relative_to(root):
        raise _error("location")
    if svc.manager.is_busy(sid):
        raise _error("busy")
    manifest = backups.read_manifest(archive)
    if manifest.get("recovery_only"):
        raise _error("recovery")
    if manifest["map"] != cfg.map_id or manifest.get("server_id", sid) != sid:
        raise _error("wrong")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{1,63}", cfg.map_id):
        raise _error("world")
    # Require the canonical world. Otherwise ASA can silently create a fresh map.
    with zipfile.ZipFile(archive) as z:
        world = f"SavedArks/{cfg.map_id}/{cfg.map_id}.ark"
        if world not in z.namelist() or not z.getinfo(world).file_size:
            raise _error("world")
        raw = sum(info.file_size for info in z.infolist())
    active, passive = instance.mods_for(srv)
    files = [] if sim else list(_installation(root, check_cancel))
    ram = 0 if sim else instance.ram_estimate_gb(cfg.map_id) * 1024
    needed = raw + sum(size for _, _, size, _ in files) + cfg.min_free_bytes
    plan = {"sim": sim, "map": cfg.map_id, "timeout_s": TIMEOUT_S, "mods": len(active) + len(passive),
            "required_bytes": needed, "free_bytes": svc.disk_usage(str(parent)).free,
            "ram_mb": ram, "available_mb": _memory_mb(), "live": any(
                svc.manager.is_running(s["id"]) for s in svc.store.servers())}
    return plan, cfg, files, active, passive


def _world(staging, paths, map_id):
    """Only save records go into the temporary server, even for custom ZIPs."""
    source = staging / "SavedArks" / map_id
    target = paths.save_dir
    target.mkdir(parents=True, exist_ok=False)
    for f in source.iterdir():
        if f.suffix.lower() in {".ark", ".ark-wal", ".ark-shm", ".ark-journal", ".arkprofile",
                              ".arktribe", ".arktributetribe"}:
            f.rename(target / f.name)
    world = target / (map_id + ".ark")
    if not world.is_file() or not world.stat().st_size:
        raise _error("world")
    backups.verify_ark_copy(world)


def _trial_args(paths, map_id, active, passive, selected, sim):
    # Generate a new session and passwords, even when ASA ignores a launch option.
    server = {"map": map_id, "session_name": "StudioTrial-" + secrets.token_hex(5),
              "server_password": secrets.token_hex(12), "ports": selected, "player_slots": 1,
              "mods": active, "passive_mods": passive, "platforms": "PC"}
    install = {"admin_password": secrets.token_hex(12)}
    args = instance.build_args(server, install, catalog=False)
    args[0] = args[0].replace("?RCONEnabled=True?", "?RCONEnabled=False?")
    args.extend(["-MULTIHOME=127.0.0.1", "-unattended", "-NoCrashDialog"])
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.gus_ini.write_text(
        "[ServerSettings]\nRCONEnabled=False\nPreventDownloadSurvivors=True\nPreventDownloadItems=True\n"
        "PreventDownloadDinos=True\nPreventUploadSurvivors=True\nPreventUploadItems=True\nPreventUploadDinos=True\n"
        f"ServerPassword={server['server_password']}\nServerAdminPassword={install['admin_password']}\n",
        encoding="utf-8")
    if sim:
        prefix = instance.python_tool_prefix(instance.tool_path("fake_asa.py"))
        # Windows venv python.exe is a redirector. Launch the stdlib-only simulator
        # directly so the PID we supervise is the one owning the loopback socket.
        if os.name == "nt" and not getattr(sys, "frozen", False) and sys.prefix != sys.base_prefix:
            interpreter = getattr(sys, "_base_executable", None)
            if interpreter and Path(interpreter).is_file():
                prefix[0] = interpreter
        return prefix + [f"-simroot={paths.root}"] + args
    return [str(paths.exe)] + args


def _check_binding(pid, port):
    """On Windows verify the trial's own UDP endpoint before reporting startup."""
    if os.name != "nt":
        return True
    table = ctypes.WinDLL("iphlpapi").GetExtendedUdpTable
    found = False
    for family, fmt, loopback in ((socket.AF_INET, "<4sII", "127.0.0.1"), (socket.AF_INET6, "<16s4xII", "::1")):
        size = ctypes.c_uint32(16384)
        for _ in range(3):
            buf = ctypes.create_string_buffer(size.value)
            status = table(buf, ctypes.byref(size), False, family, 1, 0)  # UDP_TABLE_OWNER_PID
            if status != 122:  # ERROR_INSUFFICIENT_BUFFER
                break
        if status == 50 and family == socket.AF_INET6:
            continue
        if status:
            raise _error("binding")
        count, = struct.unpack_from("<I", buf)
        for i in range(count):
            ip, local_port, owner = struct.unpack_from(fmt, buf, 4 + i * struct.calcsize(fmt))
            if owner == pid and socket.ntohs(local_port & 65535) in (port, port + 1):
                if ip != socket.inet_pton(family, loopback):
                    raise _error("binding")
                if socket.ntohs(local_port & 65535) == port:
                    found = True
    return found


def _run_process(job, paths, command, port, sim, *, stable_s=None):
    stable_s = _STABLE_S if stable_s is None else stable_s
    # No shell, detached server, output capture or use of the live instance manager.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = None
    if not sim:
        allowed = {"SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "USERPROFILE", "APPDATA",
                   "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PUBLIC",
                   "USERNAME", "COMPUTERNAME", "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS",
                   "PROCESSOR_ARCHITECTURE", "OS"}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        env["PATH"] = os.pathsep.join([str(paths.binaries_dir), os.path.join(env["SYSTEMROOT"], "System32"),
                                       env["SYSTEMROOT"]])
    watcher = instance.LogWatch(paths.game_log)
    job.update(progress=72, step="trial.step.start")
    job.check_cancel()
    proc = None
    guard = winproc.KillOnCloseJob()
    started = time.monotonic()
    try:
        proc = subprocess.Popen(command, cwd=paths.binaries_dir, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=flags, env=env, close_fds=True)
        if os.name == "nt" and not guard.assign_handle(proc._handle):
            raise _error("guard")
        ready = None
        while True:
            job.check_cancel()
            elapsed = time.monotonic() - started
            if proc.poll() is not None:
                raise _error("exit")
            if elapsed >= TIMEOUT_S:
                raise _error("timeout")
            bound = _check_binding(proc.pid, port)
            for line in watcher.read_new():
                if any(marker in line.lower() for marker in (
                        "fatal error", "failed to load save", "failed to load map", "save file is corrupt")):
                    raise _error("exit")
                if ready is None and instance.is_ready_line(line):
                    ready = elapsed
                    job.update(progress=93, step="trial.step.stable")
            if ready is not None and elapsed - ready >= stable_s:
                if not bound:
                    raise _error("binding")
                if proc.poll() is not None:
                    raise _error("exit")
                return round(elapsed, 1)
            time.sleep(.25)
    finally:
        job.update(progress=96, step="trial.step.stop")
        guard.close()
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()  # handle owned by this trial only
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired) as exc:
                if proc.poll() is None:
                    raise _error("stop") from exc


def _remove(path, identity, parent):
    # Remove only the original, newly allocated directory. A renamed/replaced root
    # or a junction must never turn cleanup into deletion of other data.
    for delay in (0, .2, .5, 1):
        try:
            if delay:
                time.sleep(delay)
            if path.parent != parent or path.resolve() != path or _identity(path) != identity:
                raise _error("cleanup", folder=path.name)
            shutil.rmtree(path)
            return
        except OSError:
            continue
    raise _error("cleanup", folder=path.name)


def _execute(job, svc, sid, archive, sim, *, selection=None, source=None, unattended=False, only_empty=False):
    job.update(progress=1, step="trial.step.plan")
    plan, cfg, files, active, passive = _prepare(svc, sid, archive, sim, job.check_cancel)
    parent = Path(svc.data_dir).resolve()
    if source is not None and source != fingerprint(svc, sid, archive):
        raise _error("changed")
    if unattended or selection is not None:
        if not sim and (plan["available_mb"] is None or plan["available_mb"] < plan["ram_mb"] + 1024):
            raise _error("memory")
    backups.check_disk_space(parent, plan["required_bytes"], 0, svc.disk_usage)
    job.check_cancel()
    temp = Path(tempfile.mkdtemp(prefix="trial-", dir=parent))
    identity = _identity(temp)
    try:
        staging = temp / "input"
        base = temp / "server"
        if sim:
            # Only the fresh trial directory may receive previously staged game data.
            sim_guard.check_install(base, True, claim=True)
        paths = instance.ServerPaths.build({"map": cfg.map_id}, {"path": str(base)})
        job.update(progress=3, step="trial.step.verify")

        def progress(fraction):
            job.check_cancel()
            job.update(progress=3 + 22 * fraction)

        lock = svc._lock_for(sid)
        if not lock.acquire(blocking=False):
            raise _error("busy")
        try:
            if svc.busy(sid) or archive.is_symlink() or not archive.is_file():
                raise _error("busy")
            report = backups.verify_backup(cfg, archive, staging=staging, progress=progress,
                                           disk_usage=svc.disk_usage, saves_only=True)
        finally:
            lock.release()
        job.check_cancel()
        if source is not None and source != fingerprint(svc, sid, archive):
            raise _error("changed")
        _world(staging, paths, cfg.map_id)
        if sim:
            paths.binaries_dir.mkdir(parents=True)
        else:
            _copy_install(cfg.server_root.resolve(), base, files, job)
            _validate_exe(paths.exe)
        job.check_cancel()
        if svc.manager.is_busy(sid):
            raise _error("busy")
        current = svc.store.server(sid)
        if (instance.effective_map(current) != cfg.map_id or instance.mods_for(current) != (active, passive)
                or svc.config_for(sid).server_root != cfg.server_root):
            raise _error("changed")
        servers = svc.store.servers()
        available = _memory_mb()
        if not sim and (unattended or selection is not None or any(
                svc.manager.is_running(s["id"]) for s in servers)):
            if available is None or available < plan["ram_mb"] + (1024 if unattended or selection is not None else 0):
                raise _error("memory")
        if source is not None and source != fingerprint(svc, sid, archive):
            raise _error("changed")
        if selection is not None:
            required = instance.map_mod_id(cfg.map_id)
            active = [mid for mid in active if mid == required or mid in selection]
            passive = [mid for mid in passive if mid in selection]
        try:
            selected = ports.suggest(servers, prefer={"game": 30001 + secrets.randbelow(8000) * 2})
        except RuntimeError as exc:
            raise _error("ports") from exc
        command = _trial_args(paths, cfg.map_id, active, passive, selected, sim)
        if only_empty and svc.manager.is_running(sid):
            try:
                svc.manager._confirm_empty([sid])
            except JobFailed as exc:
                raise _error("occupied") from exc
        stability = {"stable_s": 30} if selection is not None and not sim else {}
        try:
            duration = _run_process(job, paths, command, selected["game"], sim, **stability)
        finally:
            if source is not None and not job.cancelled() and source != fingerprint(svc, sid, archive):
                raise _error("changed")
        result = {"file": archive.name, "sim": sim, "map": cfg.map_id, "mods": len(active) + len(passive),
                  "profiles": report["profiles"], "tribes": report["tribes"], "seconds": duration,
                  "game_port": selected["game"], "ready": True}
    finally:
        job.update(progress=98, step="trial.step.cleanup")
        _remove(temp, identity, parent)
    job.check_cancel()
    return result


def fingerprint(svc, sid, archive):
    """Pin map, mod order, archive and game build for a reproducible sequence of trials."""
    import hashlib
    srv = svc.store.server(sid)
    install = svc.store.install(srv["install_id"])
    root = Path(install["path"])
    exe = root.joinpath(*instance.EXE_REL)
    file_stamp = None
    if exe.is_file():
        stat_info = exe.stat()
        file_stamp = (_identity(exe), stat_info.st_size, stat_info.st_mtime_ns)
    fields = (srv["install_id"], str(root), install.get("buildid"), instance.effective_map(srv),
              backup_mods.snapshot(srv, root), svc._archive_key(archive), file_stamp,
              backups.read_manifest(archive))
    return hashlib.sha256(repr(fields).encode("utf-8")).hexdigest()


def latest(svc, sid):
    """Only Studio backups for this server and map with a canonical nonempty world."""
    cfg = svc.config_for(sid)
    for row in svc.list(sid)["backups"]:
        if row.get("invalid") or row.get("recovery_only") or row.get("label") == "pre-restore":
            continue
        owner, archive = svc.resolve(row["id"])
        if owner != sid or svc._known_bad(archive):
            continue
        manifest = backups.read_manifest_safe(archive) or {}
        if manifest.get("server_id") == sid and any(
                f.get("path") == cfg.world_member and f.get("size", 0) > 0 for f in manifest.get("files", [])):
            return row, archive
    return None, None


def busy():
    with _START:
        return _active is not None and _active.finished is None


def submit(jobs, sid, kind, worker):
    """A single machine-wide memory and disk budget across all Studio trial jobs."""
    global _active
    with _START:
        if _active is not None and _active.finished is None:
            raise U.OpsError(409, "trial_busy", "trial.error.busy")
        _active = jobs.create(kind, server_id=sid, cancellable=True)
        return jobs.run(_active, worker)


def _run(job, svc, sid, archive, sim, **options):
    try:
        return _execute(job, svc, sid, archive, sim, **options)
    except sim_guard.ModeError as exc:
        raise _error("install") from exc
    except backups.BackupError as exc:
        raise JobFailed(str(exc.key), exc.key, **exc.params) from exc
    except (OSError, KeyError, ValueError, U.OpsError, zipfile.BadZipFile) as exc:
        # Never include paths, raw logs or full launch commands in jobs exposed by the UI.
        raise _error("files") from exc


def scheduled(svc, sid, *, only_empty=False):
    """Run only a disposable copy. The scheduler thread must stay responsive."""
    sim = bool(services.sim or getattr(svc.manager, "sim", False))
    if not sim and os.name != "nt":
        raise U.OpsError(409, "trial_windows", "trial.error.install")

    def worker(job):
        from . import maintenance
        from .events import toast
        try:
            if only_empty and svc.manager.is_running(sid):
                rt = U.runtime(svc.manager, sid)
                if maintenance.occupancy(rt) != 0:
                    raise _error("occupied")
            row, archive = latest(svc, sid)
            if not row:
                raise _error("missing")
            result = _run(job, svc, sid, archive, sim, source=fingerprint(svc, sid, archive),
                          unattended=True, only_empty=only_empty)
        except JobFailed as exc:
            toast("warn", exc.key, "Scheduled trial failed. Check activity.", server_id=sid, **exc.params)
            raise
        except (OSError, KeyError, ValueError, U.OpsError, backups.BackupError) as exc:
            toast("warn", "trial.error.files", "Could not read the backup.", server_id=sid)
            raise _error("files") from exc
        toast("success", "trial.schedule_ok", "Scheduled copy started successfully.", server_id=sid)
        return {"ready": True, "seconds": result["seconds"], "mods": result["mods"],
                "backup_ts": row["created_ts"], "sim": sim}

    return submit(svc.jobs, sid, "scheduled_trial", worker)


def _selection(bid):
    svc = services.require("backups")
    try:
        sid, archive = svc.resolve(bid)
    except U.OpsError as exc:
        raise ApiError(exc.status, exc.code, exc.key, **exc.params) from exc
    sim = bool(services.sim or getattr(svc.manager, "sim", False))
    if not sim and os.name != "nt":
        raise ApiError(409, "trial_windows", "trial.error.install")
    return svc, sid, archive, sim


@route("GET", "/api/backups/{bid}/trial")
def preview_trial(req):
    svc, sid, archive, sim = _selection(req.params["bid"])
    try:
        stamp = fingerprint(svc, sid, archive)
        plan = _prepare(svc, sid, archive, sim, lambda: None)[0]
        if stamp != fingerprint(svc, sid, archive):
            raise _error("changed")
        return {**plan, "revision": stamp}
    except (backups.BackupError, JobFailed) as exc:
        raise ApiError(409, "trial_unavailable", exc.key, **exc.params) from exc
    except (OSError, KeyError, ValueError, U.OpsError, zipfile.BadZipFile) as exc:
        raise ApiError(409, "trial_unavailable", "trial.error.files") from exc


@route("POST", "/api/backups/{bid}/trial")
def start_trial(req):
    if not isinstance(req.json, dict) or req.json.get("confirm") is not True:
        raise ApiError(400, "trial_confirmation", "trial.error.confirm")
    svc, sid, archive, sim = _selection(req.params["bid"])
    try:
        revision = req.json.get("revision")

        def run(job):
            return _run(job, svc, sid, archive, sim, source=revision)

        job = submit(svc.jobs, sid, "backup_trial", run)
    except U.OpsError as exc:
        raise ApiError(exc.status, exc.code, exc.key, **exc.params) from exc
    return {"job": U.job_dict(job)}

