@echo off
rem One click: tests, build, source upload (no force-push), VirusTotal scan, GitLab release + GitHub mirror & release
rem with download, checksums and description. Keys (GitLab, VirusTotal, GitHub) are stored encrypted (DPAPI) for your
rem Windows user outside this folder (%APPDATA%\SpawnItems\Release\keys.dat, shared by all SpawnItems tools).
rem Options: --setup (keys)  --dry-run (check only)  --github-sync (GitHub only)
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PY=C:\Program Files\Python\python.exe"
if exist "%PY%" goto :run
set "PY="
for %%V in (3.14 3.13 3.12) do (
  if not defined PY py -%%V -c "import sys" >nul 2>&1 && set "PY=py -%%V"
)
if not defined PY set "PY=python"
:run
if "%PY:~0,3%"=="py " (%PY% tools\release_oneclick.py %*) else ("%PY%" tools\release_oneclick.py %*)
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (echo Fertig.) else (echo Abgebrochen - siehe Meldungen oben. Vor erneutem Start den Stand auf beiden Plattformen pruefen.)
pause
exit /b %RC%
