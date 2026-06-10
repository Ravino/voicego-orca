#!/usr/bin/env python3
# cancel-storm.py — STEP 1 of audio-sink bug investigation.
#
# 200 cycles of SPEAK + CANCEL@50-100ms + SPEAK through ONE long-lived
# _SharedConnection, with continuous waveform capture on voicego:out_1
# AND voicego:out_2. Also tracks goroutines/fd/JACK ports per N cycles
# so a resource-leak monotonic rise (BUG 2) shows up as a slope.
#
# Output:
#   - report.json (per-cycle event log + resource snapshots)
#   - storm.wav (entire run as one stereo wav — owner ground truth)
#   - garbage segments classified (out-of-range / interleaved / residual)
#
# Owner-critical safety: live ~/.local/share/orca/user-settings.conf md5
# logged before/after; factory monkey-patched to no-op.

from __future__ import annotations
import array
import json
import os
import random
import sys
import threading
import time
import urllib.request
import wave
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

DEBUG_ROOT = Path.home() / "code/a11y-stack/voicego-orca/debug"

PHRASES = [
    "Раз два три четыре пять шесть семь восемь девять десять",
    "Окно браузера открыто",
    "Сообщение электронной почты от Иван Иванов",
    "Список из десяти элементов один два три четыре пять",
    "Текстовое поле редактирования ввод текста",
    "Кнопка применить активна",
    "Заголовок первого уровня раздел один",
    "Параграф первый описание проекта",
]

CB = [
    speechd.CallbackType.BEGIN,
    speechd.CallbackType.END,
    speechd.CallbackType.CANCEL,
    speechd.CallbackType.INDEX_MARK,
]

SR = 48000  # JACK device rate
PPROF = "http://127.0.0.1:6060"


def goroutines() -> int:
    try:
        with urllib.request.urlopen(
            f"{PPROF}/debug/pprof/goroutine?debug=1", timeout=2
        ) as r:
            first = r.read(200).decode(errors="replace").splitlines()[0]
            return int(first.rsplit(" ", 1)[-1])
    except Exception:
        return -1


def fd_count(pid: int) -> int:
    try: return len(os.listdir(f"/proc/{pid}/fd"))
    except Exception: return -1


def jack_voicego_ports() -> int:
    try:
        import subprocess
        out = subprocess.check_output(["jack_lsp"], text=True, timeout=2)
        return sum(1 for l in out.splitlines() if "voicego" in l)
    except Exception: return -1


class Cap:
    """Continuous stereo capture of voicego:out_1 + voicego:out_2."""
    def __init__(self):
        self.client = jack.Client(f"cs_{os.getpid()}")
        self.inL = self.client.inports.register("monL")
        self.inR = self.client.inports.register("monR")
        self._lock = threading.Lock()
        self._bufL = array.array("f")
        self._bufR = array.array("f")
        self._active = threading.Event()
        @self.client.set_process_callback
        def proc(_):
            if self._active.is_set():
                with self._lock:
                    self._bufL.extend(self.inL.get_array())
                    self._bufR.extend(self.inR.get_array())
        self.client.activate()
        try:
            self.client.connect("voicego:out_1", self.inL.name)
            self.client.connect("voicego:out_2", self.inR.name)
        except jack.JackError as e:
            self.close()
            raise RuntimeError(f"jack connect: {e}") from e

    def start(self):
        with self._lock:
            self._bufL = array.array("f"); self._bufR = array.array("f")
        self._active.set()
    def snapshot(self) -> tuple[np.ndarray, np.ndarray]:
        with self._lock:
            return (np.array(self._bufL, dtype=np.float32),
                    np.array(self._bufR, dtype=np.float32))
    def stop(self) -> tuple[np.ndarray, np.ndarray]:
        self._active.clear(); time.sleep(0.02)
        return self.snapshot()
    def close(self):
        self._active.clear()
        try: self.client.deactivate(); self.client.close()
        except Exception: pass


def ts(): return datetime.now().strftime("%Y%m%d-%H%M%S")


