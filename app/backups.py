"""Backups for ASA servers: hot backup, restore with rollback, GFS retention + BackupService (OPS).

Part 1 (ported from the tested reference ref_backup.py, public behaviour unchanged):
    ShooterGame/Saved/SavedArks/<Map>_WP/<Map>_WP.ark          live world (SQLite container in ASA)
    ShooterGame/Saved/SavedArks/<Map>_WP/*.arkprofile|*.arktribe players / tribes
    ShooterGame/Saved/SavedArks/<Map>_WP/<Map>_WP_DD.MM.YYYY_HH.MM.SS.ark, *.bak, *.arkrbf ...  server's own
    ShooterGame/Saved/Config/WindowsServer/{GameUserSettings,Game,Engine}.ini
    <cluster dir>/<cluster id>/...  (-ClusterDirOverride)
  Archive (zip): manifest.json, SavedArks/<Map>/..., Config/WindowsServer/..., Cluster/..., Manager/...
  * Hot backup: RCON SaveWorld -> wait until <map>.ark advanced AND is stable for settle_s -> staged copy
    (re-copy if the source changed) -> sha256 + SQLite quick_check on the COPY -> zip to *.partial -> os.replace.
  * Restore: server stopped; protected 'pre-restore' backup first; zip-slip-safe extraction; sha256 verified;
    per-part directory swap with rollback; the server's own rolling snapshots are carried over.

Part 2: BackupService(manager, store) - jobs, per-server locking, listing with url-safe ids, interval backups
while running, on-stop backups (manager hook), retention after every backup, disk-space check, toasts.
"""
from __future__ import annotations

import datetime as _dt
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Optional

from . import opsutil as U
from .opsutil import msg

_log = logging.getLogger(__name__)

SQLITE_MAGIC = b"SQLite format 3\x00"
NAME_RE = re.compile(r"^ASA_(?P<map>[A-Za-z0-9_]+?)_(?P<ts>\d{8}-\d{6})_(?P<label>[a-z0-9-]+)\.zip$")
# files the server writes itself (rotating snapshots) - excluded by default, they bloat backups 20x
SERVER_OWN_BACKUPS = ["*_??.??.????_??.??.??.ark", "*.bak", "*.arkrbf", "*.profilebak", "*.tribebak",
                      "*.tmp"]
SAVE_PATTERNS = ["*.ark", "*.arkprofile", "*.arktribe", "*.arktributetribe",
                 "*.ark-wal", "*.ark-shm", "*.ark-journal"]
CONFIG_FILES = ["GameUserSettings.ini", "Game.ini", "Engine.ini"]
PROTECTED_LABELS = {"manual", "pre-restore", "pre-update"}

# ------------------------------------------------------------------------------------- messages
K_NO_SAVE = msg("backup.error.no_save", "No world save found yet - start the server once so it can create its world.",
                "Noch kein Spielstand gefunden - starte den Server einmal, damit er seine Welt anlegt.")
K_DISK = msg("backup.error.disk_space",
             "Not enough free disk space for the backup ({free_mb} MB free, {needed_mb} MB needed). "
             "Free up space or choose another backup folder.",
             "Nicht genug freier Speicherplatz für das Backup ({free_mb} MB frei, {needed_mb} MB nötig). "
             "Gib Speicher frei oder wähle einen anderen Backup-Ordner.")
K_CORRUPT = msg("backup.error.corrupt_save",
                "The world save looks damaged ({file}). The backup was not created so it cannot replace a good one.",
                "Der Spielstand scheint beschädigt ({file}). Das Backup wurde nicht erstellt, damit es kein gutes ersetzt.")
K_CHANGING = msg("backup.error.save_changing", "The save kept changing while it was copied. Try again in a minute.",
                 "Der Spielstand hat sich beim Kopieren ständig geändert. Versuche es in einer Minute erneut.")
K_ZIP = msg("backup.error.zip_failed", "The backup archive could not be verified ({file}).",
            "Das Backup-Archiv konnte nicht geprüft werden ({file}).")
K_RUNNING = msg("backup.error.server_running", "The server is running. Stop it first - or let the manager stop it for you.",
                "Der Server läuft. Stoppe ihn zuerst - oder lass den Manager das für dich machen.")
K_STOP_FAILED = msg("backup.error.stop_failed", "The server could not be stopped, so nothing was restored.",
                    "Der Server konnte nicht gestoppt werden, deshalb wurde nichts wiederhergestellt.")
K_WRONG_MAP = msg("backup.error.wrong_map", "This backup is for map {backup_map}, but the server uses {map}.",
                  "Dieses Backup ist für die Karte {backup_map}, der Server nutzt aber {map}.")
K_UNSAFE = msg("backup.error.unsafe_archive", "The backup archive contains an unsafe file path and was rejected.",
               "Das Backup-Archiv enthält einen unsicheren Dateipfad und wurde abgelehnt.")
K_CHECKSUM = msg("backup.error.checksum", "The backup file is damaged (checksum mismatch in {file}). Nothing was changed.",
                 "Die Backup-Datei ist beschädigt (Prüfsumme falsch bei {file}). Es wurde nichts verändert.")
K_BAD_ARCHIVE = msg("backup.error.bad_archive", "This file is not a valid backup of this manager.",
                    "Diese Datei ist kein gültiges Backup dieses Managers.")
K_FAILED = msg("backup.error.failed", "The backup failed: {error}", "Das Backup ist fehlgeschlagen: {error}")
K_RESTORE_FAILED = msg("backup.error.restore_failed", "Restore failed - your previous world was put back. ({error})",
                       "Wiederherstellen fehlgeschlagen - deine vorherige Welt wurde zurückgelegt. ({error})")
K_NOT_FOUND = msg("backup.error.not_found", "This backup no longer exists.", "Dieses Backup existiert nicht mehr.")
K_BUSY = msg("backup.error.busy", "A backup or restore is already running for this server.",
             "Für diesen Server läuft bereits ein Backup oder eine Wiederherstellung.")
