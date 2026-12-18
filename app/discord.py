"""Discord webhook notifications (OPS). Part 1 = port of ref_discord.py (WebhookClient), Part 2 = DiscordNotifier(store).

* Embeds with colour/fields/timestamp, DE/EN texts, hard truncation to Discord embed limits.
* allowed_mentions={"parse": []}: player names like "@everyone" can never ping.
* 429: honour JSON `retry_after` (float seconds) or `Retry-After` header, retry the SAME message.
  Proactive: X-RateLimit-Remaining == 0 -> wait X-RateLimit-Reset-After before next send.
* 5xx / network errors: exponential backoff, max `max_attempts`.
* 401/403/404: webhook deleted or token wrong -> disable notifier (Discord asks clients not to
  keep hitting a 404 webhook); 400: drop message (payload bug), keep going.
* Custom User-Agent (Discord/Cloudflare tends to reject the default Python-urllib UA).
* The token part of the URL is never logged.
"""
from __future__ import annotations

import datetime as _dt
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

WEBHOOK_RE = re.compile(r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/"
                        r"(?P<id>\d{15,25})/(?P<token>[A-Za-z0-9_\-]{20,})$")
USER_AGENT = "SpawnItemsArkServerStudio/2.0 (+local; python-urllib)"
FOOTER = "SpawnItems ARK Server Studio · ko-fi.com/spawnitems"

LIMITS = {"title": 256, "description": 4096, "field_name": 256, "field_value": 1024,
          "footer": 2048, "author": 256, "fields": 25, "total": 6000, "content": 2000, "embeds": 10}

COLORS = {"start": 0x2ECC71, "ready": 0x2ECC71, "stop": 0x95A5A6, "crash": 0xE74C3C,
          "hang": 0xE74C3C, "crashloop": 0x8B0000, "restarted": 0x3498DB,
          "restart_countdown": 0xF39C12, "update_available": 0x3498DB, "update_installed": 0x1ABC9C,
          "backup_ok": 0x9B59B6, "backup_failed": 0xE74C3C, "player_join": 0x57F287,
          "player_leave": 0x747F8D, "info": 0x5865F2, "update_failed": 0xE74C3C, "restart_failed": 0xE74C3C,
          "test": 0x22D3EE, "restore_done": 0x9B59B6, "diagnosis": 0xF39C12}

TEXT = {
    "de": {"start": "Server startet", "ready": "Server ist online", "stop": "Server gestoppt",
           "crash": "Server abgestuerzt", "hang": "Server haengt - wird neu gestartet",
           "crashloop": "Absturz-Schleife - Auto-Neustart pausiert", "restarted": "Server neu gestartet",
           "restart_countdown": "Neustart geplant", "update_available": "Update verfuegbar",
           "update_installed": "Update installiert", "backup_ok": "Backup erstellt",
           "backup_failed": "Backup fehlgeschlagen", "player_join": "Spieler beigetreten",
           "player_leave": "Spieler hat verlassen", "info": "Info",
           "update_failed": "Update fehlgeschlagen - alter Stand wiederhergestellt",
           "restart_failed": "Automatischer Neustart fehlgeschlagen", "restore_done": "Backup wiederhergestellt",
           "diagnosis": "Wahrscheinliche Absturzursache",
           "test": "Testnachricht - Benachrichtigungen funktionieren!", "f_cause": "Ursache", "f_fix": "Lösung",
           "players_joined": "{n} Spieler beigetreten", "players_left": "{n} Spieler haben verlassen",
           "f_map": "Map", "f_players": "Spieler", "f_reason": "Grund", "f_exit": "Exit-Code",
           "f_restart_in": "Neustart in", "f_uptime": "Laufzeit", "f_size": "Groesse",
           "f_file": "Datei", "f_build": "Build", "f_in": "In", "f_error": "Fehler",
           "f_log": "Letzte Logzeilen", "f_count": "Abstuerze"},
    "en": {"start": "Server starting", "ready": "Server is online", "stop": "Server stopped",
           "crash": "Server crashed", "hang": "Server hung - restarting",
           "crashloop": "Crash loop - auto restart paused", "restarted": "Server restarted",
           "restart_countdown": "Restart scheduled", "update_available": "Update available",
           "update_installed": "Update installed", "backup_ok": "Backup created",
           "backup_failed": "Backup failed", "player_join": "Player joined",
           "player_leave": "Player left", "info": "Info",
           "update_failed": "Update failed - previous state restored",
           "restart_failed": "Automatic restart failed", "restore_done": "Backup restored",
           "diagnosis": "Likely crash cause",
           "test": "Test message - notifications work!", "f_cause": "Cause", "f_fix": "Fix",
           "players_joined": "{n} players joined", "players_left": "{n} players left",
           "f_map": "Map", "f_players": "Players", "f_reason": "Reason", "f_exit": "Exit code",
           "f_restart_in": "Restart in", "f_uptime": "Uptime", "f_size": "Size", "f_file": "File",
           "f_build": "Build", "f_in": "In", "f_error": "Error", "f_log": "Last log lines",
           "f_count": "Crashes"},
}
FIELD_KEYS = [("map", "f_map"), ("players", "f_players"), ("reason", "f_reason"),
              ("exit_code", "f_exit"), ("restart_in_s", "f_restart_in"), ("uptime_s", "f_uptime"),
              ("size", "f_size"), ("file", "f_file"), ("build", "f_build"), ("in_s", "f_in"),
              ("error", "f_error"), ("crash_count", "f_count"), ("cause", "f_cause"), ("fix", "f_fix")]

