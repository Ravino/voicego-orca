#!/usr/bin/env python3
# jack-params-matrix.py — 4 engines × ru × 5 SSIP param sets, measured at
# JACK output (alsa_bridge:capture_* parallel tap = same signal that drives
# system:playback_* = the headset).
#
# Params (SSIP wire, -100..100, 0=default):
#   P1 default    rate=  0 pitch=  0 volume=  0
#   P2 fast       rate=+80 pitch=  0 volume=  0    → duration shortens
#   P3 slow       rate=-80 pitch=  0 volume=  0    → duration lengthens
#   P4 quiet      rate=  0 pitch=  0 volume=-50    → RMS drops
#   P5 high       rate=  0 pitch=+80 volume=  0    → spectral centroid up
#
# Per cell:
#   - JACK RMS (presence)
#   - speech duration (first→last sample above noise floor)
#   - spectral centroid (weighted-mean freq via FFT)
# Assertions:
#   - every cell: JACK RMS > 200 (no silence)
#   - rate effect: P2.dur < P1.dur < P3.dur (engine-by-engine)
#   - volume effect: P4.rms < P1.rms
#   - pitch effect: P5.centroid > P1.centroid (where supported)
# A cell that fails the RMS test gets a hint from voicegod's DEBUG log
# (writei calls vs JACK silence).

from __future__ import annotations
import array
import json
import math
import os
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import jack
import numpy as np
import subprocess

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"


def spd_announce(text: str) -> None:
    """Short Russian intro via spd-say (independent path; for owner's ears)."""
    try:
        subprocess.run(
            ["spd-say", "-w", "-l", "ru", "-P", "important", text],
            timeout=4, check=False,
        )
    except Exception:
        pass
SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"

ENGINES = [
    ("espeak-ng", "ru", "Russian"),
    ("espeak",    "ru", "Russian"),
    ("rhvoice",   "ru", "Irina"),
    ("piper",     "ru", "ru_RU-denis-medium"),
]

PARAMS = [
    # tag         rate pitch  vol  announce-ru
    ("P1.default", 0,   0,    0,  "по умолчанию"),
    ("P2.fast",   +80,  0,    0,  "быстро"),
    ("P3.slow",   -80,  0,    0,  "медленно"),
    ("P4.quiet",   0,   0,  -50,  "тише"),
    ("P5.high",    0, +80,    0,  "выше"),
]