K_UNKNOWN_SERVER = msg("backup.error.unknown_server", "Unknown server.", "Unbekannter Server.")

S_SAVING = msg("backup.step.saving", "Saving the world…", "Welt wird gespeichert…")
S_COPYING = msg("backup.step.copying", "Copying save files…", "Spielstand wird kopiert…")
S_VERIFYING = msg("backup.step.verifying", "Checking the copy…", "Kopie wird geprüft…")
S_ZIPPING = msg("backup.step.zipping", "Packing the backup…", "Backup wird gepackt…")
S_RETENTION = msg("backup.step.retention", "Removing old automatic backups…", "Alte automatische Backups werden aufgeräumt…")
S_STOPPING = msg("backup.step.stopping", "Stopping the server…", "Server wird gestoppt…")
S_PRE_RESTORE = msg("backup.step.pre_restore", "Securing the current world first…", "Aktuelle Welt wird vorher gesichert…")
S_EXTRACT = msg("backup.step.extracting", "Unpacking and checking the backup…", "Backup wird entpackt und geprüft…")
S_SWAP = msg("backup.step.swapping", "Putting the backup in place…", "Backup wird eingespielt…")
S_STARTING = msg("backup.step.starting", "Starting the server again…", "Server wird wieder gestartet…")
S_DONE = msg("backup.step.done", "Done", "Fertig")

T_DONE = msg("toast.backup.done", "Backup created ({size_mb} MB).", "Backup erstellt ({size_mb} MB).")
T_FAILED = msg("toast.backup.failed", "Backup failed: {error}", "Backup fehlgeschlagen: {error}")
T_UNCONFIRMED = msg("toast.backup.unconfirmed",
                    "Backup created, but the server did not confirm the save - it contains the last saved state.",
                    "Backup erstellt, aber der Server hat das Speichern nicht bestätigt - es enthält den zuletzt gespeicherten Stand.")
T_RESTORED = msg("toast.backup.restored", "Backup restored. Your previous world was saved as a protected backup.",
                 "Backup wiederhergestellt. Deine vorherige Welt wurde als geschütztes Backup gesichert.")
T_RESTORE_FAILED = msg("toast.backup.restore_failed", "Restore failed - nothing was lost: {error}",
                       "Wiederherstellen fehlgeschlagen - nichts ging verloren: {error}")
T_DELETED = msg("toast.backup.deleted", "Backup deleted.", "Backup gelöscht.")
T_LOW_DISK = msg("toast.backup.low_disk", "Low disk space on the backup drive: {free_gb} GB free.",
                 "Wenig Speicherplatz auf dem Backup-Laufwerk: {free_gb} GB frei.")

for _lab, _en, _de in (("auto", "Automatic", "Automatisch"), ("manual", "Manual", "Manuell"),
                       ("pre-update", "Before update", "Vor Update"), ("pre-restore", "Before restore", "Vor Wiederherstellung"),
                       ("on-stop", "On stop", "Beim Stoppen"), ("scheduled", "Scheduled", "Geplant")):
    msg(f"backup.label.{_lab}", _en, _de)


class BackupError(RuntimeError):
    def __init__(self, message: str = "", key: Optional[str] = None, **params):
        super().__init__(message)
        self.key = key
        self.params = params


@dataclass
class BackupConfig:
    server_root: Path                      # .../server  (contains ShooterGame/)
    map_id: str                            # e.g. "TheIsland_WP"
    backup_dir: Path
    cluster_dir: Optional[Path] = None     # value of -ClusterDirOverride (/<clusterid>), None = not clustered
    manager_files: list = field(default_factory=list)   # e.g. [ROOT/'data'/'config.json']
    include_server_backups: bool = False
    compresslevel: int = 6
    settle_s: float = 5.0
    save_timeout_s: float = 120.0
    min_free_bytes: int = 2 * 1024 ** 3    # keep 2 GiB free after the backup
    keep_last: int = 24
    keep_daily: int = 7
    keep_weekly: int = 4
    max_total_bytes: int = 0               # 0 = unlimited
    save_dir_override: Optional[Path] = None    # AltSaveDirectoryName etc. (from Manager.paths)
    config_dir_override: Optional[Path] = None

    @property
    def saved(self) -> Path:
        return Path(self.server_root) / "ShooterGame" / "Saved"

    @property
    def save_dir(self) -> Path:
        return Path(self.save_dir_override) if self.save_dir_override else self.saved / "SavedArks" / self.map_id

    @property
    def config_dir(self) -> Path:
        return Path(self.config_dir_override) if self.config_dir_override else self.saved / "Config" / "WindowsServer"

    @property
    def archive_map(self) -> str:
        return map_token(self.map_id)


