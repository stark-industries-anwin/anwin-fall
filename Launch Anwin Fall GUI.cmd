@echo off
setlocal
set "ROOT=%~dp0"
if exist "%ROOT%python\pythonw.exe" (
    start "" "%ROOT%python\pythonw.exe" -m freefall.windows_gui
    exit /b 0
)
if exist "%ROOT%python\python.exe" (
    set "PY=%ROOT%python\python.exe"
) else if exist "%ROOT%.venv\Scripts\python.exe" (
    set "PY=%ROOT%.venv\Scripts\python.exe"
) else if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
) else (
    set "PY=python"
)
echo Starting Anwin Fall for Windows GUI...
"%PY%" -m freefall.windows_gui
if errorlevel 1 (
    echo.
    echo [ERROR] Anwin Fall GUI exited with error code %ERRORLEVEL%.
    pause
)

