@echo off
setlocal DisableDelayedExpansion
set "PYTHONUTF8=1"
if not exist "%~dp0.venv\Scripts\neat-keeper-tray.exe" goto missing
start "" "%~dp0.venv\Scripts\neat-keeper-tray.exe"
exit /b %errorlevel%
:missing
echo Double-click install.bat first.
pause
exit /b 1
