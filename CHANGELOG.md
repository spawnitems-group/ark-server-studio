# Changelog – SpawnItems ARK Server Studio

Alle wichtigen Änderungen an diesem Projekt. Format angelehnt an [Keep a Changelog](https://keepachangelog.com/de/1.1.0/),
Versionen nach [Semantic Versioning](https://semver.org/lang/de/).
© 2026 Patrik Mozejko (SpawnItems) · MIT License · https://gitlab.com/spawnitems-group/arkserver-studio

## [2.3.0] – 2026-12-20

### Wartung und Wiederherstellung

- Die Wartungsvorschau zeigt gemeinsame Installationen, Cluster, Spielende, Builds, Mod-Anzahl, Neustartbedarf und geschätzten Backup-Platz. Unabhängige Gruppen starten der Reihe nach. Bei einem Fehler bleiben spätere Gruppen unangetastet.
- Einzelne Spielerprofile können aus einem geprüften Backup zurückgeholt werden. Die Vorschau zeigt relevante Stamm- und Transferwarnungen. Vor dem Austausch entsteht eine Sicherheitskopie. Der lokale Verlauf bietet die passende Rücknahme an, soweit die nötigen Dateien vorliegen.
- Der Zeitplaner testet auf Wunsch regelmäßig die neueste geeignete Sicherung. Der Doktor grenzt Mod-Probleme in frischen Kopien ein. Beide verwenden temporäre Spieldateien und eigene Ports.
- Die Übersicht trennt Prozess, Startsignal, öffentliche Listung und beobachtete Spieler. Der lokale Verlauf unter Updates behält bis zu 160 Vorgänge über Studio-Neustarts hinweg.

### Zugriff, Konfiguration und Betrieb

- Der Doktor prüft gemeinsame Installationen vor INI-Reparaturen, liest die RCON-Einstellung zurück und prüft nach einem bestätigten Neustart die Verbindung. Updates und Dateiprüfungen öffnen die Wartungsvorschau. Widersprüchliche INI-Werte bleiben zur manuellen Prüfung erhalten.

- Neue Fernzugriffe lassen sich pro Karte, Aktion und Dauer vergeben und nachträglich einschränken. Erst wenn die Gegenstelle ihre Kopplung gespeichert hat, wird die Berechtigung aktiv. Ältere Clients dürfen neue Einschränkungen beim Laden des Profils nicht übergehen.
- Der INI-Editor führt unabhängige Änderungen zusammen und macht Konflikte sichtbar. Bei unklarer Zuordnung hilft der manuelle Vergleich. Vorgemerkte Werte bleiben bei fremden Änderungen erhalten.
- Der Simulator prüft, ob Profil und Installationsordner zum gewählten Modus gehören. Die Paketfreigabe gilt auch für Python-Module innerhalb der Windows-Anwendung.
- Die internen Zwischenstände 2.1.1 und 2.2.0 sind in diesem Release enthalten. Sie wurden nicht separat veröffentlicht.

**Umstieg** · Beide PCs aktualisieren, vorhandene Freigaben überprüfen und die bisherige Konfiguration vorab sichern. Neue Profile mit Probestart-Zeitplänen oder eingeschränkten Berechtigungen benötigen Studio 2.3.0 oder neuer. Der Windows-Build ist unsigniert.

## [2.1.0] – 2026-12-20

- Vor dem Wiederherstellen siehst du fehlende und zusätzliche Mods, geänderte Datei-IDs, Wechsel zwischen aktiven und passiven Mods und eine geänderte Ladereihenfolge. Unbekannte Versionen werden gekennzeichnet.
- Ein Probestart prüft die gesicherte Welt in einer temporären Installation mit eigenen Ports und ohne RCON oder Cluster. Du kannst den Test abbrechen.
- Die Fernverwaltung verbindet mehrere Studio-PCs im privaten Netzwerk oder VPN. Einladungen gelten einmalig für fünf Minuten. Pro PC kannst du Lesezugriff oder Steuerung erlauben und wieder entziehen.

- Backups bei laufendem Server prüfen, Fortschritt verfolgen und Prüfung abbrechen. Die Liste zeigt das Ergebnis für die aktuelle Sitzung.
- Wiederherstellung prüft Dateien, Prüfsummen und Platz für die Sicherheitskopie vor dem Stopp. Cluster-Transfers sind gesperrt, solange ein anderer verwalteter Server des Clusters läuft.
- Gemeinsame Backup-Ordner trennen Archive nach Server. Automatisches Aufräumen und Doktor lassen fremde und nicht zuordenbare ZIPs liegen.
- Beschädigte aktuelle Welten lassen sich als geschützte Rohkopie retten. Nach einer unvollständigen Rücksicherung erfolgt kein automatischer Neustart.
- Vor einem ZIP-Download weist das Studio auf mögliche Passwörter hin.

## [2.0.1] – 2026-12-18

- Live-Protokoll in der Serverübersicht mit Pause, Zeitstempeln und automatischem Scrollen.
- Beitrittsanleitung für passwortgeschützte Server. Einladungen enthalten keine Passwörter oder Netzwerkadressen.
- Diagnose für inaktive IP-Bindungen und Routerfreigaben. Der Doktor kann den externen RCON-Zugriff über die Windows-Firewall sperren.
- Ein fehlender Treffer in der externen Serverliste gilt als Hinweis. Prüfe zusätzlich die Suche im Spiel.

## [2.0.0] – 2026-12

- Fenster schließen speichert und beendet verwaltete Server regulär. Minimieren lässt sie weiterlaufen.
- Dunkle Windows-Titelleiste im SpawnItems-Stil und Übersetzungshinweise für das private App-Fenster deaktiviert.
- Klassisches v1-Profil entfernt und Schnellzucht ohne Versionszusatz benannt.

- ASA verwendet RCON ohne zusätzliche Abschlussabfrage. Damit antworten auch Server, die bei zwei unmittelbar aufeinanderfolgenden Paketen den Befehl ignorieren.
- Eine niedrigere Buildnummer im Versionsdienst löst nach einer bestätigten Installation keine Reparaturschleife oder automatische Rückstufung aus.

- Windows-Installation: Studio wertet zusätzlich neue Fortschrittszeilen aus dem SteamCMD-Konsolenprotokoll aus, wenn die Prozessausgabe verzögert eintrifft. Gebündelte Meldungen verfälschen die Restzeit weniger. Nur die Prozessausgabe bestätigt den Erfolg.

### Windows-Abnahme vom 17.12.2026

- Direkter Neustart übernimmt vorgemerkte INI-Werte zwischen dem alten und dem neuen Prozess. Lösch- und Bestätigungsoptionen erfordern echte JSON-Wahrheitswerte.
- Update-Anzeige unterscheidet den Wiederanlauf von einem Downgrade. Bei mehreren Servern zeigt das Dashboard die Prüfung des ausgewählten Servers.

- Prozessübernahme, Steam-Abbruch, Cluster-Updates, Installationsprüfungen und Abbruch laufender Aufgaben korrigiert.
- INI-Import, Schadenszahlen, Mod-IDs, Konfiguration, lokale API-Prüfung und Passwortbehandlung verbessert.
- Wiederherstellung und Rücknahme nach Teilfehlern, Clustertrennung, Archivprüfung, Aufbewahrung und Logrotation korrigiert.
- Einrichtungsassistent, Tastaturbedienung und Netzwerkanzeige überarbeitet. Simulationsdaten von der automatischen v1-Übernahme getrennt.
- Build mit neuer Umgebung, Prüfung des ausgelieferten Sprachpakets, EXE-Selbsttest und lokale ZIP-Erstellung mit SHA-256 korrigiert.
- Die Abnahme verwendet simulierte Spielserver. Online-Dienste und echte Spielclients benötigen einen separaten Praxistest.

Kompletter Neubau des „SpawnItems Ark Server Managers“, jetzt unter dem neuen Namen **SpawnItems ARK Server Studio**.
Grundlage waren eine vollständige Prüfung von v1 (Backend, Oberfläche, ASA-Fakten, Einstellungen) und ein Vergleich mit allen
bekannten ASA-Server-Managern. Alles ist kostenlos, ohne Pro-Version.

### Neu – Programm und Auslieferung
- **Eigenständiges Windows-Programm** `ARK_Server_Studio.exe` (PyInstaller onedir, als ZIP). Weder Python noch eine andere
  Installation ist nötig. Die Laufzeit nutzt weiterhin nur die Python-Standardbibliothek.
- Eigenes **App-Fenster** (Edge-App-Modus mit Fallbacks), **Symbol im Infobereich**, optional **Start mit Windows** (minimiert).
- Nur **eine Instanz**: Ein zweiter Start öffnet das vorhandene Fenster.
- Daten liegen sauber getrennt in `%LOCALAPPDATA%\SpawnItemsArkServerStudio` (Konfiguration, Protokolle, Backups).
  **Portabler Modus** per `portable.txt` neben der EXE.
- **Simulationsmodus** (`--sim`) mit nachgebildetem ARK-Server und SteamCMD: alles ausprobieren, ohne 15 GB herunterzuladen.
- **Import der v1-Konfiguration** beim ersten Start. Export und Import der gesamten Konfiguration.
- **SpawnItems-Branding**: offizielles Logo als App-Icon, Fußzeile mit © 2026 Patrik Mozejko · MIT License, Hilfe, Update-Link und
  ☕ Ko-fi (https://ko-fi.com/spawnitems).
- Reproduzierbarer Build: `pkg\build.bat` mit gepinnten, prüfsummen-geprüften Build-Paketen, Pflicht-Tests, Selbsttest der fertigen
  EXE und ZIP mit SHA-256. Name, EXE-Name und Version stehen nur an einer Stelle (`app/__init__.py`). GitLab CI (ruff, Tests auf Python 3.12–3.14, Windows-Build) und `Release_OneClick.bat` (VirusTotal, GitLab-Release, GitHub-Spiegel) wie bei allen SpawnItems-Tools. Release-ZIP: `ARK-Server-Studio-v<Version>-windows.zip` + `SHA256SUMS.txt`.

### Neu – Funktionen
- **Einrichtungs-Assistent** (≤ 3 Schritte) mit SteamCMD-Fortschritt, Restzeit und abschließender „So treten Freunde bei“-Karte.
- **Dashboard** mit Statusphasen (*Installiert, Startet, Lädt Karte, Online, Stoppt, Abgestürzt*), Spielern, CPU/RAM, nächstem Termin
  und Update-Hinweis.
- **Schadenszahlen anzeigen 💥** als gut auffindbarer Schalter: Grundeinstellungen, Dashboard-Schnellschalter und Befehlspalette.
- **Mehrere Server und Cluster**:
  - automatische Port-Vergabe mit Konfliktprüfung, Klonen, geteilte oder getrennte Installationen,
  - Cluster mit `-clusterid`/`-ClusterDirOverride` und einheitlichen Transfer-Regeln,
  - „Alle starten/stoppen/aktualisieren“ nacheinander.
- **Backups und Wiederherstellung**:
  - Sicherung zeitgesteuert, vor Updates und beim Stoppen.
  - `SaveWorld` wird abgewartet, Prüfsummen und ein Datenbank-Check verifizieren jede Sicherung.
  - Aufbewahrung nach dem Großvater-Vater-Sohn-Prinzip, geschützte Sicherungen werden nicht automatisch gelöscht.
  - Vor jeder Wiederherstellung wird automatisch gesichert, bei Fehlern wird zurückgerollt.
- **Zeitpläne nach Uhrzeit und Wochentag** (Neustart, Stopp, Start, Backup, Update, RCON-Befehl, Rundnachricht) mit
  **Countdown im Spiel** (DE/EN).
- **Auto-Update** für Server und Mods sowie **Patch-Day-Autopilot**: Countdown → Speichern → Backup → Update → Mods → Start →
  Online-Prüfung → Meldung, mit Wiederanlaufversuch nach Steam-Fehlern.
- **Absturz- und Hänger-Wächter** mit wachsender Wartezeit und Schutz vor Endlos-Neustarts (3 Abstürze in 30 min → Pause und Meldung).
- **RCON-Konsole** mit Befehlsvorschlägen und Verlauf. Ist RCON nicht erreichbar, bleibt das Server-Log sichtbar.
- **Spieler**: Liste mit Kicken, Bannen/Entbannen, Whitelist und Nachricht, dazu Chat-Verlauf und Beitritte/Abgänge.
- **Mods**: CurseForge-ID oder Link einfügen, dann werden Name, Bild und Aktualisierungsdatum angezeigt. Mods lassen sich aktivieren, sortieren und passiv
  laden, Mod-Updates werden erkannt.
- **Discord-Webhooks** für Start, Stopp, Absturz, Update, fehlgeschlagenes Backup, Countdown und Spieler. Mehrere Webhooks pro Server sind möglich, mit Test-Knopf.
- **Doktor**: Ein-Klick-Prüfung „Warum finden mich meine Freunde nicht?“ (Version, Ports, Firewall, CGNAT, Serverliste, RAM, Speicher)
  mit Reparieren-Knöpfen. Dazu der **Log-/Absturz-Erklärer** mit Ursache und Lösungsvorschlag.
- **Einstellungen**:
  - über 400 Einstellungen, durchsuchbar und gruppiert, jeweils mit Erklärung, Zieldatei und Neustart-Hinweis,
  - die **Wirkung in echten Zahlen** (Aufzucht-Zeiten, Prägbarkeit je Art, Wild-Level),
  - Vorher/Nachher-Ansicht, Rückgängig mit Verlauf und ein verlustfreier Roh-INI-Editor.
- **Neue Voreinstellungen**: Offiziell, Gemütlich 3x, Geboostet 10x, Schnellzucht (v2), Solo/Kleine Gruppe, Hardcore,
  SpawnItems Klassisch (v1).
- Weitere Neuerungen:
  - Befehlspalette (`Strg+K`),
  - helles und dunkles Design, Deutsch und Englisch,
  - Windows-Benachrichtigungen,
  - Prozess-Priorität und CPU-Kerne pro Server.

### Behoben – Sicherheit
- **Fremde Webseiten konnten den Manager fernsteuern** (CSRF bis hin zur Codeausführung über manipulierte Installationspfade).
  Neu sind ein Zugangs-Token pro Start sowie die Prüfung von Host, Origin und Content-Type bei jeder Anfrage.
- Der Dateiserver lieferte den **gesamten Programmordner** aus, inklusive `config.json` mit Passwörtern. Er liefert jetzt nur noch
  freigegebene Dateien aus `web/` und `assets/`.
- **Gespeichertes XSS** über Mod-Namen und andere Werte ist behoben: Alle Ausgaben werden maskiert, dazu kommt eine strenge Content-Security-Policy.
  Es werden keine externen Schriftarten und kein CDN mehr geladen.
- Port-Doppelbelegung unter Windows (`SO_REUSEADDR`) ist behoben. Das Programm bindet exklusiv und nur auf `127.0.0.1`.
- Passwörter werden nicht mehr in jeder Statusabfrage mitgeschickt. Admin-Passwörter bestehen nur aus Buchstaben und Ziffern.
- Kein Dauer-Admin mehr: Nur einzelne Aktionen (Firewall-Regel) fragen per UAC nach, mit Rückmeldung, ob es geklappt hat.

### Behoben – Datenverlust und Stabilität
- **Konfiguration wurde gelöscht**: Ein Lese- oder Tippfehler in `config.json` setzte alles auf Standard zurück, inklusive neuem
  Admin-Passwort. Im Test passierte das bei gleichzeitigem Speichern in 182 von 200 Fällen. Jetzt wird atomar gespeichert und eine `.bak`
  angelegt. Eine beschädigte Datei wird beiseitegelegt, nie überschrieben.
- **Zwangsbeenden mitten im Speichern**: Bei einem RCON-Timeout von 10 s oder einem falschen Passwort folgte sofort `taskkill /F`.
  Jetzt läuft `SaveWorld` → `DoExit` → bis zu 180 s Warten, und erst danach wird **nur der eigene Prozess** beendet.
- `taskkill /IM ArkAscendedServer.exe` beendete **alle** ARK-Server auf dem PC. Jetzt wird über die eigene PID samt Startzeit gearbeitet,
  und laufende Server werden nach einem Neustart des Programms wiedergefunden.
- Der ARK-Server hing an der Konsole des Managers: Strg+C oder das Schließen des Fensters konnte ihn ungespeichert beenden. Jetzt startet er als
  eigenständiger Prozess ohne Konsolenfenster.
- **RCON-Client**: Zerstückelte Pakete führten zu 100 % CPU-Last in einer Endlosschleife, lange Antworten wurden abgeschnitten. Neu sind
  vollständige Paketverarbeitung, Größenprüfung, Antwort-Zuordnung und eine dauerhafte Verbindung pro Server.
- SteamCMD meldete auch nach fehlgeschlagenen Updates „Fertig“. Jetzt werden Exit-Code und Ausgabe geprüft, es gibt Zeitlimits und
  Wiederholungen, und Updates laufen nie, während der Server läuft.
- Gleichzeitige Aktionen wie ein doppelter Start oder ein Start während eines Updates werden pro Server in eine Warteschlange gestellt.
- Unter PyInstaller wären Konfiguration und Serverdateien in einem temporären Ordner gelandet. Jetzt gibt es feste Datenpfade.
- Eingaben werden geprüft. Ungültige Typen wie `port: "7777"` oder `map: null` legten das Programm lahm.
- Das Programm-Protokoll wird jetzt in eine Datei mit Rotation geschrieben. Das Server-Log wird schrittweise gelesen, statt alle 5 s die
  ganze Datei einzulesen.

### Behoben – INI-Dateien
- **Einstellungen landeten im falschen Abschnitt**: Neue Schlüssel wurden ans Dateiende angehängt (z. B. unter `[SessionSettings]`),
  wo ASA sie ignoriert. Jetzt gibt es einen verlustfreien, abschnittsgenauen INI-Editor. Er unterscheidet keine Groß- und Kleinschreibung und erhält Kommentare,
  Reihenfolge, Mehrfach-Schlüssel und Kodierung (UTF-8/UTF-16, BOM, Zeilenenden).
- Folgende Fehler sind behoben:
  - Werte mit `\` brachten den Speichervorgang zum Absturz.
  - Zeilenumbrüche erlaubten das Einschleusen von INI-Zeilen.
  - UTF-16-INIs blockierten jeden weiteren Start.
- Zahlen werden nicht mehr als `1e-06` geschrieben, sondern lesbar als `0.000001`.
- INIs werden nur geschrieben, wenn der Server gestoppt ist, weil ASA sie beim Beenden überschreibt. Vorher wird eine Sicherungskopie
  angelegt (Verlauf der letzten 20).

### Behoben – ASA-Fakten
- **Port-Einstellung hatte keine Wirkung**: Jetzt wird `-port=<n>` übergeben. Vorher fiel ASA immer auf 7777 zurück, und mehrere Server waren
  unmöglich.
- `?`-Optionen werden jetzt korrekt als **eine** Karten-URL übergeben (`TheIsland_WP?listen?SessionName=…`). SessionName und RCON kommen
  nun zuverlässig an. Sonderzeichen in Namen und Passwörtern werden geprüft.
- **BattlEye**: Der Schalter „BattlEye (EAC)“ mit dem in ASA nicht existierenden `-EAC` wurde durch einen richtigen BattlEye-Schalter
  (`-NoBattlEye`) ersetzt.
- **Firewall und Ports**: Geöffnet wird nur noch der benötigte UDP-Spielport. 27015 und 7778 nutzt ASA nicht, RCON wird nie freigegeben.
  Es entstehen keine doppelten Firewall-Regeln mehr.
- **Falsche Hilfetexte** (UPnP, „IP hinzufügen“ im Serverbrowser, `http://`-Links auf den Spielport) wurden durch eine richtige
  Beitrittsanleitung für PC und Konsole ersetzt.
- Jeder Server hat einen eigenen RCON-Port. Neue Ports werden in 2er-Schritten vergeben, wie bei offiziellen Servern.
- **Kartenliste aktualisiert und datengetrieben**:
  - neu: Astraeos und Club ARK (Mod 1005639 wird automatisch gesetzt) sowie Mod-Karten,
  - ein DLC-Hinweis und eine eigene Karten-ID,
  - Genesis heißt jetzt korrekt „Genesis: Part 1“.
- Das Log kommt aus `ShooterGame.log` (`-servergamelog`) statt über das wirkungslose `-log`.
- `validate` läuft nicht mehr bei jedem Update, sondern nur noch über „Reparieren“.

### Behoben – Einstellungen und Voreinstellungen
- **Falsche Standardwerte**: In v1 waren XP 2,0, Zähmen 5,0, Ernte 3,0, Ei-Ausbrüten 3,0 und Aufzucht 5,0 als „Original“ eingestellt.
  Jetzt gelten die echten ASA-Standardwerte (1,0). Die alten Werte gibt es weiterhin als Voreinstellung „SpawnItems Klassisch (v1)“, dort mit
  korrigiertem Kuschel-Intervall. In v1 konnten **38 Arten nie geprägt werden**.
- **„Schnellzucht“ überarbeitet**: In v1 waren 10 Arten nie prägbar, und die Paarungs-Abklingzeit lag praktisch bei null. Jetzt sind alle Arten in
  1–3 Kuscheleinheiten prägbar.
- Falsche Beschreibungen wurden korrigiert, unter anderem bei Futterverbrauch (Wirkung war umgekehrt beschrieben), Schwierigkeit, Präge-Buff, Zähmlimit (gilt serverweit)
  und dem Löschen von Tieren über dem Limit.
- Die Bereiche für Zucht-Werte wurden erweitert, damit Voreinstellungen nicht mehr außerhalb der Grenzen liegen.

### Behoben – Oberfläche
- **Speichern verfälschte Werte**: Alle Werte wurden auf die Grenzen der Schieberegler gekürzt, und Voreinstellungen wurden beim Speichern zerstört
  (z. B. Aufzucht 125 → 50). Die „Spaß“-Schieberegler hatten keine Wirkung. Jetzt gibt es Schieberegler mit freiem Zahlenfeld, ohne Kürzung.
- Ungespeicherte Änderungen gingen verloren oder wurden beim Start ignoriert. Jetzt werden Änderungen verfolgt, mit Vorher/Nachher-Ansicht und
  einem Hinweis vor dem Verlassen.
- Ein leeres Feld für Spielerplätze führte zu `-WinLiveMaxPlayers=None`. Behoben.
- Admin-Passwort-Änderungen bei laufendem Server brachen das saubere Stoppen. Jetzt werden sie gesperrt oder zum nächsten Start übernommen.
- **Tastatur und Screenreader**: Vorher waren 0 von 33 Bedienelementen per Tastatur erreichbar, und 31 von 31 Feldern hatten keine Beschriftung. Jetzt gibt es
  echte Buttons, Schalter und Beschriftungen mit Fokusrahmen, und die Kontraste erfüllen WCAG AA.
- Statt alle 3 s alles neu abzufragen (12 KB, DOM-Neuaufbau) gibt es jetzt Live-Updates per Server-Sent Events.
- Auf dem Handy (390 px) muss nicht mehr horizontal gescrollt werden.
- **Kartenbilder 95 % kleiner**: 23 MB PNG wurden zu ~1,4 MB WebP mit Vorschaubildern, nach Karten-ID benannt. Ungenutzte Bilder wurden entfernt.
- Fehlermeldungen erscheinen in Klartext, Meldungen stapeln sich und lassen sich schließen. Es gibt keine gemischten Sprachen mehr, und die Umlaute stimmen.
- Die Suche klappt Gruppen mit Treffern automatisch auf und zeigt eine Meldung, wenn nichts gefunden wird.

## [1.x] – bis 2026-12-11
Ursprüngliche Version „SpawnItems Ark Server Manager“ (`server.py` + `index.html` + `start.bat`), siehe das Changelog des v1-Projekts.
