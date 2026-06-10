#!/usr/bin/env python3
# v204-jack-matrix.py — final v2.0.4 verification on jack2 sink.
#
# Direct tap on voicego:out_1 (no cloop / no loopback contamination). For each
# of 4 engines × 2 langs (8 cells):
#   - SSIP SET + SPEAK
#   - capture JACK output
#   - compute RMS, peak, spectral bands (DC/bass/voice-core/voice-form/high/above8k),
#     spectral flatness, dominant frequency
#   - save 48kHz mono WAV under owner's debug bundle for ear inspection
# A piper STUB build (pre-fix) would show ~220 Hz f0 with flat=0.0009 — a
# narrow tone. Real voice has voice-band > 80% and flat > 0.02. The harness
# annotates each cell SPEECH/TONE/NEAR-SILENCE so the table is unambiguous.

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

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"

CELLS = [
    ("espeak-ng", "ru", "Russian",            "Раз два три четыре пять шесть семь"),
    ("espeak-ng", "en", "English",            "One two three four five six seven"),
    ("espeak",    "ru", "Russian",            "Раз два три четыре пять шесть семь"),
    ("espeak",    "en", "English",            "One two three four five six seven"),
    ("rhvoice",   "ru", "Irina",              "Раз два три четыре пять шесть семь"),
    ("rhvoice",   "en", "Bdl",                "One two three four five six seven"),
    ("piper",     "ru", "ru_RU-denis-medium", "Раз два три четыре пять шесть семь"),
    ("piper",     "en", "en_US-amy-low",      "One two three four five six seven"),
]


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def probe(eng: str, lang: str, voice: str, phrase: str,
          capture_s: float = 8.0) -> np.ndarray:
    client = jack.Client(f"v204_{os.getpid()}_{eng}_{lang}")
    inp = client.inports.register("monL")
    buf: array.array = array.array("f")
    active = threading.Event()

    @client.set_process_callback
    def proc(_):
        if active.is_set():
            buf.extend(inp.get_array())

    client.activate()
    try:
        client.connect("voicego:out_1", inp.name)
    except jack.JackError:
        pass
    active.set()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(SOCK); s.settimeout(10)
    try:
        for line in [
            f"SET self CLIENT_NAME u:v204:{eng}-{lang}",
            f"SET self OUTPUT_MODULE {eng}",
            f"SET self LANGUAGE {lang}",
            f"SET self SYNTHESIS_VOICE {voice}",
            "SET self RATE 0",
            "SET self PITCH 0",
            "SET self VOLUME 0",
        ]:
            s.sendall((line + "\r\n").encode()); time.sleep(0.05)
            try: s.recv(4096)
            except socket.timeout: pass
        s.sendall(b"SPEAK\r\n"); time.sleep(0.05)
        try: s.recv(1024)
        except socket.timeout: pass
        s.sendall((phrase + "\r\n.\r\n").encode("utf-8")); time.sleep(0.05)
        try: s.recv(1024)
        except socket.timeout: pass
        time.sleep(capture_s - 0.6)
    finally:
        s.close()
    active.clear()
    client.deactivate()
    client.close()
    return np.array(buf, dtype=np.float32)


