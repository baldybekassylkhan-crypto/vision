@echo off
setlocal
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -Command "$desktop = [Environment]::GetFolderPath('Desktop'); if (-not $desktop) { $desktop = Join-Path $env:USERPROFILE 'Desktop' }; $lnk = Join-Path $desktop 'Vision.lnk'; $ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut($lnk); $s.TargetPath = '%~dp0run.bat'; $s.WorkingDirectory = '%~dp0'; if (Test-Path '%~dp0.venv\Scripts\pythonw.exe') { $s.TargetPath = '%~dp0.venv\Scripts\pythonw.exe'; $s.Arguments = '\"%~dp0main.py\"' }; $s.IconLocation = '%~dp0vision.ico,0'; $s.Description = 'Vision (Ctrl+Shift to point to answer)'; $s.Save(); Write-Host 'Created Desktop shortcut:' $lnk"
pause
