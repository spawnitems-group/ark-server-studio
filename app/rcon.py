"""
rcon.py - Source-RCON client for ARK: Survival Ascended (stdlib only).  ENGINE-B.

Port of the tested reference module audit/ref_rcon.py.  Public API is stable
(RconClient, RconError*, Player, parse_list_players, is_no_response, quote_arg,
ADMIN_COMMANDS); v2 additions: parse_chat, check_player_id, chat/whitelist
helpers, COMMAND_CATALOG (curated console suggestions with DE/EN texts) and
command_info()/is_dangerous().

Design goals
------------
* Python standard library only (PyInstaller friendly).
* One persistent TCP connection per server, guarded by a lock (thread-safe).
  Lazy connect, automatic reconnect + re-auth on a stale socket.
* Works with both RCON flavours seen in the wild:
    - Valve/srcds style: responses > 4096 bytes are split into several
      SERVERDATA_RESPONSE_VALUE packets, and an empty RESPONSE_VALUE sent after
      the command is mirrored back -> exact end-of-response detection.
    - ARK style: the whole answer comes in ONE packet (which may be larger than
      4096 bytes) and unknown packet types are ignored or answered like a
      command.  End-of-response is then detected by a short "quiet window".
  Mode "auto" (default) sends the sentinel and stops at whichever comes first:
  the sentinel echo, or the quiet window after the last packet.  Packets whose
  id does not belong to the current request are discarded, so late sentinel
  answers can never leak into the next command's response.
* Tolerant auth: skips the empty RESPONSE_VALUE that srcds sends before the
  AUTH_RESPONSE, treats id == -1 as wrong password, and an immediate close
  during auth as a (probable) wrong password as well.
* UTF-8 bodies (player names can contain any Unicode), trailing NULs stripped.
* Helpers: ListPlayers parser (ASA EOS IDs and legacy ASE SteamIDs),
  "no response" detection, safe argument quoting.

Packet layout (little endian):  int32 size | int32 id | int32 type | body\\0 | \\0
size = len(body) + 10 (id + type + two NUL bytes).
"""
from __future__ import annotations

import ipaddress
import logging
import re
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import List, Optional

_log = logging.getLogger(__name__)

__all__ = [
    "RconClient", "RconError", "RconAuthError", "RconConnectionError", "RconTimeout",
    "Player", "parse_list_players", "is_no_response", "quote_arg",
    "ChatLine", "parse_chat", "check_player_id", "COMMAND_CATALOG", "command_info", "is_dangerous",
    "ADMIN_COMMANDS",
    "SERVERDATA_AUTH", "SERVERDATA_AUTH_RESPONSE", "SERVERDATA_EXECCOMMAND",
    "SERVERDATA_RESPONSE_VALUE",
]

SERVERDATA_AUTH = 3
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_RESPONSE_VALUE = 0

# Hard sanity cap for one packet.  ARK sends big answers (GetGameLog, GetChat)
# as a single packet that can be far larger than the 4096 of the Valve spec.
MAX_PACKET_SIZE = 16 * 1024 * 1024
NO_RESPONSE_MARKER = "server received, but no response"


class RconError(Exception):
    """Base class for all RCON errors."""


class RconConnectionError(RconError):
    """Could not connect / connection lost."""


class RconAuthError(RconError):
    """Wrong ServerAdminPassword (or RCON rejected the login)."""


class RconTimeout(RconConnectionError):
    """No (complete) answer within the timeout."""


def local_rcon_address(value: str) -> str:
    """Only numeric IPv4 targets. The connecting socket verifies ownership."""
    try:
        ip = ipaddress.IPv4Address(str(value))
    except ValueError:
        raise RconConnectionError("invalid RCON binding") from None
    if ip.is_unspecified:
        return "127.0.0.1"
    if ip.is_multicast or ip.is_reserved:
        raise RconConnectionError("invalid RCON binding")
    return str(ip)


def _pack(req_id: int, ptype: int, body: str) -> bytes:
    raw = body.encode("utf-8") + b"\x00\x00"
    return struct.pack("<iii", len(raw) + 8, req_id, ptype) + raw


