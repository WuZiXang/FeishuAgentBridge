@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONUTF8=1"
if /i "%~1"=="check" goto calltool
if exist ".venv\Scripts\python.exe" goto install
set "PYLAUNCH=py.exe"
if exist "%SystemRoot%\py.exe" set "PYLAUNCH=%SystemRoot%\py.exe"
if exist "%LocalAppData%\Programs\Python\Launcher\py.exe" set "PYLAUNCH=%LocalAppData%\Programs\Python\Launcher\py.exe"
"%PYLAUNCH%" -3.14 -m venv .venv
if errorlevel 1 (
    echo Please install Python 3.14 with the Python launcher.
    goto failed
)
:install
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 goto failed
:calltool
".venv\Scripts\python.exe" tools\setup_bridge.py %*
if errorlevel 1 goto failed
exit /b 0
:failed
if "%~1"=="" pause
exit /b 1