def map_token(map_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", map_id or "") or "Map"


class RealClock:
    def time(self) -> float:
        return time.time()

    def sleep(self, s: float) -> None:
        time.sleep(s)

    def now(self) -> _dt.datetime:
        return _dt.datetime.now()


# --------------------------------------------------------------------------- helpers
def sha256_file(p: Path, bufsize: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(bufsize), b""):
            h.update(chunk)
    return h.hexdigest()


def _match(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(name.lower(), pat.lower()) for pat in patterns)


def _stat_sig(p: Path):
    st = p.stat()
    return (st.st_size, st.st_mtime_ns)


def collect_sources(cfg: BackupConfig) -> list:
    """Return [(source Path, archive name)]."""
    out = []
    if cfg.save_dir.is_dir():
        for p in sorted(cfg.save_dir.iterdir()):
            if not p.is_file():
                continue
            if not cfg.include_server_backups and _match(p.name, SERVER_OWN_BACKUPS):
                continue
            if _match(p.name, SAVE_PATTERNS) or cfg.include_server_backups:
                out.append((p, f"SavedArks/{cfg.map_id}/{p.name}"))
    for n in CONFIG_FILES:
        p = cfg.config_dir / n
        if p.is_file():
            out.append((p, f"Config/WindowsServer/{n}"))
    if cfg.cluster_dir and Path(cfg.cluster_dir).is_dir():
        base = Path(cfg.cluster_dir)
        for p in sorted(base.rglob("*")):
            if p.is_file() and not p.is_symlink():
                out.append((p, "Cluster/" + p.relative_to(base).as_posix()))
    for mf in cfg.manager_files:
        mf = Path(mf)
        if mf.is_file():
            out.append((mf, f"Manager/{mf.name}"))
    return out


def check_disk_space(target_dir: Path, needed: int, reserve: int, disk_usage=shutil.disk_usage) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    free = disk_usage(str(target_dir)).free
    if free - needed < reserve:
        raise BackupError(f"Nicht genug Speicherplatz / not enough disk space: free={free >> 20} MiB, "
                          f"needed={needed >> 20} MiB + reserve {reserve >> 20} MiB", K_DISK,
                          free_mb=free >> 20, needed_mb=(needed + reserve) >> 20)


def verify_ark_copy(p: Path) -> str:
    """'sqlite-ok' | 'not-sqlite' (ASE-style or unknown format, cannot check) ; raises on corruption."""
    with open(p, "rb") as f:
        head = f.read(16)
    if head != SQLITE_MAGIC:
        return "not-sqlite"
    con = sqlite3.connect(p.absolute().as_uri() + "?mode=ro", uri=True)
    try:
        row = con.execute("PRAGMA quick_check").fetchone()
    except sqlite3.DatabaseError as e:
        raise BackupError(f"SQLite quick_check failed for {p.name}: {e}", K_CORRUPT, file=p.name) from e
    finally:
        con.close()
    if not row or row[0] != "ok":
        raise BackupError(f"SQLite quick_check failed for {p.name}: {row}", K_CORRUPT, file=p.name)
    return "sqlite-ok"


# --------------------------------------------------------------------------- hot save
def save_world_and_wait(cfg: BackupConfig, rcon: Optional[Callable[[str], str]], clock=None) -> dict:
    """Send SaveWorld and wait until <map>.ark was rewritten and is stable.

    rcon(cmd) -> response text (raise on error). Returns info dict; never raises for timeouts
    (backup then proceeds with the last stable file and flags 'save_confirmed': False)."""
    clock = clock or RealClock()
    ark = cfg.save_dir / f"{cfg.map_id}.ark"
    info = {"save_sent": False, "save_confirmed": False, "response": None}
    before = ark.stat().st_mtime_ns if ark.exists() else None
    if rcon is not None:
        try:
            info["response"] = str(rcon("SaveWorld"))[:200]
            info["save_sent"] = True
        except Exception as e:                       # server down / RCON off -> cold copy
            info["error"] = str(e)[:200]
    deadline = clock.time() + cfg.save_timeout_s
    last_sig, stable_since = None, None
    while clock.time() < deadline:
        if ark.exists():
            sig = _stat_sig(ark)
            advanced = (before is None) or sig[1] != before or not info["save_sent"]
            if sig != last_sig:
                last_sig, stable_since = sig, clock.time()
            elif advanced and clock.time() - stable_since >= cfg.settle_s:
                info["save_confirmed"] = info["save_sent"] and sig[1] != before
                return info
        clock.sleep(0.5)
    info["timeout"] = True
    return info


# --------------------------------------------------------------------------- create
def backup_name(map_id: str, when: _dt.datetime, label: str) -> str:
    label = re.sub(r"[^a-z0-9-]", "-", label.lower()) or "auto"
    return f"ASA_{map_token(map_id)}_{when:%Y%m%d-%H%M%S}_{label}.zip"


def create_backup(cfg: BackupConfig, rcon=None, label: str = "auto", clock=None,
                  disk_usage=shutil.disk_usage, extra_manifest: Optional[dict] = None,
                  extra_blobs: Optional[dict] = None,
                  progress: Optional[Callable[[str, Optional[float]], None]] = None) -> Path:
    """extra_blobs: {archive name: bytes} written into the archive (e.g. Manager/server.json).
    progress(step_key, percent|None) is called between phases (never raises into the backup)."""
    clock = clock or RealClock()

    def prog(step, pct=None):
        if progress:
            try:
                progress(step, pct)
            except Exception:  # noqa: BLE001
                pass

    if rcon is not None:
        prog(S_SAVING, 2)
        save_info = save_world_and_wait(cfg, rcon, clock)
    else:
        save_info = {"save_sent": False}
    sources = collect_sources(cfg)
    if not any(a.startswith("SavedArks/") and a.endswith(".ark") for _, a in sources):
        raise BackupError(f"Kein Spielstand gefunden / no save found in {cfg.save_dir}", K_NO_SAVE)
    raw = sum(p.stat().st_size for p, _ in sources)
    bdir = Path(cfg.backup_dir)
    check_disk_space(bdir, needed=raw * 2, reserve=cfg.min_free_bytes, disk_usage=disk_usage)

    now = clock.now()
    final = bdir / backup_name(cfg.map_id, now, label)
    n = 1
    while final.exists():                                  # two backups in the same second
        n += 1
        final = bdir / backup_name(cfg.map_id, now + _dt.timedelta(seconds=n - 1), label)
    staging = bdir / (".staging-" + final.stem)
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    files_meta = []
    done_bytes = 0
    try:
        prog(S_COPYING, 10)
        for src, arc in sources:
            dst = staging / PurePosixPath(arc)
            dst.parent.mkdir(parents=True, exist_ok=True)
            for _attempt in range(3):                 # re-copy if the server wrote during the copy
                sig = _stat_sig(src)
                shutil.copy2(src, dst)
                if _stat_sig(src) == sig:
                    break
                clock.sleep(cfg.settle_s)
            else:
                raise BackupError(f"{src.name} changed during copy 3x - server saving constantly?", K_CHANGING)
            meta = {"path": arc, "size": dst.stat().st_size, "sha256": sha256_file(dst)}
            if arc.endswith(".ark"):
                prog(S_VERIFYING, None)
                meta["check"] = verify_ark_copy(dst)
            files_meta.append(meta)
            done_bytes += meta["size"]
            prog(S_COPYING, 10 + 60 * done_bytes / max(raw, 1))
        for arc, blob in (extra_blobs or {}).items():
            _safe_member(arc)
            dst = staging / PurePosixPath(arc)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob if isinstance(blob, bytes) else str(blob).encode("utf-8"))
            files_meta.append({"path": arc, "size": dst.stat().st_size, "sha256": sha256_file(dst)})
        manifest = {"format": 1, "created": now.isoformat(timespec="seconds"), "label": label,
                    "map": cfg.map_id, "files": files_meta, "save": save_info,
                    **(extra_manifest or {})}
        prog(S_ZIPPING, 75)
        part = final.with_name(final.name + ".partial")
        with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=cfg.compresslevel, allowZip64=True) as z:
            z.writestr("manifest.json", json.dumps(manifest, indent=1))
            for m in files_meta:
                z.write(staging / PurePosixPath(m["path"]), m["path"])
        with zipfile.ZipFile(part) as z:              # cheap integrity test of the written archive
            bad = z.testzip()
            if bad:
                raise BackupError(f"zip CRC error in {bad}", K_ZIP, file=bad)
        os.replace(part, final)
        prog(S_DONE, 95)
        return final
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        p = final.with_name(final.name + ".partial")
        if p.exists():
            p.unlink()