class RconClient:
    """Thread-safe, reconnecting Source-RCON client.

    >>> with RconClient("127.0.0.1", 27020, "secret") as rc:
    ...     print(rc.command("ListPlayers"))
    """

    def __init__(self, host: str, port: int, password: str, *,
                 connect_timeout: float = 5.0, timeout: float = 10.0,
                 multi_packet: str = "auto", quiet_window: float = 0.25,
                 keepalive: bool = True, retries: int = 1, local_only: bool = False):
        if multi_packet not in ("auto", "sentinel", "quiet", "single"):
            raise ValueError("multi_packet must be auto|sentinel|quiet|single")
        self.host, self.port, self.password = host, int(port), password
        self.connect_timeout = connect_timeout
        self.timeout = timeout
        self.multi_packet = multi_packet
        self.quiet_window = quiet_window
        self.keepalive = keepalive
        self.retries = retries
        self.local_only = local_only
        self._sock: Optional[socket.socket] = None
        self._buf = b""
        self._next_id = 1
        self._lock = threading.RLock()
        self._sentinel_echo_seen = False      # learned: server mirrors type-0 packets
        self.last_used = 0.0

    # ------------------------------------------------------------- lifecycle
    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        with self._lock:
            if self._sock is not None:
                return
            try:
                if self.local_only:
                    host = local_rcon_address(self.host)
                    # Bind the actual TCP socket before every connection, including
                    # retries. A private subnet or DNS result alone proves nothing.
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    try:
                        s.settimeout(self.connect_timeout)
                        s.bind((host, 0))
                        s.connect((host, self.port))
                    except BaseException:
                        s.close()
                        raise
                else:
                    s = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
            except socket.timeout as e:
                _log.debug("rcon connect %s:%s timed out", self.host, self.port)
                raise RconTimeout(f"connect to {self.host}:{self.port} timed out") from e
            except OSError as e:
                raise RconConnectionError(f"cannot connect to {self.host}:{self.port}: {e}") from e
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.keepalive:
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                except OSError:
                    pass
            self._sock, self._buf = s, b""
            try:
                self._auth()
            except RconAuthError as e:
                _log.warning("rcon login to %s:%s rejected: %s", self.host, self.port, e)
                self.close()
                raise
            except BaseException:
                self.close()
                raise
            _log.debug("rcon connected to %s:%s", self.host, self.port)
            self.last_used = time.monotonic()

    def close(self) -> None:
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock, self._buf = None, b""

    # ------------------------------------------------------------- low level
    def _new_id(self) -> int:
        i = self._next_id
        self._next_id = 1 if self._next_id >= 0x7FFFFFF0 else self._next_id + 1
        return i

    def _send(self, req_id: int, ptype: int, body: str) -> None:
        assert self._sock is not None
        try:
            self._sock.sendall(_pack(req_id, ptype, body))
        except OSError as e:
            raise RconConnectionError(f"send failed: {e}") from e

    def _fill(self, n: int, deadline: float) -> bool:
        """Ensure len(self._buf) >= n. Returns False on timeout, raises on EOF."""
        assert self._sock is not None
        while len(self._buf) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self._sock.settimeout(left)
            try:
                chunk = self._sock.recv(max(65536, n - len(self._buf)))
            except socket.timeout:
                return False
            except OSError as e:
                raise RconConnectionError(f"receive failed: {e}") from e
            if not chunk:
                raise RconConnectionError("connection closed by server")
            self._buf += chunk
        return True

    def _recv_packet(self, deadline: float):
        """Return (id, type, body_bytes) or None on timeout.

        A timeout in the middle of a packet is treated as a broken stream.
        """
        if not self._fill(4, deadline):
            return None
        (size,) = struct.unpack_from("<i", self._buf, 0)
        if size < 10 or size > MAX_PACKET_SIZE:
            raise RconConnectionError(f"invalid packet size {size} (not an RCON server?)")
        if not self._fill(4 + size, deadline + self.timeout):
            raise RconTimeout("timeout in the middle of a packet")
        pkt, self._buf = self._buf[4:4 + size], self._buf[4 + size:]
        req_id, ptype = struct.unpack_from("<ii", pkt, 0)
        body = pkt[8:]
        # Normally body ends with two NULs; be tolerant with 0, 1 or 2.
        return req_id, ptype, body.rstrip(b"\x00")

    def _data_ready(self, wait: float) -> bool:
        if self._buf:
            return True
        assert self._sock is not None
        try:
            r, _, _ = select.select([self._sock], [], [], max(0.0, wait))
        except (OSError, ValueError):
            return True  # let recv surface the error
        return bool(r)

    # ------------------------------------------------------------- auth
    def _auth(self) -> None:
        auth_id = self._new_id()
        self._send(auth_id, SERVERDATA_AUTH, self.password)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                pkt = self._recv_packet(deadline)
            except RconConnectionError as e:
                raise RconAuthError(f"server closed the connection during login "
                                    f"(wrong ServerAdminPassword?): {e}") from e
            if pkt is None:
                raise RconTimeout("no answer to RCON login (is RCONEnabled=True and the port right?)")
            rid, ptype, _ = pkt
            if rid == -1:
                raise RconAuthError("RCON password rejected (ServerAdminPassword wrong)")
            if ptype == SERVERDATA_AUTH_RESPONSE:
                if rid == auth_id:
                    return
                raise RconAuthError(f"unexpected auth response id {rid}")
            # srcds sends an empty RESPONSE_VALUE first -> skip it

    # ------------------------------------------------------------- command
    def command(self, cmd: str, timeout: Optional[float] = None) -> str:
        """Execute a console command and return the response text ('' if none).

        timeout: total time to wait for the first byte of the answer
        (SaveWorld on a big map may need 30-60 s).
        """
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError("empty command")
        if "\x00" in cmd or "\n" in cmd or "\r" in cmd:
            raise ValueError("command must not contain NUL/newline characters")
        with self._lock:
            attempt = 0
            while True:
                reused = self._sock is not None
                self.connect()
                try:
                    out = self._exchange(cmd, self.timeout if timeout is None else timeout)
                    self.last_used = time.monotonic()
                    return out
                except RconTimeout:
                    self.close()
                    raise
                except _NothingReceived as e:
                    # The socket was stale (server closed an idle connection):
                    # nothing was received, so the command was most likely never
                    # executed -> safe to retry once on a fresh connection.
                    self.close()
                    if reused and attempt < self.retries:
                        attempt += 1
                        _log.debug("rcon stale connection to %s:%s - reconnecting", self.host, self.port)
                        continue
                    raise RconConnectionError(str(e)) from None
                except RconError:
                    self.close()
                    raise

    def _exchange(self, cmd: str, timeout: float) -> str:
        cmd_id = self._new_id()
        use_sentinel = self.multi_packet in ("auto", "sentinel")
        sentinel_id = self._new_id() if use_sentinel else None
        try:
            self._send(cmd_id, SERVERDATA_EXECCOMMAND, cmd)
            if use_sentinel:
                self._send(sentinel_id, SERVERDATA_RESPONSE_VALUE, "")
        except RconConnectionError as e:
            raise _NothingReceived(str(e)) from None

        parts: List[bytes] = []
        got_any = False
        deadline = time.monotonic() + timeout
        while True:
            if got_any and self.multi_packet in ("auto", "quiet"):
                # quiet window: if nothing more arrives soon the answer is complete
                wait = self.quiet_window
                if self._sentinel_echo_seen and self.multi_packet == "auto":
                    wait = max(wait, 2.0)  # server echoes sentinels -> trust them
                if not self._data_ready(wait):
                    break
                pkt_deadline = time.monotonic() + self.timeout
            elif got_any and self.multi_packet == "single":
                break
            else:
                pkt_deadline = deadline
            try:
                pkt = self._recv_packet(pkt_deadline)
            except RconConnectionError as e:
                if not got_any:
                    raise _NothingReceived(str(e)) from None
                # Answer was received, server closed afterwards (e.g. it did not
                # like the sentinel).  Return what we have; reconnect next time.
                self.close()
                if self.multi_packet == "auto":
                    self.multi_packet = "quiet"
                break
            if pkt is None:
                if got_any:
                    break
                raise RconTimeout(f"no answer to RCON command within {timeout:.0f}s")
            rid, ptype, body = pkt
            if rid == -1:
                raise RconAuthError("server reports not authenticated")
            if rid == cmd_id:
                parts.append(body)
                got_any = True
            elif sentinel_id is not None and rid == sentinel_id:
                if not got_any:
                    # Mirror arrived before any command output -> command had
                    # no output at all (some servers send nothing).
                    pass
                if ptype == SERVERDATA_RESPONSE_VALUE and not body:
                    self._sentinel_echo_seen = True
                self._swallow_sentinel_tail(sentinel_id)
                break
            # else: stale packet of an earlier request -> discard
        return b"".join(parts).decode("utf-8", errors="replace")

    def _swallow_sentinel_tail(self, sentinel_id: int) -> None:
        """srcds answers the empty packet with two packets; eat the 2nd quickly."""
        if self._data_ready(0.05):
            try:
                pkt = self._recv_packet(time.monotonic() + 0.2)
            except RconError:
                return
            if pkt is not None and pkt[0] != sentinel_id:
                # Not ours - should not happen; drop it (ids are unique anyway)
                pass

    # ------------------------------------------------------------- helpers
    def try_command(self, cmd: str, timeout: Optional[float] = None) -> Optional[str]:
        """Like command() but returns None instead of raising."""
        try:
            return self.command(cmd, timeout)
        except (RconError, OSError):
            return None

    def list_players(self) -> List["Player"]:
        return parse_list_players(self.command("ListPlayers"))

    def save_world(self, timeout: float = 120.0) -> str:
        return self.command("SaveWorld", timeout=timeout)

    def broadcast(self, msg: str) -> str:
        return self.command("Broadcast " + _one_line(msg))

    def server_chat(self, msg: str) -> str:
        return self.command("ServerChat " + _one_line(msg))

    def kick(self, eos_id: str) -> str:
        return self.command("KickPlayer " + _check_id(eos_id))

    def ban(self, eos_id: str) -> str:
        return self.command("BanPlayer " + _check_id(eos_id))

    def unban(self, eos_id: str) -> str:
        return self.command("UnbanPlayer " + _check_id(eos_id))

    def get_chat(self) -> str:
        """Returns the chat buffer since the last GetChat (destructive read!)."""
        out = self.command("GetChat")
        return "" if is_no_response(out) else out

    def server_chat_to(self, eos_id: str, msg: str) -> str:
        """Private message to one player by EOS id (ASA wants the id in quotes)."""
        return self.command(f'ServerChatTo "{_check_id(eos_id)}" {_one_line(msg)}')

    def server_chat_to_player(self, name: str, msg: str) -> str:
        """Private message to one player by (character/platform) name."""
        return self.command(f"ServerChatToPlayer {quote_arg(name)} {_one_line(msg)}")

    def allow_join(self, eos_id: str) -> str:
        """Whitelist (PlayersJoinNoCheckList)."""
        return self.command("AllowPlayerToJoinNoCheck " + _check_id(eos_id))

    def disallow_join(self, eos_id: str) -> str:
        return self.command("DisallowPlayerToJoinNoCheck " + _check_id(eos_id))


