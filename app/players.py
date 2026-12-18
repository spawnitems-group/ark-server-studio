"""players.py - online players, join/leave history, chat and moderation via RCON (ENGINE-B).

PlayerService(manager, store, data_dir=None)
* one background thread; for every *running* server: ListPlayers every 10 s and GetChat every 3 s
  through manager.rcon() (the Manager owns the persistent, thread-safe RCON connection)
* join/leave diff -> BUS `players` {players, joined, left, count} (+ `log` lines) and callbacks
  registered with on("join"|"leave"|"chat"|"players", fn(sid, data)) - e.g. Discord (OPS)
* persistent recent players: <data>/state/players_<sid>.json (name, eos_id, first_seen, last_seen,
  sessions, playtime_s, names) + manager-side ban/whitelist records and queued actions
* chat: GetChat is a destructive read, so this service is the ONLY consumer; lines go to a ring
  buffer (500), BUS `chat` events and <data>/state/chat_<sid>.jsonl (trimmed)
* actions: kick, ban, unban, whitelist (AllowPlayerToJoinNoCheck), unwhitelist
  (DisallowPlayerToJoinNoCheck), message (ServerChatTo "<EOS>" text)
* ban/whitelist lists: ASA has no documented RCON command that lists bans. The server reads
  BanList.txt / PlayersJoinNoCheckList.txt (next to ArkAscendedServer.exe, ShooterGame/Binaries/Win64)
  only at startup. We show the union of those files (read-only) and our own records. Ban/whitelist
  changes while the server is stopped are queued and applied via RCON right after the next start.
"""
from __future__ import annotations

import collections
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .events import BUS, log_event
from .rcon import RconError, check_player_id, is_no_response, parse_chat, parse_list_players
from .util import atomic_write_json, atomic_write_text

_log = logging.getLogger(__name__)

ACTIONS = ("kick", "ban", "unban", "whitelist", "unwhitelist", "message")
QUEUEABLE = ("ban", "unban", "whitelist", "unwhitelist")
MAX_RECENT = 1000
CHAT_RING = 500
CHAT_FILE_MAX = 2 * 1024 * 1024
_ID_IN_LINE = re.compile(r"\b([0-9a-fA-F]{32}|\d{17})\b")
_RCON_ERRORS = (RconError, OSError, RuntimeError, ValueError, TimeoutError)


class PlayerActionError(Exception):
    """Expected, user-explainable error (the API maps it to an ApiError)."""

    def __init__(self, status: int, key: str, text: str, **params):
        super().__init__(text)
        self.status, self.key, self.text, self.params = status, key, text, params


class _ServerState:
    def __init__(self, sid: str):
        self.sid = sid
        self.lock = threading.RLock()
        self.online: Dict[str, dict] = {}        # key -> {name, eos_id, id_kind, since}
        self.baseline_done = False               # first poll in this manager run: no join spam
        self.was_running = False
        self.next_players = 0.0
        self.next_chat = 0.0
        self.errors = 0
        self.last_ok: Optional[float] = None
        self.last_error: Optional[str] = None
        self.chat: "collections.deque[dict]" = collections.deque(maxlen=CHAT_RING)
        self.data: Dict[str, Any] = {"recent": {}, "banned": [], "whitelist": [], "pending": []}
        self.loaded = False
        self.dirty = False
        self.last_save = 0.0
        self.pending_applied = False


