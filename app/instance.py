"""One ASA server instance: paths, command line, process ownership, readiness, graceful stop (ENGINE-A).

ARCHITECTURE.md §2/§5/§8, audit 01 (C4/H1/H2/M1), 03 (§2 launch facts), 07 (§3.4/§3.5), 08 (§2.2), 11 (#14, #25, #37).

Key rules implemented here
- The command line is built as ONE string (§8): ``"<exe>" <Map>?listen?SessionName=…?RCONEnabled=True?RCONPort=<r>
  [?ServerPassword=…][?AltSaveDirectoryName=…][?<overrides>][?<cluster transfer>]?ServerAdminPassword=<pw> -port=<g>
  -WinLiveMaxPlayers=<n> -ServerPlatform=<p> -servergamelog [-NoBattlEye] [-mods=…] [-passivemods=…]
  [-clusterid=… -ClusterDirOverride="…" -NoTransferFromFiltering] <extra_args>``.
  ``?ServerAdminPassword=`` is the LAST url option (community reports: otherwise it gets corrupted – audit 06 §1.2).
  The url token is quoted when it contains whitespace; the exe is always quoted. ``?``/``"``/control characters in
  user values are rejected (they would inject options or break quoting). An empty ``-mods=`` is never emitted.
- safe mode (audit 11 #25): no mods (except the map's own mod, without which the map cannot load), no passive mods,
  no extra_args. ``mods_override`` replaces the enabled mod list for one run (mod bisect).
- Process ownership = pid + create_time (winproc). Re-adoption after a manager restart by pid+create_time, else by
  exe path + ``-port=<g>``. Kill only our own pid tree, never by image name.
- Graceful stop never force-kills during a save: SaveWorld (long timeout) → DoExit → wait ≤180 s (extended while the
  save file is still being written) → kill own pid as last resort, recorded in the result (``forced``). If RCON is
  unreachable on an *online* server the stop is refused (explicit "force stop" = Manager.kill / allow_kill=True).
- Readiness = log marker ("has completed startup … advertising for join") OR RCON answering; RCON is a bonus,
  never a gate (audit 11 #37).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import winproc
from .jobs import JobFailed
from .rcon import RconAuthError, RconClient, RconConnectionError, RconError, RconTimeout, local_rcon_address, parse_list_players

_log = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"
ASA_APPID = 2430930
ASA_IMAGE = "ArkAscendedServer.exe"
EXE_REL = ("ShooterGame", "Binaries", "Win64", ASA_IMAGE)

STATES = ("not_installed", "installing", "updating", "stopped", "starting", "running", "stopping", "crashed",
          "restarting")
PHASES = ("queued", "launching", "loading_map", "online", "countdown", "saving", "shutting_down", "waiting_exit",
          "force_stopping", "backup", "downloading", "verifying")
READY_PATTERNS = ("has completed startup", "advertising for join")
PLATFORM_TOKENS = ("PC", "PS5", "XSX", "WINGDK")
# url options the manager sets itself – an override with one of these keys is ignored (with a warning)
RESERVED_URL_KEYS = {"sessionname", "rconenabled", "rconport", "serverpassword", "serveradminpassword",
                     "altsavedirectoryname", "port", "queryport", "maxplayers", "listen"}
FORBIDDEN_VALUE_CHARS = ('?', '"', "\n", "\r", "\x00", "\t")


class CmdlineError(ValueError):
    """A configured value cannot be put on the command line. key = i18n key, params for the message."""

    def __init__(self, key: str, message: str = "", **params):
        super().__init__(message or key)
        self.key = key
        self.params = params


class StopRefused(JobFailed):
    pass


# ============================================================================================ map / catalog data
_data_lock = threading.Lock()
_maps_cache: Optional[dict] = None
_catalog_cache: Optional[dict] = None


def _data_file(name: str) -> Path:
    try:
        from . import paths as _paths
        p = _paths.bundled_data(name)
        if p.exists():
            return p
    except Exception:  # noqa: BLE001
        pass
    return Path(__file__).resolve().parent.parent / "data" / name


def maps() -> dict:
    """{map_id: map dict} from data/maps.json (cached)."""
    global _maps_cache
    with _data_lock:
        if _maps_cache is None:
            try:
                raw = json.loads(_data_file("maps.json").read_text(encoding="utf-8"))
                items = raw.get("maps", []) if isinstance(raw, dict) else raw
                _maps_cache = {m["id"]: m for m in items if isinstance(m, dict) and m.get("id")}
            except (OSError, ValueError):
                _log.exception("maps.json unreadable")
                _maps_cache = {}
        return _maps_cache


def catalog_index() -> dict:
    """{catalog id: {"key", "cmdline"}} from data/settings_catalog.json (cached; only what the cmdline needs)."""
    global _catalog_cache
    with _data_lock:
        if _catalog_cache is None:
            try:
                raw = json.loads(_data_file("settings_catalog.json").read_text(encoding="utf-8"))
                items = raw.get("settings", []) if isinstance(raw, dict) else raw
                _catalog_cache = {s["id"]: {"key": s.get("key"), "cmdline": bool(s.get("cmdline"))}
                                  for s in items if isinstance(s, dict) and s.get("id")}
            except (OSError, ValueError):
                _log.exception("settings_catalog.json unreadable")
                _catalog_cache = {}
        return _catalog_cache


def effective_map(server: dict) -> str:
    return (str(server.get("custom_map") or "")).strip() or str(server.get("map") or "TheIsland_WP")


def map_mod_id(map_name: str) -> Optional[str]:
    m = maps().get(map_name)
    if m and m.get("mod_id"):
        return str(m["mod_id"])
    return None


# RAM planning (audit 03 §8 / 07 §2.6): GB per instance
_RAM_BIG = {"Astraeos_WP", "LostColony_WP", "Dragontopia_WP", "Genesis_WP"}
_RAM_SMALL = {"ScorchedEarth_WP", "Extinction_WP"}


def ram_estimate_gb(map_name: str) -> int:
    if map_name in _RAM_BIG:
        return 20
    if map_name in _RAM_SMALL:
        return 11
    m = maps().get(map_name)
    if m and m.get("type") == "mod":
        return 16
    return 13 if m else 14


# ============================================================================================ paths
@dataclass
class ServerPaths:
    root: Path
    exe: Path
    binaries_dir: Path
    saved: Path
    config_dir: Path
    logs_dir: Path
    game_log: Path
    save_dir: Path
    crash_dir: Path
    gus_ini: Path
    game_ini: Path
    manifest: Path
    stdout_log: Optional[Path] = None

    @classmethod
    def build(cls, server: dict, install: dict, data_dir: Optional[Path] = None) -> "ServerPaths":
        root = Path(str(install.get("path") or "."))
        saved = root / "ShooterGame" / "Saved"
        cfg = saved / "Config" / "WindowsServer"
        alt = (str(server.get("alt_save_dir") or "")).strip()
        mp = effective_map(server)
        save_dir = (saved / alt / mp) if alt else (saved / "SavedArks" / mp)
        exe = root.joinpath(*EXE_REL)
        return cls(root=root, exe=exe, binaries_dir=exe.parent, saved=saved, config_dir=cfg,
                   logs_dir=saved / "Logs", game_log=saved / "Logs" / "ShooterGame.log", save_dir=save_dir,
                   crash_dir=saved / "Crashes", gus_ini=cfg / "GameUserSettings.ini", game_ini=cfg / "Game.ini",
                   manifest=root / "steamapps" / f"appmanifest_{ASA_APPID}.acf",
                   stdout_log=(Path(data_dir) / "logs" / f"{server.get('id')}-stdout.log") if data_dir else None)

    def to_dict(self) -> dict:
        return {k: (str(v) if v is not None else None) for k, v in asdict(self).items()}

    def get(self, k, default=None):
        """dict-style access for helpers that accept both dicts and objects."""
        return getattr(self, k, default)


# ============================================================================================ command line
def fmt_value(v: Any) -> str:
    """bool → True/False, float without exponent (0.000001), trailing zeros trimmed."""
    if isinstance(v, bool):
        return "True" if v else "False"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            raise CmdlineError("error.cmdline_bad_value", value=str(v))
        s = f"{v:.6f}".rstrip("0").rstrip(".")
        if s in ("", "-0"):
            s = "0"
        if s == "0" and v != 0:
            s = f"{v:.12f}".rstrip("0").rstrip(".")
        return s
    return str(v)


def check_value(value: Any, field: str, allow_space: bool = True) -> str:
    s = value if isinstance(value, str) else fmt_value(value)
    bad = [c for c in FORBIDDEN_VALUE_CHARS if c in s]
    if not allow_space and " " in s:
        bad.append(" ")
    if bad:
        raise CmdlineError("error.cmdline_forbidden_chars", f"{field} contains forbidden characters",
                           field=field, chars=" ".join(repr(c) for c in bad))
    return s


def quote_if_needed(s: str) -> str:
    return f'"{s}"' if any(c in s for c in " \t") else s


def quote_path(p: Any) -> str:
    s = str(p)
    if any(c in s for c in ('"', "\n", "\r", "\x00")):
        raise CmdlineError("error.cmdline_forbidden_chars", "path contains a quote", field="path", chars='"')
    while len(s) > 3 and s.endswith("\\"):
        s = s[:-1]                         # a trailing backslash would escape the closing quote
    return f'"{s}"'


def _mod_ids(items) -> list[str]:
    out: list[str] = []
    for m in items or []:
        if isinstance(m, dict):
            if m.get("enabled", True) is False:
                continue
            mid = m.get("id")
        else:
            mid = m
        mid = str(mid if mid is not None else "").strip()
        if not mid:
            continue
        if not mid.isdigit() or len(mid) > 12:
            raise CmdlineError("error.mod_id_invalid", f"invalid mod id {mid!r}", mod=mid)
        if mid not in out:
            out.append(mid)
    return out


def mods_for(server: dict, safe_mode: bool = False, mods_override: Optional[list] = None
             ) -> tuple[list[str], list[str]]:
    """(active ids in order, map mod first; passive ids not already active)."""
    if safe_mode:
        active: list[str] = []
    elif mods_override is not None:
        active = _mod_ids(mods_override)
    else:
        active = _mod_ids(server.get("mods"))
    mm = map_mod_id(effective_map(server))
    if mm and mm not in active:
        active.insert(0, mm)                # a mod map cannot load without its own mod (also in safe mode)
    passive = [] if safe_mode else [m for m in _mod_ids(server.get("passive_mods")) if m not in active]
    return active, passive


def platforms_value(value: Any) -> str:
    v = str(value or "ALL").strip().upper().replace(",", "+").replace(" ", "")
    if v in ("", "ALL"):
        return "ALL"
    toks = [t for t in v.split("+") if t]
    for t in toks:
        if t not in PLATFORM_TOKENS:
            raise CmdlineError("error.platform_invalid", f"unknown platform {t}", platform=t)
    return "+".join(dict.fromkeys(toks))


def _override_items(server: dict, warnings: list) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    cat = catalog_index()
    for cid, val in (server.get("overrides") or {}).items():
        meta = cat.get(cid)
        key = (meta or {}).get("key") or str(cid).split("|")[-1]
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,79}", key or ""):
            warnings.append({"key": "warn.override_invalid_key", "params": {"key": str(cid)}})
            continue
        if meta is not None and not meta["cmdline"]:
            warnings.append({"key": "warn.override_not_cmdline", "params": {"key": key}})
            continue
        if key.lower() in RESERVED_URL_KEYS:
            warnings.append({"key": "warn.override_reserved", "params": {"key": key}})
            continue
        if val is None or isinstance(val, (list, dict)):
            warnings.append({"key": "warn.override_invalid_value", "params": {"key": key}})
            continue
        out.append((key, check_value(val, key)))
    return out


def _catalog(catalog):
    if catalog is not None:
        return catalog if catalog is not False else None
    try:
        from . import services
        cat = services.catalog
    except Exception:  # noqa: BLE001
        return None
    return cat if cat is not None and callable(getattr(cat, "cmdline_overrides", None)) else None


def _split_opts(items, warnings: list) -> list[str]:
    """['?Key=Value', …] from the catalog → ['Key=Value'] (validated, reserved keys dropped)."""
    out = []
    for it in items or []:
        k, _, v = str(it).lstrip("?").partition("=")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,79}", k):
            continue
        if k.lower() in RESERVED_URL_KEYS:
            warnings.append({"key": "warn.override_reserved", "params": {"key": k}})
            continue
        try:
            out.append(f"{k}={check_value(v, k)}")
        except CmdlineError:
            warnings.append({"key": "warn.override_invalid_value", "params": {"key": k}})
    return out


def build_args(server: dict, install: dict, cluster: Optional[dict] = None, *, mask: bool = False,
               warnings: Optional[list] = None, safe_mode: bool = False,
               mods_override: Optional[list] = None, servers: Optional[list] = None, catalog=None) -> list[str]:
    """All arguments after the exe, each already in its final (quoted) form.

    Per-map ``?Key=Value`` overrides, user ``-switches`` and cluster transfer options come from the SETTINGS
    catalog (services.catalog: cmdline_overrides / cmdline_switches / cluster_transfer_options – shared-install
    aware). Without a catalog (tests, early start) a local fallback builds overrides + transfer options.
    catalog=False forces the fallback."""
    warnings = warnings if warnings is not None else []
    cat = _catalog(catalog)
    mp = effective_map(server)
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", mp):
        raise CmdlineError("error.map_invalid", f"invalid map name {mp!r}", map=mp)
    ports = server.get("ports") or {}
    g, r = ports.get("game"), ports.get("rcon")
    for kind, p in (("game", g), ("rcon", r)):
        if not isinstance(p, int) or isinstance(p, bool) or not 1024 < p < 65536:
            raise CmdlineError("error.port_invalid", f"invalid {kind} port", port=p, kind=kind)
    slots = server.get("player_slots", 20)
    if not isinstance(slots, int) or isinstance(slots, bool) or not 1 <= slots <= 255:
        raise CmdlineError("error.slots_invalid", "player slots must be 1..255", value=slots)
    session = check_value(str(server.get("session_name") or server.get("name") or "ARK Server").strip(),
                          "session_name")
    admin_pw = check_value(str(install.get("admin_password") or ""), "admin_password", allow_space=False)
    if not admin_pw:
        raise CmdlineError("error.admin_password_missing", "admin password missing")
    url = [mp, "listen", f"SessionName={session}", "RCONEnabled=True", f"RCONPort={r}"]
    spw = str(server.get("server_password") or "")
    if spw:
        url.append(f"ServerPassword={'********' if mask else check_value(spw, 'server_password')}")
    alt = str(server.get("alt_save_dir") or "").strip()
    if alt:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", alt):
            raise CmdlineError("error.alt_save_dir_invalid", "invalid AltSaveDirectoryName", value=alt)
        url.append(f"AltSaveDirectoryName={alt}")
    switches: list[str] = []
    if cat is not None:
        try:
            url += _split_opts(cat.cmdline_overrides(server, install, servers), warnings)
            if cluster:
                url += _split_opts(cat.cluster_transfer_options(cluster), warnings)
            switches = [x for x in (cat.cmdline_switches(server, install) or [])
                        if isinstance(x, str) and x.startswith("-") and not any(c in x for c in "\r\n\x00?")
                        and x.count('"') % 2 == 0]
        except Exception as e:  # noqa: BLE001 - never block a start because of the settings layer
            warnings.append({"key": "warn.settings", "params": {"text": f"catalog cmdline failed: {e}"}})
            cat = None
    if cat is None:
        url += [f"{k}={v}" for k, v in _override_items(server, warnings)]
        if cluster:
            for k, v in (cluster.get("transfer") or {}).items():
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", str(k)) and isinstance(v, (bool, int, float)):
                    url.append(f"{k}={fmt_value(v)}")
    url.append(f"ServerAdminPassword={'********' if mask else admin_pw}")   # must be the LAST url option
    plat = platforms_value(cluster.get("platforms") if cluster else server.get("platforms"))
    args = [quote_if_needed("?".join(url)), f"-port={g}", f"-WinLiveMaxPlayers={slots}",
            f"-ServerPlatform={plat}", "-servergamelog"]
    if not server.get("battleye", False):
        args.append("-NoBattlEye")
    active, passive = mods_for(server, safe_mode, mods_override)
    if active:
        args.append("-mods=" + ",".join(active))
    if passive:
        args.append("-passivemods=" + ",".join(passive))
    if cluster:
        cid = str(cluster.get("cluster_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", cid):
            raise CmdlineError("error.cluster_id_invalid", "invalid cluster id", value=cid)
        cdir = str(cluster.get("dir") or "").strip()
        if not cdir:
            raise CmdlineError("error.cluster_dir_missing", "cluster folder missing")
        if any(c in cdir for c in ('"', "?", "\n", "\r", "\x00")):
            raise CmdlineError("error.cmdline_forbidden_chars", "cluster dir", field="cluster_dir", chars='" ?')
        while len(cdir) > 3 and cdir.endswith(("\\", "/")):
            cdir = cdir[:-1]          # a trailing backslash would escape the closing quote
        args += [f"-clusterid={cid}", f'-ClusterDirOverride="{cdir}"']
        if cluster.get("no_transfer_from_filtering", True):
            args.append("-NoTransferFromFiltering")
    args += switches
    extra = str(server.get("extra_args") or "").strip()
    if extra and not safe_mode:
        if any(c in extra for c in ("\n", "\r", "\x00")) or extra.count('"') % 2:
            raise CmdlineError("error.extra_args_invalid", "extra arguments contain newlines or unbalanced quotes")
        args.append(extra)
    return args


def build_cmdline(exe: Any, server: dict, install: dict, cluster: Optional[dict] = None, *, mask: bool = False,
                  warnings: Optional[list] = None, prefix: Optional[list[str]] = None, safe_mode: bool = False,
                  mods_override: Optional[list] = None, servers: Optional[list] = None, catalog=None) -> str:
    """The complete command line as ONE string. `prefix` = already-quoted tokens placed between exe and args
    (simulation: the fake_asa.py script)."""
    parts = [quote_path(exe)] + list(prefix or []) + build_args(
        server, install, cluster, mask=mask, warnings=warnings, safe_mode=safe_mode, mods_override=mods_override,
        servers=servers, catalog=catalog)
    return " ".join(parts)


def mask_cmdline(s: str) -> str:
    masked = re.sub(r'(ServerPassword=)[^?"]*', r"\1********", s or "", flags=re.I)
    return re.sub(r'(ServerAdminPassword=)[^?\s"]*', r"\1********", masked, flags=re.I)


def rcon_launch_host(cmdline: Optional[str], extra_args: Optional[str] = None) -> str:
    """Return only the binding, never retain a raw command line in runtime state."""
    for arg in split_windows_cmdline(cmdline or extra_args or ""):
        name, _, value = arg.partition("=")
        if name.lower() == "-multihome":
            return local_rcon_address(value)
    return "127.0.0.1"


def split_windows_cmdline(s: str) -> list[str]:
    """CommandLineToArgvW-compatible split (used to spawn on POSIX and in tests)."""
    args: list[str] = []
    cur: list[str] = []
    i, n, inq, have = 0, len(s), False, False
    while i < n:
        c = s[i]
        if c == "\\":
            j = i
            while j < n and s[j] == "\\":
                j += 1
            nb = j - i
            if j < n and s[j] == '"':
                cur.append("\\" * (nb // 2))
                if nb % 2:
                    cur.append('"')
                    i = j + 1
                else:
                    i = j
            else:
                cur.append("\\" * nb)
                i = j
            have = True
            continue
        if c == '"':
            if inq and i + 1 < n and s[i + 1] == '"':
                cur.append('"')
                i += 2
                continue
            inq = not inq
            have = True
            i += 1
            continue
        if c in " \t" and not inq:
            if have:
                args.append("".join(cur))
                cur, have = [], False
            i += 1
            continue
        cur.append(c)
        have = True
        i += 1
    if have:
        args.append("".join(cur))
    return args


def cmdline_has_port(cmdline: str, port: int) -> bool:
    return bool(re.search(r"(?:^|\s)-port=%d(?=\s|$)" % int(port), cmdline or "", re.I))


def _norm(p: Any) -> str:
    try:
        return os.path.normcase(os.path.realpath(str(p)))
    except (OSError, ValueError):
        return os.path.normcase(str(p))


# ============================================================================================ log watching
class LogWatch:
    """Incremental reader of ShooterGame.log that survives UE's rotate-on-launch (inode change / shrink)."""

    def __init__(self, path: Optional[Path] = None, since: float = 0.0):
        self.path = Path(path) if path else None
        self.since = since
        self.offset = 0
        self.ino = None
        self.buf = b""

    def read_new(self, max_bytes: int = 256 * 1024) -> list[str]:
        if not self.path:
            return []
        try:
            st = self.path.stat()
        except OSError:
            return []
        if st.st_mtime + 2 < self.since:      # old file from a previous run: not ours yet
            return []
        ino = getattr(st, "st_ino", None) or None
        if (self.ino is not None and ino is not None and ino != self.ino) or st.st_size < self.offset:
            self.offset, self.buf = 0, b""
        self.ino = ino
        if st.st_size <= self.offset:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(max_bytes)
        except OSError:
            return []
        self.offset += len(data)
        data = self.buf + data
        lines = data.split(b"\n")
        self.buf = lines.pop()
        out = []
        for raw in lines:
            if b"\x00" in raw[:4]:
                txt = raw.decode("utf-16-le", errors="replace")
            else:
                txt = raw.decode("utf-8", errors="replace")
            out.append(txt.rstrip("\r\x00"))
        return out


