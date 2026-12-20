# SpawnItems ARK Server Studio

**[English ↓](#english)** · [Deutsche Anleitung](#schnellstart-in-3-schritten) · [Changelog](CHANGELOG.md)

### Deine Welt. Deine Regeln. Dein ARK.

Wie lange soll ein Rex zum Aufwachsen brauchen? Welche Mods kommen mit? Mit **ARK Server Studio** richtest du deinen eigenen **ARK: Survival Ascended**-Server auf dem Windows-PC ein. Du bestimmst die Regeln, das Studio installiert den Server über SteamCMD und erstellt die Beitrittsanleitung für deine Freunde.

**Kostenlos** · Windows 10/11 x64 · DE / EN · [MIT](LICENSE) · Keine Telemetrie

**[Studio entdecken →](https://spawnitems-group.gitlab.io/de/ark-server-studio/)** &nbsp; · &nbsp; [Download GitHub](https://github.com/spawnitems-group/ark-server-studio/releases/latest) &nbsp; · &nbsp; [Download GitLab](https://gitlab.com/spawnitems-group/arkserver-studio/-/releases/permalink/latest)

[![Dashboard mit Serverstatus, Spielern, CPU und RAM](docs/screenshots/dashboard.png)](https://spawnitems-group.gitlab.io/de/ark-server-studio/#studio)

*Studio mit Testdaten. Ein Klick auf das Dashboard öffnet die interaktive Produkttour.*

| Zuchtzeiten planen | Mods zusammenstellen | Start live verfolgen |
| --- | --- | --- |
| [![Wachstumsraten und Einstellungen](docs/screenshots/settings.png)](docs/screenshots/settings.png) | [![Mod-Liste mit Crossplay-Hinweis](docs/screenshots/mods.png)](docs/screenshots/mods.png) | [![Serverprotokoll mit simuliertem Fehler](docs/screenshots/logs.png)](docs/screenshots/logs.png) |
| Sieh, wie sich deine Werte auf Aufzucht und Prägung auswirken. | Füge einen CurseForge-Link ein und passe die Ladereihenfolge an. | Lies das Protokoll im Server-Tab, auch wenn RCON noch nicht antwortet. |

**Patch am Freitagabend?** In der Wartungsvorschau siehst du vor dem ersten Stopp, welche Karten dieselben Spieldateien nutzen, wer gerade spielt und wo eine Sicherung fehlt. Für die Regel „Nur wenn alle Server leer sind“ prüft Studio die Belegung vor dem Stopp erneut.

[![Die Wartungsvorschau für drei simulierte Karten mit einer laufenden Welt](docs/screenshots/maintenance-de.png)](docs/screenshots/maintenance-de.png)

**Neu in 2.3** · Ein einzelnes Spielerprofil retten, einen Probestart für Mittwochmorgen planen und am zweiten PC nur das Sichern einer ausgewählten Karte erlauben. [Alle Änderungen und Hinweise zum Umstieg](CHANGELOG.md)

## Inhalt

- [Schnellstart in 3 Schritten](#schnellstart-in-3-schritten)
- [Freunde einladen (PC und Konsole)](#freunde-einladen-pc-und-konsole)
- [Funktionen im Überblick](#funktionen-im-überblick)
- [Mehrere Server und Cluster](#mehrere-server-und-cluster)
- [Backups](#backups)
- [Automatisierung](#automatisierung)
- [Discord-Benachrichtigungen](#discord-benachrichtigungen)
- [Doktor und Problemlösung](#doktor-und-problemlösung)
- [FAQ](#faq)
- [Wo liegen meine Daten?](#wo-liegen-meine-daten)
- [Sicherheit](#sicherheit)
- [Selbst bauen (für Entwickler)](#selbst-bauen-für-entwickler)
- [Lizenz und Unterstützung](#lizenz-und-unterstützung)
- [English](#english)

---

## Schnellstart in 3 Schritten

**Voraussetzungen:** Windows 10 oder 11 (64-bit), etwa **16 GB RAM** frei pro Server, **ca. 20 GB** freier Speicher
(Server ~15 GB plus Spielstände und Backups) und eine Internetverbindung. ARK selbst musst du auf diesem PC **nicht** besitzen.

1. **Paket prüfen und entpacken.** Lade das Windows-ZIP und `SHA256SUMS.txt` aus demselben Release herunter. Vergleiche den SHA-256-Wert der ZIP mit dem Eintrag für ihren Dateinamen. Entpacke das gesamte Archiv. Der Ordner `_internal` gehört neben die EXE.
2. **Starten.** Öffne **`ARK_Server_Studio.exe`**. Das Studio öffnet ein eigenes Fenster und legt ein Symbol im Infobereich an.
3. **Dem Assistenten folgen.** Karte wählen → Servername, Passwort und Spielerzahl eingeben → **„Installieren & starten“**.
   Das Studio lädt den Server über SteamCMD (~15 GB, Fortschritt mit Restzeit), schreibt alle Einstellungen und startet ihn.
   Der erste Start dauert **3–5 Minuten**, bis die Welt erzeugt ist. **„Online“** bestätigt den Serverstart. Ob Freunde beitreten können, prüfst du über die inoffizielle Serverliste und einen Test aus einem anderen Netz.

Fertig. Am Ende zeigt dir der Assistent eine Karte **„So treten deine Freunde bei“** mit Kopier-Knopf.

> **Ohne ARK ausprobieren:** `ARK_Server_Studio.exe --sim` (oder `start_sim.bat` im Quellcode) startet einen Simulationsmodus mit
> nachgebildetem Server und SteamCMD. Der Simulator verwendet eigene Daten und überspringt die automatische v1-Migration.
> Verwende nur Testordner und Testdaten. Netzwerkabfragen und manuell gewählte Pfade können echte Systeme betreffen.
> Für ein eigenes Simulationsverzeichnis nutze `--data-dir`. Die Variable `ARKMANAGER_DATA` gilt im Normalbetrieb.

---

## Freunde einladen (PC und Konsole)

ASA listet eigene Server über Epic Online Services. Ein „IP hinzufügen“-Knopf wie früher in ARK: Survival Evolved
**existiert in ASA nicht**.

**PC-Spieler (Steam / Epic):**
- Im Spiel *Beitreten* → **„Inoffiziell“** wählen, **„Spielerserver anzeigen“** aktivieren und nach dem **genauen Servernamen** suchen.
- Bei Passwortschutz zusätzlich **Show Password Protected Servers** aktivieren. Gib das Spielpasswort im Spiel ein. Die Einladung enthält nur den Namen und die Suchschritte.

**Konsolen-Spieler (PlayStation 5 / Xbox):**
- Unter *Inoffiziell* nach dem **genauen Servernamen** suchen. Direkt per IP beitreten geht auf Konsolen nicht.
- Damit Konsolen den Server sehen, muss bei **Plattformen „Alle“** eingestellt sein (Standard).
- **Mods:** Konsolen können nur beitreten, wenn alle Mods für Konsolen freigegeben sind. Das Studio zeigt das pro Mod an, soweit
  CurseForge die Information liefert.
- Bezahlkarten (Astraeos, Lost Colony, Dragontopia) müssen alle Spieler besitzen. Das Studio markiert sie als DLC.

**Damit Freunde von außen reinkommen**, muss im Router der **UDP-Spielport** (Standard `7777`, beim zweiten Server `7779` …)
an deinen PC weitergeleitet sein. Mehr dazu in der [FAQ](#port-weiterleitung).

---

## Funktionen im Überblick

Alles kostenlos, ohne Pro-Version. Die Oberfläche ist auf Deutsch und Englisch und hat ein helles und ein dunkles Design.

**Einrichten und Betrieb**
- **Einrichtungs-Assistent** in höchstens 3 Schritten, Installation und Update über SteamCMD mit **echtem Fortschritt und Restzeit**.
- **Dashboard** mit einer Karte pro Server: großer Status (*Installiert → Startet → Lädt Karte → Online → Stoppt*),
  Spieler, CPU/RAM mit Verlauf, nächste geplante Aktion, Update-Hinweis und Beitritts-Info zum Kopieren.
- **Sicheres Stoppen:** Countdown im Spiel → `SaveWorld` → `DoExit` → Warten → erst im Notfall wird **genau dieser Prozess** beendet.
  Andere ARK-Server auf dem PC bleiben unberührt.
- Minimiere Studio, damit der Server weiterläuft. Beim Beenden speichert Studio die Welt und stoppt die verwalteten Server.
- **Update-Erkennung** (installierte Build-Nummer gegen die aktuelle bei Steam) und **Reparieren/Validieren** auf Knopfdruck.
- **Patch-Day-Autopilot:** neues Update erkannt → Countdown → Speichern → Backup → Server-Update → Mod-Update → Start →
  Prüfung, ob der Server wieder online ist → Meldung. Bei einem Steam-Fehler wird ein Neustart mit den vorhandenen Dateien versucht. Ein automatisches Downgrade gibt es nicht.

**Einstellungen ohne INI-Wissen**
- **Über 400 Einstellungen** aus `GameUserSettings.ini` und `Game.ini`, durchsuchbar, nach Themen gruppiert,
  jeweils mit Erklärung, Datei/Abschnitt und Hinweis, ob ein Neustart nötig ist.
- **Wirkung in echten Zahlen** statt nur Multiplikatoren, z. B. „Rex ist in 2 h 13 min ausgewachsen“, „Kuscheln alle 12 min“,
  „Max. Wild-Level 150“, inklusive Prüfung, ob Prägen bei allen Arten überhaupt möglich ist.
- **Schadenszahlen anzeigen 💥** mit einem Klick: direkt in den Grundeinstellungen, als Schnellschalter auf dem Dashboard
  und über die Befehlspalette (`Strg+K`, z. B. „Schaden“).
- **Voreinstellungen:** Offiziell, Gemütlich 3x, Geboostet 10x, Schnellzucht, Solo/Kleine Gruppe, Hardcore und SpawnItems Klassisch (v1).
- **Änderungen vor dem Speichern sehen** (Vorher/Nachher), **Rückgängig** (Verlauf der letzten 20 Stände) und markierte geänderte Werte.
- **Verlustfreier INI-Editor** für Profis: unbekannte Einträge, Kommentare, Reihenfolge und Kodierung (auch UTF-16) bleiben erhalten.
  Werte landen immer im richtigen Abschnitt. Geschrieben wird nur, wenn der Server gestoppt ist, sonst beim nächsten Start.

**Spieler, Mods und Konsole**
- **Spielerliste** mit Kicken, Bannen/Entbannen, Whitelist (EOS-IDs) und Nachricht. Dazu ein **Chat-Verlauf** und ein Protokoll, wer wann gekommen und gegangen ist.
- **Mod-Verwaltung:** CurseForge-ID **oder Link** einfügen, dann erscheinen Name, Bild und „aktualisiert vor …“. Mods lassen sich
  aktivieren und deaktivieren, sortieren und passiv laden. Doppelte Einträge werden erkannt, und **Mod-Updates** lösen auf Wunsch einen Neustart mit Countdown aus.
- **RCON-Konsole** mit Befehlsvorschlägen (DE/EN), Verlauf und Schnellknöpfen. Ist RCON nicht erreichbar, siehst du weiter das Server-Log.
- **Logs** mit Live-Ansicht und **„Erklären“**: Absturzberichte und Log-Zeilen werden analysiert und in Klartext mit einem Lösungsvorschlag erklärt.

**Komfort**
- Symbol im Infobereich, **Start mit Windows** (optional, minimiert), Windows-Benachrichtigungen.
- **Befehlspalette** mit `Strg+K`, voll per Tastatur bedienbar und barrierearm (Kontraste, Screenreader-Beschriftungen, reduzierte Animationen).
- **Import aus v1:** Eine vorhandene `data\config.json` der alten Version wird beim ersten Start übernommen. Dazu Export und Import der gesamten Konfiguration.
- Prozess-Priorität und CPU-Kerne pro Server einstellbar, eigene Startparameter für Profis.

---

## Mehrere Server und Cluster

- **Beliebig viele Server** auf einem PC. Ports werden automatisch vergeben (Spielport in 2er-Schritten 7777, 7779, …;
  RCON ab 27020) und auf Konflikte geprüft. Ein Server lässt sich mit einem Klick **klonen**.
- **Installationen teilen:** Mehrere Karten können sich eine Server-Installation teilen. Das spart pro Karte 11–15 GB und es gibt nur ein Update für alle.
  Wer pro Server andere Raten will, legt eine **eigene Installation** an.
- **Cluster** (Reisen zwischen Karten mit Charakter, Items und Dinos): Cluster anlegen, Server hinzufügen, fertig. Das Studio setzt
  `-clusterid`, das gemeinsame Cluster-Verzeichnis und die Transfer-Regeln einheitlich für alle Mitglieder.
  Er warnt, wenn Mods oder Plattformen zwischen den Karten nicht zusammenpassen.
- **„Alle starten / stoppen / neu starten / aktualisieren“**: Die Server starten nacheinander mit Pause dazwischen, damit der PC nicht überlastet wird.

**RAM-Faustregel:** 12–16 GB pro Server mit normaler Karte, **20–24 GB** für Astraeos, Lost Colony, Dragontopia und große Mod-Karten.

---

## Backups

**Ein Überlebender fehlt?** Wähle **Spieler retten**, vergleiche die Konto-ID und prüfe das Datum der Sicherung. Stoppe vor dem Einspielen die betroffene Karte und alle Server ihres Clusters. Studio ersetzt nur das gewählte Profil. Prüfe danach Stammesrechte, Inventar und Transfers im Spiel. Der lokale Wiederherstellungsverlauf hilft bei der Rücknahme. Bewahre die zugehörige Sicherheitskopie auf.

**Regelmäßig testen** · Unter **Zeitpläne & Wächter** findest du die Vorlage **Wöchentlicher Probestart**. Sie schlägt Mittwoch um 04:00 Uhr vor und wartet auf eine leere oder gestoppte Welt. Studio muss dafür geöffnet bleiben. Kontrolliere den Ausgang unter **Updates → Aktivität**. Bei unbekannter Belegung fällt der Termin mit dieser Einstellung aus.

**Vor dem Wiederherstellen** zeigt der Mod-Vergleich, ob Projekte fehlen, neu hinzugekommen sind oder in einer anderen Reihenfolge starten. Aktive und passive Mods werden getrennt verglichen. Das Studio vergleicht lokal bekannte CurseForge-Datei-IDs. Bei älteren Backups können Versionsangaben fehlen. Das Studio lädt keine alten Mod-Versionen aus dem Backup. Bei Bedarf kannst du den Server nach dem Einspielen gestoppt lassen.

**Backups → Weitere Aktionen → Probestart** kopiert die installierten Serverdateien und den geprüften Spielstand in einen temporären Ordner. Dafür brauchst du Platz für eine weitere Installation und genügend freien RAM. Der Test verwendet deine aktuelle Mod-Auswahl, frische Einstellungen, eigene Ports und Passwörter. RCON und Cluster-Transfers sind deaktiviert. Verwende ausschließlich vertrauenswürdige lokale Installationen und Mods. ARK kann Onlinedienste aufrufen und Mods herunterladen. Nach dem Startsignal oder Abbruch beendet das Studio die Kopie und entfernt den temporären Ordner. Der Test bestätigt keinen Spielerbeitritt.

- **Automatisch** (Standard: stündlich), **vor jedem Update**, **beim Stoppen** und jederzeit per Knopf.
- Bei laufendem Server fordert das Studio vor der Kopie einen Spielstand an. Wenn der Server das Speichern nicht bestätigt, zeigt das Studio einen Hinweis.
- **Prüfen** liest jede Datei im ZIP und vergleicht Größe und SHA-256-Prüfsumme mit dem Manifest. Das geht bei laufendem Server. Der Prüfstatus gilt für die aktuelle Sitzung. Ob die Welt mit deinen Mods startet, zeigt ein Probestart.
- Gesichert werden Spielstände (Welt, Spieler, Stämme), die Server-INIs, bei Clustern die Cluster-Daten und die Studio-Konfiguration.
  Mods werden nicht gesichert, weil sie neu heruntergeladen werden.
- **Aufbewahrung:** die letzten 24 Sicherungen, dazu eine pro Tag (7 Tage) und eine pro Woche (4 Wochen). Manuelle Sicherungen und
  Sicherungen vor Updates oder Wiederherstellungen werden nie automatisch gelöscht.
- **Wiederherstellen** prüft das Archiv und den Platz für die Sicherheitskopie vor dem Serverstopp. Die INI-Dateien und Cluster-Transfers kannst du separat auswählen. Stoppe vor dem Einspielen von Transfers alle anderen Server im Cluster.
- Ist die bisherige Welt unvollständig oder als SQLite-Datenbank beschädigt, bewahrt das Studio eine geschützte Kopie zur manuellen Rettung auf. Bei einer unvollständigen Rücksicherung bleibt der Server gestoppt.
- Bei einem gemeinsamen Backup-Ordner räumt das Studio nur eigene Archive auf. Ältere ZIPs ohne Serverkennung werden nicht automatisch gelöscht.
- Speicherort pro Server frei wählbar, z. B. eine zweite Festplatte. Hinweis: Backups enthalten Passwörter, also bitte nicht öffentlich teilen.

---

## Fernverwaltung über LAN oder VPN

1. Starte Studio auf beiden Windows-PCs. Am Server-PC öffnest du **Fernverwaltung → Zugriff einrichten**. Wähle die private IPv4-Adresse und einen freien TCP-Port. Der Standard ist 8515. Der Zugriff ist anfangs ausgeschaltet.
2. Wähle unter **PC einladen** die Server und die Dauer der Freigabe. **Lesen** zeigt den Status dieser Server. Bei **Steuern** bestimmst du, ob Start, regulärer Stopp oder manuelle Sicherung erlaubt sind. Teile die Einladung vertraulich. Sie gilt fünf Minuten und genau einmal.
3. Am zweiten PC wählst du **Fernverwaltung → PC verbinden**. Gib den Code und die Namen der PCs ein. Auf einem neuen PC kannst du direkt im Einrichtungsassistenten die Fernverwaltung wählen, ohne einen Server zu installieren.
4. Zum dauerhaften Sperren entziehst du dem PC auf dem Server-PC die Berechtigung. Das Abschalten des Zugriffs pausiert alle Verbindungen. Beim Wiedereinschalten gelten vorhandene Berechtigungen weiter.

Aktualisiere vor dem Koppeln beide PCs. Bestehende Freigaben aus 2.1 behalten ihren bisherigen Umfang, bis du sie einschränkst oder entziehst. Neue Freigaben gelten für die ausgewählten Server. Später hinzugefügte Server bleiben privat. Sichere die Studio-Daten separat und verwende ein aktualisiertes Profil nur mit Studio ab Version 2.3.

Nutze ein vertrauenswürdiges privates Netzwerk oder VPN. Keine Portweiterleitung am Router einrichten. Falls die Windows-Firewall blockiert, schränke die Freigabe auf das private Netz und die IP des steuernden PCs ein. Die Studio-Weboberfläche und RCON werden über die Funktion nicht freigegeben. Die PC-Verbindung nutzt TLS 1.3 mit separaten Schlüsseln. Studio speichert sie unter Windows für das aktuelle Benutzerkonto geschützt und getrennt vom Konfigurationsexport. Der Quellbetrieb benötigt hierfür Python ab 3.13 mit TLS-PSK-Unterstützung.

## Automatisierung

- Die Wartungsansicht zeigt die Reihenfolge der Gruppen. Bei einem Fehler bricht die Warteschlange ab. Prüfe den Zustand der betroffenen Karten unter **Updates → Aktivität**.
- **Zeitpläne** nach Uhrzeit und Wochentag (z. B. „täglich 05:00 Neustart“) für Neustart, Stopp, Start, Backup, Probestart, Update,
  RCON-Befehl oder Rundnachricht. Neustarts kündigt ein **Countdown im Spiel** an (Deutsch, Englisch oder beides).
- **Auto-Update** für Server und Mods mit Countdown und, je nach Einstellung, nur wenn niemand online ist.
- **Absturz-Wächter:** erkennt Abstürze und Hänger (RCON und Log zusammen geprüft) und startet mit wachsender Wartezeit neu.
  Nach 3 Abstürzen in 30 Minuten hört er auf, damit kein Endlos-Neustart entsteht, und meldet sich.
- **Neustart, wenn leer**, und optional **Start mit Windows** samt automatischem Serverstart.

---

## Discord-Benachrichtigungen

Unter *Benachrichtigungen* einen **Discord-Webhook** einfügen (Discord: Servereinstellungen → Integrationen → Webhooks → Neuer Webhook →
URL kopieren). Wähle, worüber informiert wird: Start, Stopp, Absturz, Update, fehlgeschlagenes Backup, Neustart-Countdown,
Spieler kommt/geht. Mehrere Webhooks und eine Auswahl pro Server sind möglich. Mit **„Test senden“** prüfst du die Verbindung sofort.

---

## Doktor und Problemlösung

Der **Doktor** (Seite *Netzwerk & Doktor*) prüft mit einem Klick die häufigsten Gründe für „Meine Freunde finden den Server nicht“
und Startprobleme. Jeder Punkt wird in Klartext erklärt und hat, wo möglich, einen **Reparieren-Knopf**. Geprüft wird unter anderem:

- Ist der Server auf dem **neuesten Stand**? Veraltete Server tauchen in der Liste nicht auf.
- Sind die **Ports frei**? Gibt es eine **Firewall-Regel**? Sie lässt sich mit einer einzigen Administrator-Abfrage anlegen.
- Öffentliche IP oder **CGNAT** (dann hilft keine Port-Weiterleitung)? Taucht der Server in der **Serverliste** auf?
- Genug **RAM und Speicherplatz**, fehlende Laufzeitbibliotheken und typische Absturzursachen.

Bei einem vermuteten Mod-Fehler kann der Doktor den Start mit verschiedenen Mod-Gruppen in temporären Kopien wiederholen. Er verwendet ein geeignetes Backup und prüft einen einzelnen Verdacht erneut. Die aktive Mod-Liste bleibt erhalten. Das Ergebnis kann auch uneindeutig sein.

In der Übersicht trennt Studio Prozess, Startsignal, Listentreffer und den letzten beobachteten Spieler. Die Listensuche prüft Name, öffentliche Adresse und Spielport. Ein Beitritt aus einem anderen Netz bleibt der Test für die Internetverbindung.

Nach einem Absturz zeigt die Seite **Logs → „Erklären“** die wahrscheinliche Ursache (z. B. ein bestimmter Mod oder zu wenig Speicher),
dazu einen Lösungsvorschlag wie „Mod X deaktivieren und neu starten“.

---

## FAQ

### Mein Server taucht nicht in der Liste auf
1. Warte nach dem Start bis zum Status **„Online“**. Das dauert 3–5 Minuten, beim ersten Start mit Mods auch länger.
2. In der Liste **„Inoffiziell“** wählen und **„Spielerserver anzeigen“** aktivieren. Nach dem **genauen** Namen suchen.
3. Server und Spiel müssen **dieselbe Version** haben. Nach ARK-Patches den Server aktualisieren (Auto-Update hilft).
4. **Doktor** ausführen, der prüft Ports, Firewall, Version und Listung.
5. Bei Server-Passwort: In der Liste das Schloss-Filter beachten.

### Port-Weiterleitung
- Nötig ist **nur UDP** auf dem **Spielport** (Standard `7777`, zweiter Server `7779` …) zur **LAN-IP deines PCs**
  (steht auf der Seite *Netzwerk*). Die Einstellung heißt im Router meist „Portfreigabe“ (FRITZ!Box: *Internet → Freigaben*).
- **Nicht** nötig: 27015 (Query-Port, von ASA nicht genutzt), 7778 und der RCON-Port. **RCON nie freigeben.**
- Der ARK-Server richtet Ports **nicht** selbst per UPnP ein.
- Zeigt der Doktor **CGNAT/DS-Lite** an, kommt von außen niemand direkt herein. Dann beim Anbieter eine öffentliche IPv4 anfragen oder einen gemieteten Server bzw. Tunnel nutzen.
- Freunde im selben Netzwerk treten über die **LAN-IP** bei.

### Mods
- ASA-Mods kommen ausschließlich von **CurseForge**. Die ID ist die *Project ID* auf der Mod-Seite. Du kannst auch einfach den Link einfügen.
- Der Server **lädt Mods bei jedem Start selbst herunter und aktualisiert sie**. Die Spieler laden sie beim Beitreten.
- Mod-Karten (z. B. Club ARK, Svartalfheim) brauchen ihre Mod-ID. Das Studio trägt sie bei bekannten Karten automatisch ein.
- In einem Cluster sollten alle Karten dieselben Mods haben. Nur „passiv“ geladene Mods sind die Ausnahme.

### Wie viel RAM brauche ich?
Pro Server **12–16 GB** (The Island, Scorched Earth, The Center …), **20–24 GB** für Astraeos, Lost Colony, Dragontopia
und große Mod-Karten. Dazu kommt Windows selbst. Mit 32 GB läuft ein Server bequem, für einen Cluster mit 3 Karten sind 64 GB sinnvoll.
Das Studio warnt, wenn der freie Speicher knapp wird. Wichtig ist außerdem ein schneller Prozessor mit hoher Einzelkern-Leistung.

### Laufen meine Server weiter, wenn ich das Studio schließe?
Minimiere das Fenster, wenn die Server weiterlaufen sollen. Schließen und Beenden speichern die Welten und stoppen die verwalteten Server.
Beim nächsten Start findet das Studio sie wieder. Zum Stoppen eines Servers nutze den Stopp-Knopf, so wird vorher gespeichert.

### Windows Defender oder SmartScreen meldet das Programm
Das Programm ist nicht kostenpflichtig signiert, deshalb warnt SmartScreen bei neuen Versionen. *Weitere Informationen → Trotzdem ausführen*.
Den Quellcode kannst du einsehen und selbst bauen (siehe unten).

---

## Wo liegen meine Daten?

| Was | Ort |
|---|---|
| Konfiguration, Protokolle, Zustand, Absturzberichte | `%LOCALAPPDATA%\SpawnItemsArkServerStudio\` (im Explorer-Adressfeld eingeben) |
| Backups (Standard) | `%LOCALAPPDATA%\SpawnItemsArkServerStudio\backups\<Server>\`, pro Server änderbar |
| Programm-Protokoll | `%LOCALAPPDATA%\SpawnItemsArkServerStudio\logs\manager.log` |
| ARK-Serverdateien (~15 GB je Installation) | der Ordner, den du im Assistenten wählst, z. B. `D:\ArkServer` |

- `config.json` wird bei jedem Speichern sicher geschrieben und es gibt eine Kopie `config.json.bak`. Eine beschädigte Datei wird
  **nie** stillschweigend durch Standardwerte ersetzt.
- **Portabler Modus (USB-Stick oder eigener Ordner):** Lege eine leere Datei **`portable.txt`** neben `ARK_Server_Studio.exe`.
  Dann liegen alle Daten in `data\` neben der EXE.
- Tipp: Kurze Pfade ohne Umlaute für die Server-Installation verwenden (z. B. `D:\ArkServer`), da ARK-Pfade sehr tief werden.

---

## Sicherheit

- Die Oberfläche ist **nur auf diesem PC** erreichbar (`127.0.0.1`), nicht aus dem Netzwerk oder Internet.
- Jeder Programmstart erzeugt ein **zufälliges Zugangs-Token**. Zusätzlich werden Host, Herkunft (Origin) und Inhaltstyp jeder Anfrage geprüft.
  Fremde Webseiten können das Studio also nicht fernsteuern.
- Das Studio läuft **ohne Administratorrechte**. Nur für einzelne Aktionen wie das Anlegen der Firewall-Regel fragt Windows einmal nach.
- Passwörter und Webhook-Adressen werden nicht in Statusmeldungen übertragen. Der RCON-Port wird nie freigegeben.
- Optionaler Zugriff aus dem Heimnetz (z. B. vom Handy) mit PIN ist vorbereitet und standardmäßig **aus**.
- Keine Telemetrie. Ins Internet geht das Studio nur für SteamCMD, die Steam-Versionsprüfung, Mod-Infos (CurseForge),
  die öffentliche IP und die Serverlisten-Prüfung sowie für Discord, falls eingerichtet.

---

## Selbst bauen (für Entwickler)

Laufzeit: **nur Python-Standardbibliothek**. Für den Build werden PyInstaller und Pillow verwendet. Beide sind fest gepinnt und mit Prüfsumme hinterlegt.

```bat
:: 1. Python 3.14 (64-bit) installieren, inkl. "py launcher"
:: 2. Im Projektordner:
pkg\build.bat
```

`build.bat` sucht Python 3.14/3.13/3.12 und legt eine eigene Build-Umgebung `.venv-build` an. Danach installiert es die gepinnten Pakete,
**führt alle Tests aus** (bei Fehlern wird nicht gebaut), baut `dist\ARK_Server_Studio\ARK_Server_Studio.exe`, prüft sie mit `--selftest` und erstellt
`release\ARK-Server-Studio-v<Version>-windows.zip` samt `release\SHA256SUMS.txt`. Optionen: `clean`, `console` (Debug-EXE), `skiptests`, `nopause`.

| Befehl | Zweck |
|---|---|
| `start_dev.bat` | aus dem Quellcode starten (`py -m app`), Daten in `userdata\` |
| `start_sim.bat` | Simulationsmodus ohne ARK/SteamCMD, Daten in `.simdata\` |
| `python tests\run_all.py` | alle Tests (`-v` ausführlich, `-k name` filtern) |
| `ARK_Server_Studio.exe --debug` | mit Konsolenfenster und ausführlichem Protokoll |

Startoptionen: `--debug`, `--minimized`, `--sim`, `--port N`, `--data-dir PFAD`, `--selftest`.
GitLab CI (`.gitlab-ci.yml`) prüft jeden Push (ruff, Tests auf Python 3.12–3.14, Simulations-Selbsttest) und baut die EXE auf einem Windows-Runner (bei Tags `v*` automatisch).
**Veröffentlichen:** `Release_OneClick.bat` erledigt Tests, Build, Quellcode-Upload ohne Force-Push (`Publish_GitLab.bat`), VirusTotal-Scan,
GitLab-Release und GitHub-Spiegel, genau wie bei den anderen SpawnItems-Tools. Die Schlüssel liegen verschlüsselt in `%APPDATA%\SpawnItems\Release\keys.dat`.
Die Release-Notes stehen in `docs/release_notes/`.
Name, EXE-Name und Version stehen zentral in `app/__init__.py`.

---

## Lizenz und Unterstützung

© 2026 Patrik Mozejko (SpawnItems) · [GitHub](https://github.com/spawnitems-group/ark-server-studio) · [MIT License](LICENSE). Du darfst das Tool frei nutzen, ändern und weitergeben.

- Website: https://spawnitems-group.gitlab.io · GitLab: https://gitlab.com/spawnitems-group/arkserver-studio
- ☕ Spendier einen Kaffee: https://ko-fi.com/spawnitems

*Dieses Tool steht in keiner Verbindung zu Studio Wildcard oder Snail Games.
ARK: Survival Ascended ist eine Marke der jeweiligen Inhaber.*

---

<a id="english"></a>
## English

[Deutsch ↑](#spawnitems-ark-server-studio) · [Quick start](#quick-start) · [Joining](#joining) · [Features](#features)

### Your world. Your rules. Your ARK.

How long should it take to raise a Rex? Which mods will your tribe bring along? Host your own **ARK: Survival Ascended** server on Windows with **ARK Server Studio**. Choose the rules and let Studio install the server through SteamCMD and prepare joining instructions for your friends.

**Free** · Windows 10/11 x64 · DE / EN · [MIT](LICENSE) · No telemetry

**[Explore the studio →](https://spawnitems-group.gitlab.io/ark-server-studio/)** &nbsp; · &nbsp; [Download GitHub](https://github.com/spawnitems-group/ark-server-studio/releases/latest) &nbsp; · &nbsp; [Download GitLab](https://gitlab.com/spawnitems-group/arkserver-studio/-/releases/permalink/latest)

[![Dashboard with server status, players, CPU and memory](docs/screenshots/dashboard.png)](https://spawnitems-group.gitlab.io/ark-server-studio/#studio)

*German interface with sample data. Click the dashboard to open the interactive tour in English.*

| Plan breeding times | Build your mod list | Watch startup live |
| --- | --- | --- |
| [![Server settings and growth rates](docs/screenshots/settings.png)](docs/screenshots/settings.png) | [![Mod list with crossplay warning](docs/screenshots/mods.png)](docs/screenshots/mods.png) | [![Server log with a simulated error](docs/screenshots/logs.png)](docs/screenshots/logs.png) |
| See how your rates affect maturation and imprint timing. | Paste a CurseForge link and adjust the load order. | Read the log in the server tab even before RCON responds. |

**A patch on Friday night?** Review shared game files, players and missing backups before the first stop. With the empty-server policy, Studio checks occupancy again before shutdown.

[![Maintenance preview with three simulated maps and one active world](docs/screenshots/maintenance-en.png)](docs/screenshots/maintenance-en.png)

**New in 2.3** · Rescue one survivor, schedule a weekly trial and let a second PC back up just one map. Back up your Studio data before upgrading. Update both PCs. Use Studio 2.3 or later to open profiles with new permissions or trial schedules.

**Before you start** · Allow about 16 GB of free RAM per server and at least 20 GB of disk space. Leave extra room for mods and backups. The host needs internet access. You only need the game to play.

### Quick start
1. Download the Windows ZIP and `SHA256SUMS.txt` from the same release. Compare the ZIP’s SHA-256 hash with the entry for its filename. Extract the entire archive and keep `_internal` next to the executable.
2. Run **`ARK_Server_Studio.exe`**.
3. Follow the wizard: map → name/password/slots → **Install & start**. The ~15 GB download shows progress and ETA. The first boot takes 3–5 min.

**Try it first** · Run `ARK_Server_Studio.exe --sim` to simulate SteamCMD and the server. Use test folders and sample data because selected paths and network requests can still be real.

### Joining
- **PC** — Join ARK → Unofficial → Show Player Servers. For protected servers, enable **Show Password Protected Servers** and enter the password in game.
  ASA has no "Add IP" button.
- **PS5/Xbox:** search the exact name under *Unofficial*. Platforms must be "All", and every mod must be console-approved.
- From outside your home network, forward **UDP game port only** (7777, then 7779, …) to your PC. Do not forward 27015/7778/RCON.
  The server does not use UPnP. CGNAT/DS-Lite connections cannot be forwarded.

### Features
Guided setup with SteamCMD progress, a dashboard with live status and phases, a safe stop (countdown → SaveWorld → DoExit →
kill only that PID), and graceful server shutdown when the app closes. Also included:
- **Updates:** update detection (build ID vs. Steam), validate/repair, and a **patch-day autopilot** with restart attempts after Steam failures. It does not downgrade game files.
- **Settings:** 400+ searchable settings with plain-language help, real-unit effect previews (maturation times, imprint feasibility),
  presets, diff before save, undo, and a lossless raw INI editor. The **damage numbers** toggle is one click away
  (Basics, dashboard quick toggle, Ctrl+K).
- **Players and console:** player list with kick/ban/whitelist, chat log, an RCON console with suggestions, and logs with an
  "Explain" crash analyzer.
- **Mods:** add by CurseForge ID or URL, with metadata and update detection.
- **Servers and clusters:** multiple servers with automatic ports, shared installs and a **cluster** wizard with consistency checks.
- **Backups** run on a schedule, before updates and on shutdown. Shared folders use per-server retention. Archives without an owner stay untouched during cleanup.
- **Player recovery** restores one survivor while leaving the world and tribe files in place. Stop the map and its cluster first. Check tribe membership and transfers after restoring. Keep the safety backup to undo the change from restore history.
- **Weekly trials** start the latest suitable backup in a temporary copy. Keep Studio open. The default Wednesday template skips a busy server or uncertain occupancy. Check **Updates → Activity** for results.
- **Compare mods** before restoring. Review missing or additional projects, active and passive lists, load order and available CurseForge file IDs. Older backups may lack version information. You can leave the server stopped after restoring.
- **Trial start** runs a verified save in a temporary installation with the current mod list, fresh settings, separate ports and no RCON or cluster transfers. Allow space and RAM for a second installation. Use trusted servers and mods only. ARK can contact online services and download mods. Startup does not prove that a player can join.
- **Remote management** connects Windows PCs over a trusted LAN or VPN. On the host, enable access on a private IPv4 address (default TCP 8515). Create a read-only or control invitation and share it privately. Use **Connect PC** on the controller within five minutes. Each code works once. Choose individual servers, control actions and an expiry time. Existing grants from 2.1 keep their previous permissions until you restrict or revoke them. Revoke a PC on the host to remove its permissions. Disabling access pauses connections and retains paired PCs. Do not forward the port on a router. The local web interface stays private. Studio uses TLS 1.3 PSK and Windows user-scoped key protection. Running this feature from source requires Python 3.13+ with TLS-PSK support.
- **Verify** checks the ZIP, file sizes and SHA-256 checksums while the server runs. The result is shown for the current session. A test launch is still needed to check compatibility with your mods.
- **Restore** checks the archive and available disk space before shutdown. Select INI files and cluster transfers separately. Stop other cluster servers before restoring transfers. Damaged or incomplete live saves are preserved for manual recovery when possible. Keep ZIPs private because INI files may contain passwords.
- **Automation:** time-of-day schedules with in-game countdown (DE/EN), auto-update, crash/hang watchdog with crash-loop guard,
  and restart-when-empty.
- **Mod diagnosis** tries fresh copies with different mod sets and checks a suspected project again. The active mod list stays unchanged. Some crashes cannot be isolated.
- **INI review** merges independent edits and lets you compare conflicting lines before saving. Keep a separate copy of any complex edits.
- **Join checks** distinguish the process, readiness, an Unofficial list match and an observed player. Confirm internet access from another network.
- **Notifications and Doctor:** Discord webhooks, and a **Doctor** with one-click fixes for "friends can't find my server".
- **App:** tray icon, start with Windows, command palette (Ctrl+K), dark/light theme, accessibility, and v1 config import.

### Data, security, building
- Data goes to `%LOCALAPPDATA%\SpawnItemsArkServerStudio` (config, logs, backups). Put an empty `portable.txt` next to the exe to keep everything in `.\data`.
- The UI listens on **127.0.0.1 only**, with a random per-start token and Host/Origin checks. The app never runs as admin; it elevates
  single actions (firewall rule) only. No telemetry.
- RAM: plan 12–16 GB per vanilla-map server and 20–24 GB for Astraeos, Lost Colony, Dragontopia or big mod maps.
- To build, run `pkg\build.bat` (Python 3.12–3.14 x64). It runs the tests, builds with PyInstaller, runs the `--selftest`, and writes
  `release\ARK-Server-Studio-v<version>-windows.zip` (+ `SHA256SUMS.txt`). Releases: `Release_OneClick.bat` (GitLab + GitHub mirror). To run from source, use `start_dev.bat` / `start_sim.bat`. Tests: `python tests/run_all.py`.

### License and support
© 2026 Patrik Mozejko (SpawnItems) · [GitHub](https://github.com/spawnitems-group/ark-server-studio) · [MIT License](LICENSE).
☕ Buy me a coffee: https://ko-fi.com/spawnitems. The tool is and stays free and open source.

*Not affiliated with Studio Wildcard or Snail Games.*
