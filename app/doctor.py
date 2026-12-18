"""Doctor (OPS): "Why can't my friends see / join my server?" checks with fix buttons, the auto_fix action
registry shared with the analyzer (known_errors.json auto_fix ids), and the automatic mod bisect.

Check dict: {id, status ok|warn|fail|skip, title_key, detail_key, params, title, detail, fix: {action, label_key, label}|None}
Fix result: {"ok": bool, "job": job|None, "key", "text", "params", "restart_required"?, "manual"?: [step texts],
             "needs_confirm"?: True, "ui"?: "<screen>"}
"""
from __future__ import annotations

import base64
import tempfile
import hashlib
import io
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional

from . import opsutil as U
from .opsutil import msg

_log = logging.getLogger(__name__)
IS_WINDOWS = os.name == "nt"

# --------------------------------------------------------------------------- facts (audit 03/11, ark.wiki.gg)
AMAZON_ROOT_CA1_SHA1 = "8DA7F965EC5EFC37910F1C6E59FDC1CC6A6EDE16"
AMAZON_ROOT_CA1_URL = "https://www.amazontrust.com/repository/AmazonRootCA1.cer"
CRL_NAMES = ("r2m02", "r2m04")
VCREDIST_2015_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
VCREDIST_2013_URL = "https://aka.ms/highdpimfc2013x64enu"
DIRECTX_JUN2010_URL = "https://download.microsoft.com/download/8/4/A/84A35BF1-DAFE-4AE8-82AF-AD2AE20B6B14/directx_Jun2010_redist.exe"
XAUDIO_NUGET_URL = "https://www.nuget.org/api/v2/package/Microsoft.XAudio2.Redist"
BIG_MAPS = {"LostColony_WP", "Dragontopia_WP", "Astraeos_WP"}
OFFICIAL_MAPS = {"Genesis_WP", "Extinction_WP", "TheIsland_WP", "Valguero_WP", "Aberration_WP",
                 "Ragnarok_WP", "ScorchedEarth_WP", "TheCenter_WP", "BobsMissions_WP"} | BIG_MAPS
UA = "SpawnItemsArkServerStudio/2.0"

# --------------------------------------------------------------------------- messages
def _check_msgs(cid: str, title_en: str, title_de: str, **details):
    msg(f"doctor.check.{cid}", title_en, title_de)
    for k, (en, de) in details.items():
        msg(f"doctor.{cid}.{k}", en, de)


_check_msgs("installed", "Server files installed", "Server-Dateien installiert",
            ok=("ArkAscendedServer.exe found.", "ArkAscendedServer.exe gefunden."),
            fail=("The server is not installed yet.", "Der Server ist noch nicht installiert."))
_check_msgs("build", "Server version up to date", "Server-Version aktuell",
            ok=("Build {installed} is the newest version.", "Build {installed} ist die neueste Version."),
            fail=("Your server (build {installed}) is older than the game (build {latest}). Players with the new version "
                  "cannot see it in the list.", "Dein Server (Build {installed}) ist älter als das Spiel (Build {latest}). "
                  "Spieler mit der neuen Version sehen ihn nicht in der Liste."),
            unknown=("Could not compare with the newest version right now.", "Vergleich mit der neuesten Version gerade nicht möglich."),
            pending=("An interrupted update was detected - repair the installation.",
                     "Ein abgebrochenes Update wurde erkannt - repariere die Installation."))
_check_msgs("binding", "Network binding at next start", "Netzwerkbindung beim nächsten Start",
            auto=("No fixed IPv4 address.", "Keine feste IPv4-Adresse vorgegeben."),
            ok=("{ip} is active.", "{ip} ist aktiv."),
            stale=("{ip} is missing or inactive. Reconnect the adapter or remove the binding and restart.",
                   "{ip} fehlt oder ist inaktiv. Verbinde den Adapter erneut oder entferne die Bindung und starte neu."),
            duplicate=("Multiple -MULTIHOME options. Keep only one.", "Mehrere -MULTIHOME-Optionen. Behalte nur eine."),
            invalid=("Check the IPv4 address in -MULTIHOME.", "Prüfe die IPv4-Adresse hinter -MULTIHOME."),
            limited=("{ip} limits access to this PC or local link.", "{ip} beschränkt den Zugriff auf diesen PC oder das lokale Segment."),
            unknown=("Could not verify {ip}. Check the adapter.", "{ip} konnte nicht geprüft werden. Prüfe den Adapter."))
_check_msgs("ports", "Ports free", "Ports frei",
            ok=("Game port UDP {game} and RCON TCP {rcon} are free.", "Spiel-Port UDP {game} und RCON TCP {rcon} sind frei."),
            running=("The server is using UDP {game} right now.", "Der Server nutzt gerade UDP {game}."),
            fail=("Port problem: {problem}", "Port-Problem: {problem}"))
_check_msgs("firewall", "Windows firewall rule", "Windows-Firewall-Regel",
            program=('Program rule found for the server (profiles: {profiles}).', 'Programmregel für den Server gefunden (Profile: {profiles}).'),
            ok=("Inbound UDP {port} is allowed.", "Eingehend UDP {port} ist erlaubt."),
            fail=("Studio could not confirm its own rule for UDP {port}. Other Windows rules may allow connections. Test joining from another device.", "Studio konnte die eigene Regel für UDP {port} nicht bestätigen. Andere Windows-Regeln können Verbindungen erlauben. Teste den Beitritt von einem anderen Gerät."),
            block=("A firewall rule BLOCKS the server.", "Eine Firewall-Regel BLOCKIERT den Server."))
_check_msgs("public_ip", "Internet address (CGNAT)", "Internetadresse (CGNAT)",
            ok=("Public IP {ip} - port forwarding can work.", "Öffentliche IP {ip} - Portweiterleitung kann funktionieren."),
            warn=("Your provider probably shares one internet address (CGNAT). Port forwarding may not work - ask for a public IPv4.",
                  "Dein Anbieter teilt vermutlich eine Internetadresse (CGNAT). Portweiterleitung funktioniert dann nicht - frage nach einer öffentlichen IPv4."),
            unknown=("WAN IPv4 not verified. Check the router for DS-Lite.", "WAN-IPv4 nicht bestätigt. Prüfe den Router auf DS-Lite."))
_check_msgs("listing", "Visible in the server list", "In der Serverliste sichtbar",
            search_locked=("No match in the downloaded list. In Unofficial, turn on Show Player Servers and Show Password Protected Servers. Search by name and enter the password in game.",
                           "Kein Treffer im Listenabruf. Aktiviere unter Inoffiziell „Show Player Servers“ und „Show Password Protected Servers“. Suche nach dem Namen und gib das Passwort im Spiel ein."),
            search_open=("No match in the downloaded list. In Unofficial, turn on Show Player Servers, clear map filters and search by name.",
                         "Kein Treffer im Listenabruf. Aktiviere unter Inoffiziell „Show Player Servers“, wähle alle Karten und suche nach dem Namen."),
            unverified=("List or public IPv4 unavailable. Retry later.", "Liste oder öffentliche IPv4 nicht verfügbar. Prüfe später erneut."),
            absent=("No matching entry. Check UDP {port}, WAN IPv4 and server version. Include password-protected and player servers.",
                    "Kein Eintrag gefunden. Prüfe UDP {port}, WAN-IPv4 und Serverversion. Blende passwortgeschützte und Spieler-Server ein."),
            ok=("Your server is in the official ARK server list.", "Dein Server steht in der offiziellen ARK-Serverliste."),
            wait=("Not listed yet - new servers need 1-10 minutes after 'online'.", "Noch nicht gelistet - neue Server brauchen 1-10 Minuten nach 'online'."),
            fail=("Your server does not appear in the list. Check the other red items first.",
                  "Dein Server erscheint nicht in der Liste. Prüfe zuerst die anderen roten Punkte."),
            off=("Only checked while the server is online.", "Wird nur geprüft, während der Server online ist."))
_check_msgs("rcon_guard", "RCON network protection", "RCON-Netzwerkschutz",
            protected=("Studio blocks remote TCP {port} for this server.", "Studio sperrt externe Zugriffe auf TCP {port} für diese Server-EXE."),
            missing=("No verified Studio block for TCP {port}. Remote administrators will lose access after repair.",
                     "Keine bestätigte Studio-Sperre für TCP {port}. Die Reparatur trennt auch externe Administratoren."),
            disabled=("Check disabled Windows Firewall profiles.", "Prüfe deaktivierte Windows-Firewallprofile."),
            unknown=("Protection could not be verified.", "Schutz konnte nicht bestätigt werden."))
_check_msgs("router_udp", "Router game port", "Spielport im Router",
            mapped=("UDP {port} maps to {host}. Internet access still needs an external test.",
                    "UDP {port} zeigt auf {host}. Ein externer Beitritt bleibt zu prüfen."),
            no_wan=("UDP {port} maps to {host}, but the router reports no WAN IPv4. Check for DS-Lite in Online Monitor.",
                    "UDP {port} zeigt auf {host}, aber der Router meldet keine WAN-IPv4. Prüfe im Online-Monitor auf DS-Lite."),
            missing=("No mapping reported. Check UDP {port} to {host} in your router. Never forward RCON.",
                     "Keine Zuordnung gemeldet. Prüfe UDP {port} an {host} im Router. Gib RCON nicht frei."),
            mismatch=("Disabled or different mapping. Check UDP {port} to {host} before changing it.",
                      "Abweichende oder deaktivierte Freigabe. Prüfe UDP {port} an {host} vor einer Änderung."),
            unknown=("Cannot read router mapping. Check UDP {port} manually.", "Router nicht auslesbar. Prüfe UDP {port} manuell."))
_check_msgs("rcon", "Admin connection (RCON)", "Admin-Verbindung (RCON)",
            ok=("The manager can talk to the server.", "Der Manager kann mit dem Server sprechen."),
            fail=("The server does not answer on RCON port {port}. Status, players and safe stop work worse.",
                  "Der Server antwortet nicht auf RCON-Port {port}. Status, Spieler und sicheres Stoppen funktionieren schlechter."),
            off=("Only checked while the server runs.", "Wird nur geprüft, während der Server läuft."))
_check_msgs("ram", "Memory (RAM)", "Arbeitsspeicher (RAM)",
            ok=("{total_gb} GB RAM, {free_gb} GB free - enough for {map}.", "{total_gb} GB RAM, {free_gb} GB frei - genug für {map}."),
            warn=("{free_gb} GB free, {map} needs about {need_gb} GB. The server may crash or lag.",
                  "{free_gb} GB frei, {map} braucht etwa {need_gb} GB. Der Server kann abstürzen oder ruckeln."),
            fail=("Only {total_gb} GB RAM in this PC. ASA needs at least 16 GB.", "Nur {total_gb} GB RAM im PC. ASA braucht mindestens 16 GB."))
