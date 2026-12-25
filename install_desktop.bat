@echo off
setlocal
cd /d "%~dp0"

echo [1/3] Creating standalone virtual environment (.venv)...
if not exist ".venv\Scripts\python.exe" (
    where uv >nul 2>&1
    if %errorlevel%==0 (
        uv venv .venv
    ) else (
        python -m venv .venv
    )
)

echo [2/3] Installing StarLink Desktop dependencies into .venv...
where uv >nul 2>&1
if %errorlevel%==0 (
    uv pip install --python ".venv\Scripts\python.exe" -e ".[desktop]"
) else (
    ".venv\Scripts\python.exe" -m pip install -e ".[desktop]"
)
if %errorlevel% neq 0 (
    echo Installation failed.
    pause
    exit /b 1
)

echo [3/3] Creating Windows Desktop shortcut (StarLink.lnk)...
".venv\Scripts\python.exe" -X utf8 -m multi_agent_mcp install-shortcut --name "StarLink.lnk"
if %errorlevel% neq 0 (
    echo Shortcut creation failed.
    pause
    exit /b 1
)

echo Done! You can now double-click "StarLink" on your Desktop to launch.
pause
