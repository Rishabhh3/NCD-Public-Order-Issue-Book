#!/usr/bin/env sh
# One-command opening-minute burst against a running service.
#   ADMIN_KEY=your-key ./burst.sh https://your-app.example.com [--clients 20000 ...]
set -e
BASE_URL="${1:?usage: ADMIN_KEY=... ./burst.sh <BASE_URL> [options]}"
shift
cd "$(dirname "$0")"
if [ ! -x .venv-burst/bin/python ]; then
  python3 -m venv .venv-burst
  .venv-burst/bin/pip install -q -r scripts/requirements-burst.txt
fi
exec .venv-burst/bin/python scripts/burst.py "$BASE_URL" "$@"
