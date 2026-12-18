@echo off
rem ==========================================================================
rem  SpawnItems ARK Server Studio - Windows-Build (PyInstaller, onedir)
rem  Name, EXE-Name und Version kommen aus app\__init__.py (pkg\appinfo.py) - hier nichts fest eintragen.
rem  (c) 2026 Patrik Mozejko - MIT License
rem
rem  Einfach doppelklicken. Das Skript
rem    1. sucht Python 3.14 / 3.13 / 3.12 (64-bit) ueber den "py"-Launcher,
rem    2. legt eine eigene Build-Umgebung an (.venv-build, aendert nichts an deinem Python),
rem    3. installiert die festgelegten Build-Pakete (Versionen + Pruefsummen fest),
rem    4. fuehrt alle automatischen Tests aus (bei Fehlern wird NICHT gebaut),
rem    5. baut dist\ARK_Server_Studio\ARK_Server_Studio.exe (Name aus EXE_NAME),
rem    6. prueft die fertige EXE mit "--selftest",
rem    7. packt alles in release\ARK-Server-Studio-vVERSION-windows.zip (+ release\SHA256SUMS.txt).
rem
rem  Optionen (auch kombinierbar):
rem    build.bat clean       Build-Umgebung, build\ und dist\ vorher loeschen
rem    build.bat console     Konsolen-EXE (zur Fehlersuche) statt Fenster-EXE
rem    build.bat skiptests   Tests ueberspringen (NICHT empfohlen)
rem    build.bat nopause     am Ende nicht auf eine Taste warten
rem
rem  Umgebungsvariablen (optional):
rem    PYTHON=...               eigener Interpreter, z.B. "py -3.13"
rem    ARKSTUDIO_VERSION=2.1.0  Version ueberschreiben (sonst app\__init__.py)
rem
rem  Hinweis: Diese Datei enthaelt absichtlich keine Umlaute (Codepage-sicher)
rem  und muss Windows-Zeilenenden (CRLF) haben - siehe .gitattributes.
rem ==========================================================================
setlocal EnableExtensions DisableDelayedExpansion
title SpawnItems - Build
set "PKG=%~dp0"
set "ROOT_IN=%PKG%.."
if exist "%PKG%app\__main__.py" set "ROOT_IN=%PKG%."
pushd "%ROOT_IN%" || goto :fail_root
if not exist "app\__main__.py" goto :fail_root
if not exist "app\__init__.py" goto :fail_root

rem ---------------------------------------------------------------- Optionen
:args
if "%~1"=="" goto :args_done
if /i "%~1"=="clean" set "DO_CLEAN=1"
if /i "%~1"=="console" set "ARKSTUDIO_CONSOLE=1"
if /i "%~1"=="skiptests" set "SKIP_TESTS=1"
if /i "%~1"=="nopause" set "NO_PAUSE=1"
shift
goto :args
:args_done

echo.
echo ==========================================================================
echo   SpawnItems - EXE bauen
echo   Projektordner: %CD%
echo ==========================================================================
echo.

net session >nul 2>&1
if not errorlevel 1 echo [HINWEIS] build.bat laeuft als Administrator. Das ist nicht noetig und wird nicht empfohlen.

if not defined DO_CLEAN goto :after_clean
echo [0/8] Aufraeumen ...
if exist ".venv-build" rmdir /s /q ".venv-build"
if exist "build" rmdir /s /q "build"
if exist "dist" rmdir /s /q "dist"
:after_clean

rem ---------------------------------------------------------------- 1. Python finden
echo [1/8] Suche Python 3.14 / 3.13 / 3.12 (64-bit) ...
if defined PYTHON goto :check_python
for %%V in (3.14 3.13 3.12) do (
  py -%%V -c "import struct,sys; sys.exit(0 if struct.calcsize('P')==8 else 1)" >nul 2>&1 && (
    set "PYTHON=py -%%V"
    goto :check_python
  )
)
set "PYTHON=python"
:check_python
%PYTHON% -c "import struct,sys; sys.exit(0 if sys.version_info[:2] in ((3,12),(3,13),(3,14)) and struct.calcsize('P')==8 else 1)" >nul 2>&1 || goto :fail_python
echo       gefunden: %PYTHON%
%PYTHON% -c "import sys,platform; print('      Version', sys.version.split()[0], platform.machine())"

rem Produktname, EXE-Name und Version aus app\__init__.py lesen (eine Quelle fuer alles)
if not exist "build" mkdir "build"
%PYTHON% "%PKG%appinfo.py" --cmd > "build\appinfo.cmd" || goto :fail_appinfo
call "build\appinfo.cmd"
if not defined EXE_NAME goto :fail_appinfo
title %APP_NAME% %VERSION% - Build
echo       Produkt: %APP_NAME% %VERSION%  -  %EXE_NAME%.exe

