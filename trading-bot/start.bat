@echo off
rem One step: sets everything up the first time, then runs the bot and restarts it if it crashes.
cd /d "%~dp0"
py -3 -c "import sys; sys.exit(sys.version_info < (3, 11))" || (echo Please install Python 3.11 or newer from https://www.python.org/downloads/ & pause & exit /b 1)
if not exist .venv py -3 -m venv .venv
.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt || (pause & exit /b 1)
if not exist config.toml copy config.example.toml config.toml >nul
if not exist .env copy .env.example .env >nul
.venv\Scripts\python -m memebot doctor
:loop
.venv\Scripts\python -m memebot run && exit /b 0
echo The bot stopped. Restarting in 15 seconds. Close this window to quit.
timeout /t 15 >nul
goto loop
