"""Shared fakes for the OPS tests: a real ConfigStore in a temp dir + a scriptable fake Manager."""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config_store as cs  # noqa: E402
from app.events import EventBus  # noqa: E402
from app.jobs import JobRegistry  # noqa: E402

MAP = "TheIsland_WP"


def make_sqlite_ark(p: Path, rows: int = 10) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        p.unlink()
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE game (key BLOB PRIMARY KEY, value BLOB)")
    con.executemany("INSERT INTO game VALUES (?,?)", [(os.urandom(16), os.urandom(64)) for _ in range(rows)])
    con.commit()
    con.close()


class FakeJob:
    _n = 0

    def __init__(self, kind, sid=None, state="done", **kw):
        FakeJob._n += 1
        self.id = f"fj_{FakeJob._n}"
        self.kind = kind
        self.server_id = sid
        self.state = state
        self.finished = time.time() if state in ("done", "failed", "cancelled") else None
        self.error = kw.get("error")
        self.kw = kw

    def wait(self, timeout=None):
        return True

    def to_dict(self):
        return {"id": self.id, "kind": self.kind, "state": self.state, "server_id": self.server_id}


class FakeManager:
    def __init__(self, store, root: Path):
        self.store = store
        self.root = Path(root)
        self.running: set = set()
        self.busy: set = set()
        self.hooks: dict = {}
        self.calls: list = []
        self.rt: dict = {}
        self.rcon_fn = lambda sid, cmd: "ok"
        self.update_info = {"update_available": False}
        self.start_result = "done"
        self.on_start = None            # callable(sid, kwargs) for scripted behaviour

    # hooks
    def on(self, event, fn):
        self.hooks.setdefault(event, []).append(fn)

    def fire(self, event, sid, info=None):
        for fn in self.hooks.get(event, []):
            fn(sid, info or {})

    # queries
    def is_running(self, sid):
        return sid in self.running

    def is_busy(self, sid):
        return sid in self.busy

    def runtime(self, sid):
        return dict(self.rt.get(sid, {"state": "running" if sid in self.running else "stopped", "players": 0}))

    def paths(self, sid):
        srv = self.store.server(sid)
        root = Path(self.store.install(srv["install_id"])["path"])
        saved = root / "ShooterGame" / "Saved"
        return SimpleNamespace(root=root, saved=saved, exe=root / "ShooterGame/Binaries/Win64/ArkAscendedServer.exe",
                               config_dir=saved / "Config" / "WindowsServer", logs_dir=saved / "Logs",
                               save_dir=saved / "SavedArks" / srv["map"], crash_dir=saved / "Crashes",
                               gus_ini=saved / "Config/WindowsServer/GameUserSettings.ini",
                               game_ini=saved / "Config/WindowsServer/Game.ini")

    # actions
    def start(self, sid, reason="user", safe_mode=False, mods_override=None):
        self.calls.append(("start", sid, {"reason": reason, "safe_mode": safe_mode, "mods_override": mods_override}))
        if self.on_start:
            return self.on_start(sid, {"reason": reason, "mods_override": mods_override, "safe_mode": safe_mode})
        if self.start_result == "done":
            self.running.add(sid)
        return FakeJob("start", sid, self.start_result, error="boom" if self.start_result == "failed" else None)

    def stop(self, sid, countdown_min=0, reason="user", backup=None):
        self.calls.append(("stop", sid, {"countdown_min": countdown_min, "reason": reason, "backup": backup}))
        was = sid in self.running
        self.running.discard(sid)
        if was:
            self.fire("stopped", sid, {"reason": reason, "backup": backup})
        return FakeJob("stop", sid)

    def restart(self, sid, countdown_min=0, reason="user"):
        self.calls.append(("restart", sid, {"countdown_min": countdown_min, "reason": reason}))
        return FakeJob("restart", sid)

    def kill(self, sid):
        self.calls.append(("kill", sid, {}))
        self.running.discard(sid)
        self.fire("stopped", sid, {"reason": "kill"})
        return FakeJob("kill", sid)

    def install(self, iid):
        self.calls.append(("install", iid, {}))
        return FakeJob("install")

    def update(self, iid, countdown_min=0, validate=False, reason="user"):
        self.calls.append(("update", iid, {"countdown_min": countdown_min, "validate": validate, "reason": reason}))
        return FakeJob("update")

    def autopilot_update(self, iid, reason="schedule", countdown_min=None):
        self.calls.append(("autopilot", iid, {"reason": reason, "countdown_min": countdown_min}))
        return FakeJob("autopilot")

    def update_check(self, iid):
        self.calls.append(("update_check", iid, {}))
        return dict(self.update_info)

    def rcon(self, sid, command, timeout=10.0):
        self.calls.append(("rcon", sid, {"command": command}))
        return self.rcon_fn(sid, command)

    def broadcast(self, sid, text):
        self.calls.append(("broadcast", sid, {"text": text}))

    def settings_guard(self, sid):
        from contextlib import nullcontext
        return nullcontext()

    def apply_config(self, sid):
        return []

    def names(self):
        return [c[0] for c in self.calls]


class Env:
    """temp dir + ConfigStore with one install + one server + FakeManager + private bus/jobs."""

    def __init__(self, with_save: bool = True):
        self.tmp = Path(tempfile.mkdtemp(prefix="opstest-"))
        self.data = self.tmp / "data"
        self.install_dir = self.tmp / "server"
        self.store = cs.ConfigStore(self.data / "config.json")
        inst = cs.new_install(str(self.install_dir))
        srv = cs.new_server("Test ARK", MAP, inst["id"])
        srv["schedules"] = []
        self.sid, self.iid = srv["id"], inst["id"]

        def fn(cfg):
            cfg["installs"].append(inst)
            cfg["servers"].append(srv)
        self.store.update(fn)
        self.manager = FakeManager(self.store, self.install_dir)
        self.bus = EventBus()
        self.jobs = JobRegistry()
        self.events: list = []
        self.bus.listen(lambda ev: self.events.append(ev))
        p = self.manager.paths(self.sid)
        self.paths = p
        if with_save:
            make_sqlite_ark(p.save_dir / f"{MAP}.ark")
            (p.save_dir / "0002abcdef0123456789abcdef012345.arkprofile").write_bytes(b"P" * 100)
            (p.save_dir / f"{MAP}_14.12.2026_22.00.00.ark").write_bytes(b"server snapshot")
        p.config_dir.mkdir(parents=True, exist_ok=True)
        (p.config_dir / "GameUserSettings.ini").write_text("[ServerSettings]\nServerAdminPassword=secret123\n")
        p.logs_dir.mkdir(parents=True, exist_ok=True)

    def server_update(self, **fields):
        def fn(cfg):
            s = cs.find(cfg, "servers", self.sid)
            for k, v in fields.items():
                if isinstance(v, dict) and isinstance(s.get(k), dict):
                    s[k].update(v)
                else:
                    s[k] = v
        self.store.update(fn)

    def types(self, t=None):
        return [e for e in self.events if t is None or e["type"] == t]

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def wait_for(pred, timeout=10.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False
