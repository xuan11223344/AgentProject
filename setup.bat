@echo off
rem Run from the project directory and keep the window open on completion.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" -NoPause
if errorlevel 1 echo Setup failed. See the message above.
pause
