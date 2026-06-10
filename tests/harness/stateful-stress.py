#!/usr/bin/env python3
# stateful-stress.py — long-running test that imitates Orca's fast
# multi-language navigation pattern, to reproduce the espeak-ng
# silent-after-N-cycles stateful bug.
#
# Pattern per cycle:
#   1. SET self LANGUAGE ru  + SYNTHESIS_VOICE Russian  + SPEAK pure-Russian
#   2. (50% chance) CANCEL self mid-speak
#   3. SET self LANGUAGE en  + SYNTHESIS_VOICE English  + SPEAK pure-English
#   4. (50% chance) CANCEL self mid-speak
#
# Every PROBE_INTERVAL cycles (default 50), perform an ISOLATED MEASUREMENT:
#   stop the SET/SPEAK loop briefly, start an arecord capture against cloop,
#   send a clean Russian SPEAK with no CANCEL, wait for full playout, compute
#   RMS. Record (cycle, rms). Output JSON timeline.
#
# Two-run comparison (when called twice — once with unfixed binary loaded,
# once with fixed):
#   - unfixed: expect RMS → 0 after some N cycles (the stateful corruption)
#   - fixed:   expect RMS > 200 throughout
#
# Usage:
#   stateful-stress.py --label unfixed --cycles 600
#   stateful-stress.py --label fixed   --cycles 600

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
DEFAULT_SOCKET = f"/run/user/{os.getuid()}/voicego/voicego.sock"

# Pure-script phrases — no mixed-script leakage.
RU_PHRASE = "Привет проверка одного двух трёх четырёх пяти"
EN_PHRASE = "Hello testing one two three four five"

