@echo off
REM One-click launcher for Civ 6 screen recorder (runs hidden on your interactive Default desktop)
powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0start_record.ps1" %*
exit /b %errorlevel%