_MD = re.compile(r"([\\*_`~|>#\[\]()])")


def escape_md(s: str) -> str:
    return _MD.sub(r"\\\1", str(s)).replace("@", "@​")


def _cut(s, n: int) -> str:
    s = str(s).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _fmt_value(key: str, v) -> str:
    if key.endswith("_s") and isinstance(v, (int, float)):
        v = int(v)
        return f"{v // 3600}h {v % 3600 // 60}m" if v >= 3600 else (f"{v // 60}m {v % 60}s" if v >= 60 else f"{v}s")
    if key == "size" and isinstance(v, (int, float)):
        return f"{v / 1024 ** 2:.1f} MiB"
    return str(v)


def build_payload(event: str, data: Optional[dict] = None, lang: str = "de", server_name: str = "",
                  username: str = "ARK Server Studio", now: Optional[_dt.datetime] = None) -> dict:
    data = dict(data or {})
    t = TEXT.get(lang, TEXT["en"])
    title = t.get(event, event)
    if data.get("title_override"):
        title = str(data["title_override"])
    elif event in ("player_join", "player_leave") and data.get("name"):
        title = f"{title}: {escape_md(data['name'])}"
    embed = {"title": _cut(title, LIMITS["title"]), "color": COLORS.get(event, COLORS["info"]),
             "timestamp": (now or _dt.datetime.now(_dt.timezone.utc)).isoformat()}
    if server_name:
        embed["author"] = {"name": _cut(server_name, LIMITS["author"])}
    if data.get("description"):
        embed["description"] = _cut(data["description"], LIMITS["description"])
    fields = []
    for key, label in FIELD_KEYS:
        if data.get(key) not in (None, "", []):
            fields.append({"name": t[label], "value": _cut(_fmt_value(key, data[key]), LIMITS["field_value"]),
                           "inline": True})
    if data.get("log_tail"):
        tail = "\n".join(data["log_tail"])[-(LIMITS["field_value"] - 8):].replace("```", "'''")
        fields.append({"name": t["f_log"], "value": f"```\n{tail}\n```", "inline": False})
    embed["fields"] = fields[: LIMITS["fields"]]
    embed["footer"] = {"text": FOOTER}
    _enforce_total(embed)
    return {"username": _cut(username, 80), "embeds": [embed], "allowed_mentions": {"parse": []}}


def _embed_len(e: dict) -> int:
    n = len(e.get("title", "")) + len(e.get("description", ""))
    n += len(e.get("footer", {}).get("text", "")) + len(e.get("author", {}).get("name", ""))
    n += sum(len(f["name"]) + len(f["value"]) for f in e.get("fields", []))
    return n


