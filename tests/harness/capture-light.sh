#!/usr/bin/env bash
# capture-light.sh — non-destructive stall snapshot.
#
# Trigger: owner runs this from a terminal (or hotkey) the moment they
# notice "engine X went silent" while Orca is still on voicego.
#
# Does NOT kill voicegod, does NOT touch dconf, does NOT change anything.
# Reads pprof via the existing 127.0.0.1:6060 endpoint (owner enabled it on
# 2026-05-30 in voicegod.toml — confirmed alive).
#
# Captures two pprof goroutine dumps ~3 s apart so the analyst can diff:
# any goroutine whose stack didn't move between snapshots is stuck.

set -u
HARNESS_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$HARNESS_DIR/lib-common.sh"

BUNDLE=$(make_bundle_dir)
LOG="$BUNDLE/CAPTURE.log"
exec > >(tee -a "$LOG") 2>&1

echo "=== capture-light.sh @ $(ts) ==="
echo "bundle: $BUNDLE"
echo "voicegod PID: $(voicegod_pid)"
echo

spd_important "Снимок один из двух начинаю."

# --- 1. pprof goroutine + heap + mutex + block — snapshot A ----------
echo "--- snapshot A (pprof) ---"
curl -sS --max-time 5 "$PPROF_ADDR/debug/pprof/goroutine?debug=2" \
  > "$BUNDLE/A-goroutine-debug2.txt" || echo "WARN: goroutine A failed"
curl -sS --max-time 5 "$PPROF_ADDR/debug/pprof/goroutine?debug=1" \
  > "$BUNDLE/A-goroutine-debug1.txt" || true
curl -sS --max-time 5 "$PPROF_ADDR/debug/pprof/heap?debug=1" \
  > "$BUNDLE/A-heap.txt" || true
curl -sS --max-time 5 "$PPROF_ADDR/debug/pprof/mutex?debug=1" \
  > "$BUNDLE/A-mutex.txt" || true
curl -sS --max-time 5 "$PPROF_ADDR/debug/pprof/block?debug=1" \
  > "$BUNDLE/A-block.txt" || true
echo "snapshot A lines: $(wc -l < "$BUNDLE/A-goroutine-debug2.txt" 2>/dev/null)"

# --- 2. Auxiliary state IMMEDIATELY (while voicegod is in stall state) ---

# ALSA pcm status — show which sink the process touches + the state field.
# State values: OPEN / SETUP / PREPARED / RUNNING / XRUN / DRAINING / PAUSED / SUSPENDED / DISCONNECTED.
# XRUN / DISCONNECTED / SUSPENDED are the bad-state suspects for the shared
# sink hypothesis.
echo "--- ALSA pcm state (all subs) ---"
for f in /proc/asound/card*/pcm*/sub*/status; do
  [ -f "$f" ] || continue
  echo "## $f"
  cat "$f"
  echo
done > "$BUNDLE/alsa-pcm-status.txt" 2>&1

# JACK port graph + xrun count (if jackd journal available).
echo "--- JACK port graph ---"
jack_lsp -c > "$BUNDLE/jack-lsp-connections.txt" 2>&1 || true
jack_lsp -p > "$BUNDLE/jack-lsp-properties.txt" 2>&1 || true

# voicegod process / thread / CPU sample (0% CPU + many threads in S = idle stuck).
PID=$(voicegod_pid)
if [ -n "$PID" ]; then
  echo "--- voicegod ps + thread states ---"
  ps -L -p "$PID" -o pid,tid,stat,wchan,cmd 2>&1 > "$BUNDLE/voicegod-threads.txt"
  top -p "$PID" -H -b -n 1 2>&1 | tail -30 > "$BUNDLE/voicegod-top-threads.txt"
  echo "--- open fds (sockets + pcm) ---"
  ls -la /proc/$PID/fd/ 2>&1 > "$BUNDLE/voicegod-fds.txt"
  # Engine subprocs.
  echo "--- engine subprocesses ---"
  ps --ppid "$PID" -o pid,stat,cmd 2>&1 > "$BUNDLE/engine-subprocs.txt"
  # Each engine subproc CPU sample (0% on all → no synthesis happening).
  for child in $(ps --ppid "$PID" -o pid= 2>/dev/null); do
    top -p "$child" -b -n 1 2>&1 | tail -3 >> "$BUNDLE/engine-cpu.txt"
  done
fi

# --- 3. Sleep ~3s, snapshot B ------------------------------------------
echo "--- waiting 3 s before snapshot B ---"
sleep 3

echo "--- snapshot B (pprof) ---"
curl -sS --max-time 5 "$PPROF_ADDR/debug/pprof/goroutine?debug=2" \
  > "$BUNDLE/B-goroutine-debug2.txt" || echo "WARN: goroutine B failed"
curl -sS --max-time 5 "$PPROF_ADDR/debug/pprof/heap?debug=1" \
  > "$BUNDLE/B-heap.txt" || true
echo "snapshot B lines: $(wc -l < "$BUNDLE/B-goroutine-debug2.txt" 2>/dev/null)"

# --- 4. Journal window — covers the stall window ----------------------
echo "--- journalctl voicegod (last 5 min) ---"
journalctl --user -u voicegod.service --since '5 min ago' --no-pager \
  > "$BUNDLE/voicegod-journal.log" 2>&1
echo "journal lines: $(wc -l < "$BUNDLE/voicegod-journal.log")"

# Last SSIP cmd + last meaningful slog line — quick correlation.
echo "--- journal tail (last 50) ---"
tail -50 "$BUNDLE/voicegod-journal.log" > "$BUNDLE/voicegod-journal-tail.log"

# --- 5. Stuck-goroutine quick diff (A vs B) ---------------------------
echo "--- quick diff A vs B (first 60 lines) ---"
diff <(awk '/^goroutine /{print; getline; print}' "$BUNDLE/A-goroutine-debug2.txt" 2>/dev/null) \
     <(awk '/^goroutine /{print; getline; print}' "$BUNDLE/B-goroutine-debug2.txt" 2>/dev/null) \
  > "$BUNDLE/AB-quickdiff.txt" 2>&1 || true
echo "(file: AB-quickdiff.txt)"

# --- 6. Counts of suspicious goroutines (the shared-sink hypothesis) ---
{
  echo "## triple worker run loops in A:"
  grep -c 'tripleWorker.*\.run\|dispatch\.(\*tripleWorker)' "$BUNDLE/A-goroutine-debug2.txt" || true
  echo "## triple worker stuck in s.Write/submit in A:"
  grep -c 'alsa.*submit\|jack2.*submit\|writer.*submit' "$BUNDLE/A-goroutine-debug2.txt" || true
  echo "## ALSA writer.run goroutines in A (should be 1 per opened sink module):"
  grep -c 'alsa\.(\*writer)\.run\|jack2\.(\*writer)\.run' "$BUNDLE/A-goroutine-debug2.txt" || true
  echo "## sinkCache.getOrOpen / entry.once.Do callers parked in A:"
  grep -c 'sinkCache.*getOrOpen\|sink\.go:13[0-9]\|once\.Do' "$BUNDLE/A-goroutine-debug2.txt" || true
  echo "## EnsureReady waiters parked in A:"
  grep -c 'ensureReadyOn\|p\.spawnReq\|case res := <-resp' "$BUNDLE/A-goroutine-debug2.txt" || true
} > "$BUNDLE/A-counts.txt"

echo
echo "=== bundle complete: $BUNDLE ==="
ls -la "$BUNDLE"
echo

spd_important "Снимок собран. Папка: stall тире $(basename "$BUNDLE" | sed 's/stall-//; s/-/ /')."
