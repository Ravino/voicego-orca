#!/usr/bin/env python3
# jack-restart-series.py — PART B verification: voicego survives N moderate
# restarts with audio reaching the SPEAKERS (JACK output), not just cloop.
#
# Per round:
#   stop voicegod → 5s settle → start → wait-ready → 3s warm →
#   for each of 4 engines: JACK-tap probe (capture from
#   alsa_bridge:capture_* — same signal that drives system:playback_*) →
#   5s pause.
#
# Pass criterion: every (round, engine) shows JACK RMS > 200. Anything else
# means a restart wedged the JACK-output path — different and stricter than
# the cloop-based moderate-restart-series.py harness.

from __future__ import annotations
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

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"

ENGINES = [
    ("espeak-ng", "ru", "Russian", "Эспик нг раунд"),
    ("espeak",    "ru", "Russian", "Эспик легаси раунд"),
    ("rhvoice",   "ru", "Irina",   "Ри войс раунд"),
    ("piper",     "ru", "ru_RU-denis-medium", "Пайпер раунд"),
]


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def wait_for_voicegod(timeout_s: int = 15) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(SOCK)
            s.close()
            return True
        except (socket.timeout, ConnectionRefusedError,
                FileNotFoundError, OSError):
            time.sleep(0.3)
    return False


def probe_jack(client_id_tag: str, eng: str, lang: str, voice: str,
               phrase: str, capture_s: float = 5.0) -> dict:
    """Tap alsa_bridge:capture_*, SPEAK via voicego, report RMS at JACK output."""
    client = jack.Client(f"jackprobe-{os.getpid()}-{client_id_tag}")
    in_l = client.inports.register("monitor_L")
    in_r = client.inports.register("monitor_R")

    buf_l: array.array = array.array("f")
    buf_r: array.array = array.array("f")
    active = threading.Event()

    @client.set_process_callback
    def process(_frames):
        if active.is_set():
            buf_l.extend(in_l.get_array())
            buf_r.extend(in_r.get_array())

    client.activate()
    try:
        client.connect("alsa_bridge:capture_1", in_l.name)
        client.connect("alsa_bridge:capture_2", in_r.name)
    except jack.JackError as e:
        client.deactivate()
        client.close()
        return {"engine": eng, "jack_rms": 0.0, "error": f"connect: {e}"}

    active.set()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK)
        s.settimeout(8)
        for line in [
            f"SET self CLIENT_NAME u:jrs:{client_id_tag}",
            f"SET self OUTPUT_MODULE {eng}",
            f"SET self LANGUAGE {lang}",
            f"SET self SYNTHESIS_VOICE {voice}",
            "SET self RATE 0",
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

    nframes = len(buf_l)
    if nframes:
        rms_l = math.sqrt(sum(x*x for x in buf_l) / nframes)
        rms_r = math.sqrt(sum(x*x for x in buf_r) / nframes)
        peak_l = max(abs(x) for x in buf_l)
    else:
        rms_l = rms_r = peak_l = 0.0
    # scale float32 [-1,1] to int16-equivalent for >200 threshold comparison
    return {
        "engine": eng,
        "jack_rms_l_i16": rms_l * 32768.0,
        "jack_rms_r_i16": rms_r * 32768.0,
        "jack_peak_l": peak_l,
        "nframes": nframes,
    }


def main(rounds: int = 10) -> int:
    bundle = DEBUG_ROOT / f"jack-restart-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== jack-restart-series @ {ts()} ===")
    print(f"  rounds: {rounds}")
    print(f"  bundle: {bundle}")
    print()

    results = []
    silence_first: dict[str, int] = {}

    for r in range(1, rounds + 1):
        print(f"--- round {r} ---", flush=True)
        subprocess.run(["systemctl", "--user", "stop", "voicegod.service"],
                       check=False, capture_output=True)
        time.sleep(5)
        subprocess.run(["systemctl", "--user", "start", "voicegod.service"],
                       check=False, capture_output=True)
        if not wait_for_voicegod(15):
            print(f"  voicegod did NOT come up in 15s; abort round")
            results.append({"round": r, "error": "no_start"})
            continue
        time.sleep(3)

        round_records = []
        for eng, lang, voice, phrase_t in ENGINES:
            phrase = f"{phrase_t} {r}"
            tag = f"r{r}-{eng}"
            rec = probe_jack(tag, eng, lang, voice, phrase, capture_s=5.0)
            verdict = ("OK" if max(rec["jack_rms_l_i16"],
                                   rec["jack_rms_r_i16"]) > 200
                       else "SILENT")
            print(f"  {eng:<10}: JACK_L={rec['jack_rms_l_i16']:>7.1f} "
                  f"JACK_R={rec['jack_rms_r_i16']:>7.1f} peak={rec['jack_peak_l']:.3f}"
                  f"  {verdict}", flush=True)
            rec["round"] = r
            rec["verdict"] = verdict
            round_records.append(rec)
            if verdict == "SILENT" and eng not in silence_first:
                silence_first[eng] = r
            time.sleep(0.5)
        results.append({"round": r, "records": round_records})
        print(f"  pause 5s", flush=True)
        time.sleep(5)

    print()
    print("=== SUMMARY ===")
    print(f"{'round':>5} " + " ".join(f"{e:<11}" for e, _, _, _ in ENGINES))
    for r in results:
        if "error" in r:
            print(f"{r['round']:>5} ERROR: {r['error']}")
            continue
        line = f"{r['round']:>5} "
        for rec in r["records"]:
            v = "OK" if rec["verdict"] == "OK" else "SI"
            line += f"{max(rec['jack_rms_l_i16'], rec['jack_rms_r_i16']):>7.0f}{v:<3} "
        print(line)

    print()
    if silence_first:
        print("Wedge accumulated (JACK output):")
        for eng, r in silence_first.items():
            print(f"  {eng}: first silent at round {r}")
    else:
        print(f"ALL {rounds} ROUNDS × 4 ENGINES AUDIBLE ON JACK — "
              f"restart-hardening sufficient at speaker level")

    (bundle / "report.json").write_text(json.dumps({
        "ts": ts(), "rounds": rounds, "results": results,
        "silence_first": silence_first,
    }, indent=2, ensure_ascii=False))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0 if not silence_first else 1


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    sys.exit(main(rounds=n))
