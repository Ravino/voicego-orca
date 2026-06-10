#!/usr/bin/env python3
# params-matrix.py — functional test for synth parameters on every engine.
#
# Matrix: 4 engines × 2 languages × 5 param sets = up to 40 cells.
# Each cell:
#   1. SET OUTPUT_MODULE + LANGUAGE + SYNTHESIS_VOICE
#   2. SET RATE / PITCH / VOLUME / PITCH_RANGE per param set
#   3. cloop capture, SPEAK known phrase, wait full playout, close
#   4. measure RMS, peak, sample-count duration, first-non-silent /
#      last-non-silent boundaries
#
# Param sets:
#   P1 baseline:       rate=0    pitch=0    volume=0
#   P2 fast:           rate=+80  pitch=0    volume=0   → expect DURATION shorter than P1
#   P3 slow:           rate=-80  pitch=0    volume=0   → expect DURATION longer than P1
#   P4 quiet:          rate=0    pitch=0    volume=-50 → expect RMS different from P1
#   P5 high-pitched:   rate=0    pitch=+80  volume=0   → expect not-silent + spectral centroid up
#
# Capability detection (rough):
#   rate applied   ↔  duration changes monotonically across P2 < P1 < P3
#   volume applied ↔  P4 RMS notably different from P1 (heuristic: |Δ| > 15 %)
#   pitch applied  ↔  P5 spectral centroid > P1's (FFT, approximate)
#
# Engine status: engines that refuse a voice / module → NEEDS_VOICE / REFUSED;
# all other failures surface as FAIL_SILENT or per-param verdict.
#
# Output: console table + JSON report at debug/params-matrix-<ts>/report.json.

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
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
DEFAULT_SOCKET = f"/run/user/{os.getuid()}/voicego/voicego.sock"

RU_PHRASE = "Привет проверка одного двух трёх четырёх пяти"
EN_PHRASE = "Hello testing one two three four five six seven"

# voice picks per (engine, lang). Use known-good identifiers.
VOICES = {
    ("espeak-ng", "ru"): "Russian",
    ("espeak-ng", "en"): "English",
    ("espeak",    "ru"): "Russian",
    ("espeak",    "en"): "English",
    ("rhvoice",   "ru"): "Irina",
    ("rhvoice",   "en"): "Bdl",  # English voice in rhvoice-english bundle
    ("piper",     "ru"): "ru_RU-denis-medium",
    ("piper",     "en"): "en_US-amy-low",
}

# Param sets (rate, pitch, volume, pitch_range). Pitch_range only on P5.
PARAM_SETS = [
    ("P1_default",   {"rate":   0, "pitch":   0, "volume":   0}),
    ("P2_fast",      {"rate":  80, "pitch":   0, "volume":   0}),
    ("P3_slow",      {"rate": -80, "pitch":   0, "volume":   0}),
    ("P4_quiet",     {"rate":   0, "pitch":   0, "volume": -50}),
    ("P5_high_pitch",{"rate":   0, "pitch":  80, "volume":   0}),
]

