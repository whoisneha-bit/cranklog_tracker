@echo off
cd /d "%~dp0"
title CrankLog
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY goto nopython

if exist ".venv\Scripts\python.exe" goto run
echo First-time setup. This takes under a minute...
%PY% -m venv .venv
if errorlevel 1 goto fail
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-index --find-links wheels -r requirements.txt
if not errorlevel 1 goto run
echo Bundled install did not work, trying the internet instead...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --default-timeout=120 --retries 10 -r requirements.txt
if errorlevel 1 goto fail

:run
start "" /b cmd /c "timeout /t 3 /nobreak >nul & start http://127.0.0.1:5757"
".venv\Scripts\python.exe" app.py
echo.
echo CrankLog has stopped. You can close this window.
pause
exit /b 0

:nopython
echo Python 3 was not found. Opening the download page.
echo During install, tick "Add python.exe to PATH", then double-click CrankLog.bat again.
start https://www.python.org/downloads/windows/
pause
exit /b 1

:fail
rmdir /s /q .venv 2>nul
echo Setup could not finish. Check your internet connection and try again.
pause
exit /b 1
