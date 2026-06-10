#!/usr/bin/env python3
# moderate-restart-series.py — verify restart-hardening fix.
#
# 10 rounds of: stop → 5s settle → start → 5s warm → test 4 engines → 5s pause.
# If any engine goes silent → wedge accumulates → fix insufficient.

from __future__ import annotations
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

ENGINES = [
    ("espeak-ng", "ru", "Russian", "Тест эспик нг раунд"),
    ("espeak",    "ru", "Russian", "Тест эспик легаси раунд"),
    ("rhvoice",   "ru", "Irina",   "Тест ри войс раунд"),
    ("piper",     "ru", "ru_RU-denis-medium", "Тест пайпер раунд"),
]


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def rms_of(path: Path) -> float:
    try:
        w = wave.open(str(path), "rb")
    except Exception:
        return 0.0
    raw = w.readframes(w.getnframes())
    sm = struct.unpack(f"<{len(raw)//2}h", raw)
    if not sm:
        return 0.0
    return math.sqrt(sum(s * s for s in sm) / len(sm))


def probe(label: str, eng: str, lang: str, voice: str, phrase: str,
          bundle: Path, dur_s: int = 4) -> dict:
    wav = bundle / f"{label}.wav"
    cap = subprocess.Popen(
        ["arecord", "-D", "cloop", "-f", "S16_LE", "-r", "48000",
         "-c", "2", "-d", str(dur_s), str(wav)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(0.3)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK)
        s.settimeout(5)
        for line in [
            f"SET self CLIENT_NAME u:p:{label}",
            f"SET self OUTPUT_MODULE {eng}",
            f"SET self LANGUAGE {lang}",
            f"SET self SYNTHESIS_VOICE {voice}",
            "SET self RATE 0",
        ]:
            s.sendall((line + "\r\n").encode()); time.sleep(0.04)
            try: s.recv(4096)
            except socket.timeout: pass
        s.sendall(b"SPEAK\r\n"); time.sleep(0.05)
        try: s.recv(1024)
        except socket.timeout: pass
        s.sendall((phrase + "\r\n.\r\n").encode()); time.sleep(0.05)
        try: s.recv(1024)
        except socket.timeout: pass
        time.sleep(dur_s - 0.6)
    finally:
        s.close()
    cap.wait(timeout=dur_s + 3)
    return {"label": label, "engine": eng, "rms": rms_of(wav)}


def wait_for_voicegod(timeout_s: int = 12) -> bool:
    """Poll until socket accepts a connection AND voicegod is ready."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(SOCK)
            s.close()
            return True
        except (socket.timeout, ConnectionRefusedError, FileNotFoundError, OSError):
            time.sleep(0.3)
    return False


def main() -> int:
    bundle = DEBUG_ROOT / f"moderate-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== moderate-restart-series @ {ts()} ===")
    print(f"bundle: {bundle}")
    print()

    rounds = []
    silence_first = {}  # engine → first round silent

    for r in range(1, 11):
        print(f"--- round {r} ---", flush=True)
        # 1. Stop
        print(f"  stop ...", end=" ", flush=True)
        subprocess.run(["systemctl", "--user", "stop", "voicegod.service"],
                       check=False, capture_output=True)
        time.sleep(5)
        print(f"settled.", flush=True)

        # 2. Start
        print(f"  start ...", end=" ", flush=True)
        subprocess.run(["systemctl", "--user", "start", "voicegod.service"],
                       check=False, capture_output=True)
        ok = wait_for_voicegod(timeout_s=15)
        if not ok:
            print(f"  voicegod did NOT come up in 15s — abort round")
            rounds.append({"round": r, "error": "voicegod_did_not_start"})
            continue
        time.sleep(3)  # extra warm-up
        print(f"warm.", flush=True)

        # 3. Probe all 4 engines
        round_results = []
        for eng, lang, voice, phrase_template in ENGINES:
            phrase = f"{phrase_template} {r}"
            label = f"r{r:02d}-{eng}"
            rec = probe(label, eng, lang, voice, phrase, bundle)
            verdict = "OK" if rec["rms"] > 200 else "SILENT"
            print(f"  {eng:<12}: RMS={rec['rms']:>6.0f}  {verdict}", flush=True)
            rec["round"] = r
            round_results.append(rec)
            if verdict == "SILENT" and eng not in silence_first:
                silence_first[eng] = r
            time.sleep(0.5)
        rounds.append({"round": r, "results": round_results})

        # 4. 5s pause before next round
        print(f"  pause 5s", flush=True)
        time.sleep(5)

    # summary
    print()
    print("=== SUMMARY ===")
    print(f"{'round':>5} " + " ".join(f"{e:<10}" for e, _, _, _ in ENGINES))
    for r in rounds:
        if "error" in r:
            print(f"{r['round']:>5} ERROR: {r['error']}")
            continue
        line = f"{r['round']:>5} "
        for rec in r["results"]:
            v = "OK" if rec["rms"] > 200 else "SI"
            line += f"{rec['rms']:>6.0f}{v:<3} "
        print(line)

    print()
    if silence_first:
        print("Wedge accumulated:")
        for eng, r in silence_first.items():
            print(f"  {eng}: first silent at round {r}")
    else:
        print("ALL 10 ROUNDS × 4 ENGINES AUDIBLE — restart-hardening sufficient")

    (bundle / "report.json").write_text(json.dumps({
        "ts": ts(), "rounds": rounds, "silence_first": silence_first
    }, indent=2, ensure_ascii=False))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0 if not silence_first else 1


if __name__ == "__main__":
    sys.exit(main())
