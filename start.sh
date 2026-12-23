#!/usr/bin/env bash
# start.sh — entrypoint untuk VPS Linux (dipakai oleh PM2 / systemd)
set -euo pipefail

cd "$(dirname "$0")"

# Aktifkan virtualenv kalau ada
if [ -f ".venv/bin/activate" ]; then
  # shellcheck disable=SC1091
  source ".venv/bin/activate"
fi

export HEADLESS="${HEADLESS:-false}"
export MAX_CONCURRENT="${MAX_CONCURRENT:-1}"
export PORT="${PORT:-3003}"
export AI_MODEL="${AI_MODEL:-gpt-4o-mini}"
export PYTHONUNBUFFERED="${PYTHONUNBUFFERED:-1}"

is_true() {
  case "${1,,}" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

if is_true "$HEADLESS"; then
  # Mode headless murni (tidak butuh Xvfb)
  exec python main.py
fi

# Mode headed di VPS: butuh virtual display Xvfb
if ! command -v xvfb-run >/dev/null 2>&1; then
  echo "ERROR: xvfb-run tidak ditemukan. Install dulu: sudo apt install -y xvfb" >&2
  exit 1
fi

exec xvfb-run -a -s "-screen 0 1920x1080x24" python main.py
