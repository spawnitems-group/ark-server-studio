"""ref_scheduler.py - stdlib-only recurring job scheduler + restart countdown + graceful stop.

Concepts
  * Job kinds: 'daily' (at HH:MM, optional weekdays 0=Mon..6=Sun), 'interval' (every N seconds,
    anchored -> no drift), 'once' (ISO datetime).
  * All times are naive LOCAL wall-clock datetimes (what the user typed in the UI).
    Non-existent local times (DST spring-forward gap) are normalised forward through
    time.mktime round-trip; ambiguous times (fall-back) fire once because next_run is
    persisted and compared as wall-clock.
  * `lead_s`: a job may fire *before* its nominal time (restart with 30-min countdown fires at
    03:30 for a 04:00 restart; the action gets `target` = 04:00).
  * Persistence: JSON (atomic tmp + os.replace), stores next_run/last_run per job, so missed runs
    after a manager/PC restart are detected.
  * Catch-up (misfire) policy per job:  'skip' (default for restart/rcon - a 04:00 restart at
    11:00 is unwanted) or 'run_once' (default for backup/update_check - coalesced: one run, not N).
    A run is "on time" if late <= grace_s.
  * Busy lock: server-mutating actions (restart/backup/update/stop) never overlap; a due job that
    finds the lock held is deferred by `retry_s` instead of dropped.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

MAX_DEFER_S = 2 * 3600                # a job deferred (busy) longer than this counts as missed
MUTATING = {"restart", "backup", "trial", "update", "stop", "start"}
DEFAULT_MISFIRE = {"restart": "skip", "rcon": "skip", "backup": "run_once", "trial": "skip", "update_check": "run_once",
                   "update": "skip", "stop": "skip", "start": "skip", "broadcast": "skip"}


class RealClock:
    def now(self) -> _dt.datetime:
        return _dt.datetime.now().replace(microsecond=0)

    def time(self) -> float:
        return time.time()

    def sleep(self, s: float) -> None:
        if s > 0:
            time.sleep(s)


def normalize_local(dt: _dt.datetime) -> _dt.datetime:
    """Map a naive local datetime through the OS tz rules (DST gap -> moved forward)."""
    try:
        ts = time.mktime(dt.timetuple())
        return _dt.datetime.fromtimestamp(ts).replace(microsecond=0)
    except (OverflowError, ValueError):
        return dt


@dataclass
class Job:
    id: str
    kind: str                       # daily | interval | once
    action: str                     # restart | backup | update_check | update | rcon | stop | start
    at: str = "04:00"               # daily: HH:MM ; once: ISO datetime
    weekdays: list = field(default_factory=lambda: list(range(7)))
    every_s: int = 0                # interval
    lead_s: int = 0                 # fire this many seconds before the nominal time
    params: dict = field(default_factory=dict)
    enabled: bool = True
    misfire: str = ""               # skip | run_once ('' -> DEFAULT_MISFIRE by action)
    grace_s: int = 120
    retry_s: int = 60
    next_run: Optional[str] = None  # ISO, nominal (target) time
    last_run: Optional[str] = None
    last_result: Optional[str] = None
    defer_until: Optional[str] = None   # set when the busy lock was held (own delay != misfire)

    def policy(self) -> str:
        return self.misfire or DEFAULT_MISFIRE.get(self.action, "skip")


def _parse(s):
    return _dt.datetime.fromisoformat(s) if s else None


def next_nominal(job: Job, after: _dt.datetime) -> Optional[_dt.datetime]:
    """First nominal time strictly after `after` (fire time = nominal - lead)."""
    if job.kind == "daily":
        hh, mm = (int(x) for x in job.at.split(":"))
        days = set(job.weekdays or range(7))
        d = after.date()
        for i in range(0, 9):
            day = d + _dt.timedelta(days=i)
            if day.weekday() not in days:
                continue
            cand = normalize_local(_dt.datetime(day.year, day.month, day.day, hh, mm))
            if cand - _dt.timedelta(seconds=job.lead_s) > after:
                return cand
        return None
    if job.kind == "interval":
        if job.every_s <= 0:
            return None
        prev = _parse(job.next_run)
        if prev is None:
            return after + _dt.timedelta(seconds=job.every_s)
        step = _dt.timedelta(seconds=job.every_s)
        if prev > after:
            return prev
        n = int((after - prev) / step) + 1          # anchored: skip whole periods, no drift
        return prev + n * step
    if job.kind == "once":
        t = _parse(job.at)
        return t if t and t > after else None
    raise ValueError(job.kind)


class Scheduler:
    def __init__(self, store: Path, execute: Callable[[Job, _dt.datetime], str], clock=None,
                 lock: Optional[threading.Lock] = None, on_log: Callable[[str], None] = print,
                 busy: Optional[Callable[[Job], bool]] = None):
        self.store = Path(store)
        self.execute = execute               # execute(job, target) -> result text ; may block
        self.clock = clock or RealClock()
        self.lock = lock or threading.Lock() # shared "server operation" lock
        self.log = on_log
        self.busy = busy                     # busy(job) -> True: defer (e.g. manager action running)
        self.jobs: dict = {}
        self._mx = threading.RLock()         # protects self.jobs + the store file
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self.load()

    # ------------------------------------------------------------ persistence
    def load(self):
        if self.store.exists():
            try:
                data = json.loads(self.store.read_text(encoding="utf-8"))
                known = set(Job.__dataclass_fields__)
                self.jobs = {j["id"]: Job(**{k: v for k, v in j.items() if k in known})
                             for j in data.get("jobs", [])}
            except (ValueError, TypeError, KeyError, AttributeError) as e:
                bad = self.store.with_suffix(".corrupt.json")
                os.replace(self.store, bad)
                self.log(f"scheduler store unreadable ({e}) -> moved to {bad.name}")
                self.jobs = {}
        now = self.clock.now()
        for j in self.jobs.values():
            if j.next_run is None:
                n = next_nominal(j, now)
                j.next_run = n.isoformat() if n else None

    def save(self):
        with self._mx:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.store.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": 1, "jobs": [asdict(j) for j in self.jobs.values()]},
                                      indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.store)

    def upsert(self, job: Job, save: bool = True):
        n = next_nominal(Job(**{**asdict(job), "next_run": None}), self.clock.now())
        job.next_run = n.isoformat() if n else None
        with self._mx:
            self.jobs[job.id] = job
            if save:
                self.save()
        self._wake.set()

    def remove(self, job_id: str, save: bool = True):
        with self._mx:
            self.jobs.pop(job_id, None)
            if save:
                self.save()

    # ------------------------------------------------------------ core
    def due(self, now: _dt.datetime) -> list:
        out = []
        for j in self.jobs.values():
            t = _parse(j.next_run)
            d = _parse(j.defer_until)
            if j.enabled and t is not None and t - _dt.timedelta(seconds=j.lead_s) <= now \
                    and (d is None or d <= now):
                out.append(j)
        return sorted(out, key=lambda j: j.next_run)

    def tick(self) -> list:
        """Run everything that is due. Returns list of (job_id, outcome). Synchronous."""
        with self._mx:
            return self._tick()

    def _tick(self) -> list:
        now = self.clock.now()
        results = []
        for j in self.due(now):
            target = _parse(j.next_run)
            fire_at = target - _dt.timedelta(seconds=j.lead_s)
            late = (now - fire_at).total_seconds()
            if late > j.grace_s and j.policy() == "skip" and \
                    (not j.defer_until or late > j.grace_s + MAX_DEFER_S):
                outcome = "missed"
                self.log(f"[{j.id}] missed by {int(late)} s -> skipped")
            else:
                mut = j.action in MUTATING
                is_busy = False
                if self.busy is not None:
                    try:
                        is_busy = bool(self.busy(j))
                    except Exception:  # noqa: BLE001
                        is_busy = False
                if is_busy or (mut and not self.lock.acquire(blocking=False)):
                    j.defer_until = (now + _dt.timedelta(seconds=j.retry_s)).isoformat()
                    results.append((j.id, "deferred"))
                    if is_busy and mut:
                        pass
                    continue
                try:
                    outcome = "ok: " + str(self.execute(j, target))
                except Exception as e:  # noqa: BLE001 - log and continue scheduling
                    outcome = f"error: {e}"
                finally:
                    if mut:
                        self.lock.release()
                j.last_run = now.isoformat()
            j.defer_until = None
            j.last_result = outcome
            nxt = next_nominal(j, max(now, target))
            if j.kind == "once":
                nxt, j.enabled = None, False
            j.next_run = nxt.isoformat() if nxt else None
            results.append((j.id, outcome))
        if results:
            self.save()
        return results

    def seconds_until_next(self) -> float:
        now = self.clock.now()
        with self._mx:
            times = [(_parse(j.defer_until) or _parse(j.next_run) - _dt.timedelta(seconds=j.lead_s))
                     for j in self.jobs.values() if j.enabled and j.next_run]
        if not times:
            return 60.0
        return max(0.0, min((t - now).total_seconds() for t in times))

    # ------------------------------------------------------------ thread
    def start(self):
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                self.log(f"scheduler tick failed: {e}")
            # cap at 30 s: survives sleep/hibernate and wall-clock jumps
            self._wake.wait(min(30.0, max(0.5, self.seconds_until_next())))
            self._wake.clear()


# ====================================================================== countdown
MESSAGES = {
    "de": {"min1": "Server-Neustart in 1 Minute! Bitte sicher ausloggen.",
           "min": "Server-Neustart in {n} Minuten.",
           "sec": "Server-Neustart in {n} Sekunden!",
           "now": "Server startet jetzt neu - bis gleich!",
           "abort": "Server-Neustart abgebrochen.",
           "reason": " Grund: {reason}"},
    "en": {"min1": "Server restart in 1 minute! Please log out safely.",
           "min": "Server restart in {n} minutes.",
           "sec": "Server restart in {n} seconds!",
           "now": "Server is restarting now - see you soon!",
           "abort": "Server restart cancelled.",
           "reason": " Reason: {reason}"},
}
DEFAULT_WARNINGS = [1800, 900, 600, 300, 60, 30, 10]


def countdown_message(remaining_s: int, lang: str = "de", reason: str = "", templates=None) -> str:
    """lang: 'de' | 'en' | 'both' (DE / EN in one Broadcast line)."""
    if lang == "both":
        return " / ".join(countdown_message(remaining_s, l, reason, templates) for l in ("de", "en"))
    t = {**MESSAGES[lang], **((templates or {}).get(lang, {}))}
    if remaining_s <= 0:
        msg = t["now"]
    elif remaining_s % 60 == 0 and remaining_s >= 60:
        msg = t["min1"] if remaining_s == 60 else t["min"].format(n=remaining_s // 60)
    else:
        msg = t["sec"].format(n=remaining_s)
    if reason and remaining_s > 0:
        msg += t["reason"].format(reason=reason)
    return msg


def abort_message(lang: str = "de", templates=None) -> str:
    if lang == "both":
        return " / ".join(abort_message(l, templates) for l in ("de", "en"))
    return {**MESSAGES[lang], **((templates or {}).get(lang, {}))}["abort"]


def plan_countdown(target: _dt.datetime, now: _dt.datetime, warnings=None) -> list:
    """[(when, remaining_s)] for warnings still in the future (late start -> fewer warnings,
    but always at least one 'immediately' warning if target is still ahead)."""
    ws = sorted(set(warnings or DEFAULT_WARNINGS), reverse=True)
    left = int((target - now).total_seconds())
    plan = [(target - _dt.timedelta(seconds=w), w) for w in ws if w <= left]
    if left > 0 and (not plan or left - plan[0][1] > 60):
        rem = left if left < 60 else left // 60 * 60          # announce whole minutes
        plan.insert(0, (now, rem))
    return plan


def run_countdown(target: _dt.datetime, broadcast: Callable[[str], None], clock=None,
                  warnings=None, lang="de", reason="", cancel: Optional[threading.Event] = None,
                  templates=None, players: Optional[Callable[[], int]] = None) -> bool:
    """Blocks until `target`, broadcasting warnings. Returns False if cancelled.
    If players() returns 0 at any point the countdown is cut short (nobody to warn)."""
    clock = clock or RealClock()
    cancel = cancel or threading.Event()
    for when, remaining in plan_countdown(target, clock.now(), warnings):
        while clock.now() < when:
            if cancel.is_set():
                _safe(broadcast, abort_message(lang, templates))
                return False
            clock.sleep(min(1.0, (when - clock.now()).total_seconds()))
        if players is not None and _safe(players) == 0:
            return not cancel.is_set()
        _safe(broadcast, countdown_message(remaining, lang, reason, templates))
    while clock.now() < target and not cancel.is_set():
        clock.sleep(min(1.0, (target - clock.now()).total_seconds()))
    if cancel.is_set():
        return False
    _safe(broadcast, countdown_message(0, lang, templates=templates))
    return True


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:  # noqa: BLE001 - a dead RCON must not break the sequence
        return None


# ====================================================================== graceful stop
def graceful_stop(rcon: Callable[[str], str], is_alive: Callable[[], bool], kill: Callable[[], None],
                  clock=None, wait_saved: Optional[Callable[[], object]] = None,
                  exit_timeout_s: float = 180.0, kill_wait_s: float = 15.0) -> dict:
    """SaveWorld -> (wait for save file to settle) -> DoExit -> wait for exit -> kill last resort.

    kill() must kill *our* PID tree (taskkill /PID <pid> /T /F), never by image name."""
    clock = clock or RealClock()
    rep = {"steps": [], "killed": False}
    if not is_alive():
        rep["steps"].append("not running")
        return rep
    try:
        r = rcon("SaveWorld")
        rep["steps"].append(f"SaveWorld: {str(r).strip()[:80]}")
        if wait_saved:
            wait_saved()
            rep["steps"].append("save settled")
    except Exception as e:  # noqa: BLE001
        rep["steps"].append(f"SaveWorld failed: {e}")
    try:
        rcon("DoExit")
        rep["steps"].append("DoExit sent")
    except Exception as e:  # noqa: BLE001 - DoExit often drops the connection: that is fine
        rep["steps"].append(f"DoExit: {e}")
    deadline = clock.time() + exit_timeout_s
    while clock.time() < deadline:
        if not is_alive():
            rep["steps"].append("exited")
            return rep
        clock.sleep(1.0)
    rep["steps"].append(f"no exit after {int(exit_timeout_s)} s -> kill")
    kill()
    rep["killed"] = True
    deadline = clock.time() + kill_wait_s
    while clock.time() < deadline and is_alive():
        clock.sleep(0.5)
    rep["steps"].append("killed" if not is_alive() else "STILL ALIVE after kill")
    return rep


def windows_kill_tree(pid: int) -> None:
    import subprocess
    subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


# ====================================================================== service (OPS)
import logging as _logging  # noqa: E402
import re as _re  # noqa: E402

from . import maintenance  # noqa: E402
from . import opsutil as U  # noqa: E402
from .opsutil import msg  # noqa: E402

_log = _logging.getLogger(__name__)

KINDS = ("restart", "stop", "start", "backup", "trial", "update", "rcon", "broadcast")
COUNTDOWN_KINDS = ("restart", "stop", "update")
DEFER_WINDOW_S = 60 * 60          # an update/mod restart is folded into a scheduled restart this close
AUTOPILOT_RETRY_S = 3 * 3600      # after a failed autopilot wait this long (doubles, max 24 h)
MAX_SCHEDULES = 50
HHMM_RE = _re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

for _k, _en, _de in (("restart", "Restart", "Neustart"), ("stop", "Stop", "Stoppen"), ("start", "Start", "Starten"),
                     ("trial", "Backup trial", "Backup-Probestart"),
                     ("backup", "Backup", "Backup"), ("update", "Update check & install", "Update prüfen & installieren"),
                     ("rcon", "RCON command", "RCON-Befehl"), ("broadcast", "In-game message", "Nachricht im Spiel")):
    msg(f"schedule.kind.{_k}", _en, _de)

K_SCH_INVALID = msg("schedule.error.invalid", "Please check the highlighted schedule.", "Bitte prüfe den markierten Zeitplan.")
K_SCH_KIND = msg("schedule.error.kind", "Unknown action.", "Unbekannte Aktion.")
K_SCH_AT = msg("schedule.error.at", "Enter a time like 05:00.", "Gib eine Uhrzeit wie 05:00 ein.")
K_SCH_EVERY = msg("schedule.error.every", "The interval must be between 5 minutes and 7 days.",
                  "Der Abstand muss zwischen 5 Minuten und 7 Tagen liegen.")
K_SCH_WHEN = msg("schedule.error.when", "Choose either a time of day or an interval.",
                 "Wähle entweder eine Uhrzeit oder einen Abstand.")
K_SCH_DAYS = msg("schedule.error.days", "Choose at least one weekday.", "Wähle mindestens einen Wochentag.")
K_SCH_COUNTDOWN = msg("schedule.error.countdown", "The warning time must be 0–60 minutes.",
                      "Die Vorwarnzeit muss zwischen 0 und 60 Minuten liegen.")
K_SCH_COMMAND = msg("schedule.error.command", "Enter the command or message (one line).",
                    "Gib den Befehl oder die Nachricht ein (eine Zeile).")
K_SCH_LABEL = msg("schedule.error.label", "The name may have at most 60 characters.", "Der Name darf höchstens 60 Zeichen haben.")
K_SCH_TOO_MANY = msg("schedule.error.too_many", "At most 50 schedules per server.", "Höchstens 50 Zeitpläne pro Server.")
K_SCH_DUP = msg("schedule.error.duplicate_id", "Duplicate schedule id.", "Doppelte Zeitplan-ID.")

R_SKIPPED_NOT_RUNNING = msg("schedule.result.not_running", "Skipped - the server was not running.",
                            "Übersprungen - der Server lief nicht.")
R_SKIPPED_PLAYERS = msg("schedule.result.players_online", "Skipped - players were online.",
                        "Übersprungen - es waren Spieler online.")
R_SKIPPED_RULES = msg("schedule.result.policy", "Skipped - check update rules and occupancy for all affected servers.",
                      "Übersprungen - Update-Regeln und Belegung aller betroffenen Server prüfen.")
R_SKIPPED_UNKNOWN = msg("schedule.result.unknown", "Skipped - could not verify the player count.",
                        "Übersprungen - Spielerzahl konnte nicht bestätigt werden.")
R_SKIPPED_RUNNING = msg("schedule.result.already_running", "Skipped - the server was already running.",
                        "Übersprungen - der Server lief bereits.")
R_STARTED = msg("schedule.result.started", "Started.", "Gestartet.")
R_MISSED = msg("schedule.result.missed", "Missed - the manager was not running at that time.",
               "Verpasst - der Manager lief zu dieser Zeit nicht.")
R_DEFERRED = msg("schedule.result.deferred", "Waiting - another action is running.", "Wartet - eine andere Aktion läuft.")
R_ERROR = msg("schedule.result.error", "Failed: {error}", "Fehlgeschlagen: {error}")
R_UPDATE_INSTEAD = msg("schedule.result.update_instead", "Restart combined with the pending update.",
                       "Neustart mit dem anstehenden Update kombiniert.")

T_UPDATE_DEFERRED = msg("toast.autoupdate.deferred",
                        "Server update found - it will be installed with the scheduled restart at {at}.",
                        "Server-Update gefunden - es wird beim geplanten Neustart um {at} installiert.")
T_UPDATE_ASK = msg("toast.autoupdate.ask", "Server update available - start it under Updates whenever it suits you.",
                   "Server-Update verfügbar - starte es unter Updates, wann es dir passt.")
T_UPDATE_WAIT_EMPTY = msg("toast.autoupdate.wait_empty",
                          "Server update found - it will be installed as soon as nobody is online.",
                          "Server-Update gefunden - es wird installiert, sobald niemand mehr online ist.")
T_UPDATE_START = msg("toast.autoupdate.starting", "Server update found - starting the update with a countdown.",
                     "Server-Update gefunden - Update startet mit Countdown.")
T_MODS_RESTART = msg("toast.autoupdate.mods", "Mod update found - restarting with a {n} min countdown.",
                     "Mod-Update gefunden - Neustart mit {n} Min. Countdown.")
T_MODS_DEFERRED = msg("toast.autoupdate.mods_deferred", "Mod update found - applied at the scheduled restart at {at}.",
                      "Mod-Update gefunden - wird beim geplanten Neustart um {at} übernommen.")
T_AUTOPILOT_BACKOFF = msg("toast.autoupdate.backoff",
                          "The automatic update failed. The manager will try again in {hours} h - see the update history.",
                          "Das automatische Update ist fehlgeschlagen. Neuer Versuch in {hours} Std. - siehe Update-Verlauf.")


def validate_schedules(items, gen_id: Callable[[str], str]) -> tuple:
    """-> (cleaned list, errors [{index, field, key}])."""
    errors: list = []
    out: list = []
    if not isinstance(items, list):
        return [], [{"index": None, "field": "schedules", "key": K_SCH_INVALID}]
    if len(items) > MAX_SCHEDULES:
        errors.append({"index": None, "field": "schedules", "key": K_SCH_TOO_MANY})
    seen = set()
    for i, raw in enumerate(items[:MAX_SCHEDULES]):
        def err(f, k):
            errors.append({"index": i, "field": f, "key": k})
        if not isinstance(raw, dict):
            err("schedule", K_SCH_INVALID)
            continue
        s = {"id": str(raw.get("id") or gen_id("j")), "kind": raw.get("kind"), "enabled": bool(raw.get("enabled", True)),
             "at": raw.get("at") or None, "every_min": raw.get("every_min") or None,
             "days": raw.get("days") if raw.get("days") is not None else list(range(7)),
             "countdown_min": raw.get("countdown_min", 15 if raw.get("kind") in COUNTDOWN_KINDS else 0),
             "command": str(raw.get("command") or ""), "only_if_empty": bool(raw.get("only_if_empty", False)),
             "label": str(raw.get("label") or "")}
        if not _re.fullmatch(r"[A-Za-z0-9_-]{1,40}", s["id"]):
            s["id"] = gen_id("j")
        if s["id"] in seen:
            err("id", K_SCH_DUP)
        seen.add(s["id"])
        if s["kind"] not in KINDS:
            err("kind", K_SCH_KIND)
        if (s["at"] is None) == (s["every_min"] is None):
            err("at", K_SCH_WHEN)
        if s["at"] is not None and not (isinstance(s["at"], str) and HHMM_RE.match(s["at"].strip())):
            err("at", K_SCH_AT)
        elif s["at"] is not None:
            s["at"] = s["at"].strip()
        if s["every_min"] is not None:
            try:
                s["every_min"] = int(s["every_min"])
                minimum = 360 if s["kind"] == "trial" else 5
                if not minimum <= s["every_min"] <= 7 * 24 * 60:
                    raise ValueError
            except (TypeError, ValueError):
                err("every_min", "schedule.error.trial_interval" if s["kind"] == "trial" else K_SCH_EVERY)
        try:
            days = sorted({int(d) for d in s["days"]})
            if not days or any(d < 0 or d > 6 for d in days):
                raise ValueError
            s["days"] = days
        except (TypeError, ValueError):
            err("days", K_SCH_DAYS)
        try:
            s["countdown_min"] = int(s["countdown_min"] or 0)
            if not 0 <= s["countdown_min"] <= 60:
                raise ValueError
        except (TypeError, ValueError):
            err("countdown_min", K_SCH_COUNTDOWN)
        if s["kind"] in ("rcon", "broadcast"):
            c = s["command"].strip()
            if not c or "\n" in c or "\r" in c or "\x00" in c or len(c) > 400:
                err("command", K_SCH_COMMAND)
            s["command"] = c
        if len(s["label"]) > 60 or "\n" in s["label"]:
            err("label", K_SCH_LABEL)
        out.append(s)
    return out, errors


def _job_id(sid: str, sch_id: str) -> str:
    return f"{sid}:{sch_id}"


def schedule_to_job(sid: str, s: dict) -> Job:
    every = int(s.get("every_min") or 0)
    lead = int(s.get("countdown_min") or 0) * 60 if s.get("kind") in ("restart", "stop") else 0
    return Job(id=_job_id(sid, s["id"]), kind="interval" if every else "daily", action=s["kind"],
               at=s.get("at") or "00:00", weekdays=list(s.get("days") or range(7)), every_s=every * 60,
               lead_s=lead, enabled=bool(s.get("enabled", True)), grace_s=300, retry_s=60,
               params={"sid": sid, "schedule_id": s["id"], "countdown_min": int(s.get("countdown_min") or 0),
                       "command": s.get("command") or "", "only_if_empty": bool(s.get("only_if_empty")),
                       "label": s.get("label") or ""})


def _sig(j: Job) -> tuple:
    return (j.kind, j.action, j.at, tuple(j.weekdays or ()), j.every_s, j.lead_s, j.enabled,
            json.dumps(j.params, sort_keys=True))


class SchedulerService:
    """Per-server schedules (config servers[].schedules) + auto-update + mod-update restarts.

    next_runs(sid) / next_for(sid) feed the API and the runtime snapshot 'next_schedule'.
    """

    AUX_TICK_S = 30.0

    def __init__(self, manager, store, data_dir: Optional[Path] = None, clock=None, bus=None, backups=None):
        from .events import BUS
        self.manager = manager
        self.store = store
        self.data_dir = Path(data_dir) if data_dir else U.data_dir_of(store)
        self.clock = clock or RealClock()
        self.bus = bus or BUS
        self._backups = backups
        self.core = Scheduler(self.data_dir / "state" / "scheduler.json", self._execute, clock=self.clock,
                              on_log=lambda m: _log.info("scheduler: %s", m), busy=self._is_busy)
        self._mx = threading.RLock()
        self.pending_update: dict = {}     # iid -> {"since": ts, "latest": ..., "notified": str}
        self.pending_mods: dict = {}       # sid -> {"since": ts, "mods": [...], "notified": str}
        self._last_check: dict = {}        # iid -> ts
        self._autopilot: dict = {}         # iid -> {"job": Job, "fails": int, "retry_after": ts}
        self._stop = threading.Event()
        self._threads: list = []
        self.sync()

    # ------------------------------------------------------------------ lifecycle
    @property
    def backups(self):
        if self._backups is not None:
            return self._backups
        from . import services
        return services.backups

    def start(self) -> None:
        self.bus.listen(self._on_bus)
        U.manager_on(self.manager, "started", self._on_started)
        self.core.start()
        t = threading.Thread(target=self._aux_loop, name="ops-autoupdate", daemon=True)
        t.start()
        self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self.core.stop()

    shutdown = stop

    def _aux_loop(self) -> None:
        while not self._stop.wait(self.AUX_TICK_S):
            try:
                self.aux_tick()
            except Exception:  # noqa: BLE001
                _log.exception("auto-update tick failed")

    def _on_bus(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "config":
            changed = (ev.get("data") or {}).get("changed") or []
            if not changed or "servers" in changed or "schedules" in changed:
                U.safe(self.sync)
        elif t == "mods_update" and (ev.get("server_id") or (ev.get("data") or {}).get("server_id")):
            data = ev.get("data") or {}
            sid = ev.get("server_id") or data.get("server_id")
            ids = [str(m.get("id") if isinstance(m, dict) else m) for m in data.get("mods") or []]
            with self._mx:
                if not ids:                                # ENGINE-B: updates applied / nothing pending
                    self.pending_mods.pop(sid, None)
                    return
                p = self.pending_mods.setdefault(sid, {"since": self.clock.time(), "mods": [], "notified": ""})
                for m in ids:
                    if m not in p["mods"]:
                        p["mods"].append(m)

    def _on_started(self, sid: str, info: dict) -> None:
        with self._mx:
            self.pending_mods.pop(sid, None)       # the server downloads the newest mods on every start

    # ------------------------------------------------------------------ config sync
    def sync(self) -> None:
        servers = U.safe(self.store.servers, default=[]) or []
        wanted: dict = {}
        for srv in servers:
            for s in srv.get("schedules") or []:
                if isinstance(s, dict) and s.get("id") and s.get("kind") in KINDS and (s.get("at") or s.get("every_min")):
                    try:
                        j = schedule_to_job(srv["id"], s)
                    except (TypeError, ValueError):
                        continue
                    wanted[j.id] = j
        with self.core._mx:
            changed = False
            for jid in list(self.core.jobs):
                if jid not in wanted:
                    self.core.remove(jid, save=False)
                    changed = True
            for jid, j in wanted.items():
                cur = self.core.jobs.get(jid)
                if cur is not None and _sig(cur) == _sig(j):
                    continue
                if cur is not None:
                    j.last_run, j.last_result = cur.last_run, cur.last_result
                self.core.upsert(j, save=False)
                changed = True
            if changed:
                U.safe(self.core.save)

    # ------------------------------------------------------------------ queries
    def next_runs(self, sid: str, limit: int = 20) -> list:
        out = []
        with self.core._mx:
            jobs = [j for j in self.core.jobs.values() if j.params.get("sid") == sid]
        for j in jobs:
            if not j.enabled or not j.next_run:
                continue
            nominal = _parse(j.next_run)
            out.append({"id": j.params.get("schedule_id"), "kind": j.action, "at": nominal.timestamp(),
                        "at_iso": nominal.isoformat(), "fire_at": (nominal - _dt.timedelta(seconds=j.lead_s)).timestamp(),
                        "label": j.params.get("label") or "", "last_run": j.last_run,
                        "last_result": j.last_result, "deferred": bool(j.defer_until)})
        out.sort(key=lambda r: r["at"])
        return out[:limit]

    def next_for(self, sid: str) -> Optional[dict]:
        nr = self.next_runs(sid, 1)
        return {"kind": nr[0]["kind"], "at": nr[0]["at"], "id": nr[0]["id"]} if nr else None

    def status(self, sid: str) -> dict:
        try:
            srv = self.store.server(sid)
        except KeyError:
            return {}
        with self._mx:
            pu = self.pending_update.get(srv.get("install_id"))
            pm = self.pending_mods.get(sid)
            ap = self._autopilot.get(srv.get("install_id")) or {}
        return {"pending_update": bool(pu), "pending_update_since": pu and pu.get("since"),
                "pending_mods": list((pm or {}).get("mods") or []), "autopilot_fails": ap.get("fails", 0),
                "autopilot_retry_after": ap.get("retry_after")}

    def api_view(self, sid: str) -> dict:
        srv = self.store.server(sid)
        return {"schedules": srv.get("schedules") or [], "next_runs": self.next_runs(sid),
                "auto_update": srv.get("auto_update") or {}, "restart_when_empty": bool(srv.get("restart_when_empty")),
                "status": self.status(sid)}

    def replace(self, sid: str, items) -> dict:
        from .config_store import find, gen_id
        self.store.server(sid)
        cleaned, errors = validate_schedules(items, gen_id)
        if errors:
            raise U.OpsError(400, "invalid_schedule", K_SCH_INVALID, errors=errors)

        def fn(cfg):
            find(cfg, "servers", sid)["schedules"] = cleaned
        self.store.update(fn, changed=["servers"])
        self.sync()
        return self.api_view(sid)

    # ------------------------------------------------------------------ execution
    def _is_busy(self, job: Job) -> bool:
        sid = job.params.get("sid")
        if job.action in ("rcon", "broadcast"):
            return False
        if U.is_busy(self.manager, sid):
            return True
        if job.action == "trial":
            from .backup_trial import busy
            if busy():
                return True
        bk = self.backups
        return bool(bk is not None and job.action in ("backup", "trial") and U.safe(bk.busy, sid, default=False))

    def _scheduled_restart_within(self, sids, window_s: float) -> Optional[float]:
        """Nominal ts of the earliest enabled restart/update/stop schedule of `sids` within window."""
        now = self.clock.now()
        best = None
        with self.core._mx:
            for j in self.core.jobs.values():
                if j.params.get("sid") in sids and j.enabled and j.next_run and j.action in ("restart", "update", "stop"):
                    t = _parse(j.next_run)
                    if 0 <= (t - now).total_seconds() <= window_s and (best is None or t < best):
                        best = t
        return best.timestamp() if best else None

    def _execute(self, job: Job, target: _dt.datetime) -> str:
        p = job.params
        sid = p.get("sid")
        try:
            srv = self.store.server(sid)
        except KeyError:
            return "server removed"
        act = job.action
        running = U.is_running(self.manager, sid)
        if act in ("restart", "stop", "rcon", "broadcast") and not running:
            return U.text(R_SKIPPED_NOT_RUNNING)
        if act == "start" and running:
            return U.text(R_SKIPPED_RUNNING)
        only_empty = bool(p.get("only_if_empty"))
        if only_empty and running:
            count = maintenance.occupancy(U.runtime(self.manager, sid), self.clock.time())
            if count != 0:
                return U.text(R_SKIPPED_UNKNOWN if count is None else R_SKIPPED_PLAYERS)
        remaining = max(0, int(round((target - self.clock.now()).total_seconds() / 60.0)))
        countdown = min(int(p.get("countdown_min") or 0), remaining) if act in ("restart", "stop") else int(p.get("countdown_min") or 0)
        iid = srv.get("install_id")
        if act == "restart":
            with self._mx:
                upd = iid in self.pending_update
            if upd:
                rows = self._scope(iid)
                if maintenance.decision(rows, scheduled=True, only_empty=only_empty) == "ready":
                    j = self._trigger_autopilot(iid, reason="schedule", countdown_min=self._lead(rows, sid, countdown),
                                                require_empty=only_empty or maintenance.requires_empty(rows))
                    return U.text(R_UPDATE_INSTEAD) + f" ({getattr(j, 'id', '-')})"
            j = U.call_compat(self.manager.restart, sid, countdown_min=countdown, reason="schedule",
                              **({"require_empty": True} if only_empty else {}))
            return f"{U.text(R_STARTED)} ({getattr(j, 'id', '-')})"
        if act == "stop":
            j = U.call_compat(self.manager.stop, sid, countdown_min=countdown, reason="schedule",
                              **({"require_empty": True} if only_empty else {}))
            return f"{U.text(R_STARTED)} ({getattr(j, 'id', '-')})"
        if act == "start":
            j = U.call_compat(self.manager.start, sid, reason="schedule")
            return f"{U.text(R_STARTED)} ({getattr(j, 'id', '-')})"
        if act == "trial":
            from .backup_trial import scheduled
            if self.backups is None:
                raise RuntimeError("backup service unavailable")
            j = scheduled(self.backups, sid, only_empty=only_empty)
            return f"{U.text(R_STARTED)} ({j.id})"
        if act == "backup":
            bk = self.backups
            if bk is None:
                raise RuntimeError("backup service unavailable")
            j = bk.create(sid, label="scheduled", reason="schedule")
            return f"{U.text(R_STARTED)} ({getattr(j, 'id', '-')})"
        if act == "update":
            rows = self._scope(iid)
            if maintenance.decision(rows, scheduled=True, only_empty=only_empty) != "ready":
                return U.text(R_SKIPPED_RULES)
            j = self._trigger_autopilot(iid, reason="schedule", countdown_min=self._lead(rows, sid, countdown),
                                        require_empty=only_empty or maintenance.requires_empty(rows))
            return f"{U.text(R_STARTED)} ({getattr(j, 'id', '-')})"
        if act == "rcon":
            out = self.manager.rcon(sid, p.get("command", ""), timeout=15.0)
            return U.redact(str(out))[:200]
        if act == "broadcast":
            self.manager.broadcast(sid, p.get("command", ""))
            return U.text(R_STARTED)
        raise ValueError(act)

    # ------------------------------------------------------------------ auto update
    def _scope(self, iid):
        return maintenance.scope(self.manager, self.store.servers(), iid, now=self.clock.time())

    @staticmethod
    def _lead(rows, sid, countdown):
        return max([countdown] + [r["countdown_min"] for r in rows if r["running"] and r["id"] != sid])

    def _trigger_autopilot(self, iid: str, reason: str, countdown_min: Optional[int] = None,
                           require_empty: bool = False):
        kw = {"reason": reason, "automatic": "schedule" if reason == "schedule" else "auto",
              "require_empty": require_empty}
        if countdown_min is not None:
            kw["countdown_min"] = countdown_min
        j = U.call_compat(self.manager.autopilot_update, iid, **kw)
        with self._mx:
            self.pending_update.pop(iid, None)
            st = self._autopilot.setdefault(iid, {"fails": 0, "retry_after": None})
            st["job"] = j
            # A queued update may still be cancelled. _on_started confirms
            # that a map actually restarted before clearing its pending mods.
        return j

    def _update_check(self, iid: str) -> Optional[dict]:
        try:
            res = U.call_first(self.manager, ("update_check", "check_update", "check_server_update"), iid)
        except AttributeError:
            return None
        except Exception as e:  # noqa: BLE001 - network etc.
            _log.info("update check for %s failed: %s", iid, e)
            return None
        if res is None:
            return None
        return res if isinstance(res, dict) else {"update_available": bool(getattr(res, "update_available", False))}

    def aux_tick(self) -> None:
        now = self.clock.time()
        servers = U.safe(self.store.servers, default=[]) or []
        by_inst: dict = {}
        for s in servers:
            by_inst.setdefault(s.get("install_id"), []).append(s)
        for iid, group in by_inst.items():
            au = [s for s in group if (s.get("auto_update") or {}).get("enabled")]
            if not au:
                with self._mx:
                    self.pending_update.pop(iid, None)
                continue
            self._watch_autopilot(iid, now)
            interval = max(5, min(int((s.get("auto_update") or {}).get("check_every_min") or 30) for s in au)) * 60
            if now - self._last_check.get(iid, 0) >= interval:
                self._last_check[iid] = now
                res = self._update_check(iid)
                if res and res.get("update_available"):
                    with self._mx:
                        self.pending_update.setdefault(iid, {"since": now, "latest": res.get("latest"), "notified": ""})
                elif res and res.get("update_available") is False:
                    with self._mx:
                        self.pending_update.pop(iid, None)
            with self._mx:
                pending = iid in self.pending_update
            if pending:
                self._decide_update(iid, au, now)
        for s in servers:
            with self._mx:
                pm = self.pending_mods.get(s["id"])
            if pm:
                self._decide_mods(s, pm, now)

    def _watch_autopilot(self, iid: str, now: float) -> None:
        with self._mx:
            st = self._autopilot.get(iid)
            if not st or st.get("job") is None:
                return
            j = st["job"]
            state = getattr(j, "state", None)
            if state == "done":
                st.update(job=None, fails=0, retry_after=None)
            elif state in ("failed", "cancelled"):
                st["fails"] = st.get("fails", 0) + 1
                wait = min(24 * 3600, AUTOPILOT_RETRY_S * 2 ** (st["fails"] - 1))
                st.update(job=None, retry_after=now + wait)
                self._toast("warn", T_AUTOPILOT_BACKOFF, None, hours=round(wait / 3600, 1))

    def _decide_update(self, iid: str, au: list, now: float) -> None:
        running = [s for s in au if U.is_running(self.manager, s["id"])]
        if not running:
            return                                   # stopped servers: the manager updates before the next start
        with self._mx:
            st = self._autopilot.get(iid) or {}
            if st.get("job") is not None and getattr(st["job"], "finished", None) is None:
                return
            if st.get("retry_after") and now < st["retry_after"]:
                return
            pend = self.pending_update.get(iid)
        if pend is None:
            return
        rows = self._scope(iid)
        state = maintenance.decision(rows)
        pend["decision"] = state
        if state != "ready":
            if pend.get("notified") != state and state != "busy":
                pend["notified"] = state
                if state in ("ask", "disabled"):
                    self._toast("info", T_UPDATE_ASK, running[0]["id"])
                elif state in ("occupied", "unknown"):
                    self._toast("info", T_UPDATE_WAIT_EMPTY, running[0]["id"])
                elif state == "scheduled":
                    at = self._scheduled_restart_within({s["id"] for s in running}, 24 * 3600)
                    if at is not None:
                        self._toast("info", T_UPDATE_DEFERRED, running[0]["id"],
                                    at=time.strftime("%H:%M", time.localtime(at)))
            return
        empty = maintenance.requires_empty(rows)
        cd = 0 if empty else max((r["countdown_min"] for r in rows if r["running"]), default=0)
        self._toast("info", T_UPDATE_START, running[0]["id"])
        self._trigger_autopilot(iid, reason="auto_update_empty" if empty else "auto_update", countdown_min=cd,
                                require_empty=empty)

    def _decide_mods(self, srv: dict, pm: dict, now: float) -> None:
        sid = srv["id"]
        au = srv.get("auto_update") or {}
        if not au.get("enabled") or not au.get("mods_too") or not U.is_running(self.manager, sid):
            return
        with self._mx:
            iid = srv.get("install_id")
            if iid in self.pending_update or (self._autopilot.get(iid) or {}).get("job"):
                return
            if pm.get("retry_after", 0) > now:
                return
            previous = pm.get("job")
            if previous is not None:
                state = getattr(previous, "state", None)
                if state in ("queued", "running"):
                    return
                if state == "done":
                    self.pending_mods.pop(sid, None)
                    return
                pm.pop("job", None)
                pm["retry_after"] = now + (3600 if state == "cancelled" else 300)
                return
        if U.is_busy(self.manager, sid):
            return
        if au.get("policy", "next_restart") not in ("now", "when_empty"):
            return
        if srv.get("restart_when_empty") or au.get("policy") == "when_empty":
            if maintenance.occupancy(U.runtime(self.manager, sid), now) == 0:
                self._restart_for_mods(sid, 0, require_empty=True)
            return
        at = self._scheduled_restart_within({sid}, DEFER_WINDOW_S)
        if at is not None:
            if pm.get("notified") != "deferred":
                pm["notified"] = "deferred"
                self._toast("info", T_MODS_DEFERRED, sid, at=time.strftime("%H:%M", time.localtime(at)))
            return
        cd = int(au.get("countdown_min") or 0)
        if self._restart_for_mods(sid, cd):
            self._toast("info", T_MODS_RESTART, sid, n=cd)

    def _restart_for_mods(self, sid: str, countdown: int, *, require_empty=False) -> bool:
        with self._mx:
            pending = self.pending_mods.get(sid)
            if pending is None:
                return False
        job = U.safe(U.call_compat, self.manager.restart, sid, countdown_min=countdown, reason="mods_update",
                     **({"require_empty": True} if require_empty else {}))
        with self._mx:
            if pending is not None and pending is self.pending_mods.get(sid):
                if job is None:
                    pending["retry_after"] = self.clock.time() + 60
                elif getattr(job, "state", "") == "done":
                    self.pending_mods.pop(sid, None)
                else:
                    pending["job"] = job
        return job is not None

    def _toast(self, level: str, key: str, sid, **params) -> None:
        self.bus.publish("toast", {"level": level, "key": key, "text": U.text(key, "en", **params), "params": params}, sid)
