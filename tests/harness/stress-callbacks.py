#!/usr/bin/env python3
# stress-callbacks.py — real-screen-reader load on _SharedConnection.
#
# Simulates Orca navigation: 60 mixed cycles through the SAME long-lived
# _SharedConnection client (the actual Orca path), on jack2. Per cycle:
#
#   - SPEAK a phrase via _SharedConnection.speak(text, callback)
#   - one of three patterns at random (seed=42 for reproducibility):
#       (C) CANCEL mid-utterance (~0.4 s in)
#       (F) let it FINISH (END expected)
#       (M) module SWITCH (set OUTPUT_MODULE) mid-stream
#   - record every callback timestamp + verify BEGIN fires
#   - measure JACK audio peak during the cycle's window
#
# Output:
#   - per-cycle row: pattern, BEGIN, END, n_marks, audio peak/duration
#   - aggregates: cycles_with_no_BEGIN (the NO_EVENTS smoking gun),
#     cycles_with_full_speech, cycles_with_weak_audio
#
# SAFETY: monkey-patch fallback to no-op so a transient SSIP error during
# the stress can't rewrite the operator's live ~/.local/share/orca/
# user-settings.conf.

from __future__ import annotations
import array
import json
import os
import random
import socket
import sys
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

import voicego_orca.factory as vof  # noqa: E402
vof.fallback_to_speech_dispatcher = lambda *a, **kw: True

from voicego_orca.factory import _SharedConnection, _voicego_address  # noqa: E402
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
]

CALLBACK_TYPES = [
    speechd.CallbackType.BEGIN,
    speechd.CallbackType.END,
    speechd.CallbackType.CANCEL,
    speechd.CallbackType.INDEX_MARK,
]


def ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


class Mon:
    def __init__(self, source="voicego:out_1"):
        self.client = jack.Client(f"stress_{os.getpid()}")
        self.inp = self.client.inports.register("monL")
        self._buf: array.array = array.array("f")
        self._lock = threading.Lock()
        self._active = threading.Event()

        @self.client.set_process_callback
        def proc(_):
            if self._active.is_set():
                with self._lock:
                    self._buf.extend(self.inp.get_array())

        self.client.activate()
        try:
            self.client.connect(source, self.inp.name)
        except jack.JackError as e:
            self.close()
            raise RuntimeError(f"jack connect {source}: {e}") from e

    def start_window(self):
        with self._lock:
            self._buf = array.array("f")
        self._active.set()

    def stop_window(self) -> np.ndarray:
        self._active.clear()
        time.sleep(0.02)
        with self._lock:
            return np.array(self._buf, dtype=np.float32)

    def close(self):
        self._active.clear()
        try:
            self.client.deactivate()
            self.client.close()
        except Exception:
            pass


