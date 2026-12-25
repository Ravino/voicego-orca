# Troubleshooting

## Orca is silent after selecting voicego

The plugin should never let this happen — if voicego is unreachable at
factory init or its connection drops mid-session, the fallback module
rewrites Orca's settings to point back at speech-dispatcher and reloads
the speech server (see `voicego_orca/fallback.py`).

If for any reason the fallback failed and Orca is silent:

1. Stop Orca: `orca --quit`
2. Manually edit `~/.local/share/orca/user-settings.conf` (Orca 48.x
   JSON backend; Orca ≥ 50 also has a dconf/GSettings layer):
   - Set `speechServerFactory` to `'speechdispatcherfactory'` in
     `general` and in the active `profiles.<name>` block
   - Reset `speechServerInfo` to the speech-dispatcher default (or
     delete the key; Orca repopulates it on next start)
3. Restart Orca: `orca --replace`

Orca will be back on speech-dispatcher. File a bug report; the fallback
not firing in this case is a v0.2 regression.

## piper × ALSA crackling

Known Phase-5 voicego issue (see `voicego/docs/ROADMAP.md`). Workarounds
until fixed: switch the voicego sink to JACK, or pick a different engine
(espeak-ng is the latency-tier default).

## piper rate hotkey works, but pitch + volume don't

By design. piper uses a VITS model that bakes timbre into the model
itself; per-utterance pitch/volume aren't part of its API. Voicego logs
a one-shot WARN per process per knob, then is silent. Pick a different
engine if you need fine-grained pitch/volume control.

## INDEX MARK / word-level highlighting in say-all

Sentence-granularity only on piper (Phase 4.10 carve-out — sherpa-onnx
VITS exposes only per-sentence callbacks). The other three engines
(espeak-ng / rhvoice / classic espeak) honour INDEX MARK at word level.