_check_msgs("disk", "Disk space", "Speicherplatz",
            ok=("{free_gb} GB free on the server drive.", "{free_gb} GB frei auf dem Server-Laufwerk."),
            warn=("Only {free_gb} GB free - updates need about 30 GB.", "Nur {free_gb} GB frei - Updates brauchen etwa 30 GB."),
            fail=("Only {free_gb} GB free - saves and updates will fail.", "Nur {free_gb} GB frei - Speichern und Updates schlagen fehl."))
_check_msgs("cpu", "Processor features", "Prozessor-Funktionen",
            ok=("Your CPU supports AVX/AVX2.", "Deine CPU unterstützt AVX/AVX2."),
            fail=("Your CPU (or VM CPU type) lacks AVX. ASA crashes with 0xC000001D. In VMs set the CPU type to 'host'.",
                  "Deine CPU (oder der VM-CPU-Typ) hat kein AVX. ASA stürzt mit 0xC000001D ab. In VMs den CPU-Typ auf 'host' stellen."),
            warn=("AVX2 is missing - some builds may crash. In VMs set the CPU type to 'host'.",
                  "AVX2 fehlt - manche Versionen können abstürzen. In VMs den CPU-Typ auf 'host' stellen."),
            cores=("Only {cores} CPU threads - ASA wants about 4 per map.", "Nur {cores} CPU-Threads - ASA möchte etwa 4 pro Karte."))
_check_msgs("vcredist", "Windows runtimes (Visual C++ / DirectX)", "Windows-Laufzeiten (Visual C++ / DirectX)",
            ok=("Visual C++ 2013 and 2015-2022 (x64) are installed.", "Visual C++ 2013 und 2015-2022 (x64) sind installiert."),
            fail=("Missing: {missing}. The server may not start (0xC0000135).", "Fehlt: {missing}. Der Server startet evtl. nicht (0xC0000135)."))
_check_msgs("certs", "Security certificates (Amazon Root CA / CRL)", "Sicherheitszertifikate (Amazon Root CA / CRL)",
            ok=("Certificates for the server list and mods are present.", "Zertifikate für Serverliste und Mods sind vorhanden."),
            fail=("Missing: {missing}. On Windows Server the server stays invisible and mods fail without them.",
                  "Fehlt: {missing}. Auf Windows Server bleibt der Server ohne sie unsichtbar und Mods schlagen fehl."),
            warn=("Missing: {missing}. Windows 10/11 usually fetches them itself; install them if the server is not listed.",
                  "Fehlt: {missing}. Windows 10/11 lädt sie meist selbst; installiere sie, wenn der Server nicht gelistet wird."),
            old=('Amazon Root CA 1 and both revocation lists are present. Amazon RSA 2048 M02 is also in the root store. Expiry was not checked.', 'Amazon Root CA 1 und beide Sperrlisten vorhanden. Amazon RSA 2048 M02 liegt ebenfalls im Stammspeicher. Ablaufdatum nicht geprüft.'))
_check_msgs("mods", "Mods", "Mods",
            ok=("{n} mods checked - all available.", "{n} Mods geprüft - alle verfügbar."),
            none=("No mods active.", "Keine Mods aktiv."),
            fail=("{problem}", "{problem}"),
            warn=("{problem}", "{problem}"))
_check_msgs("session_name", "Server name", "Servername",
            ok=("'{name}' is fine.", "'{name}' passt."),
            fail=("The name contains forbidden characters (? \" or line breaks).", "Der Name enthält verbotene Zeichen (? \" oder Zeilenumbruch)."),
            warn=("Special characters or emojis make the server hard to find on consoles. Prefer letters, numbers and spaces.",
                  "Sonderzeichen oder Emojis machen den Server auf Konsolen schwer auffindbar. Nutze lieber Buchstaben, Zahlen und Leerzeichen."),
            long=("The name is very long ({n} characters) - the list may cut it off.", "Der Name ist sehr lang ({n} Zeichen) - die Liste kürzt ihn evtl."))
_check_msgs("passwords", "Passwords", "Passwörter",
            ok=("Passwords are valid.", "Passwörter sind gültig."),
            same=("The join password equals the admin password - every player could become admin!",
                  "Das Beitritts-Passwort ist gleich dem Admin-Passwort - jeder Spieler könnte Admin werden!"),
            weak=("The admin password is short - use 12+ letters and numbers.", "Das Admin-Passwort ist kurz - nutze 12+ Buchstaben und Zahlen."),
            chars=("The join password contains spaces or special characters - consoles often cannot type them.",
                   "Das Beitritts-Passwort enthält Leerzeichen oder Sonderzeichen - Konsolen können sie oft nicht eingeben."))
_check_msgs("recent_crash", "Recent crashes", "Letzte Abstürze",
            ok=("No crash recorded.", "Kein Absturz aufgezeichnet."),
            warn=("Last crash: {title}", "Letzter Absturz: {title}"),
            suspended=("Automatic restarts are paused after repeated crashes.", "Automatische Neustarts sind nach wiederholten Abstürzen pausiert."))
_check_msgs("permissions", "Write access to the server folder", "Schreibrechte im Server-Ordner",
            ok=("The manager and the server can write the save folder.", "Manager und Server können den Speicherordner beschreiben."),
            fail=("The save folder is not writable ({path}). Saves will be lost.", "Der Speicherordner ist nicht beschreibbar ({path}). Spielstände gehen verloren."))
msg("doctor.skip.not_windows", "Only available on Windows.", "Nur unter Windows verfügbar.")
msg("doctor.skip.error", "Check could not run: {error}", "Prüfung konnte nicht laufen: {error}")
msg("doctor.skip.no_service", "Not available in this version.", "In dieser Version nicht verfügbar.")
msg("doctor.step.running", "Checking: {check}", "Prüfe: {check}")
msg("doctor.summary", "{fail} problems, {warn} warnings, {ok} OK", "{fail} Probleme, {warn} Hinweise, {ok} OK")

FIX_LABELS = {
    "install_server": ("Install server", "Server installieren"), "update_server": ("Update now", "Jetzt aktualisieren"),
    "repair_install": ("Repair installation", "Installation reparieren"), "retry_steamcmd": ("Retry update", "Update erneut versuchen"),
    "open_firewall": ("Open firewall (admin prompt)", "Firewall öffnen (Admin-Abfrage)"),
    "reassign_ports": ("Pick free ports", "Freie Ports wählen"), "resolve_port_conflict": ("Pick free ports", "Freie Ports wählen"),
    "install_amazon_certs": ("Install Amazon Root CA 1", "Amazon Root CA 1 installieren"),
    "install_prerequisites": ("Install runtimes", "Laufzeiten installieren"),
    "install_xaudio2_redist": ("Install XAudio2 file", "XAudio2-Datei installieren"),
    "disable_missing_mods": ("Disable missing mods", "Fehlende Mods deaktivieren"),
    "disable_pc_only_mods": ("Disable PC-only mods", "Nur-PC-Mods deaktivieren"),
    "disable_mod": ("Disable this mod", "Diesen Mod deaktivieren"), "find_broken_mod": ("Find the broken mod", "Kaputten Mod finden"),
    "safe_mode_start": ("Start in safe mode", "Im abgesicherten Modus starten"),
    "start_without_asaapi": ("Start without plugins", "Ohne Plugins starten"),
    "restore_last_good_backup": ("Restore last good backup", "Letztes gutes Backup wiederherstellen"),
    "backup_now": ("Back up now", "Jetzt sichern"), "repair_permissions": ("Repair permissions", "Rechte reparieren"),
    "cleanup_disk": ("Free up space", "Speicher freigeben"), "run_doctor_visibility": ("Run visibility check", "Sichtbarkeit prüfen"),
    "run_doctor_network": ("Run network check", "Netzwerk prüfen"), "set_nobattleye": ("Turn BattlEye off", "BattlEye ausschalten"),
    "router_help": ("Show router steps", "Router-Anleitung anzeigen"),
    "protect_rcon": ("Restrict RCON to this PC", "RCON auf diesen PC beschränken"),
    "remove_binding": ("Remove inactive IP binding", "Inaktive IP-Bindung entfernen"),
    "rewrite_launch_args": ("Clean up launch options", "Startoptionen bereinigen"),
    "ini_remove_activemapmod": ("Remove ActiveMapMod line", "ActiveMapMod-Zeile entfernen"),
    "repair_ini_sections": ("Repair INI sections", "INI-Abschnitte reparieren"),
    "sync_winlive_maxplayers": ("Use this as player slots", "Als Spielerplätze übernehmen"),
    "enable_rcon": ("Repair RCON", "RCON reparieren"), "fix_map_name": ("Choose the map", "Karte auswählen"),
    "repair_cluster_dir": ("Repair cluster folder", "Cluster-Ordner reparieren"),
    "retry_with_render_fallback": ("Show steps", "Schritte anzeigen"), "disable_plugin": ("Show steps", "Schritte anzeigen"),
    "restart_server": ("Restart server", "Server neu starten"), "start_server": ("Start server", "Server starten"),
    "reset_watchdog": ("Resume watchdog", "Wächter fortsetzen"), "open_backups": ("Open backups", "Backups öffnen"),
    "check_crls": ("Show steps", "Schritte anzeigen"),
    "remove_old_cert": ("Show steps", "Schritte anzeigen"),
}
for _a, (_en, _de) in FIX_LABELS.items():
    msg(f"doctor.fix.{_a}", _en, _de)

