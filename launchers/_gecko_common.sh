#!/usr/bin/env bash
# Shared launcher logic for Gecko browsers (Zen, Firefox, LibreWolf). Sourced, not run.
#
# Starts the browser with a dedicated automation profile and WebDriver BiDi on 127.0.0.1:<port>.
# Your everyday profile is never touched: -no-remote plus a separate -profile lets this instance
# run next to a browser you already have open.
#
# Usage (from a wrapper such as launch_zen.sh):
#   gecko_main <name> <candidate binary>... -- "$@"
#
# Options understood by every wrapper:
#   --port N        BiDi port (default 9222, or $BIDI_PORT)
#   --profile DIR   profile directory (default <data root>/profiles/<name>)
#   --headless      start without a window
#   --status        report whether the instance is running, then exit
#   --stop          stop the instance this launcher started, then exit
#   --restart       stop it (if running) and start it again, which frees a stuck BiDi session
#   anything else   passed to the browser (for example a start URL)
#
# Environment:
#   BIDI_BROWSER_BIN   explicit browser executable
#   BIDI_BROWSER_HOME  data root (default ${HERMES_HOME:-~/.hermes}/plugin-data/bidi-browser)

set -euo pipefail

_here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

_port_open() {
  # bash's /dev/tcp works on macOS and Linux without nc.
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

_find_binary() {
  local candidate
  if [[ -n "${BIDI_BROWSER_BIN:-}" ]]; then
    [[ -x "$BIDI_BROWSER_BIN" ]] && { echo "$BIDI_BROWSER_BIN"; return 0; }
    echo "BIDI_BROWSER_BIN is set but not executable: $BIDI_BROWSER_BIN" >&2
    return 1
  fi
  for candidate in "$@"; do
    if [[ "$candidate" == /* ]]; then
      [[ -x "$candidate" ]] && { echo "$candidate"; return 0; }
    elif command -v "$candidate" >/dev/null 2>&1; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

gecko_main() {
  local name="$1"; shift
  local candidates=()
  while [[ $# -gt 0 && "$1" != "--" ]]; do candidates+=("$1"); shift; done
  [[ "${1:-}" == "--" ]] && shift

  local data_root="${BIDI_BROWSER_HOME:-${HERMES_HOME:-$HOME/.hermes}/plugin-data/bidi-browser}"
  local port="${BIDI_PORT:-9222}"
  local profile="" action="start" headless=0
  local passthrough=()

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --port) [[ $# -ge 2 ]] || { echo "--port requires a value" >&2; return 1; }; port="$2"; shift 2 ;;
      --profile) [[ $# -ge 2 ]] || { echo "--profile requires a value" >&2; return 1; }; profile="$2"; shift 2 ;;
      --headless) headless=1; shift ;;
      --status) action="status"; shift ;;
      --stop) action="stop"; shift ;;
      --restart) action="restart"; shift ;;
      -h|--help) sed -n '2,23p' "$_here/_gecko_common.sh"; return 0 ;;
      *) passthrough+=("$1"); shift ;;
    esac
  done

  profile="${profile:-$data_root/profiles/$name}"
  local run_dir="$data_root/run"
  local pid_file="$run_dir/$name.pid"
  local port_file="$run_dir/$name.port"
  local log_file="$run_dir/$name.log"
  local ws_url="ws://127.0.0.1:$port/session"

  local pid="" running_port=""
  if [[ -f "$pid_file" ]]; then
    pid="$(cat "$pid_file")"
    kill -0 "$pid" 2>/dev/null || pid=""
  fi
  if [[ -n "$pid" && -f "$port_file" ]]; then
    running_port="$(cat "$port_file")"
  fi

  case "$action" in
    status)
      if [[ -n "$pid" ]]; then
        local check_port="${running_port:-$port}"
        echo "$name running (pid $pid), BiDi $( _port_open "$check_port" && echo "listening on ws://127.0.0.1:$check_port/session" || echo "not listening on $check_port")"
      else
        echo "$name not running (no live pid in $pid_file)"
        return 1
      fi
      return 0 ;;
    stop)
      if [[ -z "$pid" ]]; then echo "$name is not running"; rm -f "$pid_file" "$port_file"; return 0; fi
      kill "$pid"
      for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
      kill -0 "$pid" 2>/dev/null && kill -9 "$pid"
      rm -f "$pid_file" "$port_file"
      echo "stopped $name (pid $pid)"
      return 0 ;;
    restart)
      # Frees a BiDi session left behind by a crashed client (Gecko never drops it on its own).
      if [[ -n "$pid" ]]; then
        kill "$pid"
        for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
        kill -0 "$pid" 2>/dev/null && kill -9 "$pid"
        rm -f "$pid_file" "$port_file"
        echo "stopped $name (pid $pid)"
        pid=""
      fi
      for _ in $(seq 1 50); do _port_open "${running_port:-$port}" || break; sleep 0.1; done ;;
  esac

  if [[ -n "$pid" ]]; then
    local actual_port="${running_port:-$port}"
    echo "$name already running (pid $pid). BiDi: ws://127.0.0.1:$actual_port/session"
    if [[ "$actual_port" != "$port" ]]; then
      echo "Note: requested --port $port, but this instance is on port $actual_port. Use --restart --port $port to switch." >&2
    fi
    return 0
  fi
  if _port_open "$port"; then
    echo "Port $port is already in use by another process. Pick another with --port." >&2
    return 1
  fi

  local bin
  if ! bin="$(_find_binary "${candidates[@]}")"; then
    echo "Could not find $name. Install it or set BIDI_BROWSER_BIN. Looked for: ${candidates[*]}" >&2
    return 1
  fi

  mkdir -p "$profile" "$run_dir"
  cp "$_here/user.js" "$profile/user.js"

  local args=(-no-remote -profile "$profile" --remote-debugging-port "$port")
  [[ "$headless" == 1 ]] && args+=(--headless)

  nohup "$bin" "${args[@]}" ${passthrough[@]+"${passthrough[@]}"} >"$log_file" 2>&1 &
  pid=$!
  echo "$pid" >"$pid_file"
  echo "$port" >"$port_file"

  for _ in $(seq 1 150); do
    if _port_open "$port"; then
      echo "$name started (pid $pid)"
      echo "  profile: $profile"
      echo "  log:     $log_file"
      echo "  BiDi:    $ws_url"
      return 0
    fi
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "$name exited during startup. Last log lines:" >&2
      tail -n 20 "$log_file" >&2 || true
      rm -f "$pid_file" "$port_file"
      return 1
    fi
    sleep 0.1
  done
  echo "$name is running (pid $pid) but BiDi did not open port $port within 15 s. See $log_file" >&2
  return 1
}
