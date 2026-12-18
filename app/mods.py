"""mods.py - CurseForge mod service for ASA servers (ENGINE-B).

* info lookup: keyless cfwidget by default, official CurseForge API when
  app.curseforge_api_key is set; disk cache (state/mods_cache.json, TTL 1 h) with
  stale-cache fallback when offline; small negative cache for unknown ids
* resolve user input: plain id, "Name (id)", curseforge.com/ark-survival-ascended/mods/<slug>
  (slug -> id), bare slug; ASE inputs (Steam workshop links/ids, /ark-survival-evolved/ URLs)
  get a friendly "this is an ASE mod" error
* validation of a server's mod list (format, ASE ids, duplicates, active+passive,
  required map mods, unknown / non-ASA mods, console compatibility)
* update tracking per server (steam.ModUpdateTracker): baseline at server start,
  periodic check thread -> BUS event `mods_update` {server_id, mods:[...]} + callbacks.
  ModService never restarts servers itself; the Manager/Scheduler decide (see CONTRACT_CHANGES).
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .events import BUS, toast
from .steam import ModInfo, ModInfoClient, ModUpdateTracker

_log = logging.getLogger(__name__)

ASE_MIN_DIGITS = 9            # Steam Workshop ids are 9-10 digits; ASA CurseForge project ids are 6-7 digits
NEG_TTL = 600.0               # remember "not found"/"not ASA" for 10 min
MAX_IDS_PER_CALL = 100
MANY_MODS = 30

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,120}$")
_SPLIT_RE = re.compile(r"[\s,;]+")


def _issue(level: str, key: str, text: str, mod_id: Optional[str] = None, fix: Optional[dict] = None,
           **params) -> dict:
    return {"level": level, "key": key, "text": text, "params": params, "mod_id": mod_id, "fix": fix}


def _project_id(raw: str) -> dict:
    d = raw.lstrip("0")
    if not d.isascii() or not d.isdigit() or len(d) < 4:
        return {"kind": "invalid"}
    if len(d) >= ASE_MIN_DIGITS:
        return {"kind": "ase", "reason": "workshop_id", "id": d}
    return {"kind": "id", "id": d}


def parse_mod_input(q: Any) -> dict:
    """Classify one user input. -> {kind: id|slug|ase|other_game|invalid|empty, id?, slug?}"""
    s = str(q or "").strip().strip("<>\"'")
    if not s:
        return {"kind": "empty"}
    low = s.lower()
    if "steamcommunity.com" in low or "steampowered.com" in low:
        return {"kind": "ase", "reason": "workshop_url"}
    if "curseforge.com" in low or low.startswith(("http://", "https://", "www.")):
        url = s if "://" in s else "https://" + s
        try:
            u = urllib.parse.urlsplit(url)
        except ValueError:
            return {"kind": "invalid"}
        host = (u.hostname or "").lower()
        parts = [p for p in u.path.split("/") if p]
        qs = urllib.parse.parse_qs(u.query)
        if u.scheme not in ("http", "https") or not (host == "curseforge.com" or host.endswith(".curseforge.com")):
            return {"kind": "invalid"}
        if "projectId" in qs or "projectid" in qs:
            v = (qs.get("projectId") or qs.get("projectid"))[0]
            return _project_id(v)
        if len(parts) >= 2 and parts[0].lower() == "projects":
            return _project_id(parts[1])
        if parts and parts[0].lower() in ("ark-survival-evolved", "ark"):
            return {"kind": "ase", "reason": "ase_curseforge"}
        if len(parts) >= 3 and parts[0].lower() == "ark-survival-ascended" and parts[1].lower() == "mods":
            slug = parts[2].lower()
            return {"kind": "slug", "slug": slug} if _SLUG_RE.match(slug) else {"kind": "invalid"}
        if parts and parts[0].lower() not in ("ark-survival-ascended",):
            return {"kind": "other_game", "game": parts[0]}
        return {"kind": "invalid"}
    digits = re.findall(r"\d+", s)
    if digits and (s.isdigit() or re.search(r"\(\s*\d+\s*\)\s*$", s) or re.fullmatch(r"[#\s]*\d+\s*", s)):
        return _project_id(digits[-1])
    if _SLUG_RE.match(low) and "-" in low:
        return {"kind": "slug", "slug": low}
    return {"kind": "invalid"}


def _ids_of(entries: Iterable[Any]) -> List[str]:
    out = []
    for m in entries or []:
        mid = m.get("id") if isinstance(m, dict) else m
        out.append(str(mid if mid is not None else "").strip())
    return out


class ModService:
    """Thread-safe facade used by the API, the Manager and the Doctor."""

    def __init__(self, store, data_dir, *, http_get: Optional[Callable] = None, maps: Optional[list] = None,
                 check_interval_min: float = 30.0, workers: int = 4):
        self.store = store
        self.data_dir = Path(data_dir)
        self.state_dir = self.data_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._client = ModInfoClient(cache_file=str(self.state_dir / "mods_cache.json"), http_get=http_get)
        self._lock = threading.RLock()
        self._neg: Dict[int, tuple] = {}
        self._trackers: Dict[str, ModUpdateTracker] = {}
        self._updates: Dict[str, dict] = {}         # sid -> {"mods": [...], "at": ts, "sig": frozenset}
        self._last_check: Dict[str, float] = {}
        self._callbacks: List[Callable[[str, list], None]] = []
        self._maps = maps
        self._manager = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.default_interval_min = check_interval_min
        self.workers = max(1, int(workers))

    # ------------------------------------------------------------------ wiring
    def attach(self, manager) -> None:
        """Register Manager hooks (baseline after every start)."""
        self._manager = manager
        try:
            manager.on("started", lambda sid, info=None: self.mark_started_async(sid))
        except Exception as e:  # noqa: BLE001
            _log.warning("ModService: cannot register manager hook: %s", e)

    def on_update(self, fn: Callable[[str, list], None]) -> None:
        """fn(server_id, mods:list[dict]) when new mod versions are published for a running server."""
        with self._lock:
            self._callbacks.append(fn)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mods-update-check", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    @property
    def manager(self):
        if self._manager is not None:
            return self._manager
        from . import services
        return services.manager

    @property
    def client(self) -> ModInfoClient:
        try:
            key = str(self.store.app().get("curseforge_api_key") or "").strip()
        except Exception:  # noqa: BLE001
            key = ""
        self._client.api_key = key or None
        return self._client

    def maps(self) -> list:
        if self._maps is None:
            try:
                from .paths import resource
                self._maps = json.loads(resource("data", "maps.json").read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                _log.warning("maps.json not readable: %s", e)
                self._maps = []
        return self._maps or []

    def map_mod(self, map_name: str) -> Optional[dict]:
        for m in self.maps():
            if str(m.get("map_name") or m.get("id")) == str(map_name) and m.get("mod_id"):
                return m
        return None

    # ------------------------------------------------------------------ info
    def get_infos(self, ids: Iterable[Any], force: bool = False) -> Dict[int, ModInfo]:
        wanted = ModInfoClient.parse_ids(ids)[:MAX_IDS_PER_CALL]
        now = time.time()
        out: Dict[int, ModInfo] = {}
        todo: List[int] = []
        with self._lock:
            for i in wanted:
                n = self._neg.get(i)
                if n and not force and now - n[0] < NEG_TTL:
                    out[i] = n[1]
                else:
                    todo.append(i)
        client = self.client
        if todo:
            if client.api_key or len(todo) == 1 or self.workers == 1:
                res = client.get_mods(todo, force=force)
            else:
                res = {}
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(self.workers, len(todo))) as ex:
                    for part in ex.map(lambda i: client.get_mods([i], force=force), todo):
                        res.update(part)
            with self._lock:
                for i, mi in res.items():
                    if not mi.found and mi.error_code in ("not_found", "not_asa"):
                        self._neg[i] = (now, mi)
                    else:
                        self._neg.pop(i, None)
            out.update(res)
        return {i: out[i] for i in wanted if i in out}

    def info(self, ids: Iterable[Any], force: bool = False) -> List[dict]:
        return [mi.to_api() for mi in self.get_infos(ids, force=force).values()]

    def cached_info(self, mod_id: Any) -> Optional[dict]:
        mi = self._client.cached(mod_id)
        if mi is None:
            with self._lock:
                n = self._neg.get(int(mod_id)) if str(mod_id).isdigit() else None
            return n[1].to_api() if n else None
        return mi.to_api()

    # ------------------------------------------------------------------ resolve
    def resolve_one(self, q: Any, lookup: bool = True) -> dict:
        p = parse_mod_input(q)
        res = {"query": str(q or "").strip(), "ok": False, "id": None, "info": None, "error_key": None,
               "error": None, "params": {}, "warnings": []}
        kind = p["kind"]
        if kind == "empty":
            res.update(error_key="mods.error.empty", error="Please paste a CurseForge link or mod ID.")
            return res
        if kind == "ase":
            res.update(error_key="mods.error.ase", params={"reason": p.get("reason", "")},
                       error="This is an ARK: Survival Evolved (ASE) mod. ASA only uses mods from CurseForge "
                             "(curseforge.com/ark-survival-ascended). Search the mod there and paste that link "
                             "or its Project ID.")
            return res
        if kind == "other_game":
            res.update(error_key="mods.error.other_game", params={"game": p.get("game", "")},
                       error="This CurseForge link belongs to another game ({game}). Use a mod from "
                             "curseforge.com/ark-survival-ascended.")
            return res
        if kind == "invalid":
            res.update(error_key="mods.error.invalid",
                       error="That does not look like a mod. Paste the CurseForge link or the Project ID "
                             "(a number like 928708, shown on the mod page under 'About Project').")
            return res
        info: Optional[ModInfo] = None
        try:
            if kind == "slug":
                if not lookup:
                    res.update(error_key="mods.error.offline_slug", error="Looking up the link needs internet.")
                    return res
                info = self.client.id_for_slug(p["slug"])
                if info is None:
                    res.update(error_key="mods.error.not_found", params={"id": p["slug"]},
                               error="No ASA mod found for '{id}'. Is the link complete?")
                    return res
            else:
                mid = int(p["id"])
                if lookup:
                    info = self.get_infos([mid]).get(mid)
                else:
                    c = self._client.cached(mid)
                    info = c
        except Exception as e:  # noqa: BLE001 - network problems: id is still usable
            _log.info("mod resolve lookup failed: %s", e)
            if kind == "slug":
                res.update(error_key="mods.error.network", params={"detail": str(e)[:120]},
                           error="CurseForge could not be reached. Paste the Project ID instead or try again.")
                return res
            info = None
        if kind == "id" and (info is None or (not info.found and info.error_code in ("network", "pending", ""))):
            res.update(ok=True, id=str(p["id"]), info=info.to_api() if info else None)
            res["warnings"].append({"key": "mods.warn.unverified", "params": {"id": str(p["id"])},
                                    "text": "Could not check mod {id} right now (offline?). It was added anyway - "
                                            "the server downloads it at start."})
            return res
        if info is not None and not info.found:
            code = info.error_code or "not_found"
            key = "mods.error.not_asa" if code == "not_asa" else "mods.error.not_found"
            txt = ("Mod {id} is not an ARK: Survival Ascended mod." if code == "not_asa" else
                   "Mod {id} does not exist on CurseForge (deleted or hidden). A missing mod crashes the server "
                   "at start.")
            res.update(error_key=key, error=txt, params={"id": str(info.id or p.get("id") or p.get("slug"))},
                       info=info.to_api())
            return res
        assert info is not None
        res.update(ok=True, id=str(info.id), info=info.to_api())
        return res

    def resolve(self, q: Any, lookup: bool = True) -> dict:
        """Single or multiple inputs (comma/space/newline separated). Always has `results`;
        top-level fields mirror the first result for convenience."""
        tokens = [t for t in _SPLIT_RE.split(str(q or "").strip()) if t] or [""]
        # "Name (123)" contains spaces: keep it whole if it is the only parenthesised id
        if len(tokens) > 1 and re.search(r"\(\s*\d+\s*\)\s*$", str(q)) and str(q).count("(") == 1:
            tokens = [str(q)]
        results = [self.resolve_one(t, lookup=lookup) for t in tokens[:MAX_IDS_PER_CALL]]
        seen, uniq = set(), []
        for r in results:
            if r["ok"] and r["id"] in seen:
                continue
            seen.add(r["id"])
            uniq.append(r)
        out = dict(uniq[0])
        out["results"] = uniq
        return out

    # ------------------------------------------------------------------ validation
    def validate(self, server: Any, lookup: bool = False) -> dict:
        """Check a server's mod configuration. server = dict or server id.
        lookup=False uses cached CurseForge info only (fast, offline-safe)."""
        srv = self.store.server(server) if isinstance(server, str) else dict(server)
        issues: List[dict] = []
        mods = [m for m in srv.get("mods") or []]
        active = [m for m in mods if not isinstance(m, dict) or m.get("enabled", True)]
        active_ids = _ids_of(active)
        all_ids = _ids_of(mods)
        passive_ids = _ids_of(srv.get("passive_mods") or [])
        seen: Dict[str, int] = {}
        for mid in all_ids:
            seen[mid] = seen.get(mid, 0) + 1
        pseen: Dict[str, int] = {}
        for mid in passive_ids:
            pseen[mid] = pseen.get(mid, 0) + 1
        for mid in list(dict.fromkeys(all_ids + passive_ids)):
            if not mid.isdigit():
                issues.append(_issue("error", "mods.issue.invalid_id", "'{id}' is not a valid mod ID (numbers only).",
                                     mid, id=mid))
                continue
            if len(mid.lstrip("0")) >= ASE_MIN_DIGITS:
                issues.append(_issue("error", "mods.issue.ase_id", "{id} looks like an ASE Steam Workshop ID. ASA "
                                     "only loads CurseForge mods.", mid, fix={"action": "remove_mod", "mod_id": mid},
                                     id=mid))
        for mid, n in list(seen.items()) + list(pseen.items()):
            if n > 1:
                issues.append(_issue("warn", "mods.issue.duplicate", "Mod {id} is in the list {n} times.", mid,
                                     fix={"action": "dedupe_mods"}, id=mid, n=n))
        for mid in set(active_ids) & set(passive_ids):
            issues.append(_issue("warn", "mods.issue.active_and_passive",
                                 "Mod {id} is both active and passive - keep it in one list only.", mid, id=mid))
        map_name = srv.get("custom_map") or srv.get("map")
        mm = self.map_mod(map_name) if map_name else None
        if mm and str(mm["mod_id"]) not in active_ids:
            issues.append(_issue("warn", "mods.issue.map_mod_missing",
                                 "The map {map} needs mod {id}. Add it to the active mods.", str(mm["mod_id"]),
                                 fix={"action": "add_mod", "mod_id": str(mm["mod_id"])},
                                 map=mm.get("name") or map_name, id=str(mm["mod_id"])))
        if len(set(active_ids)) > MANY_MODS:
            issues.append(_issue("info", "mods.issue.many_mods", "{n} mods: the server will need longer to start "
                                 "and players longer to join.", None, n=len(set(active_ids))))
        valid = [m for m in dict.fromkeys(active_ids + passive_ids + all_ids) if m.isdigit() and len(m) < ASE_MIN_DIGITS]
        infos: Dict[str, dict] = {}
        if valid:
            if lookup:
                for i, mi in self.get_infos(valid).items():
                    infos[str(i)] = mi.to_api()
            else:
                for m in valid:
                    c = self.cached_info(m)
                    if c:
                        infos[m] = c
        plat = str(srv.get("platforms") or "ALL").upper()
        consoles = plat == "ALL" or "PS5" in plat or "XSX" in plat
        for mid in valid:
            i = infos.get(mid)
            if not i:
                continue
            if mid not in active_ids and mid not in passive_ids:
                continue                                   # disabled mods: shown, not checked
            if not i.get("found") and i.get("error_code") == "not_found":
                issues.append(_issue("error", "mods.issue.not_found", "Mod {id} no longer exists on CurseForge. "
                                     "The server would crash about 40 s after start.", mid,
                                     fix={"action": "remove_mod", "mod_id": mid}, id=mid))
            elif not i.get("found") and i.get("error_code") == "not_asa":
                issues.append(_issue("error", "mods.issue.not_asa", "Mod {id} ({name}) is not an ASA mod.", mid,
                                     fix={"action": "remove_mod", "mod_id": mid}, id=mid, name=i.get("name") or ""))
            elif consoles and i.get("crossplay") is False and mid in active_ids:
                issues.append(_issue("warn", "mods.issue.not_crossplay", "{name} has no console version - PS5/Xbox "
                                     "players cannot join while it is active.", mid, id=mid,
                                     name=i.get("name") or mid))
        level = "error" if any(x["level"] == "error" for x in issues) else (
            "warn" if any(x["level"] == "warn" for x in issues) else "ok")
        return {"ok": level != "error", "level": level, "issues": issues, "mods": infos,
                "active": [m for m in dict.fromkeys(active_ids)], "passive": passive_ids}

    # ------------------------------------------------------------------ update tracking
    def tracker(self, sid: str) -> ModUpdateTracker:
        with self._lock:
            t = self._trackers.get(sid)
            if t is None:
                t = ModUpdateTracker(str(self.state_dir / f"mods_baseline_{sid}.json"))
                self._trackers[sid] = t
            return t

    def _active_ids(self, sid: str) -> List[str]:
        srv = self.store.server(sid)
        ids = [m for m in _ids_of([m for m in srv.get("mods") or []
                                   if not isinstance(m, dict) or m.get("enabled", True)])
               if m.isdigit() and len(m) < ASE_MIN_DIGITS]
        ids += [m for m in _ids_of(srv.get("passive_mods") or []) if m.isdigit() and len(m) < ASE_MIN_DIGITS]
        return list(dict.fromkeys(ids))

    def mark_started(self, sid: str) -> None:
        """Baseline = newest server files right now (the server downloads them on every start)."""
        try:
            ids = self._active_ids(sid)
        except KeyError:
            return
        infos = self.get_infos(ids, force=True) if ids else {}
        self.tracker(sid).mark_started(infos)
        with self._lock:
            had = self._updates.pop(sid, None)
            self._last_check[sid] = time.time()
        if had:
            BUS.publish("mods_update", {"server_id": sid, "mods": []}, sid)

    def mark_started_async(self, sid: str) -> None:
        threading.Thread(target=self._safe, args=(self.mark_started, sid), name=f"mods-baseline-{sid}",
                         daemon=True).start()

    @staticmethod
    def _safe(fn, *a):
        try:
            fn(*a)
        except Exception:  # noqa: BLE001
            _log.exception("mods background task failed")

    def check_updates(self, sid: str) -> List[dict]:
        """Compare the newest server files with the baseline; publish when something new appears."""
        ids = self._active_ids(sid)
        with self._lock:
            self._last_check[sid] = time.time()
        if not ids:
            return []
        tr = self.tracker(sid)
        infos = self.get_infos(ids, force=True)
        if not tr.baseline:
            # no baseline (manager restarted while the server ran / first run) -> take the current state
            tr.mark_started(infos)
            return []
        changed = tr.check(infos)
        mods = [{"id": str(m.id), "name": m.name, "file_id": m.latest_file_id, "file_name": m.latest_file_name,
                 "updated": m.latest_file_date} for m in changed]
        sig = frozenset((m["id"], m["file_id"]) for m in mods)
        with self._lock:
            prev = self._updates.get(sid)
            new = bool(mods) and (prev is None or prev.get("sig") != sig)
            if mods:
                self._updates[sid] = {"mods": mods, "at": time.time(), "sig": sig}
            else:
                self._updates.pop(sid, None)
            callbacks = list(self._callbacks)
        if new:
            BUS.publish("mods_update", {"server_id": sid, "mods": mods}, sid)
            toast("info", "mods.toast.update_available", "{n} mod update(s) available - a restart installs them.",
                  server_id=sid, n=len(mods), names=", ".join(m["name"] or m["id"] for m in mods))
            for fn in callbacks:
                try:
                    fn(sid, mods)
                except Exception:  # noqa: BLE001
                    _log.exception("mods_update callback failed")
        return mods

    def updates_available(self, sid: str) -> List[dict]:
        with self._lock:
            u = self._updates.get(sid)
            return [dict(m) for m in u["mods"]] if u else []

    def last_check(self, sid: str) -> Optional[float]:
        with self._lock:
            return self._last_check.get(sid)

    def _interval_s(self, srv: dict) -> float:
        au = srv.get("auto_update") or {}
        try:
            minutes = float(au.get("check_every_min") or self.default_interval_min)
        except (TypeError, ValueError):
            minutes = self.default_interval_min
        return max(15.0, minutes) * 60.0       # cfwidget caches 1 h; never poll faster than 15 min

    def _loop(self) -> None:
        while not self._stop.wait(30.0):
            self.tick()

    def tick(self, now: Optional[float] = None) -> None:
        """One scheduler pass (public for tests)."""
        now = now or time.time()
        mgr = self.manager
        try:
            servers = self.store.servers()
        except Exception:  # noqa: BLE001
            return
        for srv in servers:
            sid = srv["id"]
            try:
                if mgr is None or not mgr.is_running(sid):
                    continue
                if not srv.get("mods") and not srv.get("passive_mods"):
                    continue
                last = self._last_check.get(sid, 0.0)
                if now - last < self._interval_s(srv):
                    continue
                self.check_updates(sid)
            except Exception:  # noqa: BLE001
                _log.exception("mod update check for %s failed", sid)

    # ------------------------------------------------------------------ overview for the UI
    def server_mods(self, sid: str, lookup: bool = False) -> dict:
        srv = self.store.server(sid)
        v = self.validate(srv, lookup=lookup)
        rows = []
        for m in srv.get("mods") or []:
            mid = str(m.get("id") if isinstance(m, dict) else m)
            rows.append({"id": mid, "enabled": bool(m.get("enabled", True)) if isinstance(m, dict) else True,
                         "passive": False, "info": v["mods"].get(mid)})
        for mid in _ids_of(srv.get("passive_mods") or []):
            rows.append({"id": mid, "enabled": True, "passive": True, "info": v["mods"].get(mid)})
        return {"mods": rows, "issues": v["issues"], "level": v["level"],
                "updates_available": self.updates_available(sid), "last_check": self.last_check(sid),
                "api_key_set": bool(self.client.api_key)}
