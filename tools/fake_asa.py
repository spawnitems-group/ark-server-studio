#!/usr/bin/env python3
"""fake_asa.py – faithful stand-in for ArkAscendedServer.exe (simulation mode, ARCHITECTURE.md §2).

Started by the manager in sim mode as:  <python> fake_asa.py -simroot="<install dir>" <real ASA argument string>
It accepts exactly the arguments the real server gets (map URL token with ?options, -port=, -mods= …), either as
separate argv entries or as ONE string (Windows-style quoting is parsed).

What it does
  * writes ShooterGame/Saved/Logs/ShooterGame.log in UE style ("[2026.12.15-20.31.02:123][  0]…"), rotating the
    previous log to ShooterGame-backup-<ts>.log like UE does (a second live instance on the same install falls back
    to ShooterGame_2.log, as the real server does when the file is locked),
  * creates Saved/Config/WindowsServer/{GameUserSettings,Game}.ini when missing and the SQLite save
    Saved/SavedArks/<Map>/<Map>.ark (or Saved/<AltSaveDirectoryName>/<Map>/<Map>.ark),
  * binds the UDP game port, simulates loading, then logs
        "Server has completed startup and is now advertising for join."
    and only then opens Source RCON on RCONPort (password = ?ServerAdminPassword= or GUS ServerAdminPassword),
  * simulates 2–3 players joining/leaving + chat (log lines below and GetChat buffer),
  * RCON: ListPlayers, SaveWorld, DoExit (exits ~3 s later after saving), Broadcast, ServerChat, ServerChatTo,
    GetChat, GetGameLog, KickPlayer, BanPlayer, UnbanPlayer, AllowPlayerToJoinNoCheck, DisallowPlayerToJoinNoCheck,
    SetMessageOfTheDay, DestroyWildDinos, SetTimeOfDay; anything else → "Server received, But no response!!".

Log line formats (tolerant parsers should accept them; exact ASA texts are partly unverified):
    <Name> [UniqueNetId:<32hex> Platform:<PLAT>] joined this ARK!
    <Name> [UniqueNetId:<32hex> Platform:<PLAT>] left this ARK!
    <Name> (<Character>): <text>                 (chat)
    SERVER: <text>                               (ServerChat)
    Saving world... / World Save Complete! Took 0.42 seconds

Environment knobs (for tests / UI demos)
    FAKE_ASA_STARTUP_S     seconds until "advertising for join" (default 8)
    FAKE_ASA_CRASH_AFTER   crash with exit code 0xC0000005 (-1073741819; 5 on POSIX) after N seconds
    FAKE_ASA_HANG_AFTER    stop logging/answering RCON after N seconds (hang detection tests)
    FAKE_ASA_PLAYERS       max simulated players (default 3; 0 = empty server)
    FAKE_ASA_PLAYER_TICK   seconds between player events (default 20)
    FAKE_ASA_EXIT_DELAY    seconds between DoExit and process exit (default 3)
    FAKE_ASA_SAVE_S        duration of a world save (default 0.4)
    FAKE_ASA_RCON_MODE     "ark" (default: single packet, sentinel ignored) | "srcds" (mirror empty packets)
    FAKE_ASA_SEED          RNG seed
"""
from __future__ import annotations

import datetime as _dt
import os
import random
import re
import socket
import sqlite3
import struct
import sys
import threading
import time
from pathlib import Path

if __name__ == "__main__" and not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import sim_guard  # noqa: E402

CRASH_CODE = -1073741819   # 0xC0000005 EXCEPTION_ACCESS_VIOLATION
NO_RESPONSE = "Server received, But no response!! \n "
PLAYER_POOL = [
    ("Rexy McRexface", "0002a1b2c3d4e5f60718293a4b5c6d7e"),
    ("Dodo-Queen", "0002b2c3d4e5f60718293a4b5c6d7e8f"),
    ("Hans, der Jäger", "0002c3d4e5f60718293a4b5c6d7e8f90"),
    ("ArgyLover", "0002d4e5f60718293a4b5c6d7e8f9012"),
    ("Mia", "0002e5f60718293a4b5c6d7e8f901234"),
    ("TekTitan", "0002f60718293a4b5c6d7e8f90123456"),
]
CHAT_LINES = ["hi all", "anyone seen a rex?", "brb", "lol", "wo ist die Basis?", "gg", "need metal pls",
              "server is smooth today", "Danke!", "who wants to raid the cave?"]


