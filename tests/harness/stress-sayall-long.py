#!/usr/bin/env python3
# stress-sayall-long.py — realistic long interruptible say_all.
#
# Models the actual dangerous Orca path: a blind user runs continuous
# reading ("Say All"), occasionally hits a key to skip/jump (CANCEL mid-
# phrase), then resumes from the next phrase. Occasional voice/rate
# change. ONE module throughout. say_all gates on END to advance the
# chain — if END is lost, the chain HANGS.
#
# 120 phrases. Patterns:
#   F (60 %) — let phrase complete, advance on END.
#   X (35 %) — cancel mid-phrase, IMMEDIATELY advance to next (modeling
#              user keypress in the middle of reading).
#   V (5 %)  — voice/rate change mid-stream, complete current phrase.
#
# Per phrase verify:
#   * BEGIN arrived for THIS phrase (callback fired)
#   * END arrived for non-cancelled phrases (chain-advance signal)
#   * the chain did not HANG (next phrase's SPEAK was issued within
#     a sane window — measures whether say_all could realistically
#     keep up).
#
# Aggregates: NO_BEGIN; NO_END (on F/V — say_all blocker); chain hangs.

from __future__ import annotations
import array
import json
import os
import random
import sys
import threading
import time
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
    "Ссылка перейти на главную страницу",
    "Изображение без описания альтернативного текста",
]

CB = [
    speechd.CallbackType.BEGIN,
    speechd.CallbackType.END,
    speechd.CallbackType.CANCEL,
    speechd.CallbackType.INDEX_MARK,
]


class Mon:
    def __init__(self, source="voicego:out_1"):
        self.client = jack.Client(f"sa_{os.getpid()}")
        self.inp = self.client.inports.register("monL")
        self._buf: array.array = array.array("f")
        self._lock = threading.Lock()
        self._active = threading.Event()
        @self.client.set_process_callback
        def proc(_):
            if self._active.is_set():
                with self._lock: self._buf.extend(self.inp.get_array())
        self.client.activate()
        try: self.client.connect(source, self.inp.name)
        except jack.JackError as e:
            self.close(); raise RuntimeError(f"jack: {e}") from e
    def start(self):
        with self._lock: self._buf = array.array("f")
        self._active.set()
    def stop(self):
        self._active.clear(); time.sleep(0.02)
        with self._lock: return np.array(self._buf, dtype=np.float32)
    def close(self):
        self._active.clear()
        try: self.client.deactivate(); self.client.close()
        except Exception: pass


def ts(): return datetime.now().strftime("%Y%m%d-%H%M%S")