# --------------------------------------------------------------------------- list / retention
@dataclass
class BackupInfo:
    path: Path
    map_id: str
    when: _dt.datetime
    label: str
    size: int

    @property
    def protected(self) -> bool:
        return self.label in PROTECTED_LABELS


def list_backups(backup_dir: Path, map_id: Optional[str] = None) -> list:
    out = []
    d = Path(backup_dir)
    if not d.is_dir():
        return out
    tok = map_token(map_id) if map_id else None
    for p in d.iterdir():
        m = NAME_RE.match(p.name)
        if not m or (tok and m["map"] != tok):
            continue
        try:
            when = _dt.datetime.strptime(m["ts"], "%Y%m%d-%H%M%S")
            size = p.stat().st_size
        except (ValueError, OSError):
            continue
        out.append(BackupInfo(p, m["map"], when, m["label"], size))
    out.sort(key=lambda b: b.when, reverse=True)
    return out


def plan_retention(backups: list, keep_last: int, keep_daily: int, keep_weekly: int,
                   max_total_bytes: int = 0) -> tuple:
    """GFS-style: newest `keep_last`, plus newest per day for the newest `keep_daily` days,
    plus newest per ISO week for `keep_weekly` weeks. Protected labels are never deleted.
    Then, if max_total_bytes is set, delete oldest unprotected until under the cap
    (the newest backup is always kept). Returns (keep, delete) lists, newest first."""
    bs = sorted(backups, key=lambda b: b.when, reverse=True)
    keep = set()
    for b in bs[:max(keep_last, 0)]:
        keep.add(b.path)
    days, weeks = [], []
    for b in bs:
        d = b.when.date()
        if d not in days and len(days) < keep_daily:
            days.append(d)
            keep.add(b.path)
        w = b.when.isocalendar()[:2]
        if w not in weeks and len(weeks) < keep_weekly:
            weeks.append(w)
            keep.add(b.path)
    for b in bs:
        if b.protected:
            keep.add(b.path)
    if bs:
        keep.add(bs[0].path)
    if max_total_bytes:
        total = sum(b.size for b in bs if b.path in keep)
        for b in reversed(bs):                      # oldest first
            if total <= max_total_bytes:
                break
            if b.path in keep and not b.protected and b is not bs[0]:
                keep.discard(b.path)
                total -= b.size
    return [b for b in bs if b.path in keep], [b for b in bs if b.path not in keep]


def apply_retention(cfg: BackupConfig) -> list:
    keep, delete = plan_retention(list_backups(cfg.backup_dir, cfg.map_id), cfg.keep_last,
                                  cfg.keep_daily, cfg.keep_weekly, cfg.max_total_bytes)
    removed = []
    for b in delete:
        try:
            b.path.unlink()
            removed.append(b)
        except OSError:
            pass
    return removed


# --------------------------------------------------------------------------- restore
def _safe_member(name: str) -> PurePosixPath:
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or ":" in name or name.startswith(("/", "\\")) or "\\" in name:
        raise BackupError(f"unsicherer Pfad im Archiv / unsafe path in archive: {name!r}", K_UNSAFE)
    return p


def read_manifest(zip_path: Path) -> dict:
    try:
        with zipfile.ZipFile(zip_path) as z:
            data = json.loads(z.read("manifest.json"))
    except (KeyError, ValueError, zipfile.BadZipFile, OSError) as e:
        raise BackupError(f"not a backup archive: {e}", K_BAD_ARCHIVE) from e
    if not isinstance(data, dict):
        raise BackupError("manifest is not an object", K_BAD_ARCHIVE)
    files = data.get("files")
    if not isinstance(files, list) or not isinstance(data.get("save", {}), dict):
        raise BackupError("invalid manifest", K_BAD_ARCHIVE)
    seen = set()
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise BackupError("invalid file record", K_BAD_ARCHIVE)
        name = entry["path"]
        if (not name or str(_safe_member(name)) != name or name.casefold() in seen
                or not isinstance(entry.get("sha256"), str) or not entry["sha256"]):
            raise BackupError("invalid or duplicate file record", K_BAD_ARCHIVE)
        seen.add(name.casefold())
    return data


