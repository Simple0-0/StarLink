@echo off
setlocal
set "DIST=."
if not "%~1"=="" (
    if not exist "%~f1" (
        echo The specified StarLink platform wheel was not found.
        exit /b 1
    )
    if /I not "%~x1"==".whl" (
        echo Pass a local platform wheel, or omit the argument to build from source.
        exit /b 1
    )
    set "DIST=%~f1"
) else (
    where cargo >nul 2>&1
    if errorlevel 1 (
        echo Building from source requires Rust 1.101 or newer and the platform linker.
        echo To install a prebuilt wheel use install_desktop.bat "absolute-path-to-wheel.whl".
        exit /b 1
    )
)
cd /d "%~dp0"
set "USE_UV="
where uv >nul 2>&1
if not errorlevel 1 set "USE_UV=1"

echo [1/3] Creating standalone virtual environment...
if not exist ".venv\Scripts\python.exe" (
    if defined USE_UV (
        uv venv .venv
    ) else (
        python -m venv .venv
    )
    if errorlevel 1 exit /b 1
)
echo [2/3] Installing the desktop, native server and bridge...
if defined USE_UV (
    uv pip install --reinstall-package multi-agent-mcp --python ".venv\Scripts\python.exe" "%DIST%[desktop]"
) else (
    ".venv\Scripts\python.exe" -m pip install --upgrade "%DIST%[desktop]"
)
if errorlevel 1 exit /b 1
".venv\Scripts\starlink-server.exe" --version
if errorlevel 1 exit /b 1
".venv\Scripts\starlink-bridge.exe" --version
if errorlevel 1 exit /b 1
echo [3/3] Creating Windows Desktop shortcut...
".venv\Scripts\python.exe" -X utf8 -m multi_agent_mcp install-shortcut
if errorlevel 1 exit /b 1
echo Installed. Launch Multi-Agent MCP from the desktop.
pause
