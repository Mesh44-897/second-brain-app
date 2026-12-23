#!/bin/bash
# Unload and remove the Second Brain launchd agents (data is left untouched).
set -euo pipefail

AGENTS_DIR="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

for template in "$APP_DIR"/scripts/launchd/*.plist.template; do
  label="$(basename "$template" .plist.template)"
  launchctl bootout "$DOMAIN/$label" >/dev/null 2>&1 || true
  rm -f "$AGENTS_DIR/$label.plist"
  echo "Removed $label"
done
