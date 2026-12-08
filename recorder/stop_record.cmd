@echo off
REM One-click graceful stopper for Civ 6 screen recorder
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_record.ps1" %*
exit /b %errorlevel%