class _NothingReceived(RconConnectionError):
    pass


# ----------------------------------------------------------------- parsing helpers
@dataclass
class Player:
    index: int
    name: str
    player_id: str          # ASA: 32-hex EOS ProductUserId; ASE: 17-digit SteamID64
    id_kind: str            # "eos" | "steam" | "unknown"


_LP_LINE = re.compile(r"^\s*(\d+)\.\s*(.*?),\s*([^,\s]+)\s*$")
_EOS_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_STEAM_RE = re.compile(r"^\d{17}$")


def parse_list_players(text: str) -> List[Player]:
    """Parse ListPlayers output.

    ASA:   '0. SomeName, 0002a1b2c3d4e5f60718293a4b5c6d7e\\n1. Other, Name, 0002...'
    ASE:   '0. SomeName, 76561198000000000'
    Empty: 'No Players Connected' (plus optional trailing spaces/newlines)
    Names may contain commas -> the id is always the LAST comma separated field.
    """
    players: List[Player] = []
    if not text or "no players connected" in text.lower():
        return players
    for line in text.replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        m = _LP_LINE.match(line)
        if not m:
            continue
        idx, name, pid = int(m.group(1)), m.group(2).strip(), m.group(3).strip()
        kind = "eos" if _EOS_RE.match(pid) else "steam" if _STEAM_RE.match(pid) else "unknown"
        players.append(Player(idx, name, pid, kind))
    return players