def env_f(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


# ----------------------------------------------------------------------------------------------- args
def split_windows_cmdline(s: str) -> list[str]:
    """CommandLineToArgvW-compatible splitting (backslash/quote rules)."""
    args, cur, i, n, inq, have = [], [], 0, len(s), False, False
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
                have = True
                continue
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
            if have or cur:
                args.append("".join(cur))
                cur, have = [], False
            i += 1
            continue
        cur.append(c)
        have = True
        i += 1
    if have or cur:
        args.append("".join(cur))
    return args


def parse_args(argv: list[str]) -> dict:
    if len(argv) == 1 and (" -" in argv[0] or "?" in argv[0]):
        argv = split_windows_cmdline(argv[0])
    opts = {"url": None, "map": None, "url_opts": {}, "switches": {}, "raw": argv}
    for a in argv:
        if a.lower().endswith(("arkascendedserver.exe", "fake_asa.py")):
            continue
        if a.startswith("-"):
            k, _, v = a[1:].partition("=")
            opts["switches"][k.lower()] = v.strip('"') if _ else True
        elif opts["url"] is None:
            opts["url"] = a
            parts = a.split("?")
            opts["map"] = parts[0]
            for p in parts[1:]:
                k, _, v = p.partition("=")
                if k:
                    opts["url_opts"][k.lower()] = v.strip('"') if _ else True
    return opts


def resolve_root(switches: dict) -> Path:
    """Install root: -simroot= / --root= (what the manager passes); else derived from the cwd only when the cwd is
    the real exe folder (<root>/ShooterGame/Binaries/Win64); else the cwd itself. Never a filesystem root."""
    explicit = switches.get("simroot") or switches.get("-root") or switches.get("root")
    if explicit and explicit is not True:
        root = Path(str(explicit)).expanduser().absolute()
    else:
        cwd = Path.cwd().resolve()
        parts = [p.lower() for p in cwd.parts[-3:]]
        root = cwd.parents[2] if parts == ["shootergame", "binaries", "win64"] else cwd
    if root == Path(root.anchor):
        raise SystemExit("fake_asa: refusing to use a filesystem root as install root; pass -simroot=<dir>")
    return root


def read_ini_value(path: Path, section: str, key: str):
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if raw.startswith(b"\xff\xfe"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    sec = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            sec = s[1:-1].strip().lower()
            continue
        if sec == section.lower() and "=" in s:
            k, v = s.split("=", 1)
            if k.strip().lower() == key.lower():
                return v.strip()
    return None


# ----------------------------------------------------------------------------------------------- server
class FakeServer:
    def __init__(self, opts: dict):
        self.opts = opts
        sw, uo = opts["switches"], opts["url_opts"]
        self.root = resolve_root(sw)
        self.map = opts["map"] or "TheIsland_WP"
        alt = uo.get("altsavedirectoryname")
        if any(value in (".", "..") or any(c in value for c in "/\\:") for value in (self.map, str(alt))):
            raise sim_guard.ModeError()
        sim_guard.check_install(self.root, True, claim=True)
        self.session = str(uo.get("sessionname") or "ARK #123456")
        self.port = int(sw.get("port") or 7777)
        # The simulator never needs LAN exposure, even for an ordinary test session.
        self.bind_address = "127.0.0.1"
        self.enable_rcon = str(uo.get("rconenabled", "true")).lower() != "false"
        self.slots = int(sw.get("winlivemaxplayers") or 70)
        self.platform = str(sw.get("serverplatform") or "ALL")
        self.mods = [m for m in str(sw.get("mods") or "").split(",") if m.strip()]
        self.saved = self.root / "ShooterGame" / "Saved"
        self.cfg_dir = self.saved / "Config" / "WindowsServer"
        gus = self.cfg_dir / "GameUserSettings.ini"
        sim_guard.plain(self.root, gus, self.cfg_dir / "Game.ini", self.saved / "Crashes")
        self.rcon_port = int(uo.get("rconport") or read_ini_value(gus, "ServerSettings", "RCONPort") or 27020)
        self.admin_pw = str(uo.get("serveradminpassword") or read_ini_value(gus, "ServerSettings",
                                                                             "ServerAdminPassword") or "")
        self.save_dir = (self.saved / str(alt) / self.map) if alt else (self.saved / "SavedArks" / self.map)
        sim_guard.plain(self.root, self.save_dir)
        for folder in (self.save_dir, self.saved / "Logs"):
            if folder.exists():
                sim_guard.plain(self.root, *folder.iterdir())
        self.rng = random.Random(os.environ.get("FAKE_ASA_SEED") or None)
        self.t0 = time.time()
        self.lock = threading.RLock()
        self.online: dict[str, str] = {}      # eos -> name
        self.banned: set[str] = set()
        self.whitelist: set[str] = set()
        self.chat: list[str] = []
        self.gamelog: list[str] = []
        self.exiting = threading.Event()
        self.ready = threading.Event()
        self.hung = False
        self.log_f = None
        self.log_path = None
        self.udp = None
        self.rcon_sock = None
        self.rcon_mode = os.environ.get("FAKE_ASA_RCON_MODE", "ark").lower()

    # -------------------------------------------------------------------- logging
    def _open_log(self):
        logs = self.saved / "Logs"
        logs.mkdir(parents=True, exist_ok=True)
        for n in range(1, 10):
            name = "ShooterGame.log" if n == 1 else f"ShooterGame_{n}.log"
            p = logs / name
            owner = p.with_name(p.name + ".owner")
            try:
                other = int(owner.read_text().strip())
            except (OSError, ValueError):
                other = 0
            if other and other != os.getpid() and _pid_alive(other):
                continue   # "locked" by another live instance -> next file, like UE
            if p.exists() and p.stat().st_size:
                ts = _dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y.%m.%d-%H.%M.%S")
                try:
                    os.replace(p, logs / f"{p.stem}-backup-{ts}.log")
                except OSError:
                    pass
            owner.write_text(str(os.getpid()))
            self.log_path = p
            self.log_f = open(p, "a", encoding="utf-8", buffering=1, newline="\r\n")
            return
        raise SystemExit("no free log file")

    def log(self, text: str, frame: int = 0):
        if self.hung or self.log_f is None:
            return
        now = _dt.datetime.now()
        stamp = now.strftime("%Y.%m.%d-%H.%M.%S") + f":{now.microsecond // 1000:03d}"
        with self.lock:
            try:
                self.log_f.write(f"[{stamp}][{frame:3d}]{text}\n")
            except (OSError, ValueError):
                pass

    def stamp(self) -> str:
        return _dt.datetime.now().strftime("%Y.%m.%d_%H.%M.%S")

    # -------------------------------------------------------------------- files
    def _prepare_files(self):
        sim_guard.check_install(self.root, True)
        self.cfg_dir.mkdir(parents=True, exist_ok=True)
        gus = self.cfg_dir / "GameUserSettings.ini"
        if not gus.exists():
            gus.write_text("[ServerSettings]\nRCONEnabled=True\nRCONPort=%d\n\n[SessionSettings]\nSessionName=%s\n"
                           % (self.rcon_port, self.session), encoding="utf-8")
        game = self.cfg_dir / "Game.ini"
        if not game.exists():
            game.write_text("[/script/shootergame.shootergamemode]\n", encoding="utf-8")
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self.ark = self.save_dir / f"{self.map}.ark"
        con = sqlite3.connect(self.ark)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS game (key BLOB PRIMARY KEY, value BLOB)")
            con.execute("CREATE TABLE IF NOT EXISTS custom (key BLOB PRIMARY KEY, value BLOB)")
            con.execute("INSERT OR IGNORE INTO custom VALUES (?, ?)", (b"SaveHeader", b"fake-asa"))
            con.commit()
        finally:
            con.close()
        for m in self.mods:
            d = self.root / "ShooterGame" / "Binaries" / "Win64" / "ShooterGame" / "Mods" / "83374" / f"{m}_1"
            d.mkdir(parents=True, exist_ok=True)

    def save_world(self):
        self.log("Saving world...")
        time.sleep(env_f("FAKE_ASA_SAVE_S", 0.4))
        sim_guard.check_install(self.root, True)
        sim_guard.plain(self.root, self.ark, *(self.save_dir / f"{eos}.arkprofile" for eos in list(self.online)))
        con = sqlite3.connect(self.ark, timeout=10)
        try:
            con.execute("INSERT OR REPLACE INTO game VALUES (?, ?)", (b"SaveTime", str(time.time()).encode()))
            with self.lock:
                for eos, name in self.online.items():
                    con.execute("INSERT OR REPLACE INTO game VALUES (?, ?)", (eos.encode(), name.encode()))
            con.commit()
        finally:
            con.close()
        for eos, name in list(self.online.items()):
            try:
                (self.save_dir / f"{eos}.arkprofile").write_bytes(name.encode("utf-8"))
            except OSError:
                pass
        self.log(f"World Save Complete! Took {env_f('FAKE_ASA_SAVE_S', 0.4):.2f} seconds")

    # -------------------------------------------------------------------- players
    def player_loop(self):
        maxp = int(env_f("FAKE_ASA_PLAYERS", 3))
        tick = env_f("FAKE_ASA_PLAYER_TICK", 20)
        if maxp <= 0:
            return
        while not self.exiting.wait(max(0.2, tick * self.rng.uniform(0.6, 1.4))):
            if self.hung:
                continue
            with self.lock:
                online = dict(self.online)
            r = self.rng.random()
            if (len(online) < min(2, maxp) or r < 0.35) and len(online) < maxp:
                cands = [p for p in PLAYER_POOL if p[1] not in online and p[1] not in self.banned]
                if cands:
                    name, eos = self.rng.choice(cands)
                    with self.lock:
                        self.online[eos] = name
                    self.log(f"{self.stamp()}: {name} [UniqueNetId:{eos} Platform:{self.rng.choice(['PC', 'XSX', 'PS5'])}] joined this ARK!")
                    self.gamelog.append(f"{self.stamp()}: {name} joined this ARK!")
            elif r < 0.55 and online and len(online) > 1:
                eos = self.rng.choice(list(online))
                self._leave(eos)
            elif online:
                eos = self.rng.choice(list(online))
                name = online[eos]
                text = self.rng.choice(CHAT_LINES)
                line = f"{name} ({name.split(',')[0]}): {text}"
                self.log(line)
                with self.lock:
                    self.chat.append(line)

    def _leave(self, eos, verb="left this ARK!"):
        with self.lock:
            name = self.online.pop(eos, None)
        if name:
            self.log(f"{self.stamp()}: {name} [UniqueNetId:{eos} Platform:PC] {verb}")
            self.gamelog.append(f"{self.stamp()}: {name} left this ARK!")
        return name

    # -------------------------------------------------------------------- rcon
    def rcon_loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((self.bind_address, self.rcon_port))
        except OSError as e:
            self.log(f"LogNet: Warning: RCON could not bind port {self.rcon_port}: {e}")
            return
        s.listen(8)
        s.settimeout(0.5)
        self.rcon_sock = s
        self.log(f"RCON: listening on port {self.rcon_port}")
        while not self.exiting.is_set():
            try:
                c, _ = s.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self.rcon_client, args=(c,), daemon=True).start()

    def rcon_client(self, c: socket.socket):
        c.settimeout(1.0)
        buf, authed = b"", False
        try:
            while not self.exiting.is_set() or authed:
                try:
                    chunk = c.recv(65536)
                except socket.timeout:
                    if self.exiting.is_set():
                        break
                    continue
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 4:
                    (size,) = struct.unpack_from("<i", buf, 0)
                    if size < 10 or size > 1 << 20:
                        return
                    if len(buf) < 4 + size:
                        break
                    pkt, buf = buf[4:4 + size], buf[4 + size:]
                    rid, ptype = struct.unpack_from("<ii", pkt, 0)
                    body = pkt[8:].rstrip(b"\x00").decode("utf-8", errors="replace")
                    if self.hung:
                        continue           # swallow everything: client times out
                    if ptype == 3:          # AUTH
                        ok = bool(self.admin_pw) and body == self.admin_pw
                        self._send(c, rid, 0, "")
                        self._send(c, rid if ok else -1, 2, "")
                        authed = ok
                        if not ok:
                            self.log("RCON: authentication failed")
                            return
                        continue
                    if not authed:
                        self._send(c, -1, 2, "")
                        return
                    if ptype == 0:          # empty RESPONSE_VALUE sentinel
                        if self.rcon_mode == "srcds":
                            self._send(c, rid, 0, "")
                            self._send(c, rid, 0, "\x00\x01\x00\x00")
                        continue
                    out = self.command(body)
                    self._send(c, rid, 0, out)
                    if body.strip().lower() == "doexit":
                        return
        except OSError:
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass

    @staticmethod
    def _send(c, rid, ptype, body):
        raw = body.encode("utf-8") + b"\x00\x00"
        c.sendall(struct.pack("<iii", len(raw) + 8, rid, ptype) + raw)

    def command(self, line: str) -> str:
        cmd, _, arg = line.strip().partition(" ")
        low = cmd.lower()
        if low in ("cheat", "admincheat"):
            cmd, _, arg = arg.strip().partition(" ")
            low = cmd.lower()
        arg = arg.strip()
        if low == "listplayers":
            with self.lock:
                items = list(self.online.items())
            if not items:
                return "No Players Connected \n "
            return "\n".join(f"{i}. {n}, {e}" for i, (e, n) in enumerate(items)) + "\n "
        if low == "saveworld":
            self.save_world()
            return "World Saved \n "
        if low == "doexit":
            self.log("Server received DoExit command - shutting down")
            threading.Thread(target=self.shutdown, daemon=True).start()
            return "Exiting... \n "
        if low == "broadcast":
            self.log(f"Broadcast: {arg}")
            return NO_RESPONSE
        if low == "serverchat":
            line = f"SERVER: {arg}"
            self.log(line)
            with self.lock:
                self.chat.append(line)
            return NO_RESPONSE
        if low in ("serverchatto", "serverchattoplayer"):
            m = re.match(r'"([^"]*)"\s*(.*)', arg)
            if m:
                self.log(f"SERVER (to {m.group(1)}): {m.group(2)}")
            return NO_RESPONSE
        if low == "getchat":
            with self.lock:
                lines, self.chat = self.chat, []
            return ("\n".join(lines) + "\n ") if lines else NO_RESPONSE
        if low == "getgamelog":
            lines, self.gamelog = self.gamelog[:100], self.gamelog[100:]
            return ("\n".join(lines) + "\n ") if lines else NO_RESPONSE
        if low == "kickplayer":
            name = self._leave(arg, "was kicked")
            return f"{arg} Kicked \n " if name else f"Couldn't find player {arg} \n "
        if low == "banplayer":
            self.banned.add(arg)
            self._leave(arg, "was banned")
            return f"{arg} Banned \n "
        if low == "unbanplayer":
            self.banned.discard(arg)
            return f"{arg} Unbanned \n "
        if low == "allowplayertojoinnocheck":
            self.whitelist.add(arg)
            return f"{arg} Allow Player To Join No Check \n "
        if low == "disallowplayertojoinnocheck":
            self.whitelist.discard(arg)
            return f"{arg} Disallow Player To Join No Check \n "
        if low == "destroywilddinos":
            self.log("All Wild Dinos Destroyed")
            return "All Wild Dinos Destroyed \n "
        if low in ("setmessageoftheday", "settimeofday", "slomo"):
            return NO_RESPONSE
        return NO_RESPONSE

    # -------------------------------------------------------------------- lifecycle
    def shutdown(self, code: int = 0):
        time.sleep(0.3)
        self.save_world()
        delay = env_f("FAKE_ASA_EXIT_DELAY", 3)
        time.sleep(max(0.0, delay - 0.3))
        with self.lock:
            for eos in list(self.online):
                self._leave(eos)
        self.log("Exiting.")
        self.log("Log file closed, " + _dt.datetime.now().strftime("%m/%d/%y %H:%M:%S"))
        self.exiting.set()
        self._cleanup()
        os._exit(code)

    def crash(self):
        self.log("Fatal error!")
        self.log("Unhandled Exception: EXCEPTION_ACCESS_VIOLATION reading address 0x0000000000000038")
        self.log("ArkAscendedServer.exe!UPrimalCharacterStatusComponent::TickComponent() []")
        try:
            (self.saved / "Logs" / "crashcallstack.txt").write_text(
                "Unhandled Exception: EXCEPTION_ACCESS_VIOLATION reading address 0x0000000000000038\n"
                "ArkAscendedServer.exe!UPrimalCharacterStatusComponent::TickComponent()\n", encoding="utf-8")
            cdir = self.saved / "Crashes" / f"UECC-Windows-{os.getpid():08X}"
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "CrashContext.runtime-xml").write_text(
                "<FGenericCrashContext><RuntimeProperties><ErrorMessage>Unhandled Exception: "
                "EXCEPTION_ACCESS_VIOLATION reading address 0x0000000000000038</ErrorMessage>"
                "</RuntimeProperties></FGenericCrashContext>", encoding="utf-8")
        except OSError:
            pass
        self._cleanup()
        os._exit(CRASH_CODE if os.name == "nt" else (CRASH_CODE & 0xFF))

    def _cleanup(self):
        for s in (self.rcon_sock, self.udp):
            try:
                if s:
                    s.close()
            except OSError:
                pass
        try:
            if self.log_path:
                self.log_path.with_name(self.log_path.name + ".owner").unlink()
        except OSError:
            pass
        try:
            if self.log_f:
                self.log_f.flush()
        except (OSError, ValueError):
            pass

    def run(self):
        self._open_log()
        raw = " ".join(self.opts["raw"])
        self.log(f"Log file open, {_dt.datetime.now():%m/%d/%y %H:%M:%S}")
        self.log("LogInit: OS: Windows 11 (fake), CPU: FakeCPU 8-Core")
        self.log(f"LogInit: Command Line: {_mask(raw)}")
        self.log("ARK Version: 101.27 (fake_asa)")
        if sys.stdout is not None:
            print(f"fake_asa: map={self.map} port={self.port} rcon={self.rcon_port} root={self.root}", flush=True)
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.udp.bind((self.bind_address, self.port))
        except OSError as e:
            self.log(f"LogNet: Error: Failed to bind game port {self.port} (UDP): {e}")
            self.log("Fatal error: could not initialise network driver")
            self._cleanup()
            sys.exit(1)
        self._prepare_files()
        startup = env_f("FAKE_ASA_STARTUP_S", 8)
        crash_after = os.environ.get("FAKE_ASA_CRASH_AFTER")
        hang_after = os.environ.get("FAKE_ASA_HANG_AFTER")
        if crash_after:
            threading.Timer(float(crash_after), self.crash).start()
        if hang_after:
            def _hang():
                self.log("LogWorld: GameThread stall detected")   # last line before silence
                self.hung = True
            threading.Timer(float(hang_after), _hang).start()
        self.log(f"Loading map: /Game/Maps/{self.map} ({self.platform}, slots {self.slots})")
        for m in self.mods:
            self.log(f"LogModManager: Mod {m} is up to date (fake)")
        if self.exiting.wait(startup * 0.6):
            return
        self.log(f"Primal Game Data Took {startup * 0.4:.2f} seconds")
        if self.exiting.wait(startup * 0.4):
            return
        self.log(f"Server: \"{self.session}\" has successfully started!")
        self.log(f"Full Startup: {time.time() - self.t0:.2f} seconds")
        self.log(f"Number of cores {os.cpu_count() or 4}")
        if self.enable_rcon:
            threading.Thread(target=self.rcon_loop, daemon=True).start()
        time.sleep(0.1)
        self.log("Server has completed startup and is now advertising for join.")
        self.ready.set()
        threading.Thread(target=self.player_loop, daemon=True).start()
        while not self.exiting.wait(0.5):
            try:
                self.udp.settimeout(0)
                self.udp.recvfrom(2048)
            except (BlockingIOError, socket.timeout, OSError):
                pass


def _mask(s: str) -> str:
    masked = re.sub(r'(ServerPassword=)[^?"]*', r"\1********", s or "", flags=re.I)
    return re.sub(r'(ServerAdminPassword=)[^?\s"]*', r"\1********", masked, flags=re.I)


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # invalid PID vs. access denied
        try:
            return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) != 0
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().split(b") ", 1)[1][:1] != b"Z"
    except (OSError, IndexError):
        return True


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    srv = FakeServer(parse_args(argv))
    try:
        srv.run()
    except KeyboardInterrupt:
        srv._cleanup()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except sim_guard.ModeError:
        sys.exit(8)
