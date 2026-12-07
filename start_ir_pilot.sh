#!/usr/bin/env bash
# IR Pilot launcher for Raspberry Pi / Linux / macOS
cd "$(dirname "$0")"
if ! python3 -c "import tkinter" 2>/dev/null; then
  echo "Installing Tk support (needs sudo)..."; sudo apt-get install -y python3-tk python3-venv
fi
if [ ! -x .venv/bin/python ]; then
  echo "First run: setting up IR Pilot..."
  python3 -m venv .venv && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -r requirements.txt || exit 1
fi
exec .venv/bin/python ir_pilot.py "$@"