def is_no_response(text: Optional[str]) -> bool:
    """ARK answers commands without output with 'Server received, But no response!!'."""
    if text is None:
        return True
    t = text.strip()
    return not t or t.lower().startswith(NO_RESPONSE_MARKER)


def quote_arg(s: str) -> str:
    """Quote an argument for ARK console commands (e.g. ServerChatTo "<EOS>" msg)."""
    return '"' + _one_line(s).replace('"', "'") + '"'


def _one_line(s: str) -> str:
    s = str(s).replace("\x00", "").replace("\r", " ").replace("\n", " ").strip()
    if not s:
        raise ValueError("empty message")
    return s


_ID_RE = re.compile(r"^[0-9A-Za-z]{8,64}$")


def _check_id(pid: str) -> str:
    pid = str(pid).strip()
    if not _ID_RE.match(pid):
        raise ValueError(f"invalid player id {pid!r}")
    return pid


def check_player_id(pid: str) -> str:
    """Public validator: returns the stripped id or raises ValueError (safe for console commands)."""
    return _check_id(pid)


# ----------------------------------------------------------------- chat parsing
@dataclass
class ChatLine:
    name: str           # sender ("SERVER" for server messages, "" if unknown)
    text: str
    character: str = ""  # character / tribe part in parentheses, if present
    kind: str = "chat"   # chat | server | system


