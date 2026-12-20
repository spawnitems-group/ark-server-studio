"""Manager: owns server runtimes, installs, clusters; per-server serialized actions; install/update flows;
patch-day autopilot with restart recovery; cluster orchestration (ENGINE-A, ARCHITECTURE.md §4).

Threads
  asm-monitor      0.5 s tick: process liveness (→ stopped/crashed), readiness (log marker or RCON), throttled
                   `runtime` publishing, config sync
  asm-hooks        dispatches Manager.on() hooks so slow listeners never block the monitor or a flow
  queue workers    one serial worker per server and per install (started on demand, exit when idle)

Auto-update *decisions* (when to run the autopilot) belong to the OPS scheduler; it calls update_check() and
autopilot_update(). Metrics events are published by the OPS watchdog; the manager mirrors them into the runtime
snapshot (and samples itself only when no watchdog service exists).

Every user-facing message has an i18n key (job.step.*, error.*, warn.*, toast.*) plus an English fallback text.
"""
from __future__ import annotations

import collections
import copy
import hashlib
import io
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.request
import zipfile
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable, Optional

from . import config_store as cs
from . import instance as inst_mod
from . import ports as ports_mod
from . import maintenance, services, sim_guard, winproc
from . import steam as steam_mod
from .events import BUS, log_event, toast
from .instance import (CmdlineError, ServerPaths, ServerRuntime, StopRefused, build_cmdline, effective_map,
                       quote_path, split_windows_cmdline)
from .jobs import JOBS, Job, JobCancelled, JobFailed
from .rcon import RconConnectionError, RconError

_log = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"
STEAMCMD_URLS = ("https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip",
                 "https://cdn.cloudflare.steamstatic.com/client/installer/steamcmd.zip")
COUNTDOWN_WARNINGS = (1800, 900, 600, 300, 180, 120, 60, 30, 10)
ONLINE_TIMEOUT_S = 25 * 60          # first boot with many mods can take long
TYPICAL_STARTUP_S = 240.0
MIN_FREE_GB_INSTALL = 20.0
MIN_FREE_GB_UPDATE = 6.0
TRANSFER_MAX_EXPIRY = 31536000
HOOK_EVENTS = ("started", "stopped", "crashed", "ready", "state", "updated", "update_failed", "update_available")

MSG = {
    "de": {"restart": "Server-Neustart in {t}.", "stop": "Der Server wird in {t} heruntergefahren.",
           "update": "Server-Update in {t} – danach sind wir gleich wieder da.",
           "now_restart": "Server startet jetzt neu – bis gleich!", "now_stop": "Server wird jetzt heruntergefahren.",
           "now_update": "Update startet jetzt – bis gleich!",
           "abort": "Abgebrochen – der Server läuft normal weiter.",
           "min": "{n} Minuten", "min1": "1 Minute", "sec": "{n} Sekunden", "logout": " Bitte sicher ausloggen!"},
    "en": {"restart": "Server restart in {t}.", "stop": "Server shutting down in {t}.",
           "update": "Server update in {t} – we'll be back shortly.",
           "now_restart": "Server is restarting now – see you soon!", "now_stop": "Server is shutting down now.",
           "now_update": "Update is starting now – see you soon!",
           "abort": "Cancelled – the server keeps running.",
           "min": "{n} minutes", "min1": "1 minute", "sec": "{n} seconds", "logout": " Please log out safely!"},
}


def countdown_text(remaining_s: int, action: str, lang: str = "de") -> str:
    if lang == "both":
        return " / ".join(countdown_text(remaining_s, action, x) for x in ("de", "en"))
    m = MSG.get(lang) or MSG["en"]
    if remaining_s <= 0:
        return m.get("now_" + action, m["now_restart"])
    if remaining_s >= 60:
        n = int(round(remaining_s / 60))
        t = m["min1"] if n == 1 else m["min"].format(n=n)
    else:
        t = m["sec"].format(n=int(remaining_s))
    out = m.get(action, m["restart"]).format(t=t)
    if remaining_s <= 60:
        out += m["logout"]
    return out


def abort_text(lang: str = "de") -> str:
    if lang == "both":
        return " / ".join(abort_text(x) for x in ("de", "en"))
    return (MSG.get(lang) or MSG["en"])["abort"]


class ManagerError(Exception):
    """Expected, user-explainable error for API callers (→ ApiError)."""

    def __init__(self, status: int, code: str, key: Optional[str] = None, message: str = "", **params):
        super().__init__(message or code)
        self.status, self.code, self.key, self.params = status, code, key or f"error.{code}", params
        self.message = message or code


# ============================================================================================ serial queue
class _SerialQueue:
    """FIFO of (job, fn) executed one after another in a worker thread (exits when idle)."""

    def __init__(self, name: str):
        self.name = name
        self._q: collections.deque = collections.deque()
        self._cv = threading.Condition()
        self.current: Optional[Job] = None
        self._thread: Optional[threading.Thread] = None

    def submit(self, job: Job, fn: Callable[[Job], None]) -> None:
        with self._cv:
            self._q.append((job, fn))
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=f"asm-q-{self.name}", daemon=True)
                self._thread.start()
            self._cv.notify()

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._q:
                    self._cv.wait(timeout=20)
                    if not self._q:
                        self._thread = None
                        return
                job, fn = self._q.popleft()
                self.current = job
            try:
                fn(job)
            except Exception:  # noqa: BLE001 - fn handles its own errors; never kill the worker
                _log.exception("queue %s: job %s crashed", self.name, job.id)
            finally:
                with self._cv:
                    self.current = None

    def busy(self) -> bool:
        with self._cv:
            return self.current is not None or bool(self._q)

    def jobs(self) -> list:
        with self._cv:
            return ([self.current] if self.current else []) + [j for j, _ in self._q]

    def find(self, kinds: tuple) -> Optional[Job]:
        for j in self.jobs():
            if j.kind in kinds and j.finished is None:
                return j
        return None


