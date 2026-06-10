#!/usr/bin/env python3
# jack-sweep-en.py — long English phrase, 4 engines × 3 axes × 5 steps each.
# Goal: visible monotonicity of rate→duration, volume→RMS, pitch→centroid.
#
# Steps for each axis (SSIP wire, -100..100, 0=default):
#   {-60, -30, 0, +30, +60}
# Phrase: 14 words — long enough that rate variation is unmistakable.
# Measurement: tap voicego:out_* (jack2 sink) OR alsa_bridge:capture_* (alsa
# sink), per --sink argument.

from __future__ import annotations
import argparse
import array
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import jack
import numpy as np

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"

ENGINES = [
    ("espeak-ng", "en", "English"),
    ("espeak",    "en", "English"),
    ("rhvoice",   "en", "Bdl"),
    ("piper",     "en", "en_US-amy-low"),
]

# 14 words — gives rate sweep a clear effect window even at +60 (fast).
PHRASE_EN = ("The quick brown fox jumps over the lazy dog "
             "near the silent green meadow")

STEPS = [-60, -30, 0, +30, +60]
NOISE_FLOOR_F32 = 0.01

SOURCE_PORTS_BY_SINK = {
    "alsa":  ["alsa_bridge:capture_1", "alsa_bridge:capture_2"],
    "jack2": ["voicego:out_1", "voicego:out_2"],
}


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def spd_announce(text: str) -> None:
    try:
        subprocess.run(["spd-say", "-w", "-l", "en", "-P", "important", text],
                       timeout=4, check=False)
    except Exception:
        pass


def jack_probe(tag: str, eng: str, lang: str, voice: str,
               rate: int, pitch: int, vol: int,
               phrase: str, capture_s: float,
               source_ports: list[str]) -> dict:
    client = jack.Client(f"sweep-{os.getpid()}-{tag}")
    in_l = client.inports.register("monitor_L")
    sr = client.samplerate

    buf: array.array = array.array("f")
    active = threading.Event()

    @client.set_process_callback
    def process(_frames):
        if active.is_set():
            buf.extend(in_l.get_array())

    client.activate()
    connected = False
    for src in source_ports:
        try:
            client.connect(src, in_l.name)
            connected = True
            break
        except jack.JackError:
            continue
    if not connected:
        client.deactivate(); client.close()
        return {"tag": tag, "engine": eng, "axis": None, "step": None,
                "rms_i16eq": 0.0, "dur_s": 0.0, "centroid_hz": 0.0,
                "peak": 0.0, "nframes": 0, "error": "no source"}

    active.set()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK)
        s.settimeout(8)
        for line in [
            f"SET self CLIENT_NAME u:sw:{tag}",
            f"SET self OUTPUT_MODULE {eng}",
            f"SET self LANGUAGE {lang}",
            f"SET self SYNTHESIS_VOICE {voice}",
            f"SET self RATE {rate}",
            f"SET self PITCH {pitch}",
            f"SET self VOLUME {vol}",
        ]:
            s.sendall((line + "\r\n").encode())
            time.sleep(0.04)
            try: s.recv(4096)
            except socket.timeout: pass
        s.sendall(b"SPEAK\r\n")
        time.sleep(0.05)
        try: s.recv(1024)
        except socket.timeout: pass
        s.sendall((phrase + "\r\n.\r\n").encode("utf-8"))
        time.sleep(0.05)
        try: s.recv(1024)
        except socket.timeout: pass
        time.sleep(capture_s - 0.6)
    finally:
        s.close()
    active.clear()
    client.deactivate()
    client.close()

    n = len(buf)
    if n == 0:
        return {"tag": tag, "engine": eng,
                "rms_i16eq": 0.0, "dur_s": 0.0, "centroid_hz": 0.0,
                "peak": 0.0, "nframes": 0}
    arr = np.frombuffer(buf, dtype=np.float32)
    rms = float(np.sqrt(np.mean(arr * arr)))
    peak = float(np.max(np.abs(arr)))
    abv = np.abs(arr) > NOISE_FLOOR_F32
    if abv.any():
        first = int(np.argmax(abv))
        last = int(n - 1 - np.argmax(abv[::-1]))
        dur = (last - first) / sr
    else:
        first = last = 0
        dur = 0.0
    if abv.any() and (last - first) > 1024:
        seg = arr[first:last]
        win = np.hanning(len(seg))
        spec = np.abs(np.fft.rfft(seg * win))
        freqs = np.fft.rfftfreq(len(seg), 1.0 / sr)
        total = float(np.sum(spec))
        centroid = float(np.sum(freqs * spec) / total) if total > 0 else 0.0
    else:
        centroid = 0.0
    return {
        "tag": tag, "engine": eng,
        "rms_i16eq": rms * 32768.0,
        "peak": peak,
        "dur_s": dur,
        "centroid_hz": centroid,
        "nframes": n,
    }


