#!/bin/bash
# Render and load the loopback-only launchd agents for this checkout.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$APP_DIR/.venv/bin/python"
LOG_DIR="$APP_DIR/second-brain-data/logs"
AGENTS_DIR="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"

if [ ! -x "$PYTHON" ]; then
  echo "Python virtualenv not found at $PYTHON" >&2
  echo "Set up .venv as described in README.md first." >&2
  exit 1
fi

# Fail early if manual dev servers occupy the loopback ports, otherwise the
# KeepAlive agents would crash-loop instead of serving the app.
DOMAIN="gui/$(id -u)"
for spec in "8000:com.secondbrain.backend" "8501:com.secondbrain.frontend"; do
  port="${spec%%:*}"
  label="${spec#*:}"
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    if ! launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
      echo "Port $port is already in use by a manual process." >&2
      echo "Stop the manually started backend/frontend first, then re-run this script." >&2
      exit 1
    fi
  fi
done

mkdir -p "$AGENTS_DIR" "$APP_DIR/second-brain-data" "$LOG_DIR" "$APP_DIR/backup"
chmod 700 "$APP_DIR/second-brain-data" "$LOG_DIR" "$APP_DIR/backup"

for template in "$APP_DIR"/scripts/launchd/*.plist.template; do
  label="$(basename "$template" .plist.template)"
  destination="$AGENTS_DIR/$label.plist"

  sed \
    -e "s|__APP_DIR__|$APP_DIR|g" \
    -e "s|__PYTHON__|$PYTHON|g" \
    -e "s|__LOG_DIR__|$LOG_DIR|g" \
    "$template" > "$destination"
  chmod 600 "$destination"

  launchctl bootout "$DOMAIN/$label" >/dev/null 2>&1 || true
  launchctl bootstrap "$DOMAIN" "$destination"
  echo "Installed and loaded $label"
done

echo
echo "Check status with: bash scripts/ops.sh status"
