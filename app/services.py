"""Global service registry, filled by __main__ (and by tests). APIs reach everything through here.

All attributes may be None until startup has wired them; API handlers must raise ApiError(503, ...) if a
service they need is missing rather than crash.
"""
from __future__ import annotations

from typing import Any

store: Any = None       # config_store.ConfigStore
manager: Any = None     # manager.Manager
catalog: Any = None     # catalog.SettingsCatalog
backups: Any = None     # backups.BackupService
scheduler: Any = None   # scheduler.SchedulerService
watchdog: Any = None    # watchdog.Watchdog
discord: Any = None     # discord.DiscordNotifier
players: Any = None     # players.PlayerService
mods: Any = None        # mods.ModService
network: Any = None     # network.NetworkService
doctor: Any = None      # doctor.Doctor
analyzer: Any = None    # analyzer.Analyzer
logtail: Any = None     # logtail.LogTailService
fleet: Any = None       # fleet.FleetService
sim: bool = False
data_dir: Any = None    # pathlib.Path of the writable data dir
http_port: int = 0
quit_callback: Any = None


def require(name: str):
    """Return service `name` or raise ApiError 503 (import lazily to avoid cycles)."""
    svc = globals().get(name)
    if svc is None:
        from .web.router import ApiError
        raise ApiError(503, "service_unavailable", "error.service_unavailable", service=name)
    return svc