R = {k: msg(f"doctor.result.{k}", en, de) for k, en, de in (
    ("guard_failed", "RCON protection could not be verified. Check Windows Firewall.",
     "RCON-Sperre nicht bestätigt. Prüfe die Windows-Firewall."),
    ("binding_retry", "Run Doctor again and confirm the change.", "Starte den Doktor erneut und bestätige die Änderung."),
    ("started", "Started - follow the progress at the top.", "Gestartet - den Fortschritt siehst du oben."),
    ("done", "Done.", "Erledigt."),
    ("done_restart", "Done. Restart the server to apply it.", "Erledigt. Starte den Server neu, damit es wirkt."),
    ("stop_first", "Stop the server first - this change must not happen while it runs.",
     "Stoppe zuerst den Server - diese Änderung darf nicht im laufenden Betrieb passieren."),
    ("windows_only", "This fix needs Windows.", "Diese Reparatur braucht Windows."),
    ("uac_cancelled", "The Windows admin prompt was cancelled - nothing was changed.",
     "Die Windows-Admin-Abfrage wurde abgebrochen - nichts wurde geändert."),
    ("download_failed", "Download failed: {error}", "Download fehlgeschlagen: {error}"),
    ("store_unreadable", "Cannot read the certificate stores.", "Zertifikatspeicher nicht lesbar."),
    ("already_present", "Root and revocation lists already present.", "Stammzertifikat und Sperrlisten bereits vorhanden."),
    ("root_missing", "Amazon Root CA 1 still missing after installation.", "Amazon Root CA 1 fehlt nach der Installation weiterhin."),
    ("crls_missing", "Amazon Root CA 1 is present. Revocation lists are still missing. Run Doctor for instructions.", "Amazon Root CA 1 ist vorhanden. Es fehlen noch Sperrlisten. Doctor für Hinweise erneut starten."),
    ("verify_failed", "The downloaded certificate did not match the expected fingerprint - not installed.",
     "Das heruntergeladene Zertifikat hatte nicht den erwarteten Fingerabdruck - nicht installiert."),
    ("install_failed", "Installation failed (code {code}).", "Installation fehlgeschlagen (Code {code})."),
    ("nothing", "Nothing to fix.", "Nichts zu reparieren."),
    ("unknown_action", "Unknown fix.", "Unbekannte Reparatur."),
    ("manual", "This needs a few manual steps:", "Das braucht ein paar Handgriffe:"),
    ("needs_confirm", "Please confirm - this replaces the current world with the backup from {created}. The current world is saved first.",
     "Bitte bestätigen - das ersetzt die aktuelle Welt durch das Backup vom {created}. Die aktuelle Welt wird vorher gesichert."),
    ("no_good_backup", "No verified backup found.", "Kein geprüftes Backup gefunden."),
    ("not_supported", "Your manager version cannot do this automatically.", "Diese Manager-Version kann das nicht automatisch."),
    ("freed", "{mb} MB freed.", "{mb} MB freigegeben."),
    ("mods_disabled", "Disabled: {mods}. Restart the server to apply.", "Deaktiviert: {mods}. Starte den Server neu, damit es wirkt."),
    ("no_mods_found", "No affected mods found - try 'Find the broken mod'.", "Keine betroffenen Mods gefunden - versuche 'Kaputten Mod finden'."),
    ("ports_changed", "New ports: game UDP {game}, RCON TCP {rcon}. Update your router's port forwarding!",
     "Neue Ports: Spiel UDP {game}, RCON TCP {rcon}. Passe die Portweiterleitung im Router an!"),
)}
MANUAL = {k: msg(f"doctor.manual.{k}", en, de) for k, en, de in (
    ("router_udp", "1. Check Internet > Online Monitor > Connection Details. With DS-Lite, ask your ISP for public IPv4 or Dual Stack. "
     "2. Under Internet > Permit Access, forward only the UDP game port shown in Doctor to this PC. Never forward RCON. "
     "3. Test from another connection and rerun Doctor.",
     "1. Prüfe Internet > Online-Monitor > Verbindungsdetails. Bei DS-Lite frage deinen Anbieter nach öffentlicher IPv4 oder Dual Stack. "
     "2. Unter Internet > Freigaben > Portfreigaben leite nur den angezeigten UDP-Spielport an diesen PC weiter. Gib RCON nicht frei. "
     "3. Teste den Beitritt aus einem anderen Netz und starte den Doktor erneut."),
    ("render", "Update the graphics driver (or enable the Microsoft Basic Display Adapter) and restart Windows. "
     "On a VM, add a virtual display adapter.",
     "Grafiktreiber aktualisieren (oder Microsoft-Basis-Anzeigeadapter aktivieren) und Windows neu starten. "
     "In einer VM einen virtuellen Grafikadapter hinzufügen."),
    ("plugin", "Open ShooterGame\\Binaries\\Win64\\ArkApi\\Plugins, rename the failing plugin folder (e.g. add '.off'), "
     "then restart. Check the plugin page for an update for the current ARK version.",
     "Öffne ShooterGame\\Binaries\\Win64\\ArkApi\\Plugins, benenne den fehlerhaften Plugin-Ordner um (z. B. '.off' anhängen) "
     "und starte neu. Prüfe auf der Plugin-Seite, ob es ein Update für die aktuelle ARK-Version gibt."),
    ("map", "Open the server settings and choose the map from the list. For mod maps enter the map name AND its mod ID.",
     "Öffne die Server-Einstellungen und wähle die Karte aus der Liste. Bei Mod-Karten Kartenname UND Mod-ID eintragen."),
    ("crls", "Allow Windows to retrieve the Amazon M02 and M04 revocation lists. Check proxy and firewall access to crl.r2m02.amazontrust.com and crl.r2m04.amazontrust.com, then rerun Doctor.", "Windows muss die Amazon-Sperrlisten M02 und M04 abrufen können. Proxy- und Firewallzugriff auf crl.r2m02.amazontrust.com und crl.r2m04.amazontrust.com prüfen und Doctor erneut starten."),
    ("old_cert", 'Check the issuer and expiry date in certlm.msc. The name alone is no reason to remove a certificate.', 'In certlm.msc Aussteller und Ablaufdatum kontrollieren. Der Name allein ist kein Grund zum Entfernen.'),
    ("cgnat", "Ask your internet provider for a public IPv4 address (often called 'Dual Stack' or 'public IP'), "
     "or use a tunnel service. Friends in your own network can still join.",
     "Frage deinen Internetanbieter nach einer öffentlichen IPv4-Adresse ('Dual Stack' / 'öffentliche IP') oder "
     "nutze einen Tunnel-Dienst. Freunde in deinem eigenen Netzwerk können trotzdem beitreten."),
    ("cpu", "On Proxmox/Hyper-V/VMware set the VM CPU type to 'host' (passthrough). On real hardware the CPU is too old for ASA.",
     "Unter Proxmox/Hyper-V/VMware den VM-CPU-Typ auf 'host' (Passthrough) stellen. Auf echter Hardware ist die CPU zu alt für ASA."),
    ("asaapi", "Rename ShooterGame\\Binaries\\Win64\\version.dll (AsaApi loader) to version.dll.off, start the server, "
     "and update AsaApi when a version for the new ARK build is out.",
     "Benenne ShooterGame\\Binaries\\Win64\\version.dll (AsaApi-Loader) in version.dll.off um, starte den Server und "
     "aktualisiere AsaApi, sobald es eine Version für den neuen ARK-Build gibt."),
)}

# --------------------------------------------------------------------------- bisect messages
B = {k: msg(f"bisect.{k}", en, de) for k, en, de in (
    ("step.vanilla", "Test 1: starting without mods…", "Test 1: Start ohne Mods…"),
    ("step.full", "Starting with all {n} mods to reproduce the crash…", "Start mit allen {n} Mods, um den Absturz nachzustellen…"),
    ("step.half", "Test {i}: starting with {n} of the mods…", "Test {i}: Start mit {n} der Mods…"),
    ("step.stopping", "Stopping the test server…", "Test-Server wird gestoppt…"),
    ("step.finishing", "Disabling the broken mod and starting normally…", "Kaputter Mod wird deaktiviert, normaler Start…"),
    ("found", "Found it: mod {mod} ({name}) makes the server crash. It was disabled.",
     "Gefunden: Mod {mod} ({name}) lässt den Server abstürzen. Er wurde deaktiviert."),
    ("vanilla_fails", "The server crashes even without mods - the cause is not a mod. See the crash explanation.",
     "Der Server stürzt auch ohne Mods ab - die Ursache ist kein Mod. Sieh dir die Absturz-Erklärung an."),
    ("not_reproduced", "With all mods the server started fine this time - no broken mod found.",
     "Mit allen Mods ist der Server diesmal normal gestartet - kein kaputter Mod gefunden."),
    ("combination", "No single mod is broken - the crash comes from a combination of: {mods}.",
     "Kein einzelner Mod ist kaputt - der Absturz kommt von einer Kombination aus: {mods}."),
    ("no_mods", "This server has no active mods.", "Dieser Server hat keine aktiven Mods."),
    ("unsupported", "Your manager version cannot start with a custom mod list.", "Diese Manager-Version kann nicht mit eigener Mod-Liste starten."),
    ("busy", "Another action is running for this server.", "Für diesen Server läuft bereits eine andere Aktion."),
)}


class Ctx:
    """Per-run context for checks (cached lookups)."""

    def __init__(self, doctor: "Doctor", sid: str):
        self.d = doctor
        self.sid = sid
        self.srv = doctor.store.server(sid)
        try:
            self.inst = doctor.store.install(self.srv["install_id"])
        except KeyError:
            self.inst = {}
        self.paths = U.server_paths(doctor.manager, doctor.store, sid)
        self.running = U.is_running(doctor.manager, sid)
        self.rt = U.runtime(doctor.manager, sid)
        self.online = bool(self.rt.get("online_at")) or self.rt.get("phase") == "online"


def _check(cid, status, detail, params=None, fix=None):
    params = params or {}
    title_key = f"doctor.check.{cid}"
    detail_key = detail if "." in detail else f"doctor.{cid}.{detail}"
    fx = None
    if fix:
        action = fix if isinstance(fix, str) else fix[0]
        base = action.split(":", 1)[0]
        fx = {"action": action, "label_key": f"doctor.fix.{base}", "label": U.text(f"doctor.fix.{base}")}
        if base in {"router_help", "check_crls", "remove_old_cert", "fix_map_name", "retry_with_render_fallback", "disable_plugin"}:
            fx.update(safe=False, manual=True)
    return {"id": cid, "status": status, "title_key": title_key, "detail_key": detail_key, "params": params,
            "title": U.text(title_key), "detail": U.text(detail_key, **params), "fix": fx}


def _skip(cid, key="doctor.skip.no_service", **params):
    return _check(cid, "skip", key, params)


# =========================================================================== Windows helpers
def _reg_get(root_name: str, path: str, name: str):
    if not IS_WINDOWS:
        return None
    try:
        import winreg
        root = getattr(winreg, root_name)
        for flag in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, path, 0, winreg.KEY_READ | flag) as k:
                    return winreg.QueryValueEx(k, name)[0]
            except OSError:
                continue
    except Exception:  # noqa: BLE001
        return None
    return None


