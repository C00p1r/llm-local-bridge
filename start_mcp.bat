@echo off
chcp 65001 >nul
pushd "%~dp0." >nul 2>&1

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    set "PY=python"
)

"%PY%" "%~dp0mcp_launcher.py" %*
set "EXITCODE=%ERRORLEVEL%"
popd >nul 2>&1

if not "%EXITCODE%"=="0" (
    echo.
    echo [start_mcp] Failed with exit code %EXITCODE%. See output above.
    pause
)
exit /b %EXITCODE%