_CHAT_RE = re.compile(r"^(?P<name>[^:\r\n]{1,96}?)(?:\s\((?P<char>[^()]{0,96})\))?:\s?(?P<text>.*)$")


def parse_chat(text: Optional[str]) -> List[ChatLine]:
    """Parse GetChat output into ChatLine objects.

    Seen formats: 'PlatformName (CharacterName): message', 'SERVER: message',
    'AdminCmd: ...' and free-form system lines (joins/leaves).  Unknown shapes
    are kept as kind='system' with the whole line as text - nothing is dropped.
    """
    out: List[ChatLine] = []
    if text is None or is_no_response(text):
        return out
    for raw in str(text).replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line or is_no_response(line):
            continue
        m = _CHAT_RE.match(line)
        low = line.lower()
        if m and not low.startswith("admincmd:"):
            name = m.group("name").strip()
            kind = "server" if name.upper() == "SERVER" else "chat"
            out.append(ChatLine(name=name, text=m.group("text").strip(), character=(m.group("char") or "").strip(),
                                kind=kind))
        else:
            out.append(ChatLine(name="", text=line, kind="system"))
    return out


# ----------------------------------------------------------------- command catalogue
# Commands that make sense for a manager UI and that run without a player
# context (RCON has no 'self'/'crosshair' target).  "cheat " prefix is NOT
# needed over RCON (RCON runs as admin); it is harmless if present.
ADMIN_COMMANDS = {
    "SaveWorld": "Save the world to disk (do this before DoExit / backups).",
    "DoExit": "Shut the server down (no auto-restart).",
    "ListPlayers": "Connected players: '<n>. <Name>, <EOS-ID>' or 'No Players Connected'.",
    "Broadcast <msg>": "Big centered on-screen message to all players.",
    "ServerChat <msg>": "Chat message as SERVER to all players.",
    'ServerChatTo "<EOS-ID>" <msg>': "Private chat message to one player (EOS ID in quotes).",
    'ServerChatToPlayer "<name>" <msg>': "Private chat message by player name.",
    "KickPlayer <EOS-ID>": "Kick (no ban).",
    "BanPlayer <EOS-ID>": "Ban (persists in BanList.txt).",
    "UnbanPlayer <EOS-ID>": "Remove ban.",
    "AllowPlayerToJoinNoCheck <EOS-ID>": "Add to whitelist (PlayersJoinNoCheckList.txt; enforced with -exclusivejoin).",
    "DisallowPlayerToJoinNoCheck <EOS-ID>": "Remove from whitelist.",
    "GetChat": "Chat lines since last GetChat (destructive read; poll every 1-5 s).",
    "GetGameLog": "Game/tribe log (needs -servergamelog; 100 entries per call).",
    "SetTimeOfDay <HH:MM[:SS]>": "Set in-game time.",
    "DestroyWildDinos": "Wipe wild dinos (respawn fresh).",
    "SetMessageOfTheDay <msg>": "Set MOTD (persists to GameUserSettings.ini [MessageOfTheDay]).",
    "Slomo <f>": "Game speed multiplier (1 = normal).",
    "GetTribeIdPlayerList <TribeID>": "Members of a tribe.",
    "SetPlayerPos / TeleportPlayerIDToMe ...": "Player-context commands; mostly NOT usable over RCON.",
}


