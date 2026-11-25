@echo off
REM Starts the InhibitAI backend on http://127.0.0.1:8000
REM Windows.  macOS and Linux: use start.sh instead.
REM
REM   start.bat            serve on 127.0.0.1:8000 (this machine only)
REM   start.bat 8001       a different port
REM   start.bat 8000 lan   also reachable from other devices on the network

setlocal
cd /d "%~dp0backend"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8000"

set "HOST=127.0.0.1"
if /i "%~2"=="lan" set "HOST=0.0.0.0"

set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo No virtual environment yet. Creating one...
    python -m venv .venv
    if errorlevel 1 (
        echo Could not create the virtual environment. Is Python 3.12 installed and on PATH?
        exit /b 1
    )
    "%PY%" -m pip install --quiet --upgrade pip
    "%PY%" -m pip install --quiet -r requirements.txt
    echo Done.
)

echo Serving:  http://%HOST%:%PORT%
echo The Android emulator reaches this at http://10.0.2.2:%PORT%/
echo.

REM Calling the interpreter directly rather than .venv\Scripts\uvicorn.exe, so a
REM renamed or copied project folder cannot break the launcher.
"%PY%" -m uvicorn app.main:create_app --factory --host %HOST% --port %PORT%

endlocal
