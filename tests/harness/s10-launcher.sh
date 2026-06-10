#!/usr/bin/env bash
# s10-launcher.sh — owner-driven S10 real-hw acceptance gate for V1.
#
# Runs the regression test from the fix/sink-wedge-v1 branch against the
# /tmp branch-built voicegod binary on an ISOLATED socket (NOT the live
# /run/user/$UID/voicego/voicego.sock that current PID 1855 holds).
#
# Expected runtime: ~5 minutes of speech-y noise out of the audio device.
# Orca stays on speechdispatcherfactory (the safety net) — owner's screen
# reader is unaffected; only voicego's audio output mixes in via dmix.
#
# Owner runs this when ready. spd-say announces start + completion.

set -u
HARNESS_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$HARNESS_DIR/lib-common.sh"

BIN=/tmp/voicego-v1-build/voicegod
VOICEGO_DIR=/home/evgeniynekrasov/code/a11y-stack/voicego

if [ ! -x "$BIN" ]; then
  spd_important "S10 не запустится. Бинарь $BIN отсутствует."
  echo "FATAL: $BIN missing — rebuild via Claude harness step." >&2
  exit 1
fi

cd "$VOICEGO_DIR"

# Sanity — branch is fix/sink-wedge-v1.
BRANCH=$(git branch --show-current)
echo "branch: $BRANCH"
if [ "$BRANCH" != "fix/sink-wedge-v1" ]; then
  spd_important "Внимание. Текущая ветка не фикс синк ведж в один."
  echo "WARN: not on fix/sink-wedge-v1 (currently: $BRANCH)" >&2
fi

# Test plugin discovery — the S10 test writes a config that points
# plugin_dir at $HOME/.local/libexec/voicego. Owner's installed plugins
# live there already (prod path). Confirm the BRANCH binary can find
# matching engine plugins; we copied branch-built engines next to
# voicegod, but the test config currently expects the prod plugin path.
# Keeping prod plugins (last installed v2.0.3-RC) is fine for the
# acceptance: the wedge fix lives entirely in voicegod itself, the
# engines are unchanged. Just verify they exist.
PLUGIN_DIR="$HOME/.local/libexec/voicego"
for p in voicego-engine-espeak voicego-engine-espeak-ng voicego-engine-rhvoice; do
  if [ ! -x "$PLUGIN_DIR/$p" ]; then
    spd_important "S10 не запустится. Плагин $p отсутствует в либ экзек."
    echo "FATAL: $PLUGIN_DIR/$p missing" >&2
    exit 1
  fi
done

spd_important "S10 запускается. Ожидай пять минут шума на аудио устройстве. Орка остаётся на спд."

BUNDLE="$DEBUG_DIR/s10-$(ts)"
mkdir -p "$BUNDLE"
LOG="$BUNDLE/s10.log"

echo "=== S10 launcher @ $(ts) ==="
echo "binary:   $BIN"
echo "branch:   $BRANCH HEAD=$(git rev-parse --short HEAD)"
echo "bundle:   $BUNDLE"
echo

# Run the test. The test:
#   - spawns $BIN on /tmp/voicegod-test-s10.sock,
#   - hammers it via a Go SSIPClient for 300 s with 5 clients in thrash mode,
#   - asserts: 0 wedges(>4s), 0 ErrSinkDead, goroutine delta <20.
# We capture full stdout to the bundle for the architect.
VOICEGO_S10_HAMMER=1 VOICEGO_S10_BIN="$BIN" \
  go test \
    -tags=alsa_real,jack_real \
    -timeout 10m -v \
    -run TestS10RealHWHammerAcceptance \
    ./cmd/voicegod/... \
    2>&1 | tee "$LOG"
RC=${PIPESTATUS[0]}

echo
echo "=== S10 exit code: $RC ==="

if [ $RC -eq 0 ]; then
  spd_important "S10 пройден. V1 фикс работает на железе."
else
  spd_important "S10 не пройден. Смотри лог."
fi

# Pull the three numerical metrics from the test log into a summary.
{
  echo "## S10 numerical gate (extracted from test log)"
  grep -E 'wedge|ErrSinkDead|goroutine_delta|SPEAK wedged|cap' "$LOG" | head -30
  echo ""
  echo "## Full log: $LOG"
} > "$BUNDLE/summary.txt"

cat "$BUNDLE/summary.txt"
exit $RC