# Probe phrase (always Russian, for the espeak-ng silent test).
PROBE_PHRASE = "Проверка проверка проверка"


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def spd(msg: str, prio: str = "important") -> None:
    try:
        subprocess.run(
            ["spd-say", "-w", "-l", "ru", "-P", prio, msg],
            timeout=5, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


class SsipConn:
    """Tiny raw SSIP socket wrapper — bypasses speechd.SSIPClient
    voice-enum assertions."""

    def __init__(self, socket_path: str):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(socket_path)
        self.s.settimeout(5)

    def cmd(self, line: str) -> str:
        self.s.sendall((line + "\r\n").encode())
        time.sleep(0.005)
        try:
            return self.s.recv(4096).decode(errors='replace').strip()
        except socket.timeout:
            return "<timeout>"

    def speak(self, text: str) -> str:
        self.s.sendall(b"SPEAK\r\n")
        time.sleep(0.01)
        ack = self.s.recv(1024).decode(errors='replace').strip()
        # Escape SSIP data: leading '.' on a line is doubled.
        body = "\r\n".join(
            (".." + ln[1:] if ln.startswith(".") else ln)
            for ln in text.split("\n")
        )
        self.s.sendall((body + "\r\n.\r\n").encode())
        time.sleep(0.02)
        try:
            return self.s.recv(1024).decode(errors='replace').strip()
        except socket.timeout:
            return "<timeout>"

    def close(self) -> None:
        try:
            self.s.close()
        except OSError:
            pass


def measure_rms(wav_path: Path) -> float:
    if not wav_path.exists() or wav_path.stat().st_size < 100:
        return 0.0
    try:
        w = wave.open(str(wav_path), "rb")
    except wave.Error:
        return 0.0
    raw = w.readframes(w.getnframes())
    if not raw:
        return 0.0
    samples = struct.unpack(f"<{len(raw)//2}h", raw)
    return math.sqrt(sum(s * s for s in samples) / max(len(samples), 1))


def probe_rms(socket_path: str, capture_dir: Path, cycle: int) -> float:
    """Isolated RMS measurement: start arecord, send Russian SPEAK on
    espeak-ng, wait, measure."""
    wav = capture_dir / f"probe-cycle-{cycle:05d}.wav"
    cap = subprocess.Popen(
        ["arecord", "-D", "cloop", "-f", "S16_LE", "-r", "48000",
         "-c", "2", "-d", "4", str(wav)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(0.3)  # let arecord prime

    c = SsipConn(socket_path)
    c.cmd("SET self CLIENT_NAME u:p:probe")
    c.cmd("SET self OUTPUT_MODULE espeak-ng")
    c.cmd("SET self LANGUAGE ru")
    c.cmd("SET self SYNTHESIS_VOICE Russian")
    c.cmd("SET self RATE 0")
    c.speak(PROBE_PHRASE)
    time.sleep(3.0)
    c.close()

    cap.wait(timeout=10)
    return measure_rms(wav)


def stress_cycle(c: SsipConn, lang_ru: bool, cancel: bool) -> None:
    """One iteration: SET lang+voice, SPEAK, maybe CANCEL."""
    if lang_ru:
        c.cmd("SET self LANGUAGE ru")
        c.cmd("SET self SYNTHESIS_VOICE Russian")
        c.speak(RU_PHRASE)
    else:
        c.cmd("SET self LANGUAGE en")
        c.cmd("SET self SYNTHESIS_VOICE English")
        c.speak(EN_PHRASE)
    # Tiny sleep so SPEAK actually starts streaming.
    time.sleep(0.04)
    if cancel:
        c.cmd("CANCEL self")
        time.sleep(0.02)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="run label, e.g. unfixed / fixed")
    ap.add_argument("--cycles", type=int, default=600)
    ap.add_argument("--probe-interval", type=int, default=50,
                    help="run an isolated RMS probe every N cycles")
    ap.add_argument("--cancel-ratio", type=float, default=0.4,
                    help="fraction of SPEAKs followed by CANCEL")
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    args = ap.parse_args()

    if not Path(args.socket).exists():
        print(f"FATAL: socket {args.socket} not present", file=sys.stderr)
        return 2

    bundle = DEBUG_ROOT / f"stateful-{args.label}-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    timeline_path = bundle / "timeline.jsonl"
    summary_path = bundle / "summary.json"

    print(f"=== stateful-stress @ {ts()} label={args.label} cycles={args.cycles} ===")
    spd(f"stateful stress на {args.cycles} циклов, метка {args.label}")

    # One persistent SSIP connection for the stress loop.
    c = SsipConn(args.socket)
    c.cmd("SET self CLIENT_NAME u:p:stress")
    c.cmd("SET self OUTPUT_MODULE espeak-ng")
    c.cmd("SET self RATE 0")
    c.cmd("SET self PITCH 0")

    # Initial probe (cycle 0).
    rms0 = probe_rms(args.socket, bundle, 0)
    timeline = [{"cycle": 0, "rms": rms0, "verdict": "BASELINE"}]
    with timeline_path.open("a") as fh:
        fh.write(json.dumps(timeline[0]) + "\n")
    print(f"  baseline cycle 0: RMS={rms0:.0f}")

    silence_first_seen: int | None = None
    t_start = time.monotonic()

    try:
        for i in range(1, args.cycles + 1):
            lang_ru = (i % 2 == 1)
            cancel = (i % 100 < int(100 * args.cancel_ratio))
            stress_cycle(c, lang_ru=lang_ru, cancel=cancel)

            if i % args.probe_interval == 0:
                # Close the persistent connection briefly so the probe is
                # not racing the loop, then re-open after.
                c.close()
                time.sleep(0.5)
                rms = probe_rms(args.socket, bundle, i)
                verdict = ("SILENT" if rms < 50
                           else "INCONCLUSIVE" if rms < 200
                           else "OK")
                if verdict == "SILENT" and silence_first_seen is None:
                    silence_first_seen = i
                rec = {"cycle": i, "rms": rms, "verdict": verdict,
                       "elapsed_s": time.monotonic() - t_start}
                timeline.append(rec)
                with timeline_path.open("a") as fh:
                    fh.write(json.dumps(rec) + "\n")
                print(f"  cycle {i:5d}: RMS={rms:7.0f}  {verdict}")
                # Resume the stress loop with a fresh connection.
                c = SsipConn(args.socket)
                c.cmd("SET self CLIENT_NAME u:p:stress")
                c.cmd("SET self OUTPUT_MODULE espeak-ng")
                c.cmd("SET self RATE 0")
                c.cmd("SET self PITCH 0")
    finally:
        try:
            c.close()
        except Exception:
            pass

    summary = {
        "label": args.label,
        "cycles_total": args.cycles,
        "probe_interval": args.probe_interval,
        "cancel_ratio": args.cancel_ratio,
        "silence_first_seen_at_cycle": silence_first_seen,
        "timeline": timeline,
        "wall_clock_s": time.monotonic() - t_start,
    }
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False))

    print()
    print(f"=== summary {args.label} ===")
    print(f"  total cycles: {args.cycles}")
    print(f"  probes:       {len(timeline)}")
    print(f"  silence first: "
          + (f"cycle {silence_first_seen}" if silence_first_seen
             else "NEVER (no silence detected)"))
    print(f"  wall: {summary['wall_clock_s']:.1f}s")
    print(f"  artefacts: {bundle}")
    spd(f"stateful {args.label} закончен, "
        + ("ТИШИНА на цикле " + str(silence_first_seen)
           if silence_first_seen else "тишины не было"))
    return 0 if silence_first_seen is None else 1


if __name__ == "__main__":
    sys.exit(main())
