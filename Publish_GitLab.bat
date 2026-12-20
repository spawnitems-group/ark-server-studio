@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
rem Uploads the PUBLIC source files to GitLab (no force-push) and builds the release ZIP.
rem The public files (allow-list in tools\publish_files.py) are copied into Portable_Release\ - a separate git
rem working tree - so internal notes, AI context, keys, user data and build output never reach the repository.
rem Release_OneClick.bat runs this with SWEETSPOT_AUTO=1 and creates the GitLab/GitHub release itself.
rem version, exe name and ZIP name from app\__init__.py (single source) - no manual edit per release
set "VER=" & set "EXE=" & set "ZIPBASE="
for /f "usebackq tokens=1-3" %%a in (`powershell -NoProfile -Command "$t = Get-Content -Raw 'app\__init__.py'; $v = [regex]::Match($t, '(?m)^__version__\s*=\s*.v?([0-9][0-9A-Za-z.\-]*).').Groups[1].Value; $e = [regex]::Match($t, '(?m)^EXE_NAME\s*=\s*.([A-Za-z0-9_.\-]+).').Groups[1].Value; $s = [regex]::Match($t, '(?m)^APP_SHORT\s*=\s*.([^\x22\x27]+).').Groups[1].Value; if ($v -and $e -and $s) { 'v' + $v + ' ' + $e + ' ' + ($s -replace ' ', '-') }"`) do (
  set "VER=%%a"
  set "EXE=%%b"
  set "ZIPBASE=%%c"
)
if not defined VER (
  echo __version__ not found in app\__init__.py.
  if not defined SWEETSPOT_AUTO pause
  exit /b 1
)
set "REPO=https://gitlab.com/spawnitems-group/arkserver-studio"
set "PY=C:\Program Files\Python\python.exe"
if not exist "%PY%" set "PY=python"

rem the exe must exist and be newer than the app sources (else: build first)
powershell -NoProfile -Command "$exe = 'dist\%EXE%\%EXE%.exe'; if (-not (Test-Path $exe)) { exit 1 }; $src = Get-ChildItem app,web,data,assets,pkg,tools\fake_*.py -Recurse -File | Where-Object { $_.Extension -ne '.pyc' } | Sort-Object LastWriteTime | Select-Object -Last 1; if ($src -and (Get-Item $exe).LastWriteTime -lt $src.LastWriteTime) { exit 1 }"
if errorlevel 1 (
  echo dist\%EXE%\%EXE%.exe ist aelter als der Quellcode ^(app/web/data/assets^) oder fehlt. Bitte zuerst pkg\build.bat ausfuehren.
  if not defined SWEETSPOT_AUTO pause
  exit /b 1
)

rem Portable_Release\ = git working tree of the public repository (created on first use)
"%PY%" tools\publish_files.py --check-target || goto :git_fail
if not exist "Portable_Release\.git" (
  git init -q -b main Portable_Release || goto :git_fail
)
git -C Portable_Release remote get-url gitlab >nul 2>&1 || git -C Portable_Release remote add gitlab %REPO%.git
for /f "delims=" %%U in ('git -C Portable_Release remote get-url --all gitlab') do if not "%%U"=="%REPO%.git" goto :git_fail
git -C Portable_Release fetch -q gitlab --no-tags --prune || goto :git_fail
git -C Portable_Release rev-parse -q --verify gitlab/main >nul 2>&1
if errorlevel 1 goto :initial
git -C Portable_Release rev-parse -q --verify HEAD >nul 2>&1
if errorlevel 1 git -C Portable_Release reset -q --mixed gitlab/main
git -C Portable_Release rev-parse --verify HEAD >nul 2>&1 || goto :git_fail
for /f %%H in ('git -C Portable_Release rev-parse gitlab/main') do set "BASE=%%H"
for /f %%H in ('git -C Portable_Release rev-parse HEAD') do if not "%%H"=="%BASE%" goto :git_fail
goto :sync
:initial
git -C Portable_Release rev-parse --verify HEAD >nul 2>&1 && goto :git_fail
:sync
if not defined ARKSTUDIO_APPROVED_ZIP goto :package
"%PY%" -c "import os,sys; from pkg.make_zip import verify_candidate; sys.exit(verify_candidate('release/%ZIPBASE%-%VER%-windows.zip', 'release/SHA256SUMS.txt')[0] != os.environ['ARKSTUDIO_APPROVED_ZIP'])" || goto :git_fail
goto :publish
:package
call Make_Release_Zip.bat nopause || goto :git_fail
:publish
"%PY%" tools\publish_files.py Portable_Release || goto :git_fail
git -C Portable_Release add -A || goto :git_fail
"%PY%" tools\publish_files.py --push-index "%REPO%.git" "%VER%" || goto :git_fail
set "PKG=release\%ZIPBASE%-%VER%-windows.zip"
rem Release_OneClick.bat (SWEETSPOT_AUTO=1) creates the GitLab release, uploads and runs VirusTotal itself
if defined SWEETSPOT_AUTO exit /b 0
echo ================================================================================
echo  Quellcode ist hochgeladen. Release auf GitLab anlegen (Seite oeffnet sich):
echo   1. Tag name: %VER%
echo   2. Release notes: Inhalt von docs\release_notes\RELEASE_NOTES_%VER%.md einfuegen (oeffnet sich im Editor)
echo   3. ^<add download link^>             : %PKG% hochladen, Link einsetzen (ganz oben)
echo   4. ^<paste release/SHA256SUMS.txt^>  : Inhalt von release\SHA256SUMS.txt einsetzen (oeffnet sich im Editor)
echo   5. ^<add VirusTotal link^>           : ZIP auf https://www.virustotal.com pruefen, Link einsetzen
echo   6. "Create release"
echo  Einfacher: Release_OneClick.bat erledigt alle Schritte automatisch.
echo ================================================================================
start "" notepad "%~dp0docs\release_notes\RELEASE_NOTES_%VER%.md"
start "" notepad "%~dp0release\SHA256SUMS.txt"
start "" "%REPO%/-/releases/new"
start "" explorer "%~dp0release"
if not defined SWEETSPOT_AUTO pause
exit /b 0

:git_fail
echo Git-Fehler ^(ist Git installiert und bist du bei GitLab angemeldet?^) - siehe Meldungen oben.
if not defined SWEETSPOT_AUTO pause
exit /b 1
