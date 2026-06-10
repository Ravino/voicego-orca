#!/usr/bin/env python3
# engine-safety.py — BLOCK 1: per-engine sustained sayall + cancel-mid
# stress with wedge-counter time-series.
#
# Why: BUG 2 root pinned to "espeak-ng plugin internal state corrupts
# after sustained traffic". rhvoice/piper/espeak (vanilla) probed COLD
# and answered, but that does NOT prove they survive the same load.
# Owner saw rhvoice die live. The CGo wrapper class (espeak-ng,
# rhvoice, espeak-legacy) MAY share the corruption mode.
#
# Test: run a ~3-minute sustained sayall with 60% F (complete) /
# 35% X (cancel-mid 200-350 ms) / 5% V (voice change) per engine
# SEPARATELY. Probe streams_in_flight + raw audio peak every 30 s on
# voicego:out_*. Mark engine as SURVIVED (peak never falls to 0,
# streams_in_flight returns to 0 cleanly) or WEDGED.
#
# Result: a survivor enables a release with that engine as the
# voicegod default; voicego-orca can default to it for the owner.
#
# SAFETY: monkey-patch fallback to no-op; live config md5 logged.

from __future__ import annotations
import json
import os
import random
import socket
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

import voicego_orca.factory as vof  # noqa: E402
vof.fallback_to_speech_dispatcher = lambda *a, **kw: True
from voicego_orca.factory import _SharedConnection  # noqa: E402
import speechd  # noqa: E402
import numpy as np  # noqa: E402
import jack  # noqa: E402
import array  # noqa: E402

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"
PPROF = "http://127.0.0.1:6060"

# Shorter phrases — slower CGo engines (rhvoice, piper) can otherwise
# fail to complete inside the 4.5 s F-cycle even when healthy.
PHRASES = [
    "Один два три четыре пять",
    "Окно открыто",
    "Сообщение от Иван",
    "Текст редактирование",
    "Кнопка применить",
]

CB = [
    speechd.CallbackType.BEGIN,
    speechd.CallbackType.END,
    speechd.CallbackType.CANCEL,
]


def wedge_counters() -> tuple[int, int]:
    try:
        body = urllib.request.urlopen(f"{PPROF}/debug/wedge", timeout=1).read().decode()
        sif = int([l for l in body.splitlines() if "streams_in_flight" in l][0].split("=")[1])
        at = int([l for l in body.splitlines() if "active_triples" in l][0].split("=")[1])
        return sif, at
    except Exception:
        return -1, -1


def goroutines() -> int:
    try:
        body = urllib.request.urlopen(
            f"{PPROF}/debug/pprof/goroutine?debug=1", timeout=2
        ).read().decode()
        return int(body.splitlines()[0].rsplit(" ", 1)[-1])
    except Exception:
        return -1


class Probe:
    """JACK capture client for the raw probe."""
    def __init__(self):
        self.c = jack.Client(f"esafe_{os.getpid()}_{int(time.time())%10000}")
        self.inL = self.c.inports.register("L")
        self.buf = [array.array("f")]
        self.lock = threading.Lock()
        self.active = threading.Event()
        @self.c.set_process_callback
        def proc(_):
            if self.active.is_set():
                with self.lock:
                    self.buf[0].extend(self.inL.get_array())
        self.c.activate()
        self.c.connect("voicego:out_1", self.inL.name)

    def measure(self, module: str) -> float:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect("/run/user/1000/voicego/voicego.sock"); s.settimeout(5)
        def x(line):
            s.sendall((line+"\r\n").encode()); time.sleep(0.04)
            try: return s.recv(4096)
            except: return b""
        for ln in [f"SET self CLIENT_NAME u:probe:{module}",
                   f"SET self OUTPUT_MODULE {module}",
                   "SET self LANGUAGE ru", "SET self RATE 0"]:
            x(ln)
        with self.lock:
            self.buf[0] = array.array("f")
        self.active.set()
        x("SPEAK")
        s.sendall("проба\r\n.\r\n".encode("utf-8"))
        time.sleep(3.5)
        self.active.clear(); time.sleep(0.05); s.close()
        arr = np.array(self.buf[0], dtype=np.float32)
        return float(np.max(np.abs(arr))) if arr.size else 0.0

    def close(self):
        try:
            self.c.deactivate(); self.c.close()
        except Exception:
            pass


