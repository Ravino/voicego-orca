#!/usr/bin/env python3
# jack-speaker-probe.py — PART B verification harness.
#
# Measures audio at the JACK output stage (alsa_bridge:capture_* → system:playback_*),
# which is the SAME signal that reaches the USB headset. Compares with cloop RMS
# to localize where voicego's signal dies.
#
# Setup:
#   - Register monitor ports on a fresh JACK client.
#   - Connect alsa_bridge:capture_1/2 → our monitor ports (parallel tap; the
#     existing alsa_bridge→system:playback_* connections are NOT disturbed).
#   - Start arecord on cloop in parallel.
#   - Speak via voicego SSIP.
#   - Compute RMS for BOTH paths.
#
# Verdict per probe:
#   cloop OK  +  jack OK   → signal reaches speakers; if owner can't hear,
#                             the break is past JACK (audio routing on box / mute / gain).
#   cloop OK  +  jack ZERO → break is between cloop and JACK output (alsa_in
#                             read or JACK port flow broken).
#   cloop ZERO+  jack ZERO → voicego never produced audio.
#
# Usage: jack-speaker-probe.py [--engine espeak-ng] [--lang ru] [--voice Russian]

from __future__ import annotations

import argparse
import array
import math
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

import jack

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
SOCK = f"/run/user/{os.getuid()}/voicego/voicego.sock"


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def cloop_rms_of(path: Path) -> float:
    """Read a 16-bit stereo S16_LE WAV and return RMS."""
    if not path.exists() or path.stat().st_size < 100:
        return 0.0
    try:
        w = wave.open(str(path), "rb")
    except wave.Error:
        return 0.0
    raw = w.readframes(w.getnframes())
    if not raw:
        return 0.0
    sm = struct.unpack(f"<{len(raw)//2}h", raw)
    return math.sqrt(sum(s * s for s in sm) / len(sm))


