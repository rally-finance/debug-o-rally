#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

VENV_DIR="$ROOT_DIR/.venv"
REQUIREMENTS_FILE="$ROOT_DIR/requirements.txt"
REQUIREMENTS_HASH_FILE="$VENV_DIR/.requirements.sha256"
APP_HOST="127.0.0.1"
APP_PID=""
HOOKDECK_PID=""

log() {
  printf '[debug-o-rally] %s\n' "$*"
}

fail() {
  printf '[debug-o-rally] ERROR: %s\n' "$*" >&2
  exit 1
}

command_exists() {
  command -v "$1" >/dev/null 2>&1
}

add_path_entry() {
  local path_entry="$1"

  if [[ ! -d "$path_entry" ]]; then
    return
  fi

  case ":$PATH:" in
    *":$path_entry:"*) ;;
    *) export PATH="${PATH:+$PATH:}$path_entry" ;;
  esac
}

add_common_cli_paths() {
  add_path_entry "$HOME/.local/bin"
  add_path_entry "$HOME/bin"
  add_path_entry "/opt/homebrew/bin"
  add_path_entry "/usr/local/bin"
}

cleanup() {
  trap - INT TERM EXIT

  if [[ -n "${HOOKDECK_PID:-}" ]] && kill -0 "$HOOKDECK_PID" >/dev/null 2>&1; then
    log "Stopping Hookdeck..."
    kill "$HOOKDECK_PID" >/dev/null 2>&1 || true
  fi

  if [[ -n "${APP_PID:-}" ]] && kill -0 "$APP_PID" >/dev/null 2>&1; then
    log "Stopping app..."
    kill "$APP_PID" >/dev/null 2>&1 || true
  fi

  wait "$HOOKDECK_PID" >/dev/null 2>&1 || true
  wait "$APP_PID" >/dev/null 2>&1 || true
}

trap cleanup INT TERM EXIT

pick_python() {
  if command_exists python3.12; then
    command -v python3.12
    return
  fi

  if command_exists python3; then
    command -v python3
    return
  fi

  fail "Python 3.12 or newer is required, but python3.12/python3 was not found."
}

verify_python_version() {
  local python_bin="$1"
  "$python_bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' \
    || fail "$python_bin must be Python 3.12 or newer."
}

requirements_hash() {
  if command_exists sha256sum; then
    sha256sum "$REQUIREMENTS_FILE" | awk '{print $1}'
  elif command_exists shasum; then
    shasum -a 256 "$REQUIREMENTS_FILE" | awk '{print $1}'
  else
    fail "Could not find sha256sum or shasum to track dependency changes."
  fi
}

load_port_from_env_file() {
  if [[ -n "${PORT:-}" || ! -f "$ROOT_DIR/.env" ]]; then
    return
  fi

  local env_port
  env_port="$(
    awk -F= '
      /^[[:space:]]*PORT[[:space:]]*=/ {
        value = $0
        sub(/^[[:space:]]*PORT[[:space:]]*=[[:space:]]*/, "", value)
        sub(/[[:space:]]*#.*/, "", value)
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
        gsub(/^["'\'']|["'\'']$/, "", value)
        print value
        exit
      }
    ' "$ROOT_DIR/.env"
  )"

  if [[ -n "$env_port" ]]; then
    export PORT="$env_port"
  fi
}

open_monitor_url() {
  local url="$1"

  if command_exists open; then
    open "$url" >/dev/null 2>&1 || log "Monitor URL: $url"
  elif command_exists xdg-open; then
    xdg-open "$url" >/dev/null 2>&1 || log "Monitor URL: $url"
  else
    log "Monitor URL: $url"
  fi
}

wait_for_app() {
  local url="$1"
  local attempts=60

  log "Waiting for app health check at $url..."
  for ((attempt = 1; attempt <= attempts; attempt += 1)); do
    if python -c 'import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=1).read()' "$url" >/dev/null 2>&1; then
      log "App is ready."
      return
    fi

    if [[ -n "${APP_PID:-}" ]] && ! kill -0 "$APP_PID" >/dev/null 2>&1; then
      fail "The app exited before becoming healthy."
    fi

    sleep 0.5
  done

  fail "Timed out waiting for the app to become healthy."
}

PYTHON_BIN="$(pick_python)"
verify_python_version "$PYTHON_BIN"

if [[ ! -d "$VENV_DIR" ]]; then
  log "Creating virtual environment at .venv..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"
add_common_cli_paths

if [[ ! -f "$REQUIREMENTS_FILE" ]]; then
  fail "requirements.txt was not found."
fi

CURRENT_REQUIREMENTS_HASH="$(requirements_hash)"
INSTALLED_REQUIREMENTS_HASH=""
if [[ -f "$REQUIREMENTS_HASH_FILE" ]]; then
  INSTALLED_REQUIREMENTS_HASH="$(<"$REQUIREMENTS_HASH_FILE")"
fi

if [[ "$CURRENT_REQUIREMENTS_HASH" != "$INSTALLED_REQUIREMENTS_HASH" ]]; then
  log "Installing Python dependencies..."
  python -m pip install --upgrade pip
  python -m pip install -r "$REQUIREMENTS_FILE"
  printf '%s\n' "$CURRENT_REQUIREMENTS_HASH" > "$REQUIREMENTS_HASH_FILE"
else
  log "Python dependencies are up to date."
fi

if [[ ! -f "$ROOT_DIR/.env" && -f "$ROOT_DIR/.env.example" ]]; then
  cp "$ROOT_DIR/.env.example" "$ROOT_DIR/.env"
  log "Created .env from .env.example. Set LINEAR_WEBHOOK_SECRET before starting the app."
fi

load_port_from_env_file
PORT="${PORT:-8787}"
HEALTH_URL="http://$APP_HOST:$PORT/healthz"
MONITOR_URL="http://$APP_HOST:$PORT/runs"

if ! command_exists hookdeck; then
  fail "Hookdeck CLI is required. Install it and authenticate before running this script."
fi

if ! command_exists codex; then
  fail "Codex CLI is required. Install it or add it to PATH before running this script."
fi

log "Using Codex CLI: $(command -v codex)"

log "Starting app on $APP_HOST:$PORT..."
uvicorn app:app --host "$APP_HOST" --port "$PORT" --reload &
APP_PID="$!"

wait_for_app "$HEALTH_URL"

log "Starting Hookdeck forwarding to /linear-webhook..."
hookdeck listen "$PORT" linear --path /linear-webhook &
HOOKDECK_PID="$!"

log "Opening monitor: $MONITOR_URL"
open_monitor_url "$MONITOR_URL"

log "App PID: $APP_PID; Hookdeck PID: $HOOKDECK_PID. Press Ctrl-C to stop both."

while true; do
  if ! kill -0 "$APP_PID" >/dev/null 2>&1; then
    log "App process exited."
    exit 1
  fi

  if ! kill -0 "$HOOKDECK_PID" >/dev/null 2>&1; then
    log "Hookdeck process exited."
    exit 1
  fi

  sleep 1
done