rem ---------------------------------------------------------------- 2. Build-Umgebung
set "VPY=.venv-build\Scripts\python.exe"
if not exist "%VPY%" goto :make_venv
"%VPY%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1 && goto :venv_ok
echo       Build-Umgebung ist defekt und wird neu erstellt ...
rmdir /s /q ".venv-build"
:make_venv
echo [2/8] Erstelle Build-Umgebung .venv-build ...
%PYTHON% -m venv ".venv-build" || goto :fail_venv
goto :venv_done
:venv_ok
echo [2/8] Build-Umgebung vorhanden (neu erstellen: build.bat clean)
:venv_done

rem ---------------------------------------------------------------- 3. Pakete
echo [3/8] Installiere Build-Pakete (PyInstaller, Pillow - Pruefsummen-geprueft) ...
"%VPY%" -m pip install --disable-pip-version-check --no-input --quiet --only-binary=:all: --require-hashes -r "%PKG%requirements-build.txt" || goto :fail_pip
"%VPY%" -m PyInstaller --version >nul 2>&1 || goto :fail_pip

rem Reproduzierbarkeit: PE-Zeitstempel = letzter Git-Commit (falls git vorhanden), feste Hash-Seed
set "PYTHONHASHSEED=0"
set "PYTHONDONTWRITEBYTECODE=1"
if defined SOURCE_DATE_EPOCH goto :sde_done
where git >nul 2>&1 || goto :sde_done
for /f %%T in ('git log -1 --format^=%%ct 2^>nul') do set "SOURCE_DATE_EPOCH=%%T"
:sde_done

rem ---------------------------------------------------------------- 4. Tests
if defined SKIP_TESTS goto :tests_skipped
echo [4/8] Fuehre automatische Tests aus (das kann 1-2 Minuten dauern) ...
"%VPY%" "tests\run_all.py" -q || goto :fail_tests
echo       Alle Tests bestanden.
goto :tests_done
:tests_skipped
echo [4/8] [WARNUNG] Tests uebersprungen (Option skiptests). Die EXE ist ungeprueft!
:tests_done

rem ---------------------------------------------------------------- 5. Icon
echo [5/8] App-Icon ...
if exist "assets\app.ico" goto :icon_ok
"%VPY%" "%PKG%make_icon.py" --out "build\app.ico" || echo       [WARNUNG] SpawnItems-Logo fehlt - Standard-Icon wird verwendet.
goto :icon_done
:icon_ok
echo       assets\app.ico (SpawnItems-Logo)
:icon_done

rem ---------------------------------------------------------------- 6. PyInstaller
if not exist "dist\%EXE_NAME%" goto :pyi
rmdir /s /q "dist\%EXE_NAME%" >nul 2>&1
if exist "dist\%EXE_NAME%\%EXE_NAME%.exe" goto :fail_locked
:pyi
echo [6/8] Baue die EXE mit PyInstaller (1-3 Minuten) ...
"%VPY%" -m PyInstaller --noconfirm --clean --log-level WARN --distpath "dist" --workpath "build\pyi" "%PKG%ArkServerStudio.spec" || goto :fail_build
if not exist "dist\%EXE_NAME%\%EXE_NAME%.exe" goto :fail_build
if exist "README.md" copy /y "README.md" "dist\%EXE_NAME%\README.md" >nul
if exist "CHANGELOG.md" copy /y "CHANGELOG.md" "dist\%EXE_NAME%\CHANGELOG.md" >nul
if exist "LICENSE" copy /y "LICENSE" "dist\%EXE_NAME%\LICENSE.txt" >nul

rem ---------------------------------------------------------------- 7. Selbsttest
echo [7/8] Selbsttest: %EXE_NAME%.exe --selftest ...
if exist "build\selftest-data" rmdir /s /q "build\selftest-data"
set "SMOKE_DATA=%CD%\build\selftest-data"
set "SMOKE_EXE=%CD%\dist\%EXE_NAME%\%EXE_NAME%.exe"
set "SMOKE_ARGS=--selftest --data-dir "%SMOKE_DATA%""
rem Start-Process + Timeout (90 s): eine haengende EXE blockiert den Build nicht.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Start-Process -FilePath $env:SMOKE_EXE -ArgumentList $env:SMOKE_ARGS -PassThru -WindowStyle Hidden; $null = $p.Handle; if (-not $p.WaitForExit(90000)) { try { $p.Kill() } catch {}; Write-Host '      Zeitueberschreitung (90 s)'; exit 2 }; exit $p.ExitCode" || goto :fail_selftest
echo       Selbsttest bestanden.

rem ---------------------------------------------------------------- 8. Release-ZIP + SHA256SUMS
rem Gleiche Benennung wie bei allen SpawnItems-Tools: release\<Name>-v<Version>-windows.zip + release\SHA256SUMS.txt
set "SRCFULL=%CD%\dist\%EXE_NAME%"
set "ZIPFULL=%CD%\%RELEASE_ZIP:/=\%"
echo [8/8] Erstelle Release-ZIP: %RELEASE_ZIP% ...
if not exist "Make_Release_Zip.bat" goto :fail_zip
call "Make_Release_Zip.bat" nopause || goto :fail_zip
if not exist "%ZIPFULL%" goto :fail_zip

