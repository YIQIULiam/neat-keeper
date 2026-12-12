@echo off
setlocal DisableDelayedExpansion
set "PYTHONUTF8=1"
pushd "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" goto verify
if exist ".venv" goto broken_venv
py -3 -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if not errorlevel 1 (
    py -3 -m venv ".venv"
    if errorlevel 1 goto failed
    goto verify
)
python -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if errorlevel 1 goto needs_python
python -m venv ".venv"
if errorlevel 1 goto failed
:verify
".venv\Scripts\python.exe" -c "import sys; from pathlib import Path; sys.exit(not (sys.version_info >= (3,10) and sys.prefix != sys.base_prefix and Path(sys.prefix).samefile('.venv')))"
if errorlevel 1 goto broken_venv
".venv\Scripts\python.exe" -m pip install -e .
if errorlevel 1 goto failed
echo.
echo Installed neat-keeper. You can now open the control panel or tray launcher.
popd
pause
exit /b 0
:needs_python
echo Python 3.10 or newer is required.
goto failed
:broken_venv
echo The existing .venv is not a working Python 3.10+ environment for this folder.
echo Rename it to keep a copy, then run install.bat again.
:failed
echo Installation did not finish. Review the error above.
popd
pause
exit /b 1