def monotone(seq: list[float], direction: str) -> str:
    """direction='asc' or 'desc'; returns OK/PARTIAL/INV/FLAT label."""
    diffs = [seq[i+1] - seq[i] for i in range(len(seq)-1)]
    if direction == "asc":
        good = sum(1 for d in diffs if d > 0)
    else:
        good = sum(1 for d in diffs if d < 0)
    total = len(diffs)
    if good == total:
        return "OK"
    if good >= total * 0.75:
        return "MOSTLY"
    if good == 0:
        if max(abs(d) for d in diffs) < 0.05 * (max(seq) + 1e-9):
            return "FLAT"
        return "INV"
    return "PARTIAL"


def sweep_axis(eng: str, lang: str, voice: str, axis: str,
               source_ports: list[str], capture_s: float) -> list[dict]:
    """Sweep one axis (rate/pitch/volume) through STEPS; other axes at 0."""
    rows = []
    for step in STEPS:
        if axis == "rate":
            r, p, v = step, 0, 0
        elif axis == "pitch":
            r, p, v = 0, step, 0
        elif axis == "volume":
            r, p, v = 0, 0, step
        else:
            continue
        tag = f"{eng}-{axis}{step:+d}"
        rec = jack_probe(tag, eng, lang, voice, r, p, v,
                         PHRASE_EN, capture_s=capture_s,
                         source_ports=source_ports)
        rec["axis"] = axis
        rec["step"] = step
        rows.append(rec)
        time.sleep(0.4)
    return rows


def main(sink_label: str, capture_s: float = 14.0) -> int:
    bundle = DEBUG_ROOT / f"jack-sweep-en-{sink_label}-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    src_ports = SOURCE_PORTS_BY_SINK.get(sink_label,
                                         SOURCE_PORTS_BY_SINK["alsa"])
    print(f"=== jack-sweep-en [sink={sink_label}] @ {ts()} ===")
    print(f"  bundle: {bundle}")
    print(f"  monitor: {src_ports[0]}")
    print(f"  phrase: «{PHRASE_EN}» ({len(PHRASE_EN.split())} words)")
    print(f"  steps:  {STEPS}\n")

    eng_label = {"espeak-ng": "espeak NG", "espeak": "espeak legacy",
                 "rhvoice": "R H voice", "piper": "piper"}

    all_rows: list[dict] = []
    capmap: dict[str, dict[str, str]] = {}
    for eng, lang, voice in ENGINES:
        print(f"=== {eng} ===")
        capmap[eng] = {}
        for axis, exp_dir, metric_key, expected_word in [
            ("rate", "desc", "dur_s", "duration"),       # higher rate → SHORTER
            ("volume", "asc", "rms_i16eq", "RMS"),       # higher vol → LOUDER
            ("pitch", "asc", "centroid_hz", "centroid"), # higher pitch → BRIGHTER
        ]:
            spd_announce(f"{eng_label.get(eng, eng)} {axis} sweep")
            time.sleep(1.5)
            rows = sweep_axis(eng, lang, voice, axis, src_ports, capture_s)
            all_rows.extend(rows)
            values = [r[metric_key] for r in rows]
            verdict = monotone(values, exp_dir)
            capmap[eng][axis] = verdict
            print(f"  {axis:<6} sweep: {[f'{v:.2f}' for v in values]} "
                  f"({metric_key} expected {exp_dir})  → {verdict}")
            for r in rows:
                lbl = ("SILENT" if r["rms_i16eq"] <= 200 else "OK")
                print(f"    {r['axis']}{r['step']:+d}: "
                      f"rms={r['rms_i16eq']:>7.1f} "
                      f"dur={r['dur_s']:.2f}s "
                      f"centroid={r['centroid_hz']:.0f}Hz  {lbl}")
        print()

    print("=== CAPABILITY-MAP (en, long phrase) ===")
    print(f"{'engine':<11} {'rate→dur(desc)':<15} {'vol→rms(asc)':<15} {'pitch→cent(asc)':<15}")
    for eng in capmap:
        print(f"{eng:<11} {capmap[eng].get('rate', '?'):<15} "
              f"{capmap[eng].get('volume', '?'):<15} "
              f"{capmap[eng].get('pitch', '?'):<15}")

    fails = sum(1 for r in all_rows if r["rms_i16eq"] <= 200)
    print(f"\ntotal cells: {len(all_rows)}, silent: {fails}")

    (bundle / "report.json").write_text(json.dumps(
        {"ts": ts(), "sink": sink_label, "rows": all_rows,
         "capability_map": capmap, "silent_cells": fails},
        indent=2, ensure_ascii=False))
    print(f"report: {bundle / 'report.json'}")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--sink", default="jack2",
                    help="sink monitor source: alsa or jack2")
    ap.add_argument("--capture-s", type=float, default=14.0)
    args = ap.parse_args()
    sys.exit(main(args.sink, capture_s=args.capture_s))
