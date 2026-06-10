#!/usr/bin/env python3
# voicego-orca-smoke.py — first end-to-end smoke for the voicego-orca speech
# server WITHOUT touching live Orca or speech-dispatcher.
#
# What this exercises:
#   voicego_orca.factory._SharedConnection  (the singleton SSIPClient
#     wrapping speechd.SSIPClient)
#     → speechd Python lib
#       → voicego SSIP socket (/run/user/<uid>/voicego/voicego.sock)
#         → voicegod dispatcher
#           → engine plugin (espeak-ng)
#             → jack2 sink → voicego:out_1
#
# What this does NOT do (safety preserved per owner constraint):
#   - No dconf write to /org/gnome/orca/.../speech-server-factory.
#   - No `voicego-orca enable`. Owner's Orca stays on speech-dispatcher.
#   - No speech-dispatcher state mutated. spd-say untouched, sd_dummy untouched.
#   - No mid-session reload of running Orca. The factory is imported and
#     driven in-process, NEVER plugged into a live Orca instance.
#
# Verdict: synthesise a short Russian phrase via the SAME code path Orca
# would run if `voicego-orca enable` had been issued, and confirm speech
# reaches voicego:out_1 (peak / RMS / voice-band cap).

from __future__ import annotations
import array
import json
import math
import os
import socket
import sys
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

import jack
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # voicego-orca/
# Allow running the smoke without `pip install`-ing the package: prepend the
# repo root to sys.path so `import voicego_orca` resolves to the working tree.
sys.path.insert(0, str(PROJECT_ROOT))

from voicego_orca.factory import _SharedConnection, _voicego_address  # noqa: E402
import speechd  # noqa: E402

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
PHRASE_RU = "Раз два три четыре пять шесть семь"


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def jack_capture_during(speak_fn, capture_s: float = 6.0,
                        source_port: str = "voicego:out_1") -> np.ndarray:
    """Tap a JACK port for capture_s while speak_fn() runs in parallel."""
    client = jack.Client(f"orca_smoke_{os.getpid()}")
    inp = client.inports.register("monL")
    buf: array.array = array.array("f")
    active = threading.Event()

    @client.set_process_callback
    def proc(_):
        if active.is_set():
            buf.extend(inp.get_array())

    client.activate()
    try:
        client.connect(source_port, inp.name)
    except jack.JackError as e:
        client.deactivate(); client.close()
        raise RuntimeError(f"jack connect {source_port}: {e}") from e

    active.set()
    try:
        speak_fn()
        time.sleep(capture_s - 0.6)
    finally:
        active.clear()
        client.deactivate()
        client.close()
    return np.array(buf, dtype=np.float32)


