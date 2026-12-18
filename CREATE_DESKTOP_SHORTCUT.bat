@echo off
rem Creates a desktop (and Start menu) shortcut to SpawnItems ARK Server Studio in THIS folder,
rem with the SpawnItems logo. Run it again if you move the folder.
rem Erstellt eine Verknuepfung auf dem Desktop und im Startmenue. Ordner verschoben? Einfach erneut starten.
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "EXE="
for %%E in (*.exe) do if exist "_internal\" set "EXE=%%E"
if not defined EXE (
  echo Programm ^(.exe mit Ordner _internal^) nicht gefunden.
  echo Bitte diese Datei aus dem entpackten Programmordner starten.
  pause
  exit /b 1
)
set "SC_EXE=%EXE%"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$dir = (Resolve-Path '.').Path; $exe = Join-Path $dir $env:SC_EXE; $prod = (Get-Item $exe).VersionInfo.ProductName; if (-not $prod) { $prod = 'SpawnItems ARK Server Studio' }; $name = $prod + '.lnk';" ^
  "$targets = @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'));" ^
  "$ws = New-Object -ComObject WScript.Shell;" ^
  "foreach ($t in $targets) { if (-not $t) { continue }; $s = $ws.CreateShortcut((Join-Path $t $name));" ^
  "$s.TargetPath = $exe; $s.WorkingDirectory = $dir; $s.IconLocation = $exe + ',0';" ^
  "$s.Description = $prod + ' (SpawnItems)'; $s.Save(); Write-Output ('  + ' + (Join-Path $t $name)) }"
if errorlevel 1 (
  echo Verknuepfung konnte nicht erstellt werden. / Shortcut could not be created.
  pause
  exit /b 1
)
echo.
echo Fertig: Verknuepfung auf dem Desktop und im Startmenue.
echo Das Programm startet aus: %~dp0
echo Ordner spaeter verschoben? Diese Datei einfach erneut starten.
echo.
echo Done: shortcut on the desktop and in the Start menu. Moved the folder? Just run this file again.
pause
