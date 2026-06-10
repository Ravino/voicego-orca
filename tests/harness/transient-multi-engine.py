#!/usr/bin/env python3
# transient-multi-engine.py — PART 0 critical test for sink-vs-plugin scope.
#
# Issues N rounds × 4 engines = 4N transient SSIP connections, each cycle
# = open SSIP, SET voice, SPEAK, close. Measures RMS per probe via cloop.
#
# Verdict:
#   - silence affects ONE engine, others audible → plugin bug for that engine
#   - silence affects MULTIPLE engines simultaneously after round K → shared
#     resource (sink wedge OR voicegod-host state). Try sink-wedge fix.
#
# Usage: transient-multi-engine.py [--rounds N] [--probe-duration S]

from __future__ import annotations
import argparse
import json
import math
import os
import socket
import struct
import subprocess
import sys
import time
import wave
from datetime import datetime
from pathlib import Path

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"

# 4 engines, each with known-good voice + ru phrase.
PROBES = [
    ("espeak-ng", "ru", "Russian", "Привет проверка раз"),
    ("espeak",    "ru", "Russian", "Привет проверка два"),
    ("rhvoice",   "ru", "Irina",   "Привет проверка три"),
    ("piper",     "ru", "ru_RU-denis-medium", "Привет проверка четыре"),
]


def ts():
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def measure_rms(wav: Path) -> float:
    if not wav.exists() or wav.stat().st_size < 100:
        return 0.0
    try:
        w = wave.open(str(wav), "rb")
    except wave.Error:
        return 0.0
    raw = w.readframes(w.getnframes())
    sm = struct.unpack(f"<{len(raw)//2}h", raw)
    if not sm:
        return 0.0
    return math.sqrt(sum(s * s for s in sm) / len(sm))


def probe(label: str, eng: str, lang: str, voice: str, phrase: str,
          bundle: Path, capture_s: int) -> dict:
    wav = bundle / f"{label}.wav"
    cap = subprocess.Popen(
        ["arecord", "-D", "cloop", "-f", "S16_LE", "-r", "48000",
         "-c", "2", "-d", str(capture_s), str(wav)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(0.3)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK)
        s.settimeout(8)
        for line in [
            f"SET self CLIENT_NAME u:p:{label}",
            f"SET self OUTPUT_MODULE {eng}",
            f"SET self LANGUAGE {lang}",
            f"SET self SYNTHESIS_VOICE {voice}",
            "SET self RATE 0",
        ]:
            s.sendall((line + "\r\n").encode())
            time.sleep(0.04)
            try:
                s.recv(4096)
            except socket.timeout:
                pass
        s.sendall(b"SPEAK\r\n")
        time.sleep(0.05)
        try:
            s.recv(1024)
        except socket.timeout:
            pass
        s.sendall((phrase + "\r\n.\r\n").encode())
        time.sleep(0.05)
        try:
            s.recv(1024)
        except socket.timeout:
            pass
        time.sleep(capture_s - 0.6)
    finally:
        s.close()
    cap.wait(timeout=capture_s + 3)
    rms = measure_rms(wav)
    return {"label": label, "engine": eng, "rms": rms, "audible": rms > 200}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=6)
    ap.add_argument("--probe-duration", type=int, default=4)
    args = ap.parse_args()

    bundle = DEBUG_ROOT / f"transient-multi-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== transient-multi-engine @ {ts()} ===")
    print(f"  rounds: {args.rounds}, probe-duration: {args.probe_duration}s")
    print(f"  bundle: {bundle}")
    print()

    results = []
    silent_when = {}  # engine → first round that went silent
    for r in range(1, args.rounds + 1):
        print(f"--- round {r} ---", flush=True)
        round_records = []
        for eng, lang, voice, phrase in PROBES:
            label = f"r{r}-{eng}"
            rec = probe(label, eng, lang, voice, phrase, bundle,
                        args.probe_duration)
            verdict = "OK" if rec["audible"] else "SILENT"
            print(f"  {eng:<10}: RMS={rec['rms']:>6.0f}  {verdict}", flush=True)
            rec["round"] = r
            round_records.append(rec)
            if not rec["audible"] and eng not in silent_when:
                silent_when[eng] = r
        results.append(round_records)

    print()
    print("=== summary: silence-first-seen per engine ===")
    for eng, _, _, _ in PROBES:
        if eng in silent_when:
            print(f"  {eng:<10}: first silent at round {silent_when[eng]}")
        else:
            print(f"  {eng:<10}: never silent across {args.rounds} rounds")

    # interpretation
    print()
    if not silent_when:
        print("VERDICT: ALL ENGINES AUDIBLE — no transient regression observed")
    elif len(silent_when) == 1:
        only = list(silent_when.keys())[0]
        print(f"VERDICT: ONLY {only} affected → likely PLUGIN bug for {only}")
    else:
        # check if multiple engines went silent in same round
        from collections import Counter
        c = Counter(silent_when.values())
        if any(cnt >= 2 for cnt in c.values()):
            joint_round = next(r for r, cnt in c.items() if cnt >= 2)
            engines = [e for e, r in silent_when.items() if r == joint_round]
            print(f"VERDICT: SHARED-RESOURCE WEDGE — {engines} silent at round "
                  f"{joint_round} together → suspect sink/voicegod-host")
        else:
            print(f"VERDICT: {len(silent_when)} engines silent at different rounds → mixed")

    (bundle / "report.json").write_text(json.dumps({
        "ts": ts(), "rounds": args.rounds, "results": results,
        "silent_when": silent_when,
    }, indent=2, ensure_ascii=False))
    print(f"\nartefacts: {bundle}")


if __name__ == "__main__":
    sys.exit(main())