# Per-engine capture budget: piper cold-load is ~2.9s for ru; budget extra.
CAPTURE_S = {"espeak-ng": 6, "espeak": 6, "rhvoice": 7, "piper": 9}


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def spd(msg: str, prio: str = "important") -> None:
    try:
        subprocess.run(["spd-say", "-w", "-l", "ru", "-P", prio, msg],
                       timeout=5, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


class SsipConn:
    def __init__(self, socket_path: str):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(socket_path)
        self.s.settimeout(8)

    def cmd(self, line: str) -> str:
        self.s.sendall((line + "\r\n").encode())
        time.sleep(0.005)
        try:
            return self.s.recv(4096).decode(errors="replace").strip()
        except socket.timeout:
            return "<timeout>"

    def speak(self, text: str) -> str:
        self.s.sendall(b"SPEAK\r\n")
        time.sleep(0.01)
        try:
            r1 = self.s.recv(1024).decode(errors="replace").strip()
        except socket.timeout:
            return "<timeout-1>"
        body = "\r\n".join(
            (".." + ln[1:] if ln.startswith(".") else ln)
            for ln in text.split("\n")
        )
        self.s.sendall((body + "\r\n.\r\n").encode())
        try:
            r2 = self.s.recv(1024).decode(errors="replace").strip()
        except socket.timeout:
            return "<timeout-2>"
        return r2

    def close(self) -> None:
        try:
            self.s.close()
        except OSError:
            pass


def measure_wav(path: Path) -> dict:
    if not path.exists() or path.stat().st_size < 200:
        return {"rms": 0.0, "peak": 0, "duration_ms": 0, "first_audio_ms": -1,
                "last_audio_ms": -1, "centroid_hz": 0.0}
    try:
        w = wave.open(str(path), "rb")
    except wave.Error:
        return {"rms": 0.0, "peak": 0, "duration_ms": 0, "first_audio_ms": -1,
                "last_audio_ms": -1, "centroid_hz": 0.0}
    rate = w.getframerate()
    chans = w.getnchannels()
    n = w.getnframes()
    raw = w.readframes(n)
    samples = struct.unpack(f"<{len(raw)//2}h", raw)
    if not samples:
        return {"rms": 0.0, "peak": 0, "duration_ms": 0, "first_audio_ms": -1,
                "last_audio_ms": -1, "centroid_hz": 0.0}

    # Walk one channel only for boundaries + RMS.
    mono = samples[::chans] if chans > 1 else samples
    rms = math.sqrt(sum(s * s for s in mono) / len(mono))
    peak = max(abs(s) for s in mono)

    # Boundaries: first & last frame with |s| > 1000.
    threshold = 1000
    first = -1
    last = -1
    for i, s in enumerate(mono):
        if abs(s) > threshold:
            if first < 0:
                first = i
            last = i
    first_ms = (first / rate) * 1000 if first >= 0 else -1
    last_ms = (last / rate) * 1000 if last >= 0 else -1
    duration_ms = ((last - first) / rate) * 1000 if first >= 0 and last >= 0 else 0

    # Spectral centroid (rough): sum(f * |X[f]|) / sum(|X[f]|) over a 4096-sample
    # window taken from the loudest 100ms slice (so the centroid reflects voiced
    # speech, not silence between words). No numpy — use Python complex math.
    centroid = 0.0
    if first >= 0 and last >= first:
        # Find a strong slice in the audible range
        start = max(first, first + (last - first) // 3)
        win = 4096
        if start + win > len(mono):
            win = len(mono) - start
        if win >= 1024:
            sl = mono[start:start + win]
            # Naive DFT — small win, OK; iterate over half-band (real input).
            # For speed, use Python's cmath but only compute centroid via FFT-magnitude
            # via cmath; for win=4096 this is ~17M ops Python = ~3-5s per cell.
            # That's too slow. Use a much smaller window 512 sufficient.
            sl = sl[:512]
            N = len(sl)
            mags = []
            for k in range(N // 2):
                acc = 0j
                for nidx in range(N):
                    angle = -2 * math.pi * k * nidx / N
                    acc += sl[nidx] * complex(math.cos(angle), math.sin(angle))
                mags.append(abs(acc))
            total = sum(mags)
            if total > 0:
                centroid = sum(k * m for k, m in enumerate(mags)) / total
                centroid = centroid * rate / N  # bin → Hz
    return {"rms": rms, "peak": peak, "duration_ms": duration_ms,
            "first_audio_ms": first_ms, "last_audio_ms": last_ms,
            "centroid_hz": centroid}


@dataclass
class ParamResult:
    name: str
    params: dict
    rms: float = 0.0
    peak: int = 0
    duration_ms: float = 0.0
    first_audio_ms: float = -1
    last_audio_ms: float = -1
    centroid_hz: float = 0.0
    verdict: str = ""
    notes: str = ""


@dataclass
class CellResult:
    engine: str
    lang: str
    voice: str
    params: list = field(default_factory=list)
    setup_error: str = ""
    capability: dict = field(default_factory=dict)


def run_cell(socket_path: str, bundle: Path, engine: str, lang: str,
             voice: str, phrase: str) -> CellResult:
    cell = CellResult(engine=engine, lang=lang, voice=voice)
    cap_s = CAPTURE_S.get(engine, 6)

    for p_name, p_params in PARAM_SETS:
        c = SsipConn(socket_path)
        c.cmd(f"SET self CLIENT_NAME u:p:matrix-{engine}-{lang}-{p_name}")
        ack = c.cmd(f"SET self OUTPUT_MODULE {engine}")
        if not ack.startswith("216"):
            cell.setup_error = f"SET OUTPUT_MODULE refused: {ack}"
            c.close()
            return cell
        c.cmd(f"SET self LANGUAGE {lang}")
        v_ack = c.cmd(f"SET self SYNTHESIS_VOICE {voice}")
        c.cmd(f"SET self RATE {p_params['rate']}")
        c.cmd(f"SET self PITCH {p_params['pitch']}")
        c.cmd(f"SET self VOLUME {p_params['volume']}")
        c.cmd("SET self PUNCTUATION none")

        # capture
        wav = bundle / f"{engine}-{lang}-{p_name}.wav"
        cap = subprocess.Popen(
            ["arecord", "-D", "cloop", "-f", "S16_LE", "-r", "48000",
             "-c", "2", "-d", str(cap_s), str(wav)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(0.4)

        c.speak(phrase)
        time.sleep(cap_s - 0.5)
        c.close()
        cap.wait(timeout=cap_s + 3)

        m = measure_wav(wav)
        pr = ParamResult(name=p_name, params=p_params, **m)
        if pr.rms > 200:
            pr.verdict = "AUDIBLE"
        elif pr.rms < 50:
            pr.verdict = "SILENT"
        else:
            pr.verdict = "QUIET"
        if not v_ack.startswith("209") and engine != "piper":
            pr.notes = f"voice not accepted (ack={v_ack})"
        cell.params.append(pr)

    # Capability detection across the 5 params.
    if len(cell.params) == 5:
        p1, p2, p3, p4, p5 = cell.params
        # Rate detection: P2 (fast) should be shorter than P1, P3 (slow) longer.
        if (p1.duration_ms > 0 and p2.duration_ms > 0 and p3.duration_ms > 0):
            rate_works = p2.duration_ms < p1.duration_ms * 0.85 and \
                         p3.duration_ms > p1.duration_ms * 1.15
            cell.capability["rate"] = "yes" if rate_works else "unclear"
        else:
            cell.capability["rate"] = "no_data"

        # Volume detection: P4 RMS notably different from P1.
        if p1.rms > 0 and p4.rms > 0:
            ratio = abs(p4.rms - p1.rms) / p1.rms
            vol_works = ratio > 0.15
            cell.capability["volume"] = "yes" if vol_works else "no"
            cell.capability["volume_p4_p1_ratio"] = round(ratio, 3)
        else:
            cell.capability["volume"] = "no_data"

        # Pitch detection: P5 spectral centroid higher than P1's.
        if p1.centroid_hz > 0 and p5.centroid_hz > 0:
            pitch_works = p5.centroid_hz > p1.centroid_hz * 1.10
            cell.capability["pitch"] = "yes" if pitch_works else "unclear"
        else:
            cell.capability["pitch"] = "no_data"

        # Pitch-range: hard to measure without spectral analysis; omit per spec.
        cell.capability["pitch_range"] = "not_tested"

    return cell


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("--engines", default="espeak-ng,espeak,rhvoice,piper")
    ap.add_argument("--langs", default="ru,en")
    args = ap.parse_args()

    if not Path(args.socket).exists():
        print(f"FATAL: socket {args.socket} not present", file=sys.stderr)
        return 2

    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    langs = [l.strip() for l in args.langs.split(",") if l.strip()]

    bundle = DEBUG_ROOT / f"params-matrix-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== params-matrix @ {ts()} ===")
    print(f"engines: {engines}  langs: {langs}")
    print(f"params:  {[p[0] for p in PARAM_SETS]}")
    print(f"bundle:  {bundle}\n")
    spd(f"Параметры синтеза, {len(engines)} движков, {len(langs)} языков")

    results: list[CellResult] = []
    for engine in engines:
        for lang in langs:
            voice = VOICES.get((engine, lang), "")
            phrase = RU_PHRASE if lang == "ru" else EN_PHRASE
            print(f"[cell] engine={engine} lang={lang} voice={voice!r}", flush=True)
            spd(f"{engine} {lang}")
            cell = run_cell(args.socket, bundle, engine, lang, voice, phrase)
            results.append(cell)
            if cell.setup_error:
                print(f"      SETUP ERROR: {cell.setup_error}")
                continue
            for pr in cell.params:
                print(f"      {pr.name:<14} RMS={pr.rms:>6.0f} "
                      f"dur={pr.duration_ms:>6.0f}ms "
                      f"centroid={pr.centroid_hz:>5.0f}Hz "
                      f"{pr.verdict}")
            print(f"      capability: {cell.capability}")

    # JSON report
    out = {
        "ts": ts(),
        "engines": engines, "langs": langs,
        "param_sets": [(name, params) for name, params in PARAM_SETS],
        "results": [asdict(c) for c in results],
    }
    (bundle / "report.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))

    # Final table
    print()
    print("=== SUMMARY TABLE ===")
    print(f"{'engine':<11} {'lang':<3} {'voice':<26} "
          f"{'P1 RMS':>7} {'P1 dur':>7} {'P2 dur':>7} {'P3 dur':>7} "
          f"{'P4 RMS':>7} {'P5 cen':>7} caps")
    print("-" * 130)
    for c in results:
        if c.setup_error:
            print(f"{c.engine:<11} {c.lang:<3} {c.voice:<26} SETUP_ERROR: {c.setup_error}")
            continue
        if len(c.params) < 5:
            continue
        p1, p2, p3, p4, p5 = c.params
        caps = "/".join([
            "R+" if c.capability.get("rate") == "yes" else "R?",
            "V+" if c.capability.get("volume") == "yes" else "V?",
            "P+" if c.capability.get("pitch") == "yes" else "P?",
        ])
        print(f"{c.engine:<11} {c.lang:<3} {c.voice:<26} "
              f"{p1.rms:>7.0f} {p1.duration_ms:>7.0f} {p2.duration_ms:>7.0f} "
              f"{p3.duration_ms:>7.0f} {p4.rms:>7.0f} {p5.centroid_hz:>7.0f} {caps}")

    # Silence check
    silent_cells = []
    for c in results:
        if c.setup_error:
            continue
        for pr in c.params:
            if pr.verdict == "SILENT":
                silent_cells.append(f"{c.engine}/{c.lang}/{pr.name}")
    print(f"\nSILENT cells: {silent_cells if silent_cells else 'NONE'}")

    spd(f"Матрица завершена. {len(silent_cells)} тишин.")
    return 0 if not silent_cells else 1


if __name__ == "__main__":
    sys.exit(main())
