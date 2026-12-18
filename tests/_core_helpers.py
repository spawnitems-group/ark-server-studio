"""Shared helpers for the CORE tests (not a test module)."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
V1_FALLBACK = {
    "server_name": "Test", "pvp": True, "map": "TheIsland_WP", "player_slots": 20,
    "admin_password": "ExampleOnly123", "server_password": "", "port": 7777, "install_dir": "", "mods": [],
    "eac": True, "crossplay": "ALL", "xp_rate": 2.0, "tame_rate": 5.0, "harvest_rate": 3.0,
    "egg_hatch": 3.0, "baby_mature": 125.0, "mating_interval": 1.0, "soft_tame_limit": 5000,
    "level_max": 120, "auto_online": False,
}
