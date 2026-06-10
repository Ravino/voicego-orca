#!/usr/bin/env python3
# beep-matrix.py — classify each (engine, lang) cell on jack2: voice vs BEEP.
#
# For each of 4 engines × 2 langs:
#   1. open JACK tap on voicego:out_1
#   2. issue SSIP SET + SPEAK (8s capture)
#   3. measure JACK signal:
#      - RMS_i16eq (presence)
#      - dominant-frequency F0 (FFT peak of the signal envelope) — beeps are
#        a single tone (a few hundred Hz at most); real speech is broadband
#      - speech-vs-beep verdict: 'speech' if multi-modal spectrum, 'beep' if
#        signal is one-tone-dominated, 'silent' if RMS too low
#   4. capture voicegod log lines for THIS SPEAK (PART 0 breadcrumbs).
#
# Output: table of cell → verdict + log-reason + resolved engine/voice/lang.

from __future__ import annotations
import array
import json
import math
import os
import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import jack
import numpy as np

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"

# (engine, lang, voice-as-owner-would-pick, ru/en phrase)
MATRIX = [
    ("espeak-ng", "ru", "Russian",            "Раз два три четыре пять"),
    ("espeak-ng", "en", "English",            "One two three four five"),
    ("espeak",    "ru", "Russian",            "Раз два три четыре пять"),
    ("espeak",    "en", "English",            "One two three four five"),
    ("rhvoice",   "ru", "Irina",              "Раз два три четыре пять"),
    ("rhvoice",   "en", "Bdl",                "One two three four five"),
    ("piper",     "ru", "ru_RU-denis-medium", "Раз два три четыре пять"),
    ("piper",     "en", "en_US-amy-low",      "One two three four five"),
]


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def voicegod_pid() -> int | None:
    r = subprocess.run(["pgrep", "-x", "voicegod"], capture_output=True, text=True)
    return int(r.stdout.strip().split()[0]) if r.stdout.strip() else None


def journal_since(pid: int, since: float, until: float) -> str:
    r = subprocess.run(
        ["journalctl", "--user", "-u", "voicegod.service", f"_PID={pid}",
         "--since", f"@{int(since)}", "--until", f"@{int(until)+2}",
         "--no-pager", "-o", "cat"],
        capture_output=True, text=True, timeout=20)
    return r.stdout


