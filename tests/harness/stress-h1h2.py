#!/usr/bin/env python3
# stress-h1h2.py — distinguish H1 (worker race, OnCancel without OnBegin)
# from H2 (begin generated but write-dropped due to stale event sink) and
# scope-test whether the bug is OUTPUT_MODULE-specific or any state change.
#
# Three runs in one invocation:
#   M  — the original 60-cycle stress with module switches.
#   V  — same cadence and patterns but the M-pattern's set_output_module
#        is replaced with set_voice/set_rate (state change, no module).
#   S  — realistic say_all: ~30 phrases chained, occasional voice/rate
#        change, ONE module throughout. Models how Orca actually streams.
#
# Per run we capture ALL 7xx frames (701 BEGIN, 702 END, 703 CANCEL) and
# correlate per-cycle: did the cycle's own msg_ids receive any 7xx, or
# pure silence? Pure-silence in the wire log == H2 (begin generated then
# write-dropped on the Go side or never reached the socket). A 703
# without a preceding 701 for the same msg_id == H1 (worker race
# emitted OnCancel without OnBegin).
#
# SAFETY: factory's fallback is monkey-patched to a no-op; live config
# md5 should be invariant across the run.

from __future__ import annotations
import array
import json
import os
import random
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
]

CALLBACK_TYPES = [
    speechd.CallbackType.BEGIN,
    speechd.CallbackType.END,
    speechd.CallbackType.CANCEL,
    speechd.CallbackType.INDEX_MARK,
]

# All-7xx log shared between runs (cleared per run).
recv_log: list[dict] = []
_log_lock = threading.Lock()


def install_full_recv_log(client: speechd.SSIPClient):
    conn = client._conn
    orig_recv = conn._recv_message
    def wrapped_recv():
        code, msg, data = orig_recv()
        if code is not None and 700 <= code < 800:
            with _log_lock:
                recv_log.append({"t": time.monotonic(), "code": code,
                                 "msg": msg, "data": list(data) if data else []})
        return code, msg, data
    conn._recv_message = wrapped_recv
    return (conn, orig_recv)


def restore_recv(saved):
    conn, orig = saved
    conn._recv_message = orig


class Mon:
    def __init__(self, source="voicego:out_1"):
        self.client = jack.Client(f"h_{os.getpid()}_{random.randint(0,9999)}")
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
            self.close(); raise RuntimeError(f"jack connect: {e}") from e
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


def envelope_first_above(arr: np.ndarray, thr: float = 0.1,
                         sr: int = 48000) -> float:
    """Sample-index of first envelope crossing > thr, in seconds. -1 if
    never. Used to verify the audio in a NO_BEGIN cycle is the CURRENT
    SPEAK's, not bleed from the previous."""
    if arr.size == 0:
        return -1.0
    abs_arr = np.abs(arr)
    above = np.where(abs_arr > thr)[0]
    if above.size == 0:
        return -1.0
    return float(above[0] / sr)


def run_M(rng, conn, mon, n_cycles=60):
    """Original module-switch stress (matches stress-callbacks.py)."""
    rows = []
    for i in range(n_cycles):
        pattern = rng.choice(["C", "C", "C", "F", "F", "M"])
        phrase = rng.choice(PHRASES)
        events = []
        t0 = time.monotonic()
        def cb(t, index_mark=None, _evs=events, _t0=t0):
            _evs.append((time.monotonic()-_t0, str(t), index_mark))
        mon.start()
        t_start = time.monotonic()
        msg_ids_used = []
        try:
            conn.speak(phrase, callback=cb, event_types=CALLBACK_TYPES)
        except Exception: pass
        if pattern == "C":
            time.sleep(0.35)
            try: conn._client.cancel()
            except Exception: pass
            time.sleep(0.4)
        elif pattern == "F":
            time.sleep(3.8)
        elif pattern == "M":
            time.sleep(0.4)
            try:
                conn._client.set_output_module(
                    rng.choice(["espeak-ng", "espeak", "rhvoice"]))
                conn._client.speak(".", callback=cb,
                                   event_types=CALLBACK_TYPES)
            except Exception: pass
            time.sleep(0.7)
            try: conn._client.set_output_module("espeak-ng")
            except Exception: pass
        arr = mon.stop()
        t_end = time.monotonic()
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0
        rows.append({
            "i": i, "pattern": pattern, "t_start": t_start, "t_end": t_end,
            "peak": peak,
            "first_audio_in_window": envelope_first_above(arr, 0.1),
            "has_BEGIN": any("BEGIN" in e[1].upper() for e in events),
            "has_END": any("END" in e[1].upper()
                           and "CANC" not in e[1].upper() for e in events),
            "has_CANCEL": any("CANCEL" in e[1].upper() for e in events),
        })
        time.sleep(0.15)
    return rows


