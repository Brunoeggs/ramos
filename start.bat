@echo off
rem ============================================================================
rem  Ramos launcher (shim)
rem
rem    start.bat                     stop any previous server, then serve on :8000
rem    start.bat stop                stop a running server
rem    start.bat test                run the full test suite
rem    start.bat offline             run tests needing no DB or network
rem    start.bat ingest [TICKERS]    fetch + persist market data
rem    start.bat verify              run both verification jobs
rem    start.bat shell               shell with the venv active
rem    start.bat help                show this list
rem
rem  All real logic lives in scripts\start.ps1. This file exists only so the
rem  launcher can be double-clicked from Explorer.
rem
rem  It is deliberately thin: an earlier version implemented process and port
rem  management in batch, where `call :label` nested inside a parenthesised block
rem  breaks cmd's label resolution intermittently. Because a failed `call` is not
rem  fatal, cleanup was silently skipped and a second server started alongside
rem  the first.
rem ============================================================================

setlocal
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1" %*
set "RC=%ERRORLEVEL%"

rem Hold the window open only when double-clicked, so output stays readable.
if "%~1"=="" (
    echo.
    pause
)

exit /b %RC%