def restore_backup(cfg: BackupConfig, zip_path: Path, is_running: Callable[[], bool],
                   stop_server: Optional[Callable[[], None]] = None,
                   parts=("saves", "config", "cluster"), clock=None,
                   disk_usage=shutil.disk_usage,
                   progress: Optional[Callable[[str, Optional[float]], None]] = None) -> dict:
    """Stop -> pre-restore backup -> extract+verify -> swap dirs (rollback on error)."""
    clock = clock or RealClock()

    def prog(step, pct=None):
        if progress:
            try:
                progress(step, pct)
            except Exception:  # noqa: BLE001
                pass

    zip_path = Path(zip_path)
    if is_running():
        if stop_server is None:
            raise BackupError("Server laeuft - zuerst stoppen / stop the server first", K_RUNNING)
        stop_server()
        if is_running():
            raise BackupError("Server konnte nicht gestoppt werden / could not stop server", K_STOP_FAILED)
    manifest = read_manifest(zip_path)
    if manifest.get("map") != cfg.map_id:
        raise BackupError(f"Backup ist fuer Map {manifest.get('map')}, aktiv ist {cfg.map_id}", K_WRONG_MAP,
                          backup_map=manifest.get("map"), map=cfg.map_id)
    pre = None
    if any(a.startswith("SavedArks/") for _, a in collect_sources(cfg)):
        prog(S_PRE_RESTORE, 10)
        pre = create_backup(cfg, rcon=None, label="pre-restore", clock=clock, disk_usage=disk_usage)

    prefix = {"saves": f"SavedArks/{cfg.map_id}/", "config": "Config/WindowsServer/", "cluster": "Cluster/"}
    targets = {"saves": cfg.save_dir, "config": cfg.config_dir,
               "cluster": Path(cfg.cluster_dir) if cfg.cluster_dir else None}
    staging = Path(cfg.backup_dir) / (".restore-" + zip_path.stem)
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    hashes = {m["path"]: m["sha256"] for m in manifest.get("files", []) if isinstance(m, dict) and "path" in m}
    swapped = []
    installed = []
    stamp = uuid.uuid4().hex

    def install(src, tgt):
        old = tgt.with_name(tgt.name + f".restore-old-{stamp}") if tgt.exists() else None
        tgt.parent.mkdir(parents=True, exist_ok=True)
        if old is not None:
            os.replace(tgt, old)
        swapped.append((tgt, old))
        shutil.move(str(src), str(tgt))
        return old

    try:
        prog(S_EXTRACT, 40)
        with zipfile.ZipFile(zip_path) as z:
            for info in z.infolist():
                rel = _safe_member(info.filename)
                if info.is_dir() or info.filename == "manifest.json":
                    continue
                want = hashes.pop(info.filename, None)
                if not want:
                    raise BackupError("unlisted or duplicate file", K_BAD_ARCHIVE)
                dst = staging / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(dst, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                if sha256_file(dst) != want:
                    raise BackupError(f"Pruefsumme falsch / checksum mismatch: {info.filename}", K_CHECKSUM,
                                      file=info.filename)
        if hashes:
            raise BackupError("missing archive files", K_BAD_ARCHIVE)
        if "saves" in parts and not any(
                m["path"].startswith(prefix["saves"]) and m["path"].endswith(".ark")
                for m in manifest["files"]):
            raise BackupError("missing world", K_BAD_ARCHIVE)
        if is_running():
            raise BackupError("server running", K_RUNNING)
        prog(S_SWAP, 75)
        for part in parts:
            tgt = targets.get(part)
            src = staging / PurePosixPath(prefix[part])
            if tgt is None or not src.is_dir():
                continue
            installed.append(part)
            if part == "config":
                for f in src.iterdir():
                    if not f.is_file() or (tgt / f.name).is_dir():
                        raise BackupError("invalid config file", K_BAD_ARCHIVE)
                    install(f, tgt / f.name)
                continue
            old = install(src, tgt)
            if part == "saves" and old is not None:
                for f in old.iterdir():
                    if f.is_file() and _match(f.name, SERVER_OWN_BACKUPS) and not (tgt / f.name).exists():
                        shutil.copy2(f, tgt / f.name)
        if not installed:
            raise BackupError("no selected files", K_BAD_ARCHIVE)
    except Exception:
        for tgt, old in reversed(swapped):           # rollback
            if tgt.is_dir():
                shutil.rmtree(tgt)
            else:
                tgt.unlink(missing_ok=True)
            if old is not None:
                os.replace(old, tgt)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    for _tgt, old in swapped:                        # success: current state lives in `pre`
        if old is not None:
            if old.is_dir():
                shutil.rmtree(old, ignore_errors=True)
            else:
                U.safe(old.unlink)
    return {"restored": str(zip_path), "pre_restore_backup": str(pre) if pre else None,
            "parts": installed}


# =========================================================================== service
BID_RE = re.compile(r"^(?P<sid>[A-Za-z0-9_-]{1,64})~(?P<stem>ASA_[A-Za-z0-9_]+_\d{8}-\d{6}_[a-z0-9-]+)$")
RESTART_LIKE = ("restart", "update", "autopilot", "restore", "watchdog", "mods")


def make_bid(sid: str, path: Path) -> str:
    return f"{sid}~{Path(path).stem}"


class BackupService:
    """Backups wired to Manager / ConfigStore / JobRegistry / EventBus.

    Public (used by api_ops, scheduler, doctor and the manager):
      list(sid) ; create(sid, label, note, reason) -> Job ; create_sync(sid, label) -> dict (manager: pre-update)
      restore(bid, stop, countdown_min, parts, start_after) -> Job ; delete(bid) ; resolve(bid) -> (sid, Path)
      busy(sid) ; next_auto(sid) ; tick()
    """

    TICK_S = 30.0

    def __init__(self, manager, store, data_dir: Optional[Path] = None, jobs=None, bus=None, clock=None,
                 disk_usage=shutil.disk_usage, min_free_bytes: int = 2 * 1024 ** 3, settle_s: float = 5.0,
                 save_timeout_s: float = 120.0, stop_wait_s: float = 600.0):
        from .events import BUS
        from .jobs import JOBS
        self.manager = manager
        self.store = store
        self.data_dir = Path(data_dir) if data_dir else U.data_dir_of(store)
        self.jobs = jobs or JOBS
        self.bus = bus or BUS
        self.clock = clock or RealClock()
        self.disk_usage = disk_usage
        self.min_free_bytes = min_free_bytes
        self.settle_s = settle_s
        self.save_timeout_s = save_timeout_s
        self.stop_wait_s = stop_wait_s
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.RLock()
        self._active: dict[str, object] = {}          # sid -> Job
        self._last_auto: dict[str, float] = {}
        self._manifest_cache: dict[tuple, dict] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        U.manager_on(self.manager, "stopped", self._on_stopped)
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="ops-backups", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    shutdown = stop

    def _loop(self) -> None:
        while not self._stop.wait(self.TICK_S):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                _log.exception("backup tick failed")

    # ------------------------------------------------------------------ config
    def _server(self, sid: str) -> dict:
        try:
            return self.store.server(sid)
        except KeyError:
            raise U.OpsError(404, "unknown_server", K_UNKNOWN_SERVER, sid=sid) from None

    def backup_dir(self, sid: str) -> Path:
        srv = self._server(sid)
        d = ((srv.get("backup") or {}).get("dir") or "").strip()
        if d:
            return Path(d)
        root = (U.safe(self.store.app, default={}) or {}).get("backup_root", "").strip()
        if root:
            return Path(root) / sid
        return self.data_dir / "backups" / sid

    def _cluster_dir(self, srv: dict) -> Optional[Path]:
        if not srv.get("cluster_id") or not (srv.get("backup") or {}).get("include_cluster", True):
            return None
        try:
            cl = self.store.cluster(srv["cluster_id"])
        except KeyError:
            return None
        base = (cl.get("dir") or "").strip()
        if not base:
            return None
        cid = str(cl.get("cluster_id") or "").strip()
        if not cid or Path(cid).name != cid or cid in (".", "..") or ":" in cid or "/" in cid or "\\" in cid:
            return None
        # The parent can contain unrelated clusters even before our first save.
        return Path(base) / cid

    def config_for(self, sid: str) -> BackupConfig:
        srv = self._server(sid)
        b = srv.get("backup") or {}
        paths = U.server_paths(self.manager, self.store, sid)
        root = paths.root or Path(".")
        return BackupConfig(server_root=root, map_id=U.effective_map(srv), backup_dir=self.backup_dir(sid),
                            cluster_dir=self._cluster_dir(srv), settle_s=self.settle_s,
                            save_timeout_s=self.save_timeout_s, min_free_bytes=self.min_free_bytes,
                            keep_last=int(b.get("keep_last", 24) or 0), keep_daily=int(b.get("keep_daily", 7) or 0),
                            keep_weekly=int(b.get("keep_weekly", 4) or 0),
                            max_total_bytes=int(float(b.get("max_total_gb", 0) or 0) * 1024 ** 3),
                            save_dir_override=paths.save_dir, config_dir_override=paths.config_dir)

    def _snapshot_blob(self, sid: str) -> bytes:
        """Manager config of this server (launch parameters, mods, ports) - secrets removed."""
        srv = self._server(sid)
        snap = {"server": dict(srv)}
        snap["server"].pop("server_password", None)
        try:
            inst = dict(self.store.install(srv["install_id"]))
            inst.pop("admin_password", None)
            snap["install"] = inst
        except KeyError:
            pass
        if srv.get("cluster_id"):
            snap["cluster"] = U.safe(self.store.cluster, srv["cluster_id"])
        try:
            from . import __version__
            snap["manager_version"] = __version__
        except Exception:  # noqa: BLE001
            pass
        return json.dumps(snap, indent=1, ensure_ascii=False).encode("utf-8")

    def _lock_for(self, sid: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(sid, threading.Lock())

    def busy(self, sid: str) -> bool:
        with self._guard:
            j = self._active.get(sid)
        return bool(j is not None and getattr(j, "finished", None) is None)

    # ------------------------------------------------------------------ ids
    def resolve(self, bid: str) -> tuple[str, Path]:
        m = BID_RE.match(bid or "")
        if not m:
            raise U.OpsError(404, "backup_not_found", K_NOT_FOUND)
        sid = m["sid"]
        self._server(sid)
        p = self.backup_dir(sid) / (m["stem"] + ".zip")
        if not p.is_file():
            raise U.OpsError(404, "backup_not_found", K_NOT_FOUND)
        return sid, p

    # ------------------------------------------------------------------ list
    def _manifest_brief(self, p: Path) -> dict:
        try:
            st = p.stat()
        except OSError:
            return {}
        key = (str(p), st.st_mtime_ns, st.st_size)
        with self._guard:
            hit = self._manifest_cache.get(key)
        if hit is not None:
            return hit
        brief = {}
        try:
            m = read_manifest(p)
            save = m.get("save") or {}
            brief = {"save_confirmed": bool(save.get("save_confirmed")), "hot": bool(save.get("save_sent")),
                     "note": str(m.get("note") or "")[:200], "reason": m.get("reason"),
                     "has_cluster": any(str(f.get("path", "")).startswith("Cluster/") for f in m.get("files", [])),
                     "files": len(m.get("files", []))}
        except BackupError:
            brief = {"invalid": True}
        with self._guard:
            if len(self._manifest_cache) > 2000:
                self._manifest_cache.clear()
            self._manifest_cache[key] = brief
        return brief

    def list(self, sid: str) -> dict:
        srv = self._server(sid)
        d = self.backup_dir(sid)
        items = []
        for b in list_backups(d, U.effective_map(srv)):
            items.append({"id": make_bid(sid, b.path), "server_id": sid, "file": b.path.name, "size": b.size,
                          "label": b.label, "label_key": f"backup.label.{b.label}", "map": b.map_id,
                          "protected": b.protected, "created": b.when.isoformat(timespec="seconds"),
                          "created_ts": b.when.timestamp(), **self._manifest_brief(b.path)})
        free = total = None
        try:
            du = self.disk_usage(str(d if d.exists() else _existing_parent(d)))
            free, total = du.free, du.total
        except OSError:
            pass
        with self._guard:
            active = self._active.get(sid)
        return {"backups": items, "dir": str(d), "free_bytes": free, "total_bytes": total,
                "total_size": sum(i["size"] for i in items), "next_auto": self.next_auto(sid),
                "settings": srv.get("backup") or {},
                "active_job": U.job_dict(active) if active is not None and getattr(active, "finished", 1) is None else None}

    def next_auto(self, sid: str) -> Optional[float]:
        try:
            srv = self.store.server(sid)
        except KeyError:
            return None
        every = int((srv.get("backup") or {}).get("every_min") or 0)
        if every <= 0 or not U.is_running(self.manager, sid):
            return None
        last = self._last_auto.get(sid) or self._newest_ts(sid) or self.clock.time()
        return last + every * 60

    def _newest_ts(self, sid: str) -> Optional[float]:
        try:
            srv = self.store.server(sid)
            bs = list_backups(self.backup_dir(sid), U.effective_map(srv))
        except (KeyError, U.OpsError, OSError):
            return None
        return bs[0].when.timestamp() if bs else None

    # ------------------------------------------------------------------ create
    def create(self, sid: str, label: str = "manual", note: str = "", reason: str = "user", hot: Optional[bool] = None):
        self._server(sid)
        label = re.sub(r"[^a-z0-9-]", "-", (label or "manual").lower())[:20] or "manual"
        with self._guard:
            cur = self._active.get(sid)
            if cur is not None and getattr(cur, "finished", None) is None:
                if getattr(cur, "kind", "") == "backup":
                    return cur                         # already running: hand out the same job
                raise U.OpsError(409, "backup_busy", K_BUSY)
            job = self.jobs.create("backup", server_id=sid)
            self._active[sid] = job

        def run(job):
            res = self._do_backup(sid, label, note=note, reason=reason, hot=hot, job=job)
            return res
        return self.jobs.run(job, run)

    def create_sync(self, sid: str, label: str = "pre-update", note: str = "", reason: str = "manager",
                    hot: Optional[bool] = None) -> dict:
        """Blocking backup for other flows (manager autopilot 'before_update'). Raises BackupError."""
        return self._do_backup(sid, label, note=note, reason=reason, hot=hot, job=None)

    def _do_backup(self, sid: str, label: str, note: str = "", reason: str = "user", hot=None, job=None) -> dict:
        from .jobs import JobFailed
        lock = self._lock_for(sid)
        if not lock.acquire(timeout=self.stop_wait_s):
            raise JobFailed(text_en(K_BUSY), K_BUSY)
        try:
            cfg = self.config_for(sid)
            srv = self._server(sid)
            running = U.is_running(self.manager, sid)
            use_hot = running if hot is None else (hot and running)
            rcon = (lambda c: self.manager.rcon(sid, c, timeout=cfg.save_timeout_s)) if use_hot else None

            def progress(step, pct):
                if job is not None:
                    job.update(progress=pct, step=step, message=U.text(step))
            extra = {"server_id": sid, "server_name": srv.get("name", ""), "reason": reason,
                     "note": (note or "")[:200], "hot": bool(use_hot)}
            try:
                path = create_backup(cfg, rcon=rcon, label=label, clock=self.clock, disk_usage=self.disk_usage,
                                     extra_manifest=extra, extra_blobs={"Manager/server.json": self._snapshot_blob(sid)},
                                     progress=progress)
            except BackupError as e:
                key = e.key or K_FAILED
                params = dict(e.params)
                params.setdefault("error", str(e))
                self._toast("error", T_FAILED, sid, error=U.text(key, "en", **params))
                raise JobFailed(U.text(key, "en", **params), key, **params) from e
            except (OSError, sqlite3.Error) as e:
                self._toast("error", T_FAILED, sid, error=str(e))
                raise JobFailed(U.text(K_FAILED, "en", error=str(e)), K_FAILED, error=str(e)) from e
            if job is not None:
                job.update(progress=96, step=S_RETENTION, message=U.text(S_RETENTION))
            deleted = []
            try:
                deleted = [b.path.name for b in apply_retention(cfg)]
            except OSError:
                _log.exception("retention failed for %s", sid)
            self._last_auto[sid] = self.clock.time()
            size = path.stat().st_size
            confirmed = True
            try:
                confirmed = bool(read_manifest(path).get("save", {}).get("save_confirmed")) or not use_hot
            except BackupError:
                pass
            self._toast("success", T_DONE, sid, size_mb=round(size / 1024 ** 2, 1))
            if use_hot and not confirmed:
                self._toast("warn", T_UNCONFIRMED, sid)
            self._check_low_disk(cfg.backup_dir, sid)
            return {"id": make_bid(sid, path), "file": path.name, "size": size, "label": label,
                    "save_confirmed": confirmed, "hot": bool(use_hot), "deleted": deleted}
        finally:
            lock.release()

    def _check_low_disk(self, d: Path, sid: str) -> None:
        try:
            free = self.disk_usage(str(d)).free
        except OSError:
            return
        if free < 5 * 1024 ** 3:
            self._toast("warn", T_LOW_DISK, sid, free_gb=round(free / 1024 ** 3, 1))

    # ------------------------------------------------------------------ restore
    def restore(self, bid: str, stop: bool = False, countdown_min: int = 0, parts: Optional[list] = None,
                start_after: Optional[bool] = None):
        sid, path = self.resolve(bid)
        srv = self._server(sid)
        man = read_manifest_safe(path)
        if man is None:
            raise U.OpsError(400, "bad_archive", K_BAD_ARCHIVE)
        if man.get("map") != U.effective_map(srv):
            raise U.OpsError(409, "wrong_map", K_WRONG_MAP, backup_map=man.get("map"), map=U.effective_map(srv))
        if U.is_running(self.manager, sid) and not stop:
            raise U.OpsError(409, "server_running", K_RUNNING, sid=sid)
        allowed = {"saves", "config", "cluster"}
        if parts is None:
            parts = ["saves", "config"]
        if not parts or not isinstance(parts, (list, tuple)) or any(
                not isinstance(p, str) or p not in allowed for p in parts):
            raise U.OpsError(400, "invalid_parts", K_BAD_ARCHIVE)
        parts = list(dict.fromkeys(parts))
        with self._guard:
            cur = self._active.get(sid)
            if cur is not None and getattr(cur, "finished", None) is None:
                raise U.OpsError(409, "backup_busy", K_BUSY)
            job = self.jobs.create("restore", server_id=sid)
            self._active[sid] = job
        countdown_min = max(0, min(60, int(countdown_min or 0)))

        def run(job):
            from .jobs import JobFailed
            was_running = U.is_running(self.manager, sid)
            stopped_by_us = False
            if was_running and not stop:
                raise JobFailed(U.text(K_RUNNING), K_RUNNING)
            if was_running:
                job.update(progress=2, step=S_STOPPING, message=U.text(S_STOPPING))
                sj = U.call_compat(self.manager.stop, sid, countdown_min=countdown_min, reason="restore", backup=False)
                U.wait_job(sj, countdown_min * 60 + self.stop_wait_s)
                if U.is_running(self.manager, sid):
                    raise JobFailed(U.text(K_STOP_FAILED), K_STOP_FAILED)
                stopped_by_us = True
            restart = was_running if start_after is None else bool(start_after)
            lock = self._lock_for(sid)
            if not lock.acquire(timeout=self.stop_wait_s):
                raise JobFailed(U.text(K_BUSY), K_BUSY)
            try:
                cfg = self.config_for(sid)
                res = restore_backup(cfg, path, is_running=lambda: U.is_running(self.manager, sid), parts=tuple(parts),
                                     clock=self.clock, disk_usage=self.disk_usage,
                                     progress=lambda s, p: job.update(progress=p, step=s, message=U.text(s)))
            except BackupError as e:
                key = e.key or K_RESTORE_FAILED
                params = {**e.params, "error": U.text(key, "en", **e.params)}
                self._toast("error", T_RESTORE_FAILED, sid, error=params["error"])
                if stopped_by_us:
                    U.safe(U.call_compat, self.manager.start, sid, reason="restore_failed")
                raise JobFailed(params["error"], key, **params) from e
            except Exception as e:  # noqa: BLE001
                self._toast("error", T_RESTORE_FAILED, sid, error=str(e))
                if stopped_by_us:
                    U.safe(U.call_compat, self.manager.start, sid, reason="restore_failed")
                raise JobFailed(U.text(K_RESTORE_FAILED, error=str(e)), K_RESTORE_FAILED, error=str(e)) from e
            finally:
                lock.release()
            pre = res.get("pre_restore_backup")
            res["pre_restore_backup"] = make_bid(sid, Path(pre)) if pre else None
            res["restored"] = bid
            res["started"] = False
            if restart:
                job.update(progress=95, step=S_STARTING, message=U.text(S_STARTING))
                sj = U.safe(U.call_compat, self.manager.start, sid, reason="restore")
                res["started"] = sj is not None
                res["start_job"] = getattr(sj, "id", None)
            self._toast("success", T_RESTORED, sid)
            return res
        return self.jobs.run(job, run)

    # ------------------------------------------------------------------ delete
    def delete(self, bid: str) -> dict:
        sid, path = self.resolve(bid)
        with self._lock_for(sid):
            try:
                path.unlink()
            except OSError as e:
                raise U.OpsError(409, "delete_failed", K_FAILED, error=str(e)) from e
        self._toast("info", T_DELETED, sid)
        return {"deleted": bid}

    # ------------------------------------------------------------------ hooks / interval
    def _on_stopped(self, sid: str, info: dict) -> None:
        flag = info.get("backup")
        reason = str(info.get("reason") or "").lower()
        if flag is False or info.get("restarting") or info.get("backup_done"):
            return
        try:
            srv = self.store.server(sid)
        except KeyError:
            return
        if flag is None:
            if not (srv.get("backup") or {}).get("on_stop", True):
                return
            if any(x in reason for x in RESTART_LIKE) or reason in ("kill", "crash"):
                return
        try:
            self.create(sid, label="on-stop", reason="on_stop", hot=False)
        except U.OpsError:
            pass

    def tick(self) -> list:
        """Interval backups while running. Returns list of started job ids (tests)."""
        started = []
        now = self.clock.time()
        for srv in U.safe(self.store.servers, default=[]) or []:
            sid = srv.get("id")
            every = int((srv.get("backup") or {}).get("every_min") or 0)
            if every <= 0 or not U.is_running(self.manager, sid):
                continue
            if sid not in self._last_auto:
                self._last_auto[sid] = self._newest_ts(sid) or now
            if now - self._last_auto[sid] < every * 60:
                continue
            if self.busy(sid) or U.is_busy(self.manager, sid):
                continue
            self._last_auto[sid] = now                 # one attempt per interval, also if it fails
            try:
                started.append(self.create(sid, label="auto", reason="interval").id)
            except U.OpsError:
                pass
        return started

    def _toast(self, level: str, key: str, sid: Optional[str], **params) -> None:
        self.bus.publish("toast", {"level": level, "key": key, "text": U.text(key, "en", **params), "params": params}, sid)


def text_en(key: str, **params) -> str:
    return U.text(key, "en", **params)


def read_manifest_safe(p: Path) -> Optional[dict]:
    try:
        return read_manifest(p)
    except BackupError:
        return None


def _existing_parent(p: Path) -> Path:
    p = Path(p)
    while not p.exists() and p.parent != p:
        p = p.parent
    return p