def main() -> int:
    bundle = DEBUG_ROOT / f"stress-callbacks-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== stress-callbacks @ {ts()} ===")
    print(f"  bundle: {bundle}")
    print(f"  voicego address: {_voicego_address()}")

    rng = random.Random(42)

    _SharedConnection.shutdown()
    conn = _SharedConnection.get()
    if conn._client is None:
        print("voicego unreachable; abort")
        return 2

    # ensure consistent baseline state
    conn._client.set_output_module("espeak-ng")
    conn._client.set_language("ru")
    conn._client.set_rate(0)
    conn._client.set_pitch(0)
    conn._client.set_volume(0)

    mon = Mon()

    rows: list[dict] = []
    n_cycles = 60

    for i in range(n_cycles):
        pattern = rng.choice(["C", "C", "C", "F", "F", "M"])  # cancel-heavy
        phrase = rng.choice(PHRASES)
        events: list[tuple[float, str, str | None]] = []
        t0 = time.monotonic()

        def cb(cbtype, index_mark=None, _evs=events, _t0=t0):
            _evs.append((time.monotonic() - _t0, str(cbtype), index_mark))

        mon.start_window()
        t_speak = time.monotonic()
        try:
            conn.speak(phrase, callback=cb, event_types=CALLBACK_TYPES)
            speak_ok = True
        except Exception as e:
            speak_ok = False
            events.append((time.monotonic() - t0, f"SPEAK_EXC:{e}", None))

        if pattern == "C":
            # CANCEL mid-utterance — sleep 0.35 s into synth, then cancel
            time.sleep(0.35)
            try:
                conn._client.cancel()
            except Exception:
                pass
            # short tail to capture the cancel event
            time.sleep(0.4)
        elif pattern == "F":
            # let it finish — up to 4 s should be enough for the phrases
            time.sleep(3.8)
        elif pattern == "M":
            # quick module switch mid-stream (simulates Orca picker scroll)
            time.sleep(0.4)
            try:
                conn._client.set_output_module(
                    rng.choice(["espeak-ng", "espeak", "rhvoice"])
                )
                # speak something tiny on the new engine
                conn._client.speak(".", callback=cb,
                                   event_types=CALLBACK_TYPES)
            except Exception as e:
                events.append((time.monotonic() - t0, f"M_EXC:{e}", None))
            time.sleep(0.7)
            # restore for next cycle
            try:
                conn._client.set_output_module("espeak-ng")
            except Exception:
                pass

        arr = mon.stop_window()
        rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0
        # speech-window heuristic: blocks above 0.05 envelope
        if arr.size:
            blk = 48000 // 20  # 50 ms blocks
            n = arr.size // blk
            env = np.array([float(np.max(np.abs(arr[k*blk:(k+1)*blk])))
                            for k in range(n)])
            active_blocks = int(np.sum(env > 0.05))
            speech_window_s = active_blocks * 0.05
        else:
            active_blocks, speech_window_s = 0, 0.0

        has_begin = any("BEGIN" in e[1].upper() for e in events)
        has_end = any("END" in e[1].upper() and "CANC" not in e[1].upper()
                      for e in events)
        has_cancel = any("CANCEL" in e[1].upper() for e in events)
        n_marks = sum(1 for e in events if "INDEX_MARK" in e[1].upper())

        rows.append({
            "i": i, "pattern": pattern, "phrase": phrase[:40],
            "speak_ok": speak_ok,
            "has_BEGIN": has_begin, "has_END": has_end,
            "has_CANCEL": has_cancel, "n_marks": n_marks,
            "n_events": len(events),
            "peak": peak, "rms_i16": rms * 32768,
            "speech_window_s": speech_window_s,
        })
        print(f"  cycle {i:>3}/{n_cycles}  pat={pattern}  "
              f"BEGIN={int(has_begin)} END={int(has_end)} "
              f"CANCEL={int(has_cancel)} marks={n_marks}  "
              f"peak={peak:.3f} spch={speech_window_s:.2f}s "
              f"phrase=«{phrase[:30]}»",
              flush=True)

        # Pause briefly between cycles — but realistically short
        time.sleep(0.15)

    mon.close()
    _SharedConnection.shutdown()

    # Aggregates
    n_no_begin = sum(1 for r in rows if not r["has_BEGIN"])
    n_complete_no_end = sum(1 for r in rows
                            if r["pattern"] == "F" and not r["has_END"])
    n_cancel_with_speech = sum(1 for r in rows
                               if r["pattern"] == "C"
                               and r["speech_window_s"] > 0.10
                               and r["peak"] > 0.20)
    n_cancel_weak = sum(1 for r in rows
                        if r["pattern"] == "C" and r["peak"] < 0.10)
    full_cycles = sum(1 for r in rows if r["pattern"] == "F")
    full_with_end = sum(1 for r in rows if r["pattern"] == "F" and r["has_END"])

    print("\n=== AGGREGATES ===")
    print(f"  total cycles: {len(rows)}")
    print(f"  cycles with NO BEGIN (NO_EVENTS smoking gun): {n_no_begin}")
    print(f"  F-cycles (let finish): {full_cycles}, "
          f"with END: {full_with_end}")
    print(f"  C-cycles (cancel mid): "
          f"{sum(1 for r in rows if r['pattern']=='C')}, "
          f"with audible speech: {n_cancel_with_speech}, "
          f"weak peak<0.10: {n_cancel_weak}")

    verdict = (
        "OK" if n_no_begin == 0
        and (n_complete_no_end / max(full_cycles, 1)) < 0.1
        else "BUG_REPRODUCED"
    )
    print(f"  VERDICT: {verdict}")

    (bundle / "report.json").write_text(json.dumps({
        "cycles": rows,
        "aggregates": {
            "no_begin": n_no_begin,
            "complete_no_end": n_complete_no_end,
            "cancel_with_speech": n_cancel_with_speech,
            "cancel_weak": n_cancel_weak,
            "verdict": verdict,
        }
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0 if verdict == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