class PlayerService:
    def __init__(self, manager, store, data_dir=None, *, poll_players: float = 10.0, poll_chat: float = 3.0,
                 tick: float = 1.0, rcon_timeout: float = 8.0):
        self.manager = manager
        self.store = store
        if data_dir is None:
            from . import services
            data_dir = services.data_dir
        self.state_dir = Path(data_dir) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.poll_players, self.poll_chat, self.tick_s, self.rcon_timeout = poll_players, poll_chat, tick, rcon_timeout
        self._states: Dict[str, _ServerState] = {}
        self._lock = threading.Lock()
        self._callbacks: Dict[str, List[Callable]] = collections.defaultdict(list)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        try:
            self.manager.on("stopped", lambda sid, info=None: self._server_down(sid, "stopped"))
            self.manager.on("crashed", lambda sid, info=None: self._server_down(sid, "crashed"))
            self.manager.on("ready", lambda sid, info=None: self._kick_poll(sid))
        except Exception as e:  # noqa: BLE001
            _log.debug("manager hooks unavailable: %s", e)
        self._thread = threading.Thread(target=self._loop, name="players-poll", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)
        with self._lock:
            states = list(self._states.values())
        for st in states:
            self._save(st, force=True)

    def on(self, event: str, fn: Callable[[str, dict], None]) -> None:
        """event: join | leave | chat | players ; fn(server_id, data)"""
        self._callbacks[event].append(fn)

    def _emit(self, event: str, sid: str, data: dict) -> None:
        for fn in list(self._callbacks.get(event, [])):
            try:
                fn(sid, data)
            except Exception:  # noqa: BLE001
                _log.exception("players callback %s failed", event)

    # ------------------------------------------------------------------ state / persistence
    def _state(self, sid: str) -> _ServerState:
        with self._lock:
            st = self._states.get(sid)
            if st is None:
                st = self._states[sid] = _ServerState(sid)
        if not st.loaded:
            with st.lock:
                if not st.loaded:
                    self._load(st)
        return st

    def _players_file(self, sid: str) -> Path:
        return self.state_dir / f"players_{sid}.json"

    def _chat_file(self, sid: str) -> Path:
        return self.state_dir / f"chat_{sid}.jsonl"

    def _load(self, st: _ServerState) -> None:
        try:
            d = json.loads(self._players_file(st.sid).read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k in ("recent", "banned", "whitelist", "pending"):
                    if isinstance(d.get(k), type(st.data[k])):
                        if k == "recent":
                            st.data[k] = {key: v for key, v in d[k].items() if isinstance(v, dict)}
                        else:
                            st.data[k] = [v for v in d[k] if isinstance(v, dict)
                                          and isinstance(v.get("eos_id"), str)
                                          and (k != "pending" or (isinstance(v.get("action"), str)
                                                                  and v["action"] in QUEUEABLE))]
        except (OSError, ValueError):
            pass
        try:
            lines = self._chat_file(st.sid).read_text(encoding="utf-8", errors="replace").splitlines()[-CHAT_RING:]
        except OSError:
            lines = []
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if isinstance(e, dict):
                st.chat.append(e)
        st.loaded = True

    def _save(self, st: _ServerState, force: bool = False) -> None:
        with st.lock:
            if not st.dirty or (not force and time.time() - st.last_save < 30):
                return
            rec = st.data["recent"]
            if len(rec) > MAX_RECENT:
                keep = sorted(rec.items(), key=lambda kv: kv[1].get("last_seen", 0), reverse=True)[:MAX_RECENT]
                st.data["recent"] = dict(keep)
            snapshot = json.loads(json.dumps(st.data))
            st.dirty = False
            st.last_save = time.time()
        try:
            atomic_write_json(self._players_file(st.sid), snapshot, indent=1, fsync=False)
        except OSError as e:
            _log.warning("cannot save players of %s: %s", st.sid, e)

    def _append_chat_file(self, sid: str, entries: List[dict]) -> None:
        p = self._chat_file(sid)
        try:
            with open(p, "a", encoding="utf-8") as f:
                for e in entries:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
            if p.stat().st_size > CHAT_FILE_MAX:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-CHAT_RING:]
                atomic_write_text(p, "\n".join(lines) + "\n", fsync=False)
        except OSError as e:
            _log.debug("chat file %s: %s", p, e)

    # ------------------------------------------------------------------ polling
    def _loop(self) -> None:
        while not self._stop.wait(self.tick_s):
            try:
                servers = self.store.servers()
            except Exception:  # noqa: BLE001
                continue
            for srv in servers:
                if self._stop.is_set():
                    break
                try:
                    self.poll_server(srv["id"])
                except Exception:  # noqa: BLE001
                    _log.exception("player poll of %s failed", srv.get("id"))

    def _running(self, sid: str) -> bool:
        try:
            return bool(self.manager.is_running(sid))
        except Exception:  # noqa: BLE001
            return False

    def _kick_poll(self, sid: str) -> None:
        st = self._state(sid)
        with st.lock:
            st.next_players = st.next_chat = 0.0
            st.errors = 0

    def poll_server(self, sid: str, now: Optional[float] = None) -> None:
        """One polling step for one server (public for tests)."""
        now = now or time.time()
        st = self._state(sid)
        if not self._running(sid):
            if st.was_running or st.online:
                self._server_down(sid, "stopped")
            return
        if not st.was_running:
            with st.lock:
                st.was_running = True
                st.pending_applied = False
        if now >= st.next_players:
            self._poll_players(st, now)
        if now >= st.next_chat and st.last_ok is not None:
            self._poll_chat(st, now)
        self._save(st)

    def _backoff(self, st: _ServerState, base: float) -> float:
        return min(60.0, base * (1 + st.errors))

    def _poll_players(self, st: _ServerState, now: float) -> None:
        try:
            out = self.manager.rcon(st.sid, "ListPlayers", timeout=self.rcon_timeout)
        except _RCON_ERRORS as e:
            with st.lock:
                st.errors += 1
                st.last_error = str(e)[:300]
                st.next_players = now + self._backoff(st, self.poll_players)
            _log.debug("ListPlayers %s failed (%s)", st.sid, e)
            return
        players = parse_list_players(out or "")
        with st.lock:
            st.errors = 0
            st.last_ok = now
            st.last_error = None
            st.next_players = now + self.poll_players
        self._apply_players(st, players, now)
        if not st.pending_applied:
            st.pending_applied = True
            self._apply_pending(st)

    def _apply_players(self, st: _ServerState, players, now: float) -> None:
        current: Dict[str, dict] = {}
        for p in players:
            known = p.id_kind != "unknown"
            key = p.player_id if known else "name:" + p.name
            current[key] = {"name": p.name, "eos_id": p.player_id if known else "", "id_kind": p.id_kind}
        joined, left = [], []
        with st.lock:
            first = not st.baseline_done
            for key, info in current.items():
                prev = st.online.get(key)
                if prev is None:
                    entry = dict(info, since=now)
                    st.online[key] = entry
                    if not first:
                        joined.append(dict(entry))
                    self._remember(st, key, info, now, new_session=True)
                else:
                    prev["name"] = info["name"]
                    self._remember(st, key, info, now, new_session=False)
            for key in list(st.online):
                if key not in current:
                    entry = st.online.pop(key)
                    self._close_session(st, key, now, entry)
                    left.append(dict(entry, duration_s=round(now - entry.get("since", now))))
            st.baseline_done = True
            online = sorted((dict(v) for v in st.online.values()), key=lambda d: d.get("since", 0))
        if joined or left or first:
            self._publish_players(st.sid, online, joined, left)

    def _publish_players(self, sid: str, online: List[dict], joined: List[dict], left: List[dict],
                         reason: Optional[str] = None) -> None:
        data = {"players": online, "joined": joined, "left": left, "count": len(online)}
        if reason:
            data["reason"] = reason
        BUS.publish("players", data, sid)
        for p in joined:
            log_event(f"{p['name']} joined ({p.get('eos_id') or '?'})", server_id=sid)
            self._emit("join", sid, p)
        for p in left:
            log_event(f"{p['name']} left after {int(p.get('duration_s', 0)) // 60} min", server_id=sid)
            self._emit("leave", sid, p)
        self._emit("players", sid, data)

    def _remember(self, st: _ServerState, key: str, info: dict, now: float, new_session: bool) -> None:
        rec = st.data["recent"].get(key)
        if rec is None:
            rec = st.data["recent"][key] = {"name": info["name"], "eos_id": info.get("eos_id", ""),
                                            "first_seen": now, "last_seen": now, "sessions": 0,
                                            "playtime_s": 0, "names": [info["name"]]}
        if rec.get("name") != info["name"]:
            names = rec.setdefault("names", [])
            if info["name"] not in names:
                names.append(info["name"])
                del names[:-10]
            rec["name"] = info["name"]
        if new_session:
            rec["sessions"] = int(rec.get("sessions", 0)) + 1
        rec["last_seen"] = now
        st.dirty = True

    def _close_session(self, st: _ServerState, key: str, now: float, entry: dict) -> None:
        rec = st.data["recent"].get(key)
        if rec is not None:
            rec["last_seen"] = now
            rec["playtime_s"] = int(rec.get("playtime_s", 0) + max(0.0, now - entry.get("since", now)))
            st.dirty = True

    def _server_down(self, sid: str, reason: str) -> None:
        st = self._state(sid)
        now = time.time()
        with st.lock:
            left = []
            for key in list(st.online):
                entry = st.online.pop(key)
                self._close_session(st, key, now, entry)
                left.append(dict(entry, duration_s=round(now - entry.get("since", now))))
            st.was_running = False
            st.last_ok = None
            st.pending_applied = False
            st.next_players = st.next_chat = 0.0
        if left:
            self._publish_players(sid, [], joined=[], left=left, reason=reason)
        self._save(st, force=True)

    def _poll_chat(self, st: _ServerState, now: float) -> None:
        try:
            out = self.manager.rcon(st.sid, "GetChat", timeout=self.rcon_timeout)
        except _RCON_ERRORS as e:
            st.next_chat = now + self._backoff(st, self.poll_chat)
            _log.debug("GetChat %s failed (%s)", st.sid, e)
            return
        st.next_chat = now + self.poll_chat
        lines = parse_chat(out)
        if lines:
            self._add_chat(st, [{"name": c.name, "text": c.text, "character": c.character, "kind": c.kind,
                                 "ts": now} for c in lines])

    def _add_chat(self, st: _ServerState, entries: List[dict]) -> None:
        with st.lock:
            st.chat.extend(entries)
        self._append_chat_file(st.sid, entries)
        for e in entries:
            BUS.publish("chat", e, st.sid)
            self._emit("chat", st.sid, e)

    # ------------------------------------------------------------------ queries
    def online(self, sid: str) -> List[dict]:
        st = self._state(sid)
        with st.lock:
            return sorted((dict(v) for v in st.online.values()), key=lambda d: d.get("since", 0))

    def count(self, sid: str) -> int:
        st = self._state(sid)
        with st.lock:
            return len(st.online)

    def chat(self, sid: str, limit: int = 500) -> List[dict]:
        st = self._state(sid)
        with st.lock:
            items = list(st.chat)
        return items[-max(1, min(int(limit), CHAT_RING)):]

    def _server_root(self, sid: str) -> Optional[Path]:
        try:
            p = self.manager.paths(sid)
            root = getattr(p, "root", None) or (p.get("root") if isinstance(p, dict) else None)
            if root:
                return Path(root)
        except Exception:  # noqa: BLE001
            pass
        try:
            srv = self.store.server(sid)
            path = self.store.install(srv.get("install_id")).get("path")
            return Path(path) if path else None
        except KeyError:
            return None

    def _ids_from_files(self, sid: str, filename: str) -> Dict[str, str]:
        root = self._server_root(sid)
        out: Dict[str, str] = {}
        if not root:
            return out
        for p in (root / "ShooterGame" / "Binaries" / "Win64" / filename, root / "ShooterGame" / "Saved" / filename):
            try:
                text = p.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            for m in _ID_IN_LINE.finditer(text):
                out.setdefault(m.group(1), str(p))
        return out

    @staticmethod
    def _merge_list(recent: dict, records: List[dict], files: Dict[str, str]) -> List[dict]:
        res: Dict[str, dict] = {}
        for eos, path in files.items():
            res[eos] = {"eos_id": eos, "name": (recent.get(eos) or {}).get("name", ""), "source": "file",
                        "file": path, "at": None, "pending": False}
        for r in records:
            eos = r.get("eos_id", "")
            e = res.setdefault(eos, {"eos_id": eos, "name": "", "file": None})
            e.update(name=r.get("name") or e.get("name") or (recent.get(eos) or {}).get("name", ""),
                     at=r.get("at"), source="manager" if e.get("file") is None else "both",
                     pending=bool(r.get("pending")))
        return sorted(res.values(), key=lambda d: ((d.get("name") or "").lower(), d["eos_id"]))

    def snapshot(self, sid: str) -> dict:
        self.store.server(sid)                 # KeyError -> 404
        st = self._state(sid)
        with st.lock:
            online = sorted((dict(v) for v in st.online.values()), key=lambda d: d.get("since", 0))
            online_keys = set(st.online)
            recent = []
            for key, r in st.data["recent"].items():
                d = dict(r)
                d["online"] = key in online_keys
                recent.append(d)
            recent.sort(key=lambda d: d.get("last_seen", 0), reverse=True)
            recent_map = {k: dict(v) for k, v in st.data["recent"].items()}
            banned_rec = [dict(x) for x in st.data["banned"]]
            white_rec = [dict(x) for x in st.data["whitelist"]]
            pending = [dict(x) for x in st.data["pending"]]
            polling = {"running": st.was_running, "last_ok": st.last_ok, "last_error": st.last_error,
                       "errors": st.errors}
        banned = self._merge_list(recent_map, banned_rec, self._ids_from_files(sid, "BanList.txt"))
        white = self._merge_list(recent_map, white_rec, self._ids_from_files(sid, "PlayersJoinNoCheckList.txt"))
        return {"online": online, "recent": recent[:200], "banned": banned, "whitelist": white,
                "pending": pending, "polling": polling, "count": len(online)}

    # ------------------------------------------------------------------ actions
    _COMMANDS = {"kick": "KickPlayer {id}", "ban": "BanPlayer {id}", "unban": "UnbanPlayer {id}",
                 "whitelist": "AllowPlayerToJoinNoCheck {id}", "unwhitelist": "DisallowPlayerToJoinNoCheck {id}"}
    _LIST_OF = {"ban": "banned", "unban": "banned", "whitelist": "whitelist", "unwhitelist": "whitelist"}

    def _name_of(self, st: _ServerState, eos: str) -> str:
        with st.lock:
            r = st.data["recent"].get(eos) or st.online.get(eos) or {}
            return r.get("name", "")

    def _record(self, st: _ServerState, action: str, eos: str, name: str, pending: bool) -> None:
        now = time.time()
        lst = self._LIST_OF[action]
        with st.lock:
            items = [x for x in st.data[lst] if x.get("eos_id") != eos]
            if action in ("ban", "whitelist"):
                items.append({"eos_id": eos, "name": name, "at": now, "pending": pending})
            st.data[lst] = items
            # a newer action on the same list replaces any older queued one (ban then unban = only unban)
            st.data["pending"] = [x for x in st.data["pending"]
                                  if not (x.get("eos_id") == eos and self._LIST_OF.get(x.get("action")) == lst)]
            if pending:
                st.data["pending"].append({"action": action, "eos_id": eos, "name": name, "at": now})
            st.dirty = True
        self._save(st, force=True)

    def action(self, sid: str, eos: str, action: str, text: Optional[str] = None, name: Optional[str] = None) -> dict:
        self.store.server(sid)                 # KeyError -> 404
        if action not in ACTIONS:
            raise PlayerActionError(404, "players.error.unknown_action", "Unknown action '{action}'.", action=action)
        try:
            eos = check_player_id(eos)
        except ValueError:
            raise PlayerActionError(400, "players.error.invalid_id",
                                    "'{id}' is not a valid player ID (32 characters, shown in the player list).",
                                    id=str(eos)[:64]) from None
        st = self._state(sid)
        name = " ".join(str(name or self._name_of(st, eos) or "").split())[:80]
        running = self._running(sid)
        if action == "message":
            msg = " ".join(str(text or "").split())
            if not msg:
                raise PlayerActionError(400, "players.error.empty_message", "Please enter a message.")
            if len(msg) > 500:
                raise PlayerActionError(400, "players.error.message_too_long", "The message is too long (max 500).")
            if not running:
                raise PlayerActionError(409, "players.error.not_running", "The server is not running.")
            out = self._rcon(sid, f'ServerChatTo "{eos}" {msg}')
            self._add_chat(st, [{"name": "SERVER", "text": msg, "character": "", "kind": "server_private",
                                 "to": name or eos, "ts": time.time()}])
            return {"ok": True, "applied": True, "output": "" if is_no_response(out) else (out or "").strip()}
        if not running:
            if action not in QUEUEABLE:
                raise PlayerActionError(409, "players.error.not_running", "The server is not running.")
            self._record(st, action, eos, name, pending=True)
            return {"ok": True, "applied": False, "queued": True, "message_key": "players.queued",
                    "message": "Saved - it is applied when the server starts."}
        out = self._rcon(sid, self._COMMANDS[action].format(id=eos))
        if action in QUEUEABLE:
            self._record(st, action, eos, name, pending=False)
        if action in ("kick", "ban"):
            self._kick_poll(sid)               # refresh the online list soon
        log_event(f"{action}: {name or eos}", server_id=sid)
        return {"ok": True, "applied": True, "output": "" if is_no_response(out) else (out or "").strip()}

    def _rcon(self, sid: str, cmd: str) -> str:
        try:
            return self.manager.rcon(sid, cmd, timeout=10.0)
        except _RCON_ERRORS as e:
            raise PlayerActionError(502, "rcon.error.failed", "The server did not answer the command: {detail}",
                                    detail=str(e)[:200]) from None

    def _apply_pending(self, st: _ServerState) -> None:
        with st.lock:
            todo = list(st.data["pending"])
        if not todo:
            return
        done = []
        for item in todo:
            cmd = self._COMMANDS.get(item.get("action"))
            try:
                eos = check_player_id(item.get("eos_id", ""))
            except ValueError:
                done.append(item)
                continue
            if not cmd:
                done.append(item)
                continue
            try:
                self.manager.rcon(st.sid, cmd.format(id=eos), timeout=10.0)
                done.append(item)
            except _RCON_ERRORS as e:
                _log.info("queued %s for %s not applied yet: %s", item.get("action"), eos, e)
                st.pending_applied = False
                break
        with st.lock:
            st.data["pending"] = [x for x in st.data["pending"] if x not in done]
            for item in done:
                lst = self._LIST_OF.get(item.get("action"))
                for x in st.data.get(lst, []) if lst else []:
                    if x.get("eos_id") == item.get("eos_id"):
                        x["pending"] = False
            st.dirty = True
        if done:
            log_event(f"applied {len(done)} queued player action(s)", server_id=st.sid)
        self._save(st, force=True)
