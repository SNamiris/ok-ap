@echo off
setlocal
cd /d "%~dp0"
where uv >nul 2>&1
if not errorlevel 1 (
    uv sync --locked
    if errorlevel 1 goto failed
) else if not exist ".venv\Scripts\python.exe" (
    echo Please install uv, then run this launcher again.
    goto failed
)
".venv\Scripts\python.exe" main_cloud.py %*
if not errorlevel 1 exit /b 0
:failed
pause
exit /b 1