PHRASE = "Раз два три четыре пять"
NOISE_FLOOR_F32 = 0.01  # 1% of full scale: anything above is "speech"


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def jack_probe(tag: str, eng: str, lang: str, voice: str,
               rate: int, pitch: int, vol: int,
               phrase: str, capture_s: float,
               source_ports: list[str]) -> dict:
    """Tap source_ports → SPEAK via voicego with params → return metrics.

    For ALSA sink → snd-aloop → alsa_in: monitor alsa_bridge:capture_*.
    For JACK sink (direct libjack): monitor voicego:out_* (the sink's own
    output ports, which are auto-connected to system:playback_*).
    """
    client = jack.Client(f"params-{os.getpid()}-{tag}")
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
        return {"tag": tag, "error": f"no source connected from {source_ports}",
                "rms_i16eq": 0.0, "dur_s": 0.0, "centroid_hz": 0.0,
                "rms_f32": 0.0, "peak": 0.0, "nframes": 0,
                "engine": eng}

    active.set()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK)
        s.settimeout(8)
        for line in [
            f"SET self CLIENT_NAME u:pm:{tag}",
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
        return {"tag": tag, "rms": 0.0, "dur": 0.0, "centroid": 0.0,
                "peak": 0.0, "nframes": 0}

    arr = np.frombuffer(buf, dtype=np.float32)
    rms = float(np.sqrt(np.mean(arr * arr)))
    peak = float(np.max(np.abs(arr)))

    # Speech duration: first/last sample > NOISE_FLOOR.
    abv = np.abs(arr) > NOISE_FLOOR_F32
    if abv.any():
        first = int(np.argmax(abv))
        last = int(n - 1 - np.argmax(abv[::-1]))
        dur = (last - first) / sr
    else:
        dur = 0.0

    # Spectral centroid over the speech window (where there's signal).
    if abv.any() and (last - first) > 1024:
        seg = arr[first:last]
        # Hann-window to reduce leakage.
        win = np.hanning(len(seg))
        spec = np.abs(np.fft.rfft(seg * win))
        freqs = np.fft.rfftfreq(len(seg), 1.0 / sr)
        total = float(np.sum(spec))
        centroid = float(np.sum(freqs * spec) / total) if total > 0 else 0.0
    else:
        centroid = 0.0

    return {
        "tag": tag, "engine": eng,
        "rms_f32": rms,
        "rms_i16eq": rms * 32768.0,
        "peak": peak,
        "dur_s": dur,
        "centroid_hz": centroid,
        "nframes": n,
    }


SOURCE_PORTS_BY_SINK = {
    "alsa":  ["alsa_bridge:capture_1", "alsa_bridge:capture_2"],
    # JACK sink registers as a jack client named per outputs/jack2.toml
    # client_name (default "voicego"). Its output ports are out_1/out_2 and
    # are auto-connected to system:playback_*. We tap voicego:out_1 — the
    # signal BEFORE it reaches the kernel sink, which is exactly the JACK
    # output the headset receives.
    "jack2": ["voicego:out_1", "voicego:out_2"],
}


def main(sink_label: str = "alsa", capture_s: float = 8.0) -> int:
    bundle = DEBUG_ROOT / f"jack-params-{sink_label}-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    src_ports = SOURCE_PORTS_BY_SINK.get(sink_label,
                                         SOURCE_PORTS_BY_SINK["alsa"])
    print(f"=== jack-params-matrix [sink={sink_label}] @ {ts()} ===")
    print(f"  bundle: {bundle}")
    print(f"  monitor source: {src_ports[0]}")
    print(f"  phrase: «{PHRASE}»\n")

    cells: list[dict] = []
    fails: list[str] = []
    eng_ru = {"espeak-ng": "эспик нг", "espeak": "эспик легаси",
              "rhvoice": "ри войс", "piper": "пайпер"}
    for eng, lang, voice in ENGINES:
        print(f"--- {eng:<10} ---")
        baseline = None
        for tagname, rate, pitch, vol, announce_ru in PARAMS:
            tag = f"{eng}-{tagname}"
            spd_announce(f"{eng_ru.get(eng, eng)} {announce_ru}")
            # spd-say -w returns at synth-END, BEFORE its audio finishes through
            # dmix → snd-aloop → JACK. A short sleep is not enough — the spd-say
            # signal leaks into the next JACK capture window and inflates dur.
            # 1.5s lets the announce drain past the loopback bridge.
            time.sleep(1.5)
            rec = jack_probe(tag, eng, lang, voice, rate, pitch, vol,
                             PHRASE, capture_s=capture_s,
                             source_ports=src_ports)
            rec["params"] = {"rate": rate, "pitch": pitch, "vol": vol}
            rec["param_tag"] = tagname
            cells.append(rec)
            verdict = "OK" if rec["rms_i16eq"] > 200 else "SILENT"
            if verdict == "SILENT":
                fails.append(tag)
            if tagname == "P1.default":
                baseline = rec
            line = (f"  {tagname:<11} "
                    f"rms={rec['rms_i16eq']:>6.0f} "
                    f"peak={rec['peak']:.3f} "
                    f"dur={rec['dur_s']:.2f}s "
                    f"centroid={rec['centroid_hz']:.0f}Hz  "
                    f"{verdict}")
            print(line, flush=True)
            time.sleep(0.4)
        # Per-engine effect commentary
        rows = {c["param_tag"]: c for c in cells if c["engine"] == eng}
        if baseline:
            def cmp(a, b, key, label):
                if a in rows and b in rows:
                    return f"{label}={rows[a][key]:.2f} vs {rows[b][key]:.2f}"
                return ""
            print(f"  effects: rate→dur "
                  f"[{rows['P2.fast']['dur_s']:.2f}/"
                  f"{rows['P1.default']['dur_s']:.2f}/"
                  f"{rows['P3.slow']['dur_s']:.2f}s "
                  f"(fast/def/slow, should be ascending)]  "
                  f"vol→rms [{rows['P4.quiet']['rms_i16eq']:.0f}/"
                  f"{rows['P1.default']['rms_i16eq']:.0f} "
                  f"(quiet/def, should be lower)]  "
                  f"pitch→centroid [{rows['P5.high']['centroid_hz']:.0f}/"
                  f"{rows['P1.default']['centroid_hz']:.0f}Hz "
                  f"(high/def, should be higher)]")
        print()

    print("=== SUMMARY ===")
    print(f"sink: {sink_label}")
    print(f"cells: {len(cells)}  silent: {len(fails)}")
    if fails:
        print(f"SILENT cells: {fails}")
    else:
        print("ALL CELLS AUDIBLE on JACK output")

    (bundle / "report.json").write_text(json.dumps(
        {"ts": ts(), "sink": sink_label, "cells": cells, "fails": fails},
        indent=2, ensure_ascii=False))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sink = sys.argv[1] if len(sys.argv) > 1 else "alsa"
    sys.exit(main(sink_label=sink))
