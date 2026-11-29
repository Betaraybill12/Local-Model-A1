#!/bin/sh
# Start Molecule on macOS or Linux. Open http://127.0.0.1:8091 once it says "listening".
cd "$(dirname "$0")" || exit 1
PY=$(command -v python3 || command -v python) || { echo "Python 3.10 or newer is required."; exit 1; }
if [ ! -f .deps-installed ]; then
  echo "Installing the Video Finder dependencies once (optional)..."
  "$PY" -m pip install -r requirements.txt && echo installed > .deps-installed || echo "Skipped: only the Video Finder needs them."
fi
exec "$PY" server.py "$@"
