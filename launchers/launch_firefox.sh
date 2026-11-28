#!/usr/bin/env bash
# Launch stock Firefox with a dedicated automation profile and WebDriver BiDi on 127.0.0.1:9222.
# Runs alongside your everyday Firefox window; your own profile is never used.
#
#   ./launchers/launch_firefox.sh                 # start (idempotent)
#   ./launchers/launch_firefox.sh --status | --stop | --restart | --port 9223 | --headless
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_gecko_common.sh"

gecko_main firefox \
  "/Applications/Firefox.app/Contents/MacOS/firefox" \
  "$HOME/Applications/Firefox.app/Contents/MacOS/firefox" \
  "/Applications/Firefox Developer Edition.app/Contents/MacOS/firefox" \
  "/Applications/Firefox Nightly.app/Contents/MacOS/firefox" \
  firefox firefox-esr \
  /usr/lib/firefox/firefox /opt/firefox/firefox /snap/bin/firefox \
  -- "$@"
