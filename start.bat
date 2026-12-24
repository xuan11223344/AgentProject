@echo off
rem Start the application from the project directory.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" -NoPause
if errorlevel 1 echo Startup failed. See the message above.
pause