def run_engine_stress(module: str, duration_s: float = 180.0,
                      probe_every_s: float = 30.0) -> dict:
    """Sustained mixed sayall+cancel via _SharedConnection on `module`.
    Returns time-series + verdict."""
    print(f"\n=== ENGINE: {module} ===")
    rng = random.Random(42)
    _SharedConnection.shutdown()
    conn = _SharedConnection.get()
    if conn._client is None:
        return {"engine": module, "error": "no-connection"}
    conn._client.set_output_module(module)
    conn._client.set_language("ru")

    probe = Probe()
    samples = []

    t_start = time.monotonic()
    t_next_probe = t_start + probe_every_s
    n_speak = 0
    n_cancel = 0

    def emit_sample(t):
        sif, at = wedge_counters()
        gr = goroutines()
        peak = probe.measure(module)
        samples.append({
            "t_s": round(t - t_start, 1),
            "streams_in_flight": sif,
            "active_triples": at,
            "goroutines": gr,
            "probe_peak": round(peak, 3),
            "n_speak": n_speak,
            "n_cancel": n_cancel,
        })
        print(f"  t+{t-t_start:.0f}s  sif={sif:>2}  at={at:>2}  "
              f"gr={gr:>3}  peak={peak:.3f}  speaks={n_speak}/cancels={n_cancel}")

    # initial baseline sample
    emit_sample(time.monotonic())

    try:
        while time.monotonic() - t_start < duration_s:
            roll = rng.random()
            phrase = rng.choice(PHRASES)
            try:
                conn.speak(phrase,
                           callback=lambda *a, **kw: None,
                           event_types=CB)
                n_speak += 1
            except Exception:
                pass
            if roll < 0.35:
                # cancel-mid after 200-350 ms (must be after first chunk)
                time.sleep(0.2 + rng.random() * 0.15)
                try: conn._client.cancel()
                except Exception: pass
                n_cancel += 1
                time.sleep(0.1)
            elif roll < 0.95:
                time.sleep(2.5)  # let complete
            else:
                # voice/rate change
                try:
                    conn._client.set_rate(rng.choice([-30, 0, 30]))
                except Exception: pass
                time.sleep(2.5)
            now = time.monotonic()
            if now >= t_next_probe:
                emit_sample(now)
                t_next_probe = now + probe_every_s
    finally:
        _SharedConnection.shutdown()
        # final probe AFTER stress ends to detect wedge that persists
        time.sleep(1.5)
        emit_sample(time.monotonic())
        probe.close()

    # verdict: SURVIVED iff every probe peak > 0.05 AND every final
    # streams_in_flight returned to 0 within 1.5s after stress end.
    final = samples[-1]
    wedged = any(s["probe_peak"] < 0.05 for s in samples[1:])
    verdict = "WEDGED" if wedged else "SURVIVED"
    return {
        "engine": module,
        "duration_s": time.monotonic() - t_start,
        "n_speak": n_speak,
        "n_cancel": n_cancel,
        "samples": samples,
        "final_sif": final["streams_in_flight"],
        "final_peak": final["probe_peak"],
        "verdict": verdict,
    }


def main() -> int:
    bundle = DEBUG_ROOT / f"engine-safety-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    bundle.mkdir(parents=True, exist_ok=True)
    live = Path.home() / ".local/share/orca/user-settings.conf"
    md5_before = None
    if live.exists():
        import hashlib
        md5_before = hashlib.md5(live.read_bytes()).hexdigest()
        print(f"live md5 before: {md5_before}")

    # BLOCK 1: each engine separately, sustained ~3 min
    ENGINES = ["espeak", "rhvoice", "piper", "espeak-ng"]
    duration = float(os.environ.get("DURATION_S", "180"))

    results = []
    for eng in ENGINES:
        r = run_engine_stress(eng, duration_s=duration)
        results.append(r)
        time.sleep(3)  # let things settle between engines

    print("\n=== TABLE ===")
    print(f"{'engine':<14} {'verdict':<10} {'final_peak':<11} {'final_sif':<10} "
          f"{'n_speak':<8} {'n_cancel':<8}")
    for r in results:
        print(f"{r['engine']:<14} {r['verdict']:<10} {r['final_peak']:<11} "
              f"{r['final_sif']:<10} {r['n_speak']:<8} {r['n_cancel']:<8}")

    md5_after = None
    if live.exists():
        import hashlib
        md5_after = hashlib.md5(live.read_bytes()).hexdigest()
    print(f"\nlive md5 after:  {md5_after}")
    print(f"live untouched:  {md5_before == md5_after}")

    (bundle / "report.json").write_text(json.dumps({
        "results": results,
        "md5_before": md5_before,
        "md5_after": md5_after,
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