def main() -> int:
    bundle = DEBUG_ROOT / f"cancel-storm-rhvoice-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== cancel-storm @ {ts()} ===")
    print(f"  bundle: {bundle}")

    live_path = Path.home() / ".local/share/orca/user-settings.conf"
    md5_before = None
    if live_path.exists():
        import hashlib
        md5_before = hashlib.md5(live_path.read_bytes()).hexdigest()
        print(f"  live config md5 before: {md5_before}")

    rng = random.Random(42)
    _SharedConnection.shutdown()
    conn = _SharedConnection.get()
    if conn._client is None:
        print("voicego unreachable"); return 2

    conn._client.set_output_module("rhvoice")
    conn._client.set_language("ru")
    conn._client.set_rate(0)
    conn._client.set_pitch(0)
    conn._client.set_volume(0)

    import subprocess
    PID = int(subprocess.check_output(["pgrep", "-x", "voicegod"]).strip())
    print(f"  voicegod pid: {PID}")
    print(f"  pprof baseline goroutines={goroutines()} fd={fd_count(PID)} "
          f"ports={jack_voicego_ports()}")

    cap = Cap()
    cap.start()
    t0 = time.monotonic()
    rows = []
    snapshots = []
    n_cycles = 200

    for i in range(n_cycles):
        phrase = rng.choice(PHRASES)
        events = []
        ts_cycle = time.monotonic() - t0
        def cb(t, index_mark=None, _evs=events, _t0=t_cycle_lap()):
            _evs.append((time.monotonic()-_t0, str(t), index_mark))
        try:
            conn.speak(phrase, callback=cb, event_types=CB)
        except Exception as e:
            events.append((0, f"EXC:{e}", None))
        # Cancel at 50-100ms (rng) for storm. Tighter than say_all stress.
        sleep_ms = rng.randint(50, 100)
        time.sleep(sleep_ms / 1000.0)
        try: conn._client.cancel()
        except Exception: pass
        # short tail to let cancel propagate
        time.sleep(0.05)
        rows.append({
            "i": i,
            "t_cycle_start_s": ts_cycle,
            "phrase": phrase[:40],
            "cancel_ms": sleep_ms,
            "events_received": len(events),
            "has_BEGIN": any("BEGIN" in e[1].upper() for e in events),
            "has_CANCEL": any("CANCEL" in e[1].upper() for e in events),
        })
        # Snapshot resources every 20 cycles
        if i % 20 == 0 or i == n_cycles - 1:
            snapshots.append({
                "cycle": i,
                "t_s": ts_cycle,
                "goroutines": goroutines(),
                "fd": fd_count(PID),
                "voicego_jack_ports": jack_voicego_ports(),
            })
            print(f"  cycle {i:>3}/{n_cycles}  ts={ts_cycle:.1f}s  "
                  f"GR={snapshots[-1]['goroutines']} "
                  f"FD={snapshots[-1]['fd']} "
                  f"ports={snapshots[-1]['voicego_jack_ports']}",
                  flush=True)

    # Stop capture and save WAV
    L, R = cap.stop()
    cap.close()
    _SharedConnection.shutdown()

    wav_path = bundle / "storm.wav"
    n = min(len(L), len(R))
    if n > 0:
        # write stereo s16 wav
        s16 = np.empty(n * 2, dtype=np.int16)
        # clamp + scale
        Lc = np.clip(L[:n], -1.0, 1.0)
        Rc = np.clip(R[:n], -1.0, 1.0)
        s16[0::2] = (Lc * 32767).astype(np.int16)
        s16[1::2] = (Rc * 32767).astype(np.int16)
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(SR)
            w.writeframes(s16.tobytes())
        print(f"\nstorm.wav: {n} frames, {n/SR:.1f}s, "
              f"peak L={np.max(np.abs(L)):.3f} R={np.max(np.abs(R)):.3f}")

    # Classify garbage: look for samples that would have been out-of-range
    # before clamp (impossible to see after clamp — log a "near-fullscale"
    # streak instead as a proxy for "would have been hot").
    def classify(arr: np.ndarray) -> dict:
        if arr.size == 0:
            return {"n_total": 0}
        abs_a = np.abs(arr)
        n_nan = int(np.sum(np.isnan(arr)))
        n_inf = int(np.sum(np.isinf(arr)))
        n_fullscale = int(np.sum(abs_a >= 0.999))
        # silence runs > 500ms (BUG 2 signal — sink jammed)
        silent_mask = abs_a < 0.001
        # find runs of silence
        max_silence = 0
        cur = 0
        for v in silent_mask:
            if v:
                cur += 1; max_silence = max(max_silence, cur)
            else: cur = 0
        return {
            "n_total": int(arr.size),
            "duration_s": float(arr.size) / SR,
            "peak": float(np.max(abs_a)),
            "n_nan": n_nan, "n_inf": n_inf,
            "n_at_fullscale": n_fullscale,
            "max_silence_run_s": max_silence / SR,
        }

    aL = classify(L); aR = classify(R)
    print(f"\n=== L analysis ===")
    print(f"  {json.dumps(aL, indent=2)}")
    print(f"\n=== R analysis ===")
    print(f"  {json.dumps(aR, indent=2)}")

    print(f"\n=== resource trajectory ===")
    print(f"  baseline → final goroutines: "
          f"{snapshots[0]['goroutines']} → {snapshots[-1]['goroutines']}")
    print(f"  baseline → final fd: "
          f"{snapshots[0]['fd']} → {snapshots[-1]['fd']}")
    print(f"  baseline → final JACK ports: "
          f"{snapshots[0]['voicego_jack_ports']} → "
          f"{snapshots[-1]['voicego_jack_ports']}")

    md5_after = None
    if live_path.exists():
        import hashlib
        md5_after = hashlib.md5(live_path.read_bytes()).hexdigest()
        print(f"\n  live config md5 after: {md5_after}")
        print(f"  live untouched: {md5_before == md5_after}")

    (bundle / "report.json").write_text(json.dumps({
        "rows": rows,
        "snapshots": snapshots,
        "audio_L": aL, "audio_R": aR,
        "wav": str(wav_path),
        "live_md5_before": md5_before,
        "live_md5_after": md5_after,
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0


def t_cycle_lap():
    # Per-cycle epoch — simply return now (callback closure uses it as t_0).
    return time.monotonic()


if __name__ == "__main__":
    sys.exit(main())