def speak_via_voicego(
    eng: str, lang: str, voice: str, phrase: str, capture_s: float
) -> None:
    """One transient SSIP session: connect, set, SPEAK, drain capture window."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK)
        s.settimeout(8)
        for line in [
            f"SET self CLIENT_NAME u:p:probe-{eng}-{lang}",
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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", default="espeak-ng")
    ap.add_argument("--lang", default="ru")
    ap.add_argument("--voice", default="Russian")
    ap.add_argument(
        "--phrase",
        default="Проверка джек. Раз два три четыре пять.",
    )
    ap.add_argument("--capture-s", type=float, default=5.0)
    ap.add_argument("--use-spd-say", action="store_true",
                    help="Skip voicego, use spd-say (control test)")
    args = ap.parse_args()

    bundle = DEBUG_ROOT / f"jack-probe-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)

    label = "spd" if args.use_spd_say else f"{args.engine}-{args.lang}"
    print(f"=== jack-speaker-probe @ {ts()} ===")
    print(f"  bundle: {bundle}")
    print(f"  test:   {label}, phrase=«{args.phrase}»")
    print()

    # 1. Open JACK client + monitor ports BEFORE recording starts.
    client = jack.Client(f"voicego-probe-{os.getpid()}")
    in_l = client.inports.register("monitor_L")
    in_r = client.inports.register("monitor_R")
    sample_rate = client.samplerate

    # Accumulators per channel. The callback runs on JACK's RT thread; keep
    # it allocation-light (array.array.extend on a captured local).
    buf_l: array.array = array.array("f")
    buf_r: array.array = array.array("f")
    capture_active = threading.Event()

    @client.set_process_callback
    def process(_frames):
        if capture_active.is_set():
            buf_l.extend(in_l.get_array())
            buf_r.extend(in_r.get_array())

    client.activate()

    # Connect alsa_bridge → our monitor ports. This is a parallel tap; the
    # existing alsa_bridge:capture_* → system:playback_* edges remain.
    try:
        client.connect("alsa_bridge:capture_1", in_l.name)
        client.connect("alsa_bridge:capture_2", in_r.name)
    except jack.JackError as e:
        print(f"connect failed: {e}", file=sys.stderr)
        return 2

    # 2. arecord on cloop in parallel.
    cloop_wav = bundle / f"{label}.cloop.wav"
    cap = subprocess.Popen(
        ["arecord", "-D", "cloop", "-f", "S16_LE", "-r", "48000",
         "-c", "2", "-d", str(int(args.capture_s) + 1), str(cloop_wav)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(0.4)

    # 3. SPEAK.
    capture_active.set()
    if args.use_spd_say:
        subprocess.run(
            ["spd-say", "-w", "-l", args.lang, "-P", "important", args.phrase],
            check=False, timeout=int(args.capture_s) + 2,
        )
        # spd-say -w blocks until played; pad the capture window if shorter.
        time.sleep(0.5)
    else:
        speak_via_voicego(args.engine, args.lang, args.voice, args.phrase,
                          args.capture_s)
    capture_active.clear()

    # 4. Stop capture.
    try:
        cap.wait(timeout=int(args.capture_s) + 3)
    except subprocess.TimeoutExpired:
        cap.kill()
    client.deactivate()
    client.close()

    # 5. Aggregate JACK RMS over captured float32 samples in [-1, 1].
    nframes = len(buf_l)
    if nframes:
        sum_sq_l = sum(x * x for x in buf_l)
        sum_sq_r = sum(x * x for x in buf_r)
        jack_rms_l = math.sqrt(sum_sq_l / nframes)
        jack_rms_r = math.sqrt(sum_sq_r / nframes)
        jack_peak_l = max(abs(x) for x in buf_l)
        jack_peak_r = max(abs(x) for x in buf_r)
    else:
        jack_rms_l = jack_rms_r = jack_peak_l = jack_peak_r = 0.0

    # JACK samples are float32 in [-1, 1]. Scale to int16-equivalent for
    # direct comparison with cloop RMS (which is int16 0..32767).
    jack_rms_l_i16 = jack_rms_l * 32768.0
    jack_rms_r_i16 = jack_rms_r * 32768.0

    cloop_rms = cloop_rms_of(cloop_wav)

    # 6. Verdict.
    cloop_audible = cloop_rms > 200
    jack_audible = (jack_rms_l_i16 > 200) or (jack_rms_r_i16 > 200)

    print(f"  sample rate:     {sample_rate} Hz")
    print(f"  JACK frames cap: {nframes}")
    print(f"  cloop RMS:       {cloop_rms:>8.1f}   "
          f"{'AUDIBLE' if cloop_audible else 'SILENT'}")
    print(f"  JACK RMS L:      {jack_rms_l_i16:>8.1f}   "
          f"(peak={jack_peak_l:.4f} float)")
    print(f"  JACK RMS R:      {jack_rms_r_i16:>8.1f}   "
          f"(peak={jack_peak_r:.4f} float)")
    print(f"  JACK verdict:    {'AUDIBLE' if jack_audible else 'SILENT'}")
    print()

    if cloop_audible and jack_audible:
        print("VERDICT: signal reaches JACK output (= speakers in JACK terms).")
        print("  If owner hears nothing: break is downstream of JACK")
        print("  (system audio mute, gain=0, headset not selected, kernel route).")
    elif cloop_audible and not jack_audible:
        print("VERDICT: signal stops between cloop and JACK output.")
        print("  Suspect alsa_in: not reading cloop, or JACK port flow broken.")
        print("  Check: pid 2056 alive, alsa_bridge:capture_* still connected to")
        print("  system:playback_*, cloop reader not stalled.")
    elif not cloop_audible and not jack_audible:
        print("VERDICT: no signal at either stage — voicego never produced audio")
        print("  or its sink open failed. Check voicego logs for sink errors.")
    else:
        print("VERDICT: anomalous — jack > 0 but cloop = 0; check tap direction.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