def is_ready_line(line: str) -> bool:
    low = line.lower()
    return any(p in low for p in READY_PATTERNS)


# ============================================================================================ runtime
class ServerRuntime:
    """Live state of one server. Thread-safe; owned by the Manager.

    The Manager supplies:
      publish_fn(sid)            – build the §5 snapshot and publish a `runtime` event
      emit_fn(event, sid, info)  – dispatch Manager.on hooks ("started","stopped","crashed","ready","state")
    """

    def __init__(self, sid: str, state_dir: Path, publish_fn: Callable[[str], None],
                 emit_fn: Callable[[str, str, dict], None]):
        self.sid = sid
        self.lock = threading.RLock()
        self.state_file = Path(state_dir) / f"{sid}.json"
        self._publish_fn = publish_fn
        self._emit_fn = emit_fn
        self.state = "stopped"
        self.phase: Optional[str] = None
        self.pid: Optional[int] = None
        self.create_time: Optional[float] = None
        self.started_at: Optional[float] = None
        self.online_at: Optional[float] = None
        self.launch: dict = {}
        self.expected_exit = False
        self.hold_state: Optional[str] = None        # state to show after an expected exit (restarting/updating)
        self.stop_info: dict = {}
        self.countdown: Optional[dict] = None
        self.countdown_cancel: Optional[threading.Event] = None
        self.job = None
        self.last_crash: Optional[dict] = None
        self.players = 0
        self.cpu: Optional[float] = None
        self.ram_mb: Optional[int] = None
        self.rcon_ok: Optional[bool] = None
        self.last_rcon_check = 0.0
        self.players_checked_at = None
        self.last_player_seen_at = None
        self.warnings: list[dict] = []
        self.needs_restart = False
        self.extra: dict = {}
        self.logwatch: Optional[LogWatch] = None
        self.log_for_ready = True
        self._rcon: Optional[RconClient] = None
        self._rcon_key: Optional[tuple] = None
        self._dirty = False
        self._last_pub = 0.0
        self._exit_handled = True
        self.bg_busy = False
        self.last_metrics = 0.0

    # ------------------------------------------------------------------ publishing / hooks
    def mark_dirty(self) -> None:
        self._dirty = True

    def publish(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_pub < 0.5:      # ≤ 2 runtime events/s per server
            self._dirty = True
            return
        self._dirty = False
        self._last_pub = now
        try:
            self._publish_fn(self.sid)
        except Exception:  # noqa: BLE001
            _log.exception("runtime publish failed for %s", self.sid)

    def flush(self) -> None:
        if self._dirty and time.monotonic() - self._last_pub >= 0.5:
            self.publish()

    def emit(self, event: str, info: dict) -> None:
        try:
            self._emit_fn(event, self.sid, info)
        except Exception:  # noqa: BLE001
            _log.exception("hook dispatch failed")

    def set_state(self, state: str, phase: Optional[str] = None, publish: bool = True) -> None:
        with self.lock:
            prev, prev_phase = self.state, self.phase
            self.state, self.phase = state, phase
        if prev != state or prev_phase != phase:
            if prev != state:
                self.emit("state", {"state": state, "phase": phase, "prev": prev})
            if publish:
                self.publish()

    def set_phase(self, phase: Optional[str]) -> None:
        with self.lock:
            if self.phase == phase:
                return
            self.phase = phase
        self.publish()

    # ------------------------------------------------------------------ process
    def alive(self) -> bool:
        pid = self.pid
        if not pid:
            return False
        try:
            return winproc.process_alive(pid, self.create_time)
        except Exception:  # noqa: BLE001 - unknown must never count as stopped
            _log.exception("process_alive failed")
            return True

    def is_running(self) -> bool:
        return self.pid is not None and self.alive()

    def attach(self, pid: int, create_time: Optional[float], launch: dict, *, adopted: bool = False,
               online_at: Optional[float] = None, started_at: Optional[float] = None,
               log_for_ready: bool = True) -> None:
        with self.lock:
            self.pid, self.create_time = pid, create_time
            self.launch = dict(launch)
            self.started_at = started_at or time.time()
            self.online_at = online_at
            self.expected_exit = False
            self.hold_state = None
            self.stop_info = {}
            self._exit_handled = False
            self.players, self.cpu, self.ram_mb, self.rcon_ok = 0, None, None, None
            self.players_checked_at = self.last_player_seen_at = None
            self.needs_restart = False
            self.log_for_ready = log_for_ready
            gl = launch.get("game_log")
            self.logwatch = LogWatch(Path(gl), since=self.started_at - (3600 if adopted else 2)) if gl else None
            if adopted and self.logwatch and online_at:
                try:
                    self.logwatch.offset = Path(gl).stat().st_size
                except OSError:
                    pass
            self.close_rcon()
        self.persist()
        if online_at:
            self.set_state("running", "online")
        else:
            self.set_state("starting", "loading_map")

    def persist(self) -> None:
        with self.lock:
            if not self.pid:
                return
            data = {"sid": self.sid, "pid": self.pid, "create_time": self.create_time, "launch": self.launch,
                    "started_at": self.started_at, "online_at": self.online_at, "saved_at": time.time()}
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_name(self.state_file.name + ".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            _log.exception("cannot persist runtime state for %s", self.sid)

    def load_persisted(self) -> Optional[dict]:
        try:
            d = json.loads(self.state_file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else None
        except (OSError, ValueError):
            return None

    def clear_persisted(self) -> None:
        try:
            self.state_file.unlink()
        except OSError:
            pass

    def kill(self, reason: str = "kill") -> bool:
        """Force-terminate OUR process tree (by pid). Returns True when gone."""
        pid = self.pid
        if not pid:
            return True
        with self.lock:
            self.expected_exit = True
            self.stop_info.setdefault("reason", reason)
            self.stop_info["forced"] = True
        _log.warning("force-stopping server %s (pid %s, reason %s)", self.sid, pid, reason)
        if not self.alive():
            return True
        try:
            ok = winproc.kill_tree(pid, timeout=15)
        except Exception:  # noqa: BLE001
            _log.exception("kill_tree failed")
            ok = False
        return ok or not self.alive()

    def handle_exit(self) -> Optional[str]:
        """Process is gone: clean up and publish stopped/crashed exactly once. Returns the new state."""
        with self.lock:
            if self._exit_handled or not self.pid:
                return None
            self._exit_handled = True
            pid = self.pid
            code = None
            try:
                code = winproc.exit_code(pid)
            except Exception:  # noqa: BLE001
                pass
            try:
                winproc.forget_child(pid)
            except Exception:  # noqa: BLE001
                pass
            uptime = round(time.time() - (self.started_at or time.time()))
            expected = self.expected_exit
            info = dict(self.stop_info)
            if not expected and code in (-1073741510, 0xC000013A):
                expected = True
                info.update(reason="console_close", backup=True, forced=False)
            info.update({"pid": pid, "exit_code": code, "uptime_s": uptime,
                         "was_online": self.online_at is not None})
            self.pid = self.create_time = None
            self.online_at = None
            self.players, self.cpu, self.ram_mb, self.rcon_ok = 0, None, None, None
            self.players_checked_at = self.last_player_seen_at = None
            self.countdown = None
            self.logwatch = None
            self.close_rcon()
            hold = self.hold_state
            if not expected:
                self.last_crash = {"at": time.time(), "exit_code": code, "uptime_s": uptime,
                                   "analysis_id": None, "title_key": "crash.title.unexpected_exit",
                                   "clean_exit": code == 0}
        self.clear_persisted()
        if expected:
            self.set_state(hold or "stopped", None)
            self.emit("stopped", info)
            return hold or "stopped"
        info["clean_exit"] = code == 0
        self.set_state("crashed", None)
        _log.error("server %s exited unexpectedly (exit code %s, uptime %ss)", self.sid, code, uptime)
        try:
            from .events import toast
            toast("error", "toast.server_crashed", "The server stopped unexpectedly (exit code {exit_code}).",
                  server_id=self.sid, exit_code=code)
        except Exception:  # noqa: BLE001
            pass
        self.emit("crashed", info)
        return "crashed"

    # ------------------------------------------------------------------ rcon
    def _rcon_host(self) -> str:
        launch = self.launch
        if launch.get("sim"):
            return "127.0.0.1"
        if "rcon_host" in launch:
            return local_rcon_address(launch["rcon_host"])
        return rcon_launch_host(launch.get("cmdline") or launch.get("cmdline_masked"),
                                None if launch.get("safe_mode") else launch.get("extra_args"))

    def rcon_client(self) -> RconClient:
        with self.lock:
            port = self.launch.get("rcon")
            pw = self.launch.get("admin_password") or ""
            if not self.pid or not port:
                raise RconConnectionError("server is not running")
            host = self._rcon_host()
            key = (host, port, pw)
            if self._rcon is None or self._rcon_key != key:
                if self._rcon is not None:
                    self._rcon.close()
                # ASA can discard the command when a Source sentinel follows in
                # the same TCP read. Collect multiple packets without that probe.
                self._rcon = RconClient(host, int(port), pw, local_only=True, connect_timeout=3.0,
                                        timeout=10.0, multi_packet="quiet")
                self._rcon_key = key
            return self._rcon

    def rcon(self, command: str, timeout: Optional[float] = None) -> str:
        try:
            session = (self.pid, self.started_at)
            out = self.rcon_client().command(command, timeout=timeout)
            if session != (self.pid, self.started_at):
                raise RconConnectionError("server changed during RCON request")
        except RconTimeout:
            if command.strip().lower() == "listplayers":
                self.players_checked_at = None
                self.mark_dirty()
            raise
        except RconError:
            self.players_checked_at = None
            if self.rcon_ok is not False:
                self.rcon_ok = False
                self.mark_dirty()
            self.last_rcon_check = time.monotonic()
            raise
        if self.rcon_ok is not True:
            self.rcon_ok = True
            self.mark_dirty()
        self.last_rcon_check = time.monotonic()
        if command.strip().lower() == "listplayers":
            n = len(parse_list_players(out))
            confirmed = n > 0 or out.strip().casefold() == "no players connected"
            self.players_checked_at = time.time() if confirmed else None
            if n > 0:
                self.last_player_seen_at = self.players_checked_at
            self.mark_dirty()
            if confirmed and n != self.players:
                self.players = n
                self.mark_dirty()
        return out

    def close_rcon(self) -> None:
        c = self._rcon
        self._rcon, self._rcon_key = None, None
        if c is not None:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ readiness
    def mark_online(self, via: str) -> None:
        with self.lock:
            if self.online_at is not None or not self.pid or self.state not in ("starting", "running"):
                return
            self.online_at = time.time()
            startup = round(self.online_at - (self.started_at or self.online_at))
        self.persist()
        self.set_state("running", "online")
        _log.info("server %s is online after %ss (%s)", self.sid, startup, via)
        self.emit("ready", {"startup_s": startup, "via": via, "pid": self.pid})

    def scan_log(self) -> None:
        lw = self.logwatch
        if lw is None:
            return
        for line in lw.read_new():
            if self.log_for_ready and self.online_at is None and is_ready_line(line):
                self.mark_online("log")

    # ------------------------------------------------------------------ graceful stop
    def graceful_stop(self, job=None, *, strict: bool = False, skip_save: bool = False, allow_kill: bool = False,
                      exit_timeout: float = 180.0, save_timeout: float = 120.0, require_empty: bool = False,
                      progress: tuple = (0.0, 100.0), save_dir: Optional[Path] = None,
                      clock: Callable[[], float] = time.monotonic,
                      sleep: Callable[[float], None] = time.sleep) -> dict:
        """SaveWorld → DoExit → wait ≤ exit_timeout (extended while the save is still written) → kill own pid.

        Raises StopRefused when RCON is unreachable on an online server and allow_kill is False.
        """
        p0, p1 = progress
        rep: dict = {"saved": bool(skip_save), "forced": False, "force_reason": None, "steps": []}

        def upd(frac, step, text):
            if job is not None:
                job.update(progress=p0 + (p1 - p0) * frac, step=step, message=text)

        if not self.is_running():
            self.handle_exit()
            rep["steps"].append("not running")
            return rep
        with self.lock:
            self.expected_exit = True
        online = self.online_at is not None
        reachable = True
        if not skip_save:
            self.set_phase("saving")
            upd(0.05, "job.step.saving_world", "Saving the world…")
            retry_until = clock() + (15.0 if online else 0.0)
            while True:
                try:
                    out = self.rcon("SaveWorld", timeout=save_timeout)
                    rep["saved"] = not strict or "world saved" in out.lower()
                    rep["steps"].append(f"SaveWorld: {out.strip()[:60]}")
                    break
                except RconTimeout:
                    rep["steps"].append("SaveWorld: timeout (server busy, continuing with DoExit)")
                    break
                except (RconConnectionError, RconAuthError) as e:
                    if not self.is_running():
                        break
                    if clock() >= retry_until:
                        reachable = False
                        rep["steps"].append(f"SaveWorld failed: {e}")
                        break
                    sleep(3.0)
                except (RconError, ValueError) as e:
                    rep["steps"].append(f"SaveWorld: {e}")
                    break
        if not self.is_running():
            self.handle_exit()
            return rep
        if require_empty:
            try:
                empty = self.rcon("ListPlayers", timeout=8).strip().casefold() == "no players connected"
            except (RconError, ValueError):
                empty = False
            if not empty:
                with self.lock:
                    self.expected_exit = False
                raise StopRefused("Player check no longer confirms an empty server.", "error.occupancy_changed")
        if strict and not rep["saved"]:
            with self.lock:
                self.expected_exit = False
            raise StopRefused("SaveWorld was not confirmed.", "error.stop_rcon_unreachable")
        if not reachable:
            if online and not allow_kill:
                with self.lock:
                    self.expected_exit = False
                self.set_phase("online")
                raise StopRefused("RCON is not reachable – the world cannot be saved. Use 'Force stop' if you "
                                  "accept losing progress since the last autosave.", "error.stop_rcon_unreachable")
            reason = "not_online" if not online else "rcon_unreachable"
            self.set_phase("force_stopping")
            upd(0.6, "job.step.force_stopping", "Stopping the server process…")
            rep.update(forced=True, force_reason=reason)
            self.kill(reason)
            self._wait_dead(15.0, clock, sleep)
            if self.is_running():
                raise JobFailed("The server process could not be terminated.", "error.kill_failed", pid=self.pid)
            self.handle_exit()
            return rep
        self.set_phase("shutting_down")
        upd(0.3, "job.step.shutting_down", "Shutting the server down…")
        try:
            self.rcon("DoExit", timeout=15)
            rep["steps"].append("DoExit sent")
        except RconError as e:          # DoExit often drops the connection: expected
            rep["steps"].append(f"DoExit: {e}")
        self.close_rcon()
        self.set_phase("waiting_exit")
        start = clock()
        deadline = start + exit_timeout
        extended = 0.0
        while True:
            if not self.is_running():
                rep["steps"].append(f"exited after {clock() - start:.0f}s")
                self.handle_exit()
                return rep
            now = clock()
            if now >= deadline:
                if extended < 180.0 and _recently_written(save_dir, 10.0):
                    deadline += 30.0        # world file still being written: never kill during a save
                    extended += 30.0
                    rep["steps"].append("save still in progress – waiting longer")
                    continue
                break
            frac = min(1.0, (now - start) / max(1.0, exit_timeout))
            upd(0.35 + 0.55 * frac, "job.step.waiting_exit", "Waiting for the server to exit…")
            sleep(0.25)
        if strict:
            with self.lock:
                self.expected_exit = False
            raise StopRefused("Server has not exited.", "error.stop_rcon_unreachable")
        rep.update(forced=True, force_reason="exit_timeout")
        rep["steps"].append(f"no exit after {exit_timeout + extended:.0f}s → killing own pid {self.pid}")
        self.set_phase("force_stopping")
        upd(0.95, "job.step.force_stopping", "The server did not exit in time – stopping the process…")
        self.kill("exit_timeout")
        self._wait_dead(15.0, clock, sleep)
        if self.is_running():
            raise JobFailed("The server process could not be terminated.", "error.kill_failed", pid=self.pid)
        self.handle_exit()
        return rep

    def _wait_dead(self, timeout: float, clock=time.monotonic, sleep=time.sleep) -> None:
        end = clock() + timeout
        while clock() < end and self.is_running():
            sleep(0.2)

    # ------------------------------------------------------------------ snapshot
    def core(self) -> dict:
        with self.lock:
            return {"state": self.state, "phase": self.phase, "pid": self.pid, "started_at": self.started_at,
                    "online_at": self.online_at, "players": self.players, "cpu": self.cpu, "ram_mb": self.ram_mb,
                    "countdown": dict(self.countdown) if self.countdown else None,
                    "job": self.job.to_dict() if self.job is not None else None,
                    "last_crash": dict(self.last_crash) if self.last_crash else None,
                    "rcon_ok": self.rcon_ok, "players_checked_at": self.players_checked_at,
                    "last_player_seen_at": self.last_player_seen_at,
                    "needs_restart": self.needs_restart,
                    "warnings": list(self.warnings),
                    "launch_ports": ({"game": self.launch.get("game"), "rcon": self.launch.get("rcon")}
                                     if self.pid else None),
                    "safe_mode": bool(self.launch.get("safe_mode")) if self.pid else False,
                    "extra": dict(self.extra)}


def _recently_written(save_dir: Optional[Path], within_s: float) -> bool:
    if not save_dir:
        return False
    try:
        d = Path(save_dir)
        if not d.is_dir():
            return False
        newest = max((p.stat().st_mtime for p in d.iterdir() if p.is_file()), default=0.0)
        return time.time() - newest < within_s
    except OSError:
        return False


# ============================================================================================ process discovery
def find_candidates(sim: bool) -> list[tuple]:
    """[(pid, create_time, cmdline, exe)] of possible ASA server processes (fake_asa.py in sim mode)."""
    try:
        if sim:
            image = Path(sys.executable).name if IS_WINDOWS else "fake_asa.py"
            return [p for p in winproc.find_processes(image) if p[2] and "fake_asa.py" in p[2]]
        return winproc.find_processes(ASA_IMAGE)
    except Exception:  # noqa: BLE001
        _log.exception("process scan failed")
        return []


def match_candidate(cand: tuple, paths: ServerPaths, game_port: int, sim: bool, sole_on_install: bool) -> bool:
    _pid, _ct, cmd, exe = cand
    cmd = cmd or ""
    if sim:
        if "fake_asa.py" not in cmd:
            return False
        args = split_windows_cmdline(cmd)
        if not any(Path(a).name == "fake_asa.py" for a in args[1:3]):
            return False
        if not any(a.startswith("-simroot=") and _norm(a[9:]) == _norm(paths.root) for a in args):
            return False
    else:
        if not exe or _norm(exe) != _norm(paths.exe):
            return False
    if cmdline_has_port(cmd, game_port):
        return True
    # v1-started servers had no -port= (always 7777): accept only for a sole server on that install
    return "-port=" not in cmd.lower() and game_port == 7777 and sole_on_install


def python_tool_prefix(script: Path) -> list[str]:
    """Command prefix to run a bundled helper script (PACKAGING contract: --run-tool in the frozen exe)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--run-tool", str(script)]
    return [sys.executable, str(script)]


def tool_path(name: str) -> Path:
    try:
        from . import paths as _paths
        p = _paths.resource("tools", name)
        if p.exists():
            return p
    except Exception:  # noqa: BLE001
        pass
    return Path(__file__).resolve().parent.parent / "tools" / name