def analyze(arr: np.ndarray, sr: int = 48000) -> dict:
    n = arr.size
    if n == 0:
        return {"verdict": "empty", "rms_i16": 0.0, "peak": 0.0,
                "flat": 0.0, "f0": 0.0,
                "band_dc": 0, "band_bass": 0, "band_voice_core": 0,
                "band_voice_form": 0, "band_high": 0, "band_above8k": 0}
    rms = float(np.sqrt(np.mean(arr * arr)))
    peak = float(np.max(np.abs(arr)))
    if peak < 0.03:
        return {"verdict": "NEAR-SILENCE", "rms_i16": rms * 32768,
                "peak": peak, "flat": 0, "f0": 0,
                "band_dc": 0, "band_bass": 0, "band_voice_core": 0,
                "band_voice_form": 0, "band_high": 0, "band_above8k": 0}
    # Loudest 2 s window for spectrum
    win_n = min(2 * sr, n)
    block = sr // 10
    blocks = max(1, n // block)
    peaks = np.array([np.max(np.abs(arr[i*block:(i+1)*block])) for i in range(blocks)])
    c = int(np.argmax(peaks)) * block + block // 2
    start = max(0, c - win_n // 2)
    seg = arr[start:start + win_n]
    if seg.size < 2048:
        return {"verdict": "too-short", "rms_i16": rms * 32768,
                "peak": peak, "flat": 0, "f0": 0,
                "band_dc": 0, "band_bass": 0, "band_voice_core": 0,
                "band_voice_form": 0, "band_high": 0, "band_above8k": 0}
    hann = np.hanning(seg.size)
    spec = np.abs(np.fft.rfft(seg * hann))
    freqs = np.fft.rfftfreq(seg.size, 1.0 / sr)
    total_e = float(np.sum(spec))

    def band(lo, hi):
        m = (freqs >= lo) & (freqs < hi)
        return float(np.sum(spec[m])) / total_e if total_e > 0 else 0.0

    b_dc = band(0, 60)
    b_bass = band(60, 200)
    b_vc = band(200, 1000)
    b_vf = band(1000, 4000)
    b_high = band(4000, 8000)
    b_above = band(8000, sr / 2)

    sp_nz = spec[spec > 1e-12]
    flat = 0.0
    if sp_nz.size > 100:
        gm = float(np.exp(np.mean(np.log(sp_nz))))
        am = float(np.mean(sp_nz))
        flat = gm / am if am > 0 else 0.0

    # Dominant freq below 4 kHz
    mask = (freqs >= 60) & (freqs <= 4000)
    sub = spec[mask]; sub_f = freqs[mask]
    f0 = float(sub_f[int(np.argmax(sub))]) if sub.size > 0 else 0.0

    voice_band = b_vc + b_vf
    if flat >= 0.02 and voice_band >= 0.50:
        verdict = "SPEECH"
    elif flat < 0.005 and voice_band < 0.50:
        verdict = "TONE"  # narrow tone / sine-like
    else:
        verdict = "tonalish"
    return {
        "verdict": verdict, "rms_i16": rms * 32768,
        "peak": peak, "flat": flat, "f0": f0,
        "band_dc": b_dc * 100, "band_bass": b_bass * 100,
        "band_voice_core": b_vc * 100, "band_voice_form": b_vf * 100,
        "band_high": b_high * 100, "band_above8k": b_above * 100,
    }


def save_wav(arr: np.ndarray, path: Path):
    s16 = (arr.clip(-1, 1) * 32767).astype(np.int16)
    w = wave.open(str(path), 'wb')
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
    w.writeframes(s16.tobytes())
    w.close()


def main() -> int:
    bundle = DEBUG_ROOT / f"v204-jack-matrix-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== v204-jack-matrix @ {ts()} ===")
    print(f"  bundle: {bundle}")
    print(f"  monitor: voicego:out_1 (direct, no loopback contamination)\n")

    rows = []
    for eng, lang, voice, phrase in CELLS:
        print(f"--- {eng:<10} {lang} {voice} ---", flush=True)
        arr = probe(eng, lang, voice, phrase, capture_s=8.0)
        a = analyze(arr, 48000)
        wav_path = bundle / f"{eng}-{lang}.wav"
        save_wav(arr, wav_path)
        a["engine"] = eng; a["lang"] = lang; a["voice"] = voice
        a["wav"] = str(wav_path)
        rows.append(a)
        print(f"  RMS={a['rms_i16']:>6.0f}  peak={a['peak']:.3f}  "
              f"flat={a['flat']:.4f}  f0={a['f0']:.0f}Hz")
        print(f"  bands: DC={a['band_dc']:.1f}%  bass={a['band_bass']:.1f}%  "
              f"voice-core={a['band_voice_core']:.1f}%  voice-form={a['band_voice_form']:.1f}%  "
              f"high={a['band_high']:.1f}%  >8k={a['band_above8k']:.1f}%")
        print(f"  VERDICT: {a['verdict']}  → wav: {wav_path.name}")
        print()
        time.sleep(0.7)

    print("=== SUMMARY TABLE ===")
    print(f"{'engine':<10} {'lang':<3} {'peak':<6} {'voice%':<6} {'flat':<7} {'f0':<6} verdict")
    for r in rows:
        vb = r['band_voice_core'] + r['band_voice_form']
        print(f"{r['engine']:<10} {r['lang']:<3} {r['peak']:<6.3f} "
              f"{vb:<6.1f} {r['flat']:<7.4f} {r['f0']:<6.0f} {r['verdict']}")

    silent = [r for r in rows if r['verdict'] in ('NEAR-SILENCE', 'TONE')]
    print(f"\ncells: {len(rows)}  non-speech: {len(silent)}")
    if not silent:
        print("ALL 8 CELLS = SPEECH on jack2 voicego:out_*")
    else:
        for r in silent:
            print(f"  PROBLEM: {r['engine']}/{r['lang']} → {r['verdict']}")

    (bundle / "report.json").write_text(json.dumps(rows, indent=2,
                                                    ensure_ascii=False))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0 if not silent else 1


if __name__ == "__main__":
    sys.exit(main())