def run_V(rng, conn, mon, n_cycles=60):
    """Same as M but the M-pattern uses voice/rate changes instead of
    set_output_module. State change without module switch."""
    rows = []
    voices = ["Russian", "russian", "Russian"]
    rates = [-30, 0, 30, 60]
    for i in range(n_cycles):
        pattern = rng.choice(["C", "C", "C", "F", "F", "V"])
        phrase = rng.choice(PHRASES)
        events = []
        t0 = time.monotonic()
        def cb(t, index_mark=None, _evs=events, _t0=t0):
            _evs.append((time.monotonic()-_t0, str(t), index_mark))
        mon.start()
        t_start = time.monotonic()
        try: conn.speak(phrase, callback=cb, event_types=CALLBACK_TYPES)
        except Exception: pass
        if pattern == "C":
            time.sleep(0.35)
            try: conn._client.cancel()
            except Exception: pass
            time.sleep(0.4)
        elif pattern == "F":
            time.sleep(3.8)
        elif pattern == "V":
            # voice + rate change instead of module switch
            time.sleep(0.4)
            try:
                conn._client.set_voice(rng.choice(voices))
                conn._client.set_rate(rng.choice(rates))
                conn._client.speak(".", callback=cb,
                                   event_types=CALLBACK_TYPES)
            except Exception: pass
            time.sleep(0.7)
            try: conn._client.set_rate(0)
            except Exception: pass
        arr = mon.stop()
        t_end = time.monotonic()
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0
        rows.append({
            "i": i, "pattern": pattern, "t_start": t_start, "t_end": t_end,
            "peak": peak,
            "first_audio_in_window": envelope_first_above(arr, 0.1),
            "has_BEGIN": any("BEGIN" in e[1].upper() for e in events),
            "has_END": any("END" in e[1].upper()
                           and "CANC" not in e[1].upper() for e in events),
            "has_CANCEL": any("CANCEL" in e[1].upper() for e in events),
        })
        time.sleep(0.15)
    return rows


def run_say_all(rng, conn, mon, n_cycles=30):
    """Realistic Orca say_all: 30 phrases chained, occasional voice/rate
    change every ~7 phrases, ONE module throughout. We let each phrase
    complete (model say_all advancing on END callback)."""
    rows = []
    conn._client.set_output_module("espeak-ng")
    conn._client.set_language("ru")
    voices = ["Russian", "russian"]
    for i in range(n_cycles):
        # voice/rate change every ~7th cycle
        if i > 0 and i % 7 == 0:
            try: conn._client.set_voice(rng.choice(voices))
            except Exception: pass
            try: conn._client.set_rate(rng.choice([-30, 0, 30]))
            except Exception: pass
        phrase = rng.choice(PHRASES)
        events = []
        t0 = time.monotonic()
        def cb(t, index_mark=None, _evs=events, _t0=t0):
            _evs.append((time.monotonic()-_t0, str(t), index_mark))
        mon.start()
        t_start = time.monotonic()
        try: conn.speak(phrase, callback=cb, event_types=CALLBACK_TYPES)
        except Exception: pass
        # Let it finish — say_all gates on END
        time.sleep(4.0)
        arr = mon.stop()
        t_end = time.monotonic()
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0
        rows.append({
            "i": i, "pattern": "say_all", "t_start": t_start, "t_end": t_end,
            "peak": peak,
            "first_audio_in_window": envelope_first_above(arr, 0.1),
            "has_BEGIN": any("BEGIN" in e[1].upper() for e in events),
            "has_END": any("END" in e[1].upper()
                           and "CANC" not in e[1].upper() for e in events),
            "has_CANCEL": any("CANCEL" in e[1].upper() for e in events),
        })
        time.sleep(0.15)
    return rows


def analyse(rows: list[dict], log: list[dict], name: str) -> dict:
    """For each row, classify 7xx in window: which msg_ids saw 701, 702,
    703 — or nothing at all."""
    no_begin = [r for r in rows if not r["has_BEGIN"]]
    no_end_F = [r for r in rows
                if r["pattern"] in ("F", "say_all") and not r["has_END"]]
    details = []
    for r in no_begin:
        wire = [e for e in log
                if r["t_start"] <= e["t"] <= r["t_end"]]
        # what 7xx codes by category
        by_code: dict[int, list[dict]] = {}
        for e in wire:
            by_code.setdefault(e["code"], []).append(e)
        # per-msg_id: any 7xx at all?
        by_msgid: dict[str, dict[int, int]] = {}
        for e in wire:
            mid = e["data"][0] if e["data"] else "?"
            by_msgid.setdefault(mid, {})[e["code"]] = by_msgid.get(
                mid, {}).get(e["code"], 0) + 1
        details.append({
            "cycle": r["i"], "pattern": r["pattern"],
            "peak": r["peak"],
            "first_audio_s": r["first_audio_in_window"],
            "wire_count_701": len(by_code.get(701, [])),
            "wire_count_702": len(by_code.get(702, [])),
            "wire_count_703": len(by_code.get(703, [])),
            "by_msgid": by_msgid,
        })
    return {
        "name": name,
        "n_cycles": len(rows),
        "n_no_begin": len(no_begin),
        "n_no_end_F": len(no_end_F),
        "details": details,
    }