echo.
echo ==========================================================================
echo   FERTIG!  %APP_NAME% %VERSION% wurde erfolgreich gebaut.
echo.
echo   Programm:   %SRCFULL%\%EXE_NAME%.exe
echo   ZIP-Datei:  %ZIPFULL%
echo   Pruefsummen: %CD%\release\SHA256SUMS.txt
echo.
echo   So gibst du ihn weiter:
echo     - Schicke die ZIP-Datei (nicht nur die EXE - der Ordner _internal gehoert dazu).
echo     - Veroeffentlichen auf GitLab: Release_OneClick.bat
echo     - Empfaenger: Rechtsklick auf die ZIP, Eigenschaften, "Zulassen" anhaken,
echo       dann entpacken und %EXE_NAME%.exe starten.
echo     - Meldet Windows "Der Computer wurde durch Windows geschuetzt":
echo       auf "Weitere Informationen" und dann "Trotzdem ausfuehren" klicken.
echo ==========================================================================
popd
if not defined CI if not defined NO_PAUSE pause
exit /b 0

rem ---------------------------------------------------------------- Fehlermeldungen
:fail_root
echo.
echo [FEHLER] Projektordner nicht gefunden.
echo          build.bat muss im Ordner "pkg" des Projekts liegen (daneben: app, web, assets ...).
goto :fail_end

:fail_python
echo.
echo [FEHLER] Kein passendes Python gefunden.
echo          Benoetigt wird Python 3.14, 3.13 oder 3.12 in der 64-bit-Version.
echo          So geht's:
echo            1. https://www.python.org/downloads/windows/ oeffnen
echo            2. Python 3.14 (64-bit) installieren - dabei den "py launcher" mit installieren
echo            3. Dieses Fenster schliessen und build.bat erneut starten
if defined PYTHON echo          Zuletzt geprueft: %PYTHON%
goto :fail_end

:fail_appinfo
echo.
echo [FEHLER] app\__init__.py konnte nicht gelesen werden (Name/Version).
echo          Ist der Projektordner vollstaendig? Siehe Meldung oben.
goto :fail_end

:fail_venv
echo.
echo [FEHLER] Die Build-Umgebung (.venv-build) konnte nicht erstellt werden.
echo          Tipp: Ordner .venv-build loeschen bzw. "build.bat clean" ausfuehren.
echo          Liegt das Projekt in einem geschuetzten Ordner (z.B. C:\Programme)?
echo          Dann in einen eigenen Ordner wie C:\Projekte kopieren.
goto :fail_end

:fail_pip
echo.
echo [FEHLER] Die Build-Pakete konnten nicht installiert werden.
echo          - Besteht eine Internetverbindung? (Pakete kommen von pypi.org)
echo          - Meldung "hash mismatch"/"THESE PACKAGES DO NOT MATCH": Pruefsummen in
echo            pkg\requirements-build.txt passen nicht zu deiner Python-Version.
echo            Python 3.14 / 3.13 / 3.12 (64-bit) verwenden.
echo          - Danach "build.bat clean" ausfuehren.
goto :fail_end

:fail_tests
echo.
echo [FEHLER] Mindestens ein automatischer Test ist fehlgeschlagen.
echo          Es wurde KEINE EXE gebaut, damit kein fehlerhaftes Programm entsteht.
echo          Die Details stehen oben (Zeilen mit FAIL oder ERROR).
echo          Bitte diese Ausgabe an den Entwickler schicken.
echo          Nur zum Ausprobieren (nicht empfohlen): build.bat skiptests
goto :fail_end

:fail_locked
echo.
echo [FEHLER] dist\%EXE_NAME% kann nicht ueberschrieben werden - das Programm laeuft vermutlich noch.
echo          Bitte im Infobereich (unten rechts) auf das SpawnItems-Symbol klicken,
echo          "Beenden" waehlen und build.bat erneut starten.
echo          (Deine ARK-Server laufen dabei weiter.)
goto :fail_end

:fail_build
echo.
echo [FEHLER] PyInstaller konnte die EXE nicht bauen - siehe Meldungen oben.
echo          Tipp: "build.bat clean" ausfuehren. Virenscanner koennen den Ordner
echo          build\ oder dist\ sperren - ggf. kurz pausieren oder Ausnahme anlegen.
goto :fail_end

:fail_selftest
echo.
echo [FEHLER] Die fertige EXE hat den Selbsttest nicht bestanden.
echo          Protokoll (falls vorhanden):
if exist "build\selftest-data\logs\manager.log" type "build\selftest-data\logs\manager.log"
echo.
echo          Zur Fehlersuche: "build.bat console" bauen und
echo          dist\%EXE_NAME%\%EXE_NAME%.exe --debug starten.
goto :fail_end

:fail_zip
echo.
echo [FEHLER] Die ZIP-Datei konnte nicht erstellt werden.
echo          Die EXE liegt trotzdem fertig in dist\%EXE_NAME%\.
goto :fail_end

:fail_end
echo.
echo Build abgebrochen.
popd
if not defined CI if not defined NO_PAUSE pause
exit /b 1