# ============================================================================================ manager
class Manager:
    def __init__(self, store, sim: bool = False, data_dir: Optional[os.PathLike] = None):
        self.store = store
        self.sim = bool(sim)
        self.data_dir = Path(data_dir) if data_dir else Path(store.path).resolve().parent
        self.state_dir = self.data_dir / "state" / "runtime"
        self.logs_dir = self.data_dir / "logs"
        for d in (self.state_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._runtimes: dict[str, ServerRuntime] = {}
        self._queues: dict[str, _SerialQueue] = {}
        self._restore_owners: dict[str, tuple[int, str]] = {}
        self._settings_writers: set[str] = set()
        self._background_ops: dict[str, set] = collections.defaultdict(set)
        self._iqueues: dict[str, _SerialQueue] = {}
        self._install_busy: dict[str, Job] = {}          # iid -> job that owns the install (blocks starts)
        self._install_ops: dict[str, dict] = {}          # iid -> {"state": installing|updating, "job": Job}
        self._update_cache: dict[str, dict] = {}         # iid -> update-check result
        self._build_check: dict[str, dict] = {}          # iid -> last build-version guard result
        self._notified_builds: set = set()
        self._hooks: dict[str, list] = collections.defaultdict(list)
        self._hook_q: collections.deque = collections.deque()
        self._hook_cv = threading.Condition()
        self._steam_lock = threading.Lock()
        self._steam_active: Optional[steam_mod.SteamCmd] = None
        self._resolver: Optional[steam_mod.LatestBuildResolver] = None
        self._stop_evt = threading.Event()
        self._threads: list[threading.Thread] = []
        self._config_dirty = True
        self._started = False
        self._last_sys: dict = {}
        self.http_get = None                              # injectable for tests (real resolver)
        BUS.listen(self._on_config_event, "config")
        BUS.listen(self._on_players_event, "players")
        BUS.listen(self._on_metrics_event, "metrics")
        self._sync_runtimes()

    # ================================================================== lifecycle
    def start_background(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop_evt.clear()
        self._adopt_all()
        for name, target in (("asm-monitor", self._monitor_loop), ("asm-hooks", self._hook_loop)):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        for rt in list(self._runtimes.values()):
            rt.publish(force=True)

    def shutdown(self) -> None:
        """Stop background threads. Never stops game servers (they outlive the manager and are re-adopted)."""
        self._stop_evt.set()
        with self._hook_cv:
            self._hook_cv.notify_all()
        for t in self._threads:
            t.join(timeout=3)
        self._threads.clear()
        self._started = False
        st = self._steam_active
        if st is not None:
            _safe(st.cancel)
        for rt in list(self._runtimes.values()):
            rt.close_rcon()
            if rt.pid:
                rt.persist()

    # ================================================================== hooks
    def on(self, event: str, fn: Callable[[str, dict], Any]) -> None:
        """Register fn(sid, info) for started|stopped|crashed|ready|state|updated|update_failed|update_available."""
        with self._lock:
            self._hooks[event].append(fn)

    def _emit(self, event: str, sid: str, info: dict) -> None:
        with self._hook_cv:
            self._hook_q.append((event, sid, dict(info or {})))
            self._hook_cv.notify()
        if not self._started:          # no dispatcher thread yet: deliver inline
            self._drain_hooks()

    def _drain_hooks(self) -> None:
        while True:
            with self._hook_cv:
                if not self._hook_q:
                    return
                event, sid, info = self._hook_q.popleft()
            with self._lock:
                fns = list(self._hooks.get(event, []))
            for fn in fns:
                try:
                    fn(sid, info)
                except Exception:  # noqa: BLE001 - listeners must never break the manager
                    _log.exception("hook %s failed", event)

    def _hook_loop(self) -> None:
        while not self._stop_evt.is_set():
            with self._hook_cv:
                if not self._hook_q:
                    self._hook_cv.wait(timeout=1.0)
            self._drain_hooks()

    # ================================================================== config helpers
    def _cfg(self) -> dict:
        return self.store.get()

    def _server(self, sid: str) -> dict:
        return self.store.server(sid)

    def _install(self, iid: str) -> dict:
        return self.store.install(iid)

    def _cluster(self, cid: Optional[str]) -> Optional[dict]:
        if not cid:
            return None
        try:
            return self.store.cluster(cid)
        except KeyError:
            return None

    def paths(self, sid: str) -> ServerPaths:
        srv = self._server(sid)
        return ServerPaths.build(srv, self._install(srv["install_id"]), self.data_dir)

    def _servers_of_install(self, iid: str, cfg: Optional[dict] = None) -> list[dict]:
        cfg = cfg or self._cfg()
        return sorted([s for s in cfg["servers"] if s.get("install_id") == iid],
                      key=lambda s: (s.get("order", 0), s.get("name", "")))

    def _check_install_mode(self, root: Path, *, claim=False, job=False):
        try:
            sim_guard.check_install(root, self.sim, claim=claim)
        except sim_guard.ModeError as exc:
            key = "error.sim_install_live" if self.sim else "error.sim_install_fake"
            if job:
                raise JobFailed(str(exc), key) from None
            raise ManagerError(409, "simulation_mismatch", key, str(exc)) from None

    def default_install_root(self) -> Path:
        app = self.store.app()
        if app.get("default_install_root"):
            return Path(app["default_install_root"])
        if self.sim:
            return self.data_dir / "sim_servers"
        if IS_WINDOWS:
            best = None
            try:
                for d in winproc.list_disks():
                    if d.get("free_gb", 0) >= MIN_FREE_GB_INSTALL and (best is None or d["free_gb"] > best["free_gb"]):
                        best = d
            except Exception:  # noqa: BLE001
                best = None
            if best:
                return Path(str(best["path"])[:3]) / "ArkServer"
            return Path(os.environ.get("SystemDrive", "C:") + "\\") / "ArkServer"
        return Path.home() / "ArkServer"

    def steamcmd_dir(self) -> Path:
        app = self.store.app()
        if app.get("steamcmd_dir"):
            return Path(app["steamcmd_dir"])
        if self.sim:
            return self.data_dir / "sim_steam"
        return self.default_install_root() / "steamcmd"

    # ================================================================== runtimes
    def _new_rt(self, sid: str) -> ServerRuntime:
        return ServerRuntime(sid, self.state_dir, self._publish, self._emit)

    def _rt(self, sid: str) -> ServerRuntime:
        with self._lock:
            rt = self._runtimes.get(sid)
            if rt is None:
                self._server(sid)        # KeyError for unknown ids
                rt = self._runtimes[sid] = self._new_rt(sid)
            return rt

    def _queue(self, sid: str) -> _SerialQueue:
        with self._lock:
            q = self._queues.get(sid)
            if q is None:
                q = self._queues[sid] = _SerialQueue(sid)
            return q

    def _iqueue(self, iid: str) -> _SerialQueue:
        with self._lock:
            q = self._iqueues.get(iid)
            if q is None:
                q = self._iqueues[iid] = _SerialQueue(iid)
            return q

    def _sync_runtimes(self) -> None:
        self._config_dirty = False
        cfg = self._cfg()
        ids = {s["id"] for s in cfg.get("servers", [])}
        with self._lock:
            for sid in ids - set(self._runtimes):
                self._runtimes[sid] = self._new_rt(sid)
            for sid in set(self._runtimes) - ids:
                rt = self._runtimes[sid]
                if not rt.pid:
                    rt.close_rcon()
                    del self._runtimes[sid]

    def _on_config_event(self, ev: dict) -> None:
        self._config_dirty = True
        with self._lock:
            rts = list(self._runtimes.values())
        for rt in rts:
            rt.mark_dirty()

    def _on_players_event(self, ev: dict) -> None:
        rt = self._runtimes.get(ev.get("server_id") or "")
        players = (ev.get("data") or {}).get("players")
        if rt is not None and isinstance(players, list) and len(players) != rt.players:
            rt.players = len(players)
            rt.players_checked_at = None
            rt.mark_dirty()

    def _on_metrics_event(self, ev: dict) -> None:
        rt = self._runtimes.get(ev.get("server_id") or "")
        d = ev.get("data") or {}
        if rt is None or not rt.pid:
            return
        if (rt.cpu, rt.ram_mb) != (d.get("cpu"), d.get("ram_mb")):
            rt.cpu, rt.ram_mb = d.get("cpu"), d.get("ram_mb")
            rt.mark_dirty()

    def runtime(self, sid: str) -> dict:
        return self._snapshot(sid)

    def runtimes(self) -> list[dict]:
        out = []
        for s in self.store.servers():
            try:
                out.append(self._snapshot(s["id"]))
            except KeyError:
                continue
        return out

    def is_running(self, sid: str) -> bool:
        try:
            return self._rt(sid).is_running()
        except KeyError:
            return False

    def _require_unreserved(self, iid, sid=None, restore_call=False):
        owner = self._restore_owners.get(iid)
        if owner and not (restore_call and owner == (threading.get_ident(), sid)):
            raise ManagerError(409, "restore_in_progress", "error.restore_in_progress")

    @contextmanager
    def restore_guard(self, sid, parts):
        """One atomic admission point shared by restores, queues and INI writers."""
        pin = getattr(self.store, "pin_installation", None)
        scope = pin(sid, "cluster" in parts) if callable(pin) else nullcontext(
            (self._cfg(), {self._server(sid)["install_id"]}))
        with ExitStack() as stack:
            try:
                cfg, installs = stack.enter_context(scope)
            except cs.ConfigError as exc:
                raise ManagerError(409, "restore_in_progress", "error.restore_in_progress") from exc
            members = [s["id"] for s in cfg["servers"] if s["install_id"] in installs]
            if getattr(self.store, "simulation", None) is not None:
                for iid in installs:
                    self._check_install_mode(Path(cs.find(cfg, "installs", iid)["path"]))
            with self._lock:
                for iid in installs:
                    self._require_unreserved(iid)
                    if (iid in self._settings_writers or iid in self._install_busy
                            or self._iqueue(iid).busy() or self._background_ops.get(iid)):
                        raise ManagerError(409, "install_busy", "error.install_busy")
                if any(self._queue(s).busy() for s in members):
                    raise ManagerError(409, "install_busy", "error.install_busy")
                for iid in installs:
                    self._restore_owners[iid] = (threading.get_ident(), sid)
            try:
                yield
            finally:
                with self._lock:
                    for iid in installs:
                        self._restore_owners.pop(iid, None)

    @contextmanager
    def settings_guard(self, sid):
        with self._lock:
            iid = self._server(sid)["install_id"]
            self._require_unreserved(iid)
            if getattr(self.store, "simulation", None) is not None:
                self._check_install_mode(Path(self._install(iid)["path"]))
            if (iid in self._settings_writers or iid in self._install_busy or self._iqueue(iid).busy()
                    or self._background_ops.get(iid)
                    or any(self._queue(s["id"]).busy() for s in self._servers_of_install(iid))):
                raise ManagerError(409, "install_busy", "error.install_busy")
            self._settings_writers.add(iid)
        try:
            yield
        finally:
            with self._lock:
                self._settings_writers.discard(iid)

    def is_busy(self, sid: str) -> bool:
        try:
            srv = self._server(sid)
        except KeyError:
            return False
        if self._queue(sid).busy():
            return True
        iid = srv.get("install_id")
        with self._lock:
            if iid in self._restore_owners or self._background_ops.get(iid):
                return True
        bj = self._install_busy.get(iid)
        return bj is not None and bj.finished is None

    def mark_needs_restart(self, sid: str) -> None:
        """SETTINGS hook: a setting changed while the server runs → show 'restart required'."""
        rt = self._runtimes.get(sid)
        if rt is not None and rt.pid:
            rt.needs_restart = True
            rt.publish()

    def annotate(self, sid: str, **fields) -> None:
        """OPS hook: merge extra fields into this server's runtime snapshot (e.g. last_crash analysis)."""
        try:
            rt = self._rt(sid)
        except KeyError:
            return
        with rt.lock:
            for k, v in fields.items():
                if k == "last_crash" and isinstance(v, dict) and rt.last_crash:
                    rt.last_crash.update(v)
                elif v is None:
                    rt.extra.pop(k, None)
                else:
                    rt.extra[k] = v
        rt.publish()

    # ------------------------------------------------------------------ snapshot (§5)
    def _cmd_hash(self, srv: dict, inst: dict, cluster: Optional[dict]) -> Optional[str]:
        try:
            cmd = build_cmdline(Path(inst.get("path") or ".").joinpath(*inst_mod.EXE_REL), srv, inst, cluster,
                                servers=self._servers_of_install(inst.get("id")))
        except CmdlineError:
            return None
        return hashlib.sha256(cmd.encode("utf-8")).hexdigest()[:16]

    def _svc_call(self, svc_name: str, names: tuple, *args):
        svc = getattr(services, svc_name, None)
        if svc is None:
            return None
        for n in names:
            fn = getattr(svc, n, None)
            if callable(fn):
                try:
                    return fn(*args)
                except Exception:  # noqa: BLE001
                    return None
        return None

    def _snapshot(self, sid: str) -> dict:
        rt = self._rt(sid)
        srv = self._server(sid)
        try:
            inst = self._install(srv["install_id"])
        except KeyError:
            inst = {"id": srv.get("install_id"), "path": "", "buildid": None}
        core = rt.core()
        state, job = core["state"], core["job"]
        if state == "starting" and job and job.get("kind") == "stop":
            state, core["phase"] = "stopping", "waiting_ready_stop"
        iid = srv.get("install_id")
        op = self._install_ops.get(iid)
        if not core["pid"]:
            if op is not None:
                state = op["state"]
                job = job or op["job"].to_dict()
            elif state in ("stopped", "crashed"):
                exe = Path(inst.get("path") or ".").joinpath(*inst_mod.EXE_REL)
                if not inst.get("path") or not exe.exists():
                    state = "not_installed"
        if job is None:
            bj = self._install_busy.get(iid)
            if bj is not None and bj.finished is None:
                job = bj.to_dict()
        upd = self._update_cache.get(iid) or {}
        latest = upd.get("latest")
        needs_restart = bool(core["needs_restart"])
        if core["pid"] and not core["safe_mode"] and not rt.launch.get("mods_override"):
            h = self._cmd_hash(srv, inst, self._cluster(srv.get("cluster_id")))
            if h and rt.launch.get("cmd_hash") and h != rt.launch.get("cmd_hash"):
                needs_restart = True
        wd = {"enabled": bool((srv.get("watchdog") or {}).get("enabled", True)), "restarts_in_window": 0,
              "suspended": False}
        w = self._svc_call("watchdog", ("runtime_info", "status"), sid)
        if isinstance(w, dict):
            wd.update(w)
        last_crash = core["last_crash"]
        lc = self._svc_call("watchdog", ("last_crash",), sid)
        if isinstance(lc, dict) and lc:
            last_crash = {**(last_crash or {}), **lc}
        cpu, ram = core["cpu"], core["ram_mb"]
        if core["pid"] is not None and cpu is None:
            wm = self._svc_call("watchdog", ("metrics",), sid)
            if isinstance(wm, dict):
                cpu, ram = wm.get("cpu"), wm.get("ram_mb")
        installed = inst.get("buildid")
        live = core["pid"] is not None
        snap = {"id": sid, "name": srv.get("name"), "map": effective_map(srv), "install_id": iid,
                "cluster_id": srv.get("cluster_id"), "state": state,
                "phase": core["phase"] if (live or state in ("restarting", "stopping")) else None,
                "pid": core["pid"], "started_at": core["started_at"] if live else None,
                "online_at": core["online_at"], "players": core["players"] if live else 0,
                "max_players": srv.get("player_slots"), "cpu": cpu if live else None,
                "ram_mb": ram if live else None,
                "ports": core["launch_ports"] or dict(srv.get("ports") or {}),
                "buildid": str(installed) if installed is not None else None,
                "latest_buildid": str(latest) if latest is not None else None,
                "update_available": upd.get("update_available"),
                "mods_update_available": list(self._svc_call("mods", ("updates_available", "updates_for"), sid)
                                              or []),
                "countdown": core["countdown"], "job": job, "last_crash": last_crash, "watchdog": wd,
                "next_schedule": self._svc_call("scheduler", ("next_for", "next_schedule"), sid),
                "players_checked_at": core["players_checked_at"] if live else None,
                "last_player_seen_at": core.get("last_player_seen_at") if live else None,
                "rcon_ok": core["rcon_ok"], "needs_restart": needs_restart, "warnings": core["warnings"],
                "safe_mode": core["safe_mode"], "build_check": self._build_check.get(iid)}
        for k, v in core["extra"].items():
            if k not in ("id", "state", "pid"):
                snap[k] = v
        return snap

    def _publish(self, sid: str) -> None:
        try:
            BUS.publish("runtime", self._snapshot(sid), sid)
        except KeyError:
            pass

    def _publish_install(self, iid: str) -> None:
        for s in self._servers_of_install(iid):
            rt = self._runtimes.get(s["id"])
            if rt:
                rt.publish(force=True)

    # ================================================================== adoption
    def _adopt_all(self) -> None:
        cfg = self._cfg()
        candidates = None
        for srv in cfg["servers"]:
            sid = srv["id"]
            rt = self._rt(sid)
            if rt.pid:
                continue
            try:
                inst = cs.find(cfg, "installs", srv["install_id"])
            except KeyError:
                continue
            paths = ServerPaths.build(srv, inst, self.data_dir)
            data = rt.load_persisted()
            if data and data.get("pid"):
                pid, ct = int(data["pid"]), data.get("create_time")
                try:
                    alive = winproc.process_alive(pid, ct)
                    cmd = winproc.process_cmdline(pid) if alive else None
                except Exception:  # noqa: BLE001
                    alive, cmd = False, None
                launch = data.get("launch") or {}
                if alive and (cmd is None or not launch.get("game") or
                              inst_mod.cmdline_has_port(cmd, int(launch["game"]))):
                    if cmd:
                        launch["cmdline_masked"] = inst_mod.mask_cmdline(cmd)
                    rt.attach(pid, ct, launch, adopted=True, online_at=data.get("online_at"),
                              started_at=data.get("started_at"))
                    _log.info("re-adopted server %s (pid %s) by pid+create_time", sid, pid)
                    log_event(f"Re-attached to the running server (PID {pid}).", server_id=sid)
                    continue
                rt.clear_persisted()
            if candidates is None:
                candidates = inst_mod.find_candidates(self.sim)
            sole = len(self._servers_of_install(srv["install_id"], cfg)) == 1
            g = (srv.get("ports") or {}).get("game", 7777)
            taken = {r.pid for r in self._runtimes.values() if r.pid}
            for cand in candidates:
                if cand[0] in taken or not inst_mod.match_candidate(cand, paths, g, self.sim, sole):
                    continue
                pid, ct = cand[0], cand[1]
                launch = self._launch_info(srv, inst, paths, None, mask_cmd=inst_mod.mask_cmdline(cand[2] or ""))
                rt.attach(pid, ct, launch, adopted=True, online_at=None,
                          started_at=ct if isinstance(ct, (int, float)) else None)
                _log.info("adopted running server %s (pid %s) by exe path + -port=", sid, pid)
                log_event(f"Found the already running server (PID {pid}) and took over control.", server_id=sid)
                break

    def _launch_info(self, srv: dict, inst: dict, paths: ServerPaths, cmd: Optional[str], *,
                     mask_cmd: Optional[str] = None, safe_mode: bool = False, mods_override=None,
                     reason: str = "user") -> dict:
        ports = srv.get("ports") or {}
        cluster = self._cluster(srv.get("cluster_id"))
        return {"game": ports.get("game"), "rcon": ports.get("rcon"), "admin_password": inst.get("admin_password"),
                "exe": str(paths.exe), "root": str(paths.root), "install_id": inst.get("id"),
                "game_log": str(paths.game_log), "save_dir": str(paths.save_dir),
                "cmdline_masked": mask_cmd if mask_cmd is not None else inst_mod.mask_cmdline(cmd or ""),
                "cmd_hash": (hashlib.sha256(cmd.encode("utf-8")).hexdigest()[:16] if cmd
                             else self._cmd_hash(srv, inst, cluster)),
                "safe_mode": bool(safe_mode), "mods_override": list(mods_override) if mods_override else None,
                "reason": reason, "sim": self.sim}

    # ================================================================== monitor
    def _monitor_loop(self) -> None:
        last_metrics = 0.0
        while not self._stop_evt.wait(0.5):
            try:
                if self._config_dirty:
                    self._sync_runtimes()
                now = time.monotonic()
                do_metrics = services.watchdog is None and now - last_metrics >= 5.0
                if do_metrics:
                    last_metrics = now
                    self._last_sys = _safe(winproc.system_metrics) or {}
                with self._lock:
                    rts = list(self._runtimes.values())
                for rt in rts:
                    self._tick(rt, now, do_metrics)
            except Exception:  # noqa: BLE001
                _log.exception("monitor tick failed")

    def _tick(self, rt: ServerRuntime, now: float, do_metrics: bool) -> None:
        if rt.pid:
            if not rt.alive():
                rt.handle_exit()
                return
            rt.scan_log()
            if rt.online_at is None and rt.state in ("starting", "running") and not rt.bg_busy and \
                    now - rt.last_rcon_check >= 3.0 and time.time() - (rt.started_at or 0) >= 1.5:
                self._bg(rt, self._probe_ready)
            elif rt.online_at is not None and rt.state == "running" and not rt.bg_busy and \
                    now - rt.last_rcon_check >= (30.0 if rt.rcon_ok else 5.0):
                self._bg(rt, self._probe_alive)
            if do_metrics:
                self._sample_metrics(rt)
        rt.flush()

    def _bg(self, rt: ServerRuntime, fn: Callable[[ServerRuntime], None]) -> None:
        rt.bg_busy = True
        rt.last_rcon_check = time.monotonic()

        def run():
            try:
                fn(rt)
            except Exception:  # noqa: BLE001
                _log.debug("background probe failed", exc_info=True)
            finally:
                rt.bg_busy = False
        threading.Thread(target=run, name=f"asm-probe-{rt.sid}", daemon=True).start()

    @staticmethod
    def _probe_ready(rt: ServerRuntime) -> None:
        if rt.countdown or rt.state not in ("starting", "running"):
            return
        try:
            rt.rcon("ListPlayers", timeout=5.0)
        except (RconError, ValueError):
            return
        if rt.players_checked_at is not None:
            rt.mark_online("rcon")

    @staticmethod
    def _probe_alive(rt: ServerRuntime) -> None:
        if rt.state == "running":
            try:
                rt.rcon("ListPlayers", timeout=8.0)
            except (RconError, ValueError):
                pass

    def _sample_metrics(self, rt: ServerRuntime) -> None:
        m = _safe(winproc.process_metrics, rt.pid) if rt.pid else None
        if not m:
            return
        sysm = self._last_sys or {}
        BUS.publish("metrics", {"cpu": m.get("cpu"), "ram_mb": m.get("ram_mb"),
                                "sys_ram_used_mb": sysm.get("ram_used_mb"), "sys_ram_total_mb": sysm.get("ram_total_mb"),
                                "sys_cpu": sysm.get("cpu"), "pid": rt.pid}, rt.sid)

    # ================================================================== job plumbing
    def _submit(self, sid: str, kind: str, fn: Callable[[Job], Optional[dict]], dedupe: tuple = (),
                cancellable: bool = False, install_id: Optional[str] = None, *, restore_call=False,
                install_owner=None) -> Job:
        with self._lock:
            iid = self._server(sid)["install_id"]
            self._require_unreserved(iid, sid, restore_call)
            if iid in self._settings_writers and kind in ("start", "restart"):
                raise ManagerError(409, "install_busy", "error.install_busy")
            owner = self._install_busy.get(iid)
            if owner is not None and owner is not install_owner and owner.finished is None:
                raise ManagerError(409, "install_busy", "error.install_busy")
            return self._enqueue(sid, kind, fn, dedupe, cancellable, install_id)

    def _enqueue(self, sid, kind, fn, dedupe, cancellable, install_id):
        q = self._queue(sid)
        if dedupe:
            existing = q.find(dedupe)
            if existing is not None:
                return existing
        rt = self._rt(sid)
        job = JOBS.create(kind, server_id=sid, install_id=install_id, cancellable=cancellable)
        job.update(step="job.step.queued", message="Waiting for the previous action to finish…")

        def runner(j: Job) -> None:
            rt.job = j
            rt.publish(force=True)
            try:
                JOBS.run(j, fn, sync=True)
            finally:
                rt.job = None
                rt.publish(force=True)
                if j.state == "failed" and j.error_key:
                    toast("error", j.error_key, j.error or "", server_id=sid,
                          **((j.result or {}).get("params") or {}))
        q.submit(job, runner)
        return job

    def _submit_install(self, iid: str, kind: str, fn: Callable[[Job], Optional[dict]], dedupe: tuple = (),
                        cancellable: bool = True) -> Job:
        with self._lock:
            self._require_unreserved(iid)
            if iid in self._settings_writers:
                raise ManagerError(409, "install_busy", "error.install_busy")
            return self._enqueue_install(iid, kind, fn, dedupe, cancellable)

    def _enqueue_install(self, iid, kind, fn, dedupe, cancellable):
        self._install(iid)
        q = self._iqueue(iid)
        if dedupe:
            existing = q.find(dedupe)
            if existing is not None:
                return existing
        job = JOBS.create(kind, install_id=iid, cancellable=cancellable)
        job.update(step="job.step.queued", message="Waiting for the previous action to finish…")

        def runner(j: Job) -> None:
            JOBS.run(j, fn, sync=True)
            if j.state == "failed" and j.error_key:
                toast("error", j.error_key, j.error or "", **((j.result or {}).get("params") or {}))
        q.submit(job, runner)
        return job

    @staticmethod
    def _wait(job: Job, timeout: float) -> str:
        job.wait(timeout)
        return job.state if job.finished else "timeout"

    # ================================================================== server actions
    def start(self, sid: str, reason: str = "user", safe_mode: bool = False, mods_override: Optional[list] = None,
              wait_online: bool = False) -> Job:
        """Start one server. safe_mode = without mods/passive mods/extra args; mods_override = enabled mod ids for
        this run only (mod bisect). wait_online = job finishes when the server is joinable."""
        self._server(sid)
        if mods_override is not None:
            inst_mod._mod_ids(mods_override)        # validate early (raises CmdlineError)
        return self._submit(sid, "start", lambda j: self._do_start(j, sid, reason, safe_mode=safe_mode,
                                                                    mods_override=mods_override,
                                                                    wait_online=wait_online),
                            dedupe=() if (safe_mode or mods_override is not None) else ("start",),
                            restore_call=reason in ("restore", "restore_failed"))

    def stop(self, sid: str, countdown_min: float = 0, reason: str = "user", backup: Optional[bool] = None,
             allow_kill: bool = False, *, require_empty: bool = False) -> Job:
        self._server(sid)
        self._svc_call("watchdog", ("cancel_pending_restart",), sid)
        return self._submit(sid, "stop", lambda j: self._do_stop(j, sid, countdown_min, reason, backup,
                                                                  allow_kill=allow_kill, require_empty=require_empty),
                            dedupe=("stop",), cancellable=bool(countdown_min and countdown_min > 0),
                            restore_call=reason == "restore")

    @staticmethod
    def _check_binding(srv, safe_mode):
        from .binding import inspect_binding
        if not safe_mode:
            status, ip, _ = inspect_binding(srv.get("extra_args") or "")
            if status in ("stale", "duplicate", "invalid"):
                raise JobFailed("Check -MULTIHOME in Doctor before starting.", "error.binding_" + status, ip=ip)

    def restart(self, sid: str, countdown_min: float = 0, reason: str = "user", safe_mode: bool = False,
                mods_override: Optional[list] = None, *, require_empty: bool = False) -> Job:
        self._server(sid)

        def run(job: Job) -> dict:
            rt = self._rt(sid)
            rep = {}
            automatic = reason in ("schedule", "mods_update", "doctor_rcon")
            if rt.is_running():
                self._check_binding(self._server(sid), safe_mode)
                rep = self._do_stop(job, sid, countdown_min, reason, False, restarting=True, prange=(0, 60),
                                    require_empty=require_empty)
            if automatic and (not rep or rep.get("was_running") is False):
                raise JobFailed("Server stopped before the restart.", "error.maintenance_changed")
            try:
                res = self._do_start(job, sid, reason, safe_mode=safe_mode, mods_override=mods_override,
                                     prange=(60, 100), wait_online=reason == "doctor_rcon")
            except BaseException:
                if rt.state == "restarting" and not rt.pid:
                    rt.set_state("stopped")
                raise
            return {"stop": rep, "start": res}
        return self._submit(sid, "restart", run,
                            dedupe=() if (safe_mode or mods_override is not None) else ("restart",),
                            cancellable=bool(countdown_min and countdown_min > 0))

    def _run_tracked(self, job, action, sids):
        """Exclude restore during unqueued operations, including cluster countdowns."""
        def run(j):
            installs = {self._server(sid)["install_id"] for sid in sids}
            with self._lock:
                if any(iid in self._restore_owners for iid in installs):
                    raise JobFailed("Restore in progress.", "error.restore_in_progress")
                if any(iid in self._install_busy or iid in self._settings_writers for iid in installs):
                    raise JobFailed("Installation in use.", "error.install_busy")
                for iid in installs:
                    self._background_ops[iid].add(j.id)
            try:
                return action(j)
            finally:
                with self._lock:
                    for iid in installs:
                        self._background_ops[iid].discard(j.id)
        return JOBS.run(job, run)

    def kill(self, sid: str, reason: str = "user_kill") -> Job:
        """Force stop NOW (bypasses the queue; no save). Only our own pid tree."""
        self._server(sid)
        rt = self._rt(sid)
        job = JOBS.create("kill", server_id=sid)

        def run(j: Job) -> dict:
            if rt.countdown_cancel is not None:
                rt.countdown_cancel.set()
            if not rt.is_running():
                rt.handle_exit()
                return {"was_running": False}
            j.update(progress=20, step="job.step.force_stopping", message="Stopping the server process…")
            with rt.lock:
                rt.stop_info = {"reason": "kill", "backup": False, "forced": True}
            rt.set_state("stopping", "force_stopping")
            ok = rt.kill(reason)
            rt._wait_dead(15.0)
            if rt.is_running() and not ok:
                raise JobFailed("The server process could not be terminated.", "error.kill_failed", pid=rt.pid)
            rt.handle_exit()
            toast("warn", "toast.server_killed", "The server was force-stopped without saving.", server_id=sid)
            return {"was_running": True, "forced": True}
        return self._run_tracked(job, run, [sid])

    def save(self, sid: str) -> Job:
        self._server(sid)
        job = JOBS.create("save", server_id=sid)

        def run(j: Job) -> dict:
            if not self.is_running(sid):
                raise JobFailed("The server is not running.", "error.server_not_running")
            j.update(progress=10, step="job.step.saving_world", message="Saving the world…")
            try:
                out = self.rcon(sid, "SaveWorld", timeout=120)
            except RconError as e:
                raise JobFailed(f"Saving failed: {e}", "error.save_failed", error=str(e)) from e
            return {"output": out.strip()}
        return self._run_tracked(job, run, [sid])

    def cancel_countdown(self, sid: str) -> bool:
        try:
            rt = self._rt(sid)
        except KeyError:
            return False
        ev = rt.countdown_cancel
        if ev is None or rt.countdown is None:
            return False
        ev.set()
        return True

    # ------------------------------------------------------------------ start flow
    def _do_start(self, job: Job, sid: str, reason: str, *, safe_mode: bool = False,
                  mods_override: Optional[list] = None, wait_online: bool = False, internal: bool = False,
                  ignore_parity: bool = False, prange: tuple = (0, 100),
                  online_timeout: float = ONLINE_TIMEOUT_S) -> dict:
        p0, p1 = prange

        def upd(frac, step, text, eta=None):
            job.update(progress=p0 + (p1 - p0) * frac, step=step, message=text, eta_s=eta)

        rt = self._rt(sid)
        if rt.is_running():
            return {"already_running": True, "pid": rt.pid}
        cfg = self._cfg()
        srv = cs.find(cfg, "servers", sid)
        try:
            inst = cs.find(cfg, "installs", srv["install_id"])
        except KeyError:
            raise JobFailed("The server has no installation.", "error.install_missing") from None
        cluster = None
        if srv.get("cluster_id"):
            try:
                cluster = cs.find(cfg, "clusters", srv["cluster_id"])
            except KeyError:
                cluster = None
        paths = ServerPaths.build(srv, inst, self.data_dir)
        upd(0.02, "job.step.checking", "Checking everything before the start…")
        self._check_install_mode(paths.root, job=True)
        if not paths.exe.exists():
            raise JobFailed("The server files are not installed yet.", "error.not_installed", path=str(paths.root))
        bj = self._install_busy.get(inst["id"])
        if bj is not None and bj.finished is None and not internal:
            raise JobFailed("The game files are being installed or updated right now.", "error.install_busy")
        warnings: list[dict] = []
        for o in cfg["servers"]:
            if o["id"] != sid and o.get("install_id") == inst["id"] and effective_map(o) == effective_map(srv) \
                    and (o.get("alt_save_dir") or "") == (srv.get("alt_save_dir") or ""):
                raise JobFailed("Another server uses the same map and save folder on this installation.",
                                "error.same_map_same_install", other=o.get("name"))
        if cluster:
            self._check_cluster(cfg, srv, cluster, warnings, ignore_parity)
        self._check_binding(srv, safe_mode)
        for p in ports_mod.check_server_ports(srv, cfg["servers"], check_bind=True):
            if p["level"] == "error":
                params = dict(p["params"])
                if params.get("server_id"):
                    try:
                        params["server"] = cs.find(cfg, "servers", params["server_id"]).get("name")
                    except KeyError:
                        pass
                raise JobFailed(f"Port {params.get('port')} cannot be used.", p["key"], **params)
            warnings.append({"key": p["key"], "params": p["params"]})
        warnings += self._ram_warnings(cfg, srv)
        upd(0.15, "job.step.writing_config", "Writing the server settings…")
        for w in self.apply_config(sid):
            if w.startswith(("warn.", "error.")):
                warnings.append({"key": w.split(":")[0], "params": {}})
            else:
                warnings.append({"key": "warn.settings", "params": {"text": w}})
        try:
            real_cmd = build_cmdline(paths.exe, srv, inst, cluster, warnings=warnings, safe_mode=safe_mode,
                                     mods_override=mods_override, servers=cfg["servers"])
            spawn_cmd = self._spawn_cmdline(paths, srv, inst, cluster, safe_mode, mods_override, cfg["servers"])
        except CmdlineError as e:
            raise JobFailed(str(e), e.key, **e.params) from e
        stdout_log = self.logs_dir / f"{sid}-stdout.log"
        _rotate(stdout_log, keep=3)
        others_running = [o for o in self._servers_of_install(inst["id"], cfg)
                          if o["id"] != sid and self._rt(o["id"]).pid]
        upd(0.3, "job.step.launching", "Starting the server process…")
        prev_state = rt.state
        rt.set_state("starting", "launching")
        try:
            cmd_arg = spawn_cmd if (IS_WINDOWS and not self.sim) else split_windows_cmdline(spawn_cmd)
            pid, ct = winproc.spawn_detached(cmd_arg, paths.binaries_dir, stdout_log)
        except OSError as e:
            rt.set_state(prev_state if prev_state in ("stopped", "crashed") else "stopped")
            raise JobFailed(f"The server could not be started: {e}", "error.spawn_failed", error=str(e)) from e
        launch = self._launch_info(srv, inst, paths, real_cmd, safe_mode=safe_mode, mods_override=mods_override,
                                   reason=reason)
        with rt.lock:
            rt.warnings = warnings
        rt.attach(pid, ct, launch, log_for_ready=not others_running)
        if IS_WINDOWS and not self.sim:
            _safe(winproc.hide_asa_console, pid, ct)
        prio = srv.get("priority") or "normal"
        if prio != "normal":
            _safe(winproc.set_priority, pid, prio)
        if srv.get("affinity"):
            _safe(winproc.set_affinity, pid, list(srv["affinity"]))
        _log.info("started server %s pid %s: %s", sid, pid, inst_mod.mask_cmdline(real_cmd))
        log_event(f"Server started (PID {pid}){' in safe mode (without mods)' if safe_mode else ''}.", server_id=sid)
        self._emit("started", sid, {"pid": pid, "reason": reason, "safe_mode": safe_mode,
                                    "mods_override": mods_override, "cmdline": inst_mod.mask_cmdline(real_cmd)})
        if safe_mode:
            toast("info", "toast.safe_mode_started", "Started in safe mode – without mods.", server_id=sid)
        for w in warnings:
            if w["key"].startswith("warn.ram"):
                toast("warn", w["key"], "Memory might get tight for this server.", server_id=sid, **w["params"])
        upd(0.45, "job.step.waiting_process", "Checking that the server keeps running…")
        t_end = time.monotonic() + 3.0
        while time.monotonic() < t_end and rt.alive():
            time.sleep(0.2)
        if not rt.alive():
            rt.handle_exit()
            code = (rt.last_crash or {}).get("exit_code")
            raise JobFailed("The server stopped right after starting. Open 'Logs → Explain' for the reason.",
                            "error.start_exited_immediately", exit_code=code)
        result = {"pid": pid, "cmdline": inst_mod.mask_cmdline(real_cmd), "warnings": warnings,
                  "safe_mode": safe_mode, "online": rt.online_at is not None}
        if not wait_online:
            return result
        t0 = time.monotonic()
        while rt.online_at is None:
            if not rt.is_running():
                raise JobFailed("The server crashed while loading.", "error.crashed_during_start")
            el = time.monotonic() - t0
            if el > online_timeout:
                raise JobFailed("The server did not come online in time.", "error.online_timeout",
                                minutes=int(online_timeout // 60))
            upd(0.5 + 0.5 * min(0.98, el / TYPICAL_STARTUP_S), "job.step.loading_map",
                "Loading the world… usually 2–4 minutes", eta=max(5.0, TYPICAL_STARTUP_S - el))
            time.sleep(0.5)
        result["online"] = True
        upd(1.0, "job.step.online", "The server is online.")
        return result

    def helper_command(self, script: str) -> list[str]:
        """argv prefix to run a bundled helper (tools/<script>): source → [python, script];
        frozen → [exe, --run-tool, script] (PACKAGING contract)."""
        return inst_mod.python_tool_prefix(inst_mod.tool_path(script))

    def _spawn_cmdline(self, paths: ServerPaths, srv: dict, inst: dict, cluster: Optional[dict], safe_mode: bool,
                       mods_override, servers: Optional[list] = None) -> str:
        if not self.sim:
            return build_cmdline(paths.exe, srv, inst, cluster, safe_mode=safe_mode, mods_override=mods_override,
                                 servers=servers)
        pre = self.helper_command("fake_asa.py")
        prefix = [quote_path(p) if (" " in p or p.endswith(".py")) else p for p in pre[1:]]
        prefix.append("-simroot=" + quote_path(paths.root))
        return build_cmdline(pre[0], srv, inst, cluster, prefix=prefix, safe_mode=safe_mode,
                             mods_override=mods_override, servers=servers)

    def _check_cluster(self, cfg: dict, srv: dict, cluster: dict, warnings: list, ignore_parity: bool) -> None:
        members = [s for s in cfg["servers"] if s.get("cluster_id") == cluster["id"]]
        known = set()
        for m in members:
            try:
                i = cs.find(cfg, "installs", m["install_id"])
            except KeyError:
                continue
            ib = steam_mod.read_app_manifest(i.get("path") or ".") if i.get("path") else None
            if ib and ib.buildid is not None:
                known.add(ib.buildid)
        if len(known) > 1:
            builds = ", ".join(str(b) for b in sorted(known))
            if not ignore_parity:
                raise JobFailed("The maps of this cluster run different game versions – update all first.",
                                "error.cluster_build_mismatch", builds=builds)
            warnings.append({"key": "warn.cluster_build_mismatch", "params": {"builds": builds}})
        cdir = str(cluster.get("dir") or "")
        if cdir.startswith(("\\\\", "//")):
            warnings.append({"key": "warn.cluster_dir_network", "params": {"dir": cdir}})
        if cdir:
            d = Path(cdir) / str(cluster.get("cluster_id") or "")
            try:
                d.mkdir(parents=True, exist_ok=True)
                probe = d / f".asm-write-test-{os.getpid()}"
                probe.write_text("ok", encoding="ascii")
                probe.unlink()
            except OSError as e:
                raise JobFailed("The cluster folder is not writable.", "error.cluster_dir_unwritable",
                                dir=str(d), error=str(e)) from e
        try:
            mine = set(inst_mod.mods_for(srv)[0])
            for o in members:
                if o["id"] == srv["id"]:
                    continue
                a, p = inst_mod.mods_for(o)
                missing = sorted(mine - set(a) - set(p))
                if missing:
                    warnings.append({"key": "warn.cluster_mod_missing",
                                     "params": {"server": o.get("name"), "mods": ", ".join(missing)}})
        except CmdlineError:
            pass

    def _ram_warnings(self, cfg: dict, srv: dict) -> list[dict]:
        sysm = self._last_sys or _safe(winproc.system_metrics) or {}
        total = int(sysm.get("ram_total_mb") or 0)
        if total <= 0:
            return []
        need = 4 + inst_mod.ram_estimate_gb(effective_map(srv))
        for o in cfg["servers"]:
            if o["id"] != srv["id"] and self._rt(o["id"]).pid:
                need += inst_mod.ram_estimate_gb(effective_map(o))
        total_gb = total / 1024
        if need > total_gb:
            return [{"key": "warn.ram_insufficient", "params": {"need_gb": need, "total_gb": round(total_gb)}}]
        if need > total_gb * 0.9:
            return [{"key": "warn.ram_tight", "params": {"need_gb": need, "total_gb": round(total_gb)}}]
        return []

    # ------------------------------------------------------------------ stop flow
    def _do_stop(self, job: Job, sid: str, countdown_min: float, reason: str, backup: Optional[bool], *,
                 allow_kill: bool = False, restarting: bool = False, skip_save: bool = False,
                 hold: Optional[str] = None, prange: tuple = (0, 100), require_empty: bool = False) -> dict:
        rt = self._rt(sid)
        if not rt.is_running():
            rt.handle_exit()
            return {"was_running": False}
        p0, p1 = prange
        safe_stop = not allow_kill and not skip_save and (getattr(job, "kind", None) == "stop" or reason == "doctor_rcon")
        if safe_stop and rt.state == "starting" and rt.online_at is None:
            job.update(progress=p0, step="job.step.waiting_ready_stop",
                       message="Stop queued until the world can be saved")
            deadline = time.monotonic() + ONLINE_TIMEOUT_S
            while rt.online_at is None:
                if not rt.is_running():
                    rt.handle_exit()
                    return {"was_running": False}
                if time.monotonic() >= deadline:
                    raise JobFailed("Server not ready to save.", "error.online_timeout",
                                    minutes=ONLINE_TIMEOUT_S // 60)
                time.sleep(0.25)
        if countdown_min and countdown_min > 0 and rt.online_at is not None:
            mid = p0 + (p1 - p0) * 0.5
            self._countdown(job, [sid], countdown_min, "restart" if restarting else "stop", reason, (p0, mid))
            p0 = mid
        if reason == "mods_update":
            server = self._server(sid)
            au = server.get("auto_update") or {}
            if not (au.get("enabled") and au.get("mods_too") and au.get("policy") in ("when_empty", "now")):
                raise JobFailed("Maintenance policy changed.", "error.maintenance_changed")
            require_empty |= bool(server.get("restart_when_empty") or au["policy"] == "when_empty")
        if require_empty:
            self._confirm_empty([sid])
        save_dir = None
        try:
            save_dir = self.paths(sid).save_dir
        except KeyError:
            pass
        prev_state, prev_phase = rt.state, rt.phase
        with rt.lock:
            rt.stop_info = {"reason": reason, "backup": backup, "restarting": restarting}
            rt.hold_state = hold or ("restarting" if restarting else None)
        rt.set_state("restarting" if restarting else "stopping", "saving")
        try:
            rep = rt.graceful_stop(job, skip_save=skip_save, allow_kill=allow_kill, progress=(p0, p1),
                                   save_dir=save_dir, require_empty=require_empty,
                                   strict=safe_stop or require_empty or reason in ("studio_exit", "mods_update",
                                                                                  "schedule", "auto_update"))
        except StopRefused:
            with rt.lock:
                rt.hold_state = None
            if rt.is_running():
                rt.set_state(prev_state if prev_state in ("running", "starting") else "running", prev_phase)
            raise
        if rep.get("forced"):
            toast("warn", "toast.stop_forced", "The server had to be force-stopped ({reason}).", server_id=sid,
                  reason=rep.get("force_reason"))
        log_event("Server stopped" + (" (forced)" if rep.get("forced") else " cleanly") + ".", server_id=sid,
                  level="warn" if rep.get("forced") else "info")
        rep["was_running"] = True
        return rep

    # ------------------------------------------------------------------ countdown
    def _countdown(self, job: Job, sids: list, minutes: float, action: str, reason: str,
                   prange: tuple = (0, 50)) -> bool:
        """In-game countdown on all `sids` (shared end time). Raises JobCancelled if cancelled."""
        total = max(1, int(round(float(minutes) * 60)))
        ends_at = time.time() + total
        cancel = threading.Event()
        rts = [self._rt(s) for s in sids]
        for rt in rts:
            with rt.lock:
                rt.countdown = {"action": action, "ends_at": ends_at, "reason": reason}
                rt.countdown_cancel = cancel
            rt.set_phase("countdown")
        langs = {}
        for s in sids:
            try:
                langs[s] = self._server(s).get("messages_lang") or "de"
            except KeyError:
                langs[s] = "de"
        p0, p1 = prange
        marks = sorted({w for w in COUNTDOWN_WARNINGS if w < total} | {total}, reverse=True)
        one = sids[0] if len(sids) == 1 else None
        log_event(f"Countdown started ({action}, {total} s).", server_id=one)

        def say(text_fn):
            for rt in rts:
                if rt.is_running():
                    try:
                        rt.rcon("Broadcast " + text_fn(langs.get(rt.sid, "de")), timeout=5)
                    except (RconError, ValueError):
                        pass

        def all_empty() -> bool:
            for rt in rts:
                if not rt.is_running():
                    continue
                try:
                    if rt.rcon("ListPlayers", timeout=5).strip().casefold() != "no players connected":
                        return False
                except (RconError, ValueError):
                    return False
            return True

        def check():
            if cancel.is_set() or job.cancelled():
                raise JobCancelled()

        try:
            skipped = False
            for mark in marks:
                while True:
                    left = ends_at - time.time()
                    if left <= mark + 0.05:
                        break
                    check()
                    job.update(progress=p0 + (p1 - p0) * (1 - left / total), step="job.step.countdown",
                               message=f"Countdown: {int(left)} s left", eta_s=left)
                    cancel.wait(min(1.0, max(0.05, left - mark)))
                check()
                if all_empty():
                    log_event("Nobody is online – countdown skipped.", server_id=one)
                    skipped = True
                    break
                say(lambda lang, m=mark: countdown_text(m, action, lang))
            if not skipped:
                while time.time() < ends_at:
                    check()
                    cancel.wait(min(1.0, max(0.05, ends_at - time.time())))
                check()
            say(lambda lang: countdown_text(0, action, lang))
            return True
        except JobCancelled:
            say(abort_text)
            toast("info", "toast.countdown_cancelled", "Countdown cancelled – the server keeps running.",
                  server_id=one)
            raise
        finally:
            for rt in rts:
                with rt.lock:
                    rt.countdown, rt.countdown_cancel = None, None
                if rt.is_running() and rt.phase == "countdown":
                    rt.set_phase("online" if rt.online_at else "loading_map")

    # ================================================================== RCON
    def rcon(self, sid: str, command: str, timeout: float = 10.0) -> str:
        rt = self._rt(sid)
        if not rt.is_running():
            raise RconConnectionError("server is not running")
        return rt.rcon(command, timeout=timeout)

    def broadcast(self, sid: str, text: str) -> None:
        text = re.sub(r"[\r\n\x00]+", " ", str(text)).strip()
        if not text:
            raise ValueError("empty message")
        self.rcon(sid, "Broadcast " + text)

    def save_world(self, sid: str, timeout: float = 120.0) -> bool:
        try:
            return "world saved" in self.rcon(sid, "SaveWorld", timeout=timeout).lower()
        except RconError:
            return False

    # ================================================================== config → INI
    def apply_config(self, sid: str) -> list[str]:
        """Write the install's INIs (catalog settings, admin pw/RCON, cluster transfer) – only while all servers of
        the install are stopped (ASA rewrites GUS on shutdown). Returns warning strings (i18n keys or texts)."""
        cfg = self._cfg()
        srv = cs.find(cfg, "servers", sid)
        inst = cs.find(cfg, "installs", srv["install_id"])
        members = self._servers_of_install(inst["id"], cfg)
        running = [m for m in members if self._rt(m["id"]).pid]
        if running and inst.get("raw_ini_guard", True):
            for m in running:
                rt = self._rt(m["id"])
                rt.needs_restart = True
                rt.mark_dirty()
            return ["warn.ini_deferred_running"]
        cat = services.catalog
        fn = getattr(cat, "write_install_ini", None) if cat is not None else None
        if not callable(fn):
            return ["warn.settings_service_unavailable"]
        try:
            res = fn(inst, members, cfg.get("clusters", []), force=False)
        except Exception as e:  # noqa: BLE001
            _log.exception("write_install_ini failed")
            return [f"warn.ini_write_failed: {e}"]
        return [str(w) for w in (res or [])]

    # ================================================================== installs / SteamCMD
    def install(self, iid: str) -> Job:
        self._install(iid)
        running = [s for s in self._servers_of_install(iid) if self._rt(s["id"]).pid]
        if running:
            raise ManagerError(409, "install_in_use", "error.install_in_use",
                               servers=", ".join(s["name"] for s in running))
        return self._submit_install(iid, "install", lambda j: self._install_flow(j, iid), dedupe=("install",))

    def update(self, iid: str, countdown_min: float = 0, validate: bool = False, reason: str = "user") -> Job:
        """Update (or validate/repair) one install. Running servers are stopped (countdown), updated and started
        again in order. Never touches files of a running server."""
        self._install(iid)
        kind = "validate" if validate else "update"
        return self._submit_install(iid, kind, lambda j: self._orchestrate(
            j, [iid], countdown_min=countdown_min, validate=validate, reason=reason, check_latest=False,
            backup=True), dedupe=(kind, "autopilot"))

    def validate(self, iid: str, countdown_min: float = 0, reason: str = "user") -> Job:
        return self.update(iid, countdown_min=countdown_min, validate=True, reason=reason)

    def autopilot_update(self, iid: str, reason: str = "schedule", countdown_min: Optional[float] = None,
                         force: bool = False, *, automatic: str = "", require_empty: bool = False) -> Job:
        """Patch day: check → countdown → save → stop → backup → update (+ build guard) → start in order →
        verify online → notify; restore the previous state where possible on failure."""
        self._install(iid)

        def run(j: Job) -> dict:
            return self._orchestrate(j, self._cluster_installs([iid]), countdown_min=countdown_min, validate=False,
                                     reason=reason, check_latest=not force, backup=True,
                                     automatic=automatic, require_empty=require_empty)
        return self._submit_install(iid, "autopilot", run, dedupe=("autopilot", "update", "validate"))

    def _cluster_installs(self, iids: list) -> list:
        """iids + installs of all cluster mates of servers on them (version parity)."""
        return maintenance.affected(self._cfg()["servers"], iids)

    def _confirm_empty(self, sids):
        for sid in sids:
            try:
                reply = self.rcon(sid, "ListPlayers", timeout=8)
            except (RconError, ValueError):
                reply = ""
            if (reply or "").strip().casefold() != "no players connected":
                raise JobFailed("Player check no longer confirms an empty server.", "error.occupancy_changed")

    def _guard_automatic(self, requested, mode, only_empty, *, final=False):
        servers = self._cfg()["servers"]
        ids = maintenance.affected(servers, [requested[0]])
        rows = maintenance.scope(self, servers, requested[0], is_busy=False)
        status = maintenance.decision(rows, scheduled=mode == "schedule", only_empty=only_empty)
        if set(ids) != set(requested) or status != "ready":
            raise JobFailed("Maintenance policy or server state changed.", "error.maintenance_changed")
        if final and (only_empty or maintenance.requires_empty(rows)):
            self._confirm_empty(r["id"] for r in rows if r["running"])
        return only_empty or maintenance.requires_empty(rows)

    def _install_flow(self, job: Job, iid: str) -> dict:
        self._mark_install(iid, job, "installing")
        try:
            if any(self._rt(s["id"]).is_running() for s in self._servers_of_install(iid)):
                raise JobFailed("Server running on this installation.", "error.install_in_use")
            return self._steam_update(job, iid, validate=True, prange=(0, 100))
        finally:
            self._unmark_install(iid, job)

    def _claim_installs(self, iids: list, job: Job) -> None:
        with self._lock:
            for iid in iids:
                self._require_unreserved(iid)
                if iid in self._settings_writers:
                    raise JobFailed("Settings are being saved.", "error.install_busy")
                owner = self._install_busy.get(iid)
                if owner is not None and owner is not job and owner.finished is None:
                    raise JobFailed("Installation already in use.", "error.install_busy")
            for iid in iids:
                self._install_busy[iid] = job

    def _mark_install(self, iid: str, job: Job, state: Optional[str]) -> None:
        self._claim_installs([iid], job)
        with self._lock:
            if state:
                self._install_ops[iid] = {"state": state, "job": job}
        self._publish_install(iid)

    def _unmark_install(self, iid: str, job: Job) -> None:
        with self._lock:
            if self._install_busy.get(iid) is job:
                del self._install_busy[iid]
            op = self._install_ops.get(iid)
            if op and op["job"] is job:
                del self._install_ops[iid]
        for s in self._servers_of_install(iid):
            rt = self._rt(s["id"])
            if not rt.pid and rt.state in ("installing", "updating"):
                rt.set_state("stopped", publish=False)
        self._publish_install(iid)

    # ------------------------------------------------------------------ steamcmd runner
    def _steam_cmd(self) -> tuple:
        sdir = self.steamcmd_dir()
        if self.sim:
            sdir.mkdir(parents=True, exist_ok=True)
            pre = self.helper_command("fake_steamcmd.py")
            return steam_mod.SteamCmd(pre[0], workdir=str(sdir)), pre[1:] + [f"-simstate={sdir}"]
        exe = sdir / ("steamcmd.exe" if IS_WINDOWS else "steamcmd.sh")
        return steam_mod.SteamCmd(str(exe), workdir=str(sdir)), []

    def _ensure_steamcmd(self, job: Job, prange: tuple) -> None:
        p0, p1 = prange
        if self.sim:
            return
        if not IS_WINDOWS:
            raise JobFailed("Installing the ASA server needs Windows (SteamCMD for Windows).",
                            "error.steamcmd_windows_only")
        sdir = self.steamcmd_dir()
        exe = sdir / "steamcmd.exe"
        if exe.exists():
            return
        job.update(progress=p0, step="job.step.downloading_steamcmd", message="Downloading SteamCMD…")
        sdir.mkdir(parents=True, exist_ok=True)
        last_err, data = None, None
        for url in STEAMCMD_URLS:
            for attempt in range(3):
                try:
                    data = _download(url, timeout=30, max_bytes=50 * 1024 * 1024,
                                     progress=lambda f: job.update(progress=p0 + (p1 - p0) * 0.6 * f))
                    with zipfile.ZipFile(io.BytesIO(data)) as zf:
                        if "steamcmd.exe" not in [n.lower() for n in zf.namelist()]:
                            raise ValueError("steamcmd.exe missing in archive")
                    break
                except Exception as e:  # noqa: BLE001
                    last_err, data = e, None
                    if job.cancelled():
                        raise JobCancelled() from None
                    time.sleep(2 * (attempt + 1))
            if data:
                break
        if not data:
            raise JobFailed(f"SteamCMD could not be downloaded: {last_err}", "error.steamcmd_download_failed",
                            error=str(last_err))
        tmpdir = Path(tempfile.mkdtemp(prefix="steamcmd-", dir=str(sdir.parent)))
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for m in zf.infolist():
                    name = m.filename.replace("\\", "/")
                    if name.startswith("/") or ".." in name.split("/") or ":" in name:
                        continue
                    zf.extract(m, tmpdir)
            for p in tmpdir.iterdir():
                os.replace(p, sdir / p.name)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        job.update(progress=p0 + (p1 - p0) * 0.7, step="job.step.updating_steamcmd",
                   message="SteamCMD is updating itself (first start)…")
        sc, pre = self._steam_cmd()
        self._steam_active = sc

        def ev(e):
            if e.get("kind") == "selfupdate" and e.get("percent") is not None:
                job.update(progress=p0 + (p1 - p0) * (0.7 + 0.3 * e["percent"] / 100))
        try:
            sc.run(pre + ["+quit"], on_event=ev, timeout=1200, idle_timeout=300, retries=2, retry_delay=3)
        finally:
            self._steam_active = None
        if not exe.exists():
            raise JobFailed("SteamCMD could not be set up.", "error.steamcmd_setup_failed")

    def _steam_update(self, job: Job, iid: str, *, validate: bool, prange: tuple, guard_retry: bool = True) -> dict:
        """SteamCMD app_update for one install with real progress + ETA, verification and build-version guard."""
        p0, p1 = prange
        inst = self._install(iid)
        if not str(inst.get("path") or "").strip():
            raise JobFailed("No installation folder is set.", "error.install_path_missing")
        root = Path(str(inst["path"]))
        self._check_install_mode(root, job=True)
        self._check_install_path(root, first=not (root / "steamapps").exists())
        before = steam_mod.read_app_manifest(root)
        old_build = before.buildid if before else None
        branch = inst.get("branch") or "public"
        with self._steam_lock:                   # one SteamCMD at a time (shared steamcmd folder)
            job.check_cancel()
            self._ensure_steamcmd(job, (p0, p0 + (p1 - p0) * 0.1))
            job.check_cancel()
            res = self._run_app_update(job, root, branch, validate, (p0 + (p1 - p0) * 0.1, p0 + (p1 - p0) * 0.92))
        if res.cancelled or job.cancelled():
            raise JobCancelled()
        if not res.ok:
            key, params = _steam_error(res)
            raise JobFailed(f"SteamCMD failed: {params.get('detail', '')}", key, **params)
        job.update(progress=p0 + (p1 - p0) * 0.94, step="job.step.verifying_install",
                   message="Checking the installed files…")
        man = steam_mod.read_app_manifest(root)
        exe = root.joinpath(*inst_mod.EXE_REL)
        if man is None or man.buildid is None or not exe.exists() or man.update_pending:
            raise JobFailed("The installation could not be verified (server files missing or unfinished).",
                            "error.install_verify_failed", path=str(root))
        # build-version guard (audit 11 #2): SteamCMD sometimes reports success without updating
        latest = self._latest_build(branch, force=True)
        check = {"at": time.time(), "installed": str(man.buildid), "latest": str(latest) if latest else None,
                 "ok": latest is None or int(latest) <= int(man.buildid), "repaired": False}
        if not check["ok"] and guard_retry:
            _log.warning("install %s: build %s after update but Steam has %s – retrying with validate",
                         iid, man.buildid, latest)
            job.update(step="job.step.repairing_stale_build",
                       message="The update did not arrive – repairing the installation…")
            with self._steam_lock:
                job.check_cancel()
                res2 = self._run_app_update(job, root, branch, True, (p0 + (p1 - p0) * 0.5, p0 + (p1 - p0) * 0.92))
            if res2.cancelled or job.cancelled():
                raise JobCancelled()
            if not res2.ok:
                key, params = _steam_error(res2)
                raise JobFailed(f"SteamCMD validation failed: {params.get('detail', '')}", key, **params)
            man = steam_mod.read_app_manifest(root)
            if man is None or man.buildid is None or not exe.exists() or man.update_pending:
                raise JobFailed("Repaired installation incomplete.", "error.install_verify_failed", path=str(root))
            check.update(installed=str(man.buildid), repaired=True, ok=int(man.buildid) >= int(latest))
        self._build_check[iid] = check
        new_build = str(man.buildid)

        def mut(cfg):
            i = cs.find(cfg, "installs", iid)
            i["buildid"] = new_build
            i["updated_at"] = int(time.time())
        self.store.update(mut, changed=["installs"])
        self._update_cache[iid] = {"installed": new_build, "latest": str(latest) if latest else new_build,
                                   "update_available": not check["ok"], "checked_at": time.time(),
                                   "reason": "updated" if check["ok"] else "stale_build"}
        self._publish_install(iid)
        if not check["ok"]:
            raise JobFailed("The server is still on an old build although Steam has a newer one.",
                            "error.update_stale_build", installed=check["installed"], latest=str(latest))
        job.update(progress=p1, step="job.step.install_done", message="Server files are up to date.")
        log_event(f"Game files {'installed' if old_build is None else 'updated'}: build {old_build} → {new_build}.")
        return {"old_buildid": str(old_build) if old_build else None, "new_buildid": new_build,
                "already_up_to_date": bool(res.already_up_to_date), "build_check": check}

    def _run_app_update(self, job: Job, root: Path, branch: str, validate: bool, prange: tuple):
        p0, p1 = prange
        sc, pre = self._steam_cmd()
        args = pre + ["+force_install_dir", str(root), "+login", "anonymous", "+app_update", str(inst_mod.ASA_APPID)]
        if branch and branch != "public":
            args += ["-beta", branch]
        if validate:
            args.append("validate")
        args.append("+quit")
        phases = {0x3: (0.0, 0.02, "job.step.preparing"), 0x11: (0.02, 0.06, "job.step.preallocating"),
                  0x61: (0.06, 0.88, "job.step.downloading"), 0x5: (0.88, 0.96, "job.step.verifying"),
                  0x81: (0.88, 0.96, "job.step.verifying"), 0x101: (0.96, 1.0, "job.step.committing")}
        rate = {"t": None, "b": 0, "bps": None}

        def ev(e: dict) -> None:
            k = e.get("kind")
            if k == "progress":
                lo, hi, step = phases.get(e["state"], (0.06, 0.88, "job.step.downloading"))
                frac = lo + (hi - lo) * e["percent"] / 100.0
                eta = None
                if e["state"] == 0x61 and e.get("total"):
                    now = time.monotonic()
                    # Windows can flush many old SteamCMD lines in a single pipe read.
                    # Accumulate bytes across the burst instead of timing adjacent lines.
                    if rate["t"] is None or e["done"] < rate["b"]:
                        rate.update(t=now, b=e["done"], bps=None)
                    elif now - rate["t"] >= 1.0:
                        bps = (e["done"] - rate["b"]) / (now - rate["t"])
                        rate["bps"] = bps if rate["bps"] is None else 0.7 * rate["bps"] + 0.3 * bps
                        rate["t"], rate["b"] = now, e["done"]
                    if rate["bps"]:
                        eta = max(0.0, (e["total"] - e["done"]) / rate["bps"])
                    job.result = {"bytes_done": e["done"], "bytes_total": e["total"],
                                  "rate_bps": int(rate["bps"]) if rate["bps"] else None, "phase": e["phase"]}
                gb = f" {e['done'] / 1e9:.1f} / {e['total'] / 1e9:.1f} GB" if e.get("total") else ""
                job.update(progress=p0 + (p1 - p0) * frac, step=step,
                           message=f"{str(e['phase']).capitalize()} {e['percent']:.0f}%{gb}", eta_s=eta)
            elif k == "selfupdate":
                job.update(step="job.step.updating_steamcmd", message="SteamCMD is updating itself…")
            elif k == "retry":
                job.update(message=f"Retrying (attempt {e.get('attempt')})…")
            elif k == "error":
                log_event(f"SteamCMD: {e.get('message')}", level="warn")
        self._steam_active = sc
        stop_watch = threading.Event()

        def watch_cancel():
            while not stop_watch.wait(0.5):
                if job.cancelled():
                    sc.cancel()
                    return
        threading.Thread(target=watch_cancel, daemon=True).start()
        try:
            kw = {"retry_delay": 1.0} if self.sim else {}
            return sc.run(args, on_event=ev, expect_success=True, retries=2, **kw)
        finally:
            stop_watch.set()
            self._steam_active = None
            job.result = None

    def _check_install_path(self, root: Path, first: bool) -> None:
        s = str(root)
        if any(c in s for c in ('"', "?", "*", "<", ">", "|")):
            raise JobFailed("The installation folder contains characters Windows/SteamCMD cannot use.",
                            "error.install_path_invalid", path=s)
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe = root / f".asm-write-test-{os.getpid()}"
            probe.write_text("ok", encoding="ascii")
            probe.unlink()
        except OSError as e:
            raise JobFailed("The installation folder is not writable.", "error.install_path_unwritable",
                            path=s, error=str(e)) from e
        if not self.sim:
            du = winproc.disk_usage(root)
            need = MIN_FREE_GB_INSTALL if first else MIN_FREE_GB_UPDATE
            if du and du.get("free_gb", 1e9) < need:
                raise JobFailed("Not enough free disk space.", "error.disk_space_low",
                                free_gb=du["free_gb"], need_gb=need, path=s)
        if "onedrive" in s.lower():
            toast("warn", "warn.install_path_onedrive", "The folder is inside OneDrive – 15 GB would be synced.",
                  path=s)
        if not s.isascii():
            toast("warn", "warn.install_path_non_ascii",
                  "The folder name has special characters; SteamCMD may have trouble with them.", path=s)

    # ------------------------------------------------------------------ update check
    def _get_resolver(self) -> steam_mod.LatestBuildResolver:
        if self._resolver is None:
            if self.sim:
                self._resolver = steam_mod.LatestBuildResolver(http_get=self._sim_http_get, ttl=2.0,
                                                               order=("steamcmd_net",))
            else:
                sc_exe = str(self.steamcmd_dir() / ("steamcmd.exe" if IS_WINDOWS else "steamcmd.sh"))
                kw = {"http_get": self.http_get} if self.http_get else {}
                self._resolver = steam_mod.LatestBuildResolver(steamcmd_exe=sc_exe, ttl=600.0, **kw)
        return self._resolver

    def _sim_http_get(self, url, timeout=15, **kw):
        try:
            b = (self.steamcmd_dir() / "latest_buildid").read_text(encoding="utf-8").strip() or "27369476"
        except OSError:
            b = "27369476"
        return 200, {"status": "success", "data": {str(inst_mod.ASA_APPID): {"depots": {"branches": {
            "public": {"buildid": b, "timeupdated": str(int(time.time()))}}}}}}

    def _latest_build(self, branch: str = "public", force: bool = False) -> Optional[int]:
        try:
            r = self._get_resolver().latest(branch or "public", force=force)
        except Exception:  # noqa: BLE001
            _log.exception("latest build lookup failed")
            return None
        try:
            return int(r["buildid"]) if r and r.get("buildid") is not None else None
        except (TypeError, ValueError):
            return None

    def update_check(self, iid: str, force: bool = False) -> dict:
        """{installed, latest, update_available, checked_at, reason} – never downloads, never raises for Steam."""
        inst = self._install(iid)
        cached = self._update_cache.get(iid)
        if cached and not force and time.time() - cached.get("checked_at", 0) < 60:
            return dict(cached)
        man = steam_mod.read_app_manifest(inst["path"]) if inst.get("path") else None
        latest = self._latest_build(inst.get("branch") or "public", force=force)
        installed = man.buildid if man else None
        if man is None:
            avail, reason = None, "not_installed"
        elif man.update_pending or not man.healthy:
            avail, reason = True, "manifest_state"
        elif latest is None:
            avail, reason = None, "latest_unknown"
        else:
            # A cached directory can lag the build SteamCMD has just verified.
            avail = int(latest) > int(installed)
            reason = "update_available" if avail else "up_to_date"
        res = {"installed": str(installed) if installed is not None else None,
               "latest": str(latest) if latest is not None else None, "update_available": avail,
               "checked_at": time.time(), "reason": reason}
        prev = self._update_cache.get(iid) or {}
        self._update_cache[iid] = res
        if installed is not None and str(installed) != str(inst.get("buildid")):
            _safe(self.store.update, lambda c: cs.find(c, "installs", iid).__setitem__("buildid", str(installed)),
                  changed=["installs"])
        if prev.get("update_available") != avail or prev.get("latest") != res["latest"]:
            self._publish_install(iid)
        if avail and (iid, res["latest"]) not in self._notified_builds:
            self._notified_builds.add((iid, res["latest"]))
            for s in self._servers_of_install(iid):
                self._emit("update_available", s["id"], {"install_id": iid, "installed": res["installed"],
                                                         "latest": res["latest"]})
        return dict(res)

    # ------------------------------------------------------------------ orchestrated update (patch day)
    def _orchestrate(self, job: Job, iids: list, *, countdown_min: Optional[float], validate: bool,
                     reason: str, check_latest: bool, backup: bool, automatic: str = "",
                     require_empty: bool = False, review=None) -> dict:
        from . import operations
        requested = tuple(iids)
        if automatic:
            self._guard_automatic(requested, automatic, require_empty)
        cfg = self._cfg()
        insts = {i: cs.find(cfg, "installs", i) for i in iids}
        warnings: list[dict] = []
        job.update(progress=1, step="job.step.checking_update", message="Checking for a new server build…")
        old_builds = {}
        for i, inst in insts.items():
            man = steam_mod.read_app_manifest(inst["path"]) if inst.get("path") else None
            old_builds[i] = man.buildid if man else None
        if check_latest:
            latest = self._latest_build(insts[iids[0]].get("branch") or "public", force=True)
            if latest is None:
                job.update(progress=100, step="job.step.latest_unknown",
                           message="Steam did not answer – will try again later.")
                return {"updated": False, "reason": "latest_unknown"}
            todo = [i for i in iids if old_builds[i] is None or int(old_builds[i]) < latest]
            if not todo:
                for i in iids:
                    self._update_cache[i] = {"installed": str(old_builds[i]), "latest": str(latest),
                                             "update_available": False, "checked_at": time.time(),
                                             "reason": "up_to_date"}
                job.update(progress=100, step="job.step.up_to_date", message="Everything is up to date.")
                return {"updated": False, "reason": "up_to_date", "latest": str(latest)}
            iids = todo
        servers = [s for s in cfg["servers"] if s.get("install_id") in iids]
        running = [s["id"] for s in servers if self._rt(s["id"]).is_running()]
        # Freeze the promised backup set. A disappearing world must fail backup,
        # even if it vanishes in the narrow gap between the last check and stop.
        required = {s["id"] for s in servers if backup and (s.get("backup") or {}).get("before_update", True)
                    and (s["id"] in running or ServerPaths.build(s, insts[s["install_id"]]).save_dir.exists())}
        if required and services.backups is None:
            raise JobFailed("The configured pre-update backup is unavailable.", "error.update_backup_unavailable")
        with self._lock:
            if (any(self._queue(s["id"]).busy() for s in servers)
                    or any(self._background_ops.get(i) or i in self._settings_writers for i in iids)):
                raise JobFailed("Installation in use.", "error.install_busy")
            self._claim_installs(iids, job)
            if set(running) != {s["id"] for s in servers if self._rt(s["id"]).is_running()}:
                for i in iids:
                    self._unmark_install(i, job)
                raise JobFailed("Servers changed.", "error.maintenance_changed")
        stopped_by_us: list[str] = []
        try:
            parent = getattr(job, "parent", job)
            parent.phases = ["checking"]
            if running:
                if countdown_min is None or countdown_min > 0:
                    parent.phases.append("countdown")
                parent.phases.extend(["saving", "stopping"])
            if required:
                parent.phases.append("backup")
            parent.phases.append("updating")
            if running:
                parent.phases.append("starting")
            parent.phases.append("complete")
            job.check_cancel()
            if review:
                operations.recheck(self, requested, *review)
            if running:
                # 1) countdown (shared end time for all affected running servers)
                cd = countdown_min
                if cd is None:
                    cd = max([int((s.get("auto_update") or {}).get("countdown_min") or 0)
                              for s in servers if s["id"] in running] or [0])
                online = [s for s in running if self._rt(s).online_at is not None]
                if cd and cd > 0 and online:
                    self._countdown(job, online, cd, "update", reason, (2, 20))
                if review:
                    operations.recheck(self, requested, *review)
                if automatic:
                    require_empty = self._guard_automatic(requested, automatic, require_empty, final=True)
                elif require_empty:
                    self._confirm_empty(running)
                # 2) SaveWorld on all, then 3) DoExit on all (two-stage stop)
                job.update(progress=21, step="job.step.saving_world", message="Saving all worlds…")
                saved = self._parallel(running, lambda sid: self.save_world(sid, timeout=120))
                job.check_cancel()
                if any(saved.get(sid) is not True for sid in running):
                    raise JobFailed("SaveWorld was not confirmed.", "error.stop_rcon_unreachable")
                if review:
                    operations.recheck(self, requested, *review)
                if automatic:
                    require_empty = self._guard_automatic(requested, automatic, require_empty, final=True)
                elif require_empty:
                    self._confirm_empty(running)
                job.update(progress=24, step="job.step.stopping_servers", message="Stopping the servers…")
                stop_jobs = {sid: self._submit(sid, "stop", lambda j, s=sid: self._do_stop(
                    j, s, 0, reason, False, restarting=True, hold="updating", skip_save=True, require_empty=require_empty),
                    install_owner=job)
                    for sid in running}
                failed = []
                for sid, sj in stop_jobs.items():
                    if self._wait(sj, 420) != "done" or self._rt(sid).is_running():
                        failed.append(sid)
                    else:
                        stopped_by_us.append(sid)
                if failed:
                    names = ", ".join(self._name(s) for s in failed)
                    raise JobFailed(f"Could not stop {names} safely – update aborted, nothing changed.",
                                    "error.update_stop_failed", servers=names)
            # 4) safety backups (cold – the servers are stopped)
            if backup:
                self._pre_update_backups(job, servers, insts, required, reason, warnings, stopped_by_us)
            # 5) update each install (sequential, one SteamCMD at a time)
            results = {}
            for k, i in enumerate(iids):
                job.check_cancel()
                self._mark_install(i, job, "updating")
                try:
                    results[i] = self._steam_update(job, i, validate=validate,
                                                    prange=(33 + 50 * k / len(iids), 33 + 50 * (k + 1) / len(iids)))
                except (JobFailed, JobCancelled) as e:
                    exe_ok = all(Path(str(insts[x].get("path") or "")).joinpath(*inst_mod.EXE_REL).exists()
                                 for x in iids)
                    restarted = self._restart_servers(job, stopped_by_us, reason, "restore") if exe_ok else []
                    missing = [s for s in stopped_by_us if s not in restarted]
                    stopped_by_us = []
                    for s in servers:
                        iid = s["install_id"]
                        resumed = s["id"] in restarted
                        installed = self.runtime(s["id"]).get("buildid") if resumed else None
                        self._emit("update_failed", s["id"], {"install_id": iid, "failed_install_id": i,
                                                              "error": str(e), "key": getattr(e, "key", None),
                                                              "restarted": resumed,
                                                              "restarted_old_build": bool(installed) and
                                                              str(installed) == str(old_builds.get(iid))})
                    if missing:
                        raise JobFailed("Update failed and not all servers recovered.", "error.maintenance_recovery",
                                        servers=", ".join(self._name(s) for s in missing)) from e
                    if not isinstance(e, JobCancelled):
                        toast("error", "toast.update_failed_restarted" if restarted else "toast.update_failed",
                              "The update failed ({error})." + (" At least one server restarted. Check each server’s build."
                                                                if restarted else ""), error=str(e))
                    raise
                with self._lock:
                    op = self._install_ops.get(i)
                    if op and op["job"] is job:
                        del self._install_ops[i]
            # 6) cluster parity
            builds = sorted({r["new_buildid"] for r in results.values()})
            if len(builds) > 1:
                warnings.append({"key": "warn.cluster_build_mismatch", "params": {"builds": ", ".join(builds)}})
            # Recovery is mandatory after touching game files. A late cancellation
            # may prevent the next independent group but cannot strand this one.
            # 7) start what was running, in order, wait online, cluster start gap
            failed_start = self._restart_servers(job, stopped_by_us, reason, "after_update", prange=(84, 99),
                                                 want_failures=True)
            stopped_by_us = []
            new = builds[-1] if builds else None
            old = next((str(b) for b in old_builds.values() if b), None)
            for s in servers:
                iid = s["install_id"]
                self._emit("updated", s["id"], {"install_id": iid,
                                                "old_buildid": str(old_builds[iid]) if old_builds[iid] else None,
                                                "new_buildid": results[iid]["new_buildid"], "reason": reason,
                                                "online": s["id"] in running and s["id"] not in failed_start,
                                                "was_running": s["id"] in running})
            if failed_start:
                names = ", ".join(self._name(s) for s in failed_start)
                toast("error", "toast.update_not_online", "Updated to build {new}, but {servers} did not come "
                      "back online. Check logs and available backups.", new=new, servers=names)
                raise JobFailed(f"Updated, but {names} did not come back online.", "error.update_not_online",
                                servers=names, new=new)
            if old != new:
                toast("success", "toast.update_done", "Update finished: build {old} → {new}.", old=old, new=new)
            job.update(progress=100, step="job.step.update_done", message=f"Server build {new} is installed.")
            return {"updated": old != new, "old_buildid": old, "new_buildid": new, "installs": results,
                    "servers_restarted": running, "warnings": warnings}
        finally:
            try:
                if stopped_by_us:
                    resumed = self._restart_servers(job, stopped_by_us, reason, "restore")
                    missing = [s for s in stopped_by_us if s not in resumed]
                    if missing:
                        raise JobFailed("Could not recover every stopped server.", "error.maintenance_recovery",
                                        servers=", ".join(self._name(s) for s in missing))
            finally:
                # The claim must cover recovery too, including a cancelled SteamCMD job.
                with self._lock:
                    for i in iids:
                        if self._install_busy.get(i) is job:
                            del self._install_busy[i]
                        op = self._install_ops.get(i)
                        if op and op["job"] is job:
                            del self._install_ops[i]
                for s in servers:
                    rt = self._rt(s["id"])
                    if not rt.pid and rt.state in ("updating", "restarting", "installing"):
                        rt.set_state("stopped")

    def _pre_update_backups(self, job: Job, servers: list, insts: dict, required, reason: str,
                            warnings: list, stopped_by_us: list) -> None:
        bsvc = services.backups
        targets = [s for s in servers if (s.get("backup") or {}).get("before_update", True)
                   and (s["id"] in required or ServerPaths.build(s, insts[s["install_id"]]).save_dir.exists())]
        if not targets:
            return
        if bsvc is None:
            raise JobFailed("The configured pre-update backup is unavailable.", "error.update_backup_unavailable")
        for n, s in enumerate(targets):
            job.update(progress=26 + 6 * n / len(targets), step="job.step.backup", message=f"Backing up {s['name']}…")
            try:
                fn = getattr(bsvc, "create_sync", None)
                if callable(fn):
                    fn(s["id"], label="pre-update", reason=reason)
                else:
                    bj = bsvc.create(s["id"], label="pre-update", reason=reason)
                    if hasattr(bj, "wait"):
                        bj.wait(1800)
                        if getattr(bj, "state", "done") != "done":
                            raise RuntimeError(getattr(bj, "error", None) or "backup failed")
            except Exception as e:  # noqa: BLE001
                raise JobFailed(f"The safety backup of {s['name']} failed – update aborted.", "error.update_backup_failed", server=s["name"], error=str(e)) from e

    def _restart_servers(self, job: Job, sids: list, reason: str, why: str, *, ignore_parity: bool = False,
                         prange: tuple = (90, 99), want_failures: bool = False) -> list:
        """Start sids in order (cluster start gap, wait online). Returns started sids (or failures)."""
        if not sids:
            return []
        cfg = self._cfg()
        known = {s["id"]: s for s in cfg["servers"]}
        order = sorted([known[s] for s in sids if s in known],
                       key=lambda s: (s.get("cluster_id") or "", s.get("order", 0), s.get("name", "")))
        ok, failed = [], []
        p0, p1 = prange
        prev_cluster = None
        for n, srv in enumerate(order):
            sid = srv["id"]
            cl = self._cluster(srv.get("cluster_id"))
            if n > 0:
                if cl and cl["id"] == prev_cluster:
                    gap = int(cl.get("start_gap_s", 45))
                else:
                    gap = 10 if any(o.get("install_id") == srv["install_id"] for o in order[:n]) else 0
                if gap > 0:
                    job.update(step="job.step.start_gap", message=f"Waiting {gap} s before the next map…")
                    time.sleep(gap)
            prev_cluster = cl["id"] if cl else None
            job.update(progress=p0 + (p1 - p0) * n / len(order), step="job.step.starting_servers",
                       message=f"Starting {srv['name']}…")
            sj = self._submit(sid, "start", lambda j, s=sid: self._do_start(
                j, s, f"{reason}:{why}", wait_online=True, internal=True, ignore_parity=ignore_parity),
                install_owner=job)
            st = self._wait(sj, ONLINE_TIMEOUT_S + 120)
            (ok if st == "done" else failed).append(sid)
        return failed if want_failures else ok

    @staticmethod
    def _parallel(sids: list, fn: Callable[[str], Any]) -> dict:
        out: dict = {}

        def run(s):
            try:
                out[s] = fn(s)
            except Exception:  # noqa: BLE001
                out[s] = None
        ts = [threading.Thread(target=run, args=(s,), daemon=True) for s in sids]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=300)
        return out

    def _name(self, sid: str) -> str:
        try:
            return self._server(sid).get("name") or sid
        except KeyError:
            return sid

    # ================================================================== cluster actions
    def cluster_action(self, cid: str, action: str, countdown_min: float = 0, reason: str = "user") -> Job:
        cl = self.store.cluster(cid)
        if action not in ("start_all", "stop_all", "restart_all", "update_all"):
            raise ManagerError(400, "bad_action", "error.bad_action", action=action)
        members = [s for s in self.store.servers() if s.get("cluster_id") == cid]
        if not members:
            raise ManagerError(409, "cluster_empty", "error.cluster_empty")
        if action == "update_all":
            iids = list(dict.fromkeys(s["install_id"] for s in members))
            return self._submit_install(iids[0], "update", lambda j: self._orchestrate(
                j, iids, countdown_min=countdown_min, validate=False, reason=reason, check_latest=False,
                backup=True), dedupe=("update", "autopilot"))
        kind = {"start_all": "start", "stop_all": "stop", "restart_all": "restart"}[action]
        job = JOBS.create(kind, cancellable=bool(countdown_min and countdown_min > 0))
        job.cluster_id = cid

        def run(j: Job) -> dict:
            sids = [s["id"] for s in sorted(members, key=lambda s: (s.get("order", 0), s.get("name", "")))]
            running = [s for s in sids if self._rt(s).is_running()]
            res: dict = {"cluster": cl["name"]}
            if action in ("stop_all", "restart_all") and running:
                res["stopped"] = self._stop_many(j, running, countdown_min, reason,
                                                 restarting=action == "restart_all")
            if action in ("start_all", "restart_all"):
                to_start = [s for s in sids if not self._rt(s).is_running()] if action == "start_all" else \
                    (running or sids)
                failed = self._restart_servers(j, to_start, reason, action, prange=(50, 99), want_failures=True)
                res["failed"] = failed
                if failed:
                    names = ", ".join(self._name(s) for s in failed)
                    raise JobFailed("Some maps did not come online: " + names, "error.cluster_start_failed",
                                    servers=names)
            return res
        return self._run_tracked(job, run, [s["id"] for s in members])

    def _stop_many(self, job: Job, sids: list, countdown_min: float, reason: str, restarting: bool) -> list:
        online = [s for s in sids if self._rt(s).online_at is not None]
        if countdown_min and countdown_min > 0 and online:
            self._countdown(job, online, countdown_min, "restart" if restarting else "stop", reason, (0, 30))
        job.update(progress=32, step="job.step.saving_world", message="Saving all worlds…")
        saved = self._parallel(sids, lambda s: self.save_world(s, timeout=120))
        job.check_cancel()
        if any(saved.get(sid) is not True for sid in sids):
            raise JobFailed("SaveWorld was not confirmed.", "error.stop_rcon_unreachable")
        jobs = {s: self._submit(s, "stop", lambda j, x=s: self._do_stop(
            j, x, 0, reason, False if restarting else None, restarting=restarting, skip_save=bool(saved.get(x))))
            for s in sids}
        job.update(progress=36, step="job.step.stopping_servers", message="Stopping all maps…")
        failed = [s for s, sj in jobs.items() if self._wait(sj, 420) != "done"]
        if failed:
            names = ", ".join(self._name(s) for s in failed)
            if restarting:
                self._restart_servers(job, [sid for sid in sids if sid not in failed], reason, "restore")
            raise JobFailed("Some maps could not be stopped safely: " + names, "error.cluster_stop_failed",
                            servers=names)
        return sids

    # ================================================================== CRUD: servers
    def suggest_ports(self, exclude_sid: Optional[str] = None) -> dict:
        return ports_mod.suggest(self._cfg()["servers"], exclude_sid=exclude_sid, check_bind=True)

    def create_server(self, name: str, map_id: str, install: str = "new", *, cluster_id: Optional[str] = None,
                      preset: Optional[str] = None, install_path: Optional[str] = None,
                      session_name: Optional[str] = None, server_password: str = "",
                      player_slots: Optional[int] = None, custom_map: str = "") -> dict:
        name = _clean_name(name, "name")
        map_id = str(map_id or "").strip()
        if map_id == "custom":
            map_id = str(custom_map or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", map_id):
            raise ManagerError(400, "map_invalid", "error.map_invalid", map=map_id)
        patch = {"session_name": (session_name or name)[:63], "server_password": server_password or ""}
        if player_slots is not None:
            patch["player_slots"] = player_slots
        clean, errs = validate_server_patch(patch)
        if errs:
            raise ManagerError(400, "invalid_field", errs[0]["key"], **errs[0]["params"])
        cfg = self._cfg()
        if cluster_id and not any(c["id"] == cluster_id for c in cfg["clusters"]):
            raise ManagerError(404, "cluster_not_found", "error.cluster_not_found")
        ports = ports_mod.suggest(cfg["servers"], check_bind=True)
        new_inst = None
        if install == "new" or not install:
            path = Path(install_path) if install_path else self._unique_install_dir(name, cfg)
            new_inst = self._new_install_obj(path, name, cfg)
            iid = new_inst["id"]
        else:
            if not any(i["id"] == install for i in cfg["installs"]):
                raise ManagerError(404, "install_not_found", "error.install_not_found")
            iid = install
        srv = cs.new_server(name, map_id, iid, ports["game"], ports["rcon"])
        srv.update(clean)
        srv["cluster_id"] = cluster_id or None
        srv["order"] = max([s.get("order", 0) for s in cfg["servers"]] or [0]) + 1
        if any(s.get("install_id") == iid and effective_map(s) == map_id and not s.get("alt_save_dir")
               for s in cfg["servers"]):
            srv["alt_save_dir"] = srv["id"]          # same map twice on one install → own save folder
        out_warn = []
        if preset:
            vals = None
            fn = getattr(services.catalog, "preset_values", None) if services.catalog is not None else None
            if callable(fn) and new_inst is not None:
                try:
                    vals = dict(fn(preset) or {})
                except Exception as e:  # noqa: BLE001
                    out_warn.append({"key": "warn.preset_not_applied", "params": {"error": str(e)}})
            if vals is not None:
                new_inst["settings"].update(vals)
            elif not out_warn:
                out_warn.append({"key": "warn.preset_not_applied", "params": {"error": "shared install"
                                                                              if new_inst is None else
                                                                              "catalog unavailable"}})

        def mut(c):
            if new_inst is not None:
                c["installs"].append(new_inst)
            c["servers"].append(srv)
        self._store_update(mut, ["servers", "installs"] if new_inst else ["servers"])
        self._sync_runtimes()
        self._rt(srv["id"]).publish(force=True)
        return {"server": srv, "install": new_inst or self._install(iid), "created_install": new_inst is not None,
                "warnings": out_warn}

    def _unique_install_dir(self, name: str, cfg: dict) -> Path:
        root = self.default_install_root()
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-")[:32] or "server"
        used = {_norm_path(i.get("path")) for i in cfg["installs"]}
        if not cfg["installs"] and not (root / "server").exists():
            return root / "server"
        for n in range(1, 100):
            p = root / (slug if n == 1 else f"{slug}-{n}")
            if _norm_path(p) not in used and (not p.exists() or not any(p.iterdir())):
                return p
        return root / f"{slug}-{int(time.time())}"

    def _new_install_obj(self, path: Path, name: str, cfg: dict) -> dict:
        s = str(path)
        if not s.strip() or any(c in s for c in ('"', "?", "*", "<", ">", "|", "\n", "\r")):
            raise ManagerError(400, "install_path_invalid", "error.install_path_invalid", path=s)
        if not Path(s).is_absolute():
            raise ManagerError(400, "install_path_invalid", "error.install_path_relative", path=s)
        while len(s) > 3 and s.endswith(("\\", "/")):
            s = s[:-1]
        if any(_norm_path(i.get("path")) == _norm_path(s) for i in cfg["installs"]):
            raise ManagerError(409, "install_exists", "error.install_exists", path=s)
        inst = cs.new_install(s, name=_clean_name(name, "name")[:64])
        self._check_install_mode(Path(s), claim=self.sim)
        man = steam_mod.read_app_manifest(s)
        if man and man.buildid:
            inst["buildid"] = str(man.buildid)
        return inst

    def create_install(self, path: str, name: str = "Installation") -> dict:
        inst = self._new_install_obj(Path(str(path or "")), name, self._cfg())
        self._store_update(lambda c: c["installs"].append(inst), ["installs"])
        return inst

    def delete_install(self, iid: str, delete_files: bool = False) -> dict:
        inst = self._install(iid)
        if delete_files:
            self._check_install_mode(Path(inst["path"]))
        users = self._servers_of_install(iid)
        if users:
            raise ManagerError(409, "install_in_use", "error.install_in_use",
                               servers=", ".join(s["name"] for s in users))
        self._store_update(lambda c: c.__setitem__("installs", [i for i in c["installs"] if i["id"] != iid]),
                           ["installs"])
        job = self._delete_install_files(inst) if delete_files else None
        return {"deleted": iid, "job": job.to_dict() if job else None}

    def _delete_install_files(self, inst: dict) -> Optional[Job]:
        root = Path(str(inst.get("path") or ""))
        if not _looks_like_asa_install(root) or _dangerous_dir(root, self.data_dir):
            _log.warning("refusing to delete %s – does not look like an ASA install", root)
            return None
        job = JOBS.create("delete_files", install_id=inst["id"])

        def run(j: Job) -> dict:
            j.update(progress=None, step="job.step.deleting_files", message="Deleting the server files…")
            self._check_install_mode(root, job=True)
            shutil.rmtree(root, ignore_errors=True)
            return {"path": str(root), "deleted": not root.exists()}
        return JOBS.run(job, run)

    def clone_server(self, sid: str, name: Optional[str] = None) -> dict:
        src = self._server(sid)
        cfg = self._cfg()
        new = copy.deepcopy(src)
        new["id"] = cs.gen_id("s")
        new["name"] = _clean_name(name or f"{src['name']} (Kopie)"[:64], "name")
        sess = name or f"{src.get('session_name') or src['name']} (Kopie)"
        new["session_name"] = sess[:63]
        new["ports"] = ports_mod.suggest(cfg["servers"], check_bind=True)
        new["autostart"] = False
        new["order"] = max([s.get("order", 0) for s in cfg["servers"]] or [0]) + 1
        new["schedules"] = [{**sc, "id": cs.gen_id("j")} for sc in src.get("schedules", [])]
        new["alt_save_dir"] = new["id"]       # same install + same map → own save folder
        if validate_server_patch({"session_name": new["session_name"]})[1]:
            new["session_name"] = new["name"][:63]
        self._store_update(lambda c: c["servers"].append(new), ["servers"])
        self._sync_runtimes()
        self._rt(new["id"]).publish(force=True)
        return new

    def delete_server(self, sid: str, delete_files: bool = False) -> dict:
        srv = self._server(sid)
        rt = self._rt(sid)
        if rt.is_running():
            raise ManagerError(409, "server_running", "error.server_running")
        if self.is_busy(sid):
            raise ManagerError(409, "server_busy", "error.server_busy")
        inst = self._install(srv["install_id"])
        others = [s for s in self._servers_of_install(inst["id"]) if s["id"] != sid]
        paths = self.paths(sid)
        drop_install = bool(delete_files and not others)
        if delete_files:
            self._check_install_mode(paths.root)

        def mut(c):
            c["servers"] = [s for s in c["servers"] if s["id"] != sid]
            if drop_install:
                c["installs"] = [i for i in c["installs"] if i["id"] != inst["id"]]
        self._store_update(mut, ["servers", "installs"] if drop_install else ["servers"])
        with self._lock:
            self._runtimes.pop(sid, None)
            self._queues.pop(sid, None)
        rt.clear_persisted()
        job = None
        if delete_files:
            if drop_install:
                job = self._delete_install_files(inst)
            elif paths.save_dir.exists() and _is_inside(paths.save_dir, paths.saved):
                self._check_install_mode(paths.root)
                shutil.rmtree(paths.save_dir, ignore_errors=True)
        for p in self.logs_dir.glob(f"{sid}-stdout*.log"):
            _safe(p.unlink)
        BUS.publish("runtime", {"id": sid, "deleted": True}, sid)
        return {"deleted": sid, "job": job.to_dict() if job else None}

    def update_server(self, sid: str, patch: dict) -> dict:
        """Validated partial update. Returns {"server", "restart_required", "warnings"}."""
        srv = self._server(sid)
        if not isinstance(patch, dict):
            raise ManagerError(400, "bad_json", "error.bad_json")
        patch = dict(patch)
        admin_pw = patch.pop("admin_password", None)
        clean, errs = validate_server_patch(patch, current=srv)
        if errs:
            raise ManagerError(400, "invalid_field", errs[0]["key"], **errs[0]["params"])
        cfg = self._cfg()
        if clean.get("cluster_id") and not any(c["id"] == clean["cluster_id"] for c in cfg["clusters"]):
            raise ManagerError(404, "cluster_not_found", "error.cluster_not_found")
        if "ports" in clean:
            for p in ports_mod.check_server_ports({**srv, "ports": clean["ports"]}, cfg["servers"], check_bind=False):
                if p["level"] == "error":
                    raise ManagerError(409, "port_conflict", p["key"], **p["params"])
        if admin_pw is not None and not re.fullmatch(r"[A-Za-z0-9_\-.!@#$%^&*+=:,~]{6,64}", str(admin_pw)):
            raise ManagerError(400, "invalid_field", "error.admin_password_invalid")
        running = self.is_running(sid)

        def mut(c):
            s = cs.find(c, "servers", sid)
            for k, v in clean.items():
                if isinstance(v, dict) and isinstance(s.get(k), dict) and k not in ("ports", "overrides"):
                    s[k].update(v)
                else:
                    s[k] = v
            if admin_pw is not None:
                cs.find(c, "installs", s["install_id"])["admin_password"] = str(admin_pw)
            mp = effective_map(s)
            if any(o["id"] != sid and o.get("install_id") == s["install_id"] and effective_map(o) == mp and
                   (o.get("alt_save_dir") or "") == (s.get("alt_save_dir") or "") for o in c["servers"]):
                s["alt_save_dir"] = s.get("alt_save_dir") or sid
        new = self._store_update(mut, ["servers"] + (["installs"] if admin_pw is not None else []))
        restart = running and (any(k in CMDLINE_FIELDS for k in clean) or admin_pw is not None)
        if restart:
            rt = self._rt(sid)
            rt.needs_restart = True
            rt.publish()
        return {"server": cs.find(new, "servers", sid), "restart_required": bool(restart), "warnings": []}

    def _store_update(self, fn, changed):
        try:
            return self.store.update(fn, changed=changed)
        except cs.ConfigError as e:
            raise ManagerError(400, "invalid_config", "error.invalid_config", errors="; ".join(e.errors)) from e

    # ================================================================== CRUD: clusters
    def create_cluster(self, name: str, members: Optional[list] = None, dir: Optional[str] = None) -> dict:
        name = _clean_name(name or "Cluster", "name")
        cfg = self._cfg()
        cl = cs.new_cluster(name, "")
        cl["dir"] = _validate_cluster_dir(str(dir or (self.default_install_root() / "clusters")))
        members = list(members or [])
        for sid in members:
            if not any(s["id"] == sid for s in cfg["servers"]):
                raise ManagerError(404, "server_not_found", "error.server_not_found", server_id=sid)

        def mut(c):
            c["clusters"].append(cl)
            for s in c["servers"]:
                if s["id"] in members:
                    s["cluster_id"] = cl["id"]
        self._store_update(mut, ["clusters", "servers"])
        _safe(Path(cl["dir"]).mkdir, parents=True, exist_ok=True)
        self._mark_restart(members)
        return cl

    def update_cluster(self, cid: str, patch: dict) -> dict:
        self.store.cluster(cid)
        clean, warnings = validate_cluster_patch(patch)

        def mut(c):
            cl = cs.find(c, "clusters", cid)
            for k, v in clean.items():
                if k == "transfer":
                    cl.setdefault("transfer", {}).update(v)
                else:
                    cl[k] = v
        new = self._store_update(mut, ["clusters"])
        self._mark_restart([s["id"] for s in new["servers"] if s.get("cluster_id") == cid])
        return {"cluster": cs.find(new, "clusters", cid), "warnings": warnings}

    def delete_cluster(self, cid: str) -> dict:
        self.store.cluster(cid)
        members = [s["id"] for s in self.store.servers() if s.get("cluster_id") == cid]

        def mut(c):
            c["clusters"] = [x for x in c["clusters"] if x["id"] != cid]
            for s in c["servers"]:
                if s.get("cluster_id") == cid:
                    s["cluster_id"] = None
        self._store_update(mut, ["clusters", "servers"])
        self._mark_restart(members)
        return {"deleted": cid, "members": members,
                "warnings": [{"key": "warn.cluster_left_data_stays", "params": {}}] if members else []}

    def set_cluster_member(self, cid: str, sid: str, add: bool = True) -> dict:
        self.store.cluster(cid)
        self._server(sid)

        def mut(c):
            s = cs.find(c, "servers", sid)
            if add:
                s["cluster_id"] = cid
            elif s.get("cluster_id") == cid:
                s["cluster_id"] = None
        new = self._store_update(mut, ["servers"])
        self._mark_restart([sid])
        return {"server": cs.find(new, "servers", sid),
                "warnings": [] if add else [{"key": "warn.cluster_left_data_stays", "params": {}}]}

    def _mark_restart(self, sids: list) -> None:
        for sid in sids:
            rt = self._runtimes.get(sid)
            if rt and rt.pid:
                rt.needs_restart = True
                rt.publish()

    # ================================================================== first run
    def first_run_setup(self, name: str = "Mein ARK Server", map_id: str = "TheIsland_WP",
                        install_path: Optional[str] = None, start_install: bool = True, **kw) -> dict:
        """Create the default install + server (if none exist yet) and start the installation."""
        if self._cfg()["servers"]:
            srv = self.store.servers()[0]
            out = {"server": srv, "install": self._install(srv["install_id"]), "created_install": False}
        else:
            out = self.create_server(name, map_id, "new", install_path=install_path, **kw)
        job = None
        exe = Path(out["install"]["path"]).joinpath(*inst_mod.EXE_REL)
        if start_install and not exe.exists():
            job = self.install(out["install"]["id"])
        out["job"] = job.to_dict() if job else None
        return out


# ============================================================================================ validation
CMDLINE_FIELDS = {"map", "custom_map", "cluster_id", "ports", "session_name", "player_slots", "server_password",
                  "platforms", "battleye", "mods", "passive_mods", "overrides", "extra_args", "alt_save_dir",
                  "priority", "affinity"}
_SUB_DEFAULTS = {k: v for k, v in cs.new_server("x", "TheIsland_WP", "i").items()
                 if k in ("auto_update", "watchdog", "backup")}
_PATCHABLE = CMDLINE_FIELDS | {"name", "autostart", "order", "auto_update", "watchdog", "backup", "messages_lang",
                               "restart_when_empty"}


def _err(key: str, **params) -> dict:
    return {"key": key, "params": params}


def _clean_name(v: Any, field: str) -> str:
    s = str(v or "").strip()
    if not s or len(s) > 64 or any(ord(c) < 32 for c in s):
        raise ManagerError(400, "invalid_field", "error.name_invalid", field=field)
    return s


def _ids(v, errs) -> Optional[list]:
    out = []
    for m in v:
        mid = str((m.get("id") if isinstance(m, dict) else m) if m is not None else "").strip()
        if not re.fullmatch(r"\d{1,12}", mid):
            errs.append(_err("error.mod_id_invalid", mod=mid))
            return None
        if mid not in out:
            out.append(mid)
    return out


def validate_server_patch(patch: dict, current: Optional[dict] = None) -> tuple:
    """→ (clean values, errors [{key, params}]). Unknown fields are errors (no silent drops)."""
    clean: dict = {}
    errs: list = []
    for k, v in (patch or {}).items():
        if k not in _PATCHABLE:
            errs.append(_err("error.field_not_patchable", field=k))
        elif k == "name":
            s = str(v or "").strip()
            if not s or len(s) > 64 or any(ord(c) < 32 for c in s):
                errs.append(_err("error.name_invalid", field=k))
            else:
                clean[k] = s
        elif k == "session_name":
            s = str(v or "").strip()
            if not s or len(s) > 63 or any(c in s for c in ('?', '"', "\\")) or any(ord(c) < 32 for c in s):
                errs.append(_err("error.session_name_invalid", field=k))
            else:
                clean[k] = s
        elif k == "server_password":
            s = str(v or "")
            if len(s) > 64 or any(c in s for c in ('?', '"', " ")) or any(ord(c) < 32 for c in s):
                errs.append(_err("error.server_password_invalid", field=k))
            else:
                clean[k] = s
        elif k in ("map", "custom_map"):
            s = str(v or "").strip()
            if (k == "map" or s) and not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", s):
                errs.append(_err("error.map_invalid", field=k, map=s))
            else:
                clean[k] = s
        elif k == "cluster_id":
            if v in (None, ""):
                clean[k] = None
            elif isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", v):
                clean[k] = v
            else:
                errs.append(_err("error.cluster_not_found", field=k))
        elif k == "ports":
            if not isinstance(v, dict):
                errs.append(_err("error.port_invalid", field=k))
                continue
            p = dict((current or {}).get("ports") or {})
            for kind in ("game", "rcon"):
                if kind in v:
                    x = v[kind]
                    if not isinstance(x, int) or isinstance(x, bool) or not 1025 <= x <= 65534:
                        errs.append(_err("error.port_invalid", field=f"ports.{kind}", port=x))
                    p[kind] = x
            if p.get("game") is not None and p.get("rcon") in (p.get("game"), (p.get("game") or 0) + 1):
                errs.append(_err("error.port_rcon_equals_game", port=p.get("rcon")))
            clean[k] = p
        elif k == "player_slots":
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 255:
                errs.append(_err("error.slots_invalid", field=k, value=v))
            else:
                clean[k] = v
        elif k == "platforms":
            try:
                clean[k] = inst_mod.platforms_value(v)
            except CmdlineError as e:
                errs.append(_err(e.key, field=k, **e.params))
        elif k in ("battleye", "autostart", "restart_when_empty"):
            if not isinstance(v, bool):
                errs.append(_err("error.bool_expected", field=k))
            else:
                clean[k] = v
        elif k == "mods":
            if not isinstance(v, list) or len(v) > 200:
                errs.append(_err("error.mods_invalid", field=k))
                continue
            ids = _ids(v, errs)
            if ids is not None:
                en = {}
                for m in v:
                    if isinstance(m, dict):
                        en.setdefault(str(m.get("id")).strip(), bool(m.get("enabled", True)))
                clean[k] = [{"id": i, "enabled": en.get(i, True)} for i in ids]
        elif k == "passive_mods":
            if not isinstance(v, list) or len(v) > 200:
                errs.append(_err("error.mods_invalid", field=k))
                continue
            ids = _ids(v, errs)
            if ids is not None:
                clean[k] = ids
        elif k == "overrides":
            if not isinstance(v, dict) or len(v) > 300:
                errs.append(_err("error.overrides_invalid", field=k))
                continue
            ok = {}
            for ok_k, ok_v in v.items():
                if not re.fullmatch(r"[A-Za-z0-9_|./ \-]{1,160}", str(ok_k)) or \
                        not isinstance(ok_v, (bool, int, float, str)) or \
                        (isinstance(ok_v, str) and any(c in ok_v for c in inst_mod.FORBIDDEN_VALUE_CHARS)):
                    errs.append(_err("error.overrides_invalid", field=str(ok_k)))
                    break
                ok[str(ok_k)] = ok_v
            else:
                clean[k] = ok
        elif k == "extra_args":
            s = str(v or "")
            if len(s) > 2000 or any(c in s for c in ("\n", "\r", "\x00")) or s.count('"') % 2:
                errs.append(_err("error.extra_args_invalid", field=k))
            else:
                clean[k] = s.strip()
        elif k == "alt_save_dir":
            s = str(v or "").strip()
            if s and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", s):
                errs.append(_err("error.alt_save_dir_invalid", field=k, value=s))
            else:
                clean[k] = s
        elif k == "order":
            if not isinstance(v, int) or isinstance(v, bool) or not -1000 <= v <= 100000:
                errs.append(_err("error.int_expected", field=k))
            else:
                clean[k] = v
        elif k == "priority":
            if v not in winproc.PRIORITIES:
                errs.append(_err("error.priority_invalid", field=k, value=v))
            else:
                clean[k] = v
        elif k == "affinity":
            if not isinstance(v, list) or not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x < 1024
                                                  for x in v):
                errs.append(_err("error.affinity_invalid", field=k))
            else:
                clean[k] = sorted(set(v))
        elif k == "messages_lang":
            if v not in ("de", "en", "both"):
                errs.append(_err("error.lang_invalid", field=k, value=v))
            else:
                clean[k] = v
        elif k in _SUB_DEFAULTS:
            if not isinstance(v, dict):
                errs.append(_err("error.object_expected", field=k))
                continue
            sub, bad = {}, False
            for kk, vv in v.items():
                if kk not in _SUB_DEFAULTS[k]:
                    errs.append(_err("error.field_not_patchable", field=f"{k}.{kk}"))
                    bad = True
                    break
                dflt = _SUB_DEFAULTS[k][kk]
                if isinstance(dflt, bool):
                    if not isinstance(vv, bool):
                        errs.append(_err("error.bool_expected", field=f"{k}.{kk}"))
                        bad = True
                        break
                elif isinstance(dflt, int):
                    if not isinstance(vv, int) or isinstance(vv, bool) or not 0 <= vv <= 100000:
                        errs.append(_err("error.int_expected", field=f"{k}.{kk}"))
                        bad = True
                        break
                elif isinstance(dflt, str):
                    vv = str(vv)
                    if kk == "dir" and any(c in vv for c in ('"', "?", "\n", "*", "<", ">", "|")):
                        errs.append(_err("error.path_invalid", field=f"{k}.{kk}"))
                        bad = True
                        break
                sub[kk] = vv
            if not bad:
                clean[k] = sub
    return clean, errs


_TRANSFER_BOOLS = ("PreventDownloadSurvivors", "PreventDownloadItems", "PreventDownloadDinos",
                   "PreventUploadSurvivors", "PreventUploadItems", "PreventUploadDinos", "noTributeDownloads",
                   "CrossARKAllowForeignDinoDownloads")
_TRANSFER_INTS = {"TributeCharacterExpirationSeconds": TRANSFER_MAX_EXPIRY,
                  "TributeDinoExpirationSeconds": TRANSFER_MAX_EXPIRY,
                  "TributeItemExpirationSeconds": TRANSFER_MAX_EXPIRY, "MaxTributeDinos": 1000,
                  "MaxTributeItems": 1000, "MinimumDinoReuploadInterval": TRANSFER_MAX_EXPIRY}


def _validate_cluster_dir(d: str) -> str:
    s = str(d or "").strip()
    if not s or any(c in s for c in ('"', "?", "*", "<", ">", "|", "\n", "\r")):
        raise ManagerError(400, "invalid_field", "error.cluster_dir_invalid", dir=s)
    while len(s) > 3 and s.endswith(("\\", "/")):
        s = s[:-1]
    return s


def validate_cluster_patch(patch: dict) -> tuple:
    if not isinstance(patch, dict):
        raise ManagerError(400, "bad_json", "error.bad_json")
    clean: dict = {}
    warnings: list = []
    for k, v in patch.items():
        if k == "name":
            clean[k] = _clean_name(v, "name")
        elif k == "dir":
            clean[k] = _validate_cluster_dir(v)
            if clean[k].startswith(("\\\\", "//")):
                warnings.append(_err("warn.cluster_dir_network", dir=clean[k]))
        elif k == "cluster_id":
            if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", v):
                raise ManagerError(400, "invalid_field", "error.cluster_id_invalid", value=v)
            if v.lower() in ("cluster", "ark", "test", "mycluster", "server", "asa", "myark"):
                warnings.append(_err("warn.cluster_id_common", value=v))
            clean[k] = v
        elif k == "platforms":
            try:
                clean[k] = inst_mod.platforms_value(v)
            except CmdlineError as e:
                raise ManagerError(400, "invalid_field", e.key, **e.params) from e
        elif k == "no_transfer_from_filtering":
            if not isinstance(v, bool):
                raise ManagerError(400, "invalid_field", "error.bool_expected", field=k)
            clean[k] = v
        elif k == "start_gap_s":
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 900:
                raise ManagerError(400, "invalid_field", "error.int_expected", field=k)
            clean[k] = v
        elif k == "transfer":
            if not isinstance(v, dict):
                raise ManagerError(400, "invalid_field", "error.object_expected", field=k)
            t = {}
            for tk, tv in v.items():
                if tk in _TRANSFER_BOOLS:
                    if not isinstance(tv, bool):
                        raise ManagerError(400, "invalid_field", "error.bool_expected", field=f"transfer.{tk}")
                    t[tk] = tv
                elif tk in _TRANSFER_INTS:
                    if not isinstance(tv, int) or isinstance(tv, bool) or not 0 <= tv <= _TRANSFER_INTS[tk]:
                        raise ManagerError(400, "invalid_field", "error.transfer_value_invalid", field=tk,
                                           max=_TRANSFER_INTS[tk])
                    if "Expiration" in tk and tv > 604800:
                        warnings.append(_err("warn.transfer_expiry_long", field=tk, value=tv))
                    if tk == "MaxTributeDinos" and tv > 273:
                        warnings.append(_err("warn.transfer_max_dinos", value=tv))
                    if tk == "MaxTributeItems" and tv > 154:
                        warnings.append(_err("warn.transfer_max_items", value=tv))
                    t[tk] = tv
                else:
                    raise ManagerError(400, "invalid_field", "error.field_not_patchable", field=f"transfer.{tk}")
            clean[k] = t
        else:
            raise ManagerError(400, "invalid_field", "error.field_not_patchable", field=k)
    return clean, warnings


# ============================================================================================ helpers
def _safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception:  # noqa: BLE001
        _log.debug("ignored error in %s", getattr(fn, "__name__", fn), exc_info=True)
        return None


def _rotate(path: Path, keep: int = 3) -> None:
    try:
        if not path.exists() or path.stat().st_size == 0:
            return
        for n in range(keep - 1, 0, -1):
            src = path.with_name(f"{path.stem}.{n}{path.suffix}")
            if src.exists():
                os.replace(src, path.with_name(f"{path.stem}.{n + 1}{path.suffix}"))
        os.replace(path, path.with_name(f"{path.stem}.1{path.suffix}"))
    except OSError:
        _log.debug("log rotation failed for %s", path, exc_info=True)


def _download(url: str, timeout: float, max_bytes: int, progress: Optional[Callable[[float], None]] = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": steam_mod.USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        total = int(r.headers.get("Content-Length") or 0)
        buf = bytearray()
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > max_bytes:
                raise ValueError("download too large")
            if progress and total:
                progress(len(buf) / total)
    return bytes(buf)


_STEAM_CODE_KEYS = {0x202: "error.steam_disk_space", 0x212: "error.steam_disk_space",
                    0x602: "error.steam_files_locked", 0x606: "error.steam_disk_write",
                    0x6: "error.steam_network", 0x402: "error.steam_network", 0x10E: "error.steam_network",
                    0x6A6: "error.steam_corrupt", 0x626: "error.steam_corrupt"}


def _steam_error(res) -> tuple:
    err = res.error or {}
    detail = str(err.get("message") or "")
    code = err.get("code")
    if res.timed_out:
        return "error.steam_timeout", {"detail": detail or "timeout"}
    if code in _STEAM_CODE_KEYS:
        return _STEAM_CODE_KEYS[code], {"detail": detail, "code": hex(code)}
    if "subscription" in detail.lower():
        return "error.steam_no_subscription", {"detail": detail}
    return "error.steam_failed", {"detail": detail or f"exit code {res.returncode}"}


def _norm_path(p: Any) -> str:
    if not p:
        return ""
    s = str(p).replace("/", "\\") if IS_WINDOWS else str(p)
    return os.path.normcase(os.path.normpath(s))


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


def _looks_like_asa_install(root: Path) -> bool:
    return root.is_dir() and ((root / "ShooterGame").is_dir() or (root / "steamapps").is_dir())


def _dangerous_dir(root: Path, data_dir: Path) -> bool:
    try:
        r = root.resolve()
    except OSError:
        return True
    if len(r.parts) <= 2 or r == Path.home().resolve():
        return True
    try:
        Path(data_dir).resolve().relative_to(r)       # never delete a parent of our own data dir
        return True
    except ValueError:
        return False


MANAGER: Optional[Manager] = None
