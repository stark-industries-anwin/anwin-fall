@echo off
setlocal
set "ROOT=%~dp0"
set "TARGET=%ROOT%Launch Anwin Fall GUI.cmd"
echo Requesting Windows Administrator (UAC) access to start Anwin Fall...
echo WARNING: Only use Admin Mode while actively changing Windows settings or elevated apps.
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath 'cmd.exe' -ArgumentList '/c', '\"%TARGET%\"' -Verb RunAs"
if errorlevel 1 (
    echo.
    echo [ERROR] Administrator launch was cancelled or failed.
    pause
)