def _run(cmd: list, timeout: float = 30.0) -> tuple:
    try:
        from . import winproc
        cp = winproc.run_hidden(cmd, timeout=timeout)
        return cp.returncode, (cp.stdout or "") if isinstance(cp.stdout, str) else (cp.stdout or b"").decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        try:
            cp = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return cp.returncode, cp.stdout or ""
        except Exception as e:  # noqa: BLE001
            return -1, str(e)


def _elevated(exe: str, params: str, timeout_ms: int = 600_000) -> Optional[int]:
    from . import winproc
    return winproc.run_elevated(exe, params, wait=True, timeout_ms=timeout_ms)


def vcredist_status() -> dict:
    v15 = _reg_get("HKEY_LOCAL_MACHINE", r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64", "Installed")
    v13 = _reg_get("HKEY_LOCAL_MACHINE", r"SOFTWARE\Microsoft\VisualStudio\12.0\VC\Runtimes\x64", "Installed")
    dx = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "d3dx9_43.dll"
    return {"vc2015_2022": bool(v15), "vc2013": bool(v13), "directx_jun2010": dx.exists()}


def _certutil_sections(store: str) -> str:
    rc, out = _run(["certutil", "-store", store], timeout=40)
    if rc or not out.strip():
        raise OSError(f"certutil -store {store} ({rc})")
    return out


def _amazon_entries(text):
    parts = re.split(r"(?im)^[ \t]*=+\s*([^=\r\n]+?)\s+\d+\s*=+[ \t]*\r?$", text)
    for kind, body in zip(parts[1::2], parts[2::2]):
        kind = kind.casefold()
        if kind in ("crl", "zertifikatsperrliste"):
            field = "Issuer|Aussteller"
        elif kind in ("certificate", "zertifikat"):
            field = "Subject|Antragsteller|Betreff"
        else:
            continue
        match = re.search(rf"(?im)^[ \t]*(?:{field}):[ \t]*CN\s*=\s*Amazon RSA 2048 (M02|M04)(?=[ \t]*(?:,|\r?$))", body)
        if match:
            yield field.startswith("Issuer"), match[1].lower()


def cert_status() -> dict:
    """Amazon Root CA 1 in LocalMachine Root/AuthRoot + r2m02/r2m04 CRLs in Root or CA."""
    root_present = False
    for store in ("ROOT", "AuthRoot"):
        for base in (r"SOFTWARE\Microsoft\SystemCertificates", r"SOFTWARE\Policies\Microsoft\SystemCertificates"):
            if _reg_get("HKEY_LOCAL_MACHINE", base + "\\" + store + "\\Certificates\\" + AMAZON_ROOT_CA1_SHA1, "Blob") is not None:
                root_present = True
    root = _certutil_sections("Root")
    ca = _certutil_sections("CA")
    entries = set(_amazon_entries(root))
    old = (False, "m02") in entries
    entries.update(_amazon_entries(ca))
    crls = {name: (True, name[-3:]) in entries for name in CRL_NAMES}
    if AMAZON_ROOT_CA1_SHA1 in root.replace(" ", "").upper():
        root_present = True
    return {"root_ca1": root_present, "crl": crls, "old_m02_cert": bool(old)}


def is_windows_server() -> bool:
    v = _reg_get("HKEY_LOCAL_MACHINE", r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "InstallationType")
    return bool(v) and "server" in str(v).lower()


def cpu_features() -> dict:
    if IS_WINDOWS:
        try:
            import ctypes
            f = ctypes.windll.kernel32.IsProcessorFeaturePresent
            return {"avx": bool(f(39)), "avx2": bool(f(40)), "known": True}
        except Exception:  # noqa: BLE001
            return {"known": False}
    try:
        flags = Path("/proc/cpuinfo").read_text(errors="replace")
        line = next((ln for ln in flags.splitlines() if ln.startswith("flags")), "")
        fl = set(line.split(":", 1)[-1].split())
        return {"avx": "avx" in fl, "avx2": "avx2" in fl, "known": bool(fl)}
    except OSError:
        return {"known": False}


def _download(url: str, dst: Path, timeout: float = 120.0) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r, open(dst, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    return dst


def _der(data: bytes) -> bytes:
    if b"-----BEGIN CERTIFICATE-----" in data:
        return ssl.PEM_cert_to_DER_cert(data.decode("ascii", "replace"))
    return data


# =========================================================================== Doctor
class Doctor:
    CHECKS = ("installed", "build", "binding", "ports", "firewall", "rcon_guard", "router_udp", "public_ip", "listing", "rcon", "ram", "disk", "cpu",
              "vcredist", "certs", "mods", "session_name", "passwords", "permissions", "recent_crash")

    def __init__(self, manager, store, data_dir: Optional[Path] = None, jobs=None, bus=None, downloader=None,
                 is_windows: Optional[bool] = None):
        from .events import BUS
        from .jobs import JOBS
        self.manager = manager
        self.store = store
        self.data_dir = Path(data_dir) if data_dir else U.data_dir_of(store)
        self.jobs = jobs or JOBS
        self.bus = bus or BUS
        self.download = downloader or _download
        self.is_windows = IS_WINDOWS if is_windows is None else is_windows
        self._last: dict = {}
        self._lock = threading.RLock()
        self.bisect = ModBisect(self)
        self.actions: dict[str, Callable] = {
            "install_server": self._fx_install, "update_server": self._fx_update, "repair_install": self._fx_repair,
            "retry_steamcmd": self._fx_update_plain, "open_firewall": self._fx_firewall,
            "reassign_ports": self._fx_ports, "resolve_port_conflict": self._fx_ports,
            "check_crls": lambda c, a, p, conf: self._manual("crls"),
            "install_amazon_certs": self._fx_certs, "install_prerequisites": self._fx_prereqs,
            "install_xaudio2_redist": self._fx_xaudio, "disable_missing_mods": self._fx_disable_missing,
            "disable_pc_only_mods": self._fx_disable_pc_only, "disable_mod": self._fx_disable_mod,
            "find_broken_mod": self._fx_bisect, "safe_mode_start": self._fx_safe_mode,
            "start_without_asaapi": self._fx_no_asaapi, "restore_last_good_backup": self._fx_restore_good,
            "backup_now": self._fx_backup, "repair_permissions": self._fx_permissions, "cleanup_disk": self._fx_cleanup,
            "run_doctor_visibility": self._fx_doctor, "run_doctor_network": self._fx_doctor,
            "router_help": lambda c, a, p, conf: self._manual("router_udp"),
            "protect_rcon": self._fx_guard,
            "remove_binding": self._fx_binding,
            "set_nobattleye": self._fx_nobattleye, "rewrite_launch_args": self._fx_launch_args,
            "ini_remove_activemapmod": self._fx_ini_activemapmod, "repair_ini_sections": self._fx_ini_sections,
            "sync_winlive_maxplayers": self._fx_sync_maxplayers, "enable_rcon": self._fx_enable_rcon,
            "fix_map_name": lambda c, a, p, conf: self._manual("map", ui="settings"),
            "repair_cluster_dir": self._fx_cluster_dir,
            "retry_with_render_fallback": lambda c, a, p, conf: self._manual("render"),
            "disable_plugin": lambda c, a, p, conf: self._manual("plugin"),
            "remove_old_cert": lambda c, a, p, conf: self._manual("old_cert"),
            "restart_server": self._fx_restart, "start_server": self._fx_start, "reset_watchdog": self._fx_reset_wd,
            "open_backups": lambda c, a, p, conf: {"ok": True, "ui": "backups", "key": R["done"], "text": U.text(R["done"])},
        }

    # ------------------------------------------------------------------ services
    @staticmethod
    def _svc(name):
        from . import services
        return getattr(services, name, None)

    def start(self) -> None:
        self.bisect.start()

    def stop(self) -> None:
        pass

    # ------------------------------------------------------------------ run
    def run(self, sid: str, only: Optional[list] = None):
        self.store.server(sid)
        job = self.jobs.create("doctor", server_id=sid)
        checks = [c for c in self.CHECKS if not only or c in only]

        def fn(job):
            ctx = Ctx(self, sid)
            out = []
            for i, cid in enumerate(checks):
                job.update(progress=100.0 * i / len(checks), step="doctor.step.running",
                           message=U.text("doctor.step.running", check=U.text(f"doctor.check.{cid}")))
                out.append(self.run_check(cid, ctx))
            res = self._summary(sid, out)
            with self._lock:
                self._last[sid] = res
            U.safe(U.atomic_write_json, self.data_dir / "state" / "doctor" / f"{sid}.json", res)
            return res
        return self.jobs.run(job, fn)

    def run_sync(self, sid: str, only: Optional[list] = None) -> dict:
        ctx = Ctx(self, sid)
        out = [self.run_check(c, ctx) for c in self.CHECKS if not only or c in only]
        res = self._summary(sid, out)
        with self._lock:
            self._last[sid] = res
        return res

    def _summary(self, sid: str, checks: list) -> dict:
        cnt = {s: sum(1 for c in checks if c["status"] == s) for s in ("ok", "warn", "fail", "skip")}
        fixes = [c["fix"]["action"] for c in checks if c["fix"] and c["status"] in ("fail", "warn")]
        return {"server_id": sid, "at": time.time(), "checks": checks, "counts": cnt, "fixes": fixes,
                "summary_key": "doctor.summary", "summary_params": cnt, "summary": U.text("doctor.summary", **cnt)}

    def last(self, sid: str) -> Optional[dict]:
        with self._lock:
            r = self._last.get(sid)
        if r is None:
            r = U.read_json(self.data_dir / "state" / "doctor" / f"{sid}.json", default=None)
        return r

    def run_check(self, cid: str, ctx: Ctx) -> dict:
        fn = getattr(self, f"_c_{cid}", None)
        if fn is None:
            return _skip(cid)
        try:
            return fn(ctx)
        except Exception as e:  # noqa: BLE001
            _log.exception("doctor check %s failed", cid)
            return _check(cid, "skip", "doctor.skip.error", {"error": U.redact(str(e))[:160]})

    # ------------------------------------------------------------------ checks
    def _c_installed(self, c: Ctx):
        exe = c.paths.exe
        if exe and Path(exe).is_file():
            return _check("installed", "ok", "ok")
        return _check("installed", "fail", "fail", fix="install_server")

    def _c_build(self, c: Ctx):
        res = None
        for name in ("update_check", "check_update"):
            fn = getattr(self.manager, name, None)
            if callable(fn):
                res = U.safe(U.call_compat, fn, c.srv["install_id"])
                break
        res = res or {}
        installed = res.get("installed") or c.rt.get("buildid") or c.inst.get("buildid")
        latest = res.get("latest") or c.rt.get("latest_buildid")
        ua = res.get("update_available", c.rt.get("update_available"))
        if res.get("pending") or res.get("state_pending") or res.get("needs_repair"):
            return _check("build", "fail", "pending", fix="repair_install")
        if ua is True:
            return _check("build", "fail", "fail", {"installed": installed, "latest": latest}, fix="update_server")
        if ua is False:
            return _check("build", "ok", "ok", {"installed": installed})
        return _check("build", "warn", "unknown")

    def _c_binding(self, c: Ctx):
        from .binding import inspect_binding
        status, ip, cleaned = inspect_binding(c.srv.get("extra_args") or "")
        level = "ok" if status in ("ok", "auto") else "warn" if status in ("unknown", "limited") else "fail"
        result = _check("binding", level, status, {"ip": ip}, fix="remove_binding" if cleaned is not None else None)
        if result["fix"]:
            result["fix"].update(safe=False, confirm=True, confirm_key="doctor.bindingConfirm", params={"ip": ip})
        return result

    def _fx_binding(self, c, a, p, conf):
        from .binding import inspect_binding
        before = c.srv.get("extra_args") or ""
        if not conf:
            return self._fail("binding_retry")
        status, ip, cleaned = inspect_binding(before)
        if status != "stale" or cleaned is None or ip != p.get("ip"):
            return self._fail("binding_retry")

        def apply(s):
            if s.get("extra_args") != before:
                raise U.OpsError(409, "binding_changed", R["binding_retry"])
            s["extra_args"] = cleaned

        self._update_server_cfg(c.sid, apply)
        if c.running:
            self.manager.mark_needs_restart(c.sid)
        return self._ok("done_restart")

    def _c_ports(self, c: Ctx):
        from . import ports as P
        p = c.srv.get("ports") or {}
        if c.running:
            return _check("ports", "ok", "running", {"game": p.get("game"), "rcon": p.get("rcon")})
        probs = P.check_server_ports(c.srv, self.store.servers(), check_bind=True)
        errs = [x for x in probs if x.get("level") == "error"]
        if errs:
            e = errs[0]
            return _check("ports", "fail", "fail", {"problem": U.text(e["key"], **e.get("params", {})),
                                                    "problem_key": e["key"], **e.get("params", {})}, fix="reassign_ports")
        return _check("ports", "ok", "ok", {"game": p.get("game"), "rcon": p.get("rcon")})

    def _c_firewall(self, c: Ctx):
        net = self._svc("network")
        if net is None or not hasattr(net, "firewall_status"):
            return _skip("firewall")
        st = net.firewall_status(c.sid)
        port = st.get("port")
        if not st.get("supported"):
            return _skip("firewall", "doctor.skip.not_windows")
        if st.get("block_rules"):
            return _check("firewall", "fail", "block", {"port": port})
        if st.get("program_rule_present") and st.get("ok", True) is True:
            profiles = st.get("program_rule_profiles") or "?"
            if isinstance(profiles, (list, tuple)):
                profiles = ", ".join(map(str, profiles))
            return _check("firewall", "ok", "program", {"port": port, "profiles": profiles})
        legacy_ok = st.get("rule_present") and st.get("port_ok") is True and st.get("program_ok") is not False
        if st.get("ok", legacy_ok):
            return _check("firewall", "ok", "ok", {"port": port})
        return _check("firewall", "warn", "fail", {"port": port})

    def _c_router_udp(self, c):
        from .binding import inspect_binding
        from .router_check import inspect_port
        if not self.is_windows or getattr(self.manager, "sim", False):
            return _skip("router_udp")
        mode, ip, _ = inspect_binding(c.srv.get("extra_args") or "")
        if mode not in ("auto", "ok"):
            return _skip("router_udp")
        state, params = inspect_port(c.srv["ports"]["game"], ip)
        return _check("router_udp", "ok" if state == "mapped" else "warn", state, params,
                      fix=None if state == "mapped" else "router_help")

    def _c_rcon_guard(self, c):
        from .rcon_guard import guard
        net = self._svc("network")
        if not self.is_windows or not net or net.sim:
            return _skip("rcon_guard")
        port = c.srv["ports"]["rcon"]
        state = guard(net, c.sid, port)
        if state in ("missing", "different"):
            result = _check("rcon_guard", "warn", "missing", {"port": port}, fix="protect_rcon")
            result["fix"].update(safe=False, confirm=True, confirm_key="doctor.guardConfirm", params={"port": port})
            return result
        if state not in ("disabled", "protected"):
            state = "unknown"
        return _check("rcon_guard", "ok" if state == "protected" else "warn", state, {"port": port})

    def _fx_guard(self, c, a, p, conf):
        from .rcon_guard import guard
        net = self._svc("network")
        port = c.srv["ports"]["rcon"]
        if not conf or p.get("port") != port or not self.is_windows or not net or net.sim:
            return self._fail("guard_failed")
        if guard(net, c.sid, port, repair=True) != "protected":
            return self._fail("guard_failed")
        return self._ok("done")

    def _c_public_ip(self, c: Ctx):
        net = self._svc("network")
        if net is None or not hasattr(net, "cgnat_info"):
            return _skip("public_ip")
        info = net.cgnat_info()
        ip = info.get("public_ip")
        if info.get("cgnat"):
            return _check("public_ip", "warn", "warn", {"ip": ip or "?", "manual": U.text(MANUAL["cgnat"])})
        if not ip or info.get("cgnat") is None:
            return _check("public_ip", "warn", "unknown")
        return _check("public_ip", "ok", "ok", {"ip": ip})

    def _c_listing(self, c: Ctx):
        if not (c.running and c.online):
            return _check("listing", "skip", "off")
        net = self._svc("network")
        if net is None or not hasattr(net, "listing"):
            return _skip("listing")
        res = net.listing(c.sid)
        if res.get("listed"):
            return _check("listing", "ok", "ok")
        online_for = time.time() - float(c.rt.get("online_at") or time.time())
        if res.get("listed") is None or not res.get("public_ip"):
            return _check("listing", "warn", "unverified")
        if online_for < 600:
            return _check("listing", "warn", "wait")
        return _check("listing", "warn", "search_locked" if c.srv.get("server_password") else "search_open")

    def _c_rcon(self, c: Ctx):
        port = (c.srv.get("ports") or {}).get("rcon")
        if not c.running:
            return _check("rcon", "skip", "off", {"port": port})
        try:
            self.manager.rcon(c.sid, "ListPlayers", timeout=8.0)
            return _check("rcon", "ok", "ok", {"port": port})
        except Exception:  # noqa: BLE001
            return _check("rcon", "fail", "fail", {"port": port}, fix="enable_rcon")

    def _c_ram(self, c: Ctx):
        try:
            from . import winproc
            sm = winproc.system_metrics()
        except Exception:  # noqa: BLE001
            sm = {}
        total = int(sm.get("ram_total_mb") or 0)
        if not total:
            return _skip("ram")
        used = int(sm.get("ram_used_mb") or 0)
        mp = U.effective_map(c.srv)
        need = 20 if (mp in BIG_MAPS or mp not in OFFICIAL_MAPS) else 12
        free_gb = round((total - used) / 1024, 1)
        if c.running:
            free_gb = round(free_gb + int(c.rt.get("ram_mb") or 0) / 1024, 1)
        params = {"total_gb": round(total / 1024), "free_gb": free_gb, "map": mp, "need_gb": need}
        if total < 15 * 1024:
            return _check("ram", "fail", "fail", params)
        if free_gb < need:
            return _check("ram", "warn", "warn", params)
        return _check("ram", "ok", "ok", params)

    def _c_disk(self, c: Ctx):
        root = c.paths.root
        if not root:
            return _skip("disk")
        p = Path(root)
        while not p.exists() and p.parent != p:
            p = p.parent
        free_gb = round(shutil.disk_usage(str(p)).free / 1024 ** 3, 1)
        if free_gb < 3:
            return _check("disk", "fail", "fail", {"free_gb": free_gb}, fix="cleanup_disk")
        if free_gb < 30:
            return _check("disk", "warn", "warn", {"free_gb": free_gb}, fix="cleanup_disk")
        return _check("disk", "ok", "ok", {"free_gb": free_gb})

    def _c_cpu(self, c: Ctx):
        f = cpu_features()
        lc = (U.safe(getattr(self._svc("watchdog"), "last_crash", lambda s: None), c.sid) or {})
        if lc.get("exit_hex") == "0xC000001D" or (f.get("known") and not f.get("avx")):
            return _check("cpu", "fail", "fail", {"manual": U.text(MANUAL["cpu"])})
        if f.get("known") and not f.get("avx2"):
            return _check("cpu", "warn", "warn")
        cores = os.cpu_count() or 0
        if cores and cores < 4:
            return _check("cpu", "warn", "cores", {"cores": cores})
        if not f.get("known"):
            return _skip("cpu")
        return _check("cpu", "ok", "ok")

    def _c_vcredist(self, c: Ctx):
        if not self.is_windows:
            return _check("vcredist", "skip", "doctor.skip.not_windows")
        st = vcredist_status()
        missing = [n for k, n in (("vc2015_2022", "Visual C++ 2015-2022 x64"), ("vc2013", "Visual C++ 2013 x64"),
                                  ("directx_jun2010", "DirectX June 2010")) if not st.get(k)]
        if missing:
            return _check("vcredist", "fail", "fail", {"missing": ", ".join(missing)}, fix="install_prerequisites")
        return _check("vcredist", "ok", "ok")

    def _c_certs(self, c: Ctx):
        if not self.is_windows:
            return _check("certs", "skip", "doctor.skip.not_windows")
        st = cert_status()
        missing = (["Amazon Root CA 1"] if not st["root_ca1"] else []) + \
                  [f"{k}.crl" for k, v in st["crl"].items() if not v]
        if not missing:
            # A subject name alone proves neither expiry nor a broken trust chain.
            return _check("certs", "ok", "old" if st.get("old_m02_cert") else "ok")
        severity = "fail" if not st["root_ca1"] or is_windows_server() else "warn"
        return _check("certs", severity, severity,
                      {"missing": ", ".join(missing)}, fix="install_amazon_certs" if not st["root_ca1"] else "check_crls")

    def _c_mods(self, c: Ctx):
        active = [m for m in c.srv.get("mods") or [] if not isinstance(m, dict) or m.get("enabled", True)]
        if not active:
            return _check("mods", "ok", "none")
        mods = self._svc("mods")
        if mods is None or not hasattr(mods, "validate"):
            return _skip("mods")
        v = mods.validate(c.srv, lookup=True)
        issues = v.get("issues") or []
        errs = [i for i in issues if i.get("level") == "error"]
        warns = [i for i in issues if i.get("level") == "warn"]
        def txt(i):
            return U.text(i["key"], **(i.get("params") or {})) if i.get("key") in U.MESSAGES else i.get("text", i.get("key"))
        if errs:
            notfound = any("not_found" in str(i.get("key")) or "not_asa" in str(i.get("key")) for i in errs)
            return _check("mods", "fail", "fail", {"problem": txt(errs[0]), "issues": issues},
                          fix="disable_missing_mods" if notfound else None)
        if warns:
            pc = any("crossplay" in str(i.get("key")) for i in warns)
            return _check("mods", "warn", "warn", {"problem": txt(warns[0]), "issues": issues},
                          fix="disable_pc_only_mods" if pc else None)
        return _check("mods", "ok", "ok", {"n": len(active)})

    def _c_session_name(self, c: Ctx):
        name = str(c.srv.get("session_name") or c.srv.get("name") or "")
        if any(ch in name for ch in '?"\r\n'):
            return _check("session_name", "fail", "fail", {"name": name})
        if not re.fullmatch(r"[A-Za-z0-9 _\-.:!'#&()\[\]|+äöüÄÖÜß]*", name) or name != name.strip():
            return _check("session_name", "warn", "warn", {"name": name})
        if len(name) > 63:
            return _check("session_name", "warn", "long", {"name": name, "n": len(name)})
        return _check("session_name", "ok", "ok", {"name": name})

    def _c_passwords(self, c: Ctx):
        pw = str(c.srv.get("server_password") or "")
        admin = str(c.inst.get("admin_password") or "")
        if pw and admin and pw == admin:
            return _check("passwords", "fail", "same")
        if admin and len(admin) < 8:
            return _check("passwords", "warn", "weak")
        if pw and not re.fullmatch(r"[A-Za-z0-9]+", pw):
            return _check("passwords", "warn", "chars")
        return _check("passwords", "ok", "ok")

    def _c_permissions(self, c: Ctx):
        saved = c.paths.saved
        if not saved or not Path(saved).exists():
            return _skip("permissions")
        probe = Path(saved) / f".asm-write-test-{os.getpid()}"
        try:
            probe.write_text("ok", encoding="ascii")
            probe.unlink()
            return _check("permissions", "ok", "ok")
        except OSError:
            return _check("permissions", "fail", "fail", {"path": str(saved)}, fix="repair_permissions")

    def _c_recent_crash(self, c: Ctx):
        wd = self._svc("watchdog")
        if wd is None:
            return _skip("recent_crash")
        st = U.safe(wd.status, c.sid, default={}) or {}
        lc = U.safe(wd.last_crash, c.sid)
        if st.get("suspended"):
            fix = (lc or {}).get("auto_fix") or ((lc or {}).get("suggest")) or "reset_watchdog"
            return _check("recent_crash", "fail", "suspended", {"title": (lc or {}).get("title") or ""}, fix=fix)
        if lc and time.time() - float(lc.get("at") or 0) < 24 * 3600:
            fix = lc.get("suggest") or lc.get("auto_fix")
            return _check("recent_crash", "warn", "warn", {"title": lc.get("title") or lc.get("exit_hex") or "?"}, fix=fix)
        return _check("recent_crash", "ok", "ok")

    # ------------------------------------------------------------------ fixes
    def fix(self, sid: str, action: str, confirm: bool = False, params: Optional[dict] = None) -> dict:
        self.store.server(sid)
        action = str(action or "")
        base, _, arg = action.partition(":")
        fn = self.actions.get(base)
        if fn is None:
            raise U.OpsError(400, "unknown_fix", R["unknown_action"], action=action)
        p = dict(params or {})
        if arg:
            p.setdefault("arg", arg)
        ctx = Ctx(self, sid)
        res = fn(ctx, action, p, confirm)
        res.setdefault("action", action)
        return res

    def _ok(self, key="done", job=None, **params) -> dict:
        k = R[key]
        out = {"ok": True, "key": k, "text": U.text(k, **params), "params": params}
        if job is not None:
            out["job"] = U.job_dict(job)
        if key in ("done_restart", "mods_disabled"):
            out["restart_required"] = True
        return out

    def _fail(self, key, **params) -> dict:
        k = R[key]
        return {"ok": False, "key": k, "text": U.text(k, **params), "params": params}

    def _manual(self, which: str, ui: Optional[str] = None) -> dict:
        out = {"ok": False, "manual": True, "key": R["manual"], "text": U.text(R["manual"]),
               "steps_key": MANUAL[which], "steps": [U.text(MANUAL[which])],
               "steps_de": [U.text(MANUAL[which], "de")]}
        if ui:
            out["ui"] = ui
        return out

    def _require_stopped(self, c: Ctx) -> Optional[dict]:
        return self._fail("stop_first") if c.running else None

    def _update_server_cfg(self, sid: str, fn) -> None:
        from .config_store import find

        def upd(cfg):
            fn(find(cfg, "servers", sid))
        self.store.update(upd, changed=["servers"])

    def _job_from_fn(self, kind: str, sid: str, fn) -> dict:
        job = self.jobs.create(kind, server_id=sid)
        self.jobs.run(job, fn)
        return self._ok("started", job=job)

    # -- manager delegations
    def _fx_install(self, c, a, p, conf):
        return self._ok("started", job=self.manager.install(c.srv["install_id"]))

    def _fx_update(self, c, a, p, conf):
        fn = getattr(self.manager, "autopilot_update", None) if c.running else None
        if fn is not None:
            return self._ok("started", job=U.call_compat(fn, c.srv["install_id"], reason="doctor"))
        return self._fx_update_plain(c, a, p, conf)

    def _fx_update_plain(self, c, a, p, conf):
        return self._ok("started", job=U.call_compat(self.manager.update, c.srv["install_id"], reason="doctor"))

    def _fx_repair(self, c, a, p, conf):
        if c.running:
            cd = int((c.srv.get("auto_update") or {}).get("countdown_min") or 5)
            return self._ok("started", job=U.call_compat(self.manager.update, c.srv["install_id"], countdown_min=cd,
                                                          validate=True, reason="repair"))
        return self._ok("started", job=U.call_compat(self.manager.update, c.srv["install_id"], validate=True, reason="repair"))

    def _fx_restart(self, c, a, p, conf):
        if not c.running:
            return self._fx_start(c, a, p, conf)
        cd = int(p.get("countdown_min", 5 if U.player_count(self.manager, c.sid) else 0))
        return self._ok("started", job=U.call_compat(self.manager.restart, c.sid, countdown_min=cd, reason="doctor"))

    def _fx_start(self, c, a, p, conf):
        return self._ok("started", job=U.call_compat(self.manager.start, c.sid, reason="doctor"))

    def _start_supports(self, kw: str) -> bool:
        import inspect
        try:
            return kw in inspect.signature(self.manager.start).parameters
        except (TypeError, ValueError):
            return False

    def _fx_safe_mode(self, c, a, p, conf):
        if not self._start_supports("safe_mode"):
            return self._fail("not_supported")
        if c.running:
            sj = U.call_compat(self.manager.stop, c.sid, countdown_min=int(p.get("countdown_min", 0)), reason="safe_mode")
            U.wait_job(sj, 600)
        return self._ok("started", job=self.manager.start(c.sid, reason="safe_mode", safe_mode=True))

    def _fx_no_asaapi(self, c, a, p, conf):
        import inspect
        try:
            params = inspect.signature(self.manager.start).parameters
        except (TypeError, ValueError):
            params = {}
        for kw in ("asaapi", "use_asaapi", "plugins"):
            if kw in params:
                if c.running:
                    U.wait_job(U.call_compat(self.manager.stop, c.sid, reason="no_asaapi"), 600)
                return self._ok("started", job=self.manager.start(c.sid, reason="no_asaapi", **{kw: False}))
        if "safe_mode" in params:                       # safe mode also skips plugins
            return self._fx_safe_mode(c, a, p, conf)
        return self._manual("asaapi")

    def _fx_reset_wd(self, c, a, p, conf):
        wd = self._svc("watchdog")
        if wd is None:
            return self._fail("not_supported")
        wd.reset(c.sid)
        return self._ok("done")

    def _fx_firewall(self, c, a, p, conf):
        net = self._svc("network")
        if net is None or not hasattr(net, "firewall_job"):
            return self._fail("not_supported")
        return self._ok("started", job=net.firewall_job(c.sid))

    def _fx_doctor(self, c, a, p, conf):
        only = None
        if a.startswith("run_doctor_visibility"):
            only = ["installed", "build", "binding", "ports", "firewall", "rcon_guard", "router_udp", "public_ip", "listing", "certs", "mods"]
        elif a.startswith("run_doctor_network"):
            only = ["binding", "ports", "firewall", "rcon_guard", "router_udp", "public_ip", "listing"]
        return self._ok("started", job=self.run(c.sid, only))

    def _fx_backup(self, c, a, p, conf):
        bk = self._svc("backups")
        if bk is None:
            return self._fail("not_supported")
        return self._ok("started", job=bk.create(c.sid, label="manual", reason="doctor"))

    # -- config edits
    def _fx_ports(self, c, a, p, conf):
        r = self._require_stopped(c)
        if r:
            return r
        from . import ports as P
        new = P.suggest(self.store.servers(), exclude_sid=c.sid, check_bind=True)
        self._update_server_cfg(c.sid, lambda s: s.__setitem__("ports", {"game": new["game"], "rcon": new["rcon"]}))
        return self._ok("ports_changed", **new)

    def _fx_nobattleye(self, c, a, p, conf):
        self._update_server_cfg(c.sid, lambda s: s.__setitem__("battleye", False))
        return self._ok("done_restart")

    def _fx_launch_args(self, c, a, p, conf):
        bad = re.compile(r"(?i)(?:^|\s)(?:-crossplay|-PublicIPForEpic|-epiconly)\b|\?(?:QueryPort|Port)=\d+|"
                         r"\+?workshop_download_item\s+\d+\s+\d+")

        def fn(s):
            s["extra_args"] = re.sub(r"\s{2,}", " ", bad.sub(" ", s.get("extra_args") or "")).strip()
        before = c.srv.get("extra_args") or ""
        self._update_server_cfg(c.sid, fn)
        after = self.store.server(c.sid).get("extra_args") or ""
        return self._ok("done_restart" if before != after else "nothing")

    def _disable_mods(self, sid: str, ids: list) -> list:
        ids = {str(i) for i in ids}
        changed = []

        def fn(s):
            for m in s.get("mods") or []:
                if isinstance(m, dict) and str(m.get("id")) in ids and m.get("enabled", True):
                    m["enabled"] = False
                    changed.append(str(m["id"]))
        self._update_server_cfg(sid, fn)
        return changed

    def _mod_issue_ids(self, c: Ctx, kinds: tuple) -> list:
        mods = self._svc("mods")
        if mods is None:
            return []
        v = U.safe(mods.validate, c.srv, lookup=True, default={}) or {}
        out = []
        for i in v.get("issues") or []:
            if any(k in str(i.get("key")) for k in kinds):
                mid = (i.get("params") or {}).get("id") or i.get("mod_id")
                if mid:
                    out.append(str(mid))
        return out

    def _fx_disable_missing(self, c, a, p, conf):
        ids = self._mod_issue_ids(c, ("not_found", "not_asa"))
        enabled = {str(m.get("id")) for m in c.srv.get("mods") or [] if isinstance(m, dict) and m.get("enabled", True)}
        for line in p.get("evidence") or []:                        # mod ids quoted in the log lines
            ids += [x for x in re.findall(r"\d{5,8}", str(line)) if x in enabled]
        ids = [i for i in dict.fromkeys(ids) if i in enabled]
        if not ids:
            return self._fail("no_mods_found")
        return self._ok("mods_disabled", mods=", ".join(self._disable_mods(c.sid, ids)))

    def _fx_disable_pc_only(self, c, a, p, conf):
        ids = self._mod_issue_ids(c, ("crossplay",))
        if not ids:
            return self._fail("no_mods_found")
        return self._ok("mods_disabled", mods=", ".join(self._disable_mods(c.sid, ids)))

    def _fx_disable_mod(self, c, a, p, conf):
        mid = str(p.get("arg") or p.get("mod_id") or "")
        if not mid.isdigit():
            return self._fail("no_mods_found")
        done = self._disable_mods(c.sid, [mid])
        return self._ok("mods_disabled", mods=", ".join(done)) if done else self._fail("nothing")

    def _fx_sync_maxplayers(self, c, a, p, conf):
        gus = c.paths.gus_ini
        m = None
        if gus and Path(gus).is_file():
            m = re.search(r"(?im)^\s*MaxPlayers\s*=\s*(\d+)", _read_text(Path(gus))[0])
        if not m:
            return self._fail("nothing")
        n = max(1, min(255, int(m.group(1))))
        self._update_server_cfg(c.sid, lambda s: s.__setitem__("player_slots", n))
        return self._ok("done_restart")

    def _fx_enable_rcon(self, c, a, p, conf):
        U.safe(getattr(self.manager, "apply_config", lambda s: []), c.sid)
        if c.running:
            return self._fx_restart(c, a, p, conf)
        return self._ok("done")

    # -- INI edits (only while stopped: the server rewrites GUS on shutdown)
    def _edit_gus(self, c: Ctx, edit) -> dict:
        r = self._require_stopped(c)
        if r:
            return r
        gus = c.paths.gus_ini
        if not gus or not Path(gus).is_file():
            return self._fail("nothing")
        text, enc, bom = _read_text(Path(gus))
        new = edit(text)
        if new == text:
            return self._fail("nothing")
        hist = self.data_dir / "state" / "ini_history" / c.srv.get("install_id", "x")
        hist.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gus, hist / f"GameUserSettings.{time.strftime('%Y%m%d-%H%M%S')}.doctor.ini")
        _write_text(Path(gus), new, enc, bom)
        return self._ok("done")

    def _fx_ini_activemapmod(self, c, a, p, conf):
        return self._edit_gus(c, lambda t: re.sub(r"(?im)^[ \t]*ActiveMapMods?[ \t]*=[ \t]*0[ \t]*\r?\n?", "", t))

    def _fx_ini_sections(self, c, a, p, conf):
        def edit(t: str) -> str:
            nl = "\r\n" if "\r\n" in t else "\n"
            lines = t.split(nl)
            first = next((i for i, ln in enumerate(lines) if ln.strip().startswith("[")), len(lines))
            pre = [ln for ln in lines[:first] if "=" in ln and not ln.strip().startswith((";", "#"))]
            if not pre:
                return t
            rest = [ln for ln in lines[:first] if ln not in pre] + lines[first:]
            sess = [ln for ln in pre if ln.split("=", 1)[0].strip().lower() == "sessionname"]
            serv = [ln for ln in pre if ln not in sess and ln.split("=", 1)[0].strip().lower() != "maxplayers"]
            out = list(rest)
            for section, keys in (("[ServerSettings]", serv), ("[SessionSettings]", sess)):
                if not keys:
                    continue
                idx = next((i for i, ln in enumerate(out) if ln.strip().lower() == section.lower()), None)
                existing = {ln.split("=", 1)[0].strip().lower() for ln in out if "=" in ln}
                add = [k for k in keys if k.split("=", 1)[0].strip().lower() not in existing]
                if idx is None:
                    out += [section] + add
                else:
                    out[idx + 1:idx + 1] = add
            return nl.join(out)
        return self._edit_gus(c, edit)

    # -- filesystem
    def _fx_cluster_dir(self, c, a, p, conf):
        if not c.srv.get("cluster_id"):
            return self._fail("nothing")
        cl = self.store.cluster(c.srv["cluster_id"])
        d = Path(cl.get("dir") or "") / str(cl.get("cluster_id") or "")
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".asm-write-test"
            probe.write_text("ok", encoding="ascii")
            probe.unlink()
            return self._ok("done_restart")
        except OSError:
            return self._fx_permissions(c, a, {"path": str(d.parent)}, conf)

    def _fx_permissions(self, c, a, p, conf):
        if not self.is_windows:
            return self._fail("windows_only")
        target = p.get("path") or str(c.paths.saved or c.paths.root or "")
        if not target:
            return self._fail("nothing")

        def fn(job):
            from .jobs import JobFailed
            code = _elevated("icacls", f'"{target}" /grant *S-1-5-32-545:(OI)(CI)M /T /C /Q')
            if code is None:
                raise JobFailed(U.text(R["uac_cancelled"]), R["uac_cancelled"])
            if code != 0:
                raise JobFailed(U.text(R["install_failed"], code=code), R["install_failed"], code=code)
            return {"path": target}
        return self._job_from_fn("doctor", c.sid, fn)

    def _fx_cleanup(self, c, a, p, conf):
        freed = 0
        bk = self._svc("backups")
        if bk is not None:
            for s in self.store.servers():
                try:
                    from .backups import apply_retention
                    for b in apply_retention(bk.config_for(s["id"])):
                        freed += b.size
                except Exception:  # noqa: BLE001
                    pass
        cr = self.data_dir / "crash_reports"
        if cr.is_dir():
            for sdir in cr.iterdir():
                reports = sorted([x for x in sdir.iterdir() if x.is_dir()], key=lambda x: x.name, reverse=True)
                for old in reports[5:]:
                    freed += sum(f.stat().st_size for f in old.rglob("*") if f.is_file())
                    shutil.rmtree(old, ignore_errors=True)
        dl = Path(c.paths.root or "") / "steamapps" / "downloading"
        if c.paths.root and dl.is_dir() and not U.is_busy(self.manager, c.sid) and not c.running:
            freed += sum(f.stat().st_size for f in dl.rglob("*") if f.is_file())
            shutil.rmtree(dl, ignore_errors=True)
        return self._ok("freed", mb=round(freed / 1024 ** 2))

    def _fx_restore_good(self, c, a, p, conf):
        bk = self._svc("backups")
        if bk is None:
            return self._fail("not_supported")
        from .backups import read_manifest_safe
        best = None
        for b in bk.list(c.sid)["backups"]:
            if b.get("label") == "pre-restore" or b.get("invalid"):
                continue
            _sid, path = bk.resolve(b["id"])
            m = read_manifest_safe(path) or {}
            checks = [f.get("check") for f in m.get("files", []) if str(f.get("path", "")).endswith(".ark")]
            if checks and all(ch in ("sqlite-ok", "not-sqlite") for ch in checks):
                best = b
                break
        if best is None:
            return self._fail("no_good_backup")
        if not conf:
            k = R["needs_confirm"]
            return {"ok": False, "needs_confirm": True, "key": k, "text": U.text(k, created=best["created"]),
                    "params": {"created": best["created"]}, "backup": best}
        return self._ok("started", job=bk.restore(best["id"], stop=True, countdown_min=int(p.get("countdown_min", 0))))

    # -- downloads + elevated installers
    def _fx_certs(self, c, a, p, conf):
        if not self.is_windows:
            return self._fail("windows_only")
        try:
            status = cert_status()
        except OSError:
            return self._fail("store_unreadable")
        if status["root_ca1"]:
            return self._ok("already_present") if all(status["crl"].values()) else self._manual("crls")

        def fn(job):
            from .jobs import JobFailed
            job.update(progress=5, step="doctor.fix.install_amazon_certs", message="Downloading Amazon Root CA 1")
            try:
                with tempfile.TemporaryDirectory(dir=self.data_dir) as tmp:
                    cer = self.download(AMAZON_ROOT_CA1_URL, Path(tmp) / "AmazonRootCA1.cer")
                    der = _der(cer.read_bytes())
            except Exception as e:
                raise JobFailed(U.text(R["download_failed"], error=str(e)[:120]), R["download_failed"], error=str(e)[:120])
            if hashlib.sha1(der).hexdigest().upper() != AMAZON_ROOT_CA1_SHA1:
                raise JobFailed(U.text(R["verify_failed"]), R["verify_failed"])
            # Pass only pinned bytes across UAC. Never reopen a user-writable file as admin.
            payload = base64.b64encode(der).decode("ascii")
            script = (
                "$ErrorActionPreference='Stop';"
                f"$bytes=[Convert]::FromBase64String('{payload}');"
                "$cert=[System.Security.Cryptography.X509Certificates.X509Certificate2]::new($bytes);"
                f"if ($cert.Thumbprint -ne '{AMAZON_ROOT_CA1_SHA1}') {{ exit 1 }};"
                "$store=[System.Security.Cryptography.X509Certificates.X509Store]::new('Root','LocalMachine');"
                "$store.Open('ReadWrite');try {$store.Add($cert)} finally {$store.Close()}"
            )
            encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
            exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            code = _elevated(str(exe), "-NoProfile -NonInteractive -EncodedCommand " + encoded)
            if code is None:
                raise JobFailed(U.text(R["uac_cancelled"]), R["uac_cancelled"])
            if code != 0:
                raise JobFailed(U.text(R["install_failed"], code=code), R["install_failed"], code=code)
            try:
                after = cert_status()
            except OSError:
                raise JobFailed(U.text(R["store_unreadable"]), R["store_unreadable"])
            if not after["root_ca1"]:
                raise JobFailed(U.text(R["root_missing"]), R["root_missing"])
            if not all(after["crl"].values()):
                raise JobFailed(U.text(R["crls_missing"]), R["crls_missing"])
            return {"installed": ["AmazonRootCA1"], "restart_required": True}
        return self._job_from_fn("doctor", c.sid, fn)

    def _fx_prereqs(self, c, a, p, conf):
        if not self.is_windows:
            return self._fail("windows_only")
        d = self.data_dir / "state" / "prereqs"

        def fn(job):
            from .jobs import JobFailed
            st = vcredist_status()
            todo = []
            if not st["vc2015_2022"]:
                todo.append(("vc_redist_2015_2022.x64.exe", VCREDIST_2015_URL, "/install /quiet /norestart"))
            if not st["vc2013"]:
                todo.append(("vcredist_2013_x64.exe", VCREDIST_2013_URL, "/install /quiet /norestart"))
            dx = not st["directx_jun2010"]
            if not todo and not dx:
                return {"installed": []}
            files = []
            try:
                for i, (name, url, args) in enumerate(todo):
                    job.update(progress=10 + 20 * i, message=f"Downloading {name}")
                    files.append((self.download(url, d / name), args))
                if dx:
                    job.update(progress=50, message="Downloading DirectX June 2010")
                    dxe = self.download(DIRECTX_JUN2010_URL, d / "directx_Jun2010_redist.exe")
            except Exception as e:  # noqa: BLE001
                raise JobFailed(U.text(R["download_failed"], error=str(e)[:120]), R["download_failed"], error=str(e)[:120])
            cmds = [f'"{f}" {args}' for f, args in files]
            if dx:
                ext = d / "dx"
                cmds += [f'"{dxe}" /Q /T:"{ext}"', f'"{ext / "DXSETUP.exe"}" /silent']
            job.update(progress=70, message="Installing (Windows admin prompt)")
            code = _elevated("cmd.exe", "/c " + " & ".join(cmds), timeout_ms=1_200_000)
            if code is None:
                raise JobFailed(U.text(R["uac_cancelled"]), R["uac_cancelled"])
            if code not in (0, 1638, 3010):              # 1638 = newer already installed, 3010 = reboot required
                raise JobFailed(U.text(R["install_failed"], code=code), R["install_failed"], code=code)
            return {"installed": [f.name for f, _ in files] + (["DirectX June 2010"] if dx else []),
                    "reboot_required": code == 3010}
        return self._job_from_fn("doctor", c.sid, fn)

    def _fx_xaudio(self, c, a, p, conf):
        root = c.paths.root
        if not root:
            return self._fail("nothing")
        target = Path(root) / "ShooterGame" / "Binaries" / "Win64" / "RedpointEOS" / "x64"

        def fn(job):
            from .jobs import JobFailed
            try:
                pkg = self.download(XAUDIO_NUGET_URL, self.data_dir / "state" / "prereqs" / "xaudio2redist.nupkg")
                with zipfile.ZipFile(pkg) as z:
                    cands = [n for n in z.namelist() if n.lower().endswith("x64/xaudio2_9redist.dll")
                             and "release" in n.lower()] or \
                            [n for n in z.namelist() if n.lower().endswith("x64/xaudio2_9redist.dll")]
                    if not cands:
                        raise JobFailed(U.text(R["download_failed"], error="dll not in package"), R["download_failed"],
                                        error="dll not in package")
                    data = z.read(cands[0])
            except JobFailed:
                raise
            except Exception as e:  # noqa: BLE001
                raise JobFailed(U.text(R["download_failed"], error=str(e)[:120]), R["download_failed"], error=str(e)[:120])
            target.mkdir(parents=True, exist_ok=True)
            (target / "xaudio2_9redist.dll").write_bytes(data)
            return {"path": str(target / "xaudio2_9redist.dll")}
        return self._job_from_fn("doctor", c.sid, fn)

    def _fx_bisect(self, c, a, p, conf):
        return self._ok("started", job=self.bisect.run(c.sid))


def _read_text(p: Path) -> tuple:
    raw = p.read_bytes()
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", "replace"), "utf-16-le", b"\xff\xfe"
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "replace"), "utf-8", b"\xef\xbb\xbf"
    return raw.decode("utf-8", "replace"), "utf-8", b""


