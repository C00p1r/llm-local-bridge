@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    set "PY=python"
)

"%PY%" "%~dp0mcp_launcher.py" %*
if errorlevel 1 (
    echo.
    echo [start_mcp] 啟動失敗，請查看上方錯誤訊息。
    pause
)