def classify_audio(arr: np.ndarray, sr: int) -> dict:
    """Return RMS, peak, dominant-F0, and a verdict speech/beep/silent."""
    if arr.size == 0:
        return {"rms": 0.0, "peak": 0.0, "f0_hz": 0.0,
                "spectral_flatness": 0.0, "verdict": "silent"}
    rms = float(np.sqrt(np.mean(arr * arr)))
    peak = float(np.max(np.abs(arr)))
    if rms * 32768 < 100:
        return {"rms": rms * 32768, "peak": peak, "f0_hz": 0.0,
                "spectral_flatness": 0.0, "verdict": "silent"}
    # Take the loudest 2-second window for spectral analysis.
    win_n = min(2 * sr, arr.size)
    # Find loudest chunk start
    if arr.size > win_n:
        # use simple block-max envelope
        block = sr // 10
        blocks = arr.size // block
        peaks = np.array([np.max(np.abs(arr[i*block:(i+1)*block]))
                          for i in range(blocks)])
        center_blk = int(np.argmax(peaks))
        center = center_blk * block + block // 2
        start = max(0, center - win_n // 2)
        seg = arr[start:start + win_n]
    else:
        seg = arr
    if seg.size < 1024:
        return {"rms": rms * 32768, "peak": peak, "f0_hz": 0.0,
                "spectral_flatness": 0.0, "verdict": "silent"}
    hann = np.hanning(seg.size)
    spec = np.abs(np.fft.rfft(seg * hann))
    freqs = np.fft.rfftfreq(seg.size, 1.0 / sr)
    # Dominant frequency (peak of spectrum below 4kHz)
    mask = (freqs >= 60) & (freqs <= 4000)
    if mask.any():
        sub = spec[mask]
        sub_f = freqs[mask]
        peak_idx = int(np.argmax(sub))
        f0 = float(sub_f[peak_idx])
    else:
        f0 = 0.0
    # Spectral flatness: geometric-mean / arithmetic-mean of magnitude.
    # Speech ≈ 0.05..0.30 (broadband). Pure tone ≈ ~0.00001.
    sp_nz = spec[spec > 1e-12]
    if sp_nz.size > 100:
        gm = float(np.exp(np.mean(np.log(sp_nz))))
        am = float(np.mean(sp_nz))
        sf = gm / am if am > 0 else 0.0
    else:
        sf = 0.0
    # Verdict
    if sf < 0.005:
        verdict = "BEEP"  # very tonal
    elif sf < 0.04:
        verdict = "tonalish"
    else:
        verdict = "speech"
    return {"rms": rms * 32768, "peak": peak,
            "f0_hz": f0, "spectral_flatness": sf,
            "verdict": verdict}


def probe_cell(eng: str, lang: str, voice: str, phrase: str,
               capture_s: float = 7.0) -> dict:
    pid = voicegod_pid()
    t0 = time.time()
    client = jack.Client(f"bm-{os.getpid()}-{eng}-{lang}")
    inp = client.inports.register("monL")
    sr = client.samplerate
    buf: array.array = array.array("f")
    active = threading.Event()

    @client.set_process_callback
    def proc(_):
        if active.is_set(): buf.extend(inp.get_array())

    client.activate()
    try:
        client.connect("voicego:out_1", inp.name)
    except jack.JackError as e:
        client.deactivate(); client.close()
        return {"engine": eng, "lang": lang, "voice": voice,
                "error": f"jack connect: {e}"}

    active.set()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(SOCK); s.settimeout(8)
    try:
        for line in [
            f"SET self CLIENT_NAME u:bm:{eng}-{lang}",
            f"SET self OUTPUT_MODULE {eng}",
            f"SET self LANGUAGE {lang}",
            f"SET self SYNTHESIS_VOICE {voice}",
            "SET self RATE 0",
            "SET self PITCH 0",
            "SET self VOLUME 0",
        ]:
            s.sendall((line + "\r\n").encode()); time.sleep(0.04)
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
    t_end = time.time()
    client.deactivate(); client.close()

    arr = np.array(buf, dtype=np.float32)
    audio = classify_audio(arr, sr)
    log = journal_since(pid, t0 - 0.5, t_end) if pid else ""
    return {"engine": eng, "lang": lang, "voice": voice,
            "phrase": phrase, "audio": audio, "log": log}


def extract_breadcrumbs(log: str) -> dict:
    """Pull resolved engine/voice/lang + first error from voicegod log."""
    out = {"resolved_engine": None, "resolved_voice": None,
           "resolved_lang": None, "fallback_notes": [],
           "engine_errors": [], "model_path": None,
           "synth_done": False}
    for line in log.splitlines():
        if "SPEAK resolved" in line:
            for kv in ("resolved_engine", "resolved_voice", "resolved_lang"):
                m = line.find(f"{kv}=")
                if m >= 0:
                    end = line.find(" ", m)
                    out[kv] = line[m + len(kv) + 1:end if end > 0 else len(line)]
        elif "falling back" in line or "using per-language default" in line \
             or "aligning lang" in line or "default voice" in line:
            out["fallback_notes"].append(line[-150:].strip())
        elif 'level=ERROR' in line or 'level=WARN' in line:
            # exclude harmless session-disconnect WARN noise
            if "connection reset by peer" not in line and "session: read" not in line:
                out["engine_errors"].append(line[-200:].strip())
        if "piper real: opened" in line:
            i = line.find("model=")
            if i >= 0:
                j = line.find(" ", i)
                out["model_path"] = line[i+6:j if j > 0 else len(line)]
        if "BEGIN" in line and "SSIP" in line: out["synth_done"] = True
    return out


def main() -> int:
    bundle = DEBUG_ROOT / f"beep-matrix-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== beep-matrix @ {ts()} ===")
    print(f"  bundle: {bundle}\n")

    results = []
    for eng, lang, voice, phrase in MATRIX:
        print(f"--- {eng} {lang} {voice} ---", flush=True)
        rec = probe_cell(eng, lang, voice, phrase)
        if "error" in rec:
            print(f"  PROBE ERROR: {rec['error']}")
            results.append(rec); continue
        bc = extract_breadcrumbs(rec["log"])
        rec["breadcrumbs"] = bc
        a = rec["audio"]
        print(f"  audio:    rms={a['rms']:>6.0f}  peak={a['peak']:.3f}  "
              f"f0={a['f0_hz']:>5.0f}Hz  flatness={a['spectral_flatness']:.4f}"
              f"  verdict={a['verdict']}")
        print(f"  resolved: engine={bc['resolved_engine']} "
              f"voice={bc['resolved_voice']} lang={bc['resolved_lang']}")
        if bc["fallback_notes"]:
            for n in bc["fallback_notes"][:2]:
                print(f"  fallback: …{n[-110:]}")
        if bc["engine_errors"]:
            for e in bc["engine_errors"][:3]:
                print(f"  ERR/WARN: …{e[-160:]}")
        if bc["model_path"]:
            print(f"  model:    {bc['model_path']}")
        # save the raw log per cell
        (bundle / f"{eng}-{lang}.log").write_text(rec["log"])
        results.append(rec)
        time.sleep(0.5)
        print()

    print("=== SUMMARY ===")
    print(f"{'engine':<10} {'lang':<3} {'verdict':<9} f0_Hz  RMS    resolved")
    for r in results:
        if "audio" not in r:
            print(f"{r['engine']:<10} {r['lang']:<3} ERROR")
            continue
        a = r["audio"]; bc = r["breadcrumbs"]
        print(f"{r['engine']:<10} {r['lang']:<3} {a['verdict']:<9} "
              f"{a['f0_hz']:>5.0f}  {a['rms']:>5.0f}  "
              f"{bc['resolved_voice']}/{bc['resolved_lang']}")
    (bundle / "report.json").write_text(json.dumps(results, indent=2,
                                                    ensure_ascii=False))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
