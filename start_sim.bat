@echo off
rem ==========================================================================
rem  SpawnItems ARK Server Studio - SIMULATIONSMODUS (ohne ARK ausprobieren)
rem
rem  Startet das Studio mit "--sim": statt echtem SteamCMD und echtem
rem  ARK-Server laufen kleine Simulatoren (tools\fake_steamcmd.py, tools\fake_asa.py).
rem  So kannst du Installation, Start/Stopp, Spieler, Chat, Backups, Zeitplaene
rem  und Discord-Meldungen gefahrlos ausprobieren - ohne 15 GB Download.
rem
rem  Die Simulationsdaten liegen getrennt im Ordner ".simdata" neben dieser Datei
rem  und beruehren deine echte Konfiguration nicht. Zum Zuruecksetzen den Ordner
rem  ".simdata" einfach loeschen.
rem
rem  Zusaetzliche Optionen werden durchgereicht, z.B. start_sim.bat --port 8611
rem ==========================================================================
setlocal EnableExtensions DisableDelayedExpansion
rem In den Projektordner wechseln (dort liegt der Ordner "app").
pushd "%~dp0" || goto :no_root
if not exist "app\__main__.py" goto :no_root

rem Python suchen: zuerst der "py"-Launcher mit 3.14, 3.13, 3.12 - dann "python".
if defined PYTHON goto :check_python
for %%V in (3.14 3.13 3.12) do (
  py -%%V -c "import sys" >nul 2>&1 && (
    set "PYTHON=py -%%V"
    goto :check_python
  )
)
set "PYTHON=python"
:check_python
%PYTHON% -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1 || goto :no_python

echo Starte das Studio im Simulationsmodus mit %PYTHON% ...
%PYTHON% -m app --sim %*
set "RC=%ERRORLEVEL%"
popd
if not "%RC%"=="0" (
  echo.
  echo Das Programm wurde mit Fehlercode %RC% beendet - siehe Meldungen oben.
  pause
)
exit /b %RC%

:no_root
echo [FEHLER] Diese Datei muss im Projektordner liegen (daneben der Ordner "app").
pause
exit /b 1

:no_python
echo [FEHLER] Kein Python 3.12 oder neuer gefunden.
echo          Bitte Python 3.14 (64-bit) von https://www.python.org/downloads/windows/ installieren
echo          und diese Datei danach erneut starten.
pause
exit /b 1
