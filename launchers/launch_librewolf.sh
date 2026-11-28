#!/usr/bin/env bash
# Launch stock LibreWolf with a dedicated automation profile and WebDriver BiDi on 127.0.0.1:9222.
# Runs alongside your everyday LibreWolf window; your own profile is never used.
#
#   ./launchers/launch_librewolf.sh               # start (idempotent)
#   ./launchers/launch_librewolf.sh --status | --stop | --restart | --port 9223 | --headless
#
# LibreWolf is Firefox with stricter defaults (resistFingerprinting, cookies cleared on exit).
# Remote automation still works; the dedicated profile keeps those defaults.
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_gecko_common.sh"

gecko_main librewolf \
  "/Applications/LibreWolf.app/Contents/MacOS/librewolf" \
  "$HOME/Applications/LibreWolf.app/Contents/MacOS/librewolf" \
  librewolf \
  /usr/lib/librewolf/librewolf /opt/librewolf/librewolf \
  -- "$@"
