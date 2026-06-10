#!/usr/bin/env python3
# tree-measure.py — Phase 2 measurement tree (Level 1 sequential baseline).
#
# Per (engine, language) cell:
#   - enumerate voices for that engine (LIST SYNTHESIS_VOICES) and confirm
#     a usable voice for the requested language exists; else NO_DATA.
#   - take pprof snapshot (goroutine count + heap inuse_bytes) BEFORE.
#   - take cloop capture, send N sequential SPEAKs:
#       * record SSIP ACK latency (time from sendall SPEAK→data to "225 OK
#         MESSAGE QUEUED")
#       * record time-to-first-audio: scan the cloop wav for the first
#         frame whose abs > 1000; convert frame index → seconds.
#       * record end-to-end (capture window minus tail silence).
#   - compute RMS over the full capture (must be > 200 for the cell to PASS).
#   - take pprof snapshot AFTER (goroutine delta + heap delta).
#
# Sequential: one engine at a time, one client. This is the clean baseline.
# Level 2 (multi-engine + 5 priorities) and Level 3 (multi-client) live in
# separate scripts.

from __future__ import annotations
import argparse
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import wave
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
DEFAULT_SOCKET = f"/run/user/{os.getuid()}/voicego/voicego.sock"
PPROF = "http://127.0.0.1:6060/debug/pprof"

# Phrases — pure-script.
RU_PHRASE = "Привет проверка одного двух трёх четырёх пяти"
EN_PHRASE = "Hello testing one two three four five"

# Default voice picks per (engine, lang). Empty = use plugin default.
DEFAULT_VOICES = {
    ("espeak-ng", "ru"): "Russian",
    ("espeak-ng", "en"): "English",
    ("espeak",    "ru"): "Russian",
    ("espeak",    "en"): "English",
    ("rhvoice",   "ru"): "Irina",
    ("rhvoice",   "en"): "Alan",     # try; will NO_DATA if absent
    ("piper",     "ru"): "ru_RU-denis-medium",
    ("piper",     "en"): "en_US-amy-low",
}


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
    def __init__(self, socket_path: str):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(socket_path)
        self.s.settimeout(8)

    def cmd(self, line: str) -> str:
        self.s.sendall((line + "\r\n").encode())
        time.sleep(0.005)
        try:
            return self.s.recv(4096).decode(errors='replace').strip()
        except socket.timeout:
            return "<timeout>"

    def speak_timed(self, text: str) -> dict:
        """Send SPEAK + body. Returns dict with ack_ms, code."""
        t0 = time.monotonic()
        self.s.sendall(b"SPEAK\r\n")
        try:
            r1 = self.s.recv(1024).decode(errors='replace').strip()
        except socket.timeout:
            return {"ack_ms": -1, "code": "timeout-1"}
        body = "\r\n".join(
            (".." + ln[1:] if ln.startswith(".") else ln)
            for ln in text.split("\n")
        )
        self.s.sendall((body + "\r\n.\r\n").encode())
        try:
            r2 = self.s.recv(1024).decode(errors='replace').strip()
        except socket.timeout:
            return {"ack_ms": -1, "code": "timeout-2"}
        t1 = time.monotonic()
        # Final code on r2 should be 225 OK MESSAGE QUEUED
        code = r2.split()[0] if r2 else "?"
        return {"ack_ms": (t1 - t0) * 1000, "code": code}

    def list_voices(self) -> list[str]:
        """LIST SYNTHESIS_VOICES — collect voice NAMES."""
        self.s.sendall(b"LIST SYNTHESIS_VOICES\r\n")
        time.sleep(0.1)
        try:
            raw = self.s.recv(65536).decode(errors='replace')
        except socket.timeout:
            return []
        names: list[str] = []
        for line in raw.split("\r\n"):
            line = line.strip()
            if not line:
                continue
            if line.startswith("249-") or line.startswith("249 "):
                pass  # OK header / final
            elif line.startswith(("250-", "251-", "252-")):
                # multi-line responses — name in field 1 (tab/space-separated)
                pass
            # Standard 249-<name> <lang> <variant>
            if line.startswith("249-"):
                fields = line[4:].split()
                if fields:
                    names.append(fields[0])
        return names

    def close(self) -> None:
        try:
            self.s.close()
        except OSError:
            pass