def _enforce_total(e: dict):
    """Shrink the free-text description first (the log tail field is more useful in a crash
    report), then drop fields from the end."""
    over = _embed_len(e) - LIMITS["total"]
    if over > 0 and e.get("description"):
        keep = len(e["description"]) - over - 1
        if keep >= 1:
            e["description"] = _cut(e["description"], keep)
        else:
            e.pop("description")
    while _embed_len(e) > LIMITS["total"] and e.get("fields"):
        e["fields"].pop()


def mask_url(url: str) -> str:
    m = WEBHOOK_RE.match(url or "")
    return f"discord webhook {m['id']}/***" if m else "<invalid webhook url>"


def urllib_transport(url: str, body: bytes, timeout: float = 10.0):
    """Returns (status, headers dict(lowercase), body bytes). Never raises for HTTP errors."""
    req = urllib.request.Request(url + ("&" if "?" in url else "?") + "wait=true", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b""


class WebhookClient:
    def __init__(self, url: str, transport: Callable = urllib_transport, sleep: Callable = time.sleep,
                 lang: str = "de", server_name: str = "", events: Optional[set] = None,
                 max_queue: int = 200, max_attempts: int = 5, max_429: int = 10,
                 on_log: Callable[[str], None] = lambda m: None):
        if not WEBHOOK_RE.match(url or ""):
            raise ValueError("Ungueltige Discord-Webhook-URL / invalid Discord webhook URL")
        self.url, self.transport, self.sleep = url, transport, sleep
        self.lang, self.server_name, self.events = lang, server_name, events
        self.max_attempts, self.max_429 = max_attempts, max_429
        self.log = on_log
        self.q: queue.Queue = queue.Queue(maxsize=max_queue)
        self.disabled_reason: Optional[str] = None
        self.sent = 0
        self.dropped = 0
        self._wait_until = 0.0
        self._thread = threading.Thread(target=self._run, name="discord", daemon=True)
        self._thread.start()

    def __repr__(self):
        return f"WebhookClient({mask_url(self.url)})"

    def notify(self, event: str, **data) -> bool:
        if self.disabled_reason or (self.events is not None and event not in self.events):
            return False
        payload = build_payload(event, data, self.lang, self.server_name)
        try:
            self.q.put_nowait(payload)
            return True
        except queue.Full:                     # never block the game-server control path
            self.dropped += 1
            return False

    def send_payload(self, payload: dict) -> bool:
        try:
            self.q.put_nowait(payload)
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def flush(self, timeout: float = 5.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.q.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return False

    def close(self):
        self.q.put(None)

    # ------------------------------------------------------------------ worker
    def _run(self):
        while True:
            item = self.q.get()
            try:
                if item is None:
                    return
                if not self.disabled_reason:
                    self._deliver(item)
            except Exception as e:  # noqa: BLE001 - worker must never die
                self.log(f"discord: unexpected {e!r}")
            finally:
                self.q.task_done()

    def _deliver(self, payload: dict) -> bool:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        attempts = rl = 0
        while True:
            delay = self._wait_until - time.monotonic()
            if delay > 0:
                self.sleep(delay)
            try:
                status, headers, resp = self.transport(self.url, body)
            except Exception as e:  # noqa: BLE001 - URLError, timeout, DNS ...
                status, headers, resp = 0, {}, str(e).encode()
            if 200 <= status < 300:
                self.sent += 1
                if headers.get("x-ratelimit-remaining") == "0":
                    try:
                        self._wait_until = time.monotonic() + float(headers.get("x-ratelimit-reset-after", 0))
                    except ValueError:
                        pass
                return True
            if status == 429:
                rl += 1
                if rl > self.max_429:
                    self.log("discord: rate limited too often, message dropped")
                    return False
                self.sleep(self._retry_after(headers, resp))
                continue
            if status in (401, 403, 404):
                self.disabled_reason = f"HTTP {status}"
                self.log(f"discord: {mask_url(self.url)} -> HTTP {status}, notifier disabled")
                return False
            if status == 400:
                self.log(f"discord: bad request dropped: {resp[:200]!r}")
                return False
            attempts += 1                        # 0 (network) or 5xx
            if attempts >= self.max_attempts:
                self.log(f"discord: giving up after {attempts} attempts (last {status})")
                return False
            self.sleep(min(60.0, 2.0 ** attempts))

    @staticmethod
    def _retry_after(headers: dict, resp: bytes) -> float:
        try:
            v = float(json.loads(resp.decode("utf-8", "replace")).get("retry_after"))
        except (ValueError, AttributeError, TypeError):
            try:
                v = float(headers.get("retry-after", 1))
            except (TypeError, ValueError):
                v = 1.0
        return min(max(v, 0.05), 300.0) + 0.05


# ====================================================================== service (OPS)
import logging as _logging  # noqa: E402

from . import opsutil as U  # noqa: E402
from .opsutil import msg  # noqa: E402

_log = _logging.getLogger(__name__)

# toggle (config notifications.discord[].events) -> internal events it enables
TOGGLES = {"start": ("start", "ready", "restarted"), "stop": ("stop",),
           "crash": ("crash", "hang", "crashloop", "restart_failed", "diagnosis"),
           "update": ("update_available", "update_installed", "update_failed"),
           "backup_failed": ("backup_failed",), "backup": ("backup_ok", "restore_done"),
           "countdown": ("restart_countdown",), "player_join": ("player_join",), "player_leave": ("player_leave",)}
ALL_TOGGLES = list(TOGGLES)
UPDATE_JOB_KINDS = ("update", "autopilot", "update_mods")

K_TEST_OK = msg("notify.test.ok", "Test message sent - check your Discord channel.",
                "Testnachricht gesendet - schau in deinen Discord-Kanal.")
K_TEST_INVALID = msg("notify.test.invalid_url",
                     "This is not a Discord webhook link. In Discord: channel settings → Integrations → Webhooks → Copy URL.",
                     "Das ist kein Discord-Webhook-Link. In Discord: Kanal-Einstellungen → Integrationen → Webhooks → URL kopieren.")
K_TEST_GONE = msg("notify.test.not_found", "Discord says this webhook does not exist (deleted?). Create a new one and paste it here.",
                  "Discord meldet, dass es diesen Webhook nicht gibt (gelöscht?). Erstelle einen neuen und füge ihn hier ein.")
K_TEST_RATE = msg("notify.test.rate_limited", "Discord is rate-limiting this webhook. Try again in a minute.",
                  "Discord bremst diesen Webhook gerade. Versuche es in einer Minute erneut.")
K_TEST_NET = msg("notify.test.network", "Discord could not be reached ({error}). Check the internet connection.",
                 "Discord ist nicht erreichbar ({error}). Prüfe die Internetverbindung.")
K_TEST_FAIL = msg("notify.test.failed", "Discord answered with HTTP {status}.", "Discord hat mit HTTP {status} geantwortet.")
K_UNKNOWN_HOOK = msg("notify.error.unknown_webhook", "Unknown webhook.", "Unbekannter Webhook.")
K_INVALID = msg("notify.error.invalid", "Please check the highlighted webhook.", "Bitte prüfe den markierten Webhook.")
K_DISABLED = msg("notify.webhook.disabled", "Disabled after Discord answered {reason} - paste a new webhook link.",
                 "Deaktiviert, weil Discord {reason} gemeldet hat - füge einen neuen Webhook-Link ein.")
for _t, _en, _de in (("start", "Server started / online", "Server gestartet / online"), ("stop", "Server stopped", "Server gestoppt"),
                     ("crash", "Crashes & crash loops", "Abstürze & Absturz-Schleifen"),
                     ("update", "Updates (available, installed, failed)", "Updates (verfügbar, installiert, fehlgeschlagen)"),
                     ("backup_failed", "Backup failed", "Backup fehlgeschlagen"), ("backup", "Backup created / restored", "Backup erstellt / wiederhergestellt"),
                     ("countdown", "Restart countdown", "Neustart-Countdown"), ("player_join", "Player joined", "Spieler beigetreten"),
                     ("player_leave", "Player left", "Spieler hat verlassen")):
    msg(f"notify.toggle.{_t}", _en, _de)


def _names(items) -> list:
    out = []
    for p in items or []:
        if isinstance(p, dict):
            out.append(str(p.get("name") or p.get("eos_id") or "?"))
        else:
            out.append(str(p))
    return out


class DiscordNotifier:
    """Routes EventBus events to the configured Discord webhooks (config notifications.discord[]).

    Never blocks the publisher (bounded queue per webhook), never logs or returns webhook tokens."""

    def __init__(self, store, bus=None, transport: Callable = urllib_transport, sleep: Callable = time.sleep,
                 clock: Callable[[], float] = time.time):
        from .events import BUS
        self.store = store
        self.bus = bus or BUS
        self.transport = transport
        self.sleep = sleep
        self.clock = clock
        self._lock = threading.RLock()
        self._clients: dict = {}          # webhook id -> (url, WebhookClient)
        self._prev: dict = {}             # sid -> last runtime snapshot (subset)
        self._started = False

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if not self._started:
            self._started = True
            self.bus.listen(self._on_event)
        self.sync()

    def stop(self) -> None:
        with self._lock:
            for _url, c in self._clients.values():
                U.safe(c.close)
            self._clients.clear()

    shutdown = stop

    def sync(self) -> None:
        hooks = (U.safe(self.store.get, default={}) or {}).get("notifications", {}).get("discord", []) or []
        with self._lock:
            want = {}
            for h in hooks:
                if isinstance(h, dict) and h.get("id") and h.get("enabled", True) and WEBHOOK_RE.match(h.get("url") or ""):
                    want[h["id"]] = h["url"]
            for hid in list(self._clients):
                if self._clients[hid][0] != want.get(hid):
                    U.safe(self._clients[hid][1].close)
                    del self._clients[hid]
            for hid, url in want.items():
                if hid not in self._clients:
                    self._clients[hid] = (url, WebhookClient(url, transport=self.transport, sleep=self.sleep,
                                                             on_log=lambda m: _log.info("%s", U.redact(m))))

    def client_status(self) -> dict:
        with self._lock:
            return {hid: {"disabled_reason": c.disabled_reason, "sent": c.sent, "dropped": c.dropped}
                    for hid, (_u, c) in self._clients.items()}

    # ------------------------------------------------------------------ routing
    def _server(self, sid: Optional[str]) -> dict:
        if not sid:
            return {}
        try:
            return self.store.server(sid)
        except KeyError:
            return {}

    def emit(self, event: str, sid: Optional[str], data: dict) -> int:
        """Send `event` to every matching webhook. Returns number of queued messages."""
        cfg = U.safe(self.store.get, default={}) or {}
        hooks = cfg.get("notifications", {}).get("discord", []) or []
        lang = U.app_lang(self.store)
        srv = self._server(sid)
        name = srv.get("name") or ""
        if srv and "map" not in data:
            data = {**data, "map": U.effective_map(srv)}
        payload = build_payload(event, data, lang, name)
        n = 0
        with self._lock:
            clients = dict(self._clients)
        for h in hooks:
            if not isinstance(h, dict) or h.get("id") not in clients:
                continue
            toggles = h.get("events")
            toggles = ALL_TOGGLES if toggles is None else toggles
            if not any(event in TOGGLES.get(t, ()) for t in toggles):
                continue
            servers = h.get("servers") or []
            if servers and sid not in servers:
                continue
            if clients[h["id"]][1].send_payload(payload):
                n += 1
        return n

    def _on_event(self, ev: dict) -> None:
        try:
            self._route(ev)
        except Exception:  # noqa: BLE001 - never break publishers
            _log.exception("discord routing failed")

    def _route(self, ev: dict) -> None:
        t = ev.get("type")
        sid = ev.get("server_id")
        d = ev.get("data") or {}
        if t == "config":
            ch = d.get("changed") or []
            if not ch or "notifications" in ch:
                self.sync()
            return
        if t == "runtime":
            self._on_runtime(sid or d.get("id"), d)
        elif t == "watchdog":
            e = d.get("event")
            if e in ("crash", "hang"):
                self.emit(e, sid, {"exit_code": d.get("exit_hex") or d.get("exit_code"), "uptime_s": d.get("uptime_s"),
                                   "restart_in_s": d.get("restart_in_s"), "crash_count": d.get("crash_count"),
                                   "reason": d.get("reason"), "log_tail": (d.get("log_tail") or [])[-15:]})
            elif e == "crashloop":
                self.emit("crashloop", sid, {"crash_count": d.get("count")})
            elif e == "restart_failed":
                self.emit("restart_failed", sid, {"error": U.redact(d.get("error"))})
        elif t == "diagnosis":
            top = d.get("top") or {}
            if top:
                lang = U.app_lang(self.store)
                self.emit("diagnosis", sid, {"cause": top.get("title"), "fix": top.get("fix")} if lang == "en" else
                          {"cause": _localized(top, "title", lang), "fix": _localized(top, "fix", lang)})
        elif t == "job":
            self._on_job(sid, d)
        elif t == "players":
            for key, event in (("joined", "player_join"), ("left", "player_leave")):
                names = _names(d.get(key))
                if not names:
                    continue
                count = len(d.get("players") or []) if isinstance(d.get("players"), list) else d.get("players")
                data = {"players": count}
                if len(names) == 1:
                    data["name"] = names[0]
                else:
                    lang = U.app_lang(self.store)
                    tkey = "players_joined" if key == "joined" else "players_left"
                    data["title_override"] = TEXT[lang][tkey].format(n=len(names))
                    data["description"] = ", ".join(escape_md(x) for x in names[:40])
                self.emit(event, sid, data)

    def _on_job(self, sid: Optional[str], j: dict) -> None:
        kind, state = j.get("kind"), j.get("state")
        if state not in ("done", "failed"):
            return
        res = j.get("result") or {}
        if kind in UPDATE_JOB_KINDS:
            if state == "done":
                if res.get("updated") is False or res.get("skipped"):
                    return
                self.emit("update_installed", sid, {"build": res.get("buildid") or res.get("build") or res.get("latest")})
            else:
                self.emit("update_failed", sid, {"error": U.redact(j.get("error") or "")[:500]})
        elif kind == "backup":
            if state == "failed":
                self.emit("backup_failed", sid, {"error": U.redact(j.get("error") or "")[:500]})
            else:
                self.emit("backup_ok", sid, {"size": res.get("size"), "file": res.get("file")})
        elif kind == "restore" and state == "done":
            self.emit("restore_done", sid, {})

    def _on_runtime(self, sid: Optional[str], rt: dict) -> None:
        if not sid:
            return
        cur = {"state": rt.get("state"), "online": bool(rt.get("online_at")) or rt.get("phase") == "online",
               "countdown": bool(rt.get("countdown")), "update": bool(rt.get("update_available"))}
        with self._lock:
            prev = self._prev.get(sid)
            self._prev[sid] = cur
        if prev is None:
            return                                         # first snapshot = baseline, no messages
        players = rt.get("players")
        if cur["state"] == "starting" and prev["state"] not in ("starting", "running"):
            self.emit("start", sid, {"reason": None})
        if cur["online"] and not prev["online"] and cur["state"] == "running":
            self.emit("ready", sid, {"players": players if isinstance(players, int) else None})
        if cur["state"] == "stopped" and prev["state"] in ("running", "stopping", "starting", "restarting"):
            self.emit("stop", sid, {})
        if cur["countdown"] and not prev["countdown"]:
            c = rt.get("countdown") or {}
            in_s = max(0, int((c.get("ends_at") or self.clock()) - self.clock()))
            self.emit("restart_countdown", sid, {"in_s": in_s, "reason": c.get("reason") or c.get("action")})
        if cur["update"] and not prev["update"]:
            self.emit("update_available", sid, {"build": rt.get("latest_buildid")})

    # ------------------------------------------------------------------ test
    def test(self, webhook_id: Optional[str] = None, url: Optional[str] = None) -> dict:
        """Synchronous single send for the UI 'Test' button."""
        if not url:
            hooks = (U.safe(self.store.get, default={}) or {}).get("notifications", {}).get("discord", []) or []
            h = next((h for h in hooks if isinstance(h, dict) and h.get("id") == webhook_id), None)
            if h is None:
                raise U.OpsError(404, "unknown_webhook", K_UNKNOWN_HOOK)
            url = h.get("url") or ""
        if not WEBHOOK_RE.match(url or ""):
            return {"ok": False, "key": K_TEST_INVALID, "text": U.text(K_TEST_INVALID)}
        lang = U.app_lang(self.store)
        payload = build_payload("test", {"description": "🦖 " + ("Alles bereit!" if lang == "de" else "All set!")},
                                lang, "SpawnItems ARK Server Studio")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            status, _h, _b = self.transport(url, body)
        except Exception as e:  # noqa: BLE001
            err = U.redact(str(e))[:120]
            return {"ok": False, "key": K_TEST_NET, "params": {"error": err}, "text": U.text(K_TEST_NET, error=err)}
        if 200 <= status < 300:
            return {"ok": True, "status": status, "key": K_TEST_OK, "text": U.text(K_TEST_OK)}
        if status in (401, 403, 404):
            return {"ok": False, "status": status, "key": K_TEST_GONE, "text": U.text(K_TEST_GONE)}
        if status == 429:
            return {"ok": False, "status": status, "key": K_TEST_RATE, "text": U.text(K_TEST_RATE)}
        return {"ok": False, "status": status, "key": K_TEST_FAIL, "params": {"status": status},
                "text": U.text(K_TEST_FAIL, status=status)}

    # ------------------------------------------------------------------ config API helpers
    def view(self, reveal: bool = False) -> dict:
        n = (U.safe(self.store.get, default={}) or {}).get("notifications", {}) or {}
        st = self.client_status()
        hooks = []
        for h in n.get("discord", []) or []:
            if not isinstance(h, dict):
                continue
            url = h.get("url") or ""
            hooks.append({**h, "url": url if reveal else (mask_url(url) if url else ""), "url_set": bool(url),
                          "url_valid": bool(WEBHOOK_RE.match(url)) if url else None,
                          "disabled_reason": (st.get(h.get("id")) or {}).get("disabled_reason")})
        return {"discord": hooks, "windows_toasts": bool(n.get("windows_toasts", True)), "toggles": ALL_TOGGLES}

    def replace(self, body: dict) -> dict:
        from .config_store import gen_id
        hooks_in = body.get("discord")
        if hooks_in is None:
            hooks_in = None
        elif not isinstance(hooks_in, list) or len(hooks_in) > 20:
            raise U.OpsError(400, "invalid_webhook", K_INVALID, errors=[{"index": None, "field": "discord"}])
        old = {h.get("id"): h for h in ((U.safe(self.store.get, default={}) or {}).get("notifications", {})
                                        .get("discord", []) or []) if isinstance(h, dict)}
        cleaned, errors = [], []
        server_ids = {s["id"] for s in U.safe(self.store.servers, default=[]) or []}
        for i, h in enumerate(hooks_in or []):
            if not isinstance(h, dict):
                errors.append({"index": i, "field": "webhook", "key": K_INVALID})
                continue
            hid = str(h.get("id") or "")
            if not hid or not all(c.isalnum() or c in "_-" for c in hid):
                hid = gen_id("w")
            url = (h.get("url") or "").strip()
            prev = old.get(hid) or {}
            if not url or url == mask_url(prev.get("url") or "") or "***" in url:
                url = prev.get("url") or ""            # masked value sent back unchanged -> keep secret
            if url and not WEBHOOK_RE.match(url):
                errors.append({"index": i, "field": "url", "key": K_TEST_INVALID})
            events = h.get("events")
            events = [e for e in (events if isinstance(events, list) else ALL_TOGGLES) if e in TOGGLES]
            servers = [s for s in (h.get("servers") or []) if s in server_ids]
            cleaned.append({"id": hid, "name": str(h.get("name") or "Discord")[:60], "url": url,
                            "enabled": bool(h.get("enabled", True)), "events": events, "servers": servers})
        if errors:
            raise U.OpsError(400, "invalid_webhook", K_INVALID, errors=errors)

        def fn(cfg):
            n = cfg.setdefault("notifications", {})
            if hooks_in is not None:
                n["discord"] = cleaned
            if "windows_toasts" in body:
                n["windows_toasts"] = bool(body["windows_toasts"])
        self.store.update(fn, changed=["notifications"])
        self.sync()
        return self.view()


def _localized(f: dict, key: str, lang: str) -> str:
    return f.get(f"{key}_{lang}") or f.get(key) or ""
