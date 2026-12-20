@echo off
rem CamStich installer launcher. Arguments pass through: -Startup, -Check, -Uninstall
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set rc=%errorlevel%
echo.
pause
exit /b %rc%
