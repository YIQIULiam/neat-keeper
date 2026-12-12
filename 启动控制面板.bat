@echo off
setlocal DisableDelayedExpansion
set "PYTHONUTF8=1"
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\neat-keeper-gui.exe" goto missing
start "" ".venv\Scripts\neat-keeper-gui.exe"
if errorlevel 1 goto failed
popd
exit /b 0
:missing
echo Double-click install.bat first.
:failed
popd
pause
exit /b 1