# ----------------------------------------------------------------- curated console catalogue (v2)
# Each entry: command name, argument hint, template inserted into the console,
# category, danger flag, DE/EN descriptions.  "verified": the command is
# documented to work over RCON on ASA (ark.wiki.gg console commands / admin
# guides); False = community knowledge, shown with a small "may not work" hint.
# Dangerous commands need an explicit confirmation in the API (confirm: true).
def _c(cmd, args, cat, en, de, dangerous=False, verified=True, template=None):
    return {"command": cmd, "args": args, "template": template or (cmd + (" " if args else "")),
            "category": cat, "dangerous": dangerous, "verified": verified,
            "desc": {"en": en, "de": de}}


COMMAND_CATALOG: List[dict] = [
    # --- server
    _c("SaveWorld", "", "server", "Save the world to disk now.", "Speichert die Welt sofort."),
    _c("DoExit", "", "server", "Shut the server down immediately (no restart). Prefer the Stop button: it saves and "
       "warns players first.", "Fährt den Server sofort herunter (kein Neustart). Besser den Stopp-Knopf nutzen: "
       "der speichert und warnt die Spieler vorher.", dangerous=True),
    _c("ListPlayers", "", "server", "List connected players with their EOS IDs.",
       "Zeigt verbundene Spieler mit ihren EOS-IDs."),
    _c("SetMessageOfTheDay", "<text>", "server", "Set the message of the day shown on join.",
       "Setzt die Nachricht des Tages, die beim Betreten angezeigt wird."),
    _c("SetTimeOfDay", "<HH:MM[:SS]>", "server", "Set the in-game time of day, e.g. 08:00.",
       "Setzt die Uhrzeit im Spiel, z. B. 08:00."),
    _c("Slomo", "<factor>", "server", "Change game speed for everyone (1 = normal). Reset with Slomo 1.",
       "Ändert die Spielgeschwindigkeit für alle (1 = normal). Zurücksetzen mit Slomo 1.", dangerous=True),
    _c("PlayersOnly", "", "server", "Freeze all creatures and crafting (toggle). Run again to unfreeze.",
       "Friert alle Kreaturen und das Herstellen ein (Umschalter). Nochmal ausführen zum Auftauen.",
       dangerous=True, verified=False),
    _c("ForceUpdateDynamicConfig", "", "server", "Reload the dynamic config (only with -UseDynamicConfig).",
       "Lädt die dynamische Konfiguration neu (nur mit -UseDynamicConfig).", verified=False),
    _c("GetGameLog", "", "server", "Read the newest game/admin log entries (needs -servergamelog).",
       "Liest die neuesten Spiel-/Admin-Logeinträge (braucht -servergamelog)."),
    _c("GetChat", "", "server", "Chat lines since the last call. The manager already collects chat - see the "
       "Chat tab.", "Chatzeilen seit dem letzten Abruf. Der Manager sammelt den Chat bereits - siehe Reiter Chat."),
    # --- messages
    _c("Broadcast", "<text>", "messages", "Big on-screen message for all players.",
       "Große Bildschirmnachricht an alle Spieler."),
    _c("ServerChat", "<text>", "messages", "Chat message from SERVER to all players.",
       "Chatnachricht von SERVER an alle Spieler."),
    _c("ServerChatTo", '"<EOS-ID>" <text>', "messages", "Private chat message to one player (EOS ID in quotes).",
       "Private Chatnachricht an einen Spieler (EOS-ID in Anführungszeichen).", template='ServerChatTo "" '),
    _c("ServerChatToPlayer", '"<name>" <text>', "messages", "Private chat message to one player by name.",
       "Private Chatnachricht an einen Spieler über den Namen.", template='ServerChatToPlayer "" '),
    # --- players
    _c("KickPlayer", "<EOS-ID>", "players", "Kick a player (they can rejoin).",
       "Wirft einen Spieler raus (er kann wieder beitreten)."),
    _c("BanPlayer", "<EOS-ID>", "players", "Ban a player from this server.", "Sperrt einen Spieler auf diesem Server.",
       dangerous=True),
    _c("UnbanPlayer", "<EOS-ID>", "players", "Lift a ban.", "Hebt eine Sperre auf."),
    _c("AllowPlayerToJoinNoCheck", "<EOS-ID>", "players", "Add a player to the whitelist.",
       "Fügt einen Spieler zur Whitelist hinzu."),
    _c("DisallowPlayerToJoinNoCheck", "<EOS-ID>", "players", "Remove a player from the whitelist.",
       "Entfernt einen Spieler von der Whitelist."),
    _c("KillPlayer", "<PlayerID>", "players", "Kill a player's character (in-game player ID, not EOS ID).",
       "Tötet die Spielfigur eines Spielers (Spieler-ID im Spiel, nicht die EOS-ID).", dangerous=True),
    _c("GiveExpToPlayer", "<PlayerID> <amount> <fromTribeShare 0|1> <preventSharing 0|1>", "players",
       "Give experience to a player.", "Gibt einem Spieler Erfahrungspunkte."),
    _c("GiveItemToPlayer", "<PlayerID> <BlueprintPath> <quantity> <quality> <isBlueprint 0|1>", "players",
       "Give an item to a player by blueprint path.", "Gibt einem Spieler einen Gegenstand über den Blueprint-Pfad."),
    _c("ClearPlayerInventory", "<PlayerID> <inventory 0|1> <slots 0|1> <equipment 0|1>", "players",
       "Delete items of a player. Cannot be undone.", "Löscht Gegenstände eines Spielers. Nicht umkehrbar.",
       dangerous=True),
    _c("RenamePlayer", '"<old name>" <new name>', "players", "Rename a player's character.",
       "Benennt die Spielfigur eines Spielers um.", template='RenamePlayer "" '),
    # --- tribes
    _c("GetTribeIdPlayerList", "<TribeID>", "tribes", "List the members of a tribe.", "Zeigt die Mitglieder eines Stammes."),
    _c("RenameTribe", '"<old name>" <new name>', "tribes", "Rename a tribe.", "Benennt einen Stamm um.",
       template='RenameTribe "" '),
    _c("DestroyTribeId", "<TribeID>", "tribes", "Delete a whole tribe with all dinos, structures and players. "
       "Cannot be undone.", "Löscht einen ganzen Stamm mit allen Dinos, Bauten und Spielern. Nicht umkehrbar.",
       dangerous=True),
    _c("DestroyTribeIdDinos", "<TribeID>", "tribes", "Delete all tamed dinos of a tribe.",
       "Löscht alle gezähmten Dinos eines Stammes.", dangerous=True),
    _c("DestroyTribeIdStructures", "<TribeID>", "tribes", "Delete all structures of a tribe.",
       "Löscht alle Bauten eines Stammes.", dangerous=True),
    _c("DestroyTribeIdPlayers", "<TribeID>", "tribes", "Delete all player characters of a tribe.",
       "Löscht alle Spielfiguren eines Stammes.", dangerous=True),
    _c("DestroyTribeStructuresLessThan", "<TribeID> <count>", "tribes",
       "Delete a tribe's structure groups with fewer than <count> pieces (spam cleanup).",
       "Löscht Bautengruppen eines Stammes mit weniger als <Anzahl> Teilen (Spam aufräumen).",
       dangerous=True, verified=False),
    # --- world
    _c("DestroyWildDinos", "", "world", "Remove all wild creatures; they respawn fresh (good after changing "
       "spawn or level settings). Tamed dinos stay.", "Entfernt alle wilden Kreaturen; sie spawnen neu (gut nach "
       "Änderungen an Spawn- oder Level-Einstellungen). Gezähmte bleiben.", dangerous=True),
    _c("DestroyAllEnemies", "", "world", "Remove ALL creatures including tamed ones. Almost never what you want.",
       "Entfernt ALLE Kreaturen inklusive gezähmter. Fast nie gewünscht.", dangerous=True),
    _c("DestroyAll", "<ClassName> [TribeID]", "world", "Remove every actor of a class (optionally of one tribe).",
       "Entfernt alle Objekte einer Klasse (optional nur eines Stammes).", dangerous=True),
    _c("SpawnDino", "<BlueprintPath> <X> <Y> <Z> <level>", "world", "Spawn a wild creature at map coordinates.",
       "Spawnt eine wilde Kreatur an Kartenkoordinaten.", verified=False),
]

_DANGEROUS = {c["command"].lower() for c in COMMAND_CATALOG if c["dangerous"]}
_CATALOG_BY_NAME = {c["command"].lower(): c for c in COMMAND_CATALOG}


def _verb(command: str) -> str:
    words = str(command or "").split()
    return next((word.lower() for word in words if word.lower() not in ("admincheat", "cheat")), "")


def command_info(command: str) -> Optional[dict]:
    """Catalogue entry for the verb of `command` (ignores a cheat/admincheat prefix)."""
    return _CATALOG_BY_NAME.get(_verb(command))


def is_dangerous(command: str) -> bool:
    return _verb(command) in _DANGEROUS
