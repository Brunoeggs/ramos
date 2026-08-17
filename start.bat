@echo off
rem ============================================================================
rem  Ramos launcher
rem
rem  Activates the virtualenv and runs a task. Double-click to start the server.
rem
rem    start.bat            serve the dev site at http://127.0.0.1:8000
rem    start.bat test       run the test suite
rem    start.bat offline    run tests that need neither DB nor network
rem    start.bat ingest     fetch + persist the default basket
rem    start.bat ingest AAPL MSFT      fetch + persist specific tickers
rem    start.bat verify     run both verification jobs
rem    start.bat shell      open a shell with the venv active
rem    start.bat help       show this list
rem ============================================================================

setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "VENV=%~dp0venv"
set "PY=%VENV%\Scripts\python.exe"
set "ANALYTICS=%~dp0services\analytics"
set "HOST=127.0.0.1"
set "PORT=8000"

rem ---------------------------------------------------------------- preflight
if not exist "%PY%" (
    echo [ERROR] No virtualenv found at "%VENV%".
    echo         Create one, then re-run:
    echo             python -m venv venv
    echo             venv\Scripts\python.exe -m pip install -e "services/analytics[dev,api,db]"
    goto :fail
)

if not exist "%~dp0.env" (
    echo [WARN] No .env file found. Copying .env.example -^> .env
    copy /y "%~dp0.env.example" "%~dp0.env" >nul
    echo        Edit .env and set UW_API_KEY before ingesting data.
    echo.
)

call "%VENV%\Scripts\activate.bat"
if errorlevel 1 (
    echo [ERROR] Could not activate the virtualenv.
    goto :fail
)

rem Verify the package is importable before doing anything slow.
"%PY%" -c "import ramos" 2>nul
if errorlevel 1 (
    echo [ERROR] The 'ramos' package is not installed in this virtualenv.
    echo         Run: venv\Scripts\python.exe -m pip install -e "services/analytics[dev,api,db]"
    goto :fail
)

set "TASK=%~1"
if "%TASK%"=="" set "TASK=serve"

if /i "%TASK%"=="serve"   goto :serve
if /i "%TASK%"=="test"    goto :test
if /i "%TASK%"=="offline" goto :offline
if /i "%TASK%"=="ingest"  goto :ingest
if /i "%TASK%"=="verify"  goto :verify
if /i "%TASK%"=="shell"   goto :shell
if /i "%TASK%"=="help"    goto :help
if /i "%TASK%"=="-h"      goto :help
if /i "%TASK%"=="--help"  goto :help

echo [ERROR] Unknown task "%TASK%".
echo.
goto :help

rem ------------------------------------------------------------------- serve
:serve
echo ============================================================
echo  Ramos dev server
echo  Status page   http://%HOST%:%PORT%/
echo  Architecture  http://%HOST%:%PORT%/architecture
echo  API docs      http://%HOST%:%PORT%/docs
echo.
echo  Press CTRL+C to stop.
echo ============================================================
echo.

rem Open the browser a few seconds later, once uvicorn is accepting connections.
start "" /min cmd /c "timeout /t 3 /nobreak >nul & start "" http://%HOST%:%PORT%/"

cd /d "%ANALYTICS%"
"%PY%" -m uvicorn ramos.api.app:app --host %HOST% --port %PORT% --reload --reload-dir "%ANALYTICS%\src"
goto :done

rem -------------------------------------------------------------------- test
:test
cd /d "%ANALYTICS%"
"%PY%" -m pytest
goto :done

:offline
cd /d "%ANALYTICS%"
"%PY%" -m pytest -m "not database and not network"
goto :done

rem ------------------------------------------------------------------ ingest
:ingest
cd /d "%ANALYTICS%"
rem Forward every argument after "ingest" through to the job.
set "ARGS="
shift
:collect
if "%~1"=="" goto :run_ingest
set "ARGS=!ARGS! %~1"
shift
goto :collect
:run_ingest
"%PY%" -m ramos.jobs.ingest!ARGS!
goto :done

rem ------------------------------------------------------------------ verify
:verify
cd /d "%ANALYTICS%"
"%PY%" -m ramos.jobs.verify_database
if errorlevel 1 goto :fail
echo.
"%PY%" -m ramos.jobs.verify_data_spine
goto :done

rem ------------------------------------------------------------------- shell
:shell
echo Virtualenv active. Type 'exit' to leave.
cd /d "%ANALYTICS%"
cmd /k
goto :done

rem -------------------------------------------------------------------- help
:help
echo.
echo   start.bat                     serve the dev site at http://%HOST%:%PORT%
echo   start.bat test                run the full test suite
echo   start.bat offline             run tests needing no DB or network
echo   start.bat ingest [TICKERS]    fetch + persist market data
echo   start.bat verify              run both verification jobs
echo   start.bat shell               shell with the venv active
echo.
goto :done

:fail
echo.
echo Failed. See the message above.
if /i "%~1"=="" pause
exit /b 1

:done
rem Keep the window open when double-clicked from Explorer.
if /i "%TASK%"=="serve" goto :eof
if "%~1"=="" pause
exit /b 0