def _write_text(p: Path, text: str, enc: str, bom: bytes) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(bom + text.encode(enc))
    os.replace(tmp, p)


# =========================================================================== mod bisect
class ModBisect:
    """Finds the mod that makes the server crash on start: vanilla test, full test, then halves.

    Each test: start(sid, reason="mod_bisect", mods_override=[...]) -> wait for 'ready' and `stable_s` uptime
    (= pass) or a crash / timeout (= fail) -> stop. The watchdog is paused meanwhile. The culprit is disabled
    in the config and the server is started normally at the end."""

    def __init__(self, doctor: Doctor, ready_timeout_s: float = 25 * 60, stable_s: float = 90.0, poll_s: float = 2.0):
        self.d = doctor
        self.ready_timeout_s = ready_timeout_s
        self.stable_s = stable_s
        self.poll_s = poll_s
        self._waiters: dict = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        for ev in ("ready", "crashed", "stopped"):
            U.manager_on(self.d.manager, ev, lambda sid, info, _ev=ev: self._signal(sid, _ev))

    def _signal(self, sid: str, ev: str) -> None:
        with self._lock:
            w = self._waiters.get(sid)
        if w is not None:
            w["events"].append(ev)
            w["flag"].set()

    def run(self, sid: str):
        srv = self.d.store.server(sid)
        mods = [str(m.get("id")) for m in srv.get("mods") or [] if isinstance(m, dict) and m.get("enabled", True)]
        if not mods:
            raise U.OpsError(409, "no_mods", B["no_mods"])
        if not self.d._start_supports("mods_override"):
            raise U.OpsError(501, "not_supported", B["unsupported"])
        with self._lock:
            if sid in self._waiters:
                raise U.OpsError(409, "busy", B["busy"])
            self._waiters[sid] = {"events": [], "flag": threading.Event()}
        job = self.d.jobs.create("mod_bisect", server_id=sid, cancellable=True)

        def fn(job):
            wd = self.d._svc("watchdog")
            if wd is not None:
                U.safe(wd.pause, sid, "mod_bisect")
            try:
                return self._bisect(job, sid, mods)
            finally:
                with self._lock:
                    self._waiters.pop(sid, None)
                if wd is not None:
                    U.safe(wd.resume, sid)
                    U.safe(wd.reset, sid)
        return self.d.jobs.run(job, fn)

    def _test(self, job, sid: str, subset: list, step_key: str, **params) -> bool:
        job.check_cancel()
        job.update(step=step_key, message=U.text(step_key, **params))
        self._stop(sid)
        with self._lock:
            w = self._waiters[sid]
            w["events"].clear()
            w["flag"].clear()
        sj = self.d.manager.start(sid, reason="mod_bisect", mods_override=list(subset))
        deadline = time.time() + self.ready_timeout_s
        ready_at = None
        result = None
        while result is None:
            job.check_cancel()
            w["flag"].wait(self.poll_s)
            w["flag"].clear()
            evs = list(w["events"])
            if "crashed" in evs or ("stopped" in evs and ready_at is None):
                result = False
            elif ready_at is None and ("ready" in evs or U.runtime(self.d.manager, sid).get("online_at")):
                ready_at = time.time()
            elif getattr(sj, "state", None) == "failed" and not U.is_running(self.d.manager, sid):
                result = False
            if result is None and ready_at is not None and time.time() - ready_at >= self.stable_s:
                result = True
            if result is None and ready_at is None and time.time() > deadline:
                result = False
            if result is None and "crashed" not in evs and ready_at is not None and not U.is_running(self.d.manager, sid):
                result = False
        self._stop(sid)
        return result

    def _stop(self, sid: str) -> None:
        if U.is_running(self.d.manager, sid):
            job = self.d.manager.stop(sid, countdown_min=0, reason="mod_bisect", backup=False)
            U.wait_job(job, 600)

    def _bisect(self, job, sid: str, mods: list) -> dict:
        from .jobs import JobFailed
        name = {}
        mods_svc = self.d._svc("mods")
        n_tests = 0

        def test(subset, key, **params):
            nonlocal n_tests
            n_tests += 1
            job.update(progress=min(95.0, n_tests * 100.0 / (2 * max(1, len(mods)).bit_length() + 3)))
            return self._test(job, sid, subset, key, **params)

        if not test([], B["step.vanilla"]):
            raise JobFailed(U.text(B["vanilla_fails"]), B["vanilla_fails"])
        if test(mods, B["step.full"], n=len(mods)):
            return {"culprit": None, "key": B["not_reproduced"], "text": U.text(B["not_reproduced"]), "tests": n_tests}
        cand = list(mods)
        i = 2
        while len(cand) > 1:
            i += 1
            half = cand[: len(cand) // 2]
            rest = cand[len(cand) // 2:]
            if not test(half, B["step.half"], i=i, n=len(half)):
                cand = half
                continue
            i += 1
            if not test(rest, B["step.half"], i=i, n=len(rest)):
                cand = rest
                continue
            mods_txt = ", ".join(cand)
            return {"culprit": None, "combination": cand, "key": B["combination"],
                    "text": U.text(B["combination"], mods=mods_txt), "tests": n_tests}
        culprit = cand[0]
        if mods_svc is not None:
            info = U.safe(mods_svc.info, [culprit], default=[]) or []
            if info:
                name[culprit] = info[0].get("name")
        job.update(progress=97, step=B["step.finishing"], message=U.text(B["step.finishing"]))
        self.d._disable_mods(sid, [culprit])
        U.safe(U.call_compat, self.d.manager.start, sid, reason="mod_bisect_done")
        txt = U.text(B["found"], mod=culprit, name=name.get(culprit) or culprit)
        self.d.bus.publish("toast", {"level": "success", "key": B["found"], "text": txt,
                                     "params": {"mod": culprit, "name": name.get(culprit) or culprit}}, sid)
        return {"culprit": culprit, "name": name.get(culprit), "key": B["found"], "text": txt, "tests": n_tests}