def main():
    bundle = DEBUG_ROOT / f"h1h2-{ts()}"
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"=== H1/H2 + scope test @ {ts()} ===")
    print(f"  bundle: {bundle}\n")

    _SharedConnection.shutdown()
    conn = _SharedConnection.get()
    if conn._client is None:
        print("voicego unreachable"); return 2

    saved_recv = install_full_recv_log(conn._client)

    # baseline
    conn._client.set_output_module("espeak-ng")
    conn._client.set_language("ru")
    conn._client.set_rate(0)
    conn._client.set_pitch(0)
    conn._client.set_volume(0)

    mon = Mon()

    print("--- Run M (module switch stress, baseline) ---")
    rng_M = random.Random(42)
    recv_log.clear()
    rows_M = run_M(rng_M, conn, mon)
    log_M = list(recv_log)
    a_M = analyse(rows_M, log_M, "M")
    print(f"  cycles={a_M['n_cycles']} NO_BEGIN={a_M['n_no_begin']}")

    print("\n--- Run V (voice/rate change instead of module switch) ---")
    rng_V = random.Random(42)
    recv_log.clear()
    rows_V = run_V(rng_V, conn, mon)
    log_V = list(recv_log)
    a_V = analyse(rows_V, log_V, "V")
    print(f"  cycles={a_V['n_cycles']} NO_BEGIN={a_V['n_no_begin']}")

    print("\n--- Run S (realistic say_all) ---")
    rng_S = random.Random(42)
    recv_log.clear()
    rows_S = run_say_all(rng_S, conn, mon)
    log_S = list(recv_log)
    a_S = analyse(rows_S, log_S, "say_all")
    print(f"  cycles={a_S['n_cycles']} NO_BEGIN={a_S['n_no_begin']} "
          f"NO_END={a_S['n_no_end_F']}")

    restore_recv(saved_recv)
    mon.close()
    _SharedConnection.shutdown()

    # ── classification: per NO_BEGIN cycle in run M, what came on wire? ─
    print("\n=== M-run NO_BEGIN classification ===")
    print(f"{'cycle':<6} {'pat':<3} {'peak':<6} {'1stAudio':<9} "
          f"{'n701':<5} {'n702':<5} {'n703':<5} verdict")
    for d in a_M["details"]:
        n7s = d["wire_count_701"] + d["wire_count_702"] + d["wire_count_703"]
        if n7s == 0:
            verdict = "WIRE_SILENT"  # H2 leaning: nothing on wire
        elif d["wire_count_703"] > 0 and d["wire_count_701"] == 0:
            verdict = "703_NO_701"  # H1 leaning
        elif d["wire_count_701"] > 0:
            verdict = "701_for_other_msgid"  # delayed
        else:
            verdict = "PARTIAL"
        print(f"{d['cycle']:<6} {d['pattern']:<3} {d['peak']:<6.3f} "
              f"{d['first_audio_s']:<9.3f} "
              f"{d['wire_count_701']:<5} {d['wire_count_702']:<5} "
              f"{d['wire_count_703']:<5} {verdict}")

    # Aggregate verdicts across runs
    def aggregate(a, log):
        wire_silent = 0
        wire_703 = 0
        wire_701_late = 0
        for d in a["details"]:
            tot = (d["wire_count_701"] + d["wire_count_702"]
                   + d["wire_count_703"])
            if tot == 0:
                wire_silent += 1
            elif d["wire_count_703"] > 0 and d["wire_count_701"] == 0:
                wire_703 += 1
            elif d["wire_count_701"] > 0:
                wire_701_late += 1
        return wire_silent, wire_703, wire_701_late

    print("\n=== AGGREGATE ===")
    for a in (a_M, a_V, a_S):
        ws, w703, w701 = aggregate(a, None)
        print(f"  {a['name']:<8}: cycles={a['n_cycles']} "
              f"NO_BEGIN={a['n_no_begin']} → "
              f"WIRE_SILENT={ws} 703_NO_701={w703} "
              f"701_for_other_msgid={w701}")
    print()
    print("H1 (worker race): cycles where 703 arrived without 701")
    print("H2 (begin generated but write-dropped): cycles WIRE_SILENT")
    print("DELAYED: 701 arrived for a different (earlier) msg_id")

    (bundle / "report.json").write_text(json.dumps({
        "M": {"rows": rows_M, "wire_log": log_M, "analysis": a_M},
        "V": {"rows": rows_V, "wire_log": log_V, "analysis": a_V},
        "say_all": {"rows": rows_S, "wire_log": log_S, "analysis": a_S},
    }, indent=2, ensure_ascii=False, default=str))
    print(f"\nreport: {bundle / 'report.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
