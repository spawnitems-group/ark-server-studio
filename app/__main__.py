"""Entry point: ``python -m app`` / ``ARK_Server_Studio.exe`` (CORE).

Startup: args → data dir → logging (+ stdio capture in the windowed exe) → single instance (second start opens
the running instance's window and exits) → ConfigStore (v1 migration on first start) → services (each optional;
a missing/broken module is logged + toasted, never fatal) → HTTP server → tray → app window → serve_forever.
Closing Studio saves and stops managed servers before background services exit.

Flags: --debug --minimized --selftest --sim --port N --data-dir P --no-window --no-tray
       --run-tool <script> [args…]  (runs a bundled helper such as tools/fake_asa.py, then exits)
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import logging
import os
import runpy
import secrets
import signal
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

from . import APP_ID, APP_NAME, __version__, events, paths, services, sim_guard, winproc

_log = logging.getLogger("app.main")

# (services attribute, module, class) in construction order (dependencies first)
SERVICE_SPECS: list[tuple[str, str, str]] = [
    ("catalog", "catalog", "SettingsCatalog"),
    ("analyzer", "analyzer", "Analyzer"),
    ("manager", "manager", "Manager"),
    ("mods", "mods", "ModService"),
    ("network", "network", "NetworkService"),
    ("players", "players", "PlayerService"),
    ("logtail", "logtail", "LogTailService"),
    ("backups", "backups", "BackupService"),
    ("scheduler", "scheduler", "SchedulerService"),
    ("watchdog", "watchdog", "Watchdog"),
    ("discord", "discord", "DiscordNotifier"),
    ("doctor", "doctor", "Doctor"),
    ("fleet", "fleet", "FleetService"),
]


# =============================================================================
# arguments / helpers
# =============================================================================
def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="ARK_Server_Studio", description=f"{APP_NAME} {__version__}")
    ap.add_argument("--debug", action="store_true", help="verbose logging (+ console window in the exe)")
    ap.add_argument("--minimized", action="store_true", help="start in the tray only (autostart)")
    ap.add_argument("--selftest", action="store_true", help="start, answer /api/ping, exit 0/1")
    ap.add_argument("--sim", action="store_true", help="simulation mode (fake ASA + fake SteamCMD)")
    ap.add_argument("--port", type=int, default=None, help="preferred HTTP port (default 8501)")
    ap.add_argument("--data-dir", default=None, help="use this data folder")
    ap.add_argument("--no-window", action="store_true", help="do not open the app window")
    ap.add_argument("--no-tray", action="store_true", help="no tray icon")
    return ap.parse_args(argv)


def run_tool(argv: list[str]) -> int:
    """``--run-tool <script> [args…]``: run a bundled helper script (frozen exe has no python.exe)."""
    if not argv:
        return 2
    script = Path(argv[0])
    if not script.is_absolute():
        script = paths.bundle_dir() / script
    if script.resolve() not in {(paths.bundle_dir() / "tools" / name).resolve()
                                for name in ("fake_steamcmd.py", "fake_asa.py")} or not script.is_file():
        sys.stderr and sys.stderr.write(f"tool not found: {script}\n")
        return 2
    old_argv = sys.argv
    sys.argv = [str(script), *argv[1:]]
    try:
        runpy.run_path(str(script), run_name="__main__")
        return 0
    except SystemExit as e:
        code = e.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    finally:
        sys.argv = old_argv


def instance_name(data_dir: Path) -> str:
    """Mutex/lock name: APP_ID for the default data dir, APP_ID-<hash> for others (sim, --data-dir)."""
    try:
        default = paths.user_data_root().resolve()
    except OSError:
        default = paths.user_data_root()
    if Path(data_dir).resolve() == default:
        return APP_ID
    h = hashlib.sha1(str(Path(data_dir).resolve()).lower().encode("utf-8")).hexdigest()[:10]
    return f"{APP_ID}-{h}"


def write_instance_info(data_dir: Path, port: int) -> None:
    from .util import atomic_write_json
    try:
        atomic_write_json(data_dir / "instance.json", {"pid": os.getpid(), "port": port, "started": time.time(),
                                                       "exe": sys.executable, "version": __version__})
    except OSError:
        _log.warning("could not write instance.json", exc_info=True)


def read_instance_info(data_dir: Path) -> Optional[dict]:
    from .util import read_json
    v = read_json(data_dir / "instance.json")
    return v if isinstance(v, dict) else None


def clear_instance_info(data_dir: Path) -> None:
    try:
        info = read_instance_info(data_dir)
        if info and info.get("pid") == os.getpid():
            (data_dir / "instance.json").unlink()
    except OSError:
        pass


def ping(port: int, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/api/ping", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")).get("app") == APP_ID
    except (OSError, ValueError):
        return False


# =============================================================================
# services
# =============================================================================
class MissingDependency(TypeError):
    """A required constructor argument (e.g. `manager`) is not available because that service is missing."""


_SERVICE_PARAMS = {"manager", "mgr", "analyzer", "backups", "catalog", "players", "mods", "network", "store"}


def _construct(cls: Any, pool: dict[str, Any]) -> Any:
    """Instantiate `cls`, filling parameters by name from `pool` (store, manager, sim, data_dir, …)."""
    try:
        sig = inspect.signature(cls)
    except (TypeError, ValueError):
        return cls()
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    for name, p in sig.parameters.items():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        if name in pool and pool[name] is not None:
            if p.kind == p.POSITIONAL_ONLY:
                args.append(pool[name])
            else:
                kwargs[name] = pool[name]
        elif p.default is p.empty:
            if name in _SERVICE_PARAMS:
                raise MissingDependency(f"{cls.__name__} needs '{name}', which is not available")
            raise TypeError(f"{cls.__name__}: no value for required parameter {name!r}")
    return cls(*args, **kwargs)


def _issue(name: str, err: str) -> None:
    issues = getattr(services, "startup_issues", None)
    if issues is None:
        issues = []
        services.startup_issues = issues  # type: ignore[attr-defined]
    issues.append({"service": name, "error": err})
    events.toast("error", "toast.service_failed", f"A part of the app could not start: {name}", service=name)


def wire_services(store: Any, data_dir: Path, sim: bool) -> list[str]:
    """Create all optional services into `app.services`. Returns the names that were created."""
    import importlib
    created: list[str] = []
    services.startup_issues = []  # type: ignore[attr-defined]
    for attr, mod_name, cls_name in SERVICE_SPECS:
        try:
            mod = importlib.import_module(f"{__package__}.{mod_name}")
        except ModuleNotFoundError as e:
            if e.name == f"{__package__}.{mod_name}":
                _log.warning("service module %s not present – feature disabled", mod_name)
                continue
            _log.exception("service module %s failed to import", mod_name)
            _issue(attr, f"{type(e).__name__}: {e}")
            continue
        except Exception as e:  # noqa: BLE001
            _log.exception("service module %s failed to import", mod_name)
            _issue(attr, f"{type(e).__name__}: {e}")
            continue
        cls = getattr(mod, cls_name, None)
        if cls is None:
            _log.error("%s.%s not found", mod_name, cls_name)
            _issue(attr, f"{cls_name} missing")
            continue
        pool = {"store": store, "config_store": store, "manager": services.manager, "mgr": services.manager,
                "sim": sim, "data_dir": data_dir, "data_dir_user": data_dir,
                "data_dir_bundle": paths.bundled_data(), "bundle_dir": paths.bundle_dir(),
                "analyzer": services.analyzer, "backups": services.backups, "catalog": services.catalog,
                "players": services.players, "mods": services.mods, "network": services.network}
        try:
            obj = _construct(cls, pool)
        except MissingDependency as e:
            _log.warning("service %s skipped: %s", attr, e)
            services.startup_issues.append({"service": attr, "error": str(e), "skipped": True})  # type: ignore[attr-defined]
            continue
        except Exception as e:  # noqa: BLE001
            _log.exception("could not create %s", cls_name)
            _issue(attr, f"{type(e).__name__}: {e}")
            continue
        setattr(services, attr, obj)
        if attr == "manager" and hasattr(mod, "MANAGER"):
            mod.MANAGER = obj
        created.append(attr)
        _log.info("service %s ready", attr)
    return created


def start_services(created: list[str]) -> None:
    m = services.manager
    if m is not None and hasattr(m, "start_background"):
        try:
            m.start_background()
        except Exception as e:  # noqa: BLE001
            _log.exception("manager.start_background failed")
            _issue("manager", f"{type(e).__name__}: {e}")
    for attr in created:
        if attr == "manager":
            continue
        svc = getattr(services, attr, None)
        fn = getattr(svc, "start", None)
        if callable(fn):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                _log.exception("%s.start failed", attr)
                _issue(attr, f"{type(e).__name__}: {e}")


def stop_managed_servers(manager, jobs, timeout=600.0) -> bool:
    """Drain work before stopping servers. Never force-terminate a world on window close."""
    deadline = time.monotonic() + timeout
    for job in jobs.list(active_only=True):
        if job.get("cancellable") and job["kind"] in {"install", "update", "validate", "backup_trial", "backup_verify"}:
            jobs.cancel(job["id"])

    def drain():
        while jobs.list(active_only=True):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)
        return True

    if not drain():
        return False
    if manager is None:
        return True
    for rt in manager.runtimes():
        if not rt.get("pid"):
            continue
        sid = rt["id"]
        while manager.runtime(sid).get("state") == "starting":
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)
        job = manager.stop(sid, reason="studio_exit", allow_kill=False)
        if not job.wait(max(0, deadline - time.monotonic())) or job.state != "done":
            return False
    # The exit hook can enqueue an on-stop backup just after the stop job.
    time.sleep(0.75)
    return drain() and not any(rt.get("pid") for rt in manager.runtimes())


def stop_services(created: list[str]) -> None:
    """Stop background services in reverse order, then the manager. Never stops game servers."""
    for attr in reversed(created):
        if attr == "manager":
            continue
        svc = getattr(services, attr, None)
        fn = getattr(svc, "stop", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                _log.exception("%s.stop failed", attr)
    m = services.manager
    if m is not None and hasattr(m, "shutdown"):
        try:
            m.shutdown()
        except Exception:
            _log.exception("manager.shutdown failed")


# =============================================================================
# selftest
# =============================================================================
def selftest(args: argparse.Namespace) -> int:
    """Start on a free port, check /api/ping + /api/bootstrap + index, exit 0/1. No window, no tray."""
    explicit = args.data_dir or tempfile.mkdtemp(prefix="asm-selftest-")
    data_dir = paths.init_data_dir(explicit, sim=args.sim)
    from . import log as applog
    applog.setup_logging(data_dir, debug=args.debug)
    applog.capture_stdio()
    result: dict[str, Any] = {"version": __version__, "data_dir": str(data_dir), "frozen": paths.is_frozen(),
                              "bundle": str(paths.bundle_dir())}
    ok = False
    httpd = None
    try:
        from .config_store import ConfigStore
        from .web import server as web
        sim_guard.check_profile(data_dir, args.sim, claim=True)
        services.store = ConfigStore(data_dir / "config.json", simulation=args.sim)
        services.data_dir = data_dir
        services.sim = bool(args.sim)
        web.load_api_modules()
        result["api_modules"] = {"loaded": web.LOADED_API_MODULES, "failed": web.FAILED_API_MODULES}
        token = secrets.token_urlsafe(24)
        httpd = web.create_server(0, token=token, sim=bool(args.sim), strict_port=True)
        port = httpd.port
        services.http_port = port
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
        result["ping"] = ping(port, timeout=5)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/bootstrap", headers={"X-ASM-Token": token})
        with urllib.request.urlopen(req, timeout=10) as r:
            boot = json.loads(r.read().decode("utf-8"))
        result["bootstrap"] = boot.get("version") == __version__
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
            html = r.read().decode("utf-8", "replace")
        result["index"] = token in html and "asm-token" in html
        result["web_present"] = (paths.resource("web", "index.html")).is_file()
        ok = bool(result["ping"] and result["bootstrap"] and result["index"] and result["web_present"]
                    and not web.FAILED_API_MODULES)
    except Exception as e:  # noqa: BLE001
        result["error"] = f"{type(e).__name__}: {e}"
        _log.exception("selftest failed")
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
    result["ok"] = ok
    line = json.dumps(result)
    _log.info("selftest: %s", line)
    out = sys.__stdout__
    if out is not None:
        try:
            out.write(line + "\n")
            out.flush()
        except (OSError, ValueError):
            pass
    return 0 if ok else 1


# =============================================================================
# main
# =============================================================================
def open_store(data_dir: Path, sim: bool):
    """Keep automatic v1 migration out of the simulator (real paths and credentials)."""
    from .config_store import ConfigStore
    sim_guard.check_profile(data_dir, sim, claim=True)
    return ConfigStore(data_dir / "config.json", migrate_from=[] if sim else paths.v1_config_candidates(),
                       simulation=sim)


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--run-tool":
        return run_tool(argv[1:])
    args = parse_args(argv)
    sim = bool(args.sim or os.environ.get("ASM_SIM") == "1")
    args.sim = sim
    if args.debug and paths.is_frozen():
        winproc.attach_debug_console()
    if args.selftest:
        return selftest(args)

    try:
        data_dir = paths.init_data_dir(args.data_dir, sim=sim)
    except RuntimeError as e:
        winproc.message_box(f"{e}", error=True)
        return 1
    from . import log as applog
    log_file = applog.setup_logging(data_dir, debug=args.debug)
    applog.capture_stdio()
    winproc.set_app_user_model_id()
    winproc.enable_dpi_awareness()
    _log.info("%s %s starting (sim=%s, frozen=%s, data=%s, log=%s)", APP_NAME, __version__, sim,
              paths.is_frozen(), data_dir, log_file)

    inst = winproc.SingleInstance(instance_name(data_dir), lock_dir=data_dir)
    if not inst.acquire():
        info = read_instance_info(data_dir)
        if info and ping(int(info.get("port") or 0)):
            _log.info("already running on port %s – opening its window", info.get("port"))
            if not args.no_window:
                from .window import open_app_window
                open_app_window(f"http://127.0.0.1:{info['port']}/")
            return 0
        winproc.message_box(f"{APP_NAME} is already running but does not respond.\n"
                            "Please end it in the Task Manager and start it again.", error=True)
        return 1

    from .web import server as web
    try:
        store = open_store(data_dir, sim)
    except sim_guard.ModeError as exc:
        inst.release()
        winproc.message_box(str(exc), error=True)
        return 1
    services.store = store
    services.sim = sim
    services.data_dir = data_dir

    from .activity import History
    from .jobs import JOBS
    JOBS.history = History(data_dir, sim)
    created = wire_services(store, data_dir, sim)
    web.load_api_modules()
    try:
        httpd = web.create_server(args.port if args.port is not None else web.DEFAULT_PORT, sim=sim)
    except OSError as e:
        _log.exception("HTTP server could not start")
        winproc.message_box(f"Could not start the local web server: {e}", error=True)
        stop_services(created)
        inst.release()
        return 1
    port = httpd.port
    services.http_port = port
    url = f"http://127.0.0.1:{port}/"
    write_instance_info(data_dir, port)

    stopping = threading.Event()

    def request_quit() -> None:
        if stopping.is_set():
            return
        stopping.set()

        def finish():
            try:
                if services.fleet is not None:
                    services.fleet.stop()
                if stop_managed_servers(services.manager, JOBS):
                    httpd.shutdown()
                    return
            except Exception:
                _log.exception("Could not save and shut down all servers")
            if services.fleet is not None:
                services.fleet.start()
            stopping.clear()
            if not args.no_window:
                open_ui()
                winproc.message_box("Studio bleibt geöffnet. Speichern oder Beenden nicht bestätigt. "
                                    "Bitte Serverstatus und RCON prüfen.", error=True)

        threading.Thread(target=finish, name="graceful-shutdown", daemon=True).start()

    services.quit_callback = request_quit
    start_services(created)

    app_cfg = store.app()
    if app_cfg.get("autostart_windows"):
        winproc.repair_autostart()

    def _sig(signum: int, frame: Any) -> None:
        request_quit()
    for s in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, s):
            try:
                signal.signal(getattr(signal, s), _sig)
            except (ValueError, OSError):
                pass

    from .window import open_app_window, watch_window

    def open_ui() -> None:
        proc = open_app_window(url)
        if proc is not None:
            watch_window(proc, request_quit)

    tray = None
    if not args.no_tray:
        from .tray import TrayIcon, labels
        lb = labels(app_cfg.get("lang", "auto"))
        icon = paths.resource("assets", "app.ico")
        tray = TrayIcon(APP_NAME, [(lb["open"], open_ui), None, (lb["quit"], request_quit)], icon_path=icon).start()

        def _toast_to_tray(ev: dict) -> None:
            d = ev.get("data") or {}
            if d.get("level") == "error" and store.get().get("notifications", {}).get("windows_toasts", True):
                tray.notify(APP_NAME, str(d.get("text") or ""), error=True)
        events.BUS.listen(_toast_to_tray, "toast")

    if not args.no_window and (not (args.minimized or app_cfg.get("start_minimized"))
                               or (tray is not None and not tray.available)):
        open_ui()
    elif tray is not None and getattr(tray, "available", False) and (args.minimized or app_cfg.get("start_minimized")):
        tray.notify(APP_NAME, labels(app_cfg.get("lang", "auto"))["running"])  # type: ignore[possibly-undefined]

    _log.info("%s ready on %s", APP_NAME, url)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        try:
            httpd.server_close()
        except OSError:
            pass
        stop_services(created)
        if tray is not None:
            tray.stop()
        clear_instance_info(data_dir)
        inst.release()
        _log.info("manager stopped")
        logging.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
