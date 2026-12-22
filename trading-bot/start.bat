@echo off
rem One step: sets everything up the first time, then runs the bot and restarts it if it crashes.
cd /d "%~dp0"
if not exist memebot (
  echo Please unpack the ZIP first: right-click it, choose "Extract All", then open start.bat in the new folder.
  pause
  exit /b 1
)
set PY=py -3
%PY% -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul && goto ready
set PY="%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if exist %PY% goto ready
echo This needs Python, which is free and is not on this PC yet.
choice /m "Install it now"
if errorlevel 2 goto manual
winget install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements
if exist %PY% goto ready
:manual
echo Please install Python from https://www.python.org/downloads/ and then open start.bat again.
start https://www.python.org/downloads/
pause
exit /b 1
:ready
echo Setting up. The first time takes a few minutes.
if not exist .venv %PY% -m venv .venv
.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt || (pause & exit /b 1)
if not exist config.toml copy config.example.toml config.toml >nul
if not exist .env copy .env.example .env >nul
.venv\Scripts\python -m memebot doctor
echo Jarvis opens in your browser. Keep this window open: closing it stops the bot.
:loop
.venv\Scripts\python -m memebot run && exit /b 0
echo The bot stopped. Restarting in 15 seconds. Close this window to quit.
timeout /t 15 >nul
goto loop
