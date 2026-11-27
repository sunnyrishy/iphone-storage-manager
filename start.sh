#!/usr/bin/env bash
# Starts the Offload helper. First run sets up a private Python environment.
set -e
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is required. Install it from https://www.python.org/downloads/ and run this again."
  exit 1
fi
if [ ! -d .venv ]; then
  echo "First run: setting things up (one minute)..."
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
. .venv/bin/activate
pip install -q --disable-pip-version-check -r requirements.txt
pip install -q --disable-pip-version-check -r requirements-optional.txt >/dev/null 2>&1 || echo "(extra thumbnails unavailable on this system, everything else works)"
exec python helper/server.py "$@"