def analyze(arr: np.ndarray, sr: int = 48000) -> dict:
    n = arr.size
    if n == 0:
        return {"verdict": "empty", "rms_i16": 0, "peak": 0,
                "voice_band_pct": 0, "f0": 0}
    rms = float(np.sqrt(np.mean(arr * arr)))
    peak = float(np.max(np.abs(arr)))
    if peak < 0.03:
        return {"verdict": "NEAR-SILENCE", "rms_i16": rms * 32768,
                "peak": peak, "voice_band_pct": 0, "f0": 0}
    # Take loudest 1.5s window for spectrum
    win_n = min(int(1.5 * sr), n)
    block = sr // 10
    blocks = max(1, n // block)
    peaks = np.array([np.max(np.abs(arr[i*block:(i+1)*block])) for i in range(blocks)])
    c = int(np.argmax(peaks)) * block + block // 2
    start = max(0, c - win_n // 2)
    seg = arr[start:start + win_n]
    if seg.size < 2048:
        return {"verdict": "too-short", "rms_i16": rms * 32768,
                "peak": peak, "voice_band_pct": 0, "f0": 0}
    hann = np.hanning(seg.size)
    spec = np.abs(np.fft.rfft(seg * hann))
    freqs = np.fft.rfftfreq(seg.size, 1.0 / sr)
    total_e = float(np.sum(spec))

    def band(lo, hi):
        m = (freqs >= lo) & (freqs < hi)
        return float(np.sum(spec[m])) / total_e if total_e > 0 else 0.0

    voice_pct = (band(200, 1000) + band(1000, 4000)) * 100
    mask = (freqs >= 60) & (freqs <= 4000)
    sub = spec[mask]; sub_f = freqs[mask]
    f0 = float(sub_f[int(np.argmax(sub))]) if sub.size > 0 else 0.0

    if voice_pct >= 60 and peak >= 0.3:
        verdict = "SPEECH"
    elif peak < 0.15:
        verdict = "near-silence/tone"
    else:
        verdict = "tonalish"
    return {"verdict": verdict, "rms_i16": rms * 32768,
            "peak": peak, "voice_band_pct": voice_pct, "f0": f0}


def save_wav(arr: np.ndarray, path: Path):
    s16 = (arr.clip(-1, 1) * 32767).astype(np.int16)
    w = wave.open(str(path), 'wb')
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
    w.writeframes(s16.tobytes()); w.close()


def main() -> int:
    bundle = DEBUG_ROOT / f"voicego-orca-smoke-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== voicego-orca-smoke @ {ts()} ===")
    print(f"  bundle: {bundle}")
    print(f"  voicego address: {_voicego_address()}")
    print(f"  monitor: voicego:out_1")
    print(f"  phrase: «{PHRASE_RU}»\n")
    print("  Orca is NOT touched. speech-dispatcher is NOT touched.")
    print("  This drives voicego_orca.factory._SharedConnection in-process.\n")

    # Force the address so the test runs against the operator's known socket
    # even if the env var is unset.
    os.environ.setdefault("VOICEGO_SOCKET", _voicego_address())

    # ---- step 1: connect via the same singleton Orca would use ------------
    # _SharedConnection.__init__ calls _connect() inline; .get() returns the
    # already-connected instance. The public surface mirrors Orca's lifecycle
    # exactly: construct via .get(), tear down via .shutdown() (classmethod).
    conn = _SharedConnection.get()
    if conn._client is None:
        print("!! _SharedConnection._client is None — voicego unreachable?")
        return 2
    print(f"  connected (Orca would call _SharedConnection.get() here)")
    print(f"  client: {type(conn._client).__name__}")
    engine_names = conn.available_modules()
    print(f"  engines (X-ENGINES): {engine_names}")

    if "espeak-ng" not in engine_names:
        print(f"!! voicego does not advertise espeak-ng (saw {engine_names})")
        return 2

    # ---- step 2: SPEAK through the shared client; capture JACK -----------
    rec: dict = {}

    def do_speak():
        # Mirror what factory.SpeechServer.speak ultimately does: set the
        # output module, then call SSIPClient.speak.
        conn._client.set_output_module("espeak-ng")
        conn._client.set_language("ru")
        conn._client.set_voice("MALE1")
        conn._client.speak(PHRASE_RU)

    arr = jack_capture_during(do_speak, capture_s=7.0)

    wav = bundle / "espeak-ng-ru.wav"
    save_wav(arr, wav)
    rec = analyze(arr, 48000)
    rec["engine"] = "espeak-ng"
    rec["phrase"] = PHRASE_RU
    rec["wav"] = str(wav)

    print(f"\n  captured frames: {arr.size}")
    print(f"  RMS={rec['rms_i16']:.0f}  peak={rec['peak']:.3f}  "
          f"voice-band={rec['voice_band_pct']:.1f}%  f0={rec['f0']:.0f}Hz")
    print(f"  VERDICT: {rec['verdict']}  → wav: {wav.name}")

    # ---- step 3: explicit close (mirrors Orca's shutdown path) -----------
    try:
        _SharedConnection.shutdown()
        print("\n  _SharedConnection.shutdown() OK")
    except Exception as e:
        print(f"  shutdown() warning: {e}")

    (bundle / "report.json").write_text(json.dumps(rec, indent=2,
                                                    ensure_ascii=False))
    print(f"  report: {bundle / 'report.json'}")

    if rec["verdict"] == "SPEECH":
        print("\nSMOKE PASS: voicego_orca → voicego → speech on jack2.")
        return 0
    else:
        print(f"\nSMOKE FAIL: verdict={rec['verdict']}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
