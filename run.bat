@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" goto missing
if not exist "config.json" goto missing
if not exist "secrets.json" goto missing
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0app.py"
exit /b 0
:missing
echo Run setup.bat first.
pause
exit /b 1
