#!/bin/bash
# Double-click me to start CrankLog.
cd "$(dirname "$0")" || exit 1
PORT=5757
URL="http://127.0.0.1:$PORT"
clear
echo "CrankLog"
echo "--------"

alert() {  # alert "message"
  osascript -e "display dialog \"$1\" buttons {\"OK\"} default button 1 with icon caution with title \"CrankLog\"" >/dev/null 2>&1
}

# Already running? Just open the browser.
if curl -s --max-time 1 "$URL/ping" 2>/dev/null | grep -q cranklog; then
  open "$URL"
  echo "CrankLog is already running. Opened it in your browser."
  sleep 2
  exit 0
fi

# Need Python 3.9 or newer
PY=$(command -v python3)
if [ -z "$PY" ] || ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)' 2>/dev/null; then
  alert "CrankLog needs Python 3 (version 3.9 or newer). The download page will open now. Install it, then double-click CrankLog again."
  open "https://www.python.org/downloads/macos/"
  exit 1
fi

# First run: set up a private Python environment (under a minute)
if [ ! -x ".venv/bin/python" ] || ! .venv/bin/python -c "import flask, openpyxl" 2>/dev/null; then
  echo "First-time setup. This takes about a minute..."
  rm -rf .venv
  "$PY" -m venv .venv && {
    .venv/bin/pip install --quiet --disable-pip-version-check --no-index --find-links wheels -r requirements.txt ||
    { echo "Bundled install did not work, trying the internet instead..."
      .venv/bin/pip install --disable-pip-version-check --default-timeout=120 --retries 10 -r requirements.txt; }
  }
  if [ $? -ne 0 ]; then
    rm -rf .venv
    alert "Setup could not finish. Please check that this Mac is connected to the internet and try again."
    exit 1
  fi
  echo "Setup done."
fi

# Open the browser once the app is up
( for i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    if curl -s --max-time 1 "$URL/ping" 2>/dev/null | grep -q cranklog; then open "$URL"; break; fi
  done ) &

.venv/bin/python app.py
echo
echo "CrankLog has stopped. You can close this window."
