"""SettingsCatalog – the 'human settings' brain (SETTINGS agent, ARCHITECTURE.md §3/§6/§7).

Responsibilities
- load the bundled catalog (427 ASA settings), presets, maps and species data,
- validate/coerce user values (type, range, options, forbidden characters),
- compute effective values (catalog defaults ⊕ install.settings ⊕ server.overrides),
- preview changes (diff, restart hint, warnings, human effects),
- human effects: maturation/hatch/imprint per popular dino, mating cooldown, max wild level, rate hints –
  in plain units ("3 d 20 h 35 min"),
- presets (merge/replace, dry-run diff), settings history/undo,
- write both INIs of an install losslessly (`write_install_ini`), command-line per-map overrides,
- raw INI read/validate/write with history.

Everything user-facing is returned as `{"key": i18n key, "params": {...}, "text": English (or German) fallback}`.
Standard library only.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import ue_ini
from .ue_ini import IniDocument, IniValueError, format_value

_log = logging.getLogger(__name__)

GUS = "GameUserSettings.ini"
GAME = "Game.ini"
CMD = "cmdline"
FILES = {"gus": GUS, "game": GAME}
CANONICAL_SECTIONS = {"/script/shootergame.shootergamemode": "/Script/ShooterGame.ShooterGameMode"}
KNOWN_SECTIONS = {
    GUS: {"serversettings", "sessionsettings", "messageoftheday", "/script/engine.gamesession",
          "/script/shootergame.shootergameusersettings", "scalabilitygroups", "/script/engine.gameusersettings",
          "ragnarok", "multihome", "/script/shootergame.shootergamemode"},
    GAME: {"/script/shootergame.shootergamemode", "/script/engine.gamesession", "/script/shootergame.shootergamestate",
           "/script/shootergame.shootergamemode_gamemodecustom"},
}
SETTINGS_HISTORY_KEEP = 20
BASE_CUDDLE_S = 28800.0            # 8 h real time
DEFAULT_MATING_S = (64800, 172800)  # 18 h .. 48 h
MAP_DIFFICULTY = 4.0               # ASA default map difficulty (wiki: "default server difficulty level of 4")
STONE_STACK = 100
SP_MATURATION = 35.0               # bUseSingleplayerSettings hidden multipliers (ark.wiki.gg)
SP_CUDDLE = 0.17
SP_TAMING = 2.5
MAX_STRING = 4000
MAX_LINE = 20000
MAX_RAW_INI = 2 * 1024 * 1024

# ---------------------------------------------------------------------------------------------- i18n
# key -> (English, German). Placeholders use {name}. Every key is listed in i18n_keys_settings.txt.
MSG: dict[str, tuple[str, str]] = {
    # validation
    "settings.error.unknown": ("Unknown setting.", "Unbekannte Einstellung."),
    "settings.error.managed": ("This value is set elsewhere ({where}).", "Dieser Wert wird an anderer Stelle festgelegt ({where})."),
    "settings.error.type_bool": ("Must be on or off (true/false).", "Muss an oder aus sein (true/false)."),
    "settings.error.type_number": ("Must be a number.", "Muss eine Zahl sein."),
    "settings.error.type_int": ("Must be a whole number.", "Muss eine ganze Zahl sein."),
    "settings.error.type_text": ("Must be text.", "Muss Text sein."),
    "settings.error.type_list": ("Must be a list of lines.", "Muss eine Liste von Zeilen sein."),
    "settings.error.min": ("Must be at least {min}.", "Muss mindestens {min} sein."),
    "settings.error.max": ("Must be at most {max}.", "Darf höchstens {max} sein."),
    "settings.error.option": ("Must be one of: {options}.", "Muss einer dieser Werte sein: {options}."),
    "settings.error.newline": ("Line breaks are not allowed here.", "Zeilenumbrüche sind hier nicht erlaubt."),
    "settings.error.control": ("Contains invisible control characters.", "Enthält unsichtbare Steuerzeichen."),
    "settings.error.chars": ("These characters are not allowed: {chars}", "Diese Zeichen sind nicht erlaubt: {chars}"),
    "settings.error.too_long": ("Too long (max. {max} characters).", "Zu lang (max. {max} Zeichen)."),
    "settings.error.index": ("Unknown index {index} (allowed 0–{max}).", "Unbekannter Index {index} (erlaubt 0–{max})."),
    "settings.error.syntax": ("Line {line}: must look like {example}.", "Zeile {line}: muss so aussehen: {example}."),
    "settings.error.brackets": ("Line {line}: brackets or quotes are not balanced.", "Zeile {line}: Klammern oder Anführungszeichen sind nicht ausgeglichen."),
    "settings.error.not_per_map": ("This setting cannot differ per map (it is not a command-line option).", "Diese Einstellung kann nicht pro Karte abweichen (keine Startoption)."),
    "settings.error.invalid": ("Some values are invalid – please check the marked settings.", "Einige Werte sind ungültig – bitte die markierten Einstellungen prüfen."),
    "settings.error.ini_running": ("The INI files can't be changed while a server of this installation is running (ARK overwrites them on shutdown). Stop the server first.", "Die INI-Dateien können nicht geändert werden, solange ein Server dieser Installation läuft (ARK überschreibt sie beim Beenden). Bitte zuerst den Server stoppen."),
    "settings.error.ini_invalid": ("The INI text has errors and was not saved.", "Der INI-Text enthält Fehler und wurde nicht gespeichert."),
    "settings.error.ini_nul": ("The text contains NUL characters.", "Der Text enthält NUL-Zeichen."),
    "settings.error.ini_too_large": ("The INI text is too large.", "Der INI-Text ist zu groß."),
    "settings.error.unknown_file": ("Unknown INI file (use gus or game).", "Unbekannte INI-Datei (gus oder game)."),
    "settings.error.unknown_preset": ("Unknown preset.", "Unbekannte Vorlage."),
    "settings.error.no_history": ("Nothing to undo.", "Nichts zum Rückgängigmachen."),
    "settings.error.unknown_version": ("This saved version does not exist (any more).", "Diese gespeicherte Version gibt es nicht (mehr)."),
    "settings.error.server_not_found": ("Server not found.", "Server nicht gefunden."),
    "settings.error.install_not_found": ("Installation not found.", "Installation nicht gefunden."),
    "settings.error.save_failed": ("Saving failed: {reason}", "Speichern fehlgeschlagen: {reason}"),
    # warnings
    "settings.warn.ini_running": ("Saved. The INI files will be updated right before the next start (a server of this installation is running).", "Gespeichert. Die INI-Dateien werden direkt vor dem nächsten Start aktualisiert (ein Server dieser Installation läuft)."),
    "settings.warn.ini_forced": ("INI written while a server is running – ARK may overwrite GameUserSettings.ini when it shuts down.", "INI geschrieben, obwohl ein Server läuft – ARK kann die GameUserSettings.ini beim Beenden überschreiben."),
    "settings.warn.invalid_stored": ("Stored value for {setting} is invalid and was skipped: {reason}", "Gespeicherter Wert für {setting} ist ungültig und wurde übersprungen: {reason}"),
    "settings.warn.ini_read_failed": ("{file} could not be read ({reason}) – a fresh file was written.", "{file} konnte nicht gelesen werden ({reason}) – eine neue Datei wurde geschrieben."),
    "settings.warn.ini_write_failed": ("{file} could not be written: {reason}", "{file} konnte nicht geschrieben werden: {reason}"),
    "settings.warn.passwords_differ": ("The maps of this installation use different join passwords – each map gets its own password via the command line.", "Die Karten dieser Installation haben unterschiedliche Beitrittspasswörter – jede Karte bekommt ihr Passwort über die Startzeile."),
    "settings.warn.multiple_clusters": ("Servers of one installation belong to different clusters – transfer settings of {cluster} are used.", "Server einer Installation gehören zu verschiedenen Clustern – es gelten die Transfer-Einstellungen von {cluster}."),
    "settings.warn.cluster_managed": ("{setting} is controlled by the cluster “{cluster}” – change it in the cluster settings.", "{setting} wird vom Cluster „{cluster}“ gesteuert – bitte in den Cluster-Einstellungen ändern."),
    "settings.warn.expiration_clamped": ("{setting} was limited to 1 year – higher values make ARK delete uploaded data.", "{setting} wurde auf 1 Jahr begrenzt – höhere Werte lassen ARK hochgeladene Daten löschen."),
    "settings.warn.requires": ("“{setting}” only works when “{required}” is enabled.", "„{setting}“ wirkt nur, wenn „{required}“ aktiviert ist."),
    "settings.warn.not_in_asa": ("“{setting}” has no effect in ARK: Survival Ascended.", "„{setting}“ hat in ARK: Survival Ascended keine Wirkung."),
    "settings.warn.asa_unknown": ("“{setting}” is not confirmed to work in ASA.", "Für „{setting}“ ist nicht bestätigt, dass es in ASA wirkt."),
    "settings.warn.not_imprintable": ("{count} species grow up before the first cuddle and can't be imprinted: {names}", "{count} Arten sind erwachsen, bevor das erste Knuddeln kommt, und können nicht geprägt werden: {names}"),
    "settings.warn.partial_imprint": ("{count} species can't reach 100 % imprint: {names}", "{count} Arten erreichen keine 100 % Prägung: {names}"),
    "settings.warn.mating_flood": ("Almost no mating cooldown ({time}) – dinos can flood the server with eggs and babies.", "Fast keine Paarungs-Abklingzeit ({time}) – Dinos können den Server mit Eiern und Babys fluten."),
    "settings.warn.singleplayer": ("Single-player settings speed up maturation ×35 and shorten cuddles ×0.17 – many species become hard to imprint.", "Einzelspieler-Einstellungen beschleunigen das Aufwachsen ×35 und verkürzen das Knuddeln ×0,17 – viele Arten sind dann schwer prägbar."),
    "settings.warn.level_clamp": ("Tames above level {clamp} are deleted on server start – a perfect tame can reach about level {level}.", "Gezähmte Dinos über Level {clamp} werden beim Serverstart gelöscht – ein perfekter Tame erreicht etwa Level {level}."),
    "settings.warn.offset_ignored": ("The difficulty offset is ignored because “Override difficulty” is set.", "Der Schwierigkeits-Offset wird ignoriert, weil „Schwierigkeit überschreiben“ gesetzt ist."),
    "settings.warn.item_clamps": ("Item stat clamps permanently change existing items.", "Item-Wert-Begrenzungen verändern vorhandene Gegenstände dauerhaft."),
    "settings.warn.hardcore": ("Hardcore: players fall back to level 1 when they die.", "Hardcore: Spieler fallen beim Tod auf Level 1 zurück."),
    "settings.warn.ini_unknown_section": ("Line {line}: section [{section}] is not used by ARK – check the spelling.", "Zeile {line}: Abschnitt [{section}] wird von ARK nicht verwendet – Schreibweise prüfen."),
    "settings.warn.ini_no_equals": ("Line {line}: not a “Key=Value” line – ARK ignores it.", "Zeile {line}: keine „Schlüssel=Wert“-Zeile – ARK ignoriert sie."),
    "settings.warn.ini_outside_section": ("Line {line}: value outside of a [section] – ARK ignores it.", "Zeile {line}: Wert außerhalb eines [Abschnitts] – ARK ignoriert ihn."),
    "settings.warn.ini_wrong_section": ("Line {line}: {key} belongs in [{expected}] – here ARK ignores it.", "Zeile {line}: {key} gehört in [{expected}] – hier ignoriert ARK den Wert."),
    "settings.warn.ini_wrong_file": ("Line {line}: {key} belongs in {expected} – here ARK ignores it.", "Zeile {line}: {key} gehört in {expected} – hier ignoriert ARK den Wert."),
    "settings.warn.ini_bad_value": ("Line {line}: {key} – {reason}", "Zeile {line}: {key} – {reason}"),
    "settings.warn.ini_duplicate": ("Line {line}: {key} is set more than once – only the first value counts.", "Zeile {line}: {key} ist mehrfach gesetzt – nur der erste Wert zählt."),
    "settings.warn.ini_managed": ("Line {line}: {key} is managed by the manager and will be overwritten on the next start.", "Zeile {line}: {key} wird vom Manager verwaltet und beim nächsten Start überschrieben."),
    "settings.warn.imported": ("{count} values were taken over from the INI file.", "{count} Werte wurden aus der INI-Datei übernommen."),
    # effects / hints
    "fx.same_as_official": ("Same as official servers", "Wie auf offiziellen Servern"),
    "fx.hint.xp": ("Players and dinos level up {factor}× as fast as official", "Spieler und Dinos leveln {factor}× so schnell wie offiziell"),
    "fx.hint.taming": ("A 60-minute tame takes {time}", "Eine 60-Minuten-Zähmung dauert {time}"),
    "fx.hint.harvest": ("{factor}× resources per hit", "{factor}× Ressourcen pro Schlag"),
    "fx.hint.respawn": ("Trees and rocks grow back {factor}× as fast", "Bäume und Steine wachsen {factor}× so schnell nach"),
    "fx.hint.crops": ("Crops grow {factor}× as fast", "Pflanzen wachsen {factor}× so schnell"),
    "fx.hint.day": ("Days pass {factor}× as fast", "Tage vergehen {factor}× so schnell"),
    "fx.hint.stack": ("Stone stacks to {count}", "Steine stapeln bis {count}"),
    "fx.hint.autosave": ("World is saved every {time}", "Die Welt wird alle {time} gespeichert"),
    "fx.hint.maturation": ("{dino} grows up in {time} (official {official})", "{dino} ist in {time} erwachsen (offiziell {official})"),
    "fx.hint.hatch": ("{dino} egg hatches in {time} (official {official})", "{dino}-Ei schlüpft in {time} (offiziell {official})"),
    "fx.hint.mating": ("Mating cooldown {min} – {max} (official 18 h – 2 d)", "Paarungs-Abklingzeit {min} – {max} (offiziell 18 h – 2 T)"),
    "fx.hint.cuddle": ("Cuddle every {time} (official every 8 h)", "Knuddeln alle {time} (offiziell alle 8 h)"),
    "fx.hint.imprint": ("{dino}: {pct} % imprint per cuddle", "{dino}: {pct} % Prägung pro Knuddeln"),
    "fx.hint.difficulty": ("Wild dinos up to level {level}", "Wilde Dinos bis Level {level}"),
    "fx.hint.difficulty_ignored": ("Ignored – “Override difficulty” is set (max level {level})", "Wirkungslos – „Schwierigkeit überschreiben“ ist gesetzt (max. Level {level})"),
    "fx.hint.spoil": ("Food spoils {factor}× as slowly", "Essen verdirbt {factor}× so langsam"),
    "fx.hint.spoil_faster": ("Food spoils {factor}× as fast", "Essen verdirbt {factor}× so schnell"),
    "fx.hint.lay_egg": ("Dinos lay eggs {factor}× as often", "Dinos legen {factor}× so oft Eier"),
    "fx.hint.idle_kick": ("AFK players are kicked after {time}", "Inaktive Spieler werden nach {time} gekickt"),
    "fx.hint.no_limit": ("No limit", "Kein Limit"),
    "fx.hint.tame_limit": ("Max. {count} tames per tribe", "Max. {count} Tames pro Stamm"),
    "fx.hint.damage_numbers_on": ("Damage numbers pop up when you hit something 💥", "Beim Treffen erscheinen Schadenszahlen 💥"),
    "fx.hint.damage_numbers_off": ("No damage numbers", "Keine Schadenszahlen"),
    "fx.hint.pve": ("PvE: players can't hurt each other or destroy bases", "PvE: Spieler können sich nicht verletzen oder Basen zerstören"),
    "fx.hint.pvp": ("PvP: players can fight and raid each other", "PvP: Spieler können kämpfen und Basen angreifen"),
    "fx.hint.duration": ("{time}", "{time}"),
    "fx.hint.never": ("Never", "Nie"),
    "fx.hint.on": ("On", "An"),
    "fx.hint.off": ("Off", "Aus"),
    "fx.breeding.title": ("Breeding", "Zucht"),
    "fx.imprint.full": ("100 % imprint possible", "100 % Prägung möglich"),
    "fx.imprint.partial": ("max. {pct} % imprint", "max. {pct} % Prägung"),
    "fx.imprint.none": ("can't be imprinted (grows up before the first cuddle)", "nicht prägbar (erwachsen vor dem ersten Knuddeln)"),
    "fx.imprint.cuddles": ("{count} cuddles", "{count}× Knuddeln"),
    "fx.difficulty.text": ("Wild dinos up to level {level} (Wyvern-type creatures up to {level38}); perfectly tamed ≈ level {tamed}", "Wilde Dinos bis Level {level} (Wyvern-artige bis {level38}); perfekt gezähmt ≈ Level {tamed}"),
    "fx.taming.text": ("Taming is {factor}× as fast as official – a 60-minute tame takes {time}", "Zähmen ist {factor}× so schnell wie offiziell – eine 60-Minuten-Zähmung dauert {time}"),
    "fx.xp.text": ("Leveling is {factor}× as fast as official", "Leveln ist {factor}× so schnell wie offiziell"),
    "fx.harvest.text": ("{factor}× resources per hit", "{factor}× Ressourcen pro Schlag"),
    # presets
    "settings.preset.custom": ("Custom ({count} changes)", "Eigene Werte ({count} Änderungen)"),
    # history reasons
    "settings.history.user": ("Settings changed", "Einstellungen geändert"),
    "settings.history.preset": ("Preset “{preset}” applied", "Vorlage „{preset}“ angewendet"),
    "settings.history.raw_ini": ("{file} edited", "{file} bearbeitet"),
    "settings.history.import": ("Values taken over from the INI files", "Werte aus den INI-Dateien übernommen"),
    "settings.history.undo": ("Undo", "Rückgängig"),
    "settings.managed.install.admin_password": ("Server → Admin password", "Server → Admin-Passwort"),
    "settings.managed.server.server_password": ("Server → Join password", "Server → Beitrittspasswort"),
    "settings.managed.manager.rcon": ("managed automatically (RCON is always on)", "automatisch verwaltet (RCON ist immer an)"),
    "settings.managed.server.ports": ("Server → Ports", "Server → Ports"),
    "settings.managed.server.mods": ("Mods tab", "Reiter Mods"),
    "settings.managed.server.map": ("Server → Map", "Server → Karte"),
    "settings.managed.server.session_name": ("Server → Server name", "Server → Servername"),
    "settings.managed.server.player_slots": ("Server → Max. players", "Server → Max. Spieler"),
    "settings.managed.cluster": ("Cluster settings", "Cluster-Einstellungen"),
    "settings.managed.server.platforms": ("Server → Who can join", "Server → Wer darf beitreten"),
    "settings.managed.server.battleye": ("Server → BattlEye", "Server → BattlEye"),
    "settings.managed.manager.cmdline": ("managed automatically", "automatisch verwaltet"),
    "settings.managed.server.alt_save_dir": ("Server → Save folder", "Server → Speicherordner"),
}


def msg(key: str, lang: str = "en", /, **params) -> dict:
    """i18n message dict. `key`/`lang` are positional-only so params may themselves be called key/lang."""
    en, de = MSG.get(key, (key, key))
    tmpl = de if lang == "de" else en
    try:
        text = tmpl.format(**params)
    except (KeyError, IndexError, ValueError):
        text = tmpl
    return {"key": key, "params": params, "text": text}


class SettingsError(ValueError):
    """Raised by mutating helpers; carries {id: msg-dict}."""

    def __init__(self, errors: dict):
        super().__init__("; ".join(f"{k}: {v['text']}" for k, v in errors.items()))
        self.errors = errors


class _VErr(Exception):
    def __init__(self, key: str, **params):
        super().__init__(key)
        self.key = key
        self.params = params


# ---------------------------------------------------------------------------------------------- formatting
def fmt_duration(seconds: Optional[float], lang: str = "en") -> str:
    """Plain units: '45 s', '7 min 24 s', '2 h 13 min', '3 d 20 h 35 min' (German: 'T' for days)."""
    if seconds is None:
        return "–"
    s = max(0.0, float(seconds))
    d_unit = "T" if lang == "de" else "d"
    if s < 1:
        return "< 1 s"
    if s < 60:
        return f"{int(round(s))} s"
    if s < 600:
        m, sec = divmod(int(round(s)), 60)
        return f"{m} min {sec} s" if sec else f"{m} min"
    total_min = int(round(s / 60.0))
    d, rem = divmod(total_min, 1440)
    h, m = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d} {d_unit}")
    if h:
        parts.append(f"{h} h")
    if m and d < 10:
        parts.append(f"{m} min")
    return " ".join(parts) if parts else "0 min"


def fmt_factor(f: float, lang: str = "en") -> str:
    if f >= 100:
        s = str(int(round(f)))
    elif f >= 10:
        s = f"{f:.1f}".rstrip("0").rstrip(".")
    else:
        s = f"{f:.2f}".rstrip("0").rstrip(".")
    return s.replace(".", ",") if lang == "de" else s


def _num_txt(v, lang="en") -> str:
    s = format_value(v) if isinstance(v, float) else str(v)
    if isinstance(v, float) and s.endswith(".0"):
        s = s[:-2]
    return s.replace(".", ",") if lang == "de" else s


def _feq(a, b) -> bool:
    try:
        return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(a)), abs(float(b)))
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------------------------- catalog
class SettingsCatalog:
    def __init__(self, data_dir_bundle, data_dir_user=None):
        b = Path(data_dir_bundle)
        if not (b / "settings_catalog.json").exists() and (b / "data" / "settings_catalog.json").exists():
            b = b / "data"
        self.bundle = b
        self.user_dir = Path(data_dir_user) if data_dir_user else None
        self._lock = threading.RLock()
        self._install_locks: dict[str, threading.RLock] = {}
        self.is_running: Optional[Callable[[str], bool]] = None  # injectable for tests; default: services.manager
        self.entries: list[dict] = self._read("settings_catalog.json", [])
        if not self.entries:
            _log.error("settings catalog missing or empty in %s", b)
        self.by_id: dict[str, dict] = {e["id"]: e for e in self.entries}
        self._by_key: dict[str, list[str]] = {}
        for e in self.entries:
            self._by_key.setdefault(e["key"].lower(), []).append(e["id"])
            self._by_key.setdefault(e["key"].lstrip("-?").lower(), [])
            if e["id"] not in self._by_key[e["key"].lstrip("-?").lower()]:
                self._by_key[e["key"].lstrip("-?").lower()].append(e["id"])
        self._meta_src = self._read("catalog_meta.json", {}) or {}
        pr = self._read("presets.json", {}) or {}
        self.presets: list[dict] = pr.get("presets", []) if isinstance(pr, dict) else []
        self.maps_list: list[dict] = self._read("maps.json", []) or []
        dn = self._read("dinos.json", {}) or {}
        self.species: list[dict] = dn.get("species", []) if isinstance(dn, dict) else []
        self.popular: list[str] = dn.get("popular", []) if isinstance(dn, dict) else []
        self._species_by_id = {s["id"]: s for s in self.species}
        self._catalog_bytes = json.dumps(self.entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.etag = '"' + hashlib.sha1(self._catalog_bytes).hexdigest()[:20] + '"'

    def _read(self, name: str, default):
        p = self.bundle / name
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except (OSError, ValueError) as e:
            _log.error("cannot read %s: %s", p, e)
            return default

    # ------------------------------------------------------------------ lookup
    def get(self, sid: str) -> Optional[dict]:
        return self.by_id.get(sid)

    def resolve_id(self, key_or_id: str) -> Optional[str]:
        """Accept a full id ('File|Section|Key') or a unique bare key ('XPMultiplier', case-insensitive).
        Bare keys prefer INI entries over command-line switches."""
        if not isinstance(key_or_id, str):
            return None
        if key_or_id in self.by_id:
            return key_or_id
        if "|" in key_or_id:
            low = key_or_id.lower()
            for sid in self.by_id:
                if sid.lower() == low:
                    return sid
            return None
        ids = self._by_key.get(key_or_id.strip().lstrip("-?").lower(), [])
        if len(ids) > 1:
            ini = [i for i in ids if not i.startswith(CMD + "|")]
            ids = ini if len(ini) == 1 else ids
        return ids[0] if len(ids) == 1 else None

    def label(self, sid: str, lang: str = "en") -> str:
        e = self.by_id.get(sid)
        if not e:
            return sid
        return e.get("label_de" if lang == "de" else "label_en") or e["key"]

    # ------------------------------------------------------------------ metadata for /api/bootstrap
    def categories(self) -> list[dict]:
        cats = [dict(c) for c in self._meta_src.get("categories", [])]
        counts: dict[str, int] = {}
        basic: dict[str, int] = {}
        for e in self.entries:
            if e.get("managed"):
                continue
            cid = e.get("category_id") or e.get("category")
            counts[cid] = counts.get(cid, 0) + 1
            if e.get("basic"):
                basic[cid] = basic.get(cid, 0) + 1
        known = {c["id"] for c in cats}
        for cid in counts:
            if cid not in known:
                cats.append({"id": cid, "name_en": cid, "name_de": cid, "icon": "settings", "order": 99})
        for c in cats:
            c["count"] = counts.get(c["id"], 0)
            c["basic_count"] = basic.get(c["id"], 0)
        cats.sort(key=lambda c: c.get("order", 99))
        return cats

    def essentials(self) -> list[str]:
        ids = [e["id"] for e in self.entries if e.get("basic")]
        return sorted(ids, key=lambda i: -self.by_id[i].get("importance", 0))

    def meta(self) -> dict:
        visible = [e for e in self.entries if not e.get("managed")]
        return {"count": len(visible), "total": len(self.entries), "etag": self.etag,
                "essentials": self.essentials(), "categories": self.categories(),
                "popular_dinos": self.popular}

    def catalog_bytes(self) -> bytes:
        return self._catalog_bytes

    def maps(self) -> list[dict]:
        return copy.deepcopy(self.maps_list)

    def map(self, map_id: str) -> Optional[dict]:
        for m in self.maps_list:
            if m["id"] == map_id or (m.get("map_name") or "").lower() == str(map_id).lower():
                return copy.deepcopy(m)
        return None

    def presets_meta(self) -> list[dict]:
        out = []
        for p in self.presets:
            bc = p.get("breeding_check") or {}
            out.append({
                "id": p["id"], "name_en": p.get("name_en", p.get("label_en")), "name_de": p.get("name_de", p.get("label_de")),
                "description_en": p.get("description_en", p.get("desc_en")),
                "description_de": p.get("description_de", p.get("desc_de")),
                "notes_en": p.get("notes_en"), "notes_de": p.get("notes_de"),
                "icon": p.get("icon"), "badge": p.get("badge"), "base": p.get("base"),
                "recommended_mode": p.get("recommended_mode", "replace" if p.get("base") == "defaults" else "merge"),
                "legacy_id": p.get("legacy_id"),
                "values": {v.get("id") or k: v["value"] for k, v in p.get("values", {}).items()},
                "summary": {"cuddle_interval_min": bc.get("cuddle_interval_min"),
                            "species_not_imprintable": len(bc.get("species_not_imprintable") or [])},
            })
        return out

    def preset(self, pid: str) -> Optional[dict]:
        for p in self.presets:
            if p["id"] == pid or p.get("legacy_id") == pid:
                return p
        return None

    def preset_values(self, pid: str) -> dict:
        p = self.preset(pid)
        if not p:
            raise KeyError(pid)
        out = {}
        for k, v in p.get("values", {}).items():
            sid = v.get("id") or self.resolve_id(k)
            if sid:
                out[sid] = v["value"]
        return out

    def dinos(self) -> dict:
        return {"popular": list(self.popular), "species": copy.deepcopy(self.species)}

    # ------------------------------------------------------------------ validation
    def _hard_range(self, e: dict) -> tuple[Optional[float], Optional[float]]:
        lo = e.get("hard_min", e.get("min"))
        hi = e.get("hard_max", e.get("max"))
        return lo, hi

    def _check_text(self, e: dict, s: str, allow_brackets: bool = False) -> str:
        if not isinstance(s, str):
            raise _VErr("settings.error.type_text")
        if e.get("multiline_escape"):
            s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
        if "\n" in s or "\r" in s:
            raise _VErr("settings.error.newline")
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", s):
            raise _VErr("settings.error.control")
        bad = []
        if not allow_brackets:
            bad += [c for c in "[]" if c in s]
        if e.get("cmdline") or e.get("file") == CMD:
            bad += [c for c in '?"' if c in s]
        if bad:
            raise _VErr("settings.error.chars", chars=" ".join(dict.fromkeys(bad)))
        if len(s) > MAX_STRING:
            raise _VErr("settings.error.too_long", max=MAX_STRING)
        return s.strip()

    def _number(self, e: dict, v, integer: bool):
        if isinstance(v, bool):
            raise _VErr("settings.error.type_number")
        if isinstance(v, str):
            t = v.strip().replace(",", ".")
            try:
                v = float(t)
            except ValueError:
                raise _VErr("settings.error.type_int" if integer else "settings.error.type_number")
        if not isinstance(v, (int, float)):
            raise _VErr("settings.error.type_number")
        try:
            f = float(v)
        except OverflowError:
            raise _VErr("settings.error.type_number")
        if not math.isfinite(f):
            raise _VErr("settings.error.type_number")
        if integer:
            if f != int(f):
                raise _VErr("settings.error.type_int")
            out = int(f)
        else:
            out = f
        lo, hi = self._hard_range(e)
        if lo is not None and out < lo - 1e-12:
            raise _VErr("settings.error.min", min=lo)
        if hi is not None and out > hi + 1e-12:
            raise _VErr("settings.error.max", max=hi)
        return out

    @staticmethod
    def _balanced(s: str) -> bool:
        depth = 0
        inq = False
        for ch in s:
            if ch == '"':
                inq = not inq
            elif not inq:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth < 0:
                        return False
        return depth == 0 and not inq

    def coerce(self, e: dict, v):
        """Validate and normalise one value for entry e. None = unset. Raises _VErr."""
        if v is None:
            return None
        t = e.get("type")
        if e.get("repeatable") or t == "structured":
            return self._coerce_lines(e, v)
        if t == "bool":
            if isinstance(v, bool):
                return v
            if isinstance(v, (int, float)) and v in (0, 1):
                return bool(v)
            if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0"):
                return v.strip().lower() in ("true", "1")
            raise _VErr("settings.error.type_bool")
        if t == "int":
            return self._number(e, v, True)
        if t == "float":
            return self._number(e, v, False)
        if t == "string":
            s = self._check_text(e, v)
            return s if s != "" else None
        if t == "enum":
            opts = e.get("options") or []
            for o in opts:
                if isinstance(v, str) and o.lower() == v.strip().lower():
                    return o
            raise _VErr("settings.error.option", options=", ".join(map(str, opts)))
        if t == "multi":
            opts = e.get("options") or []
            parts = v if isinstance(v, list) else str(v).split("+")
            out = []
            for p in parts:
                m = next((o for o in opts if o.lower() == str(p).strip().lower()), None)
                if m is None:
                    raise _VErr("settings.error.option", options=", ".join(opts))
                if m not in out:
                    out.append(m)
            return "+".join(out) if out else None
        if t == "array":
            return self._coerce_array(e, v)
        raise _VErr("settings.error.type_text")

    def _coerce_array(self, e: dict, v):
        idx = e.get("indices") or []
        n = len(idx)
        if isinstance(v, list):
            items = {str(i): x for i, x in enumerate(v)}
        elif isinstance(v, dict):
            items = {str(k): x for k, x in v.items()}
        else:
            raise _VErr("settings.error.type_list")
        out = {}
        integer = (e.get("element_type") == "int")
        for k, x in items.items():
            if x is None or x == "":
                continue
            try:
                i = int(str(k).strip())
            except ValueError:
                raise _VErr("settings.error.index", index=k, max=n - 1)
            if not 0 <= i < n:
                raise _VErr("settings.error.index", index=i, max=n - 1)
            out[str(i)] = self._number(e, x, integer)
        if not out:
            return None
        return {k: out[k] for k in sorted(out, key=int)}

    def _coerce_lines(self, e: dict, v):
        if isinstance(v, str):
            lines = v.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        elif isinstance(v, (list, tuple)):
            lines = list(v)
        else:
            raise _VErr("settings.error.type_list")
        key = e["key"]
        syntax = e.get("syntax") or ""
        paren = syntax.startswith(f"{key}=(")
        integer = e.get("type") == "int" or (not paren and "=<int>" in syntax)
        out = []
        for n, ln in enumerate(lines, 1):
            if ln is None:
                continue
            if isinstance(ln, (int, float)) and not isinstance(ln, bool) and integer:
                ln = str(int(ln)) if float(ln) == int(ln) else str(ln)
            if not isinstance(ln, str):
                raise _VErr("settings.error.type_list")
            s = ln.strip()
            if not s:
                continue
            # tolerate users pasting the whole INI line "Key=(...)"
            if s.lower().startswith(key.lower() + "="):
                s = s[len(key) + 1:].strip()
            if "\n" in s or "\r" in s:
                raise _VErr("settings.error.newline")
            if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", s):
                raise _VErr("settings.error.control")
            if len(s) > MAX_LINE:
                raise _VErr("settings.error.too_long", max=MAX_LINE)
            if paren:
                if not (s.startswith("(") and s.endswith(")")):
                    raise _VErr("settings.error.syntax", line=n, example=(e.get("example") or syntax)[:160])
                if not self._balanced(s):
                    raise _VErr("settings.error.brackets", line=n)
            elif integer:
                try:
                    s = str(int(float(s)))
                except ValueError:
                    raise _VErr("settings.error.syntax", line=n, example=f"{key}=<int>")
            else:
                if any(c in s for c in "[]"):
                    raise _VErr("settings.error.chars", chars="[ ]")
            out.append(s)
        return out or None

    def validate_values(self, values: dict, overrides: bool = False, lang: str = "en") -> dict:
        """-> {id_or_given_key: msg-dict}. Empty dict = all valid. Unknown ids are errors."""
        errs: dict[str, dict] = {}
        if not isinstance(values, dict):
            return {"_": msg("settings.error.type_list", lang)}
        for k, v in values.items():
            sid = self.resolve_id(k)
            e = self.by_id.get(sid) if sid else None
            if not e:
                errs[str(k)] = msg("settings.error.unknown", lang)
                continue
            if e.get("managed"):
                where = msg("settings.managed." + e["managed"], lang)["text"]
                errs[sid] = msg("settings.error.managed", lang, where=where)
                continue
            if overrides and not self.override_capable(e):
                errs[sid] = msg("settings.error.not_per_map", lang)
                continue
            try:
                self.coerce(e, v)
            except _VErr as ex:
                errs[sid] = msg(ex.key, lang, **ex.params)
        return errs

    def normalize(self, values: dict) -> tuple[dict, dict]:
        """Coerce a sparse {key_or_id: value} dict -> ({id: value}, errors). None values are kept (= reset)."""
        out, errs = {}, {}
        for k, v in (values or {}).items():
            sid = self.resolve_id(k)
            e = self.by_id.get(sid) if sid else None
            if not e:
                errs[str(k)] = msg("settings.error.unknown")
                continue
            if e.get("managed"):
                errs[sid] = msg("settings.error.managed", where=msg("settings.managed." + e["managed"])["text"])
                continue
            try:
                out[sid] = self.coerce(e, v)
            except _VErr as ex:
                errs[sid] = msg(ex.key, **ex.params)
        return out, errs

    @staticmethod
    def override_capable(e: dict) -> bool:
        if e.get("managed") or e.get("cluster_transfer"):
            return False
        if e["file"] == CMD:
            return e.get("section") == "-switch"
        return e["file"] == GUS and e.get("section") == "ServerSettings" and bool(e.get("cmdline"))

    def is_default(self, e: dict, v) -> bool:
        if v is None:
            return True
        d = e.get("default")
        t = e.get("type")
        if e.get("repeatable") or t == "structured":
            return not v
        if t == "array":
            idx = e.get("indices") or []
            for k, x in (v or {}).items():
                i = int(k)
                dv = idx[i].get("default") if i < len(idx) else None
                if dv is None or not _feq(dv, x):
                    return False
            return True
        if d is None:
            return False
        if t in ("float", "int"):
            return _feq(d, v)
        if t == "bool":
            return bool(d) == bool(v)
        return str(d) == str(v)

    def defaults(self) -> dict:
        return {e["id"]: copy.deepcopy(e.get("default")) for e in self.entries
                if not e.get("managed") and e.get("type") not in ("array", "structured") and not e.get("repeatable")}

    def sparse(self, values: dict) -> dict:
        """Drop None and default values (storage format of install.settings / server.overrides)."""
        out = {}
        for sid, v in values.items():
            e = self.by_id.get(sid)
            if e and v is not None and not self.is_default(e, v):
                out[sid] = v
        return out

    # ------------------------------------------------------------------ effective values
    def clean_settings(self, settings: dict) -> tuple[dict, list[dict]]:
        """Validate stored values; invalid ones are dropped with a warning (never crash a start)."""
        out, warns = {}, []
        for k, v in (settings or {}).items():
            sid = self.resolve_id(k)
            e = self.by_id.get(sid) if sid else None
            if not e or e.get("managed"):
                continue
            try:
                cv = self.coerce(e, v)
            except _VErr as ex:
                warns.append(msg("settings.warn.invalid_stored", setting=e["key"], reason=msg(ex.key, **ex.params)["text"]))
                continue
            if cv is not None:
                out[sid] = cv
        return out, warns

    def effective(self, install: dict, server: Optional[dict] = None) -> dict:
        """All non-managed ids -> value (defaults ⊕ install.settings ⊕ server.overrides)."""
        vals = {e["id"]: copy.deepcopy(e.get("default")) for e in self.entries if not e.get("managed")}
        for e in self.entries:
            if e.get("type") == "array" or e.get("repeatable") or e.get("type") == "structured":
                vals[e["id"]] = None
        ins, _ = self.clean_settings((install or {}).get("settings") or {})
        vals.update(ins)
        if server:
            ov, _ = self.clean_settings(server.get("overrides") or {})
            for sid, v in ov.items():
                if self.override_capable(self.by_id[sid]):
                    vals[sid] = v
        return vals

    def sources(self, install: dict, server: Optional[dict] = None) -> dict:
        src = {}
        ins, _ = self.clean_settings((install or {}).get("settings") or {})
        for sid in ins:
            src[sid] = "install"
        if server:
            ov, _ = self.clean_settings(server.get("overrides") or {})
            for sid in ov:
                if self.override_capable(self.by_id[sid]):
                    src[sid] = "server"
        return src

    # ------------------------------------------------------------------ change application
    def apply_changes(self, install: dict, server: Optional[dict], values: Optional[dict] = None,
                      reset: Optional[Iterable] = None, overrides: Optional[dict] = None,
                      reset_overrides: Optional[Iterable] = None, replace: bool = False) -> tuple[dict, dict, dict]:
        """-> (new_install_settings, new_server_overrides, errors). Pure function (inputs not modified)."""
        errors: dict[str, dict] = {}
        cur, _ = self.clean_settings((install or {}).get("settings") or {})
        cur_ov, _ = self.clean_settings((server or {}).get("overrides") or {})
        new = {} if replace else dict(cur)
        new_ov = dict(cur_ov)
        vals, errs = self.normalize(values or {})
        errors.update(errs)
        for sid, v in vals.items():
            if v is None:
                new.pop(sid, None)
            else:
                new[sid] = v
        for k in reset or []:
            sid = self.resolve_id(k)
            if sid:
                new.pop(sid, None)
            else:
                errors[str(k)] = msg("settings.error.unknown")
        ovs, errs = self.normalize(overrides or {})
        errors.update(errs)
        for sid, v in ovs.items():
            if not self.override_capable(self.by_id[sid]):
                errors[sid] = msg("settings.error.not_per_map")
                continue
            if v is None:
                new_ov.pop(sid, None)
            else:
                new_ov[sid] = v
        for k in reset_overrides or []:
            sid = self.resolve_id(k)
            if sid:
                new_ov.pop(sid, None)
        return self.sparse(new), {k: v for k, v in new_ov.items() if v is not None}, errors

    def diff(self, install: dict, server: Optional[dict], new_settings: dict, new_overrides: Optional[dict],
             lang: str = "en") -> list[dict]:
        old_eff = self.effective(install, server)
        old_install = self.effective(install, None)
        ins2 = dict(install or {}, settings=new_settings)
        srv2 = dict(server or {}, overrides=new_overrides if new_overrides is not None else (server or {}).get("overrides", {}))
        new_eff = self.effective(ins2, srv2 if server else None)
        new_install = self.effective(ins2, None)
        old_hints = self.hints(old_eff, lang)
        new_hints = self.hints(new_eff, lang)
        changes = []
        for e in self.entries:
            sid = e["id"]
            if e.get("managed"):
                continue
            a, b = old_eff.get(sid), new_eff.get(sid)
            ai, bi = old_install.get(sid), new_install.get(sid)
            if self._same_value(e, a, b) and self._same_value(e, ai, bi):
                continue
            ov_old = sid in ((server or {}).get("overrides") or {})
            ov_new = sid in (srv2.get("overrides") or {}) if server else False
            changes.append({
                "id": sid, "key": e["key"], "file": e["file"], "section": e["section"],
                "label_key": "setting." + e["key"], "label_en": e.get("label_en"), "label_de": e.get("label_de"),
                "category_id": e.get("category_id"),
                "old": a, "new": b, "default": e.get("default"),
                "scope": "server" if (ov_old or ov_new) else "install",
                "install_old": ai, "install_new": bi,
                "is_default": self.is_default(e, b),
                "hint_old": old_hints.get(sid), "hint_new": new_hints.get(sid),
                "asa_status": e.get("asa_status"),
            })
        return changes

    def _same_value(self, e: dict, a, b) -> bool:
        if a is None and b is None:
            return True
        if e.get("type") in ("float", "int") and a is not None and b is not None:
            return _feq(a, b)
        if e.get("type") == "array":
            return self.is_default(e, a) and self.is_default(e, b) if (a is None or b is None) else a == b
        return a == b

    # ------------------------------------------------------------------ preview
    def preview(self, install: dict, server: Optional[dict], values: Optional[dict] = None,
                reset: Optional[Iterable] = None, overrides: Optional[dict] = None,
                reset_overrides: Optional[Iterable] = None, replace: bool = False,
                running: bool = False, cluster: Optional[dict] = None, lang: str = "en") -> dict:
        new_s, new_ov, errors = self.apply_changes(install, server, values, reset, overrides, reset_overrides, replace)
        changes = self.diff(install, server, new_s, new_ov, lang)
        eff = self.effective(dict(install or {}, settings=new_s), dict(server or {}, overrides=new_ov) if server else None)
        fx = self.effects(eff, lang=lang)
        warnings = list(fx.get("warnings", []))
        changed_ids = {c["id"] for c in changes}
        warnings += self.dependency_warnings(eff, changed_ids, lang)
        if cluster:
            for sid in changed_ids:
                e = self.by_id[sid]
                if e.get("cluster_transfer"):
                    warnings.append(msg("settings.warn.cluster_managed", lang, setting=self.label(sid, lang),
                                        cluster=cluster.get("name", "")))
        return {
            "changes": changes,
            "errors": {k: v["text"] for k, v in errors.items()},
            "error_details": errors,
            "effects": fx,
            "warnings": warnings,
            "restart_required": bool(changes) and bool(running),
            "applies": "restart" if running else "next_start",
            "settings": new_s, "overrides": new_ov,
        }

    def dependency_warnings(self, eff: dict, changed_ids: Iterable[str], lang: str = "en") -> list[dict]:
        out = []
        for sid in changed_ids:
            e = self.by_id.get(sid)
            if not e:
                continue
            v = eff.get(sid)
            active = v is not None and not self.is_default(e, v)
            if not active:
                continue
            for req in e.get("requires") or []:
                rv = eff.get(req["id"])
                if rv != req["value"]:
                    out.append(msg("settings.warn.requires", lang, setting=self.label(sid, lang),
                                   required=self.label(req["id"], lang)))
            st = e.get("asa_status")
            if st in ("ase_only", "obsolete"):
                out.append(msg("settings.warn.not_in_asa", lang, setting=self.label(sid, lang)))
            elif st == "unknown":
                out.append(msg("settings.warn.asa_unknown", lang, setting=self.label(sid, lang)))
        return out

    # ------------------------------------------------------------------ effects
    def _v(self, eff: dict, key: str, default=None):
        sid = self.resolve_id(key)
        v = eff.get(sid) if sid else None
        if v is None and sid:
            v = self.by_id[sid].get("default")
        return default if v is None else v

    def full_values(self, values: Optional[dict]) -> dict:
        """defaults ⊕ given values (ids or bare keys). Invalid values are ignored."""
        eff = {e["id"]: e.get("default") for e in self.entries if not e.get("managed")}
        for k, v in (values or {}).items():
            sid = self.resolve_id(k)
            e = self.by_id.get(sid) if sid else None
            if not e or e.get("managed"):
                continue
            try:
                cv = self.coerce(e, v)
            except _VErr:
                continue
            eff[sid] = cv if cv is not None else e.get("default")
        return eff

    def breeding(self, eff: dict) -> dict:
        msp = max(float(self._v(eff, "BabyMatureSpeedMultiplier", 1.0)), 1e-4)
        cim = max(float(self._v(eff, "BabyCuddleIntervalMultiplier", 1.0)), 1e-4)
        iam = max(float(self._v(eff, "BabyImprintAmountMultiplier", 1.0)), 1e-4)
        ehm = max(float(self._v(eff, "EggHatchSpeedMultiplier", 1.0)), 1e-4)
        mim = max(float(self._v(eff, "MatingIntervalMultiplier", 1.0)), 0.0)
        sp = bool(self._v(eff, "bUseSingleplayerSettings", False))
        if sp:
            msp *= SP_MATURATION
            cim *= SP_CUDDLE
        interval = BASE_CUDDLE_S * cim
        rows, none, partial = [], [], []
        for s in self.species:
            tr = s["maturation_s"] / msp
            n = tr / interval
            if n <= 1:
                per, avail, mx, need, state = 0.0, 0, 0.0, None, "none"
            else:
                per = min(1.0, iam / max(n - 0.25, 1e-9))
                avail = max(1, math.ceil(n - 0.25 - 1e-9))
                mx = min(1.0, per * avail)
                need = min(avail, math.ceil(1.0 / per - 1e-9)) if per > 0 else None
                state = "full" if mx >= 0.995 else "partial"
            if state == "none":
                none.append(s["name_en"])
            elif state == "partial":
                partial.append(s["name_en"])
            mi = s.get("mating_interval_s")
            rows.append({
                "id": s["id"], "name_en": s["name_en"], "name_de": s["name_de"], "kind": s["kind"],
                "popular": s.get("popular"),
                "incubation_s": round(s["incubation_s"] / ehm, 1),
                "maturation_s": round(tr, 1),
                "official_maturation_s": s["maturation_s"], "official_incubation_s": s["incubation_s"],
                "mating_cooldown_s": [round(mi[0] * mim, 1), round(mi[1] * mim, 1)] if mi else None,
                "cuddles_available": avail, "cuddles_needed": need,
                "imprint_per_cuddle_pct": round(per * 100, 1), "max_imprint_pct": round(mx * 100, 1),
                "imprint": state,
            })
        return {
            "cuddle_interval_s": round(interval, 1),
            "mating_cooldown_s": [round(DEFAULT_MATING_S[0] * mim, 1), round(DEFAULT_MATING_S[1] * mim, 1)],
            "singleplayer": sp,
            "species": rows,
            "not_imprintable": none,
            "partially_imprintable": partial,
            "species_checked": len(rows),
        }

    def difficulty(self, eff: dict) -> dict:
        ov = float(self._v(eff, "OverrideOfficialDifficulty", 0.0))
        off = float(self._v(eff, "DifficultyOffset", 1.0))
        if ov > 0:
            d, src = ov, "override"
        else:
            d, src = off * (MAP_DIFFICULTY - 0.5) + 0.5, "offset"
        lvl = int(round(30 * d))
        return {"value": round(d, 3), "source": src, "max_wild_level": lvl, "max_wild_level_38": int(round(38 * d)),
                "max_tamed_level": lvl + lvl // 2}

    def _species_row(self, br: dict, sid: str) -> Optional[dict]:
        for r in br["species"]:
            if r["id"] == sid:
                return r
        return None

    def effects(self, values: Optional[dict] = None, lang: str = "en") -> dict:
        """Human effects for a (sparse or full) value dict. Missing ids fall back to catalog defaults."""
        eff = self.full_values(values)
        br = self.breeding(eff)
        diff = self.difficulty(eff)
        L = lambda r: r["name_de"] if lang == "de" else r["name_en"]  # noqa: E731
        popular = []
        order = {p: i for i, p in enumerate(self.popular)}
        for r in sorted((r for r in br["species"] if r["id"] in order), key=lambda r: order[r["id"]]):
            if r["imprint"] == "full":
                imp = msg("fx.imprint.full", lang)
            elif r["imprint"] == "partial":
                imp = msg("fx.imprint.partial", lang, pct=_num_txt(r["max_imprint_pct"], lang))
            else:
                imp = msg("fx.imprint.none", lang)
            mc = r["mating_cooldown_s"]
            popular.append(dict(r, name=L(r),
                                maturation_text=fmt_duration(r["maturation_s"], lang),
                                incubation_text=fmt_duration(r["incubation_s"], lang),
                                mating_cooldown_text=(f"{fmt_duration(mc[0], lang)} – {fmt_duration(mc[1], lang)}" if mc else None),
                                imprint_text=imp))
        tsm = float(self._v(eff, "TamingSpeedMultiplier", 1.0)) * (SP_TAMING if br["singleplayer"] else 1.0)
        xp = float(self._v(eff, "XPMultiplier", 1.0))
        hv = float(self._v(eff, "HarvestAmountMultiplier", 1.0))
        mc = br["mating_cooldown_s"]
        warnings = []
        names = lambda lst: ", ".join(lst[:8]) + (" …" if len(lst) > 8 else "")  # noqa: E731
        if br["not_imprintable"]:
            warnings.append(msg("settings.warn.not_imprintable", lang, count=len(br["not_imprintable"]),
                                names=names(br["not_imprintable"])))
        if br["partially_imprintable"]:
            warnings.append(msg("settings.warn.partial_imprint", lang, count=len(br["partially_imprintable"]),
                                names=names(br["partially_imprintable"])))
        if mc[1] < 60:
            warnings.append(msg("settings.warn.mating_flood", lang, time=fmt_duration(mc[1], lang)))
        if br["singleplayer"]:
            warnings.append(msg("settings.warn.singleplayer", lang))
        clamp = int(self._v(eff, "DestroyTamesOverLevelClamp", 0) or 0)
        if 0 < clamp < diff["max_tamed_level"]:
            warnings.append(msg("settings.warn.level_clamp", lang, clamp=clamp, level=diff["max_tamed_level"]))
        if diff["source"] == "override" and not _feq(self._v(eff, "DifficultyOffset", 1.0), 1.0):
            warnings.append(msg("settings.warn.offset_ignored", lang))
        if self._v(eff, "ServerHardcore", False):
            warnings.append(msg("settings.warn.hardcore", lang))
        isc = self.resolve_id("ItemStatClamps")
        if isc and eff.get(isc):
            warnings.append(msg("settings.warn.item_clamps", lang))
        tame_time = 3600.0 / max(tsm, 1e-6)
        return {
            "breeding": {
                "cuddle_interval_s": br["cuddle_interval_s"],
                "cuddle_interval_text": fmt_duration(br["cuddle_interval_s"], lang),
                "mating_cooldown_s": mc,
                "mating_cooldown_text": f"{fmt_duration(mc[0], lang)} – {fmt_duration(mc[1], lang)}",
                "singleplayer": br["singleplayer"],
                "dinos": popular,
                "not_imprintable": br["not_imprintable"],
                "partially_imprintable": br["partially_imprintable"],
                "species_checked": br["species_checked"],
            },
            "difficulty": dict(diff, text=msg("fx.difficulty.text", lang, level=diff["max_wild_level"],
                                              level38=diff["max_wild_level_38"], tamed=diff["max_tamed_level"])),
            "taming": {"factor": round(tsm, 4), "sixty_min_tame_s": round(tame_time, 1),
                       "text": msg("fx.taming.text", lang, factor=fmt_factor(tsm, lang), time=fmt_duration(tame_time, lang))},
            "xp": {"factor": xp, "text": msg("fx.xp.text", lang, factor=fmt_factor(xp, lang))},
            "harvest": {"factor": hv, "text": msg("fx.harvest.text", lang, factor=fmt_factor(hv, lang))},
            "hints": self.hints(eff, lang, br=br, diff=diff),
            "warnings": warnings,
        }

    def hints(self, eff: dict, lang: str = "en", br: Optional[dict] = None, diff: Optional[dict] = None) -> dict:
        """Per-setting 'In game:' chips: {id: msg-dict (+ same_as_official)}."""
        br = br or self.breeding(eff)
        diff = diff or self.difficulty(eff)
        out: dict[str, dict] = {}

        def put(key: str, mkey: str, **params):
            sid = self.resolve_id(key)
            if not sid:
                return
            e = self.by_id[sid]
            v = eff.get(sid)
            same = self.is_default(e, v)
            m = msg("fx.same_as_official", lang) if same and mkey not in ("fx.hint.damage_numbers_on", "fx.hint.damage_numbers_off", "fx.hint.pve", "fx.hint.pvp", "fx.hint.difficulty") else msg(mkey, lang, **params)
            m["same_as_official"] = same
            out[sid] = m

        f = lambda k, d=1.0: float(self._v(eff, k, d))  # noqa: E731
        put("XPMultiplier", "fx.hint.xp", factor=fmt_factor(f("XPMultiplier"), lang))
        tsm = f("TamingSpeedMultiplier") * (SP_TAMING if br["singleplayer"] else 1.0)
        put("TamingSpeedMultiplier", "fx.hint.taming", time=fmt_duration(3600 / max(tsm, 1e-6), lang))
        put("HarvestAmountMultiplier", "fx.hint.harvest", factor=fmt_factor(f("HarvestAmountMultiplier"), lang))
        put("ResourcesRespawnPeriodMultiplier", "fx.hint.respawn",
            factor=fmt_factor(1 / max(f("ResourcesRespawnPeriodMultiplier"), 1e-6), lang))
        put("CropGrowthSpeedMultiplier", "fx.hint.crops", factor=fmt_factor(f("CropGrowthSpeedMultiplier"), lang))
        put("DayCycleSpeedScale", "fx.hint.day", factor=fmt_factor(f("DayCycleSpeedScale"), lang))
        put("ItemStackSizeMultiplier", "fx.hint.stack", count=int(STONE_STACK * max(f("ItemStackSizeMultiplier"), 1.0)))
        put("AutoSavePeriodMinutes", "fx.hint.autosave", time=fmt_duration(f("AutoSavePeriodMinutes", 15.0) * 60, lang))
        rex = self._species_row(br, "rex")
        if rex:
            put("BabyMatureSpeedMultiplier", "fx.hint.maturation", dino="Rex",
                time=fmt_duration(rex["maturation_s"], lang), official=fmt_duration(rex["official_maturation_s"], lang))
            put("EggHatchSpeedMultiplier", "fx.hint.hatch", dino="Rex",
                time=fmt_duration(rex["incubation_s"], lang), official=fmt_duration(rex["official_incubation_s"], lang))
            put("BabyImprintAmountMultiplier", "fx.hint.imprint", dino="Rex",
                pct=_num_txt(rex["imprint_per_cuddle_pct"], lang))
        mc = br["mating_cooldown_s"]
        put("MatingIntervalMultiplier", "fx.hint.mating", min=fmt_duration(mc[0], lang), max=fmt_duration(mc[1], lang))
        put("BabyCuddleIntervalMultiplier", "fx.hint.cuddle", time=fmt_duration(br["cuddle_interval_s"], lang))
        lvl = diff["max_wild_level"]
        put("OverrideOfficialDifficulty", "fx.hint.difficulty", level=lvl)
        if diff["source"] == "override":
            put("DifficultyOffset", "fx.hint.difficulty_ignored", level=lvl)
            sid = self.resolve_id("DifficultyOffset")
            if sid in out:
                out[sid] = dict(msg("fx.hint.difficulty_ignored", lang, level=lvl), same_as_official=False)
        else:
            put("DifficultyOffset", "fx.hint.difficulty", level=lvl)
        sp = f("GlobalSpoilingTimeMultiplier")
        if sp >= 1:
            put("GlobalSpoilingTimeMultiplier", "fx.hint.spoil", factor=fmt_factor(sp, lang))
        else:
            put("GlobalSpoilingTimeMultiplier", "fx.hint.spoil_faster", factor=fmt_factor(1 / max(sp, 1e-6), lang))
        put("LayEggIntervalMultiplier", "fx.hint.lay_egg", factor=fmt_factor(1 / max(f("LayEggIntervalMultiplier"), 1e-6), lang))
        put("KickIdlePlayersPeriod", "fx.hint.idle_kick", time=fmt_duration(f("KickIdlePlayersPeriod", 3600.0), lang))
        mp = int(f("MaxPersonalTamedDinos", 0.0))
        if mp <= 0:
            put("MaxPersonalTamedDinos", "fx.hint.no_limit")
        else:
            put("MaxPersonalTamedDinos", "fx.hint.tame_limit", count=mp)
        dmg = bool(self._v(eff, "ShowFloatingDamageText", False))
        put("ShowFloatingDamageText", "fx.hint.damage_numbers_on" if dmg else "fx.hint.damage_numbers_off")
        put("serverPVE", "fx.hint.pve" if self._v(eff, "serverPVE", False) else "fx.hint.pvp")
        for k in ("TributeDinoExpirationSeconds", "TributeItemExpirationSeconds", "TributeCharacterExpirationSeconds"):
            v = f(k, 0.0)
            if v <= 0:
                put(k, "fx.hint.never")
            else:
                put(k, "fx.hint.duration", time=fmt_duration(v, lang))
        return out

    # ------------------------------------------------------------------ presets
    def preset_changes(self, pid: str, mode: Optional[str] = None) -> tuple[dict, bool]:
        """-> (values to apply as {id: value}, replace flag)."""
        p = self.preset(pid)
        if not p:
            raise KeyError(pid)
        mode = mode or p.get("recommended_mode") or ("replace" if p.get("base") == "defaults" else "merge")
        return self.preset_values(p["id"]), mode == "replace"

    def detect_preset(self, settings: dict) -> dict:
        """Which preset matches the stored install settings exactly? -> {id|None, changes}"""
        cur = self.sparse(self.clean_settings(settings or {})[0])
        for p in self.presets:
            if p.get("base") != "defaults":
                continue
            pv = self.sparse(self.normalize(self.preset_values(p["id"]))[0])
            if set(pv) == set(cur) and all(self._same_value(self.by_id[k], pv[k], cur[k]) for k in pv):
                return {"id": p["id"], "changes": len(cur)}
        return {"id": None, "changes": len(cur)}

    # ------------------------------------------------------------------ settings history (undo)
    def _state(self, *parts) -> Optional[Path]:
        if not self.user_dir:
            return None
        return self.user_dir.joinpath("state", *parts)

    def _hist_path(self, install_id: str) -> Optional[Path]:
        return self._state("settings_history", f"{_safe(install_id)}.json")

    def history_load(self, install_id: str) -> list[dict]:
        p = self._hist_path(install_id)
        if not p or not p.exists():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data.get("entries", []) if isinstance(data, dict) else []
        except (OSError, ValueError):
            _log.warning("settings history for %s unreadable – starting fresh", install_id)
            return []

    def _history_save(self, install_id: str, entries: list[dict]) -> None:
        p = self._hist_path(install_id)
        if not p:
            return
        from .util import atomic_write_json
        atomic_write_json(p, {"version": 1, "entries": entries[-SETTINGS_HISTORY_KEEP:]})

    def history_push(self, install: dict, servers: list[dict], reason: str = "user", params: Optional[dict] = None) -> float:
        """Snapshot the CURRENT state before a change (install.settings + overrides of its servers)."""
        iid = install["id"]
        with self._lock:
            entries = self.history_load(iid)
            entries.append({
                "ts": time.time(), "reason": reason, "params": params or {},
                "settings": copy.deepcopy(install.get("settings") or {}),
                "overrides": {s["id"]: copy.deepcopy(s.get("overrides") or {})
                              for s in servers if s.get("install_id") == iid},
            })
            self._history_save(iid, entries)
            return entries[-1]["ts"]

    def history_list(self, install_id: str, lang: str = "en") -> list[dict]:
        entries = self.history_load(install_id)
        out = []
        for i, e in enumerate(entries):
            out.append({"index": i, "ts": e.get("ts"), "reason": e.get("reason"),
                        "label": msg("settings.history." + str(e.get("reason", "user")), lang, **(e.get("params") or {})),
                        "count": len(e.get("settings") or {}),
                        "overrides": sum(len(v) for v in (e.get("overrides") or {}).values())})
        out.reverse()
        return out

    def history_pop(self, install_id: str, index: Optional[int] = None, *, expected=None) -> Optional[dict]:
        """Remove and return snapshot `index` (default: newest) and everything newer."""
        with self._lock:
            entries = self.history_load(install_id)
            if not entries or (expected is not None and entries != expected):
                return None
            if index is None:
                index = len(entries) - 1
            if not 0 <= index < len(entries):
                return None
            snap = entries[index]
            self._history_save(install_id, entries[:index])
            return snap

    # ------------------------------------------------------------------ INI paths / reading
    @staticmethod
    def ini_dir(install: dict) -> Path:
        return Path(str(install.get("path") or "")).joinpath("ShooterGame", "Saved", "Config", "WindowsServer")

    def ini_paths(self, install: dict) -> dict:
        d = self.ini_dir(install)
        return {"gus": str(d / GUS), "game": str(d / GAME)}

    def ini_history_dir(self, install_id: str) -> Optional[Path]:
        return self._state("ini_history", _safe(install_id))

    def _install_lock(self, iid: str) -> threading.RLock:
        with self._lock:
            return self._install_locks.setdefault(iid, threading.RLock())

    def _section(self, e: dict) -> str:
        return CANONICAL_SECTIONS.get(e["section"].lower(), e["section"])

    def _from_ini(self, e: dict, text: str):
        """INI text -> typed value (lenient, for import). Raises _VErr."""
        t = e.get("type")
        s = text.strip()
        if t == "bool":
            b = ue_ini.parse_bool(s)
            if b is None:
                raise _VErr("settings.error.type_bool")
            return b
        if t in ("float", "int"):
            try:
                f = float(s.strip('"'))
            except ValueError:
                raise _VErr("settings.error.type_number")
            if t == "int" and math.isfinite(f) and abs(f - round(f)) < 1e-9:
                f = round(f)
            return self._number(e, f, t == "int")
        if t == "string" and len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            s = s[1:-1]
        return self.coerce(e, s)

    def read_ini_values(self, docs: dict, file: Optional[str] = None) -> tuple[dict, list[dict]]:
        """Read catalog values out of loaded docs {GUS: doc, GAME: doc}. -> ({id: value}, problems)."""
        vals, probs = {}, []
        for e in self.entries:
            if e["file"] == CMD or e.get("managed"):
                continue
            if file and e["file"] != file:
                continue
            doc = docs.get(e["file"])
            if doc is None:
                continue
            sec = self._section(e)
            try:
                if e.get("type") == "array":
                    arr = doc.find_array(sec, e["key"])
                    if arr:
                        vals[e["id"]] = self._coerce_array(e, {str(i): float(v) for i, v in arr.items()})
                elif e.get("repeatable") or e.get("type") == "structured":
                    lines = doc.get_all(sec, e["key"])
                    if lines:
                        vals[e["id"]] = self._coerce_lines(e, lines)
                else:
                    raw = doc.get(sec, e["key"])
                    if raw is not None:
                        vals[e["id"]] = self._from_ini(e, raw)
            except (_VErr, ValueError) as ex:
                key = ex.key if isinstance(ex, _VErr) else "settings.error.type_number"
                params = ex.params if isinstance(ex, _VErr) else {}
                probs.append({"id": e["id"], "key": e["key"], "reason": msg(key, **params)})
        return vals, probs

    def load_docs(self, install: dict) -> dict:
        paths = self.ini_paths(install)
        out = {}
        for f, name in ((GUS, "gus"), (GAME, "game")):
            try:
                out[f] = IniDocument.load(paths[name])
            except (OSError, ue_ini.IniError) as e:
                _log.warning("cannot read %s: %s", paths[name], e)
                out[f] = None
        return out

    def ini_foreign(self, install: dict, servers: Optional[list] = None) -> dict:
        """Catalog values in the INI files that differ from the manager's model and are not owned by it
        (e.g. hand edits before the manager existed). -> {id: value}"""
        docs = self.load_docs(install)
        vals, _ = self.read_ini_values({k: v for k, v in docs.items() if v is not None})
        model, _ = self.clean_settings(install.get("settings") or {})
        owned = self._load_owned(install["id"])
        out = {}
        for sid, v in vals.items():
            e = self.by_id[sid]
            if sid in owned:
                continue
            mv = model.get(sid)
            if mv is None and self.is_default(e, v):
                continue
            if mv is not None and self._same_value(e, mv, v):
                continue
            out[sid] = v
        return out

    # ------------------------------------------------------------------ ownership (which INI keys the manager wrote)
    def mark_imported(self, iid: str, ids: Iterable[str]) -> None:
        """A reset must remove adopted INI keys even before the first managed write."""
        with self._install_lock(iid):
            self._save_owned(iid, self._load_owned(iid).union(ids))

    def _owned_path(self, iid: str) -> Optional[Path]:
        return self._state("ini_owned", f"{_safe(iid)}.json")

    def _load_owned(self, iid: str) -> set:
        p = self._owned_path(iid)
        if not p or not p.exists():
            return set()
        try:
            return set(json.loads(p.read_text(encoding="utf-8")).get("ids", []))
        except (OSError, ValueError, AttributeError):
            return set()

    def _save_owned(self, iid: str, ids: set) -> None:
        p = self._owned_path(iid)
        if not p:
            return
        from .util import atomic_write_json
        atomic_write_json(p, {"ids": sorted(ids)})

    # ------------------------------------------------------------------ running check
    def server_running(self, sid: str) -> bool:
        if self.is_running is not None:
            try:
                return bool(self.is_running(sid))
            except Exception:
                return True  # unknown state is never "stopped"
        try:
            from . import services
            mgr = services.manager
        except Exception:
            mgr = None
        if mgr is None:
            return False
        try:
            rt = mgr.runtime(sid) or {}
            st = rt.get("state")
            if st in ("restarting", "updating") and "pid" in rt and rt["pid"] is None:
                # The transition outlives the old process. The new one must see staged INIs.
                return bool(mgr.is_running(sid))
            if st:
                return st in ("starting", "running", "stopping", "restarting", "updating")
        except Exception:
            pass
        try:
            return bool(mgr.is_running(sid))
        except Exception:
            return True

    def install_running(self, install_id: str, servers: list[dict]) -> list[str]:
        return [s["id"] for s in servers if s.get("install_id") == install_id and self.server_running(s["id"])]

    # ------------------------------------------------------------------ INI writing (§7)
    def write_install_ini(self, install: dict, servers: list[dict], clusters: list[dict], force: bool = False) -> list[str]:
        """Write GameUserSettings.ini and Game.ini of one install. Returns warnings (English texts)."""
        rep = self.write_install_ini_report(install, servers, clusters, force=force)
        return [w["text"] for w in rep["warnings"]]

    def write_install_ini_report(self, install: dict, servers: list[dict], clusters: list[dict],
                                 force: bool = False, lang: str = "en") -> dict:
        iid = install["id"]
        members = sorted([s for s in servers or [] if s.get("install_id") == iid],
                         key=lambda s: (s.get("order", 0), s.get("name", ""), s.get("id", "")))
        rep = {"written": False, "skipped": False, "changed": [], "warnings": [], "paths": self.ini_paths(install)}
        running = [s["id"] for s in members if self.server_running(s["id"])]
        guard = install.get("raw_ini_guard", True)
        if running and guard and not force:
            rep["skipped"] = True
            rep["running"] = running
            rep["warnings"].append(msg("settings.warn.ini_running", lang))
            return rep
        if running:
            rep["warnings"].append(msg("settings.warn.ini_forced", lang))
        with self._install_lock(iid):
            paths = self.ini_paths(install)
            docs: dict[str, IniDocument] = {}
            for f, name in ((GUS, "gus"), (GAME, "game")):
                try:
                    docs[f] = IniDocument.load(paths[name])
                except (OSError, ue_ini.IniError) as ex:
                    # unreadable file: keep a copy in history, start fresh instead of blocking the start forever
                    rep["warnings"].append(msg("settings.warn.ini_read_failed", lang, file=f, reason=str(ex)))
                    try:
                        hd = self.ini_history_dir(iid)
                        if hd:
                            ue_ini.save_history(hd, f, Path(paths[name]).read_bytes())
                    except OSError:
                        pass
                    docs[f] = IniDocument()
            settings, warns = self.clean_settings(install.get("settings") or {})
            rep["warnings"] += warns
            owned = self._load_owned(iid)
            override_ids = set()
            for s in members:
                ov, _ = self.clean_settings(s.get("overrides") or {})
                override_ids |= {k for k in ov if self.by_id[k]["file"] == GUS}
            cl_by_id = {c.get("id"): c for c in clusters or []}
            mem_clusters = []
            for s in members:
                c = cl_by_id.get(s.get("cluster_id"))
                if c and c not in mem_clusters:
                    mem_clusters.append(c)
            cluster = mem_clusters[0] if mem_clusters else None
            if len(mem_clusters) > 1:
                rep["warnings"].append(msg("settings.warn.multiple_clusters", lang, cluster=cluster.get("name", "")))
            cluster_vals = {}
            if cluster:
                for k, v in (cluster.get("transfer") or {}).items():
                    sid = self.resolve_id(k)
                    e = self.by_id.get(sid) if sid else None
                    if not e or not e.get("cluster_transfer"):
                        continue
                    if e["type"] == "int" and isinstance(v, (int, float)) and not isinstance(v, bool) and "Expiration" in e["key"] and v > 31536000:
                        rep["warnings"].append(msg("settings.warn.expiration_clamped", lang, setting=e["key"]))
                        v = 31536000
                    try:
                        if e["type"] == "int":
                            if isinstance(v, bool) or not isinstance(v, (int, float)):
                                raise _VErr("settings.error.type_int")
                            cluster_vals[sid] = int(v)
                        else:
                            cluster_vals[sid] = self.coerce(e, v)
                    except _VErr as ex:
                        rep["warnings"].append(msg("settings.warn.invalid_stored", lang, setting=e["key"],
                                                   reason=msg(ex.key, lang, **ex.params)["text"]))
            new_owned = set()
            try:
                for e in self.entries:
                    if e["file"] == CMD or e.get("managed"):
                        continue
                    sid = e["id"]
                    doc = docs[e["file"]]
                    sec = self._section(e)
                    forced_owned = False
                    if cluster and e.get("cluster_transfer"):
                        v = cluster_vals.get(sid, e.get("default"))
                        forced_owned = True
                    else:
                        v = settings.get(sid)
                    if v is not None and not self.is_default(e, v):
                        self._write_value(doc, sec, e, v)
                        new_owned.add(sid)
                    elif sid in owned or sid in override_ids or forced_owned:
                        self._remove_value(doc, sec, e)
                # managed keys
                gus = docs[GUS]
                pw = str(install.get("admin_password") or "")
                if pw:
                    ue_ini.check_value(pw)
                    gus.set("ServerSettings", "ServerAdminPassword", pw)
                gus.set("ServerSettings", "RCONEnabled", True)
                if members:
                    primary = members[0]
                    rp = (primary.get("ports") or {}).get("rcon")
                    if isinstance(rp, int):
                        self._set_if_different(gus, "ServerSettings", "RCONPort", rp)
                    sn = str(primary.get("session_name") or primary.get("name") or "").strip()
                    if sn:
                        gus.set("SessionSettings", "SessionName", sn)
                    pws = {str(s.get("server_password") or "") for s in members}
                    if len(pws) == 1 and next(iter(pws)):
                        gus.set("ServerSettings", "ServerPassword", next(iter(pws)))
                    else:
                        gus.remove("ServerSettings", "ServerPassword")
                        if len(pws) > 1:
                            rep["warnings"].append(msg("settings.warn.passwords_differ", lang))
            except IniValueError as ex:
                rep["warnings"].append(msg("settings.warn.ini_write_failed", lang, file="INI", reason=str(ex)))
                return rep
            hist = self.ini_history_dir(iid)
            for f, name in ((GUS, "gus"), (GAME, "game")):
                try:
                    if docs[f].save(paths[name], history_dir=hist):
                        rep["changed"].append(f)
                except OSError as ex:
                    rep["warnings"].append(msg("settings.warn.ini_write_failed", lang, file=f, reason=str(ex)))
                    return rep
            self._save_owned(iid, new_owned)
            rep["written"] = True
        return rep

    @staticmethod
    def _set_if_different(doc: IniDocument, section: str, key: str, value) -> None:
        cur = doc.get(section, key)
        if cur is not None and doc.count(section, key) == 1:
            try:
                if isinstance(value, bool):
                    if ue_ini.parse_bool(cur) == value:
                        return
                elif isinstance(value, (int, float)) and _feq(float(cur), value):
                    return
            except ValueError:
                pass
        doc.set(section, key, value)

    def _write_value(self, doc: IniDocument, sec: str, e: dict, v) -> None:
        key = e["key"]
        if e.get("repeatable") or e.get("type") == "structured":
            doc.set_all(sec, key, list(v))
        elif e.get("type") == "array":
            idx = e.get("indices") or []
            keep = []
            for k, x in v.items():
                i = int(k)
                dv = idx[i].get("default") if i < len(idx) else None
                if dv is not None and _feq(dv, x):
                    continue
                keep.append(i)
                val = int(x) if e.get("element_type") == "int" else float(x)
                self._set_if_different(doc, sec, f"{key}[{i}]", val)
            doc.remove_array(sec, key, keep=keep)
        elif e.get("type") in ("float", "int", "bool"):
            val = v if e["type"] != "float" else float(v)
            self._set_if_different(doc, sec, key, val)
        else:
            cur = doc.get(sec, key)
            if cur is None or cur != str(v) or doc.count(sec, key) != 1:
                doc.set(sec, key, str(v))

    @staticmethod
    def _remove_value(doc: IniDocument, sec: str, e: dict) -> None:
        if e.get("type") == "array":
            doc.remove_array(sec, e["key"])
        else:
            doc.remove(sec, e["key"])

    # ------------------------------------------------------------------ command line (per-map overrides)
    def _cfg_lookup(self, server: dict, install: Optional[dict], servers: Optional[list]):
        if install is None or servers is None:
            try:
                from . import services
                cfg = services.store.get() if services.store else {}
            except Exception:
                cfg = {}
            if install is None:
                install = next((i for i in cfg.get("installs", []) if i.get("id") == server.get("install_id")), {}) or {}
            if servers is None:
                servers = cfg.get("servers", [])
        return install or {}, servers or [server]

    @staticmethod
    def _cmd_value(v) -> str:
        s = format_value(v)
        return s

    def cmdline_overrides(self, server: dict, install: Optional[dict] = None, servers: Optional[list] = None) -> list[str]:
        """['?Key=Value', ...] for this server. Keys overridden on ANY map of a shared install are passed
        explicitly on every map of that install (the map without an override gets the install value), because
        ASA writes its in-memory values back into the shared GameUserSettings.ini on shutdown."""
        install, servers = self._cfg_lookup(server, install, servers)
        siblings = [s for s in servers if s.get("install_id") == server.get("install_id")] or [server]
        if server.get("id") not in {s.get("id") for s in siblings}:
            siblings.append(server)
        own, _ = self.clean_settings(server.get("overrides") or {})
        ins, _ = self.clean_settings(install.get("settings") or {})
        union = set()
        for s in siblings:
            ov, _ = self.clean_settings((server if s.get("id") == server.get("id") else s).get("overrides") or {})
            union |= {k for k in ov if self.by_id[k]["file"] == GUS and self.override_capable(self.by_id[k])}
        out = []
        for sid in sorted(union, key=lambda i: self.by_id[i]["key"].lower()):
            e = self.by_id[sid]
            v = own[sid] if sid in own else ins.get(sid, e.get("default"))
            if v is None:
                continue
            try:
                s = self._cmd_value(v)
                self._check_text(e, s, allow_brackets=False)
            except (_VErr, IniValueError):
                continue
            out.append(f"?{e['key']}={s}")
        return out

    def cmdline_switches(self, server: dict, install: Optional[dict] = None) -> list[str]:
        """['-NoWildBabies', '-ActiveEvent=Summer', ...] from settings of '-switch' entries (not managed)."""
        install, _ = self._cfg_lookup(server, install, [server])
        own, _ = self.clean_settings(server.get("overrides") or {})
        ins, _ = self.clean_settings(install.get("settings") or {})
        out = []
        for e in self.entries:
            if e["file"] != CMD or e.get("section") != "-switch" or e.get("managed"):
                continue
            sid = e["id"]
            v = own.get(sid, ins.get(sid))
            if v is None or self.is_default(e, v):
                continue
            if e["type"] == "bool":
                if v:
                    out.append(e["key"])
                continue
            s = self._cmd_value(v)
            if any(c in s for c in '"\r\n'):
                continue
            out.append(f'{e["key"]}="{s}"' if " " in s else f"{e['key']}={s}")
        return out

    def cluster_transfer_options(self, cluster: Optional[dict]) -> list[str]:
        """['?PreventDownloadSurvivors=False', ...] – all transfer keys explicitly (cluster-wide parity)."""
        if not cluster:
            return []
        out = []
        for k, v in (cluster.get("transfer") or {}).items():
            sid = self.resolve_id(k)
            e = self.by_id.get(sid) if sid else None
            if not e or not e.get("cluster_transfer") or v is None:
                continue
            if "Expiration" in e["key"] and isinstance(v, (int, float)) and v > 31536000:
                v = 31536000
            if isinstance(v, float) and e["type"] == "int" and v == int(v):
                v = int(v)
            try:
                out.append(f"?{e['key']}={self._cmd_value(v)}")
            except IniValueError:
                continue
        return out

    # ------------------------------------------------------------------ raw INI
    def read_raw(self, install: dict, which: str) -> dict:
        f = FILES.get(which)
        if not f:
            raise KeyError(which)
        p = Path(self.ini_paths(install)[which])
        info = {"file": f, "path": str(p), "exists": p.exists(), "text": "", "encoding": "utf-8", "bom": False,
                "newline": "\r\n", "size": 0, "mtime": None}
        if info["exists"]:
            data = p.read_bytes()
            text, codec, bom = ue_ini.decode_bytes(data)
            st = p.stat()
            info.update(text=text, encoding=codec, bom=bom, size=st.st_size, mtime=st.st_mtime,
                        newline="\n" if text.count("\n") > 2 * text.count("\r\n") else "\r\n")
        from .ini_merge import revision
        info["revision"] = revision(install, which, data if info["exists"] else None)
        hd = self.ini_history_dir(install["id"])
        info["history"] = ue_ini.list_history(hd, f) if hd else []
        return info

    def validate_raw(self, text: str, which: str, lang: str = "en") -> dict:
        """-> {ok, errors:[msg], warnings:[msg], values:{id: value}}"""
        f = FILES.get(which)
        errors, warnings = [], []
        if not isinstance(text, str):
            return {"ok": False, "errors": [msg("settings.error.type_text", lang)], "warnings": [], "values": {}}
        if "\x00" in text:
            return {"ok": False, "errors": [msg("settings.error.ini_nul", lang)], "warnings": [], "values": {}}
        if len(text.encode("utf-8", "replace")) > MAX_RAW_INI:
            return {"ok": False, "errors": [msg("settings.error.ini_too_large", lang)], "warnings": [], "values": {}}
        doc = IniDocument.parse(text)
        for p in doc.problems():
            k = "settings.warn.ini_no_equals" if p["kind"] == "no_equals" else "settings.warn.ini_outside_section"
            warnings.append(dict(msg(k, lang, line=p["line"]), line=p["line"]))
        known = KNOWN_SECTIONS.get(f, set())
        # locate lines
        lineno = 0
        seen: dict[tuple, int] = {}
        key_index: dict[str, list[dict]] = {}
        for e in self.entries:
            key_index.setdefault(e["key"].lower(), []).append(e)
        for sec in doc._sections:
            if sec.name is not None:
                lineno += 1
                if sec.lname not in known and not sec.lname.startswith("/script/"):
                    warnings.append(dict(msg("settings.warn.ini_unknown_section", lang, line=lineno, section=sec.name), line=lineno))
            for ln in sec.lines:
                lineno += 1
                if ln.kind != "kv" or sec.name is None:
                    continue
                base = re.sub(r"\[\d+\]$", "", ln.key.strip()).lower()
                cands = key_index.get(base, [])
                if not cands:
                    continue
                here = [e for e in cands if e["file"] == f and e["section"].lower() == sec.lname]
                if not here:
                    same_file = [e for e in cands if e["file"] == f]
                    if same_file:
                        warnings.append(dict(msg("settings.warn.ini_wrong_section", lang, line=lineno, key=ln.key,
                                                 expected=self._section(same_file[0])), line=lineno))
                    elif any(e["file"] in (GUS, GAME) for e in cands):
                        other = next(e for e in cands if e["file"] in (GUS, GAME))
                        warnings.append(dict(msg("settings.warn.ini_wrong_file", lang, line=lineno, key=ln.key,
                                                 expected=other["file"]), line=lineno))
                    continue
                e = here[0]
                if e.get("managed"):
                    warnings.append(dict(msg("settings.warn.ini_managed", lang, line=lineno, key=ln.key), line=lineno))
                    continue
                if e.get("repeatable") or e.get("type") == "structured":
                    try:
                        self._coerce_lines(e, [ln.value])
                    except _VErr as ex:
                        errors.append(dict(msg("settings.warn.ini_bad_value", lang, line=lineno, key=ln.key,
                                               reason=msg(ex.key, lang, **ex.params)["text"]), line=lineno))
                    continue
                sk = (sec.lname, ln.key.strip().lower())
                if ln.op == "":
                    if sk in seen:
                        warnings.append(dict(msg("settings.warn.ini_duplicate", lang, line=lineno, key=ln.key), line=lineno))
                    seen.setdefault(sk, lineno)
                try:
                    if e.get("type") == "array":
                        self._number(e, ln.value.strip(), e.get("element_type") == "int")
                    else:
                        self._from_ini(e, ln.value)
                except _VErr as ex:
                    errors.append(dict(msg("settings.warn.ini_bad_value", lang, line=lineno, key=ln.key,
                                           reason=msg(ex.key, lang, **ex.params)["text"]), line=lineno))
        values = {}
        if not errors:
            values, _ = self.read_ini_values({f: doc}, file=f)
        return {"ok": not errors, "errors": errors, "warnings": warnings, "values": values}

    def check_raw_merge(self, install, which, base, draft, values):
        self._raw_changes(install, FILES[which], base, draft, values, self._load_owned(install["id"]))

    def _raw_changes(self, install, f, before_text, draft, values, owned):
        """Resolve what the user edited separately from changes made outside Studio."""
        before, _ = self.read_ini_values({f: IniDocument.parse(before_text)}, file=f)
        touched = {key for key in before.keys() | values.keys() if before.get(key) != values.get(key)}
        if draft is None:
            return touched
        mine, _ = self.read_ini_values({f: IniDocument.parse(draft)}, file=f)
        settings, _ = self.clean_settings(install.get("settings") or {})
        for key in list(touched):
            if mine.get(key) != before.get(key):
                continue
            if key not in owned and key not in settings:
                # A foreign key edited outside Studio stays foreign.
                touched.discard(key)
            elif settings.get(key) not in (before.get(key), values.get(key)):
                # Store, editor base and disk all disagree. Never erase a queued edit.
                raise ue_ini.IniChanged()
        return touched

    def write_raw(self, install: dict, which: str, text: str, *, expected=..., commit=None, base=None, draft=None) -> dict:
        """Write raw text (validated by caller) keeping the file's encoding; returns {changed, values}."""
        f = FILES[which]
        p = Path(self.ini_paths(install)[which])
        with self._install_lock(install["id"]):
            old_codec, old_bom, old_text = "utf-8", False, ""
            previous = p.read_bytes() if p.exists() else None
            if expected is not ... and expected != previous:
                raise ue_ini.IniChanged()
            if previous is not None:
                old_text, old_codec, old_bom = ue_ini.decode_bytes(previous)
            # browsers normalise textarea line endings to LF – keep the file's CRLF convention
            if not old_text or old_text.count("\r\n") * 2 >= old_text.count("\n"):
                text = text.replace("\r\n", "\n").replace("\n", "\r\n")
            else:
                text = text.replace("\r\n", "\n")
            doc = IniDocument.parse(text, encoding=old_codec, bom=old_bom)
            doc._orig_non_ascii = not old_text.isascii()
            values, _ = self.read_ini_values({f: doc}, file=f)
            old_owned = self._load_owned(install["id"])
            # Compare against what the editor opened. An unrelated raw edit must
            # never roll back a pending catalog value or adopt foreign settings.
            touched = self._raw_changes(install, f, old_text if base is None else base, draft, values, old_owned)
            imported = {key: values[key] for key in touched if key in values}
            owned = (old_owned - touched) | set(imported)
            written = doc.to_bytes()
            changed = doc.save(p, history_dir=self.ini_history_dir(install["id"]), expected=previous)
            try:
                self._save_owned(install["id"], owned)
                if commit is not None:
                    if not p.exists() or p.read_bytes() != written:
                        raise ue_ini.IniChanged()
                    settings, _ = self.clean_settings(install.get("settings") or {})
                    for key in touched:
                        settings.pop(key, None)
                    settings.update(imported)
                    commit(self.sparse(settings))
            except Exception:
                # Restore only our own bytes, never overwrite a later external edit.
                try:
                    if changed:
                        if previous is not None:
                            ue_ini.atomic_write_bytes(p, previous, expected=written)
                        elif p.exists() and p.read_bytes() == written:
                            p.unlink()
                        else:
                            raise ue_ini.IniChanged()
                except (OSError, ue_ini.IniError) as exc:
                    raise ue_ini.IniRollbackError() from exc
                finally:
                    self._save_owned(install["id"], old_owned)
                raise
        return {"changed": changed, "values": values, "imported": sorted(imported), "file": f}

    def restore_raw(self, install: dict, which: str, version: str) -> dict:
        f = FILES[which]
        hd = self.ini_history_dir(install["id"])
        items = ue_ini.list_history(hd, f) if hd else []
        it = next((i for i in items if i["version"] == version or i["file"] == version), None)
        if not it:
            raise KeyError(version)
        data = (hd / it["file"]).read_bytes()
        text, _, _ = ue_ini.decode_bytes(data)
        return {"text": text, "version": it["version"]}

    def merge_raw_values(self, install: dict, which: str, values: dict) -> dict:
        """install.settings after a raw edit of `which`: catalog keys of that file := values found in the text."""
        f = FILES[which]
        cur, _ = self.clean_settings(install.get("settings") or {})
        new = {k: v for k, v in cur.items() if self.by_id[k]["file"] != f}
        new.update(values)
        return self.sparse(new)


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(s))[:80] or "_"
