@echo off
setlocal
cd /d "%~dp0"

echo ===============================================
echo   Starting Local Host Server for Job Radar...
echo ===============================================

:: Include uv's default Windows install directory in this session's PATH
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"

:: Auto-install uv if missing (uv also downloads Python automatically)
where uv >nul 2>&1
if errorlevel 1 (
    echo uv not found. Installing uv ^(one-time setup^)...
    powershell -ExecutionPolicy ByPass -NoProfile -Command "irm https://astral.sh/uv/install.ps1 | iex"
    set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
)

where uv >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Could not install or locate uv. Visit https://docs.astral.sh/uv/
    pause
    exit /b 1
)

:: Sync dependencies from uv.lock and launch server + browser
uv run job-radar

if errorlevel 1 (
    echo.
    echo [ERROR] The app stopped unexpectedly. Check the message above.
    pause
)