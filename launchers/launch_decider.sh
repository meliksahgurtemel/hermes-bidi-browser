#!/usr/bin/env bash
# Start the local decision model for the reflexes: llama.cpp's llama-server with Liquid d1-2B.
#
#   ./launchers/launch_decider.sh            # start in the background (downloads ~1.1 GB on first run)
#   ./launchers/launch_decider.sh --status | --stop
#
# Then set the plugin to use it:  hermes config set plugins.entries.bidi-browser.settings.reflexes decider
#
# Needs llama.cpp build 11960 or newer (brew install llama.cpp). Environment:
#   BIDI_DECIDER_MODEL  Hugging Face repo:quant (default LiquidAI/d1-2B-GGUF:Q4_K_M)
#   BIDI_DECIDER_PORT   port (default 9931)
#   BIDI_DECIDER_VISION 1 to also load the vision projector (needed for decider_images)
set -euo pipefail

model="${BIDI_DECIDER_MODEL:-LiquidAI/d1-2B-GGUF:Q4_K_M}"
port="${BIDI_DECIDER_PORT:-9931}"
run_dir="${BIDI_BROWSER_HOME:-${HERMES_HOME:-$HOME/.hermes}/plugin-data/bidi-browser}/run"
pid_file="$run_dir/decider.pid"
log_file="$run_dir/decider.log"
mkdir -p "$run_dir"

pid=""
if [[ -f "$pid_file" ]]; then
  pid="$(cat "$pid_file")"
  kill -0 "$pid" 2>/dev/null || pid=""
fi

case "${1:-start}" in
  --status)
    if [[ -n "$pid" ]]; then echo "decider running (pid $pid) on http://127.0.0.1:$port/v1/systemone"; else echo "decider not running"; exit 1; fi
    exit 0 ;;
  --stop)
    if [[ -n "$pid" ]]; then kill "$pid"; rm -f "$pid_file"; echo "stopped decider (pid $pid)"; else echo "decider is not running"; fi
    exit 0 ;;
  start|"") ;;
  *) sed -n '2,13p' "$0"; exit 0 ;;
esac

if [[ -n "$pid" ]]; then
  echo "decider already running (pid $pid): http://127.0.0.1:$port/v1/systemone"
  exit 0
fi
if ! command -v llama-server >/dev/null 2>&1; then
  echo "llama-server not found. Install llama.cpp (macOS: brew install llama.cpp)." >&2
  exit 1
fi

# -b/-ub 8192: Liquid's recommended batch sizes for d1 (one forward pass over the whole state).
# -hf also fetches the vision projector (~0.2 GB) unless told not to; it's only needed for
# decider_images, so it's opt-in.
vision=(--no-mmproj)
[[ "${BIDI_DECIDER_VISION:-0}" == 1 ]] && vision=()
nohup llama-server -hf "$model" --host 127.0.0.1 --port "$port" -b 8192 -ub 8192 ${vision[@]+"${vision[@]}"} \
  >"$log_file" 2>&1 &
pid=$!
echo "$pid" >"$pid_file"
echo "starting decider (pid $pid); first run downloads the model. Log: $log_file"
for _ in $(seq 1 1200); do
  if grep -q "listening on" "$log_file" 2>/dev/null; then
    echo "decider ready: http://127.0.0.1:$port/v1/systemone"
    exit 0
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "llama-server exited. Last log lines:" >&2
    tail -n 20 "$log_file" >&2
    rm -f "$pid_file"
    exit 1
  fi
  sleep 0.5
done
echo "decider still starting after 10 minutes; see $log_file" >&2
exit 1
