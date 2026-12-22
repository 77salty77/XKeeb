#!/bin/sh
# One step: sets everything up the first time, then runs the bot and restarts it if it crashes.
cd "$(dirname "$0")" || exit 1
PY=$(command -v python3.13 || command -v python3.12 || command -v python3.11 || command -v python3)
if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  echo "Please install Python 3.11 or newer from https://www.python.org/downloads/"; exit 1
fi
[ -d .venv ] || "$PY" -m venv .venv || exit 1
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt || exit 1
[ -f config.toml ] || cp config.example.toml config.toml
[ -f .env ] || { cp .env.example .env && chmod 600 .env; }
trap 'exit 0' INT TERM
.venv/bin/python -m memebot doctor
while true; do
  .venv/bin/python -m memebot run && exit 0
  echo "The bot stopped. Restarting in 15 seconds (Ctrl+C to quit)."; sleep 15
done
