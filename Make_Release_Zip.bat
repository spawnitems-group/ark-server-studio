@echo off
setlocal
cd /d "%~dp0"
rem Local packaging only. The build environment is preferred.
set "ZIP_PY=python"
if exist ".venv-build\Scripts\python.exe" set "ZIP_PY=.venv-build\Scripts\python.exe"
"%ZIP_PY%" pkg\make_zip.py
if errorlevel 1 (
  echo ZIP konnte nicht erstellt werden.
  if /i not "%~1"=="nopause" pause
  exit /b 1
)
type release\SHA256SUMS.txt
if /i not "%~1"=="nopause" pause
exit /b 0