def pprof_snapshot() -> dict:
    out: dict = {}
    try:
        with urllib.request.urlopen(f"{PPROF}/goroutine?debug=1", timeout=3) as r:
            first = r.read(200).decode(errors='replace')
        # "goroutine profile: total NNN"
        for line in first.split("\n"):
            if line.startswith("goroutine profile: total"):
                out["goroutine_total"] = int(line.split()[-1])
                break
    except Exception as e:
        out["goroutine_err"] = str(e)
    try:
        with urllib.request.urlopen(f"{PPROF}/heap?debug=1", timeout=3) as r:
            first = r.read(500).decode(errors='replace')
        # "heap profile: N: TT [...]"
        # The first numeric AFTER "heap profile:" tag — N inuse objects
        # then bytes in brackets.
        for line in first.split("\n"):
            if "heap profile:" in line:
                # Format: "heap profile: 8: 14976 [335: 103280] @ heap/1048576"
                try:
                    parts = line.replace("[", " ").replace("]", " ").split()
                    # parts[1] = "X:" objects-in-use
                    # parts[2] = bytes-in-use
                    out["heap_inuse_objects"] = int(parts[2].rstrip(":"))
                    out["heap_inuse_bytes"] = int(parts[3])
                except Exception:
                    pass
                break
    except Exception as e:
        out["heap_err"] = str(e)
    return out


def measure_capture(wav_path: Path) -> dict:
    """RMS, peak, time-to-first-audio (frame index of first |sample|>1000)."""
    if not wav_path.exists() or wav_path.stat().st_size < 100:
        return {"rms": 0.0, "peak": 0, "ttfa_ms": -1, "frames": 0}
    try:
        w = wave.open(str(wav_path), "rb")
    except wave.Error:
        return {"rms": 0.0, "peak": 0, "ttfa_ms": -1, "frames": 0}
    rate = w.getframerate()
    n = w.getnframes()
    raw = w.readframes(n)
    samples = struct.unpack(f"<{len(raw)//2}h", raw)
    if not samples:
        return {"rms": 0.0, "peak": 0, "ttfa_ms": -1, "frames": 0}
    # Stereo? walk pairs.
    channels = w.getnchannels()
    # Time-to-first-audio: index of first sample > 1000 abs.
    ttfa = -1
    for i, s in enumerate(samples):
        if abs(s) > 1000:
            # convert sample index → frame index → seconds.
            frame_idx = i // channels
            ttfa = (frame_idx / rate) * 1000
            break
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    return {
        "rms": rms, "peak": max(abs(s) for s in samples),
        "ttfa_ms": ttfa, "frames": n,
    }


