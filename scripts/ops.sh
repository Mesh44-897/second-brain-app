#!/bin/bash
# Start/stop/status/restart helpers for the loopback-only Second Brain stack.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AGENTS_DIR="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
BACKEND_LABEL="com.secondbrain.backend"
FRONTEND_LABEL="com.secondbrain.frontend"
BACKUP_LABEL="com.secondbrain.backup"
SERVICE_LABELS=("$BACKEND_LABEL" "$FRONTEND_LABEL")

http_ok() {
  curl -fsS --max-time 2 "http://127.0.0.1:$1$2" >/dev/null 2>&1
}

print_status() {
  echo "Launchd agents:"
  for label in "${SERVICE_LABELS[@]}" "$BACKUP_LABEL"; do
    if launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
      echo "  [loaded] $label"
    else
      echo "  [not loaded] $label"
    fi
  done
  echo "Configured models:"
  if [ -x "$APP_DIR/.venv/bin/python" ]; then
    (cd "$APP_DIR" && "$APP_DIR/.venv/bin/python" -m backend.config show) 2>/dev/null | sed 's/^/  /' || true
  fi
  echo "Loopback health:"
  if http_ok 8000 /health; then
    echo "  [ok]   backend   http://127.0.0.1:8000"
  else
    echo "  [down] backend   http://127.0.0.1:8000"
  fi
  if http_ok 8501 /_stcore/health; then
    echo "  [ok]   frontend  http://127.0.0.1:8501"
  else
    echo "  [down] frontend  http://127.0.0.1:8501"
  fi
  if http_ok 11434 /api/tags; then
    echo "  [ok]   ollama    http://127.0.0.1:11434"
  else
    echo "  [down] ollama    http://127.0.0.1:11434 (managed separately)"
  fi
}

start_services() {
  for label in "${SERVICE_LABELS[@]}"; do
    plist="$AGENTS_DIR/$label.plist"
    if [ ! -f "$plist" ]; then
      echo "Missing $plist. Run scripts/install_launchd.sh first." >&2
      exit 1
    fi
    if launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
      launchctl kickstart -k "$DOMAIN/$label" >/dev/null 2>&1 || true
    else
      launchctl bootstrap "$DOMAIN" "$plist"
    fi
  done

  for _ in $(seq 1 30); do
    if http_ok 8000 /health && http_ok 8501 /_stcore/health; then
      break
    fi
    sleep 1
  done

  print_status
  if ! http_ok 8000 /health || ! http_ok 8501 /_stcore/health; then
    echo "Services did not become healthy within 30 seconds." >&2
    exit 1
  fi
}

stop_services() {
  for label in "${SERVICE_LABELS[@]}"; do
    launchctl bootout "$DOMAIN/$label" >/dev/null 2>&1 || true
  done
  echo "Stopped backend and frontend agents. Ollama is managed separately."
}

case "${1:-status}" in
  status)
    print_status
    ;;
  start)
    start_services
    ;;
  stop)
    stop_services
    ;;
  restart)
    stop_services
    sleep 1
    start_services
    ;;
  backup)
    cd "$APP_DIR"
    "$APP_DIR/.venv/bin/python" -m backend.backups create
    ;;
  notes)
    cd "$APP_DIR"
    notes_command="${2:-status}"
    case "$notes_command" in
      status|check|tools|export)
        "$APP_DIR/.venv/bin/python" -m backend.notes_mcp "$notes_command"
        ;;
      *)
        echo "Usage: bash scripts/ops.sh notes {status|check|tools|export}" >&2
        exit 2
        ;;
    esac
    ;;
  model|vision-model)
    cd "$APP_DIR"
    command_name="$1"
    if [ "$command_name" = "vision-model" ]; then
      config_command="set-vision-model"
      env_name="OLLAMA_VISION_MODEL"
    else
      config_command="set-chat-model"
      env_name="OLLAMA_CHAT_MODEL"
    fi
    if [ -z "${2:-}" ] || [ "${2:-}" = "show" ]; then
      "$APP_DIR/.venv/bin/python" -m backend.config show
    elif [ "${2:-}" = "--help" ] || [ "${2:-}" = "-h" ]; then
      echo "Usage: bash scripts/ops.sh {model|vision-model} [name]"
    else
      new_model="$2"
      "$APP_DIR/.venv/bin/python" -m backend.config "$config_command" "$new_model"
      if ! curl -fsS --max-time 2 "http://127.0.0.1:11434/api/tags" 2>/dev/null | "$APP_DIR/.venv/bin/python" -c '
import json, sys
want = sys.argv[1]
try:
    names = {m.get("name") for m in json.load(sys.stdin).get("models", [])}
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if want in names or f"{want}:latest" in names else 1)
' "$new_model"; then
        echo "Warning: Ollama does not have '$new_model' yet. Pull it with: ollama pull $new_model" >&2
      fi
      echo "Apply $env_name with: bash scripts/ops.sh restart"
    fi
    ;;
  *)
    echo "Usage: bash scripts/ops.sh {start|stop|restart|status|backup|notes [status|check|tools|export]|model [name]|vision-model [name]}" >&2
    exit 2
    ;;
esac
