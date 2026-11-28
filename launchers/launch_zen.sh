#!/usr/bin/env bash
# Launch stock Zen with a dedicated automation profile and WebDriver BiDi on 127.0.0.1:9222.
# Runs alongside your everyday Zen window; your own profile is never used.
#
#   ./launchers/launch_zen.sh                 # start (idempotent)
#   ./launchers/launch_zen.sh https://example.com
#   ./launchers/launch_zen.sh --status | --stop | --restart | --port 9223 | --headless
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_gecko_common.sh"

gecko_main zen \
  "/Applications/Zen.app/Contents/MacOS/zen" \
  "$HOME/Applications/Zen.app/Contents/MacOS/zen" \
  zen zen-browser \
  /opt/zen/zen /opt/zen-browser/zen \
  -- "$@"
