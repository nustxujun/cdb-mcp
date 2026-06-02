@echo off
title CDB-MCP Server
cd /d "%~dp0"

:: Bundled Windows SDK cdb (avoids Store WinDbg access denied)
set "CDB_PATH=%~dp0cdb_exe\cdb.exe"
set "PATH=%~dp0cdb_exe;%PATH%"

:: Check Python
where python >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)

:: Install / update package in editable mode (first run or after code changes)
pip show cdb-mcp >nul 2>&1
if %errorlevel% neq 0 (
    echo [INFO] Installing cdb-mcp ...
    pip install -e .
    if %errorlevel% neq 0 (
        echo [ERROR] pip install failed.
        pause
        exit /b 1
    )
)

:: Launch with Streamable HTTP transport so the Web UI is accessible
echo [INFO] Starting CDB-MCP server (streamable-http) ...
python -m cdb_mcp --transport streamable-http
pause
