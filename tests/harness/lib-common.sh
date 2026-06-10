#!/usr/bin/env bash
# lib-common.sh — shared helpers for the stall-capture harness.
#
# Sourced by capture-light.sh, capture-quit.sh, recover.sh.
# Provides: SPD say (independent audio channel), bundle dir, timestamp.

# Always strip LD_PRELOAD (proxychains hooks in claude-code shells).
unset LD_PRELOAD

DEBUG_DIR="${DEBUG_DIR:-$HOME/code/a11y-stack/voicego-orca/debug}"
HARNESS_DIR="${HARNESS_DIR:-$DEBUG_DIR/harness}"
PPROF_ADDR="${PPROF_ADDR:-http://127.0.0.1:6060}"

ts() { date +%Y%m%d-%H%M%S; }

# Voicegod PID (best-effort). Empty if not running.
voicegod_pid() { pgrep -x voicegod | head -1; }

# Bundle dir for one capture run.
make_bundle_dir() {
  local stamp; stamp=$(ts)
  local dir="$DEBUG_DIR/stall-${stamp}"
  mkdir -p "$dir"
  echo "$dir"
}

# spd-say wrappers — safety-net audio channel.
# Uses speech-dispatcher directly (NOT voicego), so works even when voicego is wedged.
spd() {
  local msg="$1"; local prio="${2:-text}"
  # -P prio: important / message / text / notification / progress
  # -l ru: Russian default — owner is RU-speaking
  # -w: wait until spoken (blocks); we want serial confirms
  timeout 5 spd-say -w -l ru -P "$prio" "$msg" 2>/dev/null || true
}
spd_important() { spd "$1" important; }
spd_text()      { spd "$1" text; }

# Verify spd is alive — silent return code only.
spd_alive() {
  timeout 2 spd-say -w -P important -l ru "" >/dev/null 2>&1
}