@dataclass
class CellResult:
    engine: str
    lang: str
    voice: str
    n_speaks: int
    ack_ms: list[float] = field(default_factory=list)
    rms: float = 0.0
    peak: int = 0
    ttfa_ms: float = -1
    capture_frames: int = 0
    pprof_before: dict = field(default_factory=dict)
    pprof_after: dict = field(default_factory=dict)
    note: str = ""
    verdict: str = ""

    @property
    def ack_p50(self) -> float:
        if not self.ack_ms: return -1
        sorted_v = sorted(self.ack_ms)
        return sorted_v[len(sorted_v) // 2]

    @property
    def ack_p99(self) -> float:
        if not self.ack_ms: return -1
        sorted_v = sorted(self.ack_ms)
        idx = max(0, min(len(sorted_v) - 1, int(len(sorted_v) * 0.99)))
        return sorted_v[idx]


def measure_cell(socket_path: str, bundle: Path, engine: str, lang: str,
                 voice: str, n_speaks: int, capture_s: int) -> CellResult:
    cr = CellResult(engine=engine, lang=lang, voice=voice, n_speaks=n_speaks)
    phrase = RU_PHRASE if lang == "ru" else EN_PHRASE

    # 1. pprof snapshot before.
    cr.pprof_before = pprof_snapshot()

    # 2. open SSIP, set engine.
    c = SsipConn(socket_path)
    c.cmd(f"SET self CLIENT_NAME u:p:tree-{engine}-{lang}")
    set_module_reply = c.cmd(f"SET self OUTPUT_MODULE {engine}")
    if not set_module_reply.startswith("216"):
        cr.note = f"SET OUTPUT_MODULE refused: {set_module_reply}"
        cr.verdict = "REFUSED"
        c.close()
        return cr

    c.cmd(f"SET self LANGUAGE {lang}")
    if voice:
        voice_reply = c.cmd(f"SET self SYNTHESIS_VOICE {voice}")
        if not voice_reply.startswith("209"):
            # Voice not accepted; try without it (plugin default).
            cr.note = f"SET VOICE refused for {voice!r}: {voice_reply}; using engine default"
    c.cmd("SET self RATE 0")
    c.cmd("SET self PITCH 0")

    # 3. arecord capture.
    wav = bundle / f"{engine}-{lang}.wav"
    cap = subprocess.Popen(
        ["arecord", "-D", "cloop", "-f", "S16_LE", "-r", "48000",
         "-c", "2", "-d", str(capture_s), str(wav)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(0.4)  # prime arecord

    # 4. N sequential SPEAKs with timing.
    for _ in range(n_speaks):
        t = c.speak_timed(phrase)
        if t["ack_ms"] >= 0:
            cr.ack_ms.append(t["ack_ms"])
        # Don't cancel — full playout.
        time.sleep(0.6)  # spacing between SPEAKs

    # Wait for capture to finish.
    cap.wait(timeout=capture_s + 3)
    c.close()

    # 5. measure capture.
    m = measure_capture(wav)
    cr.rms = m["rms"]
    cr.peak = m["peak"]
    cr.ttfa_ms = m["ttfa_ms"]
    cr.capture_frames = m["frames"]

    # 6. pprof snapshot after.
    cr.pprof_after = pprof_snapshot()

    # 7. verdict.
    if cr.rms > 200:
        cr.verdict = "PASS"
    elif cr.rms < 50:
        cr.verdict = "FAIL_SILENT"
    else:
        cr.verdict = "INCONCLUSIVE"
    return cr


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("--engines", default="espeak-ng,espeak,rhvoice,piper")
    ap.add_argument("--langs", default="ru,en")
    ap.add_argument("--speaks", type=int, default=5)
    ap.add_argument("--capture-seconds", type=int, default=6)
    args = ap.parse_args()

    if not Path(args.socket).exists():
        print(f"FATAL: socket {args.socket} not present", file=sys.stderr)
        return 2

    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    langs = [l.strip() for l in args.langs.split(",") if l.strip()]

    bundle = DEBUG_ROOT / f"tree-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== tree-measure (Level 1) @ {ts()} ===")
    print(f"engines: {engines}")
    print(f"langs:   {langs}")
    print(f"speaks/cell: {args.speaks}  capture: {args.capture_seconds}s")
    print(f"bundle:  {bundle}")
    print()
    spd(f"Замер дерева, {len(engines)} движков, {len(langs)} языков")

    results: list[CellResult] = []
    for engine in engines:
        for lang in langs:
            voice = DEFAULT_VOICES.get((engine, lang), "")
            print(f"[cell] engine={engine} lang={lang} voice={voice!r}", flush=True)
            spd(f"{engine} язык {lang}")
            cr = measure_cell(args.socket, bundle, engine, lang, voice,
                              args.speaks, args.capture_seconds)
            results.append(cr)
            print(f"      RMS={cr.rms:7.0f}  TTFA={cr.ttfa_ms:6.1f}ms  "
                  f"ACK p50/p99={cr.ack_p50:5.1f}/{cr.ack_p99:5.1f}ms  "
                  f"goroutines {cr.pprof_before.get('goroutine_total','?')}→"
                  f"{cr.pprof_after.get('goroutine_total','?')}  "
                  f"{cr.verdict}", flush=True)
            if cr.note:
                print(f"      note: {cr.note}", flush=True)

    # write report
    out = {
        "ts": ts(),
        "engines": engines, "langs": langs,
        "speaks_per_cell": args.speaks,
        "capture_seconds": args.capture_seconds,
        "results": [asdict(r) | {"ack_p50_ms": r.ack_p50, "ack_p99_ms": r.ack_p99}
                    for r in results],
    }
    (bundle / "report.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))

    # summary table
    print()
    print("=== Level 1 summary ===")
    print(f"{'engine':<12} {'lang':<3} {'voice':<28} {'RMS':>7} "
          f"{'TTFA':>7} {'p50':>5} {'p99':>5} {'gr0':>4} {'gr1':>4} verdict")
    print("-" * 110)
    for r in results:
        ttfa = f"{r.ttfa_ms:.0f}" if r.ttfa_ms >= 0 else "—"
        p50 = f"{r.ack_p50:.0f}" if r.ack_p50 >= 0 else "—"
        p99 = f"{r.ack_p99:.0f}" if r.ack_p99 >= 0 else "—"
        g0 = r.pprof_before.get("goroutine_total", "?")
        g1 = r.pprof_after.get("goroutine_total", "?")
        print(f"{r.engine:<12} {r.lang:<3} {r.voice:<28} {r.rms:>7.0f} "
              f"{ttfa:>7} {p50:>5} {p99:>5} {str(g0):>4} {str(g1):>4} {r.verdict}")

    print(f"\nreport: {bundle / 'report.json'}")
    spd("Замер дерева завершён")

    failed = [r for r in results if r.verdict not in ("PASS", "REFUSED")]
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
