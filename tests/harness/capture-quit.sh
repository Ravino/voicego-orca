#!/usr/bin/env bash
# capture-quit.sh — DESTRUCTIVE fallback: SIGQUIT-based goroutine dump.
#
# Use ONLY when capture-light.sh's pprof endpoint stops responding
# (i.e. even the pprof HTTP listener is wedged). SIGQUIT dumps full goroutine
# traces to stderr (→ journal) and KILLS voicegod. systemd will Restart=on-failure
# respawn it after 2 s, but the owner LOSES all connected clients (Orca + spd-say
# helpers) until reconnect.
#
# Safety: announce destructiveness via spd-say, sleep 5 s for owner reaction,
# then proceed. The 5 s gives the owner time to abort with Ctrl-C if they
# changed their mind.

set -u
HARNESS_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$HARNESS_DIR/lib-common.sh"

PID=$(voicegod_pid)
if [ -z "$PID" ]; then
  spd_important "voicegod не запущен. Capture quit отменён."
  echo "voicegod not running"
  exit 1
fi

BUNDLE=$(make_bundle_dir)
LOG="$BUNDLE/CAPTURE-QUIT.log"
exec > >(tee -a "$LOG") 2>&1

echo "=== capture-quit.sh @ $(ts) ==="
echo "voicegod PID: $PID"

spd_important "Внимание. Capture quit убъёт voicegod через пять секунд. Ctrl C прерывает."
sleep 5

# Mark journal BEFORE the SIGQUIT so we know the boundary.
echo "BOUNDARY: capture-quit firing SIGQUIT in 1s for PID $PID" \
  | logger -t voicegod-harness

# Snapshot aux state BEFORE the kill (post-kill the process is gone).
ps -L -p "$PID" -o pid,tid,stat,wchan,cmd 2>&1 > "$BUNDLE/voicegod-threads-pre.txt"
for f in /proc/asound/card*/pcm*/sub*/status; do
  [ -f "$f" ] || continue
  echo "## $f"; cat "$f"; echo
done > "$BUNDLE/alsa-pcm-status-pre.txt"
jack_lsp -c > "$BUNDLE/jack-lsp-pre.txt" 2>&1 || true

# THE KILL.
kill -QUIT "$PID"
echo "SIGQUIT sent at $(ts)"

# Wait for systemd respawn (Restart=on-failure RestartSec=2s).
spd_important "SIGQUIT отправлен. Жду рестарт системы."
sleep 5

NEWPID=$(voicegod_pid)
if [ -n "$NEWPID" ]; then
  echo "voicegod respawned as PID $NEWPID"
  spd_important "voicegod рестартован. ПИД $NEWPID."
else
  echo "WARNING: voicegod did NOT respawn — systemd in failure-loop or service disabled"
  spd_important "Внимание. voicegod не рестартовался. Безопасный канал спд активен."
fi

# Pull the stack dump from journal — it lands as stderr lines.
journalctl --user -u voicegod.service --since '30 seconds ago' --no-pager \
  > "$BUNDLE/sigquit-dump-journal.log"
echo "journal lines: $(wc -l < "$BUNDLE/sigquit-dump-journal.log")"

echo
echo "=== bundle: $BUNDLE ==="
ls -la "$BUNDLE"