def main():
    bundle = DEBUG_ROOT / f"sayall-long-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== long interruptible say_all @ {ts()} ===")

    rng = random.Random(42)
    _SharedConnection.shutdown()
    conn = _SharedConnection.get()
    if conn._client is None:
        print("voicego unreachable"); return 2

    # baseline — ONE module throughout
    conn._client.set_output_module("espeak-ng")
    conn._client.set_language("ru")
    conn._client.set_rate(0)
    conn._client.set_pitch(0)
    conn._client.set_volume(0)

    mon = Mon()
    rows = []
    n_phrases = 120

    # Chain timing: how long between consecutive SPEAK sends?
    last_speak_t = None
    chain_hangs = 0

    for i in range(n_phrases):
        pat_roll = rng.random()
        if pat_roll < 0.60: pattern = "F"
        elif pat_roll < 0.95: pattern = "X"
        else: pattern = "V"

        phrase = rng.choice(PHRASES)
        events = []
        t_phrase = time.monotonic()

        # Chain-hang detection: time since last SPEAK
        if last_speak_t is not None:
            gap = t_phrase - last_speak_t
            if gap > 6.0:  # >6 s between speaks = unreasonable for say_all
                chain_hangs += 1

        def cb(t, index_mark=None, _evs=events, _t0=t_phrase):
            _evs.append((time.monotonic() - _t0, str(t), index_mark))

        mon.start()
        try:
            # Optional voice/rate change for V-pattern BEFORE SPEAK
            if pattern == "V":
                try: conn._client.set_voice(rng.choice(["Russian", "russian"]))
                except Exception: pass
                try: conn._client.set_rate(rng.choice([-30, 0, 30]))
                except Exception: pass

            conn.speak(phrase, callback=cb, event_types=CB)
            last_speak_t = time.monotonic()
            speak_ok = True
        except Exception as e:
            speak_ok = False
            events.append((time.monotonic()-t_phrase, f"EXC:{e}", None))

        if pattern == "F" or pattern == "V":
            # Let it complete, wait for END to model say_all advance.
            # Cap at 4.5s.
            time.sleep(4.5)
        elif pattern == "X":
            # User pressed key mid-phrase → cancel → next phrase
            # immediately. Sleep 0.35s into phrase, cancel, brief tail.
            time.sleep(0.35)
            try: conn._client.cancel()
            except Exception: pass
            time.sleep(0.25)

        arr = mon.stop()
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0

        has_begin = any("BEGIN" in e[1].upper() for e in events)
        has_end = any("END" in e[1].upper()
                      and "CANC" not in e[1].upper() for e in events)
        has_cancel = any("CANCEL" in e[1].upper() for e in events)
        end_lat_s = None
        if has_end:
            for e in events:
                if "END" in e[1].upper() and "CANC" not in e[1].upper():
                    end_lat_s = e[0]
                    break

        rows.append({
            "i": i, "pattern": pattern, "phrase": phrase[:50],
            "speak_ok": speak_ok,
            "has_BEGIN": has_begin, "has_END": has_end,
            "has_CANCEL": has_cancel,
            "peak": peak,
            "end_lat_s": end_lat_s,
        })

        marker = "✓" if (has_begin and (pattern == "X" or has_end)) else "✗"
        print(f"  [{i:>3}/120] {pat_roll*100:5.1f}% pat={pattern} {marker} "
              f"BEGIN={int(has_begin)} END={int(has_end)} "
              f"peak={peak:.2f}",
              flush=True)

        # Minimal gap between phrases (Orca speeds through say_all)
        time.sleep(0.10)

    mon.close()
    _SharedConnection.shutdown()

    # Aggregates
    n_total = len(rows)
    n_F_V = sum(1 for r in rows if r["pattern"] in ("F", "V"))
    n_X = sum(1 for r in rows if r["pattern"] == "X")
    n_no_begin = sum(1 for r in rows if not r["has_BEGIN"])
    n_no_end_FV = sum(1 for r in rows
                      if r["pattern"] in ("F", "V") and not r["has_END"])
    n_X_with_cancel = sum(1 for r in rows
                          if r["pattern"] == "X" and r["has_CANCEL"])

    print("\n=== AGGREGATES ===")
    print(f"  total phrases: {n_total}")
    print(f"  F/V (let complete): {n_F_V}")
    print(f"    NO_END: {n_no_end_FV}  "
          f"({100*n_no_end_FV/max(n_F_V,1):.1f}% — say_all blocker)")
    print(f"  X (cancel mid + advance): {n_X}")
    print(f"    received CANCEL callback: {n_X_with_cancel}")
    print(f"  NO_BEGIN across all: {n_no_begin} "
          f"({100*n_no_begin/n_total:.1f}%)")
    print(f"  chain_hangs (>6s gap): {chain_hangs}")

    end_lats = [r["end_lat_s"] for r in rows
                if r["pattern"] in ("F", "V") and r["end_lat_s"] is not None]
    if end_lats:
        end_lats.sort()
        p50 = end_lats[len(end_lats)//2]
        p95 = end_lats[int(len(end_lats)*0.95)]
        p99 = end_lats[min(int(len(end_lats)*0.99), len(end_lats)-1)]
        print(f"  END latency: p50={p50:.2f}s p95={p95:.2f}s p99={p99:.2f}s")

    verdict = (
        "OK_say_all_reliable"
        if n_no_end_FV == 0 and n_no_begin == 0 and chain_hangs == 0
        else "BLOCKER"
    )
    print(f"  VERDICT: {verdict}")

    (bundle / "report.json").write_text(json.dumps({
        "rows": rows,
        "aggregates": {
            "n_total": n_total, "n_F_V": n_F_V, "n_X": n_X,
            "n_no_begin": n_no_begin, "n_no_end_FV": n_no_end_FV,
            "n_X_with_cancel": n_X_with_cancel,
            "chain_hangs": chain_hangs,
            "verdict": verdict,
        }
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0 if verdict.startswith("OK") else 1


if __name__ == "__main__":
    sys.exit(main())
