@echo off
rem ==========================================================================
rem  SpawnItems ARK Server Studio - aus dem Quellcode starten (Entwicklung)
rem
rem  Startet "python -m app": das Studio oeffnet sein Fenster selbst.
rem  Dieses Konsolenfenster zeigt das Protokoll - offen lassen, solange du testest.
rem  Beenden: Tray-Symbol -> "Beenden" oder hier Strg+C.
rem  Deine ARK-Server laufen beim Beenden des Studios weiter.
rem
rem  Zusaetzliche Optionen werden durchgereicht, z.B.:
rem    start_dev.bat --debug          ausfuehrliches Protokoll
rem    start_dev.bat --port 8600      anderer Port fuer die Oberflaeche
rem  Daten (Konfiguration, Logs, Backups) liegen beim Start aus dem Quellcode
rem  im Ordner "userdata" neben dieser Datei.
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

echo Starte SpawnItems ARK Server Studio mit %PYTHON% ...
%PYTHON% -m app %*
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
